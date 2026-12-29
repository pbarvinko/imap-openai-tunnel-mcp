"""Build search criteria and fetch summaries with bounded previews."""

import imaplib
from dataclasses import dataclass
from datetime import date
from email import policy
from email.parser import BytesHeaderParser, BytesParser
from typing import Literal, get_args

from ..message import (
    _BULK_HEADERS,
    MessageSummary,
    _summary_headers,
    is_plain_placeholder,
    message_bodies,
    noisy_plain_text,
)
from .connection import (
    _CONTROL,
    ImapError,
    ImapSettings,
    InvalidToolArguments,
    _connection,
)
from .mailboxes import DEFAULT_MAILBOX, _mailbox_argument, _select
from .protocol import _fetch_literals, _parse_uid, _quote

Status = Literal["UNSEEN", "SEEN", "ANSWERED", "UNANSWERED", "FLAGGED", "UNFLAGGED"]
_STATUSES = frozenset(get_args(Status))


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


_HEADERS = (
    "(UID BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID BCC DELIVERED-TO CC IN-REPLY-TO REFERENCES "
    "CONTENT-TYPE CONTENT-TRANSFER-ENCODING CONTENT-DISPOSITION "
    + " ".join(_BULK_HEADERS).upper()
    + ")]<0.16384>)"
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
        return self._criteria(use_literals=False)[0]

    def _criteria(
        self, *, use_literals: bool
    ) -> tuple[list[str], list[tuple[str, bytes]]]:
        # AND criteria can be reordered. Put literals last so all preceding
        # filters can travel in the first command line.
        literals = []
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
                    encoded = value.encode("utf-8")
                except UnicodeEncodeError:
                    raise InvalidToolArguments(
                        f"{key} must contain valid Unicode text."
                    ) from None
                if use_literals and not value.isascii():
                    literals.append((key, encoded))
                else:
                    criteria.extend((key, _quote(value)))
        for key, value in (
            ("SINCE", self.since),
            ("BEFORE", self.before),
            ("ON", self.on),
        ):
            if value is not None:
                month = _MONTHS[value.month - 1]
                criteria.extend((key, f"{value.day:02d}-{month}-{value.year:04d}"))
        if not criteria and not literals:
            criteria.append("ALL")
        return criteria, literals


@dataclass(frozen=True)
class SearchResult:
    mailbox: str
    uid_validity: int
    total_matches: int
    messages: list[MessageSummary]


def _preview_headers(
    client: imaplib.IMAP4_SSL, headers: dict[int, bytes], previews: dict[int, bytes]
) -> dict[int, bytes]:
    # Yahoo can omit transfer encodings and folded multipart boundaries from
    # HEADER.FIELDS. More TEXT bytes cannot repair missing MIME metadata.
    parser = BytesHeaderParser(policy=policy.compat32)
    missing = {}
    for uid, raw in headers.items():
        if not previews.get(uid) or b"content-type:" not in raw.lower():
            continue
        try:
            part = parser.parsebytes(raw)
            kind = part.get_content_maintype()
            if (kind == "multipart" and not part.get_boundary()) or (
                kind == "text" and "Content-Transfer-Encoding" not in part
            ):
                missing[uid] = part.get_content_type()
        except ValueError, IndexError, TypeError, KeyError, RecursionError:
            continue
    if not missing:
        return headers

    status, data = client.uid(
        "FETCH", ",".join(map(str, missing)), "(UID BODY.PEEK[HEADER]<0.16384>)"
    )
    if status != "OK":
        return headers
    # Use recovered headers only for MIME parsing. Preserve selected summary
    # fields even if the bounded header ends before the subject or sender.
    recovered = headers.copy()
    for uid, raw in _fetch_literals(data, list(missing)).items():
        try:
            part = parser.parsebytes(raw)
            if missing[uid].startswith("multipart/"):
                if part.get_content_type() == missing[uid] and part.get_boundary():
                    recovered[uid] = raw
            else:
                encoding = (
                    str(part.get("Content-Transfer-Encoding", "")).strip().lower()
                )
                if encoding in {"quoted-printable", "base64"}:
                    recovered[uid] = (
                        b"Content-Transfer-Encoding: "
                        + encoding.encode("ascii")
                        + b"\r\n"
                        + headers[uid]
                    )
        except ValueError, IndexError, TypeError, KeyError, RecursionError:
            continue
    return recovered


def _search_summary(
    uid: int, raw: bytes, mime_headers: bytes, preview: bytes
) -> MessageSummary:
    headers = (None,) * 11
    for parser_policy in (policy.default, policy.compat32):
        try:
            headers = _summary_headers(
                BytesHeaderParser(policy=parser_policy).parsebytes(raw)
            )
            break
        except ValueError, IndexError, TypeError, KeyError, RecursionError:
            continue
    snippet = None
    if preview:
        try:
            message = BytesParser(policy=policy.default).parsebytes(
                mime_headers.rstrip(b"\r\n") + b"\r\n\r\n" + preview
            )
            snippet = message_bodies(message).snippet
        except ValueError, IndexError, TypeError, KeyError, RecursionError:
            pass
    return MessageSummary(uid, *headers, snippet)


class _SearchLiterals:
    """Supply one line per IMAP continuation for a single conjunctive search."""

    def __init__(self, terms: list[tuple[str, bytes]]):
        self.terms = iter(terms)
        self.current = next(self.terms)

    def marker(self) -> str:
        key, payload = self.current
        return f"{key} {{{len(payload)}}}"

    def continuation(self, _prompt: bytes) -> bytes:
        if self.current is None:
            raise imaplib.IMAP4.abort("Unexpected search continuation")
        _, data = self.current
        self.current = next(self.terms, None)
        if self.current is None:
            return data
        return data + b" " + self.marker().encode("ascii")


def _literal_search(
    client: imaplib.IMAP4_SSL, criteria: list[str], terms: list[tuple[str, bytes]]
):
    # Python 3.14 imaplib sends a bound method's result on each continuation
    # and appends CRLF. Only generated keys and byte counts go in the markers.
    literals = _SearchLiterals(terms)
    client.literal = literals.continuation
    try:
        status, data = client.uid(
            "SEARCH", "CHARSET", "UTF-8", *criteria, literals.marker()
        )
    finally:
        client.literal = None
    if status == "OK" and literals.current is not None:
        raise ImapError("The mail server did not request all search terms.")
    if status == "NO" and any(
        line and line.upper().startswith(b"[BADCHARSET") for line in data
    ):
        raise ImapError(
            "The mail server does not support UTF-8 search. Try an ASCII sender or date filter.",
            reason="search_charset_unsupported",
        )
    return status, data


def search_mail(
    settings: ImapSettings,
    filters: SearchFilters,
    limit: int = 25,
    *,
    mailbox: str = DEFAULT_MAILBOX,
) -> SearchResult:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise InvalidToolArguments("limit must be an integer from 1 to 100.")
    criteria, literals = filters._criteria(use_literals=True)
    mailbox_argument = _mailbox_argument(mailbox)

    with _connection(settings) as client:
        if literals and {"ENABLE", "UTF8=ACCEPT"}.issubset(client.capabilities):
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

            mailbox_argument = _mailbox_argument(mailbox, utf8=True)
            criteria = filters.criteria()
            literals = []

        uid_validity = _select(client, mailbox_argument)
        if literals:
            status, data = _literal_search(client, criteria, literals)
        else:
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
            status, data = client.uid(
                "FETCH", ",".join(map(str, selected)), "(UID BODY.PEEK[TEXT]<0.4096>)"
            )
            previews = _fetch_literals(data, selected) if status == "OK" else {}
            mime_headers = _preview_headers(client, fetched, previews)
            summaries = {
                uid: _search_summary(
                    uid, raw, mime_headers[uid], previews.get(uid, b"")
                )
                for uid, raw in fetched.items()
            }
            # A MIME preamble or noisy plain part can fill the first window.
            retry = [
                uid
                for uid, item in summaries.items()
                if len(previews.get(uid, b"")) == 4096
                and (
                    not item.snippet
                    or len(item.snippet) < 100
                    or noisy_plain_text(item.snippet)
                    or is_plain_placeholder(item.snippet)
                )
            ]
            if retry:
                status, data = client.uid(
                    "FETCH",
                    ",".join(map(str, retry)),
                    "(UID BODY.PEEK[TEXT]<4096.28672>)",
                )
                if status == "OK":
                    for uid, tail in _fetch_literals(data, retry).items():
                        extended = _search_summary(
                            uid, fetched[uid], mime_headers[uid], previews[uid] + tail
                        )
                        if extended.snippet and (
                            not is_plain_placeholder(extended.snippet)
                            or not summaries[uid].snippet
                        ):
                            summaries[uid] = extended
            messages = [summaries[uid] for uid in selected if uid in summaries]
        return SearchResult(mailbox, uid_validity, len(matches), messages)
