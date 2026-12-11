import asyncio
import imaplib
import json
import os
import threading
import time
import unittest
from datetime import date
from email import policy
from email.message import EmailMessage
from unittest.mock import patch

import httpx2

from imap_mcp.config import get_bind_port, get_log_level
from imap_mcp.imap import (
    ImapError,
    ImapSettings,
    SearchFilters,
    bulk_get_emails_by_id,
    get_email_by_id,
    list_mailboxes,
    search_mail,
)
from imap_mcp.message import attachment_summaries, message_body
from imap_mcp.server import create_server

SETTINGS = ImapSettings("imap.example.invalid", "test-user", "fixture-only")
PLAIN_EMAIL = b"Subject: Order confirmation\r\nFrom: shop@example.com\r\n\r\nYour order shipped.\r\n"


class ImapSearchTests(unittest.TestCase):
    def setUp(self):
        factory = self.enterContext(patch("imap_mcp.imap.imaplib.IMAP4_SSL"))
        self.client = factory.return_value
        self.client.select.return_value = "OK", [b"3"]
        self.client.response.return_value = "UIDVALIDITY", [b"42"]

    def test_search_fetches_only_selected_headers_and_sorts_by_uid(self):
        self.client.uid.side_effect = [
            ("OK", [b"9 2 11"]),
            (
                "OK",
                [
                    b"1 (FLAGS (\\Seen))",
                    (
                        b"2 (UID 9 BODY[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] {19}",
                        b"Subject: Earlier\r\n\r\n",
                    ),
                    b")",
                    (
                        b"3 (BODY[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] {44}",
                        b"Subject: =?utf-8?b?Q2Fmw6k=?=\r\nFrom: a@example.com\r\n\r\n",
                    ),
                    b" UID 11)",
                ],
            ),
        ]
        result = search_mail(
            SETTINGS,
            SearchFilters(
                sender="@example.com",
                subject='A "quote" \\',
                statuses=("UNSEEN",),
                since=date(2026, 12, 1),
            ),
            limit=2,
        )

        self.client.select.assert_called_once_with('"INBOX"', readonly=True)
        self.assertEqual(
            self.client.uid.call_args_list[0].args,
            (
                "SEARCH",
                "UNSEEN",
                "FROM",
                '"@example.com"',
                "SUBJECT",
                '"A \\"quote\\" \\\\"',
                "SINCE",
                "01-Dec-2026",
            ),
        )
        self.assertEqual(
            self.client.uid.call_args_list[1].args,
            (
                "FETCH",
                "11,9",
                "(UID BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])",
            ),
        )
        self.assertEqual(result.total_matches, 3)
        self.assertEqual(result.uid_validity, 42)
        self.assertEqual([message.uid for message in result.messages], [11, 9])
        self.assertEqual(result.messages[0].subject, "Café")
        self.assertEqual(result.messages[0].sender, "a@example.com")
        self.client.logout.assert_called_once()

    def test_empty_mailbox_skips_fetch(self):
        self.client.uid.return_value = "OK", [None]
        result = search_mail(SETTINGS, SearchFilters())
        self.assertEqual(result.total_matches, 0)
        self.assertEqual(result.messages, [])
        self.client.uid.assert_called_once_with("SEARCH", "ALL")

    def test_invalid_queries_fail_before_login(self):
        for filters in (
            SearchFilters(text="first\r\nsecond"),
            SearchFilters(since=date(2026, 12, 1), on=date(2026, 12, 4)),
        ):
            with self.subTest(filters=filters), self.assertRaises(ValueError):
                search_mail(SETTINGS, filters)
        with self.assertRaises(ValueError):
            search_mail(SETTINGS, SearchFilters(), mailbox="Inbox\r\nOther")
        self.client.login.assert_not_called()

    def test_failed_login_closes_connection_and_hides_provider_details(self):
        self.client.login.side_effect = imaplib.IMAP4.error("private provider response")
        with self.assertRaisesRegex(ImapError, "^IMAP login failed") as caught:
            search_mail(SETTINGS, SearchFilters())
        self.assertNotIn("private provider response", str(caught.exception))
        self.client.logout.assert_called_once()

    def test_unicode_search_enables_utf8_before_opening_mailbox(self):
        self.client.capabilities = ("IMAP4REV1", "ENABLE", "UTF8=ACCEPT")
        self.client.enable.return_value = "OK", [b""]
        self.client.response.side_effect = lambda code: {
            "ENABLED": ("ENABLED", [b"UTF8=ACCEPT"]),
            "UIDVALIDITY": ("UIDVALIDITY", [b"42"]),
        }[code]
        self.client.uid.return_value = "OK", [b""]
        search_mail(SETTINGS, SearchFilters(subject="Café"), mailbox="Café & Travel")
        self.client.enable.assert_called_once_with("UTF8=ACCEPT")
        self.client.select.assert_called_once_with('"Café & Travel"', readonly=True)
        self.client.uid.assert_called_once_with("SEARCH", "SUBJECT", '"Café"')
        methods = [call[0] for call in self.client.method_calls]
        self.assertLess(methods.index("enable"), methods.index("select"))

    def test_unicode_search_fails_when_server_does_not_confirm_enabled(self):
        self.client.capabilities = ("IMAP4REV1", "ENABLE", "UTF8=ACCEPT")
        self.client.enable.return_value = "OK", [b""]
        self.client.response.return_value = "ENABLED", [None]
        with self.assertRaisesRegex(ImapError, "could not enable UTF-8 search"):
            search_mail(SETTINGS, SearchFilters(subject="Café"))
        self.client.select.assert_not_called()

    def test_transport_error_skips_logout_and_shuts_down_socket(self):
        self.client.uid.side_effect = TimeoutError("timed out")
        with self.assertRaisesRegex(ImapError, "failed or timed out"):
            search_mail(SETTINGS, SearchFilters())
        self.client.logout.assert_not_called()
        self.client.shutdown.assert_called_once()

    def test_fetch_handles_empty_non_literal_body_and_malformed_headers(self):
        self.client.uid.side_effect = [
            ("OK", [b"10 11"]),
            (
                "OK",
                [
                    b'1 (UID 10 BODY[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] "")',
                    (
                        b"2 (UID 11 BODY[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] {32}",
                        b"Subject: Valid\r\nFrom: a@b.test\r\n",
                    ),
                    b")",
                ],
            ),
        ]
        with patch(
            "imap_mcp.imap.BytesHeaderParser.parsebytes",
            side_effect=[
                ValueError("malformed header"),
                EmailMessage(policy=policy.compat32),
                EmailMessage(policy=policy.default),
            ],
        ):
            result = search_mail(SETTINGS, SearchFilters(), limit=5)
        self.assertEqual([message.uid for message in result.messages], [11, 10])

    def test_list_mailboxes_skips_malformed_entries_and_decodes_utf8_fallback(self):
        self.client.list.return_value = (
            "OK",
            [
                b'() "/" INBOX',
                b"unexpected unparseable line",
                (b'() "/" {5}', "Café".encode()),
                b"",
            ],
        )
        result = list_mailboxes(SETTINGS)
        self.assertEqual([box.name for box in result.mailboxes], ["INBOX", "Café"])

    def test_lists_selectable_mailboxes_and_searches_by_the_returned_name(self):
        self.client.list.return_value = (
            "OK",
            [
                b'() "/" INBOX',
                b'(\\Noselect) "/" Shared',
                b'(\\NonExistent) "/" Missing',
                b'(\\Archive) NIL "Saved \\"Notes\\""',
                (b'(\\HasNoChildren) "/" {18}', b"Caf&AOk- &- Travel"),
                b"",
                b'() "/" "Shared/Invoices"',
            ],
        )
        result = list_mailboxes(SETTINGS)
        self.client.list.assert_called_once_with()
        self.client.select.assert_not_called()
        self.assertEqual(result.default_mailbox, "INBOX")
        self.assertEqual(
            [box.name for box in result.mailboxes],
            [
                "INBOX",
                'Saved "Notes"',
                "Café & Travel",
                "Shared/Invoices",
            ],
        )
        self.assertEqual(result.mailboxes[1].flags, [r"\Archive"])

        self.client.uid.return_value = "OK", [b""]
        selected = result.mailboxes[2].name
        search = search_mail(
            SETTINGS, SearchFilters(subject="receipt"), mailbox=selected
        )
        self.client.select.assert_called_once_with(
            '"Caf&AOk- &- Travel"', readonly=True
        )
        self.assertEqual(search.mailbox, selected)

    def test_reads_html_message_with_attachment_metadata(self):
        message = EmailMessage(policy=policy.SMTP)
        message["Subject"] = "Faktúra"
        message.set_content("<h1>Invoice</h1><p>Payment received</p>", subtype="html")
        message.add_attachment(
            b"abc", maintype="application", subtype="pdf", filename="invoice.pdf"
        )
        raw = message.as_bytes()
        self.client.uid.return_value = (
            "OK",
            [(b"4 (BODY[]<0> {%d}" % len(raw), raw), b" UID 12)"],
        )

        result = get_email_by_id(SETTINGS, "Café & Travel", 42, 12)

        self.client.select.assert_called_once_with(
            '"Caf&AOk- &- Travel"', readonly=True
        )
        self.client.uid.assert_called_once_with(
            "FETCH", "12", "(UID BODY.PEEK[]<0.5242881>)"
        )
        self.assertEqual(result.email.subject, "Faktúra")
        self.assertEqual(result.email.body.content, "# Invoice\n\nPayment received")
        self.assertEqual(result.email.body.content_format, "markdown")
        (attachment,) = result.email.attachments
        self.assertEqual(
            (attachment.attachment_id, attachment.filename, attachment.size),
            ("part:2", "invoice.pdf", 3),
        )

    def test_bulk_read_keeps_request_order_and_reports_missing_or_oversized_messages(
        self,
    ):
        large = b"x" * (len(PLAIN_EMAIL) + 1)
        self.client.uid.return_value = (
            "OK",
            [
                (b"1 (UID 2 BODY[]<0> {%d}" % len(PLAIN_EMAIL), PLAIN_EMAIL),
                b")",
                (b"2 (UID 3 BODY[]<0> {%d}" % len(large), large),
                b")",
                (b"5 (UID 5 BODY[]<0> {%d}" % len(PLAIN_EMAIL), PLAIN_EMAIL),
                b")",
            ],
        )
        with patch("imap_mcp.imap.MAX_EMAIL_BYTES", len(PLAIN_EMAIL)):
            result = bulk_get_emails_by_id(SETTINGS, "Archive", 42, [5, 4, 2, 3, 5])

        self.assertEqual([email.uid for email in result.emails], [5, 2])
        self.assertEqual(result.emails[0].body.content, "Your order shipped.")
        self.assertEqual(
            [(failure.uid, failure.reason) for failure in result.failures],
            [
                (4, "not_found"),
                (3, "too_large"),
            ],
        )
        self.assertEqual(self.client.uid.call_args.args[1], "5,4,2,3")

    def test_stale_mailbox_reference_stops_before_fetch(self):
        with self.assertRaisesRegex(ImapError, "UIDVALIDITY changed"):
            get_email_by_id(SETTINGS, "Archive", 41, 12)
        self.client.uid.assert_not_called()
        self.client.logout.assert_called_once()


class McpHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovers_and_calls_search_over_streamable_http(self):
        from mcp.server.transport_security import TransportSecuritySettings

        app = create_server(SETTINGS).streamable_http_app(
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(allowed_hosts=["localhost"]),
        )
        captured = self.enterContext(self.assertLogs(level="INFO"))
        transport = httpx2.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=transport,
                base_url="http://localhost",
                headers={"accept": "application/json, text/event-stream"},
            ) as http,
        ):

            async def rpc(method, params):
                response = await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": method,
                        "params": params,
                    },
                )
                self.assertEqual(response.status_code, 200)
                return response.json()["result"]

            init = await rpc(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "integration test", "version": "0.1.0"},
                },
            )
            http.headers["MCP-Protocol-Version"] = init["protocolVersion"]
            tools = (await rpc("tools/list", {}))["tools"]
            self.assertEqual(
                {tool["name"] for tool in tools},
                {
                    "list_mailboxes",
                    "search_mail",
                    "get_email_by_id",
                    "bulk_get_emails_by_id",
                },
            )
            for tool in tools:
                self.assertTrue(tool["annotations"]["readOnlyHint"])
                self.assertIn("outputSchema", tool)
            with patch("imap_mcp.imap.imaplib.IMAP4_SSL") as factory:
                mailbox = factory.return_value
                mailbox.list.return_value = (
                    "OK",
                    [b'() "/" INBOX', b'(\\Archive) "/" Archive'],
                )
                mailbox.select.return_value = "OK", [b"0"]
                mailbox.response.return_value = "UIDVALIDITY", [b"42"]
                mailbox.uid.return_value = "OK", [b""]
                folders = await rpc(
                    "tools/call", {"name": "list_mailboxes", "arguments": {}}
                )
                self.assertEqual(
                    folders["structuredContent"],
                    {
                        "default_mailbox": "INBOX",
                        "mailboxes": [
                            {"name": "INBOX", "flags": []},
                            {"name": "Archive", "flags": [r"\Archive"]},
                        ],
                    },
                )
                result = await rpc(
                    "tools/call",
                    {
                        "name": "search_mail",
                        "arguments": {
                            "since": "2026-12-01",
                            "limit": 2,
                            "text": "private query",
                        },
                    },
                )
                self.assertEqual(
                    result["structuredContent"],
                    {
                        "mailbox": "INBOX",
                        "uid_validity": 42,
                        "total_matches": 0,
                        "messages": [],
                    },
                )
                mailbox.uid.assert_called_once_with(
                    "SEARCH", "TEXT", '"private query"', "SINCE", "01-Dec-2026"
                )
                self.assertEqual(mailbox.select.call_args.args, ('"INBOX"',))
                selected = await rpc(
                    "tools/call",
                    {
                        "name": "search_mail",
                        "arguments": {"mailbox": "Archive"},
                    },
                )
                self.assertEqual(selected["structuredContent"]["mailbox"], "Archive")
                self.assertEqual(mailbox.select.call_args.args, ('"Archive"',))
                mailbox.uid.return_value = (
                    "OK",
                    [
                        (b"1 (UID 7 BODY[]<0> {%d}" % len(PLAIN_EMAIL), PLAIN_EMAIL),
                        b")",
                    ],
                )
                args = {"mailbox": "Archive", "uid_validity": 42}
                single = await rpc(
                    "tools/call",
                    {
                        "name": "get_email_by_id",
                        "arguments": {**args, "uid": 7},
                    },
                )
                self.assertEqual(
                    single["structuredContent"]["email"]["body"]["content"],
                    "Your order shipped.",
                )
                bulk = await rpc(
                    "tools/call",
                    {
                        "name": "bulk_get_emails_by_id",
                        "arguments": {**args, "uids": [7, 8]},
                    },
                )
                self.assertEqual(
                    bulk["structuredContent"]["emails"],
                    [single["structuredContent"]["email"]],
                )
                self.assertEqual(
                    bulk["structuredContent"]["failures"],
                    [{"uid": 8, "reason": "not_found"}],
                )
                mailbox.login.side_effect = imaplib.IMAP4.error(
                    "private login response"
                )
                failed = await rpc(
                    "tools/call", {"name": "list_mailboxes", "arguments": {}}
                )
                self.assertTrue(failed["isError"])
                mailbox.login.side_effect = None
                mailbox.uid.side_effect = RuntimeError("private exception text")
                failed = await rpc(
                    "tools/call", {"name": "search_mail", "arguments": {}}
                )
                self.assertTrue(failed["isError"])
                self.assertIn(
                    "The tool failed unexpectedly.", failed["content"][0]["text"]
                )
                self.assertNotIn("private exception text", failed["content"][0]["text"])

        events = [
            json.loads(record.getMessage())
            for record in captured.records
            if record.name == "imap_mcp.server"
        ]
        started = {
            event["trace_id"]: event["tool_name"]
            for event in events
            if event["event"] == "tool_execution_started"
        }
        finished = [
            event for event in events if event["event"] == "tool_execution_completed"
        ]
        self.assertEqual(
            started, {event["trace_id"]: event["tool_name"] for event in finished}
        )
        self.assertTrue(all(event["latency_ms"] >= 0 for event in finished))
        (partial,) = [
            event for event in finished if event["outcome"] == "partial_failure"
        ]
        self.assertEqual(partial["failure_reasons"], {"not_found": 1})
        self.assertEqual(
            {event["reason"] for event in finished if "reason" in event},
            {
                "authentication_failed",
                "unexpected_error",
            },
        )
        log_text = "\n".join(captured.output)
        for secret in (
            "private query",
            "Your order shipped",
            "private login response",
            "private exception text",
            "fixture-only",
        ):
            self.assertNotIn(secret, log_text)

    async def test_limits_concurrent_imap_tool_executions(self):
        from mcp.server.transport_security import TransportSecuritySettings

        app = create_server(SETTINGS, max_concurrent_requests=2).streamable_http_app(
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(allowed_hosts=["localhost"]),
        )
        active = 0
        max_active = 0
        lock = threading.Lock()

        def slow_list():
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return "OK", [b'() "/" INBOX']

        transport = httpx2.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=transport,
                base_url="http://localhost",
                headers={"accept": "application/json, text/event-stream"},
            ) as http,
        ):
            init = (
                await http.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "concurrency test", "version": "1"},
                        },
                    },
                )
            ).json()["result"]
            http.headers["MCP-Protocol-Version"] = init["protocolVersion"]

            with patch("imap_mcp.imap.imaplib.IMAP4_SSL") as factory:
                factory.return_value.list.side_effect = slow_list
                responses = await asyncio.gather(
                    *(
                        http.post(
                            "/mcp",
                            json={
                                "jsonrpc": "2.0",
                                "id": idx,
                                "method": "tools/call",
                                "params": {"name": "list_mailboxes", "arguments": {}},
                            },
                        )
                        for idx in range(2, 6)
                    )
                )
            self.assertTrue(all(response.status_code == 200 for response in responses))
            self.assertLessEqual(max_active, 2)


