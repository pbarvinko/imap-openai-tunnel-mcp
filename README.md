# IMAP Mail MCP Server

A security-first, read-only Model Context Protocol (MCP) server that connects an IMAP email account to ChatGPT through an OpenAI Secure MCP Tunnel. It lists folders, searches messages, and reads message bodies and attachment metadata without exposing inbound ports, modifying mail, or changing unread status.

## How it works

Each deployment runs one IMAP account as a pair of Docker containers defined in [compose.yaml](compose.yaml):

```text
ChatGPT <---> OpenAI Tunnel <=== outbound === [ tunnel-client ]
                                                     |
                                            shared 127.0.0.1
                                                     |
IMAP Provider <--- TLS (993) --- [ imap-mcp (Streamable HTTP /mcp) ]
```

Both containers share a single loopback network namespace (`network_mode: service:imap-mcp`). `tunnel-client` connects outbound to OpenAI, and `imap-mcp` connects outbound to your IMAP provider over TLS. To connect multiple email accounts, run separate Compose projects so each mailbox has its own tunnel, container pair, and access boundary in ChatGPT.

## Security design

- **Zero exposed ports:** `tunnel-client` establishes an outbound connection to OpenAI, and `compose.yaml` publishes no host ports. You do not need to open firewall ports or expose an HTTP endpoint to the internet.
- **Loopback-only binding and Host validation:** `imap-mcp` always binds to `127.0.0.1` and enforces loopback `Host` header validation (`TransportSecuritySettings`) against DNS rebinding.
- **Hardened container runtime:** `imap-mcp` runs as a non-root user (`10001:10001`) with a read-only root filesystem (`read_only: true`), all Linux capabilities dropped (`cap_drop: [ALL]`), and `no-new-privileges:true`.
- **Read-only IMAP over verified TLS:** Connections use certificate-verified `IMAP4_SSL`, open mailboxes with `EXAMINE`, and read with `BODY.PEEK`. The server exposes no write, delete, move, or flag-mutation tools, and unread messages stay unread.
- **Scoped message references:** Reading a message requires the `mailbox`, `uid_validity`, and `uid` returned by search. If `UIDVALIDITY` changes, the server aborts before fetching so stale UIDs cannot read the wrong message.
- **Input validation and prompt-injection mitigations:** Search filters and mailbox names reject control characters and escape IMAP quoted strings. HTML-to-Markdown conversion strips `<img>` tags to prevent tracking-pixel or markdown-image exfiltration, and MCP server instructions mark mailbox names and email content as untrusted data.
- **Bounded resource usage:** Code enforces limits on query length (512 characters), search page size (1 to 100), bulk reads (up to 10 UIDs), message size (5 MiB), body length (20,000 characters), attachment metadata (100 entries), and concurrent IMAP operations (4).
- **Redacted operational logs:** Credentials stay in runtime environment variables and are excluded from object `repr` and logs. Structured JSON logs on stderr record only trace IDs, timings, counts, and failure codes, omitting credentials, mailbox names, search terms, UIDs, email content, and raw exception text.

## Available tools

| Tool | Purpose |
| --- | --- |
| `list_mailboxes` | Lists selectable folders returned by IMAP `LIST`. |
| `search_mail` | Searches one mailbox (default `INBOX`) by sender, recipient, subject, body/header text, flags (`UNSEEN`, `SEEN`, `ANSWERED`, `UNANSWERED`, `FLAGGED`, `UNFLAGGED`), or internal date (`since`, `before`, `on`). Returns up to 100 matching message headers, `uid_validity`, and UIDs. |
| `get_email_by_id` | Reads headers, a plain-text or Markdown body, and attachment metadata for one message. |
| `bulk_get_emails_by_id` | Reads up to 10 messages from one mailbox in request order and reports per-UID failures (`not_found`, `too_large`, `invalid_message`). |

Non-ASCII search filters require an IMAP server that supports `ENABLE` and confirms `UTF8=ACCEPT`.

## Quick start with Docker

### Prerequisites

