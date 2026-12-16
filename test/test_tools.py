import os
import tempfile
import unittest
from unittest import mock

from helpers import FakeIMAP, FakeSMTP, write_vault

import server


class ToolValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-tools-")
        self.addCleanup(self.tmp.cleanup)
        self.vault_path = write_vault(
            self.tmp.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "tools-fake-password-123",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                },
                "ro": {
                    "address": "ro@example.com",
                    "username": "ro@example.com",
                    "password": "tools-fake-password-456",
                    "readonly": True,
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                },
            },
        )
        self.env = mock.patch.dict(
            os.environ,
            {"EMAIL_VAULT_PATH": self.vault_path, "EMAIL_MCP_ENABLE_WRITE": "1"},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def assert_invalid(self, tool, args, code="INVALID_ARGUMENT"):
        with self.assertRaises(server.EmailError) as ctx:
            server.call_tool(tool, args)
        self.assertEqual(ctx.exception.code, code, f"{tool} {args}")

    def test_all_tools_reject_unknown_fields_before_connect(self):
        with mock.patch.object(server, "connect_imap", side_effect=AssertionError("不应连接")), \
             mock.patch.object(server, "connect_smtp", side_effect=AssertionError("不应连接")):
            cases = [
                ("email_list_accounts", {"extra": 1}),
                ("email_list_mailboxes", {"account": "qq", "extra": 1}),
                ("email_list_messages", {"account": "qq", "extra": 1}),
                ("email_search_messages", {"account": "qq", "query": "x", "extra": 1}),
                ("email_read_message", {"account": "qq", "uid": 1, "extra": 1}),
                ("email_get_attachment", {"account": "qq", "uid": 1, "index": 0, "extra": 1}),
                ("email_send", {"account": "qq", "to": "a@example.com", "subject": "s", "body": "b", "extra": 1}),
                ("email_mark_read", {"account": "qq", "uid": 1, "extra": 1}),
            ]
            for tool, args in cases:
                with self.subTest(tool=tool):
                    self.assert_invalid(tool, args)

    def test_strict_types_no_bool_float_or_string_coercion(self):
        with mock.patch.object(server, "connect_imap", side_effect=AssertionError("不应连接")), \
             mock.patch.object(server, "connect_smtp", side_effect=AssertionError("不应连接")):
            bad_cases = [
                ("email_list_messages", {"account": "qq", "limit": True}),
                ("email_list_messages", {"account": "qq", "limit": 1.0}),
                ("email_list_messages", {"account": "qq", "limit": "5"}),
                ("email_list_messages", {"account": "qq", "unread_only": "false"}),
                ("email_list_messages", {"account": "qq", "unread_only": 1}),
                ("email_list_messages", {"account": "qq", "limit": 0}),
                ("email_list_messages", {"account": "qq", "limit": 101}),
                ("email_read_message", {"account": "qq", "uid": True}),
                ("email_read_message", {"account": "qq", "uid": 1.5}),
                ("email_read_message", {"account": "qq", "uid": "1"}),
                ("email_read_message", {"account": "qq", "uid": 0}),
                ("email_read_message", {"account": "qq", "uid": 1, "max_chars": 1.5}),
                ("email_read_message", {"account": "qq", "uid": 1, "max_chars": 99}),
                ("email_read_message", {"account": "qq", "uid": 1, "max_chars": True}),
                ("email_read_message", {"account": "qq", "uid": 1, "include_html": "false"}),
                ("email_read_message", {"account": "qq", "uid": 1, "include_html": 1}),
                ("email_get_attachment", {"account": "qq", "uid": 1, "index": -1}),
                ("email_get_attachment", {"account": "qq", "uid": 1, "index": True}),
                ("email_get_attachment", {"account": "qq", "uid": 1, "index": 0, "max_bytes": 0}),
                ("email_get_attachment", {"account": "qq", "uid": 1, "index": 0, "max_bytes": 10485761}),
                ("email_mark_read", {"account": "qq", "uid": 1, "read": "false"}),
                ("email_mark_read", {"account": "qq", "uid": 1, "read": 1}),
                ("email_search_messages", {"account": "qq", "query": 123}),
                ("email_search_messages", {"account": "qq", "query": ""}),
            ]
            for tool, args in bad_cases:
                with self.subTest(tool=tool, args=args):
                    self.assert_invalid(tool, args)

    def test_account_must_exist_and_control_chars_rejected(self):
        self.assert_invalid("email_list_mailboxes", {"account": "nope"}, "EMAIL_ACCOUNT_UNKNOWN")
        with mock.patch.object(server, "connect_imap", side_effect=AssertionError("不应连接")):
            self.assert_invalid("email_list_messages", {"account": "qq", "mailbox": "INBOX\r\nLOGOUT"})
            self.assert_invalid("email_search_messages", {"account": "qq", "query": "abc\r\nLOGOUT"})

    def test_send_address_parsing_array_and_duplicates(self):
        fake = FakeSMTP()
        with mock.patch.object(server, "connect_smtp", return_value=fake):
            res = server.call_tool(
                "email_send",
                {
                    "account": "qq",
                    "to": "Alice <alice@example.com>, bob@example.com",
                    "cc": ["carol@example.com"],
                    "subject": "hello",
                    "body": "body",
                },
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["to"], ["alice@example.com", "bob@example.com"])
            self.assertEqual(res["cc"], ["carol@example.com"])
            self.assertEqual(fake.sent[0][2], ["alice@example.com", "bob@example.com", "carol@example.com"])

            # 字符串数组每项必须是单个地址；字符串仍支持逗号分隔的 RFC 地址列表
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_send", {
                    "account": "qq", "to": ["a@example.com,b@example.com"], "subject": "s", "body": "b",
                })
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_send", {
                    "account": "qq", "to": "a@example.com, a@example.com", "subject": "s", "body": "b",
                })
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_send", {
                    "account": "qq", "to": "a@example.com", "cc": "A@EXAMPLE.COM", "subject": "s", "body": "b",
                })
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            for bad in ["not-an-address", "a@b", "a@.com", "a@example.com\r\nBcc: evil@example.com"]:
                with self.subTest(bad=bad):
                    with self.assertRaises(server.EmailError) as ctx:
                        server.call_tool("email_send", {
                            "account": "qq", "to": bad, "subject": "s", "body": "b",
                        })
                    self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            with mock.patch.dict(os.environ, {"EMAIL_MAX_RECIPIENTS": "2"}):
                with self.assertRaises(server.EmailError) as ctx:
                    server.call_tool("email_send", {
                        "account": "qq", "to": "a@example.com, b@example.com, c@example.com",
                        "subject": "s", "body": "b",
                    })
                self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")

    def test_send_header_injection_and_size_limits(self):
        fake = FakeSMTP()
        with mock.patch.object(server, "connect_smtp", return_value=fake):
            for field, value in [
                ("subject", "hello\r\nBcc: evil@example.com"),
                ("in_reply_to", "<a@b>\r\nX-Evil: 1"),
                ("references", "<a@b>\nX-Evil: 1"),
            ]:
                args = {"account": "qq", "to": "a@example.com", "subject": "s", "body": "b", field: value}
                with self.subTest(field=field):
                    with self.assertRaises(server.EmailError) as ctx:
                        server.call_tool("email_send", args)
                    self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_send", {
                    "account": "qq", "to": "a@example.com", "subject": "s", "body": "b", "message_id": "<x@y>\r\n",
                })
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_send", {
                    "account": "qq", "to": "a@example.com", "subject": "x" * 501, "body": "b",
                })
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_send", {
                    "account": "qq", "to": "a@example.com", "subject": "s", "body": "x" * 500001,
                })
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_send", {
                    "account": "qq", "to": "a@example.com", "subject": "s", "body": "b", "html": 123,
                })
            self.assertEqual(ctx.exception.code, "INVALID_ARGUMENT")
            self.assertEqual(fake.sent, [])

    def test_write_permissions_global_account_and_manual_calls(self):
        with mock.patch.dict(os.environ, {"EMAIL_MCP_ENABLE_WRITE": "0"}):
            with mock.patch.object(server, "connect_smtp", side_effect=AssertionError("不应连接")):
                self.assert_invalid(
                    "email_send",
                    {"account": "qq", "to": "a@example.com", "subject": "s", "body": "b"},
                    "EMAIL_WRITE_DISABLED",
                )
            self.assertNotIn("email_send", [t["name"] for t in server.list_tools()])
        with mock.patch.dict(os.environ, {"EMAIL_MCP_READONLY": "1"}):
            self.assert_invalid("email_mark_read", {"account": "qq", "uid": 1}, "EMAIL_READONLY")
            self.assertNotIn("email_mark_read", [t["name"] for t in server.list_tools()])
        with mock.patch.object(server, "connect_smtp", side_effect=AssertionError("不应连接")):
            self.assert_invalid(
                "email_send",
                {"account": "ro", "to": "a@example.com", "subject": "s", "body": "b"},
                "EMAIL_READONLY",
            )
        with mock.patch.object(server, "connect_imap", side_effect=AssertionError("不应连接")):
            self.assert_invalid("email_mark_read", {"account": "ro", "uid": 1}, "EMAIL_READONLY")


if __name__ == "__main__":
    unittest.main(verbosity=2)
