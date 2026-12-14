# Security hardening for a private IMAP mailbox

Investigation and proposed work, 12 December 2026. Scope is one owner, one Yahoo mailbox, and one private ChatGPT plugin. The recommendations also apply to generic IMAP providers. The controls below are proposals. The review covered repository code and published documentation, without inspecting live account settings or testing the tunnel.

## Decision

Keep the two containers. Prioritize a locally enforced limit on cumulative disclosure, independent alerts, and a way to suspend access. Offer folder restrictions and temporary access for owners who can accept a narrower workflow. Defer a separate OAuth gateway for this single-user deployment.

The design assumes an attacker may be able to issue any tool call that a linked ChatGPT client can issue. This covers a stolen active session, compromise of infrastructure able to use an existing grant, and some consequences of malicious instructions embedded in email. It makes no claim about the relative likelihood of a breach at OpenAI, Yahoo, or the local host.

## Current trust boundaries

- [Compose](../compose.yaml) publishes no host ports. The tunnel client connects outbound to OpenAI and shares the MCP container's network namespace. The endpoint listens on loopback. The runtime key authenticates the tunnel client to OpenAI. The [setup instructions](../README.md) select no application authentication. The server therefore trusts callers reaching the endpoint equally.
- [The server](../src/imap_mcp/server.py) limits concurrent IMAP operations to four. [The adapter](../src/imap_mcp/imap/) uses verified TLS, read-only selection and BODY.PEEK for reads. The always-available move tool can create a destination and move messages between folders. Search returns up to 100 headers, bulk retrieval accepts up to ten UIDs, and bulk reads allow 5 MiB per message and single reads allow 20 MiB per message or encoded attachment section. Repeated requests can still disclose a large fraction of a mailbox. INBOX is a default. UIDVALIDITY protects against stale references and supplies no proof of authorization.
- [Original downloads](download-original-attachments.md) can disclose the entire file even when conversion returns no text. Release 3 caps each file at 5 MiB after MIME transfer decoding. The embedded resource carries base64 data, so a file at the cap takes 6,990,508 characters before JSON overhead. A client can retain a saved copy after the server stops.
- Yahoo credentials stay in the local MCP container. A caller can nevertheless see recovery links, verification codes and private correspondence through ordinary reads. A compromised host or MCP process could also access the underlying credential. Treat its provider-side permissions separately from the tools' exposed operations.
- Results leave the premises for processing by ChatGPT. Stopping the tunnel prevents new requests once disconnected. It cannot recall prior results. Check the personal account's data controls and retention settings separately from enterprise defaults. [OpenAI data controls](https://help.openai.com/en/articles/7730893-data-controls-faq)

## Lessons from enterprise deployments

