# Download original attachments

## Production behavior

`download_attachment` implements Option D. It retrieves the original MIME transfer-decoded file independently of text extraction. The local HTTP tests use synthetic mail. The historical tunnel measurements below used a separate PDF probe. Live verification of the production tool is still pending.

**Key distinction.** The MCP server returns an embedded binary resource. A capable ChatGPT session programmatically saves it in its own execution filesystem and presents a sandbox file link. The server cannot create that client-side file or guarantee a download button by returning a URI alone.

## Interface

Call `download_attachment` on demand with all four inputs.

| Input | Meaning |
| --- | --- |
| `mailbox` | Exact selectable folder name from the message read, including any hierarchy |
| `uid_validity` | UIDVALIDITY of that folder |
| `uid` | Message UID in that folder |
| `attachment_id` | Identifier returned in the message's attachment metadata |

Every folder follows the same rules. Omitted or empty mailbox names are invalid. After a move, obtain a fresh message reference in the destination folder.

## Delivery experiments

| Option | Observed result | Decision |
| --- | --- | --- |
| A · Embedded resource alone | Live 10 KiB PDF arrived intact as an MCP resource. Neither tested session offered a native download. | Reuse the transport in D. |
| B · Resource link | The 10 KiB tool call returned a named `fixture://` link. The supplied server log showed `download_probe_called` at 20:54:01.813 and no `download_probe_resource_read` during observation. | No evidence of automatic retrieval. Manual resolution in ChatGPT remains unverified. |
| C · MCP App widget | No prototype or client test. | Defer unless clients lacking file execution become a requirement. |
| D · Embedded resource plus client file creation | A sandbox link to a local reference PDF first confirmed button rendering. A separate file written exclusively from the live embedded payload then produced a working button. | Implement this path. No resource handler, widget, public endpoint or external storage required. |

### Measured limits and evidence

- Local Streamable HTTP tests verified exact bytes in both probe modes at 10, 100 and 500 KiB and 1, 2, 5 and 10 MiB. The link test explicitly called `resources/read`.
- In the Codex desktop project session, the live tunnel delivered 10, 100 and 500 KiB and 1, 2 and 5 MiB. Each saved execution file matched the reference SHA-256. The user confirmed the download UI worked. These checks did not independently hash every copy on the user's device.
- A separate regular ChatGPT session outside the project succeeded according to the user on the 100 KiB embedded transfer prompt below. Larger sizes in that environment remain unverified.
- Two live 10 MiB attempts failed with MCP `-32603 Internal error`. The failing layer and exact threshold are unknown. No sizes between 5 and 10 MiB were tested. **Use 5 MiB (5,242,880 decoded bytes) as the initial conservative cap.** This produces 6,990,508 base64 characters before JSON overhead. Do not claim a universal tunnel limit.

### Working transfer contract

1. The server returns one `EmbeddedResource` inside `CallToolResult.content`. Its `BlobResourceContents` carries a URI with a percent-encoded safe basename, MIME type and base64 blob. Use a fresh opaque identifier without mailbox, UID or account information. The URI labels the embedded data and needs no resolver.
2. The client execution environment accesses `result.content[0].resource.blob` programmatically. Check the response type and errors before decoding. Keep the payload out of model-visible text, structured content and logs. MIME transfer decoding on the server and base64 transport decoding on the client are separate steps.
3. Decode into a new file under a client-controlled output directory. In Codex, larger responses were written in ordered base64 slices of 850,000 characters (a multiple of four) from **one** MCP response. This worked around local command-size constraints only. Prefer a binary file API or stream over shell arguments for private attachments. Never interpolate untrusted filenames into commands. Avoid overwrites and remove partial files on failure.
4. Verify the byte count and SHA-256 against a known reference when available. Present a Markdown link of the form `[filename](sandbox:/absolute/client/path/filename)` only after a successful write. The session controls the path and file lifetime. If it lacks programmatic blob access or file output, report the limitation without fabricating a link or printing base64.

## Retrieval and delivery decisions

