# Mail content extraction

Use this guide when a snippet, full body and attachment seem to disagree. Start by identifying which bytes reached the parser. A readable message in a full fetch can have missing MIME metadata in search.

| Symptom | First check |
| --- | --- |
| Literal `=0A`, `=09` or broken HTML attributes | [Transfer encoding in selected headers](yahoo-imap-compatibility.md#yahoo-005) |
| Empty preview with populated multipart body | [Outer MIME boundary](yahoo-imap-compatibility.md#yahoo-006) |
| Only a footer, CSS or an unrelated embedded resource | [Body selection](#body-selection) |
| Table punctuation or navigation fills a snippet | [Preview cleanup](#preview-cleanup) |
| A PDF opens elsewhere but cannot be read here | [Section identity and fetch order](yahoo-imap-compatibility.md#yahoo-003) |

## Body selection

[Message parsing](../src/imap_mcp/message.py) interprets MIME structure before choosing display content. A filename or attachment disposition excludes a part from the body. This keeps text files and attached documents from displacing the author's message.

For a text candidate, decode the MIME transfer encoding to bytes first. Try the declared charset, UTF-8 and then Latin-1. The last fallback makes many malformed messages readable but can produce incorrect characters. HTML becomes Markdown with ATX headings and image tags stripped. Empty candidates contribute no body.

| Structure | Selection rule | Failure the rule prevents |
| --- | --- | --- |
| `multipart/alternative` | Keep supported alternatives in MIME order. For snippets prefer readable plain text, then useful HTML, then noisy or placeholder plain text. | CSS masquerading as plain text can hide the actual message. |
| `multipart/related` | Resolve `start` against child Content-ID values after trimming whitespace and angle brackets. Fall back to the first child. | A sibling resource can appear before the intended root. |
| Other multipart containers, including `mixed` | Walk children in order. Return the first readable plain candidate or HTML candidate encountered. | A trailing plain footer can replace an earlier HTML message if all parts are ranked globally. |

Two direct Yahoo IMAP checks found the same failure in different transactional templates. A nonempty plain alternative containing only “Plain text version not available” hid valid HTML. Both HTML parts also contained repeated zero-width non-joiners that consumed the preview. The local adapter now returns both alternatives. Search returned a prefix of each full snippet within the existing preview windows. This evidence covers one sender and does not establish a provider-specific rule or deployed connector behavior.

Match the entire placeholder after case folding, whitespace normalization and optional terminal punctuation. A shorter HTML preview can still be useful. Keep genuine short replies and preserve the plain fallback when HTML is unavailable. See `test_placeholder_preview_and_both_reads` and `test_plain_preference_and_placeholder_fallback`.

Collect at most four usable representations plus one overflow probe. Share 30,000 characters among the retained bodies, finishing shorter bodies first. A long representation can therefore return less than it did alone. Report omitted alternatives separately from shortened content. See `test_body_limits_share_budget_in_mime_order` and `test_nested_alternatives_exclude_files_and_footer`.

During HTML conversion, remove runs of at least four invisible characters in a decoded text node, allowing spaces, tabs and nonbreaking spaces. Preserve code, link destinations and isolated joiners. A second pass on assembled Markdown previews catches padding spread across adjacent spans. Full bodies may retain those split runs to preserve code and link destinations. See `test_preview_padding_across_spans`. The threshold is a heuristic. See `test_padding_preserves_unicode_code_and_plain_text` and `test_padding_removed_before_body_limit`.

The CSS heuristic counts distinct markers in lowercased text. Two or more of `font-family`, `font-size`, `line-height`, `background-color`, `color:`, `mso-` and `@media` flag noisy text. Repetition of one marker counts once. A technical email can legitimately discuss CSS. Keep tests for both useful HTML and readable plain alternatives when changing the threshold.

[Regression tests](../tests/test_search.py) include `test_search_extends_noisy_preview_and_matches_full_read`, `test_multipart_alternative_prefers_plain_text`, `test_multipart_related_normalizes_content_id_angle_brackets` and `test_multipart_mixed_keeps_primary_html_over_trailing_plain_footer`.

Synthetic messages exposed two additional failure cases. A malformed charset containing a null byte raised a decoding error after an earlier readable sibling. Try fallback encodings for invalid charset names and isolate candidate failures so other alternatives survive. See `test_invalid_charset_keeps_sibling_and_falls_back_to_utf8` and `test_failed_candidate_decode_keeps_valid_sibling`.

Image-only HTML alternatives produced no Markdown, so the four-body cap alone allowed all 40 conversions in a synthetic probe. Count plain and HTML attempts across the whole MIME tree. Report `body_processing_limit_exceeded` only when the 16-attempt limit skips another candidate. A later usable body can be missed. See `test_processing_limit_counts_empty_nested_conversions`. The higher aggregate budget lets two 15,000-character alternatives fit while raising the maximum bulk body output to 300,000 characters. See `test_two_15000_character_bodies_fit`.

## Preview windows

[Search](../src/imap_mcp/imap/search.py) batches work across selected UIDs. It needs enough text to identify likely matches without routinely downloading their attachments.

1. Fetch up to 16 KiB of selected headers and the first 4 KiB of raw MIME body per result. Associate literals by UID.
2. Recover missing MIME metadata for affected messages in one additional bounded header batch. Preserve the selected sender, subject and other summary fields.
3. Parse the available bytes, generate cleaned previews and select one snippet. The same [body and snippet helpers](../src/imap_mcp/message.py) serve [single and bulk reads](../src/imap_mcp/imap/retrieval.py).
4. If the first window contained exactly 4,096 bytes and the snippet is empty, shorter than 100 characters, a placeholder or CSS-heavy, request up to 28,672 more bytes starting at offset 4,096. Batch only those UIDs.
5. Join the raw windows before parsing again. An encoding escape, character or MIME boundary can span the split. Replace the first summary only if the extended version yields a snippet. Never replace a useful snippet with a placeholder.

The resulting 32 KiB maximum applies to raw preview body bytes. The display body collection has a separate 30,000-character limit and reports truncation. Snippet cleanup examines up to 20,000 characters per candidate and returns up to 300 characters. A 300-character snippet can still omit important details.

A short first response does not trigger an extension. No usable body, an incomplete MIME structure, a long preamble, a failed preview fetch or a parsing exception can leave a null snippet. A preferred alternative can appear beyond the window. Require equality on fixtures where the same content is available. Fetch the full message before relying on details absent from the preview.

## Preview cleanup

Only the Markdown preview path removes layout syntax. Plain-text snippets collapse whitespace and retain literal pipes and words such as “Unsubscribe”. Full bodies retain their formatting.

- Keep labels of ordinary web links and discard destinations, including tracking parameters. Handle a window ending inside a destination. Preserve useful standalone URLs.
- Drop the observed menu labels “Flights & Travel Info” and “Manage Bookings” when they are web links. Preserve those words in prose. These labels consumed a newsletter's initial preview even after table cleanup.
- Ignore empty table cells and Markdown alignment separators. Retain column labels, item names and amounts. Global deletion of pipes or hyphens can corrupt meaningful text.
- Normalize invisible padding, including zero-width spaces, soft hyphens, byte order marks and combining grapheme joiners. Collapse repeated whitespace.
- Skip standalone labels in `_NEWSLETTER_LABELS`, such as “View in browser” and “Unsubscribe”. Retain a sentence confirming an unsubscribe request. Preserve emphasis such as `Your order **ships tomorrow**.`
- Join the remaining content before imposing the 300-character cap. Return null if no text survives.

A layout-heavy fixture initially produced 300 characters with only 13 letters or digits. An early cleanup experiment on the full-header reconstruction reduced the first window to 37 characters. That activated the existing retry. Actual selected-header tests later exposed the [separate encoding problem](yahoo-imap-compatibility.md#yahoo-005). Check both stages before changing thresholds.

Run `test_layout_tables_trigger_extended_preview_and_match_message_reads` and `test_preview_keeps_meaningful_cells_links_and_plain_text`. Compare the full body as well as the snippet to catch accidental destructive cleanup.

## Headers across staged reads

Search, single reads and bulk reads share `_summary_headers`. Preserve Message-ID, In-Reply-To and References for threading. Keep Cc, Bcc and Delivered-To when available so a caller can distinguish visible recipients from delivery information.

The curated `bulk_headers` fields are `list_unsubscribe`, `list_id`, `precedence`, `auto_submitted` and `feedback_id`. They help identify mailing lists and automated messages during discovery. Absent values are omitted and the group can be null. A link in a header grants no permission to follow it.

Check `test_search_fetches_selected_headers_and_previews_and_sorts_by_uid` and `test_full_message_metadata`. Record differences in what a provider returns for selected and complete headers.

## Attachment discovery, conversion and delivery

| User need | Operation | What to preserve |
| --- | --- | --- |
| Identify a file | Single or bulk message read | Numbered MIME path such as `part:2.1`, filename, type and size when available. The list stops at 100 and indicates truncation. |
| Read or summarize | `get_attachment` | Text or Markdown, conversion status and truncation flag. |
| Save the file | `download_attachment` | Original transfer-decoded bytes, including text encoding, whitespace and line endings. |

Both attachment operations use [the same lookup](../src/imap_mcp/imap/retrieval.py). Reuse the exact part identifier even when filenames repeat. Read the payload before its MIME headers. The [download guide](download-original-attachments.md#retrieval-and-delivery-decisions) covers the bounded fallback, empty files, safe basenames and the 5 MiB decoded limit.

For conversion, check `status` even on a successful MCP exchange.

| Status | Interpretation |
| --- | --- |
| `ok` | Inspect `truncated` before assuming the output is complete. |
| `unsupported_mime_type` | No converter handles this format. |
| `decoding_failed` | Check section identity, MIME defects and transfer decoding. |
| `conversion_failed` | The conversion process failed or exceeded its limits. |
| `no_text` | Conversion yielded no usable text. |

Plain text and CSV return text. Markdown, HTML and PDF return Markdown. The [converter](../src/imap_mcp/convert.py) runs PDF and HTML attachment processing in a short-lived subprocess with CPU and wall-clock bounds and a Linux memory limit. Output stops at 100,000 UTF-8 bytes and drops incomplete trailing characters.

PDF extraction orders prose and ruled tables vertically, excludes table regions from prose to avoid duplicated values, and uses relative font size to infer headings. Complex layouts still need the [PDF fidelity evaluation](download-original-attachments.md#future-task--evaluate-pdf-conversion-fidelity). Conversion success alone cannot establish that an amount stayed under the right heading.

Check `test_pdf_attachment`, `test_attachment_conversion_and_limits`, `test_download_fidelity_and_metadata` and `test_download_missing_and_empty`. Never require successful text extraction as a condition of file delivery.
