"""Read messages and attachment sections with bounded BODY.PEEK requests."""

import re
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Literal

from ..message import (
    AttachmentResult,
    AttachmentSummary,
    BodyLimitReason,
    DownloadedAttachment,
    EmailBody,
    MessageSummary,
    _summary_headers,
    attachment_content,
    attachment_parts,
    attachment_summaries,
    message_bodies,
    original_attachment,
)
from .connection import ImapError, ImapSettings, InvalidToolArguments, _connection
from .mailboxes import _mailbox_argument, _select
from .protocol import _fetch_literals, _validate_ids

MAX_BULK_EMAILS = 10
MAX_SINGLE_BYTES = 20 * 1024 * 1024
MAX_EMAIL_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class EmailDetails(MessageSummary):
    bodies: list[EmailBody]
    bodies_truncated: bool
    body_limit_reasons: list[BodyLimitReason]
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


def bulk_get_emails_by_id(
    settings: ImapSettings,
    mailbox: str,
    uid_validity: int,
    uids: list[int],
) -> BulkEmailResult:
    return _read_messages(settings, mailbox, uid_validity, uids, MAX_EMAIL_BYTES)


def _read_messages(
    settings: ImapSettings, mailbox: str, uid_validity: int, uids: list[int], limit: int
) -> BulkEmailResult:
    if not 1 <= len(uids) <= MAX_BULK_EMAILS:
        raise InvalidToolArguments(
            f"Provide 1 to {MAX_BULK_EMAILS} UIDs from a search result."
        )
    _validate_ids(uid_validity, uids)
    requested = list(dict.fromkeys(uids))
    mailbox_argument = _mailbox_argument(mailbox)
    with _connection(settings) as client:
        if _select(client, mailbox_argument) != uid_validity:
            raise ImapError(
                "The mailbox UIDVALIDITY changed. Search this mailbox again before reading messages.",
                reason="stale_uid_validity",
            )
        # Ask for one extra byte so oversized messages can be distinguished from complete messages.
        query = f"(UID BODY.PEEK[]<0.{limit + 1}>)"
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
        if len(raw) > limit:
            failures.append(EmailReadFailure(uid, "too_large"))
            continue
        try:
            message = parser.parsebytes(raw)
            attachments, attachments_truncated = attachment_summaries(message)
            display = message_bodies(message)
            emails.append(
                EmailDetails(
                    uid,
                    *_summary_headers(message),
                    display.snippet,
                    display.bodies,
                    bool(display.reasons),
                    display.reasons,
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
    result = _read_messages(settings, mailbox, uid_validity, [uid], MAX_SINGLE_BYTES)
    if result.failures:
        descriptions = {
            "not_found": "The message was not found in the requested mailbox.",
            "too_large": "The message exceeds the 20 MiB retrieval limit.",
            "invalid_message": "The message could not be parsed.",
        }
        reason = result.failures[0].reason
        raise ImapError(descriptions[reason], reason=reason)
    return EmailResult(result.mailbox, result.uid_validity, result.emails[0])


def _get_attachment_part(
    settings: ImapSettings,
    mailbox: str,
    uid_validity: int,
    uid: int,
    attachment_id: str,
    *,
    nil_is_empty: bool = True,
) -> EmailMessage:
    _validate_ids(uid_validity, [uid])
    if len(attachment_id) > 128 or not re.fullmatch(
        r"part:[1-9][0-9]*(?:\.[1-9][0-9]*)*", attachment_id
    ):
        raise InvalidToolArguments("Use the attachment ID from the message.")
    path = attachment_id.removeprefix("part:")
    mailbox_argument = _mailbox_argument(mailbox)
    with _connection(settings) as client:
        if _select(client, mailbox_argument) != uid_validity:
            raise ImapError(
                "The mailbox UIDVALIDITY changed. Search again.",
                reason="stale_uid_validity",
            )

        def fetch(section: str, limit: int) -> bytes:
            status, data = client.uid(
                "FETCH", str(uid), f"(UID BODY.PEEK[{section}]<0.{limit + 1}>)"
            )
            if status != "OK":
                raise ImapError(
                    "Attachment fetch failed.", reason="attachment_fetch_failed"
                )
            raw = _fetch_literals(data, [uid], nil_is_empty=nil_is_empty).get(uid)
            if raw is None:
                raise ImapError("Attachment not found.", reason="not_found")
            if len(raw) > limit:
                raise ImapError(
                    "Attachment exceeds the retrieval limit.", reason="too_large"
                )
            return raw

        # On Yahoo, fetching .MIME first can make the next BODY[part]
        # return the same headers under the correct payload label.
        payload = fetch(path, MAX_SINGLE_BYTES)
        headers = fetch(path + ".MIME", 16384)
        full = fetch("", MAX_SINGLE_BYTES) if payload == headers else None

    try:
        parser = BytesParser(policy=policy.default)
        if full is None:
            part = parser.parsebytes(headers.rstrip(b"\r\n") + b"\r\n\r\n" + payload)
        else:
            # Resolve the original path using the same numbering as message reads.
            part = next(
                (
                    item
                    for key, item in attachment_parts(parser.parsebytes(full))
                    if key == path
                ),
                None,
            )
            if part is None:
                raise ImapError("Attachment not found.", reason="not_found")
        return part
    except ValueError, IndexError, TypeError, KeyError, RecursionError:
        raise ImapError(
            "Invalid attachment or MIME data.", reason="invalid_attachment"
        ) from None


def get_attachment(
    settings: ImapSettings,
    mailbox: str,
    uid_validity: int,
    uid: int,
    attachment_id: str,
) -> AttachmentResult:
    part = _get_attachment_part(settings, mailbox, uid_validity, uid, attachment_id)
    try:
        return attachment_content(attachment_id, part)
    except ValueError, IndexError, TypeError, KeyError, RecursionError:
        raise ImapError(
            "Invalid attachment or MIME data.", reason="invalid_attachment"
        ) from None


def download_attachment(
    settings: ImapSettings,
    mailbox: str,
    uid_validity: int,
    uid: int,
    attachment_id: str,
) -> DownloadedAttachment:
    part = _get_attachment_part(
        settings, mailbox, uid_validity, uid, attachment_id, nil_is_empty=False
    )
    try:
        result = original_attachment(part)
    except ValueError, IndexError, TypeError, KeyError, RecursionError:
        raise ImapError(
            "Invalid or unsupported attachment or transfer encoding.",
            reason="invalid_attachment",
        ) from None
    if len(result.payload) > 5 * 1024 * 1024:
        raise ImapError(
            "Attachment exceeds the 5 MiB download limit.", reason="too_large"
        )
    return result
