"""Quote arguments and validate IMAP identifiers and FETCH responses."""

import re

from .connection import ImapError, InvalidToolArguments

MAX_UID = 4_294_967_295


_UID = re.compile(rb"(?:[ (])UID ([0-9]+)(?=[ )])", re.IGNORECASE)
_EMPTY_BODY = re.compile(
    rb'BODY\[[^\]]*\](?:<[0-9]+>)?\s+(""|NIL)(?=[ )])', re.IGNORECASE
)


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _parse_uid(raw: bytes) -> int:
    if not raw.isdigit() or len(raw) > 10 or not 1 <= int(raw) <= MAX_UID:
        raise ImapError("The IMAP server returned an invalid message identifier.")
    return int(raw)


def _fetch_literals(
    data: list, requested: list[int], *, nil_is_empty: bool = True
) -> dict[int, bytes]:
    fetched = {}
    entries = iter(data)
    requested_uids = set(requested)
    for entry in entries:
        if isinstance(entry, bytes):
            if empty := _EMPTY_BODY.search(entry):
                if not nil_is_empty and empty[1].upper() == b"NIL":
                    continue
                match = _UID.search(entry)
                if match is None:
                    raise ImapError(
                        "The IMAP server returned a FETCH response without a message UID."
                    )
                uid = _parse_uid(match[1])
                if uid in requested_uids:
                    fetched[uid] = b""
            continue
        if not isinstance(entry, tuple):
            continue
        prefix, payload = entry
        trailer = next(entries, None)
        if not isinstance(trailer, bytes):
            raise ImapError("The IMAP server returned an incomplete FETCH response.")
        match = _UID.search(prefix + b" " + trailer)
        if match is None:
            raise ImapError(
                "The IMAP server returned a FETCH response without a message UID."
            )
        uid = _parse_uid(match[1])
        if uid in requested_uids:
            fetched[uid] = payload
    return fetched


def _validate_ids(uid_validity: int, uids: list[int]) -> None:
    if any(
        type(value) is not int or not 1 <= value <= MAX_UID
        for value in (uid_validity, *uids)
    ):
        raise InvalidToolArguments(
            "Use positive integer UID and UIDVALIDITY values from a search result."
        )
