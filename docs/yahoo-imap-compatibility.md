# Yahoo IMAP compatibility

Use this guide when a command succeeds but the result looks wrong. The adapter uses standard IMAP commands and responds to capabilities and returned data. Avoid branching on a hostname. A successful response can carry incomplete headers or the wrong section bytes.

| Symptom | Start here |
| --- | --- |
| Folder discovery fails before a move | [YAHOO-001](#yahoo-001) |
| Sender search misses recent mail | [YAHOO-002](#yahoo-002) |
| A valid attachment fails to decode | [YAHOO-003](#yahoo-003) |
| ASCII searches work but Unicode searches fail | [YAHOO-004](#yahoo-004) |
| Snippets contain encoded whitespace or broken links | [YAHOO-005](#yahoo-005) |
| Search returns a null snippet for readable multipart mail | [YAHOO-006](#yahoo-006) |

The first two findings come from earlier Yahoo experience. The remaining four include direct comparisons on a live Yahoo mailbox. Results describe the tested behavior, which can vary across accounts and server versions. Use the [read-only scenarios](yahoo-live-test-scenarios.md) for live checks and [local fixtures](../tests/test_search.py) for mutation paths.

## YAHOO-001

### Discover folders before comparing destination names

Yahoo rejected a targeted `LIST` with `BAD [CLIENTBUG]` for a dashed name such as `promo-auto`. Treating a rejected probe as evidence of absence could trigger an unnecessary `CREATE`.

[Mailbox discovery](../src/imap_mcp/imap/mailboxes.py) calls `list()` without a target and compares decoded names locally. Quote the actual destination for mutations, including embedded quotes and spaces. Compare INBOX case-insensitively and preserve other names exactly.

[Move handling](../src/imap_mcp/imap/move.py) requires a reliable listing. If creation fails, repeat discovery because another client may have created the folder in the meantime. Stop if the destination still cannot be verified.

Exercise both reuse and creation with `test_verified_move_without_mapping_and_quoted_destinations`. Keep `test_unreliable_discovery_prevents_writes` and `test_creation_rejection_stops_move` as failure checks.

## YAHOO-002

### Choose the sender filter from the information available

Historical searches with a bare company name in `FROM` sometimes returned only old or unrelated messages. The cause and prevalence are unknown. This is query guidance in the [tool description and examples](../src/imap_mcp/server.py), with no automatic rewriting of the user's filters.

| Known information | Synthetic search |
| --- | --- |
| Exact address | `{"sender":"news@example.org"}` |
| Known sending domain | `{"sender":"@example.org"}` |
| Company with unknown domain | `{"text":"Northwind"}` |
| Person's name | `{"sender":"Alex Rivera"}` |

`TEXT` can also match a mention in another sender's message. Check the returned sender. Preserve names and search in the likely language of the mail. Try separate distinctive terms when a combined phrase is too restrictive.

[Scenario 2](yahoo-live-test-scenarios.md#2-verify-inbox-search-and-filters) exercises filter choice. `test_search_fetches_selected_headers_and_previews_and_sorts_by_uid` checks command construction. A local fixture cannot establish Yahoo's ranking or indexing behavior.

## YAHOO-003

### Fetch the payload before its MIME headers

A PDF initially returned `conversion_failed`. The same document converted successfully from the complete message. Comparing fetch order isolated the failure before PDF conversion.

| Read-only experiment | Observed result |
| --- | --- |
| Fetch `BODY.PEEK[2.MIME]` then `BODY.PEEK[2]` | Both responses contained identical 147-byte MIME headers. The second response carried the expected payload label. |
| Parse the full message | The PDF decoded to 151,309 bytes with a valid signature and end marker. |
| Request the payload first in a fresh session | The encoded payload contained 207,058 bytes. The following header fetch returned 147 bytes. |
| Decode and convert the payload-first result | The PDF had the same decoded size and yielded 2,450 characters without truncation. |

The header bytes produced `InvalidBase64LengthDefect` when interpreted as the payload. A cache issue is plausible but unverified. The response label alone cannot establish payload integrity.

[Shared attachment lookup](../src/imap_mcp/imap/retrieval.py) reads the payload first. If the two byte strings are identical, it fetches the bounded full message once and resolves the original part path. This narrow fallback avoids routine full downloads. Other malformed responses can still fail.

Check `test_attachment_conversion_and_limits` and `test_duplicate_mime_headers_recover_only_requested_part`. The [download contract](download-original-attachments.md#retrieval-and-delivery-decisions) explains how empty files and missing parts differ.

## YAHOO-004

### Search Unicode without enabling a UTF-8 session

The tested server advertised `IMAP4rev1`, `ENABLE` and `LITERAL+` before and after authentication. It omitted `UTF8=ACCEPT`. A capability check rejected Cyrillic input locally even though Yahoo accepted both date-restricted Ukrainian subject and body searches. Both returned the expected single UID. The updated MCP handler also passed in a separate process inside the running container.

[Search construction](../src/imap_mcp/imap/search.py) keeps three paths.

| Input and session | Search | Mailbox name |
| --- | --- | --- |
| ASCII terms | Existing quoted criteria | Modified UTF-7 |
| Unicode with both extensions advertised | Require successful `ENABLE` and explicit `ENABLED UTF8=ACCEPT`, then omit `CHARSET` | UTF-8 |
| Unicode when either extension is absent | `UID SEARCH CHARSET UTF-8` with synchronizing literals | Modified UTF-7 |

If enablement lacks confirmation, stop before selection. Python can already have switched its local encoding after a tagged success. Changing strategies in that session could mix incompatible encodings.

A synthetic command for `Київ` illustrates byte counting. The four letters occupy eight UTF-8 bytes.

```text
C: A1 UID SEARCH CHARSET UTF-8 ON 01-Dec-2026 SUBJECT {8}
S: + continue
C: Київ
```

Python 3.14's `imaplib` normally encodes command strings as ASCII. The adapter supplies a bound method through `client.literal`. Each continuation sends the raw value and, if needed, the next key and literal length. Python appends the line ending. This keeps all filters in a single AND search without relying on `LITERAL+`. Recheck this internal behavior on Python upgrades.

`test_unicode_search_literal_wire_format` exercises actual serialization with a synthetic transport, including multiple literals, quotes and backslashes. Also run `test_unicode_search_enables_utf8_before_opening_mailbox` and `test_unicode_search_fails_when_server_does_not_confirm_enabled`. Live evidence covers the two single-literal searches. A provider returning `NO [BADCHARSET ...]` yields `search_charset_unsupported`.

## YAHOO-005

### Restore the transfer encoding before decoding HTML

Two HTML newsletters showed broken links beginning with `3D"` and repeated `=0A` and `=09`. Yahoo omitted `Content-Transfer-Encoding` even when explicitly requested alongside `Content-Type`. Both complete headers declared quoted-printable. The first 4 KiB and subsequent 28 KiB of `TEXT` matched the complete messages byte for byte.

An earlier experiment sliced complete messages and retained their full headers. It passed while actual search still failed. Reproduce the real `HEADER.FIELDS` and `TEXT` sequence before changing the converter.

[Header recovery](../src/imap_mcp/imap/search.py) checks explicit text types with preview bytes and no transfer encoding. It restores a declared quoted-printable or base64 encoding from the bounded header. Never infer encoding from an isolated escape or decode already decoded text a second time. Both live extended previews then matched the first 300 characters of the individual snippets.

`test_search_recovers_omitted_transfer_encoding_before_preview_retry` covers selective recovery, genuine literal text and double decoding. The live examples exercised quoted-printable. Base64 recovery also has synthetic coverage.

## YAHOO-006

### Restore the outer boundary before traversing multipart mail

Four messages returned the right preview bytes but lacked an outer boundary in the selected headers. These included `multipart/alternative` and a `multipart/mixed` message containing a nested alternative. Python recorded `NoBoundaryInMultipartDefect` and `MultipartInvariantViolationDefect` without raising an exception. The parser could find no children to inspect.

For one failing message the full header held a 51-character boundary. Both 4 KiB and 32 KiB previews were empty without it. Another message remained unreadable even with its entire 18,062-byte MIME body. Increasing the body window cannot supply a missing header.

The [same recovery batch](../src/imap_mcp/imap/search.py) requests up to 16 KiB of `BODY.PEEK[HEADER]` per affected UID. Use recovered multipart headers for parsing only when the type matches and a boundary exists. Keep the selected fields for summary metadata. A truncated header can still omit the boundary. Avoid guessing it from body text.

After recovery, all five results of the original live search had 300-character snippets. Individual comparisons for both failing results and one working control matched exactly. The other two received length checks only.

Use `test_search_recovers_missing_multipart_boundaries_in_one_header_fetch` and [scenario 8](yahoo-live-test-scenarios.md#8-verify-html-search-previews-and-retrieval-consistency). See [preview limits](mail-content-extraction.md#preview-windows) for other reasons a snippet can remain empty.
