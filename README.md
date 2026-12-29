# IMAP Mail MCP Server

A Model Context Protocol (MCP) server that connects one IMAP account to ChatGPT through an OpenAI Secure MCP Tunnel. It lists folders, searches mail, reads messages and attachments, and moves messages between folders.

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
- **IMAP over verified TLS** uses certificate-verified `IMAP4_SSL`. Reads use `EXAMINE` and `BODY.PEEK` to preserve unread status. Only `move_message` opens a writable source and may create a destination.
- **Scoped message references:** Reading a message requires the `mailbox`, `uid_validity`, and `uid` returned by search. If `UIDVALIDITY` changes, the server aborts before fetching so stale UIDs cannot read the wrong message.
- **Input validation and prompt-injection mitigations:** Search filters and mailbox names reject control characters and escape IMAP quoted strings. HTML-to-Markdown conversion strips `<img>` tags to prevent tracking-pixel or markdown-image exfiltration, and MCP server instructions mark mailbox names and email content as untrusted data.
- **Bounded resource usage:** Code enforces limits on query length (512 characters), search page size (1 to 100), bulk reads (up to 10 UIDs), message size (5 MiB per bulk item, 20 MiB for single reads), body alternatives (4 sharing 30,000 characters per message), attachment metadata (100 entries), and concurrent IMAP operations (4).
- **Redacted operational logs:** Credentials stay in runtime environment variables and are excluded from object `repr` and logs. Structured JSON logs on stderr record only trace IDs, timings, counts, and failure codes, omitting credentials, mailbox names, search terms, UIDs, email content, and raw exception text.

## Available tools

| Tool | Purpose |
| --- | --- |
| `list_mailboxes` | Lists selectable folders returned by IMAP `LIST`. |
| `search_mail` | Searches one mailbox (default `INBOX`) by sender, recipient, subject, body/header text, flags (`UNSEEN`, `SEEN`, `ANSWERED`, `UNANSWERED`, `FLAGGED`, `UNFLAGGED`), or internal date (`since`, `before`, `on`). Returns up to 100 matching message headers, `uid_validity`, and UIDs. |
| `get_email_by_id` | Reads headers, plain-text and Markdown alternatives, and attachment metadata for one message. |
| `bulk_get_emails_by_id` | Reads up to 10 messages from one mailbox in request order and reports per-UID failures (`not_found`, `too_large`, `invalid_message`). |
| `get_attachment` | Reads an attachment using explicit `mailbox`, `uid_validity`, `uid` and `attachment_id` (for example `part:2`). |
| `download_attachment` | Returns one original file up to 5 MiB using the same four required identifiers as `get_attachment`. |
| `move_message` | Moves 1–100 `uids` using explicit `source_mailbox`, source `uid_validity` and `destination_mailbox`. Creates a missing destination. |

**Response schema change.** In both single and bulk reads, `bodies` replaces `body`. Each entry has `content`, `content_format`, `mime_type` and `truncated`. Alternatives appear in MIME order and may repeat or complement each other. An empty array means no usable body. HTML conversion removes repeated invisible padding. Snippets favor genuine plain text and fall back to HTML for CSS-heavy text or the known plain-text placeholder.

A read can succeed with `bodies_truncated: true`. Inspect `body_limit_reasons` for one or more codes. Complete results have an empty list.

- `body_processing_limit_exceeded` means a further plain-text or HTML candidate went unexamined after 16 attempts, including empty or malformed parts. Its usefulness is unknown.
- `body_count_limit_exceeded` means additional alternatives were omitted after the first four.
- `aggregate_character_limit_exceeded` means the retained alternatives exceeded 30,000 characters combined. Shorter entries use only what they need and longer entries share the remaining characters. Each shortened entry has `truncated: true`.

