import base64
import json
import os
import tempfile
import unittest
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from unittest import mock

from helpers import FakeIMAP, make_raw_mail, write_vault

import server
from email_mcp import mime_parser, protocol
from email_mcp.config import load_config


class MimeLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-mime-")
        self.addCleanup(self.tmp.cleanup)
        self.vault_path = write_vault(
            self.tmp.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "mime-fake-password-123",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                }
            },
        )
        self.env = mock.patch.dict(os.environ, {"EMAIL_VAULT_PATH": self.vault_path}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_raw_message_size_rejected_before_full_download(self):
        raw = make_raw_mail()
        fake = FakeIMAP(raw=raw, size=50000)
        with mock.patch.dict(os.environ, {"EMAIL_MAX_MESSAGE_BYTES": "2048"}):
            with mock.patch.object(server, "connect_imap", return_value=fake):
                with self.assertRaises(server.EmailError) as ctx:
                    server.call_tool("email_read_message", {"account": "qq", "uid": 101, "max_chars": 100})
        self.assertEqual(ctx.exception.code, "EMAIL_MESSAGE_TOO_LARGE")
        self.assertTrue(any(q == "(RFC822.SIZE)" for _uid, q in fake.queries))
        self.assertFalse(any("BODY.PEEK[]" in q for _uid, q in fake.queries), "超限邮件不得整封下载")
        self.assertTrue(fake.logged_out)

    def test_declared_size_lies_and_actual_raw_over_limit_rejected(self):
        raw = make_raw_mail(body_text="x" * 5000)
        fake = FakeIMAP(raw=raw, size=10)
        with mock.patch.dict(os.environ, {"EMAIL_MAX_MESSAGE_BYTES": "2048"}):
            with mock.patch.object(server, "connect_imap", return_value=fake):
                with self.assertRaises(server.EmailError) as ctx:
                    server.call_tool("email_read_message", {"account": "qq", "uid": 101})
        self.assertEqual(ctx.exception.code, "EMAIL_MESSAGE_TOO_LARGE")

    def test_missing_size_information_rejected_instead_of_truncating(self):
        class NoSizeIMAP(FakeIMAP):
            def uid(self, command, *args):
                if command == "FETCH" and args[1] == "(RFC822.SIZE)":
                    self.queries.append((args[0], args[1]))
                    return ("OK", [b"1 (UID 101)"])
                return super().uid(command, *args)

        fake = NoSizeIMAP()
        with mock.patch.object(server, "connect_imap", return_value=fake):
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_read_message", {"account": "qq", "uid": 101})
        self.assertEqual(ctx.exception.code, "EMAIL_MESSAGE_SIZE_UNKNOWN")
        self.assertFalse(any("BODY.PEEK[]" in q for _uid, q in fake.queries))

    def test_mime_part_count_limit(self):
        msg = MIMEMultipart()
        msg["Subject"] = "many"
        for i in range(8):
            msg.attach(MIMEText(f"part {i}"))
        raw = msg.as_bytes()
        with mock.patch.dict(os.environ, {"EMAIL_MAX_MIME_PARTS": "5"}):
            config = load_config()
            with self.assertRaises(server.EmailError) as ctx:
                mime_parser.extract_message(raw, config, 8000, False)
        self.assertEqual(ctx.exception.code, "EMAIL_MIME_TOO_COMPLEX")

    def test_mime_depth_limit(self):
        inner = MIMEText("deep body")
        for i in range(5):
            outer = MIMEMultipart()
            outer.attach(inner)
            inner = outer
        raw = inner.as_bytes()
        with mock.patch.dict(os.environ, {"EMAIL_MAX_MIME_DEPTH": "2"}):
            config = load_config()
            with self.assertRaises(server.EmailError) as ctx:
                mime_parser.extract_message(raw, config, 8000, False)
        self.assertEqual(ctx.exception.code, "EMAIL_MIME_TOO_COMPLEX")

    def test_body_and_html_char_budgets(self):
        raw = make_raw_mail(body_text="A" * 2000, html="<p>" + "B" * 2000 + "</p>")
        with mock.patch.dict(os.environ, {"EMAIL_MAX_BODY_CHARS": "100", "EMAIL_MAX_HTML_CHARS": "100"}):
            config = load_config()
            out = mime_parser.extract_message(raw, config, 100000, True)
        self.assertLessEqual(len(out["body"]), 100)
        self.assertTrue(out["truncated"])
        self.assertLessEqual(len(out["html"]), 100)
        self.assertTrue(out["html_truncated"])
        # max_chars 独立截断正常邮件正文
        raw2 = make_raw_mail(body_text="C" * 500)
        config2 = load_config()
        out2 = mime_parser.extract_message(raw2, config2, 120, False)
        self.assertEqual(len(out2["body"]), 120)
        self.assertTrue(out2["truncated"])
        self.assertNotIn("html", out2)

    def test_target_attachment_normal_while_other_attachment_malformed_or_large(self):
        good = base64.b64encode(b"hello target").decode("ascii")
        raw = (
            "From: a@example.com\r\nTo: b@example.com\r\nSubject: mixed\r\nMIME-Version: 1.0\r\n"
            'Content-Type: multipart/mixed; boundary="BOUND"\r\n\r\n'
            "--BOUND\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nbody text\r\n"
            "--BOUND\r\nContent-Type: application/octet-stream\r\n"
            'Content-Disposition: attachment; filename="bad.bin"\r\n'
            "Content-Transfer-Encoding: base64\r\n\r\n!!!not-base64!!!\r\n"
            "--BOUND\r\nContent-Type: application/octet-stream\r\n"
            'Content-Disposition: attachment; filename="good.bin"\r\n'
            f"Content-Transfer-Encoding: base64\r\n\r\n{good}\r\n"
            "--BOUND--\r\n"
        ).encode("utf-8")
        fake = FakeIMAP(raw=raw)
        with mock.patch.object(server, "connect_imap", return_value=fake):
            msg = server.call_tool("email_read_message", {"account": "qq", "uid": 101})
            self.assertEqual(len(msg["attachments"]), 2)
            self.assertEqual(msg["attachments"][1]["filename"], "good.bin")
            att = server.call_tool("email_get_attachment", {"account": "qq", "uid": 101, "index": 1})
            self.assertEqual(base64.b64decode(att["content_base64"]), b"hello target")
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_get_attachment", {"account": "qq", "uid": 101, "index": 0})
        self.assertEqual(ctx.exception.code, "EMAIL_MIME_DECODE_FAILED")

    def test_target_attachment_over_limit_rejected_before_base64(self):
        raw = make_raw_mail(attachments=[{"data": b"Z" * 3000, "filename": "big.bin"}])
        fake = FakeIMAP(raw=raw)
        with mock.patch.object(server, "connect_imap", return_value=fake):
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool(
                    "email_get_attachment",
                    {"account": "qq", "uid": 101, "index": 0, "max_bytes": 500},
                )
        self.assertEqual(ctx.exception.code, "EMAIL_ATTACHMENT_TOO_LARGE")
        self.assertNotIn("content_base64", str(ctx.exception))

    def test_config_attachment_limit_and_base64_json_return_size(self):
        raw = make_raw_mail(attachments=[{"data": b"Q" * 2000, "filename": "q.bin"}])
        fake = FakeIMAP(raw=raw)
        with mock.patch.object(server, "connect_imap", return_value=fake):
            with mock.patch.dict(os.environ, {"EMAIL_MAX_ATTACHMENT_BYTES": "1500"}):
                with self.assertRaises(server.EmailError) as ctx:
                    server.call_tool("email_get_attachment", {"account": "qq", "uid": 101, "index": 0, "max_bytes": 5000})
            self.assertEqual(ctx.exception.code, "EMAIL_ATTACHMENT_TOO_LARGE")
            with mock.patch.dict(os.environ, {"EMAIL_MAX_ATTACHMENT_RETURN_BYTES": "1024"}):
                with self.assertRaises(server.EmailError) as ctx2:
                    server.call_tool("email_get_attachment", {"account": "qq", "uid": 101, "index": 0, "max_bytes": 5000})
            self.assertEqual(ctx2.exception.code, "EMAIL_ATTACHMENT_TOO_LARGE")

    def test_attachment_count_limit(self):
        raw = make_raw_mail(
            attachments=[{"data": b"x", "filename": f"{i}.bin"} for i in range(3)]
        )
        with mock.patch.dict(os.environ, {"EMAIL_MAX_ATTACHMENT_COUNT": "2"}):
            config = load_config()
            with self.assertRaises(server.EmailError) as ctx:
                mime_parser.extract_message(raw, config, 8000, False)
        self.assertEqual(ctx.exception.code, "EMAIL_ATTACHMENT_TOO_MANY")

    def test_malformed_content_transfer_encoding_rejected(self):
        raw = (
            "From: a@example.com\r\nTo: b@example.com\r\nSubject: bad cte\r\n"
            "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n"
            "Content-Transfer-Encoding: x-bogus\r\n\r\nhello\r\n"
        ).encode("utf-8")
        config = load_config()
        with self.assertRaises(server.EmailError) as ctx:
            mime_parser.extract_message(raw, config, 8000, False)
        self.assertEqual(ctx.exception.code, "EMAIL_MIME_DECODE_FAILED")
        raw_b64 = (
            "From: a@example.com\r\nTo: b@example.com\r\nSubject: bad b64\r\n"
            "MIME-Version: 1.0\r\nContent-Type: application/octet-stream\r\n"
            'Content-Disposition: attachment; filename="bad.bin"\r\n'
            "Content-Transfer-Encoding: base64\r\n\r\n***bad***\r\n"
        ).encode("utf-8")
        with self.assertRaises(server.EmailError) as ctx2:
            mime_parser.get_attachment(raw_b64, config, 0, 1024)
        self.assertEqual(ctx2.exception.code, "EMAIL_MIME_DECODE_FAILED")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class AttachmentResponseBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-att-budget-")
        self.addCleanup(self.tmp.cleanup)
        self.vault_path = write_vault(
            self.tmp.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "mime-fake-password-123",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                }
            },
        )
        self.env = mock.patch.dict(os.environ, {"EMAIL_VAULT_PATH": self.vault_path}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        raw = make_raw_mail(attachments=[{"data": b"Z" * 600, "filename": "budget.bin"}])
        self.fake = FakeIMAP(raw=raw)
        self.patch_conn = mock.patch.object(server, "connect_imap", return_value=self.fake)
        self.patch_conn.start()
        self.addCleanup(self.patch_conn.stop)

    @staticmethod
    def legacy_request(msg_id=1):
        return {
            "jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {"name": "email_get_attachment", "arguments": {"account": "qq", "uid": 101, "index": 0}},
        }

    @staticmethod
    def modern_request(msg_id=1):
        return {
            "jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {
                "name": "email_get_attachment", "arguments": {"account": "qq", "uid": 101, "index": 0},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                    "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0.0"},
                },
            },
        }

    def test_attachment_success_no_duplicate_structured_content_and_exact_final_budget(self):
        for builder in (self.legacy_request, self.modern_request):
            with self.subTest(is_modern=builder is self.modern_request):
                high = server.handle_request(builder())
                self.assertFalse(high["result"].get("isError"))
                self.assertNotIn("structuredContent", high["result"])
                content_text = high["result"]["content"][0]["text"]
                payload = json.loads(content_text)
                b64 = payload["content_base64"]
                self.assertIn("content_base64", payload)
                serialized = json.dumps(high, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.assertEqual(serialized.count(b64.encode("ascii")), 1, "base64 不得在响应中重复")
                exact = len(serialized) + 1
                with mock.patch.dict(os.environ, {"EMAIL_MAX_MCP_RESPONSE_BYTES": str(exact)}):
                    near = server.handle_request(builder())
                    self.assertFalse(near["result"].get("isError"), near)
                    near_bytes = json.dumps(near, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    self.assertLessEqual(len(near_bytes) + 1, exact)
                with mock.patch.dict(os.environ, {"EMAIL_MAX_MCP_RESPONSE_BYTES": str(exact - 1)}):
                    over = server.handle_request(builder())
                    self.assertTrue(over["result"].get("isError"))
                    self.assertIn("EMAIL_ATTACHMENT_TOO_LARGE", over["result"]["content"][0]["text"])
                    self.assertNotIn("structuredContent", over["result"])
                    over_bytes = json.dumps(over, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    self.assertLessEqual(len(over_bytes) + 1, exact - 1)

    def test_attachment_internal_return_bytes_boundary(self):
        high = server.handle_request(self.legacy_request())
        value = json.loads(high["result"]["content"][0]["text"])
        compact = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        exact = len(compact)
        with mock.patch.dict(os.environ, {"EMAIL_MAX_ATTACHMENT_RETURN_BYTES": str(exact)}):
            ok = server.handle_request(self.legacy_request())
            self.assertFalse(ok["result"].get("isError"), ok)
            self.assertNotIn("structuredContent", ok["result"])
        with mock.patch.dict(os.environ, {"EMAIL_MAX_ATTACHMENT_RETURN_BYTES": str(exact - 1)}):
            bad = server.handle_request(self.legacy_request())
            self.assertTrue(bad["result"].get("isError"))
            self.assertIn("EMAIL_ATTACHMENT_TOO_LARGE", bad["result"]["content"][0]["text"])

    def test_final_response_guard_for_non_attachment_tool_result(self):
        # 即使非附件工具结果被模拟得过大，最终 stdout/write 前也有统一上限。
        with mock.patch.dict(os.environ, {"EMAIL_MAX_MCP_RESPONSE_BYTES": "512"}):
            out = protocol.handle_request(
                {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                 "params": {"name": "email_list_accounts", "arguments": {}}},
                call_tool=lambda name, args, **kw: {"blob": "x" * 2000},
                list_tools=server.list_tools,
            )
            self.assertTrue(out["result"].get("isError"))
            self.assertIn("EMAIL_RESPONSE_TOO_LARGE", out["result"]["content"][0]["text"])
            raw = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.assertLessEqual(len(raw) + 1, 512)


class StdioFinalResponseBudgetTests(unittest.TestCase):
    def test_real_stdio_server_writes_no_oversized_json_line(self):
        import io
        big_value = {"content_base64": "A" * 4000, "filename": "x"}
        request = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                   "params": {"name": "email_get_attachment", "arguments": {"account": "qq", "uid": 1, "index": 0}}}
        incoming = io.BytesIO((json.dumps(request) + "\n").encode("utf-8"))
        outgoing = io.BytesIO()
        with mock.patch.dict(os.environ, {"EMAIL_MAX_MCP_RESPONSE_BYTES": "512"}):
            srv = protocol.McpStdioServer(
                call_tool=lambda name, args, **kw: big_value,
                list_tools=server.list_tools,
                max_inflight=1,
            )
            self.assertEqual(srv.serve(incoming, outgoing), 0)
        lines = [line for line in outgoing.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 1)
        self.assertLessEqual(len(lines[0]) + 1, 512)
        reply = json.loads(lines[0].decode("utf-8"))
        self.assertTrue(reply["result"].get("isError"))
        self.assertIn("EMAIL_ATTACHMENT_TOO_LARGE", reply["result"]["content"][0]["text"])
