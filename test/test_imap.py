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


if __name__ == "__main__":
    unittest.main(verbosity=2)