class ConfigTests(unittest.TestCase):
    def test_bind_port_and_log_level_validation(self):
        with patch.dict(os.environ, {"MCP_BIND_PORT": "9001"}, clear=False):
            self.assertEqual(get_bind_port(), 9001)
        with (
            patch.dict(os.environ, {"MCP_BIND_PORT": "70000"}, clear=False),
            self.assertRaises(ValueError),
        ):
            get_bind_port()
        with patch.dict(os.environ, {"MCP_LOG_LEVEL": "warning"}, clear=False):
            self.assertEqual(get_log_level(), "WARNING")
        with (
            patch.dict(os.environ, {"MCP_LOG_LEVEL": "NOTALEVEL"}, clear=False),
            self.assertRaises(ValueError),
        ):
            get_log_level()

    def test_imap_settings_from_env_validation(self):
        env = {
            "IMAP_HOST": "imap.example.invalid",
            "IMAP_USERNAME": "user@example.invalid",
            "IMAP_PASSWORD": "secret",
            "IMAP_PORT": "993",
            "IMAP_TIMEOUT_SECONDS": "5",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = ImapSettings.from_env()
        self.assertEqual(
            (settings.host, settings.port, settings.timeout),
            ("imap.example.invalid", 993, 5.0),
        )
        with (
            patch.dict(os.environ, {**env, "IMAP_TIMEOUT_SECONDS": "nan"}, clear=True),
            self.assertRaises(ValueError),
        ):
            ImapSettings.from_env()


class MessageParsingTests(unittest.TestCase):
    def test_multipart_related_normalizes_content_id_angle_brackets(self):
        message = EmailMessage()
        message.make_related()
        message.set_param("start", "body@example.test")
        image = EmailMessage()
        image.set_content(b"\x89PNG", maintype="image", subtype="png")
        image["Content-ID"] = "<logo@example.test>"
        html = EmailMessage()
        html.set_content("<p>Primary body</p>", subtype="html")
        html["Content-ID"] = "<body@example.test>"
        message.attach(image)
        message.attach(html)

        body = message_body(message)
        self.assertIsNotNone(body)
        self.assertEqual(body.content, "Primary body")
        self.assertEqual(body.content_format, "markdown")

    def test_multipart_mixed_keeps_primary_html_over_trailing_plain_footer(self):
        message = EmailMessage()
        message.make_mixed()
        html = EmailMessage()
        html.set_content("<p>Main newsletter content</p>", subtype="html")
        footer = EmailMessage()
        footer.set_content("Unsubscribe footer")
        message.attach(html)
        message.attach(footer)

        body = message_body(message)
        self.assertIsNotNone(body)
        self.assertEqual(body.content, "Main newsletter content")
        self.assertEqual(body.content_format, "markdown")

    def test_multipart_alternative_prefers_plain_text(self):
        message = EmailMessage()
        message.set_content("Plain version")
        message.add_alternative("<p>HTML version</p>", subtype="html")

        body = message_body(message)
        self.assertIsNotNone(body)
        self.assertEqual(body.content, "Plain version")
        self.assertEqual(body.content_format, "text")

    def test_truncates_oversized_body_and_attachment_lists(self):
        message = EmailMessage()
        message.set_content("a" * 50)
        for index in range(3):
            message.add_attachment(
                b"x",
                maintype="application",
                subtype="octet-stream",
                filename=f"{index}.bin",
            )

        with (
            patch("imap_mcp.message.MAX_BODY_CHARS", 10),
            patch("imap_mcp.message.MAX_ATTACHMENTS", 2),
        ):
            body = message_body(message)
            attachments, truncated = attachment_summaries(message)

        self.assertIsNotNone(body)
        self.assertEqual((body.content, body.truncated), ("a" * 10, True))
        self.assertEqual((len(attachments), truncated), (2, True))
