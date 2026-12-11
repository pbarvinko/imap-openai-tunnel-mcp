"""Read mailboxes over implicit TLS using standard IMAP commands."""

import base64
import imaplib
import math
import os
import re
import ssl
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser
from typing import Literal, get_args

from .message import AttachmentSummary, EmailBody, attachment_summaries, message_body

Status = Literal["UNSEEN", "SEEN", "ANSWERED", "UNANSWERED", "FLAGGED", "UNFLAGGED"]
_STATUSES = frozenset(get_args(Status))
DEFAULT_MAILBOX = "INBOX"
MAX_UID = 4_294_967_295
MAX_BULK_EMAILS = 10
MAX_EMAIL_BYTES = 5 * 1024 * 1024
_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_HEADERS = "(UID BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])"
_UID = re.compile(rb"(?:[ (])UID ([0-9]+)(?=[ )])", re.IGNORECASE)
_EMPTY_BODY = re.compile(
    rb'BODY\[[^\]]*\](?:<[0-9]+>)?\s+(?:""|NIL)(?=[ )])', re.IGNORECASE
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MAILBOX_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_LIST_ENTRY = re.compile(
    rb'\((?P<flags>[^)]*)\) (?:NIL|"(?:[^"\\]|\\.)*") '
    rb'(?P<name>"(?:[^"\\]|\\.)*"|[^" ]+)(?: .*)?',
    re.IGNORECASE,
)


class ImapError(RuntimeError):
    """A mail server failure with a message safe to return to the MCP caller."""

    def __init__(self, message: str, *, reason: str = "invalid_response") -> None:
        super().__init__(message)
        self.reason = reason


class InvalidToolArguments(ValueError):
    """Invalid arguments with a message safe to return to the MCP caller."""


@dataclass(frozen=True, slots=True)
class ImapSettings:
    host: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    port: int = 993
    timeout: float = 10.0

    @classmethod
    def from_env(cls) -> ImapSettings:
        required = ("IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD")
        missing = [key for key in required if not os.environ.get(key)]
        if missing:
            raise ValueError(f"Set {', '.join(missing)} before starting the server.")
        try:
            port = int(os.getenv("IMAP_PORT", "993"))
            timeout = float(os.getenv("IMAP_TIMEOUT_SECONDS", "10"))
        except ValueError:
            raise ValueError(
                "Set IMAP_PORT and IMAP_TIMEOUT_SECONDS to valid numbers."
            ) from None
        if not 1 <= port <= 65535 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError(
                "IMAP_PORT must be 1–65535 and IMAP_TIMEOUT_SECONDS must be positive."
            )
        values = {key: os.environ[key] for key in required}
        for key, value in values.items():
            if not value.strip() or not value.isascii() or _CONTROL.search(value):
                raise ValueError(f"{key} must contain printable ASCII characters.")
        return cls(
            host=values["IMAP_HOST"],
            username=values["IMAP_USERNAME"],
            password=values["IMAP_PASSWORD"],
            port=port,
            timeout=timeout,
        )


@dataclass(frozen=True, slots=True)
class SearchFilters:
    sender: str | None = None
    recipient: str | None = None
    subject: str | None = None
    text: str | None = None
    statuses: tuple[Status, ...] = ()
    since: date | None = None
    before: date | None = None
    on: date | None = None

    def criteria(self) -> list[str]:
        if self.on is not None and (self.since is not None or self.before is not None):
            raise InvalidToolArguments("Use on, or since and/or before.")
        if (
            self.since is not None
            and self.before is not None
            and self.since >= self.before
        ):
            raise InvalidToolArguments("since must be earlier than before.")
        if any(status not in _STATUSES for status in self.statuses):
            raise InvalidToolArguments("Invalid IMAP status filter.")
        criteria = list(self.statuses)
        text_filters = (
            ("FROM", self.sender),
            ("TO", self.recipient),
            ("SUBJECT", self.subject),
            ("TEXT", self.text),
        )
        for key, value in text_filters:
            if value is not None:
                if not value.strip() or len(value) > 512 or _CONTROL.search(value):
                    raise InvalidToolArguments(
                        f"{key} must contain 1–512 characters without control characters."
                    )
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError:
                    raise InvalidToolArguments(
                        f"{key} must contain valid Unicode text."
                    ) from None
                criteria.extend((key, _quote(value)))
        for key, value in (
            ("SINCE", self.since),
            ("BEFORE", self.before),
            ("ON", self.on),
        ):
            if value is not None:
                month = _MONTHS[value.month - 1]
                criteria.extend((key, f"{value.day:02d}-{month}-{value.year:04d}"))
        return criteria or ["ALL"]


@dataclass(frozen=True)
class MessageSummary:
    uid: int
    sender: str | None
    recipient: str | None
    subject: str | None
    date_header: str | None
    message_id: str | None


@dataclass(frozen=True)
class SearchResult:
    mailbox: str
    uid_validity: int
    total_matches: int
    messages: list[MessageSummary]


@dataclass(frozen=True)
class EmailDetails(MessageSummary):
    cc: str | None
    in_reply_to: str | None
    references: str | None
    body: EmailBody | None
    attachments: list[AttachmentSummary]
    attachments_truncated: bool


@dataclass(frozen=True)
class EmailResult:
    mailbox: str
    uid_validity: int
    email: EmailDetails


@dataclass(frozen=True)
class EmailReadFailure:
    uid: int
    reason: Literal["not_found", "too_large", "invalid_message"]


@dataclass(frozen=True)
class BulkEmailResult:
    mailbox: str
    uid_validity: int
    emails: list[EmailDetails]
    failures: list[EmailReadFailure]


@dataclass(frozen=True)
class Mailbox:
    name: str
    flags: list[str]


@dataclass(frozen=True)
class MailboxList:
    default_mailbox: str
    mailboxes: list[Mailbox]


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _parse_uid(raw: bytes) -> int:
    if not raw.isdigit() or len(raw) > 10 or not 1 <= int(raw) <= MAX_UID:
        raise ImapError("The IMAP server returned an invalid message identifier.")
    return int(raw)


def _fetch_literals(data: list, requested: list[int]) -> dict[int, bytes]:
    fetched = {}
    entries = iter(data)
    requested_uids = set(requested)
    for entry in entries:
        if isinstance(entry, bytes):
            if _EMPTY_BODY.search(entry):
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


def _headers(message: EmailMessage, *names: str) -> list[str | None]:
    values = (message.get(name) for name in names)
    return [
        _CONTROL.sub(" ", str(value))[:1024] if value is not None else None
        for value in values
    ]


def _summary_headers(message: EmailMessage) -> list[str | None]:
    return _headers(message, "From", "To", "Subject", "Date", "Message-ID")


def _parse_summary_headers(
    raw: bytes,
    default_parser: BytesHeaderParser,
    fallback_parser: BytesHeaderParser,
) -> list[str | None]:
    try:
        return _summary_headers(default_parser.parsebytes(raw))
    except ValueError, IndexError, TypeError, KeyError, RecursionError:
        try:
            return _summary_headers(fallback_parser.parsebytes(raw))
        except ValueError, IndexError, TypeError, KeyError, RecursionError:
            return [None, None, None, None, None]


@contextmanager
def _connection(settings: ImapSettings) -> Iterator[imaplib.IMAP4_SSL]:
    client = None
    transport_failed = False
    try:
        client = imaplib.IMAP4_SSL(
            settings.host,
            settings.port,
            ssl_context=ssl.create_default_context(),
            timeout=settings.timeout,
        )
        try:
            client.login(settings.username, settings.password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise ImapError(
                "IMAP login failed. Check the configured credentials.",
                reason="authentication_failed",
            ) from None
        yield client
    except OSError, imaplib.IMAP4.abort:
        transport_failed = True
        raise ImapError(
            "The IMAP connection failed or timed out.", reason="transport_error"
        ) from None
    except imaplib.IMAP4.error:
        raise ImapError(
            "The IMAP server could not complete the request.", reason="protocol_error"
        ) from None
    finally:
        if client is not None:
            if not transport_failed:
                with suppress(OSError, imaplib.IMAP4.error):
                    client.logout()
            with suppress(OSError):
                client.shutdown()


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


def _examine(client: imaplib.IMAP4_SSL, mailbox_argument: str) -> int:
    status, _ = client.select(mailbox_argument, readonly=True)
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
        status, data = client.list()
        if status != "OK":
            raise ImapError(
                "The IMAP server could not list mailboxes.", reason="list_failed"
            )

    mailboxes = []
    entries = iter(data)
    for entry in entries:
        if not entry:
            continue
        if isinstance(entry, tuple):
            prefix, raw_name = entry
            next(entries, None)  # imaplib returns a separate trailer after a literal.
        else:
            prefix, raw_name = entry, None
        match = _LIST_ENTRY.fullmatch(prefix)
        if match is None:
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
                continue
            mailboxes.append(Mailbox(decoded_name, flags))
        except ValueError:
            continue
    return MailboxList(DEFAULT_MAILBOX, mailboxes)


def search_mail(
    settings: ImapSettings,
    filters: SearchFilters,
    limit: int = 25,
    *,
    mailbox: str = DEFAULT_MAILBOX,
) -> SearchResult:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise InvalidToolArguments("limit must be an integer from 1 to 100.")
    criteria = filters.criteria()
    unicode_search = any(not part.isascii() for part in criteria)
    mailbox_argument = _mailbox_argument(mailbox, utf8=unicode_search)

    with _connection(settings) as client:
        if unicode_search:
            if not {"ENABLE", "UTF8=ACCEPT"}.issubset(client.capabilities):
                raise ImapError(
                    "This IMAP server does not advertise UTF8=ACCEPT. Try ASCII search terms.",
                    reason="utf8_unsupported",
                )
            status, _ = client.enable("UTF8=ACCEPT")
            if status != "OK":
                raise ImapError(
                    "The IMAP server could not enable UTF-8 search.",
                    reason="utf8_enable_failed",
                )
            _, enabled = client.response("ENABLED")
            enabled_caps = {
                cap.upper()
                for line in enabled
                if line is not None
                for cap in line.decode("ascii", errors="ignore").split()
            }
            if "UTF8=ACCEPT" not in enabled_caps:
                raise ImapError(
                    "The IMAP server could not enable UTF-8 search.",
                    reason="utf8_enable_failed",
                )

        uid_validity = _examine(client, mailbox_argument)

        status, data = client.uid("SEARCH", *criteria)
        if status != "OK":
            raise ImapError(
                "The IMAP server rejected the search.", reason="search_failed"
            )
        matches = {
            _parse_uid(raw) for line in data if line is not None for raw in line.split()
        }
        selected = sorted(matches, reverse=True)[:limit]
        messages = []
        if selected:
            status, data = client.uid("FETCH", ",".join(map(str, selected)), _HEADERS)
            if status != "OK":
                raise ImapError(
                    "The IMAP server could not fetch the matching headers.",
                    reason="header_fetch_failed",
                )
            fetched = _fetch_literals(data, selected)
            default_parser = BytesHeaderParser(policy=policy.default)
            fallback_parser = BytesHeaderParser(policy=policy.compat32)
            messages = [
                MessageSummary(
                    uid,
                    *_parse_summary_headers(
                        fetched[uid], default_parser, fallback_parser
                    ),
                )
                for uid in selected
                if uid in fetched
            ]
        return SearchResult(mailbox, uid_validity, len(matches), messages)


def bulk_get_emails_by_id(
    settings: ImapSettings,
    mailbox: str,
    uid_validity: int,
    uids: list[int],
) -> BulkEmailResult:
    if not 1 <= len(uids) <= MAX_BULK_EMAILS:
        raise InvalidToolArguments(
            f"Provide 1 to {MAX_BULK_EMAILS} UIDs from a search result."
        )
    if any(
        type(value) is not int or not 1 <= value <= MAX_UID
        for value in (uid_validity, *uids)
    ):
        raise InvalidToolArguments(
            "Use positive integer UID and UIDVALIDITY values from a search result."
        )
    requested = list(dict.fromkeys(uids))
    mailbox_argument = _mailbox_argument(mailbox)
    with _connection(settings) as client:
        if _examine(client, mailbox_argument) != uid_validity:
            raise ImapError(
                "The mailbox UIDVALIDITY changed. Search this mailbox again before reading messages.",
                reason="stale_uid_validity",
            )
        # Ask for one extra byte so oversized messages can be distinguished from complete messages.
        query = f"(UID BODY.PEEK[]<0.{MAX_EMAIL_BYTES + 1}>)"
        status, data = client.uid("FETCH", ",".join(map(str, requested)), query)
        if status != "OK":
            raise ImapError(
                "The IMAP server could not fetch the requested messages.",
                reason="message_fetch_failed",
            )
        fetched = _fetch_literals(data, requested)

    emails = []
    failures = []
    parser = BytesParser(policy=policy.default)
    for uid in requested:
        raw = fetched.get(uid)
        if raw is None:
            failures.append(EmailReadFailure(uid, "not_found"))
            continue
        if len(raw) > MAX_EMAIL_BYTES:
            failures.append(EmailReadFailure(uid, "too_large"))
            continue
        try:
            message = parser.parsebytes(raw)
            attachments, attachments_truncated = attachment_summaries(message)
            emails.append(
                EmailDetails(
                    uid,
                    *_summary_headers(message),
                    *_headers(message, "Cc", "In-Reply-To", "References"),
                    message_body(message),
                    attachments,
                    attachments_truncated,
                )
            )
        except ValueError, IndexError, TypeError, KeyError, RecursionError:
            failures.append(EmailReadFailure(uid, "invalid_message"))
    return BulkEmailResult(mailbox, uid_validity, emails, failures)


def get_email_by_id(
    settings: ImapSettings, mailbox: str, uid_validity: int, uid: int
) -> EmailResult:
    result = bulk_get_emails_by_id(settings, mailbox, uid_validity, [uid])
    if result.failures:
        descriptions = {
            "not_found": "The message was not found in the requested mailbox.",
            "too_large": "The message exceeds the 5 MiB retrieval limit.",
            "invalid_message": "The message could not be parsed.",
        }
        reason = result.failures[0].reason
        raise ImapError(descriptions[reason], reason=reason)
    return EmailResult(result.mailbox, result.uid_validity, result.emails[0])
