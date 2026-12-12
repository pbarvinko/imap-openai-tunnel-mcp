# Download original attachments

## Goal

Let a user save an original email attachment from ChatGPT through the existing Secure MCP Tunnel. The downloaded bytes must match the MIME part after transfer decoding. Preserve the file contents even when Markdown conversion is unavailable or would lose information.

## Proposed interface

Expose `download_attachment` on demand. Require all four inputs.

| Input | Meaning |
| --- | --- |
| `mailbox` | Exact selectable folder name from the message read, including any hierarchy |
| `uid_validity` | UIDVALIDITY of that folder |
| `uid` | Message UID in that folder |
| `attachment_id` | Identifier returned in the message's attachment metadata |

Every folder follows the same rules. Omitted or empty mailbox names are invalid. After a move, obtain a fresh message reference in the destination folder.

## Verify ChatGPT delivery first

Use a synthetic PDF with a known SHA-256 digest. Test each candidate through the deployed tunnel in ChatGPT. Record the client, supported file sizes, visible download action, saved filename and digest.

1. Return an MCP embedded binary resource with a MIME type and filename. Check whether ChatGPT offers a usable download.
2. Try an MCP resource link backed by `resources/read`. Verify that the client resolves it through the tunnel and can save the file.
3. If native delivery falls short, prototype a ChatGPT MCP App with a **Download original** button. Verify that the host permits resource retrieval and saving from the embedded UI.

Choose the simplest option that passes the download checks. Protocol support alone does not establish that the ChatGPT client can save a file. If all options fail, document the client limitation and defer release. Keep the existing loopback binding and zero published ports.

## Retrieval and limits

- Share attachment lookup with `get_attachment`. Open the specified mailbox read-only, verify UIDVALIDITY, and resolve the attachment ID against the selected message. Fetch with `BODY.PEEK` to preserve unread status.
- Decode the MIME transfer encoding once. Preserve binary data, text encoding and line endings. Use a safe filename and derive the MIME type from message metadata.
- For deferred reads, scope opaque references to the account and attachment, expire them quickly and revalidate the message on retrieval.
- Set explicit byte and concurrency limits based on measured client and tunnel limits. Account for base64 expansion. Reject oversized files before returning partial data.
- Keep binary payloads out of model-visible text and structured JSON fields. Avoid persisting files. Log only operational counts and stable failure reasons.

## Release checks

Use local synthetic fixtures for missing inputs, nested and international folder names, stale UIDVALIDITY, moved messages, invalid attachment IDs, duplicate filenames, malformed encodings and size boundaries. Verify exact bytes for a PDF, a binary file and a text file with non-UTF-8 content.

Separately, download a synthetic attachment in ChatGPT from a folder other than the inbox. Confirm the saved digest matches the fixture, the message stays unread and an expired or stale reference fails cleanly. Document the verified client behavior and size limits before enabling the tool.

## Future task — evaluate PDF conversion fidelity

Compare the [pdfplumber converter](../src/imap_mcp/convert.py) used by `get_attachment` with Brixley’s PyMuPDF4LLM implementation. This evaluation can proceed independently of original attachment delivery. A conversion failure must never prevent downloading an otherwise valid original.

1. Build synthetic PDFs covering multi-column text, invoices, financial statements, merged table cells, repeated page headers and footers, and pages that mix prose and tables. Record the expected reading order, headings, row labels, amounts and totals for each fixture.
2. Run both converters on the same files. Check each output against the expected content. Record missing or duplicated text, reordered paragraphs and values assigned to the wrong row or column. Distinguish extraction errors from truncation at the 100,000-byte output limit.
3. Record converter versions, runtime, peak memory and failures per fixture. Use the results to recommend keeping, improving or replacing the current converter. Document any remaining fidelity gaps.

Add regression tests for confirmed fixes. Preserve process isolation, resource limits, UTF-8 truncation and the existing conversion statuses.

## References

- [MCP Python SDK media and resources](https://py.sdk.modelcontextprotocol.io/servers/media/)
- [MCP Apps binary resource patterns](https://apps.extensions.modelcontextprotocol.io/api/documents/patterns.html)
- [OpenAI file APIs](https://developers.openai.com/plugins/reference#file-apis)
- [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
