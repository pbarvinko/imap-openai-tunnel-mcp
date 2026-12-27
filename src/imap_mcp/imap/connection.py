"""Configure and manage verified TLS sessions and safe adapter errors."""

import imaplib
import math
import os
import re
import ssl
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TRANSPORT_ERRORS = (OSError, imaplib.IMAP4.abort)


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


@dataclass(slots=True)
class _ConnectionState:
    """Let operations that handle errors locally inform session cleanup."""

    transport_failed: bool = False

    def note_failure(self, exc: Exception) -> None:
        if isinstance(exc, _TRANSPORT_ERRORS):
            self.transport_failed = True


@contextmanager
def _connection(
    settings: ImapSettings, *, state: _ConnectionState | None = None
) -> Iterator[imaplib.IMAP4_SSL]:
    client = None
    if state is None:
        state = _ConnectionState()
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
    except _TRANSPORT_ERRORS:
        state.transport_failed = True
        raise ImapError(
            "The IMAP connection failed or timed out.", reason="transport_error"
        ) from None
    except imaplib.IMAP4.error:
        raise ImapError(
            "The IMAP server could not complete the request.", reason="protocol_error"
        ) from None
    finally:
        if client is not None:
            if not state.transport_failed:
                with suppress(OSError, imaplib.IMAP4.error):
                    client.logout()
            with suppress(OSError):
                client.shutdown()
