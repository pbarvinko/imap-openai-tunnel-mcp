# Yahoo Mail MCP live test scenarios

These read-only scenarios reproduce checks exercised through the Yahoo IMAP MCP connector. Examples use synthetic test data. Resolve message UIDs and UIDVALIDITY during each run. Keep real addresses, identifiers, folder names, message content, attachment contents, and raw responses out of committed test logs.

## Setup and execution

- Prefer a test mailbox with two unread messages in INBOX, an outgoing message, a small text-based PDF with a known marker, and an HTML or multipart message with known body text. Use a message with an HTML layout table for the preview regression and a message with list headers for the metadata check.
- For Unicode search, a synthetic subject such as `Тестове повідомлення` and a body-only phrase such as `Читаємо разом` provide known matches. For ASCII search, use a known sender, a multi-word subject and a separate body-only phrase. Use fixture dates recorded during setup.
- Run calls sequentially with at least 10 seconds between them. Use a search limit of five and bulk-fetch two messages. Reuse earlier results and use a 20-call budget for a normal run. One MCP call can issue multiple IMAP commands. Run fix verification separately if the budget is exhausted.
- Stop at the first unexpected error or failed assertion, including throttling or a read-state change. The deliberate stale UIDVALIDITY rejection is an expected result. Record unavailable fixtures as blocked. Skip write tools and avoid automatic retries.