Search and message reads include `cc`, `in_reply_to`, `references`, `bcc`, `delivered_to`, a preview of up to 300 characters and optional `bulk_headers` containing available `list_id`, `list_unsubscribe`, `precedence`, `auto_submitted` and `feedback_id` values. HTML previews keep link labels and table values while omitting web link destinations, layout separators and common standalone newsletter controls before truncation. Full bodies retain their Markdown formatting. Search previews start with 4 KiB of the MIME body and expand to 32 KiB for missing, short or CSS-heavy previews. Previews can still be incomplete. Read the full message before relying on details absent from the preview. Search fetches up to 16 KiB of selected headers per message. If those fields omit a multipart boundary or a text message’s transfer encoding, one batched read checks the first 16 KiB of each affected message’s headers before parsing previews.

Attachment reads fetch the selected MIME section (up to 20 MiB before transfer decoding). If the server returns identical payload and MIME header bytes, the adapter retries once using the full message (up to 20 MiB) and extracts the same part locally. Use a single-message read to discover attachments when a bulk item exceeds 5 MiB. For `get_attachment`, PDF conversion uses pdfplumber to detect ruled tables and larger headings. PDF text, HTML and Markdown return Markdown. Plain text and CSV return text. Output is capped at 100,000 UTF-8 bytes with a `truncated` flag. Check `status` for unsupported types, MIME decoding failures, conversion failures or documents without extractable text.

For [original downloads](docs/download-original-attachments.md), ask for the file itself, for example “Give me the original invoice PDF.” The server returns a single embedded binary resource. A client with programmatic blob access and file output can decode it, save it and offer a download link. The resource URI is a label, not a public URL. The server stores no files. After deployment refresh the connector to discover the new tool.

Downloads preserve the bytes after MIME transfer decoding, even when text conversion fails. Ordinary file attachments of any format are supported up to 5 MiB decoded. Larger files fail without truncation. Attached messages and multipart containers are unsupported. For several files, request each independently and keep successful downloads if another fails.

Moves are always exposed and require native IMAP MOVE. Use the exact source reference from search and a nonblank destination path of up to 100 characters. Folder creation requires a usable mailbox listing. Results group source UIDs into `moved_uids`, `failed_uids` and `uncertain_uids`. The server uses COPYUID to confirm destination UIDs and UIDVALIDITY. Without mappings, the server reports success when MOVE returns OK and a follow-up source search confirms disappearance. The `failures` list distinguishes missing messages, rejected moves and messages still in the source. Check both folders before retrying uncertain outcomes. To reverse a move, use the new destination references as the source.

For non-ASCII filters, the adapter uses `UTF8=ACCEPT` when advertised with `ENABLE` and confirmed by the server. Otherwise, when the extensions are unavailable, it sends `UID SEARCH CHARSET UTF-8` with literal search strings. Support for that charset depends on the server.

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

Both services use the `latest` image tag by default. To pin either image before starting, uncomment its tag in the account env file and choose a published version.

```sh
docker compose --env-file .env.alex -p imap-alex up -d
```

For development, use the local checkout. Use the same two Compose files for subsequent development commands.

```sh
docker compose -f compose.yaml -f compose.dev.yaml --env-file .env.alex -p imap-alex-dev up -d --build
```

To run a second account, create a second env file (such as `.env.sam`) with its own tunnel ID and start a separate Compose project (`-p imap-sam`). Both projects can use the default port `8000` because each pair has its own loopback interface.

### 3. Verify health and tunnel status

```sh
docker compose --env-file .env.alex -p imap-alex ps
docker compose --env-file .env.alex -p imap-alex logs --tail=50 imap-mcp tunnel-client
docker compose --env-file .env.alex -p imap-alex exec tunnel-client tunnel-client doctor --explain
```

Both services log warnings and errors by default, so a healthy startup can be quiet. Use `doctor --explain` to check the tunnel. To see startup messages, set `MCP_LOG_LEVEL=INFO` and `TUNNEL_LOG_LEVEL=info` in the account env file and run the same `up -d` command again.

Compose waits for the server health check during startup. After a Docker daemon restart, the tunnel client may start first. It retries refused MCP connections for up to 120 seconds and proceeds as soon as initialization succeeds. If the wait expires, the process can stay running but unready. Once the server is healthy, run `docker compose --env-file .env.alex -p imap-alex restart tunnel-client`.

### 4. Connect to ChatGPT

