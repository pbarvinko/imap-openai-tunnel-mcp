"""Extract the display body and attachment metadata from a MIME message."""

from collections.abc import Iterator
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Literal

from markdownify import markdownify

MAX_BODY_CHARS = 20_000
MAX_ATTACHMENTS = 100


@dataclass(frozen=True)
class EmailBody:
    content: str
    content_format: Literal["text", "markdown"]
    mime_type: str
    truncated: bool


@dataclass(frozen=True)
class AttachmentSummary:
    attachment_id: str
    filename: str | None
    mime_type: str
    size: int | None


def _is_attachment(part: EmailMessage) -> bool:
    return (
        part.get_content_disposition() == "attachment"
        or part.get_filename() is not None
    )


def _body_parts(part: EmailMessage) -> Iterator[EmailMessage]:
    if _is_attachment(part):
        return
    if part.get_content_type() == "multipart/related":
        children = list(part.iter_parts())
        if children:
            start = part.get_param("start")
            root = next(
                (child for child in children if start and child["Content-ID"] == start),
                children[0],
            )
            yield from _body_parts(root)
    elif part.get_content_maintype() == "multipart":
        for child in part.iter_parts():
            yield from _body_parts(child)
    elif part.get_content_type() in {"text/plain", "text/html"}:
        yield part


def _decode_text(part: EmailMessage) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    for charset in (part.get_content_charset(), "utf-8", "latin-1"):
        if charset:
            try:
                return payload.decode(charset).strip()
            except LookupError, UnicodeError:
                continue
    return ""


def message_body(message: EmailMessage) -> EmailBody | None:
    html = ""
    for part in _body_parts(message):
        content = _decode_text(part)
        if not content:
            continue
        if part.get_content_type() == "text/plain":
            return EmailBody(
                content[:MAX_BODY_CHARS],
                "text",
                "text/plain",
                len(content) > MAX_BODY_CHARS,
            )
        if not html:
            html = content
    if html:
        content = markdownify(html, heading_style="ATX", strip=["img"]).strip()
        return EmailBody(
            content[:MAX_BODY_CHARS],
            "markdown",
            "text/html",
            len(content) > MAX_BODY_CHARS,
        )
    return None


def attachment_parts(
    part: EmailMessage,
    path: str = "",
) -> Iterator[tuple[str, EmailMessage]]:
    if _is_attachment(part):
        yield path or "1", part
    elif part.get_content_maintype() == "multipart":
        for index, child in enumerate(part.iter_parts(), start=1):
            child_path = f"{path}.{index}" if path else str(index)
            yield from attachment_parts(child, child_path)


def attachment_summaries(message: EmailMessage) -> tuple[list[AttachmentSummary], bool]:
    attachments = []
    for path, part in attachment_parts(message):
        if len(attachments) >= MAX_ATTACHMENTS:
            return attachments, True
        filename = part.get_filename()
        payload = part.get_payload(decode=True)
        attachments.append(
            AttachmentSummary(
                f"part:{path}",
                filename[:1024] if filename is not None else None,
                part.get_content_type(),
                len(payload) if isinstance(payload, bytes) else None,
            )
        )
    return attachments, False
