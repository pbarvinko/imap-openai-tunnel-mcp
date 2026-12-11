"""Configuration shared by the MCP server and its container health check."""

import logging
import os


def get_bind_port() -> int:
    try:
        port = int(os.getenv("MCP_BIND_PORT") or "8000")
    except ValueError:
        raise ValueError("MCP_BIND_PORT must be an integer from 1 to 65535.") from None
    if not 1 <= port <= 65535:
        raise ValueError("MCP_BIND_PORT must be an integer from 1 to 65535.")
    return port


def get_log_level() -> str:
    level = os.getenv("MCP_LOG_LEVEL", "").strip().upper() or "INFO"
    if level not in logging.getLevelNamesMapping():
        raise ValueError(
            "MCP_LOG_LEVEL must be a valid Python log level, such as DEBUG, INFO, or WARNING."
        )
    return level
