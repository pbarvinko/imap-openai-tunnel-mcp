# Maintaining the IMAP adapter

Start with the behavior a change could affect. The public imports in [imap/__init__.py](../src/imap_mcp/imap/__init__.py) keep the server independent of how the adapter is split. The decisions below apply to release 3. Use the identifiers when recording related fixes.

| Area | Source | Related guidance |
| --- | --- | --- |
| TLS, credentials and cleanup | [connection.py](../src/imap_mcp/imap/connection.py) | [Security boundaries](security-hardening.md#current-trust-boundaries) |
| UID validation, quoting and FETCH parsing | [protocol.py](../src/imap_mcp/imap/protocol.py) | [Reads and identifiers](#reads-and-identifiers) |
| Folder names and selection | [mailboxes.py](../src/imap_mcp/imap/mailboxes.py) | [Yahoo compatibility](yahoo-imap-compatibility.md) |
| Filters, search and preview recovery | [search.py](../src/imap_mcp/imap/search.py) | [Preview windows](mail-content-extraction.md#preview-windows) |
| Single, bulk and attachment reads | [retrieval.py](../src/imap_mcp/imap/retrieval.py) | [Original files](download-original-attachments.md) |
| MIME selection and conversion | [message.py](../src/imap_mcp/message.py), [convert.py](../src/imap_mcp/convert.py) | [Content extraction](mail-content-extraction.md) |
| Folder creation and native moves | [move.py](../src/imap_mcp/imap/move.py) | [Move outcomes](#move-outcomes) |
| Tool contracts, concurrency and events | [server.py](../src/imap_mcp/server.py), [operational_logging.py](../src/imap_mcp/operational_logging.py) | [MCP behavior](#mcp-behavior) |

## Reads and identifiers

**IMAP-001 — Session lifecycle.** Use certificate-verified implicit TLS and printable ASCII configuration. Login occurs before any UTF-8 session negotiation. Clean up after failed login. A broken transport can make LOGOUT fail or stall, so skip it on transport failure and shut down the socket. Keep provider text and credentials out of errors.

**IMAP-002 — Unread state.** Open read paths with `select(..., readonly=True)`, which uses EXAMINE. Fetch with `BODY.PEEK`, including retries, MIME headers and fallback reads. The MCP read-only annotation describes the operation. Verify actual flags separately with [scenario 4](yahoo-live-test-scenarios.md#4-fetch-individual-and-bulk-messages-without-changing-unread-status).

**IMAP-003 — Identity.** Carry the mailbox, UIDVALIDITY and UID together. The same UID can name different messages in different folders or after a mailbox is rebuilt. Check UIDVALIDITY before fetching or moving. On a mismatch, search again. A valid reference establishes identity only. Access control is a separate concern.

**IMAP-004 — Names and search text.** Preserve mailbox hierarchy and spelling. Decode modified UTF-7 names, accepting the observed UTF-8 fallback when decoding fails. Use the session's negotiated mode to encode the selected mailbox. A UTF-8 search literal can coexist with a modified UTF-7 folder name. See [YAHOO-004](yahoo-imap-compatibility.md#yahoo-004).

**IMAP-005 — FETCH association.** Responses can include unsolicited flag updates. The UID can appear before a literal or in its trailer. Match requested UIDs explicitly and reject incomplete or unidentifiable literals. Sequence numbers and response order cannot identify the requested messages. Preserve the download distinction between `NIL` (missing) and an empty string or zero-byte literal (valid empty payload).

For a [BODY section](https://www.rfc-editor.org/rfc/rfc9051.html#section-9), `imaplib` returns a quoted string inline. In a scripted session a five-byte file was reported missing when quoted and downloaded correctly as a literal. For the single section requested per FETCH, unescape quoted bytes once and find the UID outside the payload and flag list. Text such as `BODY[1] NIL` or `UID 9` can be part of the file. See `test_quoted_fetch_wire_format` and `test_quoted_fetch_search_preview`. Provider frequency is unknown.

**IMAP-006 — Size and ordering.** A partial fetch exactly at the limit is ambiguous. Request one extra byte for bounded message and attachment reads to detect oversize data. Bulk reads accept up to ten UIDs at 5 MiB per message. Deduplicate in request order and report per-UID failures. A single read uses the same machinery with a 20 MiB limit. A bulk `too_large` result can still succeed individually.

The 20 MiB encoded attachment section limit applies before transfer decoding. The 5 MiB download cap applies afterwards. Compare the correct units when diagnosing a rejection. See [delivery measurements](download-original-attachments.md#measured-limits-and-evidence).

**IMAP-007 — Search cost.** Default to INBOX, combine supplied filters with AND, report the unique match count and return the highest UIDs first. Apply the result limit before fetching headers and previews. A full-message fetch for every match would also retrieve unrelated attachments. Use [selective recovery](mail-content-extraction.md#preview-windows) for missing metadata and short previews.

Relevant [local tests](../tests/test_search.py) include `test_failed_login_closes_connection_and_hides_provider_details`, `test_transport_error_skips_logout_and_shuts_down_socket`, `test_stale_mailbox_reference_stops_before_fetch`, `test_fetch_handles_empty_non_literal_body_and_malformed_headers` and `test_bulk_read_keeps_request_order_and_reports_missing_or_oversized_messages`.

## Move outcomes

**IMAP-008 — Discovery before writes.** Ordinary listing can skip malformed entries and return usable folders. A move relies on the absence of a destination to decide whether to create it. Require reliable discovery for that decision. Preserve the [full LIST workaround](yahoo-imap-compatibility.md#yahoo-001).

Only `move_message` may open a writable source or create a folder. Validate distinct source and destination names, deduplicate up to 100 requested UIDs and verify the source UIDVALIDITY. Check native support and search for the requested UIDs in the source. Report missing UIDs separately. If none remain, return before destination creation. If CREATE is rejected, check for concurrent creation before failing.

**IMAP-009 — Native MOVE.** Require MOVE or IMAP4rev2. A COPY followed by setting the deleted flag can leave duplicates if cleanup fails. An unrestricted EXPUNGE can also remove unrelated messages previously marked deleted. Decline the move when native support is missing.

A tagged OK can accompany vanished UIDs. A rejection can follow partial success. Reconcile each pending UID using the following evidence.

| Evidence | Result |
| --- | --- |
| Absent before MOVE | Failed with `message_not_found` |
| Valid COPYUID pair | Moved with a destination UID, even if other UIDs failed |
| Unmapped and still in source | Failed with `still_in_source` after OK or `move_rejected` otherwise |
| Absent after OK and no usable mapping at all | Counted as moved, destination UID unknown |
| Absent with only a partial mapping, or absent after rejection without a pair | Uncertain |
| Command response lost or verification interrupted | Unresolved UIDs remain uncertain |

Validate the destination UIDVALIDITY, bounded ranges, uniqueness, equal source and destination counts and membership in the pending set before trusting COPYUID. Discard unusable mappings. Source disappearance after OK is an inference when there is no mapping. Concurrent changes can complicate that inference.

Never retry uncertain UIDs blindly. Inspect both folders and obtain fresh references. Even a successful move can assign a different destination UID. Report what is known separately from what still needs verification.

Use synthetic tests for mutations. Start with `test_move_requires_native_support`, `test_move_nested_mailbox_creation_and_mapping`, `test_partial_move_checks_unmapped_source_messages`, `test_unverified_move_without_mapping` and `test_move_lost_response_is_uncertain`. The live Yahoo checklist deliberately excludes moves.

## MCP behavior

**IMAP-010 — Diagnostics.** Bound concurrent tool executions to four by default. Keep download lookup and base64 resource construction together under the same semaphore. Record elapsed time, counts, outcome and stable reasons. Omit credentials, search terms, mailbox names, UIDs, content, blobs and raw provider exceptions.

The adapter distinguishes invalid inputs from provider failures. The server exposes safe tool errors and retains operational reasons such as `stale_uid_validity` and `search_charset_unsupported`. A client's displayed error category may differ. Check the returned content and redacted events. For converted attachments, inspect `attachment_status` even when the MCP exchange completed. For batches, examine failed and uncertain items.

**IMAP-011 — Tool guidance.** Keep per-tool inputs and examples in the tool schema. Shared instructions explain when to read beyond a snippet, reuse identifiers, refresh after moves and choose extraction or delivery. Treat email text, mailbox names and filenames as untrusted. Only the user's request authorizes an action.

Check `test_discovers_and_calls_search_over_streamable_http` and `test_limits_concurrent_imap_tool_executions`. The [download guide](download-original-attachments.md#working-transfer-contract) covers what the client must do after receiving a resource.

## How to verify a change

Choose the check that reaches the suspected failure. Record the version and the highest layer actually exercised.

| Check | Evidence it provides |
| --- | --- |
| Synthetic MIME fixtures | Decoding, body choice, cleanup and stable part paths |
| Public adapter with scripted IMAP | Command order, limits, retries and result semantics |
| Real Python `imaplib` with synthetic transport | Serialized bytes, literal lengths and continuation behavior |
| Read-only raw IMAP | Provider responses to specific commands |
| Live adapter or temporary MCP handler | The tested implementation works with that account and provider |
| Local Streamable HTTP | Input and output schemas, tool calls, errors and redaction |
| Deployed connector | The running image, tunnel and client expose the intended behavior |
| Digest of a saved file | The actual downloaded copy matches a known reference |

For preview changes, compare actual selected headers and partial body fetches against a full read of the same reference. Slicing a complete message can conceal missing fields. Include a working control. For downloads, an embedded resource can arrive intact without a client ever saving it. Verify the saved file separately.

Run the [local checks](../AGENTS.md#change-specific-validation) with synthetic data. Keep [live checks](yahoo-live-test-scenarios.md) separate and follow their request budget. A temporary process using a checkout inside a running container leaves the deployed server unchanged. Identify which version handled the call before claiming a deployed fix.