- Docker with Docker Compose
- An IMAP account with password or app-password login over implicit TLS (for Yahoo Mail, use `imap.mail.yahoo.com:993`, your full email address, and a [Yahoo app password](https://help.yahoo.com/kb/imap-settings-sln4075.html))
- An OpenAI tunnel and restricted runtime key from [OpenAI Platform Tunnels](https://platform.openai.com/settings/organization/tunnels) (creating a tunnel requires **Tunnels Read + Manage**; running the client requires **Tunnels Read + Use**; see [Secure MCP Tunnels](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels))

### 1. Create an account env file

```sh
umask 077
cp .env.example .env.alex
```

Fill in `.env.alex` with the account's IMAP credentials, tunnel ID, and runtime key. Use single quotes around literal credentials and keep the file private. If any of the same variables are exported in your shell, unset them before starting Compose so Compose reads from the env file.

### 2. Start the containers

```sh
docker compose --env-file .env.alex -p imap-alex up -d --build
```

To run a second account, create a second env file (such as `.env.sam`) with its own tunnel ID and start a separate Compose project (`-p imap-sam`). Both projects can use the default port `8000` because each pair has its own loopback interface.

### 3. Verify health and tunnel status

```sh
docker compose --env-file .env.alex -p imap-alex ps
docker compose --env-file .env.alex -p imap-alex logs -f imap-mcp
docker compose --env-file .env.alex -p imap-alex exec tunnel-client tunnel-client doctor --explain
```

### 4. Connect to ChatGPT

1. Open [ChatGPT Plugins](https://chatgpt.com/plugins) and select **Add custom MCP server**.
2. Choose **Tunnel**, select the matching tunnel, and give the plugin a distinct name.
3. Choose **No authentication** for this private tunnel endpoint and install it.

Anyone who can invoke the plugin can search and read the mailbox configured for its tunnel, so restrict tunnel and plugin access to the intended workspace or personal context. After deploying a new version, refresh the tools in your existing ChatGPT plugin. See [Add custom MCP server](https://developers.openai.com/api/docs/guides/custom-mcp-server) for details.

## Configuration

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `IMAP_HOST` | Yes | | IMAP server hostname (printable ASCII). |
| `IMAP_USERNAME` | Yes | | IMAP login username (printable ASCII). |
| `IMAP_PASSWORD` | Yes | | IMAP password or app password (printable ASCII). |
| `IMAP_PORT` | No | `993` | Implicit TLS IMAP port (`1` to `65535`). |
| `IMAP_TIMEOUT_SECONDS` | No | `10` | Per-operation socket timeout in seconds. |
| `MCP_BIND_PORT` | No | `8000` | Loopback port used by `imap-mcp`, the health check, and `tunnel-client`. |
| `MCP_LOG_LEVEL` | No | `INFO` | Python log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `CONTROL_PLANE_TUNNEL_ID` | Yes (Docker) | | OpenAI tunnel ID for `tunnel-client`. |
| `CONTROL_PLANE_API_KEY` | Yes (Docker) | | Restricted OpenAI runtime key for `tunnel-client`. |

## Local development

Python 3.14 is required.

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
```

Run checks and tests:

```sh
ruff check src tests
ruff format --check src tests
.venv/bin/python -m unittest discover -s tests -v
```

Use `ruff format src tests` to apply formatting. If `ruff` is not on your `PATH`, run `.venv/bin/ruff`.

To run the server without Docker, export `IMAP_HOST`, `IMAP_USERNAME`, and `IMAP_PASSWORD`, then start `.venv/bin/imap-mcp`. It serves Streamable HTTP at `http://127.0.0.1:8000/mcp` for local testing with an MCP client or [MCP Inspector](https://modelcontextprotocol.io/docs/tools/inspector).

## Contributing

Contributions are welcome. Keep these guidelines in mind when opening a pull request:

- Keep all tools read-only (`EXAMINE`, `BODY.PEEK`, verified TLS) and preserve loopback-only binding.
- Keep generic IMAP behavior as the baseline; isolate any provider-specific logic behind confirmed provider behavior.
- Never log credentials, mailbox names, search terms, UIDs, message content, or raw exception messages.
- Write unit tests with local fixtures and synthetic mail/credentials in `tests/`; do not add live network calls to the automated test suite.
- Run `ruff check src tests`, `ruff format --check src tests`, and `.venv/bin/python -m unittest discover -s tests -v` before submitting changes.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
