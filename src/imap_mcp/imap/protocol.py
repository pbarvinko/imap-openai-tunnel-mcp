"""Quote arguments and validate IMAP identifiers and FETCH responses."""

import re

from .connection import ImapError, InvalidToolArguments

MAX_UID = 4_294_967_295


_UID = re.compile(rb"(?:[ (])UID ([0-9]+)(?=[ )])", re.IGNORECASE)
_FLAGS = re.compile(rb"(?<=[ (])FLAGS \([^)]*\)", re.IGNORECASE)
_BODY_SECTION = re.compile(rb"(?<=[ (])BODY\[[^\[\]]*\](?:<[0-9]+>)? +", re.IGNORECASE)
_BODY_VALUE = re.compile(
    rb'(?:"(?P<quoted>(?:[^"\\\x00\r\n]|\\["\\])*+)"|NIL)(?=[ )])',
    re.IGNORECASE,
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
            # imaplib leaves quoted strings and NIL inline. Match only at the
            # section's value, since the text itself can contain "BODY[1] NIL".
            section = _BODY_SECTION.search(entry)
            if section is None:
                continue
            value = _BODY_VALUE.match(entry, section.end())
            if value is None:
                continue
            quoted = value["quoted"]
            if quoted is None and not nil_is_empty:
                continue
            payload = re.sub(rb'\\(["\\])', rb"\1", quoted or b"")
            prefix, trailer = entry[: section.start()], entry[value.end() :]
        elif isinstance(entry, tuple):
            prefix, payload = entry
            trailer = next(entries, None)
            if not isinstance(trailer, bytes):
                raise ImapError(
                    "The IMAP server returned an incomplete FETCH response."
                )
        else:
            continue
        # Neither the payload nor flag keywords can identify the message.
        match = _UID.search(_FLAGS.sub(b"", prefix + b" " + trailer))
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
