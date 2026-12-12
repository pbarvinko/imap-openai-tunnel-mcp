"""Encode, discover and select IMAP mailboxes."""

import base64
import imaplib
import re
from dataclasses import dataclass

from .connection import (
    ImapError,
    ImapSettings,
    InvalidToolArguments,
    _connection,
)
from .protocol import _parse_uid, _quote

DEFAULT_MAILBOX = "INBOX"


_MAILBOX_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_LIST_ENTRY = re.compile(
    rb'\((?P<flags>[^)]*)\) (?:NIL|"(?:[^"\\]|\\.)*") '
    rb'(?P<name>"(?:[^"\\]|\\.)*"|[^" ]+)(?: .*)?',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Mailbox:
    name: str
    flags: list[str]


@dataclass(frozen=True)
class MailboxList:
    default_mailbox: str
    mailboxes: list[Mailbox]


def _decode_mailbox(name: bytes) -> str:
    """Decode the modified UTF-7 used by IMAP4rev1 for mailbox names."""

    def decode_shift(match: re.Match[str]) -> str:
        encoded = match[1].replace(",", "/")
        if not encoded:
            return "&"
        padding = "=" * (-len(encoded) % 4)
        return base64.b64decode(encoded + padding, validate=True).decode("utf-16-be")

    try:
        ascii_name = name.decode("ascii")
    except UnicodeDecodeError:
        return name.decode("utf-8")
    return re.sub(r"&([A-Za-z0-9+,]*)-", decode_shift, ascii_name)


def _encode_mailbox(name: str) -> str:
    def encode_shift(match: re.Match[str]) -> str:
        encoded = base64.b64encode(match[0].encode("utf-16-be")).decode("ascii")
        return "&" + encoded.rstrip("=").replace("/", ",") + "-"

    return re.sub(r"[^\x20-\x7e]+", encode_shift, name.replace("&", "&-"))


def _mailbox_argument(mailbox: str, *, utf8: bool = False) -> str:
    if not mailbox or _MAILBOX_CONTROL.search(mailbox):
        raise InvalidToolArguments("Use a nonempty mailbox name from list_mailboxes.")
    try:
        if utf8:
            mailbox.encode("utf-8")
            return _quote(mailbox)
        return _quote(_encode_mailbox(mailbox))
    except UnicodeEncodeError:
        raise InvalidToolArguments(
            "Use a valid Unicode mailbox name from list_mailboxes."
        ) from None


def _select(
    client: imaplib.IMAP4_SSL, mailbox_argument: str, *, readonly: bool = True
) -> int:
    status, _ = client.select(mailbox_argument, readonly=readonly)
    if status != "OK":
        raise ImapError(
            "The requested IMAP mailbox could not be opened. Check list_mailboxes for available names.",
            reason="mailbox_unavailable",
        )
    _, validity = client.response("UIDVALIDITY")
    if not validity or validity[0] is None:
        raise ImapError("The IMAP server did not return UIDVALIDITY.")
    return _parse_uid(validity[0])


def list_mailboxes(settings: ImapSettings) -> MailboxList:
    with _connection(settings) as client:
        return _list_mailboxes(client)


def _list_mailboxes(client: imaplib.IMAP4_SSL, *, strict: bool = False) -> MailboxList:
    # Yahoo rejects targeted LIST probes for names such as "promo-auto".
    # Discover once and let MOVE check the exact destination locally.
    status, data = client.list()
    if status != "OK":
        raise ImapError(
            "The IMAP server could not list mailboxes.", reason="list_failed"
        )

    def invalid_listing() -> None:
        if strict:
            raise ImapError(
                "Cannot verify destination folder from mailbox listing.",
                reason="invalid_response",
            )

    if not isinstance(data, list):
        raise ImapError("Invalid mailbox listing.")
    mailboxes = []
    entries = iter(data)
    for entry in entries:
        if not entry or not isinstance(entry, (tuple, bytes)):
            invalid_listing()
            continue
        if isinstance(entry, tuple):
            if len(entry) != 2 or not all(isinstance(value, bytes) for value in entry):
                invalid_listing()
                continue
            prefix, raw_name = entry
            trailer = next(entries, None)
            if not isinstance(trailer, bytes) or not prefix.endswith(
                b"{" + str(len(raw_name)).encode() + b"}"
            ):
                invalid_listing()
        else:
            prefix, raw_name = entry, None
        match = _LIST_ENTRY.fullmatch(prefix.strip())
        if match is None:
            invalid_listing()
            continue
        try:
            flags = match["flags"].decode("ascii").split()
            if any(flag.lower() in {r"\noselect", r"\nonexistent"} for flag in flags):
                continue
            if raw_name is None:
                raw_name = match["name"]
                if raw_name.startswith(b'"'):
                    raw_name = re.sub(rb'\\(["\\])', rb"\1", raw_name[1:-1])
            decoded_name = _decode_mailbox(raw_name)
            if not decoded_name or _MAILBOX_CONTROL.search(decoded_name):
                invalid_listing()
                continue
            mailboxes.append(Mailbox(decoded_name, flags))
        except ValueError:
            invalid_listing()
    if not mailboxes:
        invalid_listing()
    return MailboxList(DEFAULT_MAILBOX, mailboxes)
