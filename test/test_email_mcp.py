import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from email.message import EmailMessage
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import server  # noqa: E402


def make_raw_mail():
    msg = EmailMessage()
    msg["From"] = "Alice <alice@example.com>"
    msg["To"] = "user@example.com"
    msg["Subject"] = "测试主题"
    msg["Date"] = "Tue, 16 Dec 2026 08:00:00 +0800"
    msg["Message-ID"] = "<abc@example.com>"
    msg.set_content("你好，这是一封测试邮件。\n第二行。")
    msg.add_attachment(b"hello attachment", maintype="application", subtype="octet-stream", filename="a.txt")
    return msg.as_bytes()


class FakeIMAP:
    def __init__(self):
        self.logged_out = False
        self.selected = []
        self.stored = []
        self.search_calls = []
        self.raw = make_raw_mail()

    def login(self, user, password):
        self.user = user
        return ("OK", [b"logged in"])

    def logout(self):
        self.logged_out = True
        return ("BYE", [b"bye"])

    def select(self, mailbox, readonly=False):
        self.selected.append((mailbox, readonly))
        return ("OK", [b"1"])

    def list(self):
        return ("OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "&V4NXPpCuTvY-"', b'(\\HasNoChildren) "/" "Sent"'])

    def uid(self, command, *args):
        self.search_calls.append((command, args))
        if command == "SEARCH":
            return ("OK", [b"101 102"])
        if command == "FETCH":
            uid = args[0]
            query = args[1]
            if "RFC822.SIZE" in query:
                header = (
                    f"From: Alice <alice@example.com>\r\nTo: someone@example.com\r\n"
                    f"Subject: Mail {uid}\r\nDate: Tue, 16 Dec 2026 08:00:00 +0800\r\n"
                    f"Message-ID: <m{uid}@example.com>\r\n\r\n"
                ).encode("utf-8")
                meta = f"1 (UID {uid} FLAGS (\\Seen) RFC822.SIZE 1234 BODY[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] {{{len(header)}}}".encode()
                return ("OK", [(meta, header), b")"])
            if "BODY.PEEK[]" in query:
                meta = f"1 (UID {uid} BODY[] {{{len(self.raw)}}}".encode()
                return ("OK", [(meta, self.raw), b")"])
        if command == "STORE":
            self.stored.append(args)
            return ("OK", [b"updated"])
        return ("NO", [b"nope"])


class FakeSMTP:
    def __init__(self):
        self.sent = []
        self.logged_out = False

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.sent.append((msg, from_addr, to_addrs))
        return {}

    def quit(self):
        self.logged_out = True


class EmailMcpTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="email-mcp-test-")
        self.vault_path = os.path.join(self.tmpdir, "vault.json")
        self.vault = {
            "email": {
                "accounts": {
                    "qq": {
                        "label": "QQ邮箱",
                        "address": "user@example.com",
                        "username": "user@example.com",
                        "password": "test-auth-code",
                        "imap": {"host": "imap.qq.com", "port": 993, "tls": True},
                        "smtp": {"host": "smtp.qq.com", "port": 465, "tls": True},
                    },
                    "empty": {
                        "address": "user@school.example.edu",
                        "password": "",
                        "imap": {"host": "imap.qiye.163.com", "port": 993, "tls": True},
                        "smtp": {"host": "smtp.qiye.163.com", "port": 465, "tls": True},
                    },
                }
            }
        }
        with open(self.vault_path, "w", encoding="utf-8") as fh:
            json.dump(self.vault, fh, ensure_ascii=False)
        self.env_patch = mock.patch.dict(os.environ, {"EMAIL_VAULT_PATH": self.vault_path}, clear=False)
        self.env_patch.start()
        self.imap = FakeIMAP()
        self.smtp = FakeSMTP()

    def tearDown(self):
        self.env_patch.stop()

    def test_list_accounts_masks_password_and_flags_missing(self):
        result = server.call_tool("email_list_accounts", {})
        accounts = {a["id"]: a for a in result["accounts"]}
        self.assertEqual(set(accounts), {"qq", "empty"})
        self.assertTrue(accounts["qq"]["has_password"])
        self.assertFalse(accounts["qq"]["credential_missing"])
        self.assertFalse(accounts["empty"]["has_password"])
        self.assertTrue(accounts["empty"]["credential_missing"])
        self.assertNotIn("password", accounts["qq"])
        self.assertNotIn("test-auth-code", json.dumps(result, ensure_ascii=False))

    def test_missing_password_raises_clear_error(self):
        with self.assertRaises(server.EmailError) as ctx:
            server.tool_list_mailboxes({"account": "empty"})
        self.assertEqual(ctx.exception.code, "EMAIL_CREDENTIAL_MISSING")

    def test_decode_imap_utf7_and_parse_list(self):
        self.assertEqual(server.decode_imap_utf7("INBOX"), "INBOX")
        self.assertEqual(server.decode_imap_utf7("&V4NXPpCuTvY-"), "垃圾邮件")
        parsed = server.parse_list_line(b'(\\HasNoChildren) "/" "INBOX"')
        self.assertEqual(parsed["name"], "INBOX")
        self.assertEqual(parsed["delimiter"], "/")
        self.assertIn("\\HasNoChildren", parsed["flags"])

    def test_decode_imap_utf7_known_encoded_folder(self):
        self.assertEqual(server.decode_imap_utf7("&V4NXPpCuTvY-"), "垃圾邮件")
        self.assertEqual(server.decode_imap_utf7("A&-B"), "A&B")

    def test_list_mailboxes_and_messages(self):
        with mock.patch.object(server, "connect_imap", return_value=self.imap):
            boxes = server.call_tool("email_list_mailboxes", {"account": "qq"})
            self.assertEqual(boxes["count"], 3)
            self.assertEqual(boxes["mailboxes"][1]["display_name"], "垃圾邮件")

            listed = server.call_tool("email_list_messages", {"account": "qq", "mailbox": "INBOX", "limit": 5})
            self.assertEqual(listed["total"], 2)
            self.assertEqual(len(listed["messages"]), 2)
            first = listed["messages"][0]
            self.assertEqual(first["uid"], 102)
            self.assertEqual(first["subject"], "Mail 102")
            self.assertTrue(first["seen"])
            self.assertEqual(first["size"], 1234)
            self.assertTrue(self.imap.logged_out)

    def test_search_messages_uses_utf8_text(self):
        with mock.patch.object(server, "connect_imap", return_value=self.imap):
            out = server.call_tool("email_search_messages", {"account": "qq", "query": "GitHub \"token\"", "unread_only": True})
            self.assertEqual(out["total"], 2)
            search = [c for c in self.imap.search_calls if c[0] == "SEARCH"][0]
            self.assertEqual(search[1][0], "CHARSET")
            self.assertEqual(search[1][1], "UTF-8")
            self.assertEqual(search[1][2], 'TEXT "GitHub \\"token\\""')
            self.assertIn("UNSEEN", search[1])

    def test_read_message_and_attachment(self):
        with mock.patch.object(server, "connect_imap", return_value=self.imap):
            msg = server.call_tool("email_read_message", {"account": "qq", "uid": 101})
            self.assertEqual(msg["subject"], "测试主题")
            self.assertEqual(msg["from"], "Alice <alice@example.com>")
            self.assertIn("你好，这是一封测试邮件。", msg["body"])
            self.assertEqual(len(msg["attachments"]), 1)
            self.assertEqual(msg["attachments"][0]["filename"], "a.txt")

            att = server.call_tool("email_get_attachment", {"account": "qq", "uid": 101, "index": 0})
            self.assertEqual(base64.b64decode(att["content_base64"]), b"hello attachment")
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_get_attachment", {"account": "qq", "uid": 101, "index": 2})
            self.assertEqual(ctx.exception.code, "EMAIL_ATTACHMENT_NOT_FOUND")

    def test_send_and_mark_read(self):
        with mock.patch.dict(os.environ, {"EMAIL_MCP_ENABLE_WRITE": "1"}):
            with mock.patch.object(server, "connect_smtp", return_value=self.smtp):
                res = server.call_tool("email_send", {
                    "account": "qq", "to": "a@example.com, b@example.com", "cc": "c@example.com",
                    "subject": "周报", "body": "正文", "html": "<b>正文</b>",
                })
                self.assertTrue(res["ok"])
                self.assertEqual(res["to"], ["a@example.com", "b@example.com"])
                msg, from_addr, to_addrs = self.smtp.sent[0]
                self.assertEqual(from_addr, "user@example.com")
                self.assertIn("a@example.com", to_addrs)
                self.assertIn("c@example.com", to_addrs)
                self.assertEqual(msg["Subject"], "周报")
            with mock.patch.object(server, "connect_imap", return_value=self.imap):
                out = server.call_tool("email_mark_read", {"account": "qq", "uid": 101, "read": True})
                self.assertTrue(out["ok"])
                store = [c for c in self.imap.search_calls if c[0] == "STORE"][0]
                self.assertEqual(store[1], ("101", "+FLAGS", "(\\Seen)"))

    def test_readonly_account_and_env_block_writes(self):
        self.vault["email"]["accounts"]["qq"]["readonly"] = True
        with open(self.vault_path, "w", encoding="utf-8") as fh:
            json.dump(self.vault, fh, ensure_ascii=False)
        with self.assertRaises(server.EmailError) as ctx:
            server.call_tool("email_send", {"account": "qq", "to": "a@b.com", "subject": "s", "body": "b"})
        self.assertEqual(ctx.exception.code, "EMAIL_READONLY")
        with mock.patch.dict(os.environ, {"EMAIL_MCP_READONLY": "1"}):
            names = [t["name"] for t in server.list_tools()]
            self.assertNotIn("email_send", names)
            self.assertNotIn("email_mark_read", names)
            self.assertIn("email_list_messages", names)
            with self.assertRaises(server.EmailError) as ctx2:
                server.call_tool("email_mark_read", {"account": "qq", "uid": 1})
            self.assertEqual(ctx2.exception.code, "EMAIL_READONLY")

    def test_unknown_tool_and_missing_argument(self):
        with self.assertRaises(server.EmailError) as ctx:
            server.call_tool("email_nope", {})
        self.assertEqual(ctx.exception.code, "UNKNOWN_TOOL")
        with self.assertRaises(server.EmailError) as ctx2:
            server.call_tool("email_list_messages", {})
        self.assertEqual(ctx2.exception.code, "INVALID_ARGUMENT")

    def test_jsonrpc_stdio_protocol(self):
        env = dict(os.environ)
        env["EMAIL_VAULT_PATH"] = self.vault_path
        env["EMAIL_MCP_ENABLE_WRITE"] = "1"
        proc = subprocess.Popen(
            [sys.executable, os.path.join(os.path.dirname(HERE), "server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        try:
            def send(obj):
                proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()

            def recv():
                line = proc.stdout.readline()
                if not line:
                    raise AssertionError("server closed stdout: " + proc.stderr.read().decode("utf-8", "replace"))
                return json.loads(line.decode("utf-8"))

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
            init = recv()
            self.assertEqual(init["result"]["serverInfo"]["name"], "email-mcp")
            self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            tools = recv()["result"]["tools"]
            names = [t["name"] for t in tools]
            self.assertIn("email_list_messages", names)
            self.assertIn("email_send", names)
            send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "email_list_accounts", "arguments": {}}})
            res = recv()["result"]
            self.assertFalse(res.get("isError"))
            payload = json.loads(res["content"][0]["text"])
            ids = [a["id"] for a in payload["accounts"]]
            self.assertEqual(ids, ["empty", "qq"])
            send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "email_list_mailboxes", "arguments": {"account": "empty"}}})
            err = recv()["result"]
            self.assertTrue(err.get("isError"))
            self.assertIn("EMAIL_CREDENTIAL_MISSING", err["content"][0]["text"])
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                try:
                    stream.close()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