Use the optional variants below in separate targeted runs if needed. Keep the same spacing, budget and stop conditions. Record whether the check used a direct provider connection, a temporary handler or the deployed connector. See [verification levels](imap-implementation-knowledge.md#how-to-verify-a-change).

## Scenarios

### 1. Discover mailboxes and establish connectivity

Call `list_mailboxes({})`. Verify that the result contains selectable mailboxes and identifies INBOX as the default. Check that fixture folder names are preserved when present. Record the exact Sent folder name for scenario 3.

### 2. Verify INBOX search and filters

- Call `search_mail({"limit":5})`. Verify the default mailbox, positive UIDVALIDITY, descending unique UIDs, the result limit, and the header structure. With at least five messages, expect five results.
- Call `search_mail` with the known ASCII sender and `limit: 5`. Verify that the fixture UID appears and returned senders match.
- Repeat with the same sender and a known `since` and `before` interval. Verify that the expected in-range fixture appears. This covers the positive combined filter case.
- Search with `subject` set to the known multi-word phrase. Verify that returned subjects contain the phrase and the fixture UID appears.
- Search with `text` set to a phrase verified in the fixture body and absent from its subject. Verify that the fixture UID appears.

Optional sender check. Use a known sending domain in `sender`. For an unknown domain, use the synthetic brand name in `text` and inspect the returned sender. A mere mention can match. See [YAHOO-002](yahoo-imap-compatibility.md#yahoo-002).

### 3. Search a second folder

Call `search_mail` with the discovered Sent folder and `limit: 5`. Verify the response identifies that folder, returns the expected outgoing mail and contains sender and recipient headers. Use the UIDVALIDITY reported for that folder.

### 4. Fetch individual and bulk messages without changing unread status

1. Call `search_mail({"statuses":["UNSEEN"],"limit":5})`. Capture the two unread fixture UIDs and the mailbox's UIDVALIDITY. Use a test mailbox where both fixtures fit in the returned window.
2. Call `get_email_by_id` for one fixture with its `mailbox`, `uid_validity`, and `uid`. Verify the identity, common headers, and readable body. Check snippet consistency separately.
3. Repeat the unread search. Verify both original UIDs are still present.
4. Call `bulk_get_emails_by_id` with both UIDs in ascending order and the same mailbox and UIDVALIDITY. Verify that both results follow request order, the failures array is empty, and the repeated message matches its individual response, including body and attachment metadata.
5. Repeat the unread search and verify both original UIDs are still present. A zero-match unread response is valid when there are no unread fixtures, but unread preservation remains blocked in that run.

### 5. Verify MIME body selection and list headers

Fetch a known multipart message with `get_email_by_id`. Verify at least one entry in `bodies` contains the expected readable text. For a fixture containing `List-Id`, `List-Unsubscribe`, and `Feedback-ID`, verify the corresponding entries in `bulk_headers` on individual retrieval. Record which headers search exposes separately.

For [body selection](mail-content-extraction.md#body-selection), compare a readable plain alternative with a second fixture containing CSS-heavy plain text and useful HTML. Expect both alternatives in each read. Check that the first snippet comes from plain text and the second from HTML. Repeat with a placeholder and padded HTML. Verify the useful preview and check `body_limit_reasons` for any missing content. Include a mixed message whose primary HTML precedes a plain footer. Verify the footer does not displace the main body. Compare any available list headers across search, single and bulk reads.

### 6. Extract text from a PDF attachment

Use `get_email_by_id` or the previously captured bulk response to verify the fixture attachment's filename, MIME type and size. Pass the reported `attachment_id` and the message reference to `get_attachment`. Expect `status: "ok"`, nonempty extracted text containing the known marker, and no truncation for the small fixture. Verify that attachment metadata identifies the same PDF. A previous regression returned `conversion_failed` with empty content.

If the tool returns a structured result, check its status even when the call completed. For `decoding_failed`, check the [section order regression](yahoo-imap-compatibility.md#yahoo-003) before investigating the converter. For `conversion_failed`, check the conversion process and limits.

### 7. Search Ukrainian subject and body text

Locate and retrieve the fixture using an ASCII sender and known date if its UID is unknown. Verify the decoded subject and the body-only phrase. Call `search_mail` twice, using the known internal date in `on` and `limit: 5`.

- Set `subject` to `Тестове повідомлення`. Expect the fixture UID and intact Cyrillic.
- Set `text` to `Читаємо разом`. Expect the same UID.

A previous regression rejected Cyrillic input with `INVALID_ARGUMENT` and a message about `UTF8=ACCEPT`.

Yahoo accepted [UTF-8 search literals](yahoo-imap-compatibility.md#yahoo-004) without session-wide UTF-8 support. As an optional combined filter check, repeat the subject search with the known ASCII sender and date. Expect the same UID. Check exact literal serialization locally.

### 8. Verify HTML search previews and retrieval consistency

Search for a phrase that returns the HTML fixture. Verify that its snippet includes meaningful message text, respects the 300-character limit, and has no stray quoted-printable markers, layout table separators or malformed tracking links. Call `get_email_by_id` for the same UID. Check that the message identity matches, the tested fixture's two snippets match, and the preview reflects the full body.

Use a working message as a control. Choose fixtures with readable content inside the 32 KiB preview window and check these cases separately.

| Fixture | Expected result |
| --- | --- |
| Newsletter with nested layout tables and navigation links | The snippet reaches the article and keeps meaningful values and link labels. |
| Quoted-printable HTML with encoded whitespace and links | Text and links decode cleanly. Check [YAHOO-005](yahoo-imap-compatibility.md#yahoo-005) if raw escapes appear. |
| Multipart alternative with a folded outer boundary and readable plain part | The snippet is populated and matches the individual read. Repeat with an alternative nested in a mixed message. |

The missing-boundary regression was fixed and verified against live Yahoo search results. [YAHOO-006](yahoo-imap-compatibility.md#yahoo-006) records the comparison. A null snippet remains valid when the available bytes contain no usable body. Record unexpected differences and check actual selected headers and preview windows before increasing limits.

### 9. Reject a stale UIDVALIDITY

Call `get_email_by_id` for a known fixture UID using the correct mailbox and a different positive `uid_validity`. Expect rejection with guidance to search the mailbox again and no message content. The adapter reason is `stale_uid_validity`. Record the client label separately. Some clients have displayed `INVALID_ARGUMENT`.

### 10. Download original files (pending live validation)

After deployment refresh the connector and confirm `download_attachment` appears. Use an unread message in a non-INBOX folder with [known synthetic PDFs](download-original-attachments.md#reproduce-with-synthetic-mail). Search for the unread fixture, then call `get_email_by_id` for current identifiers. Ask for the original 100 KiB, 1 MiB and 5 MiB files. Save each through the client UI into a separate directory and compare the actual downloads with `build/original-attachments/SHA256SUMS` using `shasum -a 256`. Record client/version, filename, byte count and digest. Stop if base64 is exposed or the client cannot save files.

Request a valid file and the 5121 KiB file together. Verify delivery of the valid file and a size error with no partial download for the other. Try a stale positive UIDVALIDITY and check that no resource is returned. Search again to confirm the fixture remains unread. Repeat in regular ChatGPT and Codex before claiming equivalent coverage.

## Run log

For each scenario, record the scenario number, tool and redacted arguments, expected result, observed result, and status (pass, fail or blocked). Record the attempted call count and stop reason. Use fixture labels in place of live mailbox references.