1. Open [ChatGPT Plugins](https://chatgpt.com/plugins) and select **Add custom MCP server**.
2. Choose **Tunnel**, select the matching tunnel, and give the plugin a distinct name.
3. Choose **No authentication** for this private tunnel endpoint and install it.

Anyone who can invoke the plugin can search and read the mailbox configured for its tunnel, so restrict tunnel and plugin access to the intended workspace or personal context. After deploying a new version, refresh the tools in your existing ChatGPT plugin. See [Add custom MCP server](https://developers.openai.com/api/docs/guides/custom-mcp-server) for details.

## Configuration

These defaults apply to Compose. Leave optional overrides commented out to use them. If an existing env file sets `MCP_LOG_LEVEL=INFO`, remove that line to use the new warning threshold. A standalone Python server still defaults to `INFO`.

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `IMAP_HOST` | Yes | | IMAP server hostname (printable ASCII). |
| `IMAP_USERNAME` | Yes | | IMAP login username (printable ASCII). |
| `IMAP_PASSWORD` | Yes | | IMAP password or app password (printable ASCII). |
| `IMAP_PORT` | No | `993` | Implicit TLS IMAP port (`1` to `65535`). |
| `IMAP_TIMEOUT_SECONDS` | No | `10` | Per-operation socket timeout in seconds. |
| `MCP_BIND_PORT` | No | `8000` | Loopback port used by `imap-mcp`, the health check, and `tunnel-client`. |
| `MCP_LOG_LEVEL` | No | `WARNING` | Python log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `CONTROL_PLANE_TUNNEL_ID` | Yes (Docker) | | OpenAI tunnel ID for `tunnel-client`. |
| `CONTROL_PLANE_API_KEY` | Yes (Docker) | | Restricted OpenAI runtime key for `tunnel-client`. |
| `MCP_STARTUP_WAIT_TIMEOUT` | No | `120s` | Maximum wait for the MCP server during tunnel startup. |
| `TUNNEL_LOG_LEVEL` | No | `warn` | Tunnel client verbosity (`debug`, `info`, `warn`). Compose passes this as `LOG_LEVEL` with the required `LOG_FORMAT=struct-text`. |
| `IMAP_MCP_IMAGE_TAG` | No | `latest` | Server image tag, for example `5`. |
| `TUNNEL_CLIENT_IMAGE_TAG` | No | `latest` | OpenAI tunnel client image tag, for example `v0.0.23`. |

Docker rotates each container's `json-file` logs at 10 MiB and retains up to three files per container, including the active file. Rotation is independent of the application log levels.

## Upgrade or roll back a deployment

Restarting existing containers does not fetch new images. To update both services, pull and apply the configured tags using the same project name. For a reproducible rollback, set both image tags to known working versions first. Leaving either tag unset selects `latest` for that service.

```sh
docker compose --env-file .env.alex -p imap-alex pull
docker compose --env-file .env.alex -p imap-alex up -d
```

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

## Container releases

[VERSION](VERSION) tracks the last allocated container release number. To build a local image tagged with that number for your machine's architecture, run:

```sh
scripts/build-docker.sh
```

### Publish from GitHub Actions

CI runs Ruff, the Python 3.14 fixture suite and a local Docker build for pull requests and pushes to `main`. Publishing is manual.

1. Open **Actions → Release → Run workflow** and select `main`.
2. Leave **resume** empty for a new release. Run the workflow once.
3. Check the generated GitHub Release for the image tag and digest.

The workflow repeats CI before publishing. It increments `VERSION`, pushes the commit and tag together, builds the tagged source for Linux amd64 and arm64, verifies the numbered image and promotes its digest to `:latest`. For example, starting from `5` produces Git tag `v6` and image `ghcr.io/pbarvinko/imap-openai-tunnel-mcp:6`. The Python package version is independent.

If the run fails, check whether the new Git tag exists on GitHub. If it does, start a **new run** on `main` with that tag in **resume** (for example, `v6`). This reuses a verified image and skips an existing GitHub Release. Older tags cannot replace a newer `:latest`. If no tag was pushed, fix the failure and start a new run with **resume** empty. Re-running an old job after `main` advances fails the commit check.

From a terminal, run `gh workflow run release.yml --ref main` to start a release or append `-f resume=v6` to resume an existing tag.

### Release authentication

1. Install a private GitHub App on this repository only. Grant **Contents → Read and write** and leave other permissions at their defaults. No webhook is needed.
2. In **Settings → Environments**, restrict the `release` environment to the branch `main`. Store the App client ID as the environment variable `RELEASE_APP_CLIENT_ID` and the complete PEM private key as the environment secret `RELEASE_APP_PRIVATE_KEY`.
3. Give the App **Always allow** bypass on the pull request ruleset only. Keep force-push and deletion protection in a separate ruleset with no bypass.
4. For an existing GHCR package, check **Package settings → Manage Actions access** and grant this repository **Write** access if needed.

Only the publishing job uses the environment. Checkout authenticates Git with a short-lived App token so the release script can push the version commit and tag together. The built-in `GITHUB_TOKEN` handles GHCR and GitHub Releases.

### Local container publishing fallback

Actions publishes to `ghcr.io/<owner>/<repository>` using the lowercase repository path. The source URL retains the original capitalization. Outside Actions, the script defaults to `pbarvinko/imap-openai-tunnel-mcp` on GitHub.com. To target a different package locally, set `GITHUB_REPOSITORY=owner/repository`. The destination must already have the previous release as `:latest` when `VERSION` is nonzero.

Starting a new release locally requires Git credentials permitted to push directly to `main`. A PR-only administrator bypass is insufficient. Use the workflow command above with ordinary contributor credentials.

Avoid running this command while an Actions release is pending or running. It publishes the container only. To add the GitHub Release afterward, use **resume** with the published tag in Actions.

Use a clean `main` checkout synced with `origin/main`, Git push access, and a Docker Buildx builder that supports `linux/amd64` and `linux/arm64`. Sign in to GHCR using an account with package write access and a classic PAT with `write:packages`:

```sh
docker login ghcr.io -u pbarvinko
scripts/build-and-push-image.sh
```

Use the PAT at Docker's password prompt. The release script increments `VERSION`, pushes the commit and Git tag together, and builds from that tagged source. It publishes the numbered image first, then points `:latest` at the same digest. Run one release or retry at a time.

If publication is interrupted after the tag is created, retry that release. Fetch the tag first if resuming from another checkout.

```sh
scripts/build-and-push-image.sh --resume v1
```

GHCR creates the package as private on first push. To enable anonymous pulls, open the package's settings and set its visibility to **Public**. GitHub makes this a permanent change. The image contains the server code, and deployments supply their own IMAP and tunnel credentials at runtime. See [GHCR publishing](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry) and [package visibility](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility).

## Maintainer guides

- [IMAP implementation decisions](docs/imap-implementation-knowledge.md) cover message identity, read limits, move outcomes and verification.
- [Yahoo IMAP compatibility](docs/yahoo-imap-compatibility.md) connects observed failures to protocol workarounds and regression tests.
- [Mail content extraction](docs/mail-content-extraction.md) explains MIME selection, preview quality and conversion.
- [Original attachment delivery](docs/download-original-attachments.md) records transfer experiments, size limits and client requirements.
- [Yahoo live test scenarios](docs/yahoo-live-test-scenarios.md) describe read-only checks with synthetic fixtures.
- [Security hardening](docs/security-hardening.md) separates current trust boundaries from proposed controls.

## Contributing

Contributions are welcome. Keep these guidelines in mind when opening a pull request:

- Use verified TLS and loopback-only binding. Keep reads on `EXAMINE` and `BODY.PEEK`. Restrict writes to the move operation.
- Keep generic IMAP behavior as the baseline; isolate any provider-specific logic behind confirmed provider behavior.
- Never log credentials, mailbox names, search terms, UIDs, message content, or raw exception messages.
- Write unit tests with local fixtures and synthetic mail/credentials in `tests/`; do not add live network calls to the automated test suite.
- Run `ruff check src tests`, `ruff format --check src tests`, and `.venv/bin/python -m unittest discover -s tests -v` before submitting changes.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
