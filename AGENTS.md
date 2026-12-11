# IMAP MCP repository guidance

## Runtime invariants

- Run one IMAP account per server instance. Keep each account’s MCP server and tunnel client on their shared Docker loopback with zero host port mappings. See [README.md](README.md) for deployment.
- Keep the current tools read-only. Use certificate-verified IMAP TLS, open mailboxes with `EXAMINE`, and use `BODY.PEEK` to preserve unread status.
- Default searches to `INBOX`. Scope each message reference to its mailbox, UIDVALIDITY, and UID. Check UIDVALIDITY before fetching a referenced message.
- Enforce input, batch, fetch, and output limits in code. Keep generic IMAP behavior as the baseline and isolate any provider-specific handling behind confirmed provider behavior.
- Keep credentials in runtime configuration. Log operational counts and stable failure reasons without credentials, mailbox names, UIDs, search terms, email content, or raw exception text.

## Tool metadata and tests

- Keep each tool description and input schema focused on that tool’s inputs, behavior, and outputs. Put tool sequencing and cross-tool instructions in the shared MCP server instructions.
- Exercise public adapter behavior or MCP endpoints with local fixtures. Use synthetic mail and credentials. Run live Yahoo or tunnel checks separately from the automated suite.
- Use Python 3.14. Run `ruff check src tests`, `ruff format --check src tests`, and `.venv/bin/python -m unittest discover -s tests -v` before handing off changes.
