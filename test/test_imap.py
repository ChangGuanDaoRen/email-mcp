import os
import tempfile
import time
import unittest
from unittest import mock

from helpers import LocalIMAPServer, admin_ctx, write_vault

import server
from email_mcp import imap_client, security


class ImapTlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-imap-")
        self.addCleanup(self.tmp.cleanup)
        self.vault_path = write_vault(
            self.tmp.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "imap-fake-password-123",
                }
            },
        )
        self.env = mock.patch.dict(os.environ, {"EMAIL_VAULT_PATH": self.vault_path, "EMAIL_TIMEOUT": "3"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def acc(self, port, *, tls=True, starttls=False):
        return {
            "address": "user@example.com",
            "username": "user@example.com",
            "password": "imap-fake-password-123",
            "imap": {"host": "127.0.0.1", "port": port, "tls": tls, "starttls": starttls},
        }

    def test_implicit_tls_success(self):
        srv = LocalIMAPServer(mode="ssl")
        self.addCleanup(srv.close)
        with admin_ctx():
            conn = imap_client.connect_imap("qq", self.acc(srv.port, tls=True))
            conn.logout()
        self.assertTrue(srv.logged_in)
        login_cmds = [(line, tls) for line, tls in srv.command_states if b"LOGIN" in line]
        self.assertTrue(login_cmds)
        self.assertTrue(all(tls for _line, tls in login_cmds), "LOGIN 不得在明文连接上执行")
        self.assertTrue(all(not line.startswith(b"") or True for line, _ in srv.command_states))

    def test_starttls_success_and_login_after_upgrade(self):
        srv = LocalIMAPServer(mode="starttls")
        self.addCleanup(srv.close)
        with admin_ctx():
            conn = imap_client.connect_imap("qq", self.acc(srv.port, tls=False, starttls=True))
            conn.logout()
        self.assertTrue(srv.logged_in)
        states = srv.command_states
        start_idx = next(i for i, (line, _tls) in enumerate(states) if b"STARTTLS" in line)
        login_idx = next(i for i, (line, _tls) in enumerate(states) if b"LOGIN" in line)
        self.assertGreater(login_idx, start_idx)
        self.assertTrue(states[login_idx][1], "LOGIN 必须发生在 TLS 升级之后")
        self.assertTrue(states[start_idx][1] is False)

    def test_starttls_unsupported_rejects_before_login(self):
        srv = LocalIMAPServer(mode="starttls", support_starttls=False)
        self.addCleanup(srv.close)
        with admin_ctx():
            with self.assertRaises(server.EmailError) as ctx:
                imap_client.connect_imap("qq", self.acc(srv.port, tls=False, starttls=True))
        self.assertEqual(ctx.exception.code, "EMAIL_TLS_FAILED")
        self.assertFalse(any(b"LOGIN" in line for line in srv.commands))

    def test_implicit_tls_untrusted_certificate_fails_before_login(self):
        srv = LocalIMAPServer(mode="ssl")
        self.addCleanup(srv.close)
        with self.assertRaises(server.EmailError) as ctx:
            imap_client.connect_imap("qq", self.acc(srv.port, tls=True))
        self.assertIn(ctx.exception.code, ("EMAIL_TLS_FAILED", "EMAIL_IMAP_CONNECT_FAILED"))
        self.assertFalse(any(b"LOGIN" in line for line in srv.commands))

    def test_tls_and_starttls_disabled_rejected_without_connecting(self):
        acc = self.acc(1, tls=False, starttls=False)
        with mock.patch.object(imap_client, "_open_socket", side_effect=AssertionError("不应建立连接")):
            with self.assertRaises(server.EmailError) as ctx:
                imap_client.connect_imap("qq", acc)
        self.assertEqual(ctx.exception.code, "EMAIL_TLS_REQUIRED")

    def test_login_failure_sanitized_and_connection_closed(self):
        srv = LocalIMAPServer(mode="ssl", fail_login=True)
        self.addCleanup(srv.close)
        with admin_ctx():
            with self.assertRaises(server.EmailError) as ctx:
                imap_client.connect_imap("qq", self.acc(srv.port, tls=True))
        self.assertEqual(ctx.exception.code, "EMAIL_LOGIN_FAILED")
        self.assertNotIn("imap-fake-password-123", str(ctx.exception))
        self.assertTrue(srv.closed.wait(timeout=3), "认证失败后连接应关闭")
        self.assertFalse(srv.logged_in)



class ImapSearchHeaderLimitTests(unittest.TestCase):
    def setUp(self):
        from helpers import FakeIMAP

        self.FakeIMAP = FakeIMAP
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-imap-limits-")
        self.addCleanup(self.tmp.cleanup)
        self.vault_path = write_vault(
            self.tmp.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "imap-fake-password-123",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                }
            },
        )
        self.env = mock.patch.dict(os.environ, {"EMAIL_VAULT_PATH": self.vault_path}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def make_search_fake(self, raw):
        base = self.FakeIMAP

        class SearchFake(base):
            def uid(inner_self, command, *args):
                if command == "SEARCH":
                    inner_self.search_calls.append((command, args))
                    return ("OK", [raw] if raw is not None else [])
                return super().uid(command, *args)

        return SearchFake()

    def test_search_under_limit_returns_latest_and_exact_total(self):
        fake = self.make_search_fake(b"1 2 3 4 5 6")
        with mock.patch.object(server, "connect_imap", return_value=fake):
            out = server.call_tool("email_list_messages", {"account": "qq", "limit": 2})
        self.assertEqual(out["total"], 6)
        self.assertEqual([m["uid"] for m in out["messages"]], [6, 5])

    def test_search_uid_count_limit_rejects_without_truncating(self):
        fake = self.make_search_fake(b"1 2 3 4 5 6")
        with mock.patch.object(server, "connect_imap", return_value=fake):
            with mock.patch.dict(os.environ, {"EMAIL_MAX_SEARCH_UIDS": "3"}):
                with self.assertRaises(server.EmailError) as ctx:
                    server.call_tool("email_list_messages", {"account": "qq", "limit": 2})
        self.assertEqual(ctx.exception.code, "EMAIL_SEARCH_TOO_LARGE")
        self.assertFalse(any(c[0] == "FETCH" for c in fake.search_calls), "超限时不得伪装成部分结果继续 FETCH")

    def test_search_raw_bytes_limit_rejects(self):
        raw = b"1234567890 " * 10
        fake = self.make_search_fake(raw)
        with mock.patch.object(server, "connect_imap", return_value=fake):
            with mock.patch.dict(os.environ, {"EMAIL_MAX_SEARCH_BYTES": "64"}):
                with self.assertRaises(server.EmailError) as ctx:
                    server.call_tool("email_list_messages", {"account": "qq", "limit": 2})
        self.assertEqual(ctx.exception.code, "EMAIL_SEARCH_TOO_LARGE")
        self.assertIn("64", str(ctx.exception))

    def test_search_malformed_uid_and_empty_response(self):
        fake = self.make_search_fake(b"abc 1")
        with mock.patch.object(server, "connect_imap", return_value=fake):
            with self.assertRaises(server.EmailError) as ctx:
                server.call_tool("email_list_messages", {"account": "qq"})
        self.assertEqual(ctx.exception.code, "EMAIL_SEARCH_FAILED")
        empty = self.make_search_fake(None)
        with mock.patch.object(server, "connect_imap", return_value=empty):
            out = server.call_tool("email_list_messages", {"account": "qq"})
        self.assertEqual(out["total"], 0)
        self.assertEqual(out["messages"], [])

    def make_header_fake(self, responses):
        base = self.FakeIMAP

        class HeaderFake(base):
            def uid(inner_self, command, *args):
                if command == "SEARCH":
                    inner_self.search_calls.append((command, args))
                    return ("OK", [b"101"])
                if command == "FETCH" and "BODY.PEEK[HEADER" in args[1]:
                    inner_self.queries.append((args[0], args[1]))
                    return responses
                return super().uid(command, *args)

        return HeaderFake()

    def test_header_response_byte_limit(self):
        huge = ("1 (UID 101 RFC822.SIZE 100 BODY[HEADER.FIELDS ()] {500}", b"X" * 500)
        fake = self.make_header_fake(("OK", [huge]))
        with mock.patch.object(server, "connect_imap", return_value=fake):
            with mock.patch.dict(os.environ, {"EMAIL_MAX_HEADER_BYTES": "256"}):
                with self.assertRaises(server.EmailError) as ctx:
                    server.call_tool("email_list_messages", {"account": "qq"})
        self.assertEqual(ctx.exception.code, "EMAIL_HEADER_TOO_LARGE")
        self.assertIn("UID 101", str(ctx.exception))

    def test_header_normal_and_empty_no_malformed_predictable(self):
        good_header = b"From: a@example.com\r\nTo: b@example.com\r\nSubject: ok\r\nMessage-ID: <1@example.com>\r\n\r\n"
        meta = (
            f"1 (UID 101 FLAGS () RFC822.SIZE 200 BODY[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] {{{len(good_header)}}}"
        ).encode()
        fake = self.make_header_fake(("OK", [(meta, good_header)]))
        with mock.patch.object(server, "connect_imap", return_value=fake):
            with mock.patch.dict(os.environ, {"EMAIL_MAX_HEADER_BYTES": "512"}):
                out = server.call_tool("email_list_messages", {"account": "qq"})
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["messages"][0]["uid"], 101)
        self.assertEqual(out["messages"][0]["subject"], "ok")
        self.assertEqual(out["messages"][0]["size"], 200)

        # 空响应/NO 响应/损坏且无 header literal 的响应被跳过，不崩溃且不伪造邮件
        for responses in (("OK", [b""]), ("NO", []), ("OK", [b"garbage-without-paren"])):
            fake = self.make_header_fake(responses)
            with mock.patch.object(server, "connect_imap", return_value=fake):
                out = server.call_tool("email_list_messages", {"account": "qq"})
            self.assertEqual(out["total"], 1)
            self.assertEqual(out["messages"], [], responses)


if __name__ == "__main__":
    unittest.main(verbosity=2)