Apply least privilege to each resource and check every operation locally, including search. Keep an independent means of revocation. A tool annotation or instruction to ignore malicious email helps guide the model, while the service enforces the actual limits. [NIST Zero Trust Architecture](https://csrc.nist.gov/pubs/sp/800/207/final) · [OWASP Excessive Agency](https://genai.owasp.org/llm2026/llm032026-excessive-agency/)

OpenAI supports OAuth discovery over the tunnel. The authorization server needs separate reachability. With OAuth, the owner signs in at the identity provider and ChatGPT uses a delegated token. An independently verified grant protects against unauthorized routing or another user linking the plugin. An attacker able to exercise an active grant can still use its permissions, potentially across token renewals. Control-plane mTLS strengthens client authentication but does not establish fresh owner intent for a mail read. [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) · [Plugin authentication](https://developers.openai.com/plugins/build/auth)

Revisit OAuth if the tunnel becomes shared, independent identity verification becomes a requirement, or unauthorized tunnel routing is the primary concern. Validate issuer, audience, expiry, scopes and the allowed owner identity on every protected request. Define a revocation deadline and test refresh behavior. Prefer enforcement in the MCP service. A proxy on the same loopback leaves an unprotected backend reachable by the tunnel client. Multiple users with different permissions would also require source-level authorization. [MCP authorization specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)

## Follow-up tasks

Each task can be delivered separately. Keep new policies explicit and opt-in for existing installations. Invalid enabled policies should fail closed. Preserve the existing tool schemas, redacted logs, read-only semantics for retrieval, and loopback-only deployment.

### 1. Add persistent disclosure budgets and automatic suspension

Start at the public tool wrappers and shared execution path in [server.py](../src/imap_mcp/server.py). Apply one account-wide policy across sessions. Charge a single read once even though the adapter delegates to bulk retrieval.

| Candidate budget | Initial value for evaluation |
| --- | ---: |
| Search calls | 60 per rolling hour |
| Requested message bodies, single and bulk combined | 100 per rolling hour and 300 per rolling day |
| Serialized result data across all tools | 10 MiB per rolling day |

These are illustrative settings, not measured usage or industry standards. Compare with typical interactive and scheduled workloads before choosing defaults. Even one permitted response can contain a sensitive secret.

- Atomically reserve search calls and requested UID counts before IMAP access. Reject an entire batch if it exceeds the remaining budget. Count retries and failed fetch attempts conservatively. Charge each bulk UID, including unsuccessful items.
- Define bytes as the UTF-8 size of the serialized logical tool result, counted once before release. Include headers, folder lists, attachment metadata, converted text and the embedded base64 resource for each original download. Count the encoded resource once. Adding its decoded file size to the same budget would double-count the payload. Atomically check and charge bytes before returning data. Discard over-budget results. Document the distinction from network traffic and raw IMAP size.
- On a breach, block further mail tools until the triggering budget has room again. Return a stable redacted reason. Recheck suspension before releasing concurrent results. Keep discovery and health checks available. Document the availability tradeoff if someone deliberately consumes the quota.
- Consider SQLite on a dedicated per-account writable volume owned by UID 10001. Keep the root filesystem read-only. Store only bounded timestamped counters and policy state. Handle concurrent calls, restarts, cleanup of expired entries, clock rollback and unavailable storage. Never reset a broken store silently.

**Acceptance** — Test exact boundaries, a bulk request crossing the limit, simultaneous requests for the last allowance, fresh sessions, restart persistence, expiry with a fake clock, storage failure, and oversized results containing synthetic secrets. Include an original download whose decoded bytes fit the remaining budget but whose serialized result exceeds it. Confirm denied responses and logs disclose no mail.

### 2. Add independent alerts and an emergency procedure

Depends on task 1 for suspension events. Extend [operational logging](../src/imap_mcp/operational_logging.py) with stable reasons and counts. Notify through an owner-controlled channel independent of ChatGPT and the protected mailbox. Choose the delivery provider before implementation.

- Alert once per suspension and on recovery. Include time, reason and aggregate counts only. Deduplicate repeated denials, bound retries and keep notification failures independent of enforcement. Keep notification credentials in runtime configuration.
- Document the existing emergency stop. Using the README's example project, run `docker compose --env-file .env.alex -p imap-alex stop tunnel-client`. Check the same project's `ps` output. Review local events and connected sessions before resuming with the same Compose prefix and `start tunnel-client`. Use the actual account file and project name. If the host or Yahoo credential is suspect, revoke the app password at Yahoo before recovery.

**Acceptance** — Use a fake notifier to verify deduplication, redaction and continued blocking during delivery failure. Separately rehearse stop and recovery on an isolated deployment. OpenAI documents separate tunnel lifecycle and app logs, so verify local detection independently. [Tunnel logging boundaries](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)

### 3. Offer a folder allowlist

Independent of tasks 1–2. Enforce the policy in [the IMAP package](../src/imap_mcp/imap/). Filter mailbox listings and check access before selecting a mailbox for search or either read path. Apply the same rule to implicit INBOX, explicit names and direct UID references. Respect IMAP's case-insensitive INBOX and preserve other folder names exactly. Reject invalid or empty enabled configurations.

**Acceptance** — Test excluded folders with known valid references, default INBOX, mixed-case INBOX, Unicode names and sibling folders with similar prefixes. Confirm denied calls reveal no headers, counts or folder existence. Include body-text search in the review because search can reveal information even when bodies are hidden.

A separate mailbox containing only approved copies provides stronger isolation if the local credential leaks. Sender and keyword filters may miss sensitive messages and should remain secondary. If the owner needs full-mailbox search, prioritize task 4.

### 4. Offer temporary access controlled locally

Optional. Start with a local operator command granting a short window, for example 30 minutes. Keep unlock and revoke operations outside the MCP tool surface. Avoid opening an inbound port. Phone approval can follow if the local workflow proves useful.

**Acceptance** — Start locked, deny all mail tools while locked, recheck expiry before releasing results, support immediate local revocation and relock on restart. Test concurrent reads crossing expiry. Document that unattended jobs fail while locked and an attacker can share an open window. Keep budgets active during the window.

## Validation for implementation work

Use synthetic mail and credentials in [tests/test_search.py](../tests/test_search.py). Exercise public adapter behavior or MCP HTTP calls. Keep live Yahoo, tunnel and notification calls outside the automated suite. Run from the repository root with Python 3.14.

```sh
ruff check src tests
ruff format --check src tests
.venv/bin/python -m unittest discover -s tests -v
```

For deployment changes, verify zero host port mappings, loopback binding, shared network namespace and per-account state isolation. Update the README and example configuration alongside each implemented option, including how to disable it and recover from a lockout.
