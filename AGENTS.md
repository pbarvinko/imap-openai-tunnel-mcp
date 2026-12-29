# Repository instructions

## Essential context

- Single-account Streamable HTTP MCP server (`src/imap_mcp/`) exposing IMAP mailbox listing, search, message moves, and email and attachment retrieval to ChatGPT via OpenAI’s tunnel client (`compose.yaml`, [README.md](README.md)).
- Requires Python 3.14 (`pyproject.toml`: `requires-python = ">=3.14,<3.15"`); source uses Python 3.14 syntax (such as unparenthesized multi-exception `except` clauses).
- Entry point: `imap_mcp.server:main` (`imap-mcp` script).

## Setup and commands

Run all commands from the repository root:

- **Create environment:** `python3.14 -m venv .venv && .venv/bin/python -m pip install -e .` (use `'.[dev]'` if `ruff` is not on `PATH`, then invoke `.venv/bin/ruff`).
- **Lint & format check (read-only):** `ruff check src tests` and `ruff format --check src tests`
- **Format (modifies files):** `ruff format src tests`
- **Full test suite (local fixtures, no network):** `.venv/bin/python -m unittest discover -s tests -v`
- **Targeted test:** `.venv/bin/python -m unittest tests.test_search.<TestClass>.<test_method> -v`
- **Run locally:** export `IMAP_HOST`, `IMAP_USERNAME`, and `IMAP_PASSWORD`, then run `.venv/bin/imap-mcp` (binds `127.0.0.1:8000` by default; override port with `MCP_BIND_PORT`).

## Change-specific validation

- Before handing off code or test changes, run `ruff check src tests`, `ruff format --check src tests`, and `.venv/bin/python -m unittest discover -s tests -v`.
- Exercise public adapter behavior or MCP HTTP endpoints with local fixtures and synthetic mail/credentials in `tests/test_search.py`. Keep live Yahoo or tunnel checks separate from the automated suite.
- For deployment changes (`Dockerfile`, `compose.yaml`), preserve loopback-only binding, zero host port mappings, and `network_mode: service:imap-mcp` between `imap-mcp` and `tunnel-client`.

## Project-specific conventions and pitfalls

- **IMAP over verified TLS:** Only `move_message` can select a writable source and create a destination. Keep reads read-only (`readOnlyHint=True`). Use certificate-verified `IMAP4_SSL`, open mailboxes with `EXAMINE` (`select(..., readonly=True)`), and fetch with `BODY.PEEK` to preserve unread status (`src/imap_mcp/imap/`).
- **Message scoping:** Default searches to `INBOX`. Scope message references to `(mailbox, uid_validity, uid)` and check `UIDVALIDITY` before fetching.
- **Limits & concurrency:** Enforce input, batch, fetch, and output limits in code (`src/imap_mcp/imap/`, `src/imap_mcp/message.py`), and keep IMAP tool concurrency bounded (`MAX_CONCURRENT_REQUESTS` in `src/imap_mcp/server.py`).
- **Generic IMAP baseline:** Keep standard IMAP behavior as the baseline and isolate any provider-specific handling behind confirmed provider behavior.
- **Loopback host constraint:** `imap-mcp` always binds to `127.0.0.1` (`BIND_HOST` in `src/imap_mcp/server.py`), matching `TransportSecuritySettings.allowed_hosts`.
- **ASCII login & UTF-8 search:** `imaplib` authenticates in ASCII before `ENABLE`, so `IMAP_HOST`, `IMAP_USERNAME`, and `IMAP_PASSWORD` must be printable ASCII. Confirm `UTF8=ACCEPT` via the `ENABLED` untagged response before using UTF-8 session mode. When either extension is unavailable, use `UID SEARCH CHARSET UTF-8` with synchronizing literals and keep mailbox names in modified UTF-7 (`src/imap_mcp/imap/`).
- **Log & error redaction:** Keep credentials in runtime configuration. Log only operational counts and stable failure reasons via `EventLogger`—never credentials, mailbox names, UIDs, search terms, email content, or raw exception text (`src/imap_mcp/server.py`, `src/imap_mcp/operational_logging.py`).
- **Tool metadata:** Keep each tool’s description and schema focused on its own inputs, behavior, and outputs. Put cross-tool sequencing and untrusted-data guidance in the shared `MCPServer` `instructions` (`src/imap_mcp/server.py`).

## Preserve implementation knowledge

Before changing behavior, read the relevant decision and trace the named tests in [tests/test_search.py](tests/test_search.py).

- For protocol handling, limits, moves or MCP behavior, consult [IMAP implementation decisions](docs/imap-implementation-knowledge.md).
- For search, folder discovery and section fetching, consult [Yahoo IMAP compatibility](docs/yahoo-imap-compatibility.md).
- For MIME parsing, previews and files, consult [mail content extraction](docs/mail-content-extraction.md) and [original attachment delivery](docs/download-original-attachments.md).

When a new provider behavior or regression changes a decision, update the relevant guide with the symptom, observed evidence, trade-offs, remaining uncertainty and regression test. Preserve existing finding IDs. Use synthetic examples and keep real mailbox references, payloads and raw responses out of the repository.

Distinguish local fixtures, direct provider checks, temporary handlers and deployed connector results. Follow [Yahoo live test scenarios](docs/yahoo-live-test-scenarios.md) for separate live verification.

## Boundaries and approval requirements

- Run one IMAP account per server instance on a shared Docker loopback with zero host port mappings; do not bind `imap-mcp` to non-loopback interfaces.
- Keep account env files (`.env.*` other than `.env.example`) out of version control and never run live IMAP or tunnel calls inside automated tests.

## Release automation

- CI checks Python 3.14, Ruff, local fixtures and a single-platform Docker build. The manual Release workflow reuses CI and delegates integer version allocation, atomic Git pushes and GHCR publication to `scripts/build-and-push-image.sh`.
- Only the publishing job uses the main-only `release` environment. Use the release App token for Git pushes and the built-in `GITHUB_TOKEN` for GHCR and GitHub Releases. Keep App credentials out of CI.
- Keep `VERSION`, Git tag `vN` and image tag `:N` aligned. Preserve digest verification and historical retry protection. Follow the [release recovery instructions](README.md#publish-from-github-actions) after an interrupted push.
- Check workflow edits with `actionlint`. Use isolated Git repositories and simulated registry commands for release tests. Running the real publishing script changes remote Git and GHCR state.