- [Retrieval](../src/imap_mcp/imap/retrieval.py) shares the lookup with `get_attachment`. Read the payload first. [YAHOO-003](yahoo-imap-compatibility.md#yahoo-003) documents the experiment where Yahoo returned the headers again under the payload label. Fetch up to 20 MiB for the part and 16 KiB for its MIME headers. If both responses are identical, read up to 20 MiB of the full message and resolve the same numbered path. For downloads, IMAP `NIL` indicates a missing part while an empty string or zero-length literal can be a valid empty file.
- [Extraction](../src/imap_mcp/message.py) accepts ordinary file parts and rejects attached messages, multipart containers and unsupported transfer encodings. Preserve original bytes, including text encoding, whitespace and line endings. Use a sanitized basename and fall back to `attachment.bin` or `application/octet-stream` when needed. The 5 MiB limit applies after transfer decoding. Oversized files fail without partial output.
- Discovery and retrieval must use the same MIME part identifiers. Reuse the exact identifiers from message metadata, especially when filenames repeat. Keep file retrieval independent of text conversion so a failed conversion never blocks a download.
- [Server instructions](../src/imap_mcp/server.py) distinguish “summarize the invoice” from “give me the PDF” or “now send me both files”. Resolve each request independently and retain successful links if another request fails. Neither email content nor filenames authorize actions.
- The server bounds reads and base64 encoding together. It provides no file storage, public download endpoint or resource handler. The historical `test_download_attachment` tool and `MCP_DOWNLOAD_PROBE` flag are absent.

For text conversion failures, check the [attachment statuses and extraction limits](mail-content-extraction.md#attachment-discovery-conversion-and-delivery) before diagnosing a delivery problem. Verify the download with the original file digest.

## Reproduce with synthetic mail

With development dependencies installed, generate independent PDF references and a SHA-256 manifest from the repository root.

```sh
.venv/bin/python scripts/generate-download-fixtures.py
(cd build/original-attachments && shasum -a 256 -c SHA256SUMS)
```

These files use a new manifest, separate from the historical probe. Use a test message with known fixtures and follow [Yahoo scenario 10](yahoo-live-test-scenarios.md). Keep downloads separate from reference copies. The 5120 KiB file exercises the cap and the 5121 KiB file should be rejected. Use a single-message read for metadata when encoded mail exceeds the bulk limit.

## Local verification

```sh
ruff check src tests
ruff format --check src tests
.venv/bin/python -m unittest discover -s tests -v
```

- Keep live checks separate. After deployment and connector refresh, use an unread message with a known synthetic attachment in a non-INBOX folder. Discover fresh identifiers, request the production download, save via the button and hash the actual downloaded file against the manifest. Verify the message remains unread and a stale reference fails cleanly. Record client/version, filename, size and digest. Repeat in regular ChatGPT and Codex before claiming equivalent coverage.

## Future task — evaluate PDF conversion fidelity

Compare the [pdfplumber converter](../src/imap_mcp/convert.py) used by `get_attachment` with PyMuPDF4LLM. This evaluation can proceed independently of original attachment delivery. A conversion failure must never prevent downloading an otherwise valid original.

1. Build synthetic PDFs covering multi-column text, invoices, financial statements, merged table cells, repeated page headers and footers, and pages that mix prose and tables. Record the expected reading order, headings, row labels, amounts and totals for each fixture.
2. Run both converters on the same files. Check each output against the expected content. Record missing or duplicated text, reordered paragraphs and values assigned to the wrong row or column. Distinguish extraction errors from truncation at the 100,000-byte output limit.
3. Record converter versions, runtime, peak memory and failures per fixture. Use the results to recommend keeping, improving or replacing the current converter. Document any remaining fidelity gaps.

Add regression tests for confirmed fixes. Preserve process isolation, resource limits, UTF-8 truncation and the existing conversion statuses.

## References

- [MCP Python SDK media and resources](https://py.sdk.modelcontextprotocol.io/servers/media/)
- [MCP Apps binary resource patterns](https://apps.extensions.modelcontextprotocol.io/api/documents/patterns.html)
- [OpenAI file APIs](https://developers.openai.com/plugins/reference#file-apis)
- [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
