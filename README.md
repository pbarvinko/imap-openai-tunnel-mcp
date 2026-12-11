# IMAP Mail for ChatGPT

A Python 3.14 MCP server that lists mailboxes and searches and reads email for one IMAP account per instance. It uses standard IMAP over certificate-verified TLS. For Yahoo, configure `imap.mail.yahoo.com:993`, the full email address, and a Yahoo app password. [Yahoo IMAP settings](https://help.yahoo.com/kb/imap-settings-sln4075.html)

## Run two accounts with Docker

Run the same [Compose file](compose.yaml) as two projects. Each project starts one IMAP server and one official OpenAI tunnel client. Use a separate tunnel ID for each mailbox so you can connect and control access to each ChatGPT plugin independently.

Create both tunnels in [OpenAI Platform Tunnels](https://platform.openai.com/settings/organization/tunnels) and associate each with its intended ChatGPT workspace or personal context. Creating a tunnel requires **Tunnels Read + Manage**. Running the client and selecting the tunnel require **Tunnels Read + Use**. Use a restricted runtime key with access to the matching tunnel. [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)

```sh
umask 077
cp .env.example .env.alex
cp .env.example .env.sam
```

Edit each file with the matching Yahoo address, app password, tunnel ID, and runtime key. Keep the files private and use single quotes around literal credentials. If you exported any of the same variables in your shell, unset them before starting Compose so it reads the account-specific values from the files.

```sh
docker compose --env-file .env.alex -p imap-alex up -d --build
docker compose --env-file .env.sam -p imap-sam up -d --build
```

The two containers in each project share a network namespace. Set `MCP_BIND_PORT` in the account’s env file to change the internal MCP port from its default of `8000`. The server, health check, and tunnel client use that value. Both projects can use the same port because each pair has its own loopback interface. Compose publishes no ports on the Docker host. Each tunnel client connects outbound to OpenAI, and each IMAP server connects outbound to Yahoo.

`IMAP_HOST`, `IMAP_USERNAME`, and `IMAP_PASSWORD` are required. The TLS port defaults to `993`, and the per-operation socket timeout defaults to 10 seconds. Each provider must support IMAP password or app-password login over implicit TLS.

## Connect each account privately to ChatGPT

Check the containers and tunnel client logs for each project.

```sh
docker compose --env-file .env.alex -p imap-alex ps
docker compose --env-file .env.alex -p imap-alex logs tunnel-client
docker compose --env-file .env.alex -p imap-alex exec tunnel-client tunnel-client doctor --explain
```

While the client is running, open [ChatGPT Plugins](https://chatgpt.com/plugins), choose **Add custom MCP server**, and select **Tunnel**. Choose the matching tunnel, give the plugin a distinct name, select **No authentication** for this private endpoint, and install it. Add each plugin in the account or context intended to use that mailbox. A user who can invoke the plugin can search the mailbox configured for its tunnel, so restrict tunnel and plugin access accordingly. [Add custom MCP server](https://developers.openai.com/api/docs/guides/custom-mcp-server)

## Search mail

`search_mail` searches `INBOX` by default. Call `list_mailboxes` with no arguments to discover the selectable folders returned by IMAP `LIST`. To search another folder, pass its exact `name` as `mailbox`, for example `{"mailbox":"Archive","subject":"invoice"}`. Each search covers one folder.

This example finds recent unread invoices from a known sender in `INBOX`.

```json
{"sender":"@example.com","subject":"invoice","statuses":["UNSEEN"],"since":"2026-12-01","limit":5}
```

Filters combine with AND. `text` uses the mail server’s IMAP `TEXT` matching across headers and body. Date filters use the server’s internal message date, with an inclusive `since` and exclusive `before`. Empty arguments return up to 25 recent messages by UID. `limit` can be 1–100. The response includes the mailbox, `uid_validity`, overall match count, and selected message headers. A message deleted between search and fetch may be absent from `messages`.

Search uses `EXAMINE`, `UID SEARCH`, and `UID FETCH` with `BODY.PEEK[HEADER.FIELDS …]` to download only the selected headers. Non-ASCII filters require `ENABLE` and `UTF8=ACCEPT` from the IMAP server.

## Read email

Pass the exact `mailbox`, `uid_validity`, and UID values returned by `search_mail`. If the UIDVALIDITY changed, search the mailbox again to get fresh references.

| Tool | Example arguments |
| --- | --- |
| `get_email_by_id` | `{"mailbox":"Archive","uid_validity":42,"uid":123}` |
| `bulk_get_emails_by_id` | `{"mailbox":"Archive","uid_validity":42,"uids":[123,124]}` |

Both tools return headers, a parsed plain-text or Markdown body, and attachment metadata. They open the mailbox read-only and use `BODY.PEEK[]`, which preserves unread status. Each message can be up to 5 MiB including attachments. Body text is capped at 20,000 characters, and attachment metadata is capped at 100 entries per message. The response indicates when either output is truncated. Bulk reads accept up to 10 UIDs from one mailbox, return results in request order, and report a reason for each failed UID.

After deploying a new version, refresh the tools in your existing ChatGPT plugin.

## Logs

Set `MCP_LOG_LEVEL` in the account’s env file to change the server log level from `INFO`. Use the same variable when running the server directly.

The server writes to stderr in Brixley’s format. Each line starts with the timestamp, level, and logger name. Application events use a JSON message. `server_starting` records the bind address and port. `tool_execution_started` and `tool_execution_completed` share a generated `trace_id` for each call. Completion events include elapsed milliseconds, the outcome, and applicable result counts or failure codes. Unexpected failures record the exception type. Application events omit credentials, tool arguments, mailbox names, UIDs, message contents, and raw exception text.

```sh
docker compose --env-file .env.alex -p imap-alex logs -f imap-mcp
```

## Local development

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install -e .
ruff check src tests
ruff format --check src tests
.venv/bin/python -m unittest discover -s tests -v
```

Run `ruff format src tests` to apply formatting. If Ruff is unavailable on your PATH, install the dev extra with `.venv/bin/python -m pip install -e '.[dev]'` and use `.venv/bin/ruff`.

To run without Docker, export the account’s `IMAP_*` values and start `.venv/bin/imap-mcp`. It binds to `127.0.0.1:8000` by default. Override the port with `MCP_BIND_PORT`. An MCP client or [MCP Inspector](https://modelcontextprotocol.io/docs/tools/inspector) can connect using Streamable HTTP at `/mcp`.
