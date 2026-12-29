"""Extract summaries, display bodies and attachments from a MIME message."""

import re
import subprocess
import sys
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, replace
from email.message import EmailMessage
from itertools import islice
from pathlib import Path
from typing import Literal

from markdownify import MarkdownConverter

from .convert import MAX_OUTPUT_BYTES

MAX_BODIES = 4
MAX_BODY_CHARS = 30_000
MAX_BODY_ATTEMPTS = 16
MAX_SNIPPET_INPUT_CHARS = 20_000
MAX_ATTACHMENTS = 100

# Search and full reads need the same mailing-list signals at every stage.
_BULK_HEADERS = (
    "List-Unsubscribe",
    "List-ID",
    "Precedence",
    "Auto-Submitted",
    "Feedback-ID",
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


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


@dataclass(frozen=True)
class MessageSummary:
    uid: int
    sender: str | None
    recipient: str | None
    subject: str | None
    date_header: str | None
    message_id: str | None
    bcc: str | None
    delivered_to: str | None
    cc: str | None
    in_reply_to: str | None
    references: str | None
    bulk_headers: dict[str, str] | None
    snippet: str | None


def _headers(message: EmailMessage, *names: str) -> list[str | None]:
    values = (message.get(name) for name in names)
    return [
        _CONTROL.sub(" ", str(value))[:1024] if value is not None else None
        for value in values
    ]


def _summary_headers(message: EmailMessage):
    bulk = {
        name.lower().replace("-", "_"): value
        for name, value in zip(_BULK_HEADERS, _headers(message, *_BULK_HEADERS))
        if value
    }
    return (
        *_headers(
            message,
            "From",
            "To",
            "Subject",
            "Date",
            "Message-ID",
            "Bcc",
            "Delivered-To",
            "Cc",
            "In-Reply-To",
            "References",
        ),
        bulk or None,
    )


_NEWSLETTER_LABELS = {
    "view in browser",
    "view this email in your browser",
    "view online",
    "trouble viewing this email?",
    "manage email preferences",
    "unsubscribe",
}
# A partial MIME window can end inside a link destination.
_WEB_LINK = re.compile(
    r"\[([^\[\]]*)\]\(https?://(?:[^()\n]|\([^()\n]*\))*(?:\)|$)", re.IGNORECASE
)


def _markdown_snippet_parts(content: str) -> Iterator[str]:
    def link_label(match: re.Match[str]) -> str:
        label = match[1]
        # Drop menu links only. Keep the same words in ordinary prose.
        if label.strip().casefold() in {"flights & travel info", "manage bookings"}:
            return ""
        return label

    # Adjacent HTML spans can each contain just one padding character.
    content = _clean_html_padding(_WEB_LINK.sub(link_label, content))
    content = content.translate(
        str.maketrans({"\u200b": " ", "\ufeff": "", "\u00ad": "", "\u034f": ""})
    )
    for line in content.splitlines():
        line = line.strip()
        # Nested layout tables can flatten multiple separator rows into one.
        table = line.startswith("|") and line.endswith("|")
        cells = re.split(r"(?<=\s)\|(?=\s)", line[1:-1]) if table else [line]
        for cell in cells:
            text = " ".join(cell.split())
            if not text or (table and re.fullmatch(r":?-{3,}:?", text)):
                continue
            if text.strip("*_").casefold() not in _NEWSLETTER_LABELS:
                yield text


def _snippet(body: EmailBody) -> str | None:
    # Preserve the old per-candidate bound on Markdown and whitespace processing.
    content = body.content[:MAX_SNIPPET_INPUT_CHARS]
    parts = (
        _markdown_snippet_parts(content)
        if body.content_format == "markdown"
        else content.split()
    )
    return " ".join(parts)[:300] or None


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
            except LookupError, ValueError:
                # ValueError covers UnicodeError and malformed charset names.
                continue
    return ""


def noisy_plain_text(text: str) -> bool:
    markers = (
        "font-family",
        "font-size",
        "line-height",
        "background-color",
        "color:",
        "mso-",
        "@media",
    )
    sample = text.lower()
    return sum(marker in sample for marker in markers) >= 2


BodyLimitReason = Literal[
    "aggregate_character_limit_exceeded",
    "body_count_limit_exceeded",
    "body_processing_limit_exceeded",
]


@dataclass(frozen=True)
class MessageBodies:
    bodies: list[EmailBody]
    snippet: str | None
    reasons: list[BodyLimitReason]


# Match maximal runs in one pass. Count only invisible characters, never spaces.
_INVISIBLE = "\u00ad\u034f\u200b\u200c\u200d\u2060\ufeff"
_PADDING = re.compile(f"[{_INVISIBLE}][{_INVISIBLE} \t\u00a0]*")


def _clean_html_padding(text: str) -> str:
    def clean(match: re.Match[str]) -> str:
        run = match.group()
        if sum(c in _INVISIBLE for c in run) < 4:
            return run
        if match.start() and text[match.start() - 1].isspace():
            return ""
        return " "

    return _PADDING.sub(clean, text)


class _BodyConverter(MarkdownConverter):
    def process_text(self, el, parent_tags=None):
        # Clean decoded text nodes, leaving URLs and literal code alone.
        text = super().process_text(el, parent_tags)
        if parent_tags and parent_tags.intersection({"pre", "code"}):
            return text
        return _clean_html_padding(text)


def is_plain_placeholder(text: str) -> bool:
    return (
        re.fullmatch(
            r"\s*plain\s+text\s+version\s+not\s+available[.!?]*\s*", text, re.IGNORECASE
        )
        is not None
    )


def _select_snippet(bodies: list[EmailBody]) -> str | None:
    html = fallback = None
    for body in bodies:
        preview = _snippet(body)
        if not preview:
            continue
        if body.mime_type == "text/html":
            html = html or preview
        elif noisy_plain_text(body.content) or is_plain_placeholder(body.content):
            fallback = fallback or preview
        else:
            return preview
    return html or fallback


@dataclass
class _BodyBudget:
    attempts: int = 0
    exceeded: bool = False


def _extract_body_candidates(
    part: EmailMessage, budget: _BodyBudget
) -> Iterator[EmailBody]:
    if _is_attachment(part):
        return
    content_type = part.get_content_type()
    if content_type in {"text/plain", "text/html"}:
        # Count even empty and malformed candidates, across all nested containers.
        if budget.attempts >= MAX_BODY_ATTEMPTS:
            budget.exceeded = True
            return
        budget.attempts += 1
        try:
            content = _decode_text(part)
            if content and content_type == "text/html":
                content = (
                    _BodyConverter(heading_style="ATX", strip=["img"])
                    .convert(content)
                    .strip()
                )
        except ValueError, TypeError, RecursionError, LookupError:
            # A damaged alternative must not discard a readable sibling.
            return
        if content:
            yield EmailBody(
                content,
                "text" if content_type == "text/plain" else "markdown",
                content_type,
                False,
            )
        return
    if content_type == "multipart/related":
        children = list(part.iter_parts())
        if not children:
            return
        start = _normalize_content_id(part.get_param("start"))
        root = next(
            (
                child
                for child in children
                if start and _normalize_content_id(child.get("Content-ID")) == start
            ),
            children[0],
        )
        yield from _extract_body_candidates(root, budget)
    elif content_type == "multipart/alternative":
        for child in part.iter_parts():
            yield from _extract_body_candidates(child, budget)
            if budget.exceeded:
                return
    elif part.get_content_maintype() == "multipart":
        # Keep alternatives together. A later sibling can be a footer.
        fallback = None
        for child in part.iter_parts():
            group = list(
                islice(_extract_body_candidates(child, budget), MAX_BODIES + 1)
            )
            if any(
                b.mime_type == "text/html" or not noisy_plain_text(b.content)
                for b in group
            ):
                yield from group
                return
            fallback = fallback or group
            if budget.exceeded:
                break
        yield from fallback or []


def message_bodies(message: EmailMessage) -> MessageBodies:
    # One extra usable candidate distinguishes exact fit from overflow.
    budget = _BodyBudget()
    bodies = list(islice(_extract_body_candidates(message, budget), MAX_BODIES + 1))
    reasons: list[BodyLimitReason] = []
    if budget.exceeded:
        reasons.append("body_processing_limit_exceeded")
    if len(bodies) > MAX_BODIES:
        bodies.pop()
        reasons.append("body_count_limit_exceeded")
    snippet = _select_snippet(bodies)
    if sum(len(body.content) for body in bodies) > MAX_BODY_CHARS:
        reasons.append("aggregate_character_limit_exceeded")
        # Give short alternatives their full length and share the rest fairly.
        remaining = MAX_BODY_CHARS
        order = sorted(range(len(bodies)), key=lambda i: len(bodies[i].content))
        for position, index in enumerate(order):
            share = remaining // (len(order) - position)
            body = bodies[index]
            if len(body.content) > share:
                bodies[index] = replace(
                    body, content=body.content[:share], truncated=True
                )
            remaining -= len(bodies[index].content)
    return MessageBodies(bodies, snippet, reasons)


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


@dataclass(frozen=True)
class AttachmentResult:
    attachment_id: str
    filename: str | None
    mime_type: str
    status: Literal[
        "ok", "unsupported_mime_type", "decoding_failed", "conversion_failed", "no_text"
    ]
    content: str | None = None
    content_format: Literal["text", "markdown"] | None = None
    truncated: bool = False


def attachment_content(attachment_id: str, part: EmailMessage) -> AttachmentResult:
    if not _is_attachment(part):
        raise ValueError("Missing attachment")
    mime = part.get_content_type()
    filename = part.get_filename()
    metadata = (attachment_id, filename[:1024] if filename else None, mime)
    if mime not in {
        "application/pdf",
        "text/html",
        "text/markdown",
        "text/plain",
        "text/csv",
        "application/csv",
    }:
        return AttachmentResult(*metadata, "unsupported_mime_type")
    if mime == "application/pdf":
        payload = part.get_payload(decode=True)
    else:
        payload = _decode_text(part).encode()
    if not isinstance(payload, bytes) or part.defects:
        return AttachmentResult(*metadata, "decoding_failed")
    if mime in {"application/pdf", "text/html"}:
        try:
            process = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(Path(__file__).with_name("convert.py")),
                    mime,
                ],
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=True,
                env={},
            )
        except subprocess.SubprocessError, OSError:
            return AttachmentResult(*metadata, "conversion_failed")
        payload = process.stdout
    content = payload[:MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore").strip()
    if not content:
        return AttachmentResult(*metadata, "no_text")
    return AttachmentResult(
        *metadata,
        "ok",
        content,
        "markdown"
        if mime in {"application/pdf", "text/html", "text/markdown"}
        else "text",
        len(payload) > MAX_OUTPUT_BYTES,
    )


@dataclass(frozen=True, repr=False)
class DownloadedAttachment:
    filename: str
    mime_type: str
    payload: bytes


def _download_filename(value: str | None) -> str:
    name = (value or "").replace("\\", "/").split("/")[-1]
    name = "".join(
        "_"
        if char in '<>:"|?*' or unicodedata.category(char) in {"Cc", "Cf", "Cs"}
        else char
        for char in name
    ).strip(" .")
    if not name or re.fullmatch(
        r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", name.split(".")[0]
    ):
        return "attachment.bin"
    suffix = Path(name).suffix
    if len(suffix.encode()) > 32:
        suffix = ""
    stem = (
        name.removesuffix(suffix)
        .encode()[: 200 - len(suffix.encode())]
        .decode(errors="ignore")
    )
    return stem + suffix


def original_attachment(part: EmailMessage) -> DownloadedAttachment:
    """Decode a leaf without charset conversion, text normalization or truncation."""
    if (
        not _is_attachment(part)
        or part.is_multipart()
        or part.get_content_maintype() in {"multipart", "message"}
    ):
        raise ValueError("Expected a file attachment")
    encodings = part.get_all("Content-Transfer-Encoding", [])
    encoding = str(encodings[0]).lower().strip() if encodings else "binary"
    if len(encodings) > 1 or encoding not in {
        "7bit",
        "8bit",
        "binary",
        "base64",
        "quoted-printable",
    }:
        raise ValueError("Invalid transfer encoding")
    # The email decoder silently accepts broken escapes and some invalid padding.
    if encoding == "quoted-printable" and re.search(
        r"=(?![0-9a-fA-F]{2}|\r?\n)", part.get_payload()
    ):
        raise ValueError("Malformed quoted-printable")
    if encoding == "base64":
        encoded = part.get_payload().encode("ascii").translate(None, b" \t\r\n")
        if len(encoded) % 4 or encoded.count(b"=") > 2 or b"=" in encoded.rstrip(b"="):
            raise ValueError("Malformed base64")
    payload = part.get_payload(decode=True)
    if (
        not isinstance(payload, bytes)
        or part.defects
        or (encoding == "7bit" and not payload.isascii())
    ):
        raise ValueError("Invalid attachment payload")
    mime = part.get_content_type()
    token = r"[a-z0-9][a-z0-9!#$&^_.+-]{0,126}"
    if (
        not part.get("Content-Type")
        or not re.fullmatch(f"{token}/{token}", mime)
        or part["Content-Type"].defects
    ):
        mime = "application/octet-stream"
    return DownloadedAttachment(_download_filename(part.get_filename()), mime, payload)
