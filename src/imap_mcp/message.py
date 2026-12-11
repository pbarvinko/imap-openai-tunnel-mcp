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


def _normalize_content_id(value: str | None) -> str:
    return value.strip().strip("<>").strip() if value else ""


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


def _extract_body(
    part: EmailMessage,
) -> tuple[str, Literal["text", "markdown"], str] | None:
    if _is_attachment(part):
        return None
    content_type = part.get_content_type()
    if content_type == "text/plain":
        content = _decode_text(part)
        return (content, "text", "text/plain") if content else None
    if content_type == "text/html":
        html = _decode_text(part)
        if not html:
            return None
        content = markdownify(html, heading_style="ATX", strip=["img"]).strip()
        return (content, "markdown", "text/html") if content else None
    if content_type == "multipart/related":
        children = list(part.iter_parts())
        if not children:
            return None
        start = _normalize_content_id(part.get_param("start"))
        root = next(
            (
                child
                for child in children
                if start and _normalize_content_id(child.get("Content-ID")) == start
            ),
            children[0],
        )
        return _extract_body(root)
    if content_type == "multipart/alternative":
        fallback = None
        for child in part.iter_parts():
            candidate = _extract_body(child)
            if candidate is None:
                continue
            if candidate[2] == "text/plain":
                return candidate
            if fallback is None:
                fallback = candidate
        return fallback
    if part.get_content_maintype() == "multipart":
        for child in part.iter_parts():
            candidate = _extract_body(child)
            if candidate is not None:
                return candidate
    return None


def message_body(message: EmailMessage) -> EmailBody | None:
    extracted = _extract_body(message)
    if extracted is None:
        return None
    content, content_format, mime_type = extracted
    return EmailBody(
        content[:MAX_BODY_CHARS],
        content_format,
        mime_type,
        len(content) > MAX_BODY_CHARS,
    )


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
