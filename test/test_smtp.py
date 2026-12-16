import os
import tempfile
import unittest
from unittest import mock

from helpers import FakeSMTP, LocalSMTPServer, admin_ctx, write_vault

import server
from email_mcp import smtp_client


class SmtpTlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-smtp-")
        self.addCleanup(self.tmp.cleanup)
        self.vault_path = write_vault(
            self.tmp.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "smtp-fake-password-123",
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
            "password": "smtp-fake-password-123",
            "smtp": {"host": "127.0.0.1", "port": port, "tls": tls, "starttls": starttls},
        }

    def test_implicit_tls_success(self):
        srv = LocalSMTPServer(mode="ssl")
        self.addCleanup(srv.close)
        with admin_ctx():
            conn = smtp_client.connect_smtp("qq", self.acc(srv.port, tls=True))
            conn.quit()
        self.assertTrue(srv.auth_seen)
        auth = [(line, tls) for line, tls in srv.command_states if line.upper().startswith(b"AUTH")]
        self.assertTrue(auth)
        self.assertTrue(all(tls for _line, tls in auth), "AUTH 不得在明文连接上执行")

    def test_starttls_success_and_auth_after_upgrade(self):
        srv = LocalSMTPServer(mode="starttls")
        self.addCleanup(srv.close)
        with admin_ctx():
            conn = smtp_client.connect_smtp("qq", self.acc(srv.port, tls=False, starttls=True))
            conn.quit()
        self.assertTrue(srv.auth_seen)
        states = srv.command_states
        start_idx = next(i for i, (line, _tls) in enumerate(states) if line.upper().startswith(b"STARTTLS"))
        auth_idx = next(i for i, (line, _tls) in enumerate(states) if line.upper().startswith(b"AUTH"))
        self.assertGreater(auth_idx, start_idx)
        self.assertTrue(states[auth_idx][1])
        self.assertFalse(states[start_idx][1])

    def test_starttls_unsupported_rejects_before_auth(self):
        srv = LocalSMTPServer(mode="starttls", support_starttls=False)
        self.addCleanup(srv.close)
        with admin_ctx():
            with self.assertRaises(server.EmailError) as ctx:
                smtp_client.connect_smtp("qq", self.acc(srv.port, tls=False, starttls=True))
        self.assertEqual(ctx.exception.code, "EMAIL_TLS_FAILED")
        self.assertFalse(any(line.upper().startswith(b"AUTH") for line in srv.commands))

    def test_untrusted_certificate_fails_before_auth(self):
        srv = LocalSMTPServer(mode="ssl")
        self.addCleanup(srv.close)
        with self.assertRaises(server.EmailError) as ctx:
            smtp_client.connect_smtp("qq", self.acc(srv.port, tls=True))
        self.assertIn(ctx.exception.code, ("EMAIL_TLS_FAILED", "EMAIL_SMTP_CONNECT_FAILED"))
        self.assertFalse(any(line.upper().startswith(b"AUTH") for line in srv.commands))

    def test_tls_and_starttls_disabled_rejected_without_connecting(self):
        acc = self.acc(1, tls=False, starttls=False)
        with mock.patch.object(smtp_client, "_open_socket", side_effect=AssertionError("不应建立连接")):
            with self.assertRaises(server.EmailError) as ctx:
                smtp_client.connect_smtp("qq", acc)
        self.assertEqual(ctx.exception.code, "EMAIL_TLS_REQUIRED")

    def test_auth_failure_sanitized_and_connection_closed(self):
        srv = LocalSMTPServer(mode="ssl", fail_auth=True)
        self.addCleanup(srv.close)
        with admin_ctx():
            with self.assertRaises(server.EmailError) as ctx:
                smtp_client.connect_smtp("qq", self.acc(srv.port, tls=True))
        self.assertEqual(ctx.exception.code, "EMAIL_LOGIN_FAILED")
        self.assertNotIn("smtp-fake-password-123", str(ctx.exception))
        self.assertTrue(srv.closed.wait(timeout=3), "认证失败后连接应关闭")

    def test_send_stage_interruption_reports_uncertain_and_never_retries(self):
        fake = FakeSMTP()
        fake.fail_on_send = True
        with mock.patch.dict(os.environ, {"EMAIL_MCP_ENABLE_WRITE": "1"}):
            with mock.patch.object(server, "connect_smtp", return_value=fake):
                with self.assertRaises(server.EmailError) as ctx:
                    server.call_tool(
                        "email_send",
                        {
                            "account": "qq",
                            "to": "to@example.com",
                            "subject": "test",
                            "body": "body",
                        },
                    )
        self.assertEqual(ctx.exception.code, "EMAIL_SEND_UNCERTAIN")
        self.assertEqual(ctx.exception.details, {"uncertain": True})
        self.assertEqual(fake.send_attempts, 1)
        self.assertNotIn("smtp-fake-password-123", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
