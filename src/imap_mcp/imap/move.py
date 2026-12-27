"""Move messages and reconcile partial or uncertain outcomes."""

import imaplib
from dataclasses import dataclass
from typing import Literal

from .connection import (
    ImapError,
    ImapSettings,
    InvalidToolArguments,
    _connection,
    _ConnectionState,
)
from .mailboxes import _list_mailboxes, _mailbox_argument, _select
from .protocol import _parse_uid, _validate_ids

MAX_MOVE_EMAILS = 100


@dataclass(frozen=True)
class MoveFailure:
    uid: int
    reason: Literal["message_not_found", "move_rejected", "still_in_source"]


@dataclass(frozen=True)
class MoveResult:
    source_mailbox: str
    destination_mailbox: str
    moved_uids: list[int]
    failed_uids: list[int]
    uncertain_uids: list[int]
    destination_uid_validity: int | None
    destination_uids: dict[str, int]
    failures: list[MoveFailure]


def _expand_uid_set(raw: bytes) -> list[int]:
    result = []
    for item in raw.split(b","):
        start, sep, end = item.partition(b":")
        first = _parse_uid(start)
        last = _parse_uid(end) if sep else first
        if last < first or last - first + 1 > MAX_MOVE_EMAILS - len(result):
            raise ImapError("Invalid COPYUID range.")
        result.extend(range(first, last + 1))
    if len(set(result)) != len(result):
        raise ImapError("Duplicate COPYUID values.")
    return result


def _move_mapping(
    client: imaplib.IMAP4_SSL, requested: list[int]
) -> tuple[int | None, dict[str, int]]:
    _, data = client.response("COPYUID")
    if not data or len(data) != 1 or not data[0]:
        return None, {}
    try:
        validity, source, target = data[0].split()
        sources = _expand_uid_set(source)
        targets = _expand_uid_set(target)
        if not set(sources).issubset(requested) or len(sources) != len(targets):
            return None, {}
        return _parse_uid(validity), {
            str(uid): dest for uid, dest in zip(sources, targets)
        }
    except ValueError, ImapError:
        return None, {}


def _source_uids(client: imaplib.IMAP4_SSL, uids: list[int]) -> set[int]:
    status, data = client.uid("SEARCH", "UID", ",".join(map(str, uids)))
    if status != "OK" or not data or not all(isinstance(line, bytes) for line in data):
        raise ImapError("Could not check the source messages.", reason="search_failed")
    return {_parse_uid(value) for line in data for value in line.split()}


def move_message(
    settings: ImapSettings,
    source_mailbox: str,
    destination_mailbox: str,
    uid_validity: int,
    uids: list[int],
) -> MoveResult:
    if not 1 <= len(uids) <= MAX_MOVE_EMAILS:
        raise InvalidToolArguments("Provide 1 to 100 message UIDs.")
    _validate_ids(uid_validity, uids)
    if not destination_mailbox.strip() or len(destination_mailbox) > 100:
        raise InvalidToolArguments(
            "Use a nonblank destination of at most 100 characters."
        )
    source = _mailbox_argument(source_mailbox)
    destination = _mailbox_argument(destination_mailbox)
    if (
        source == destination
        or source_mailbox.upper() == destination_mailbox.upper() == "INBOX"
    ):
        raise InvalidToolArguments("Choose a different destination mailbox.")
    requested = list(dict.fromkeys(uids))
    state = _ConnectionState()
    with _connection(settings, state=state) as client:
        if _select(client, source, readonly=False) != uid_validity:
            raise ImapError(
                "The source UIDVALIDITY changed. Search again.",
                reason="stale_uid_validity",
            )
        status, data = client.capability()
        if status != "OK" or not {b"MOVE", b"IMAP4REV2"}.intersection(
            b" ".join(data).upper().split()
        ):
            raise ImapError(
                "Native IMAP MOVE is unavailable.", reason="move_unsupported"
            )
        present = _source_uids(client, requested)
        pending = [uid for uid in requested if uid in present]
        failed = [uid for uid in requested if uid not in present]
        failures = [MoveFailure(uid, "message_not_found") for uid in failed]
        if not pending:
            return MoveResult(
                source_mailbox, destination_mailbox, [], failed, [], None, {}, failures
            )

        def destination_exists() -> bool:
            return any(
                folder.name == destination_mailbox
                or folder.name.upper() == destination_mailbox.upper() == "INBOX"
                for folder in _list_mailboxes(client, strict=True).mailboxes
            )

        if not destination_exists():
            created, _ = client.create(destination)
            # Another client may have created the same folder concurrently.
            if created != "OK" and not destination_exists():
                raise ImapError(
                    "Could not create the destination mailbox.", reason="create_failed"
                )
        uid_set = ",".join(map(str, pending))
        try:
            move_status, _ = client.uid("MOVE", uid_set, destination)
            validity, mapping = _move_mapping(client, pending)
        except (OSError, imaplib.IMAP4.error) as exc:
            # The server may have committed the move before the connection failed.
            state.note_failure(exc)
            return MoveResult(
                source_mailbox,
                destination_mailbox,
                [],
                failed,
                pending,
                None,
                {},
                failures,
            )
        moved = [uid for uid in pending if str(uid) in mapping]
        remaining = [uid for uid in pending if str(uid) not in mapping]
        if remaining:
            # UID MOVE can return OK for vanished UIDs and NO after partial success.
            # Without COPYUID, require both tagged success and disappearance from the source.
            try:
                retained = _source_uids(client, remaining)
            except (OSError, imaplib.IMAP4.error, ImapError) as exc:
                # The command may have completed, but verification was interrupted.
                state.note_failure(exc)
            else:
                reason = "still_in_source" if move_status == "OK" else "move_rejected"
                for uid in remaining:
                    if uid in retained:
                        failed.append(uid)
                        failures.append(MoveFailure(uid, reason))
                remaining = [uid for uid in remaining if uid not in retained]
                if move_status == "OK" and not mapping:
                    moved.extend(remaining)
                    remaining = []
        return MoveResult(
            source_mailbox,
            destination_mailbox,
            moved,
            failed,
            remaining,
            validity,
            mapping,
            failures,
        )
