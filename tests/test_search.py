import asyncio
import base64
import imaplib
import json
import os
import threading
import time
import unittest
from contextlib import nullcontext
from datetime import date
from email import message_from_bytes, policy
from email.message import EmailMessage
from unittest.mock import patch

import httpx2

from imap_mcp.config import get_bind_port, get_log_level
from imap_mcp.imap import (
    ImapError,
    ImapSettings,
    InvalidToolArguments,
    SearchFilters,
    bulk_get_emails_by_id,
    download_attachment,
    get_attachment,
    get_email_by_id,
    list_mailboxes,
    move_message,
    search_mail,
)
from imap_mcp.message import attachment_summaries, message_bodies
from imap_mcp.server import create_server

SETTINGS = ImapSettings("imap.example.invalid", "test-user", "fixture-only")
PLAIN_EMAIL = b"Subject: Order confirmation\r\nFrom: shop@example.com\r\n\r\nYour order shipped.\r\n"


class ImapSearchTests(unittest.TestCase):
    def setUp(self):
        factory = self.enterContext(patch("imap_mcp.imap.connection.imaplib.IMAP4_SSL"))
        self.client = factory.return_value
        self.client.select.return_value = "OK", [b"3"]
        self.client.response.return_value = "UIDVALIDITY", [b"42"]

    def test_search_fetches_selected_headers_and_previews_and_sorts_by_uid(self):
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
                        b"Subject: =?utf-8?b?Q2Fmw6k=?=\r\nFrom: a@example.com\r\nList-ID: promo\r\nBcc: other@example.com\r\n\r\n",
                    ),
                    b" UID 11)",
                ],
            ),
            ("OK", [(b"3 (UID 11 BODY[TEXT]<0> {5}", b"Hello"), b")"]),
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
        command, ids, query = self.client.uid.call_args_list[1].args
        self.assertEqual((command, ids), ("FETCH", "11,9"))
        self.assertIn("BODY.PEEK[HEADER.FIELDS", query)
        self.assertIn("LIST-UNSUBSCRIBE", query)
        self.assertIn("BODY.PEEK[TEXT]<0.4096>", self.client.uid.call_args.args[2])
        self.assertEqual(result.messages[0].snippet, "Hello")
        self.assertEqual(result.messages[0].bulk_headers, {"list_id": "promo"})
        self.assertEqual(result.messages[0].bcc, "other@example.com")
        self.assertEqual(result.total_matches, 3)
        self.assertEqual(result.uid_validity, 42)
        self.assertEqual([message.uid for message in result.messages], [11, 9])
        self.assertEqual(result.messages[0].subject, "Café")
        self.assertEqual(result.messages[0].sender, "a@example.com")
        self.client.logout.assert_called_once()

    def test_placeholder_preview_and_both_reads(self):
        for padding in ("", "&zwnj;&nbsp;" * 500):
            with self.subTest(padded=bool(padding)):
                msg = EmailMessage(policy=policy.SMTP)
                msg.set_content("Plain text version not available")
                msg.add_alternative(
                    "<p>" + padding + "Test item: Hand cream</p>",
                    subtype="html",
                    cte="quoted-printable",
                )
                raw = msg.as_bytes()
                headers, body = raw.split(b"\r\n\r\n", 1)
                chunks = [headers, body[:4096]]
                if padding:
                    self.assertGreater(len(body), 4096)
                    chunks.append(body[4096:])
                self.client.uid.side_effect = [("OK", [b"1"])] + [
                    ("OK", [(b"1 (UID 1 BODY[] {100}", data), b")"])
                    for data in [*chunks, raw, raw]
                ]
                preview = search_mail(SETTINGS, SearchFilters()).messages[0]
                email = get_email_by_id(SETTINGS, "INBOX", 42, 1).email
                bulk = bulk_get_emails_by_id(SETTINGS, "INBOX", 42, [1])
                self.assertEqual(bulk.emails, [email])
                self.assertEqual(preview.snippet, "Test item: Hand cream")
                self.assertEqual(email.snippet, preview.snippet)
                self.assertEqual(
                    [b.content for b in email.bodies],
                    ["Plain text version not available", preview.snippet],
                )
                self.assertEqual(email.bodies[1].content_format, "markdown")
                self.assertFalse(any(b.truncated for b in email.bodies))
                self.assertFalse(email.bodies_truncated)
                self.assertEqual(email.body_limit_reasons, [])

    def test_search_extends_noisy_preview_and_matches_full_read(self):
        message = EmailMessage(policy=policy.SMTP)
        message["Cc"] = "team@example.com"
        message["In-Reply-To"] = "<parent@example.com>"
        message["References"] = "<root@example.com>"
        message.set_content(
            "font-family: Arial; font-size: 12px;\n" + "boilerplate\n" * 400
        )
        message.add_alternative(
            "<p>Your order <strong>ships tomorrow</strong>.</p>", subtype="html"
        )
        raw = message.as_bytes()
        headers, body = raw.split(b"\r\n\r\n", 1)

        def response(data):
            return "OK", [(b"1 (UID 1 BODY[] {100}", data), b")"]

        self.client.uid.side_effect = [
            ("OK", [b"1"]),
            response(headers),
            response(body[:4096]),
            response(body[4096:]),
            response(raw),
        ]
        summary = search_mail(SETTINGS, SearchFilters()).messages[0]
        self.assertIn(
            "CC IN-REPLY-TO REFERENCES", self.client.uid.call_args_list[1].args[2]
        )
        self.assertIn("<4096.28672>", self.client.uid.call_args.args[2])
        self.assertEqual(summary.cc, "team@example.com")
        self.assertEqual(summary.in_reply_to, "<parent@example.com>")
        self.assertEqual(summary.references, "<root@example.com>")
        self.assertIsNone(summary.bulk_headers)
        self.assertEqual(summary.snippet, "Your order **ships tomorrow**.")
        email = get_email_by_id(SETTINGS, "INBOX", 42, 1).email
        self.assertEqual(email.snippet, summary.snippet)
        self.assertEqual(email.bodies[1].mime_type, "text/html")

    def test_search_recovers_missing_multipart_boundaries_in_one_header_fetch(self):
        def response(parts):
            entries = []
            for uid, data in parts.items():
                entries.extend(
                    [(f"1 (UID {uid} BODY[] {{{len(data)}}}".encode(), data), b")"]
                )
            return "OK", entries

        message = EmailMessage(policy=policy.SMTP)
        message.set_content("Account update. " * 120)
        message.add_alternative("<p>Alternative</p>" * 500, subtype="html")
        message.set_boundary("long-boundary-" * 4)
        raw = message.as_bytes()
        headers, body = raw.split(b"\r\n\r\n", 1)
        self.assertIn(b"\r\n boundary=", headers)
        selected = b"Subject: Selected\r\nContent-Type: multipart/alternative;\r\n\r\n"
        mixed = b"Content-Type: multipart/mixed;\r\n\r\n"
        nested = b"--outer\r\n" + raw + b"\r\n--outer--\r\n"
        self.client.uid.side_effect = [
            ("OK", [b"1 2 3"]),
            response({1: selected, 2: mixed, 3: headers}),
            response({1: body[:4096], 2: nested[:4096], 3: body[:4096]}),
            response(
                {
                    2: b'Content-Type: multipart/mixed;\r\n boundary="outer"\r\n\r\n',
                    1: headers + b"\r\n\r\n",
                }
            ),
            response({1: raw}),
        ]
        result = search_mail(SETTINGS, SearchFilters())
        self.client.select.assert_called_once_with('"INBOX"', readonly=True)
        self.client.uid.assert_called_with(
            "FETCH", "1,2", "(UID BODY.PEEK[HEADER]<0.16384>)"
        )
        self.assertEqual(result.messages[-1].subject, "Selected")
        full = get_email_by_id(SETTINGS, "INBOX", 42, 1).email
        self.assertEqual(full.snippet, ("Account update. " * 120)[:300])
        self.assertEqual([m.snippet for m in result.messages], [full.snippet] * 3)

    def test_search_recovers_omitted_transfer_encoding_before_preview_retry(self):
        def response(parts):
            entries = []
            for uid, data in parts.items():
                entries.extend(
                    [(f"1 (UID {uid} BODY[] {{{len(data)}}}".encode(), data), b")"]
                )
            return "OK", entries

        headers = b"Subject: Selected\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        qp = b"Content-Transfer-Encoding: quoted-printable\r\n" + headers
        encoded = (
            b'<a href=3D"https://example.org/click?ref=3Dabc=\r\ndef">FLIGHTS &amp; TRAVEL INFO</a>'
            b'<a href=3D"https://example.org/click">MANAGE BOOKINGS</a>'
            + b"=0A=09" * 800
            + b"<p>Caf=C3=A9: <strong>delivery tomorrow</strong>. Literal =3D09</p>"
        )
        expected = "Café: **delivery tomorrow**. Literal =09"
        self.client.uid.side_effect = [
            ("OK", [b"1 2 3 4"]),
            response({1: headers, 2: headers, 3: qp, 4: headers}),
            response(
                {
                    1: encoded[:4096],
                    2: base64.b64encode(b"<p>Invoice</p>"),
                    3: b"Literal =3D0A",
                    4: b"Plain =09",
                }
            ),
            response(
                {
                    4: headers,
                    2: b"Content-Transfer-Encoding: base64\r\n" + headers,
                    1: qp.replace(b"Selected", b"Other"),
                }
            ),
            response({1: encoded[4096:]}),
            response({1: qp + encoded}),
        ]
        result = search_mail(SETTINGS, SearchFilters())
        self.assertEqual(
            self.client.uid.call_args_list[3].args,
            ("FETCH", "1,2,4", "(UID BODY.PEEK[HEADER]<0.16384>)"),
        )
        self.assertEqual(
            self.client.uid.call_args_list[4].args,
            ("FETCH", "1", "(UID BODY.PEEK[TEXT]<4096.28672>)"),
        )
        self.assertEqual(
            [x.snippet for x in result.messages],
            ["Plain =09", "Literal =0A", "Invoice", expected],
        )
        self.assertEqual(result.messages[-1].subject, "Selected")
        email = get_email_by_id(SETTINGS, "INBOX", 42, 1).email
        self.assertEqual(email.snippet, expected)
        self.assertIn("https://example.org/click?ref=abcdef", email.bodies[0].content)
        self.assertIn("MANAGE BOOKINGS", email.bodies[0].content)

    def test_layout_tables_trigger_extended_preview_and_match_message_reads(self):
        message = EmailMessage(policy=policy.SMTP)
        article = "Delivery tomorrow. " * 25
        message.set_content(
            '<table><tr><td><a href="https://example.org/track">View In Browser</a>'
            + "<table><tr><td>&nbsp;</td><td></td></tr></table>" * 100
            + f"</td></tr></table><p>{article}</p>",
            subtype="html",
            cte="8bit",
        )
        raw = message.as_bytes()
        headers, body = raw.split(b"\r\n\r\n", 1)

        def response(data):
            return "OK", [(b"1 (UID 1 BODY[] {100}", data), b")"]

        self.client.uid.side_effect = [
            ("OK", [b"1"]),
            response(headers),
            response(body[:4096]),
            response(body[4096:]),
            response(raw),
            response(raw),
        ]
        summary = search_mail(SETTINGS, SearchFilters()).messages[0]
        self.assertIn("BODY.PEEK[TEXT]<4096.28672>", self.client.uid.call_args.args[2])
        self.assertEqual(summary.snippet, article[:300])
        email = get_email_by_id(SETTINGS, "INBOX", 42, 1).email
        bulk = bulk_get_emails_by_id(SETTINGS, "INBOX", 42, [1])
        self.assertEqual(email.snippet, summary.snippet)
        self.assertEqual(bulk.emails[0].snippet, summary.snippet)
        self.assertIn(
            "[View In Browser](https://example.org/track)", email.bodies[0].content
        )
        self.assertIn("| --- |", email.bodies[0].content)

    def test_preview_keeps_meaningful_cells_links_and_plain_text(self):
        for subtype, content, expected in [
            (
                "html",
                (
                    "<table><tr><th>Item</th><th>Total</th></tr>"
                    "<tr><td>Coffee</td><td>€12.50</td></tr></table>"
                ),
                "Item Total Coffee €12.50",
            ),
            (
                "html",
                (
                    '<a href="https://example.org/a(b)?id=123">Track order</a>'
                    "<p>https://example.org/meeting</p>"
                ),
                "Track order https://example.org/meeting",
            ),
            ("html", "<p>View this email in your browser</p><p>Unsubscribe</p>", None),
            (
                "html",
                (
                    "<p>\u200b&nbsp;\u00ad</p><p>Ваше замовлення <b>готове</b></p>"
                    "<p>Your request to unsubscribe has been processed.</p>"
                ),
                "Ваше замовлення **готове** Your request to unsubscribe has been processed.",
            ),
            ("plain", "| --- | text |\nUnsubscribe", "| --- | text | Unsubscribe"),
        ]:
            with self.subTest(content=content):
                message = EmailMessage(policy=policy.SMTP)
                message.set_content(content, subtype=subtype)
                self.client.uid.return_value = (
                    "OK",
                    [(b"1 (UID 1 BODY[] {100}", message.as_bytes()), b")"],
                )
                email = get_email_by_id(SETTINGS, "INBOX", 42, 1).email
                self.assertEqual(email.snippet, expected)

    def test_verified_move_without_mapping_and_quoted_destinations(self):
        for name, quoted in [
            ("promo-auto", '"promo-auto"'),
            ("My folder", '"My folder"'),
            ('A "quote"', r'"A \"quote\""'),
        ]:
            for exists in (True, False):
                with self.subTest(name=name, exists=exists):
                    self.client.reset_mock()
                    self.client.capability.return_value = "OK", [b"MOVE"]
                    folders = [b'() "/" INBOX']
                    if exists:
                        folders.append(b'() "/" ' + quoted.encode())
                    self.client.list.return_value = "OK", folders
                    self.client.create.return_value = "OK", []
                    self.client.response.side_effect = [
                        ("UIDVALIDITY", [b"42"]),
                        ("COPYUID", [None]),
                    ]
                    self.client.uid.side_effect = [
                        ("OK", [b"2"]),
                        ("OK", [None]),
                        ("OK", [b""]),
                    ]
                    result = move_message(SETTINGS, "INBOX", name, 42, [2, 3])
                    self.client.list.assert_called_once_with()
                    if exists:
                        self.client.create.assert_not_called()
                    else:
                        self.client.create.assert_called_once_with(quoted)
                    self.assertEqual(
                        self.client.uid.call_args_list[1].args, ("MOVE", "2", quoted)
                    )
                    self.assertEqual(result.moved_uids, [2])
                    self.assertEqual(result.destination_uids, {})
                    self.assertEqual(result.failures[0].reason, "message_not_found")

    def test_invalid_destination_before_connection(self):
        for name in ("   ", "x" * 101, "X\r\nY"):
            with self.assertRaises(InvalidToolArguments):
                move_message(SETTINGS, "INBOX", name, 42, [1])
        self.client.login.assert_not_called()

    def test_unreliable_discovery_prevents_writes(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.uid.return_value = "OK", [b"1"]
        self.client.list.side_effect = [
            ("OK", [b'() "/" INBOX', b"not-a-valid-list-response"]),
            ("OK", [None]),
            TimeoutError(),
            ("NO", []),
        ]
        for _ in range(4):
            with self.assertRaises(ImapError):
                move_message(SETTINGS, "INBOX", "promo-auto", 42, [1])
        self.client.create.assert_not_called()
        self.assertTrue(
            all(call.args[0] == "SEARCH" for call in self.client.uid.call_args_list)
        )

    def test_creation_rejection_stops_move(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.uid.return_value = "OK", [b"1"]
        self.client.list.return_value = "OK", [b'() "/" INBOX']
        self.client.create.return_value = "NO", []
        with self.assertRaises(ImapError) as error:
            move_message(SETTINGS, "INBOX", "promo-auto", 42, [1])
        self.assertEqual(error.exception.reason, "create_failed")
        self.client.uid.assert_called_once_with("SEARCH", "UID", "1")

    def test_single_read_discovers_large_attachment(self):
        message = EmailMessage(policy=policy.SMTP)
        message.set_content("report")
        message.add_attachment(
            b"a" * (5 * 1024 * 1024 + 1),
            maintype="text",
            subtype="plain",
            filename="report.txt",
        )
        raw = message.as_bytes()
        self.client.uid.return_value = "OK", [(b"1 (UID 9 BODY[] {100}", raw), b")"]
        result = get_email_by_id(SETTINGS, "Travel/Trips", 42, 9)
        self.assertEqual(result.email.attachments[0].attachment_id, "part:2")
        attachment = self.read_part("text/plain", b"a" * (5 * 1024 * 1024 + 1))
        self.assertTrue(attachment.truncated)
        self.assertEqual(len(attachment.content), 100000)

    def test_move_nested_mailbox_creation_and_mapping(self):
        self.client.capability.return_value = "OK", [b"IMAP4rev1 MOVE UIDPLUS"]
        self.client.response.side_effect = [
            ("UIDVALIDITY", [b"42"]),
            ("COPYUID", [b"57 4:5 10:11"]),
        ]
        self.client.uid.side_effect = [
            ("OK", [b"4 5"]),
            ("OK", [None]),
        ]
        self.client.list.return_value = "OK", [b'() "/" INBOX']
        self.client.create.return_value = "OK", []
        result = move_message(SETTINGS, "Travel/Trips", "Saved/Café", 42, [4, 5, 6, 4])
        self.client.select.assert_called_once_with('"Travel/Trips"', readonly=False)
        self.client.create.assert_called_once_with('"Saved/Caf&AOk-"')
        self.assertEqual(
            self.client.uid.call_args.args, ("MOVE", "4,5", '"Saved/Caf&AOk-"')
        )
        self.assertEqual(result.destination_uids, {"4": 10, "5": 11})
        self.assertEqual(result.destination_uid_validity, 57)
        self.assertEqual(result.moved_uids, [4, 5])
        self.assertEqual(result.failed_uids, [6])
        self.client.logout.assert_called_once_with()

    def test_partial_move_checks_unmapped_source_messages(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.list.return_value = "OK", [b'() "/" Archive']
        self.client.response.side_effect = [
            ("UIDVALIDITY", [b"42"]),
            ("COPYUID", [b"55 1 11"]),
        ]
        self.client.uid.side_effect = [
            ("OK", [b"1 2 3"]),
            ("NO", [b"partial"]),
            ("OK", [b"2"]),
        ]
        result = move_message(SETTINGS, "Saved", "Archive", 42, [1, 2, 3])
        self.assertEqual(result.moved_uids, [1])
        self.assertEqual(result.failed_uids, [2])
        self.assertEqual(result.failures[0].reason, "move_rejected")
        self.assertEqual(result.uncertain_uids, [3])
        self.client.create.assert_not_called()

    def test_unverified_move_without_mapping(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.list.return_value = "OK", [b'() "/" Archive']
        self.client.response.side_effect = [
            ("UIDVALIDITY", [b"42"]),
            ("COPYUID", [None]),
        ]
        self.client.uid.side_effect = [("OK", [b"1"]), ("OK", [None]), ("OK", [None])]
        result = move_message(SETTINGS, "Saved", "Archive", 42, [1])
        self.assertEqual(result.uncertain_uids, [1])
        self.assertEqual(result.moved_uids, [])
        self.client.logout.assert_called_once_with()

    def test_move_requires_native_support(self):
        self.client.capability.return_value = "OK", [b"IMAP4rev1 UIDPLUS"]
        with self.assertRaises(ImapError):
            move_message(SETTINGS, "Saved", "Archive", 42, [1])
        self.client.uid.assert_not_called()
        self.client.create.assert_not_called()

    def test_full_message_metadata(self):
        raw = (
            b"Delivered-To: me@example.com\r\nList-Unsubscribe: <mailto:off@example.com>\r\nPrecedence: bulk\r\nAuto-Submitted: auto-generated\r\nFeedback-ID: campaign\r\n\r\n"
            + b"x" * 500
        )
        self.client.uid.return_value = "OK", [(b"1 (UID 1 BODY[] {650}", raw), b")"]
        email = get_email_by_id(SETTINGS, "Archive", 42, 1).email
        self.assertEqual(email.delivered_to, "me@example.com")
        self.assertEqual(email.snippet, "x" * 300)
        self.assertEqual(
            email.bulk_headers,
            {
                "list_unsubscribe": "<mailto:off@example.com>",
                "precedence": "bulk",
                "auto_submitted": "auto-generated",
                "feedback_id": "campaign",
            },
        )

    def test_move_transport_error_before_dispatch(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.uid.side_effect = TimeoutError()
        with self.assertRaises(ImapError) as error:
            move_message(SETTINGS, "Saved", "Archive", 42, [2])
        self.assertEqual(error.exception.reason, "transport_error")
        self.client.uid.assert_called_once_with("SEARCH", "UID", "2")
        self.client.logout.assert_not_called()
        self.client.shutdown.assert_called_once_with()

    def test_move_lost_response_is_uncertain(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.list.return_value = "OK", [b'() "/" Archive']
        for failure in (TimeoutError(), imaplib.IMAP4.abort()):
            with self.subTest(failure=failure):
                self.client.reset_mock()
                self.client.uid.side_effect = [("OK", [b"2"]), failure]
                result = move_message(SETTINGS, "Saved", "Archive", 42, [2, 3])
                self.assertEqual(result.uncertain_uids, [2])
                self.assertEqual(result.failed_uids, [3])
                self.assertEqual(result.failures[0].reason, "message_not_found")
                self.assertEqual(
                    [call.args for call in self.client.uid.call_args_list],
                    [("SEARCH", "UID", "2,3"), ("MOVE", "2", '"Archive"')],
                )
                self.client.logout.assert_not_called()
                self.client.shutdown.assert_called_once_with()

    def test_move_protocol_error_logs_out(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.list.return_value = "OK", [b'() "/" Archive']
        self.client.uid.side_effect = [("OK", [b"2"]), imaplib.IMAP4.error()]
        result = move_message(SETTINGS, "Saved", "Archive", 42, [2])
        self.assertEqual(result.uncertain_uids, [2])
        self.assertEqual(self.client.uid.call_count, 2)
        self.client.uid.assert_called_with("MOVE", "2", '"Archive"')
        self.client.logout.assert_called_once_with()
        self.client.shutdown.assert_called_once_with()

    def test_move_verification_timeout_keeps_mapping(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.list.return_value = "OK", [b'() "/" Archive']
        self.client.response.side_effect = [
            ("UIDVALIDITY", [b"42"]),
            ("COPYUID", [b"55 1 11"]),
        ]
        self.client.uid.side_effect = [
            ("OK", [b"1 2"]),
            ("NO", [b"partial"]),
            TimeoutError(),
        ]
        result = move_message(SETTINGS, "Saved", "Archive", 42, [1, 2, 3])
        self.assertEqual(result.moved_uids, [1])
        self.assertEqual(result.destination_uid_validity, 55)
        self.assertEqual(result.destination_uids, {"1": 11})
        self.assertEqual(result.uncertain_uids, [2])
        self.assertEqual(result.failed_uids, [3])
        self.assertEqual(
            [call.args for call in self.client.uid.call_args_list],
            [
                ("SEARCH", "UID", "1,2,3"),
                ("MOVE", "1,2", '"Archive"'),
                ("SEARCH", "UID", "2"),
            ],
        )
        self.client.logout.assert_not_called()
        self.client.shutdown.assert_called_once_with()

    def test_move_rejection_logs_out(self):
        self.client.capability.return_value = "OK", [b"MOVE"]
        self.client.list.return_value = "OK", [b'() "/" Archive']
        self.client.response.side_effect = [
            ("UIDVALIDITY", [b"42"]),
            ("COPYUID", [None]),
        ]
        self.client.uid.side_effect = [
            ("OK", [b"2"]),
            ("NO", [b"denied"]),
            ("OK", [b"2"]),
        ]
        result = move_message(SETTINGS, "Saved", "Archive", 42, [2])
        self.assertEqual(result.failed_uids, [2])
        self.assertEqual(result.failures[0].reason, "move_rejected")
        self.assertEqual(result.uncertain_uids, [])
        self.assertEqual(
            [call.args[0] for call in self.client.uid.call_args_list],
            ["SEARCH", "MOVE", "SEARCH"],
        )
        self.client.logout.assert_called_once_with()
        self.client.shutdown.assert_called_once_with()

    def test_reject_invalid_or_stale_references(self):
        with self.assertRaises(InvalidToolArguments):
            move_message(SETTINGS, "Saved", "Saved", 42, [1])
        with self.assertRaises(InvalidToolArguments):
            get_attachment(SETTINGS, "Saved", 42, 1, "part:1] FLAGS")
        with self.assertRaises(ImapError):
            move_message(SETTINGS, "Saved", "Archive", 41, [1])
        with self.assertRaises(ImapError):
            get_attachment(SETTINGS, "Saved", 41, 1, "part:2")
        self.client.uid.assert_not_called()
        self.client.create.assert_not_called()

    def read_part(self, mime, payload):
        headers = f'Content-Type: {mime}\r\nContent-Disposition: attachment; filename="test"\r\n\r\n'.encode()
        self.client.uid.side_effect = [
            ("OK", [(b"1 (UID 9 BODY[2.1] {20}", payload), b")"]),
            ("OK", [(b"1 (UID 9 BODY[2.1.MIME] {50}", headers), b")"]),
        ]
        return get_attachment(SETTINGS, "Travel/Trips", 42, 9, "part:2.1")

    def test_attachment_conversion_and_limits(self):
        result = self.read_part("text/html", b"<h1>Invoice</h1>")
        self.assertEqual(result.content, "# Invoice")
        self.assertEqual(result.content_format, "markdown")
        self.client.select.assert_called_once_with('"Travel/Trips"', readonly=True)
        self.assertEqual(
            [call.args for call in self.client.uid.call_args_list],
            [
                ("FETCH", "9", "(UID BODY.PEEK[2.1]<0.20971521>)"),
                ("FETCH", "9", "(UID BODY.PEEK[2.1.MIME]<0.16385>)"),
            ],
        )
        result = self.read_part("text/csv", b"x" * 100001)
        self.assertTrue(result.truncated)
        self.assertEqual(len(result.content), 100000)
        self.assertEqual(
            self.read_part("image/png", b"x").status, "unsupported_mime_type"
        )
        self.assertEqual(
            self.read_part("application/pdf", b"bad").status, "conversion_failed"
        )

        self.assertEqual(
            self.download_part(
                b"bad",
                b"Content-Disposition: attachment\r\nContent-Type: application/pdf",
            ).payload,
            b"bad",
        )

    def test_duplicate_mime_headers_recover_only_requested_part(self):
        message = EmailMessage(policy=policy.SMTP)
        message.set_content("private body")
        for text in ("requested", "different"):
            message.add_attachment(text, filename="same.txt")
        headers = (
            b"Content-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n"
            b"Content-Disposition: attachment\r\n\r\n"
        )

        def response(section, data):
            prefix = f"1 (UID 9 BODY[{section}]<0> {{{len(data)}}}".encode()
            return "OK", [(prefix, data), b")"]

        def duplicate(full):
            self.client.uid.side_effect = [
                response("2", headers),
                response("2.MIME", headers),
                response("", full),
            ]

        duplicate(message.as_bytes())
        result = get_attachment(SETTINGS, "INBOX", 42, 9, "part:2")
        self.assertEqual(result.content, "requested")
        self.client.uid.assert_called_with(
            "FETCH", "9", "(UID BODY.PEEK[]<0.20971521>)"
        )
        self.client.select.assert_called_once_with('"INBOX"', readonly=True)

        duplicate(message.as_bytes())
        self.assertEqual(
            download_attachment(SETTINGS, "INBOX", 42, 9, "part:2").payload,
            b"requested\r\n",
        )

        duplicate(PLAIN_EMAIL)
        with self.assertRaises(ImapError) as error:
            get_attachment(SETTINGS, "INBOX", 42, 9, "part:2")
        self.assertEqual(error.exception.reason, "not_found")

        duplicate(message.as_bytes())
        with (
            patch("imap_mcp.imap.retrieval.MAX_SINGLE_BYTES", len(headers)),
            self.assertRaises(ImapError) as error,
        ):
            get_attachment(SETTINGS, "INBOX", 42, 9, "part:2")
        self.assertEqual(error.exception.reason, "too_large")

    def download_part(self, payload, headers=b"Content-Disposition: attachment"):
        self.client.uid.side_effect = [
            ("OK", [(b"1 (UID 9 BODY[2.1] {20}", payload), b")"]),
            ("OK", [(b"1 (UID 9 BODY[2.1.MIME] {50}", headers), b")"]),
        ]
        return download_attachment(SETTINGS, "Travel/Trips", 42, 9, "part:2.1")

    def test_download_discovered_attachment(self):
        message = EmailMessage(policy=policy.SMTP)
        message.set_content("private")
        nested = EmailMessage()
        nested.make_mixed()
        data = bytes(range(256)) + b"\r\n"
        for payload in (b"other", data):
            nested.add_attachment(
                payload,
                maintype="application",
                subtype="octet-stream",
                filename="звіт.bin",
            )
        message.make_mixed()
        message.attach(nested)
        headers, body = (
            nested.get_payload(1).as_bytes(policy=policy.SMTP).split(b"\r\n\r\n", 1)
        )
        for bulk in (False, True):
            self.client.uid.side_effect = [
                ("OK", [(b"1 (UID 9 BODY[] {900}", message.as_bytes()), b")"]),
                ("OK", [(b"1 (UID 9 BODY[2.2] {300}", body), b")"]),
                ("OK", [(b"1 (UID 9 BODY[2.2.MIME] {100}", headers), b")"]),
            ]
            folder = "Travel/日本"
            if bulk:
                result = bulk_get_emails_by_id(SETTINGS, folder, 42, [9])
                email = result.emails[0]
            else:
                result = get_email_by_id(SETTINGS, folder, 42, 9)
                email = result.email
            item = email.attachments[1]
            file = download_attachment(
                SETTINGS,
                result.mailbox,
                result.uid_validity,
                email.uid,
                item.attachment_id,
            )
            self.assertEqual((file.payload, file.filename), (data, "звіт.bin"))
            self.assertEqual(item.size, len(file.payload))
            self.client.select.assert_called_with('"Travel/&ZeVnLA-"', readonly=True)
            self.assertEqual(
                [call.args for call in self.client.uid.call_args_list[-2:]],
                [
                    ("FETCH", "9", "(UID BODY.PEEK[2.2]<0.20971521>)"),
                    ("FETCH", "9", "(UID BODY.PEEK[2.2.MIME]<0.16385>)"),
                ],
            )

    def test_download_fidelity_and_metadata(self):
        for encoding, raw in [
            (b"binary", b" \xff\r\n "),
            (b"8bit", b" \xff\r\n "),
            (b"quoted-printable", b" =FF=\r\n\r\n=20"),
        ]:
            file = self.download_part(
                raw,
                b'Content-Type: text/plain; charset=iso-8859-1; name="../private.txt"\r\nContent-Transfer-Encoding: '
                + encoding,
            )
            self.assertEqual(
                (file.payload, file.filename, file.mime_type),
                (b" \xff\r\n ", "private.txt", "text/plain"),
            )
        file = self.download_part(
            b"secret",
            b'Content-Type: broken\r\nContent-Disposition: inline; filename="..\\\\folder\\\\name.bin"',
        )
        self.assertEqual(
            (file.filename, file.mime_type), ("name.bin", "application/octet-stream")
        )
        self.assertNotIn("secret", repr(file))
        self.assertEqual(self.download_part(b"").filename, "attachment.bin")
        self.assertEqual(
            self.download_part(
                b"x", b'Content-Disposition: attachment; filename=".."'
            ).filename,
            "attachment.bin",
        )
        self.assertEqual(
            self.download_part(
                b"x", b'Content-Disposition: attachment; filename="a\x01b"'
            ).filename,
            "a_b",
        )
        long_name = self.download_part(
            b"x", b'Content-Disposition: attachment; filename="' + b"a" * 300 + b'.pdf"'
        ).filename
        self.assertLessEqual(len(long_name.encode()), 200)
        self.assertTrue(long_name.endswith(".pdf"))

    def test_download_invalid_parts(self):
        for headers, payload in [
            (b"Content-Type: text/plain", b"body"),
            (
                b"Content-Disposition: attachment\r\nContent-Type: message/rfc822",
                b"Subject: hi\r\n\r\n",
            ),
            (
                b"Content-Disposition: attachment\r\nContent-Type: multipart/mixed",
                b"abc",
            ),
            *(
                (
                    b"Content-Disposition: attachment\r\nContent-Transfer-Encoding: "
                    + cte,
                    raw,
                )
                for cte, raw in [
                    (b"base64", b"abcd!!!!"),
                    (b"base64", b"abc"),
                    (b"base64", b"AA==AAAA"),
                    (b"quoted-printable", b"abc=XY"),
                    (b"unknown", b"abc"),
                    (b"7bit", b"\xff"),
                    (b"", b"abc"),
                ]
            ),
        ]:
            with (
                self.subTest(headers=headers, payload=payload),
                self.assertRaises(ImapError) as error,
            ):
                self.download_part(payload, headers)
            self.assertEqual(error.exception.reason, "invalid_attachment")

    def check_fetch_attachment(self, data, expected, encoding=b"7bit"):
        headers = (
            b"Content-Type: text/plain\r\nContent-Disposition: attachment\r\n"
            b"Content-Transfer-Encoding: " + encoding + b"\r\n\r\n"
        )
        mime = [(b"1 (UID 9 BODY[2.MIME]<0> {%d}" % len(headers), headers), b")"]
        for reader in (get_attachment, download_attachment):
            with self.subTest(reader=reader.__name__):
                self.client.uid.side_effect = [("OK", data), ("OK", mime)]
                result = reader(SETTINGS, "INBOX", 42, 9, "part:2")
                if reader is get_attachment:
                    self.assertEqual(result.status, "ok")
                    self.assertEqual(result.content, expected.decode("ascii"))
                else:
                    self.assertEqual(result.payload, expected)

    def test_quoted_fetch_attachment(self):
        for response, expected in [
            (b'1 (UID 9 BODY[2]<0> "hello")', b"hello"),
            (b'1 (BODY[2]<0> "hello" UID 9)', b"hello"),
            (b'1 (UID 9 BODY[2] "NIL")', b"NIL"),
            (b'1 (UID 9 BODY[2] "keep BODY[1] NIL here")', b"keep BODY[1] NIL here"),
            (b'1 (UID 9 BODY[2] "ends in {5}")', b"ends in {5}"),
            (
                rb'1 (BODY[2] "note UID 12 \"yes\" \\ end" UID 9)',
                rb'note UID 12 "yes" \ end',
            ),
        ]:
            with self.subTest(response=response):
                self.check_fetch_attachment([response], expected)

    def test_quoted_fetch_base64(self):
        self.check_fetch_attachment(
            [b'1 (UID 9 BODY[2]<0> "aGVsbG8=")'], b"hello", b"base64"
        )

    def test_quoted_fetch_uid_is_outside_flags_and_body(self):
        for data in [
            [b'1 (FLAGS (BODY[) UID 9 BODY[2] "hello")'],
            [b'1 (FLAGS (UID 12) BODY[2] "hello" UID 9)'],
            [(b"1 (FLAGS (UID 12) BODY[2] {5}", b"hello"), b" UID 9)"],
        ]:
            with self.subTest(data=data):
                self.check_fetch_attachment(data, b"hello")

        self.client.uid.side_effect = [
            ("OK", [b'1 (FLAGS (UID 9) BODY[2] "note UID 9 here")'])
        ]
        with self.assertRaises(ImapError) as error:
            download_attachment(SETTINGS, "INBOX", 42, 9, "part:2")
        self.assertEqual(error.exception.reason, "invalid_response")

    def test_quoted_fetch_ignores_other_uid(self):
        self.check_fetch_attachment(
            [
                (b"1 (UID 9 BODY[2]<0> {5}", b"hello"),
                b")",
                b'2 (BODY[2]<0> "other UID 9 text" UID 10)',
            ],
            b"hello",
        )

    def test_quoted_fetch_search_preview(self):
        headers = b"Subject: Note\r\n\r\n"
        prefix = b"%d (UID %d BODY[HEADER.FIELDS (SUBJECT)]<0> {%d}"
        self.client.uid.side_effect = [
            ("OK", [b"9 10"]),
            (
                "OK",
                [
                    (prefix % (1, 9, len(headers)), headers),
                    b")",
                    (prefix % (2, 10, len(headers)), headers),
                    b")",
                ],
            ),
            (
                "OK",
                [
                    b"1 (FLAGS (\\Seen))",
                    b'1 (BODY[TEXT]<0> "hello" UID 9)',
                    (b"2 (UID 10 BODY[TEXT]<0> {4096}", b" " * 4096),
                    b")",
                ],
            ),
            # Only UID 10 needs a longer preview. Ignore the unsolicited UID 12.
            (
                "OK",
                [
                    b'2 (BODY[TEXT]<4096> "other UID 9 text" UID 10)',
                    b'3 (UID 12 BODY[TEXT]<4096> "unrequested")',
                ],
            ),
        ]
        result = search_mail(SETTINGS, SearchFilters())
        self.client.uid.assert_called_with(
            "FETCH", "10", "(UID BODY.PEEK[TEXT]<4096.28672>)"
        )
        self.assertEqual(
            [(m.uid, m.snippet) for m in result.messages],
            [(10, "other UID 9 text"), (9, "hello")],
        )

    def test_download_missing_and_empty(self):
        for folder, part in [
            ("", "part:1"),
            ("Saved", "part:0"),
            ("Saved", ""),
            ("Saved", "part:2] FLAGS"),
        ]:
            with self.assertRaises(InvalidToolArguments):
                download_attachment(SETTINGS, folder, 42, 9, part)
        with self.assertRaises(ImapError) as error:
            download_attachment(SETTINGS, "Saved", 41, 9, "part:2")
        self.assertEqual(error.exception.reason, "stale_uid_validity")
        self.client.uid.assert_not_called()
        for missing in [[None], [b"1 (UID 9 BODY[2] NIL)"]]:
            self.client.uid.side_effect = [("OK", missing)]
            with self.assertRaises(ImapError) as error:
                download_attachment(SETTINGS, "Saved", 42, 9, "part:2")
            self.assertEqual(error.exception.reason, "not_found")
        self.client.uid.side_effect = [
            ("OK", [b'1 (UID 9 BODY[2] "")']),
            (
                "OK",
                [
                    (b"1 (UID 9 BODY[2.MIME] {40}", b"Content-Disposition: attachment"),
                    b")",
                ],
            ),
        ]
        self.assertEqual(
            download_attachment(SETTINGS, "Saved", 42, 9, "part:2").payload, b""
        )

    def test_download_limit(self):
        limit = 5 * 1024 * 1024
        self.assertEqual(len(self.download_part(b"x" * (limit - 1)).payload), limit - 1)
        with self.assertRaises(ImapError) as error:
            self.download_part(b"x" * (limit + 1))
        self.assertEqual(error.exception.reason, "too_large")

    def test_pdf_attachment(self):
        from io import BytesIO

        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        writer = PdfWriter()
        page = writer.add_blank_page(200, 200)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(
            b"BT /F1 16 Tf 10 170 Td (Invoice) Tj ET\n"
            b"10 60 180 80 re S 100 60 m 100 140 l S 10 100 m 190 100 l S\n"
            b"BT /F1 10 Tf 20 120 Td (Item) Tj 90 0 Td (Price) Tj ET\n"
            b"BT /F1 10 Tf 20 80 Td (Coffee) Tj 90 0 Td (12.50) Tj ET\n"
        )
        page.replace_contents(stream)
        output = BytesIO()
        writer.write(output)
        self.assertEqual(
            self.download_part(
                output.getvalue(),
                b"Content-Disposition: attachment\r\nContent-Type: application/pdf",
            ).payload,
            output.getvalue(),
        )
        result = self.read_part(
            "application/pdf\r\nContent-Transfer-Encoding: base64",
            base64.b64encode(output.getvalue()),
        )
        self.assertEqual(result.status, "ok")
        self.assertIn("| Item | Price |", result.content)
        self.assertIn("| Coffee | 12.50 |", result.content)
        self.assertIn("Invoice", result.content)
        self.assertEqual(result.content.count("Coffee"), 1)
        # Large embedded metadata must not cause rejection of a small converted document.
        writer.add_metadata({"/Subject": "x" * 512001})
        large = BytesIO()
        writer.write(large)
        result = self.read_part(
            "application/pdf\r\nContent-Transfer-Encoding: base64",
            base64.b64encode(large.getvalue()),
        )
        self.assertEqual(result.status, "ok")
        self.assertIn("| Coffee | 12.50 |", result.content)

    def test_empty_mailbox_skips_fetch(self):
        self.client.uid.return_value = "OK", [None]
        result = search_mail(SETTINGS, SearchFilters())
        self.assertEqual(result.total_matches, 0)
        self.assertEqual(result.messages, [])
        self.client.uid.assert_called_once_with("SEARCH", "ALL")

    def test_invalid_queries_fail_before_login(self):
        for filters in (
            SearchFilters(text="ї\ud800"),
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

    def scripted_imap(self, replies):
        class ScriptedIMAP(imaplib.IMAP4):
            def open(self, *args):
                self.sent = []
                self.replies = iter(
                    [
                        b"* PREAUTH ready",
                        b"* CAPABILITY IMAP4rev1 ENABLE LITERAL+",
                        b"{tag} OK capabilities",
                        b"* 1 EXISTS",
                        b"* OK [UIDVALIDITY 42] valid",
                        b"{tag} OK examined",
                        *replies,
                    ]
                )

            def send(self, data):
                self.sent.append(data)

            def read(self, size):
                payload = next(self.replies)
                if len(payload) != size:
                    raise AssertionError("Unexpected literal size in scripted response")
                return payload

            def readline(self):
                return (
                    next(self.replies).replace(
                        b"{tag}", self.tagpre + str(self.tagnum - 1).encode()
                    )
                    + b"\r\n"
                )

        return ScriptedIMAP()

    def test_quoted_fetch_wire_format(self):
        headers = b"Content-Disposition: attachment\r\n\r\n"
        for body in [
            [b"* 1 FETCH (BODY[2]<0> {9}", b"  hello  ", b" UID 9)"],
            [b'* 1 FETCH (BODY[2]<0> "  hello  " UID 9)'],
        ]:
            client = self.scripted_imap(
                [
                    *body,
                    b"{tag} OK fetched",
                    b"* 1 FETCH (UID 9 BODY[2.MIME]<0> {%d}" % len(headers),
                    headers,
                    b")",
                    b"{tag} OK fetched",
                ]
            )
            with (
                self.subTest(body=body),
                patch(
                    "imap_mcp.imap.retrieval._connection",
                    return_value=nullcontext(client),
                ),
            ):
                result = download_attachment(SETTINGS, "INBOX", 42, 9, "part:2")
                self.assertEqual(result.payload, b"  hello  ")
                self.assertIn(b'EXAMINE "INBOX"', client.sent[1])
                self.assertIn(b"UID FETCH 9 (UID BODY.PEEK[2]<", client.sent[2])

    def test_unicode_search_literal_wire_format(self):
        for filters, lines in [
            (
                SearchFilters(subject="Замовлення відправлене", on=date(2026, 11, 24)),
                ["ON 24-Nov-2026 SUBJECT {43}", "Замовлення відправлене"],
            ),
            (
                SearchFilters(text="Приємного читання", on=date(2026, 11, 24)),
                ["ON 24-Nov-2026 TEXT {33}", "Приємного читання"],
            ),
            (
                SearchFilters(
                    sender="É",
                    recipient="李",
                    subject='é"\\',
                    text="ї",
                    statuses=("UNSEEN",),
                ),
                ["UNSEEN FROM {2}", "É TO {3}", "李 SUBJECT {4}", 'é"\\ TEXT {2}', "ї"],
            ),
            (
                SearchFilters(sender="example.org", subject="Украї"),
                ['FROM "example.org" SUBJECT {10}', "Украї"],
            ),
        ]:
            with self.subTest(filters=filters):
                replies = [b"+ continue"] * (len(lines) - 1) + [
                    b"* SEARCH",
                    b"{tag} OK searched",
                ]
                client = self.scripted_imap(replies)
                with patch(
                    "imap_mcp.imap.search._connection", return_value=nullcontext(client)
                ):
                    result = search_mail(SETTINGS, filters, mailbox="Café & Travel")
                self.assertEqual(result.total_matches, 0)
                self.assertEqual(
                    b"".join(client.sent),
                    client.tagpre
                    + b"0 CAPABILITY\r\n"
                    + client.tagpre
                    + b'1 EXAMINE "Caf&AOk- &- Travel"\r\n'
                    + client.tagpre
                    + b"2 UID SEARCH CHARSET UTF-8 "
                    + "\r\n".join(lines).encode()
                    + b"\r\n",
                )
                self.assertIsNone(client.literal)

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
            ("OK", []),
        ]
        with patch(
            "imap_mcp.imap.search.BytesHeaderParser.parsebytes",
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
            "FETCH", "12", "(UID BODY.PEEK[]<0.20971521>)"
        )
        self.assertEqual(result.email.subject, "Faktúra")
        self.assertEqual(
            result.email.bodies[0].content, "# Invoice\n\nPayment received"
        )
        self.assertEqual(result.email.bodies[0].content_format, "markdown")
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
        with patch("imap_mcp.imap.retrieval.MAX_EMAIL_BYTES", len(PLAIN_EMAIL)):
            result = bulk_get_emails_by_id(SETTINGS, "Archive", 42, [5, 4, 2, 3, 5])

        self.assertEqual([email.uid for email in result.emails], [5, 2])
        self.assertEqual(result.emails[0].bodies[0].content, "Your order shipped.")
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
                    "get_attachment",
                    "download_attachment",
                    "move_message",
                },
            )
            for tool in tools:
                self.assertEqual(
                    tool["annotations"]["readOnlyHint"], tool["name"] != "move_message"
                )
                if tool["name"] in {
                    "move_message",
                    "get_attachment",
                    "download_attachment",
                }:
                    self.assertCountEqual(
                        tool["inputSchema"]["required"],
                        tool["inputSchema"]["properties"],
                    )
                if tool["name"] in {"get_email_by_id", "bulk_get_emails_by_id"}:
                    schema = json.dumps(tool["outputSchema"])
                    for field in (
                        "bodies",
                        "bodies_truncated",
                        "body_limit_reasons",
                        "aggregate_character_limit_exceeded",
                        "body_count_limit_exceeded",
                        "body_processing_limit_exceeded",
                    ):
                        self.assertIn(field, schema)
                if tool["name"] == "download_attachment":
                    self.assertNotIn("outputSchema", tool)
                else:
                    self.assertIn("outputSchema", tool)
            with patch("imap_mcp.imap.connection.imaplib.IMAP4_SSL") as factory:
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
                mailbox.capabilities = ("IMAP4REV1", "ENABLE")
                mailbox.uid.return_value = (
                    "NO",
                    [b"[BADCHARSET (US-ASCII)] private rejection"],
                )
                rejected = await rpc(
                    "tools/call",
                    {"name": "search_mail", "arguments": {"subject": "Приватний"}},
                )
                self.assertTrue(rejected["isError"])
                self.assertIn(
                    "mail server does not support UTF-8", rejected["content"][0]["text"]
                )
                self.assertNotIn("private rejection", str(rejected))
                mailbox.uid.return_value = "OK", [b""]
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
                    single["structuredContent"]["email"]["bodies"][0]["content"],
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
                complete = single["structuredContent"]["email"]
                self.assertNotIn("body", complete)
                self.assertFalse(complete["bodies_truncated"])
                self.assertEqual(complete["body_limit_reasons"], [])
                oversized = EmailMessage(policy=policy.SMTP)
                for _ in range(5):
                    oversized.add_alternative("a" * 8000, subtype="plain")
                raw = oversized.as_bytes()
                mailbox.uid.return_value = (
                    "OK",
                    [(b"1 (UID 7 BODY[]<0> {%d}" % len(raw), raw), b")"],
                )
                limited = await rpc(
                    "tools/call",
                    {"name": "get_email_by_id", "arguments": {**args, "uid": 7}},
                )
                email = limited["structuredContent"]["email"]
                self.assertTrue(email["bodies_truncated"])
                self.assertCountEqual(
                    email["body_limit_reasons"],
                    ["aggregate_character_limit_exceeded", "body_count_limit_exceeded"],
                )
                self.assertEqual(
                    [len(body["content"]) for body in email["bodies"]], [7500] * 4
                )
                self.assertTrue(all(body["truncated"] for body in email["bodies"]))
                headers = (
                    b"Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n"
                    b"Content-Disposition: attachment; filename=private.pdf\r\n\r\n"
                )
                mailbox.uid.side_effect = [
                    ("OK", [(b"1 (UID 9 BODY[2] {1}", b"A"), b")"]),
                    ("OK", [(b"1 (UID 9 BODY[2.MIME] {100}", headers), b")"]),
                ]
                attachment = await rpc(
                    "tools/call",
                    {
                        "name": "get_attachment",
                        "arguments": {
                            "mailbox": "INBOX",
                            "uid_validity": 42,
                            "uid": 9,
                            "attachment_id": "part:2",
                        },
                    },
                )
                self.assertEqual(
                    attachment["structuredContent"]["status"], "decoding_failed"
                )
                args = {
                    "mailbox": "INBOX",
                    "uid_validity": 42,
                    "uid": 9,
                    "attachment_id": "part:2",
                }

                async def download(arguments):
                    return await rpc(
                        "tools/call",
                        {"name": "download_attachment", "arguments": arguments},
                    )

                for missing in args:
                    self.assertTrue(
                        (
                            await download(
                                {k: v for k, v in args.items() if k != missing}
                            )
                        )["isError"]
                    )
                self.assertTrue((await download(dict(args, mailbox="")))["isError"])
                mailbox.uid.side_effect = [
                    ("OK", [(b"1 (UID 9 BODY[2] {1}", b"A"), b")"]),
                    ("OK", [(b"1 (UID 9 BODY[2.MIME] {100}", headers), b")"]),
                ]
                rejected = await download(args)
                self.assertTrue(rejected["isError"])
                self.assertEqual(
                    [item["type"] for item in rejected["content"]], ["text"]
                )
                mailbox.uid.side_effect = [
                    ("OK", [(b"1 (UID 9 BODY[2] {5242881}", b"x" * 5242881), b")"]),
                    (
                        "OK",
                        [
                            (
                                b"1 (UID 9 BODY[2.MIME] {40}",
                                b"Content-Disposition: attachment",
                            ),
                            b")",
                        ],
                    ),
                ]
                oversized = await download(args)
                self.assertTrue(oversized["isError"])
                self.assertNotIn("structuredContent", oversized)
                (failure,) = oversized["content"]
                self.assertEqual(failure["type"], "text")
                self.assertIn("5 MiB", failure["text"])
                uris = set()
                for original in (b"private binary", bytes(range(256)) * 20480, b""):
                    mailbox.uid.side_effect = [
                        (
                            "OK",
                            [
                                (b"1 (UID 9 BODY[2] {1}", base64.b64encode(original)),
                                b")",
                            ],
                        ),
                        ("OK", [(b"1 (UID 9 BODY[2.MIME] {100}", headers), b")"]),
                    ]
                    response = await download(args)
                    self.assertNotIn("structuredContent", response)
                    (block,) = response["content"]
                    self.assertEqual(block["type"], "resource")
                    resource = block["resource"]
                    self.assertEqual(resource["mimeType"], "application/pdf")
                    self.assertRegex(
                        resource["uri"], r"^attachment://[0-9a-f]{32}/private\.pdf$"
                    )
                    uris.add(resource["uri"])
                    self.assertTrue(
                        base64.b64decode(resource["blob"], validate=True) == original
                    )
                self.assertEqual(len(uris), 3)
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
                "invalid_attachment",
                "too_large",
                "search_charset_unsupported",
                "unexpected_error",
            },
        )
        (attachment_event,) = [
            event for event in finished if event["tool_name"] == "get_attachment"
        ]
        self.assertEqual(attachment_event["outcome"], "failed")
        self.assertEqual(attachment_event["attachment_status"], "decoding_failed")
        log_text = "\n".join(captured.output)
        self.assertNotIn("private.pdf", log_text)
        for secret in (
            "private binary",
            base64.b64encode(b"private binary").decode(),
            "private query",
            "Приватний",
            "private rejection",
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

        def slow_operation():
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1

        def slow_list():
            slow_operation()
            return "OK", [b'() "/" INBOX']

        def slow_encode(data):
            slow_operation()
            return base64.b64encode(data)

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

            with (
                patch("imap_mcp.imap.connection.imaplib.IMAP4_SSL") as factory,
                patch("imap_mcp.server.b64encode", side_effect=slow_encode) as encode,
            ):
                client = factory.return_value
                client.select.return_value = "OK", [b"3"]
                client.response.return_value = "UIDVALIDITY", [b"42"]

                def fetch(command, uid, query):
                    data = (
                        b"Content-Disposition: attachment"
                        if ".MIME" in query
                        else b"file"
                    )
                    return "OK", [(b"1 (UID 9 BODY[2] {4}", data), b")"]

                client.uid.side_effect = fetch
                client.list.side_effect = slow_list
                responses = await asyncio.gather(
                    *(
                        http.post(
                            "/mcp",
                            json={
                                "jsonrpc": "2.0",
                                "id": idx,
                                "method": "tools/call",
                                "params": {"name": "list_mailboxes", "arguments": {}}
                                if idx % 2
                                else {
                                    "name": "download_attachment",
                                    "arguments": {
                                        "mailbox": "INBOX",
                                        "uid_validity": 42,
                                        "uid": 9,
                                        "attachment_id": "part:2",
                                    },
                                },
                            },
                        )
                        for idx in range(2, 10)
                    )
                )
            self.assertTrue(all(response.status_code == 200 for response in responses))
            self.assertEqual(encode.call_count, 4)
            self.assertTrue(
                all(
                    not response.json()["result"].get("isError")
                    for response in responses
                )
            )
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
    def test_plain_preference_and_placeholder_fallback(self):
        for plain in (
            "Approved.",
            "Discuss plain text version not available",
            "PLAIN TEXT version not available.",
        ):
            msg = EmailMessage()
            msg.set_content(plain)
            self.assertEqual(message_bodies(msg).snippet, plain)
            msg.add_alternative("<p>Delivery details</p>", subtype="html")
            result = message_bodies(msg)
            self.assertEqual(
                result.snippet,
                "Delivery details" if plain.startswith("PLAIN") else plain,
            )
            self.assertEqual(result.bodies[0].content, plain)

    def test_invalid_charset_keeps_sibling_and_falls_back_to_utf8(self):
        for first in (True, False):
            msg = EmailMessage(policy=policy.SMTP)
            msg.add_alternative("Approved", subtype="plain")
            msg.add_alternative("<p>Details</p>", subtype="html")
            raw = msg.as_bytes().replace(
                b'text/html; charset="utf-8"', b'text/html; charset="bad\x00name"', 1
            )
            self.assertIn(b"bad\x00name", raw)
            parsed = message_from_bytes(raw, policy=policy.default)
            if not first:
                parsed.get_payload().reverse()
            result = message_bodies(parsed)
            self.assertEqual(result.snippet, "Approved")
            self.assertCountEqual(
                [b.content for b in result.bodies], ["Approved", "Details"]
            )

    def test_failed_candidate_decode_keeps_valid_sibling(self):
        msg = EmailMessage()
        msg.add_alternative("first", subtype="plain")
        msg.add_alternative("second", subtype="plain")
        for values in ([ValueError(), "second"], ["first", ValueError()]):
            with patch("imap_mcp.message._decode_text", side_effect=values):
                result = message_bodies(msg)
                self.assertEqual(len(result.bodies), 1)
                self.assertEqual(
                    result.snippet, next(v for v in values if isinstance(v, str))
                )

    def test_processing_limit_counts_empty_nested_conversions(self):
        for count in (15, 39):
            msg = EmailMessage()
            msg.set_content("Keep me")
            msg.make_alternative()
            nested = EmailMessage()
            for _ in range(count):
                nested.add_alternative("<img src='x'>", subtype="html")
            msg.attach(nested)
            with patch(
                "imap_mcp.message._BodyConverter.convert", return_value=""
            ) as convert:
                result = message_bodies(msg)
            self.assertEqual(convert.call_count, 15)
            self.assertEqual(result.snippet, "Keep me")
            self.assertEqual(
                result.reasons,
                [] if count == 15 else ["body_processing_limit_exceeded"],
            )

    def test_preview_padding_across_spans(self):
        msg = EmailMessage()
        msg.set_content(
            "<p>" + "<span>&zwnj; </span>" * 200 + "Useful text 👩‍💻</p>",
            subtype="html",
        )
        self.assertEqual(message_bodies(msg).snippet, "Useful text 👩‍💻")

    def test_two_15000_character_bodies_fit(self):
        msg = EmailMessage()
        msg.set_content("x" * 15000)
        msg.add_alternative("y" * 15000, subtype="html")
        result = message_bodies(msg)
        self.assertEqual(result.reasons, [])
        self.assertEqual([len(body.content) for body in result.bodies], [15000, 15000])

    def test_padding_preserves_unicode_code_and_plain_text(self):
        pad = "\u200c\xa0\u2060\u200d\u200b"
        literal = "می\u200cروم 👩‍💻 👨‍👩‍👧‍👦 co\u00adoperate"
        msg = EmailMessage()
        msg.set_content("a" + pad + "b")
        msg.add_alternative(
            f"<p>One{pad}two</p><p>{literal}</p><code>{pad}</code>", subtype="html"
        )
        plain, html = message_bodies(msg).bodies
        self.assertEqual(plain.content, "a" + pad + "b")
        self.assertIn("One two\n\n" + literal, html.content)
        self.assertIn("`" + pad + "`", html.content)

    def test_padding_removed_before_body_limit(self):
        msg = EmailMessage()
        msg.set_content("<p>" + ("&#8204; " * 12000) + "Product</p>", subtype="html")
        result = message_bodies(msg)
        self.assertEqual(result.bodies[0].content, "Product")
        self.assertEqual(result.reasons, [])
        msg.set_content("<p>&zwnj;&zwnj;&zwnj;&zwnj;</p>", subtype="html")
        self.assertEqual(message_bodies(msg).bodies, [])

    def test_body_limits_share_budget_in_mime_order(self):
        for sizes, expected, reasons in [
            ([8, 2], [8, 2], []),
            ([12, 2], [8, 2], ["aggregate_character_limit_exceeded"]),
            ([9, 9], [5, 5], ["aggregate_character_limit_exceeded"]),
            ([1] * 5, [1] * 4, ["body_count_limit_exceeded"]),
            (
                [9, 1, 1, 9, 9],
                [4, 1, 1, 4],
                ["body_count_limit_exceeded", "aggregate_character_limit_exceeded"],
            ),
        ]:
            with (
                self.subTest(sizes=sizes),
                patch("imap_mcp.message.MAX_BODY_CHARS", 10),
            ):
                msg = EmailMessage()
                for size in sizes:
                    msg.add_alternative("x" * size, subtype="plain")
                result = message_bodies(msg)
                self.assertEqual([len(b.content) for b in result.bodies], expected)
                self.assertEqual(
                    [b.truncated for b in result.bodies],
                    [n > m for n, m in zip(sizes, expected)],
                )
                self.assertEqual(result.reasons, reasons)

    def test_nested_alternatives_exclude_files_and_footer(self):
        msg = EmailMessage()
        msg.set_content("Plain")
        msg.add_alternative("<p>HTML</p>", subtype="html")
        msg.get_payload(1).add_related(b"image", maintype="image", subtype="png")
        msg.add_attachment("File", filename="file.txt")
        footer = EmailMessage()
        footer.set_content("Footer")
        msg.attach(footer)
        self.assertEqual(
            [b.content for b in message_bodies(msg).bodies], ["Plain", "HTML"]
        )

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

        body = message_bodies(message).bodies[0]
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

        body = message_bodies(message).bodies[0]
        self.assertIsNotNone(body)
        self.assertEqual(body.content, "Main newsletter content")
        self.assertEqual(body.content_format, "markdown")

    def test_multipart_alternative_prefers_plain_text(self):
        message = EmailMessage()
        message.set_content("Plain version")
        message.add_alternative("<p>HTML version</p>", subtype="html")

        body = message_bodies(message).bodies[0]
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
            body = message_bodies(message).bodies[0]
            attachments, truncated = attachment_summaries(message)

        self.assertIsNotNone(body)
        self.assertEqual((body.content, body.truncated), ("a" * 10, True))
        self.assertEqual((len(attachments), truncated), (2, True))
