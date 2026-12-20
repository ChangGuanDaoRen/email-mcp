import json
import os
import tempfile
import unittest
from unittest import mock

from helpers import StdioProcess, write_vault

import server
from email_mcp import protocol, security, vault


class ProxyAndSecretTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-sec-")
        self.addCleanup(self.tmp.cleanup)
        self.password = "test-vault-password-123456"
        self.proxy_password = "test-proxy-password-123456"
        self.proxy_url = f"http://proxyuser:{self.proxy_password}@127.0.0.1:17890"
        self.vault_path = write_vault(
            self.tmp.name,
            {
                "secure": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": self.password,
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                    "proxy": self.proxy_url,
                    "note": "test account",
                },
                "goodproxy": {
                    "address": "user2@example.com",
                    "password": "another-password-123456",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                    "proxy": "http://127.0.0.1:17890",
                },
                "notetrap": {
                    "address": "user3@example.com",
                    "password": "another-password-654321",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                    "note": "应用专用密码：abcd efgh ijkl mnop；备用 qrstuvwxyzabcdef；仅作说明",
                },
            },
        )
        self.env = mock.patch.dict(os.environ, {"EMAIL_VAULT_PATH": self.vault_path}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_parse_proxy_rejects_auth_without_echoing_url(self):
        with self.assertRaises(server.EmailError) as ctx:
            security.parse_proxy(self.proxy_url)
        self.assertEqual(ctx.exception.code, "EMAIL_PROXY_INVALID")
        self.assertNotIn(self.proxy_password, str(ctx.exception))
        self.assertNotIn("proxyuser", str(ctx.exception))
        self.assertNotIn("127.0.0.1", str(ctx.exception))
        with self.assertRaises(server.EmailError) as ctx2:
            security.parse_proxy("socks5://host:1080")
        self.assertEqual(ctx2.exception.code, "EMAIL_PROXY_INVALID")
        self.assertNotIn("socks5://host", str(ctx2.exception))
        self.assertEqual(security.parse_proxy("http://127.0.0.1:17890"), ("127.0.0.1", 17890))
        self.assertEqual(security.parse_proxy(None), None)

    def test_account_public_never_returns_password_or_proxy_url(self):
        result = server.call_tool("email_list_accounts", {})
        text = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(self.password, text)
        self.assertNotIn(self.proxy_password, text)
        self.assertNotIn(self.proxy_url, text)
        accounts = {a["id"]: a for a in result["accounts"]}
        self.assertTrue(accounts["secure"]["has_password"])
        self.assertNotIn("password", accounts["secure"])
        self.assertNotIn("proxy", accounts["secure"])
        self.assertTrue(accounts["secure"]["proxy_enabled"])
        self.assertNotIn("proxy_host", accounts["secure"])
        self.assertEqual(accounts["goodproxy"]["proxy_host"], "127.0.0.1")
        self.assertEqual(accounts["goodproxy"]["proxy_port"], 17890)
        self.assertNotIn("http://127.0.0.1:17890", text)
        note = accounts["notetrap"]["note"]
        self.assertIn("***", note)
        self.assertIn("仅作说明", note)
        for leaked in ("abcd efgh ijkl mnop", "abcdefghijklmnop", "qrstuvwxyzabcdef", "another-password-654321"):
            self.assertNotIn(leaked, text)

    def test_sanitize_text_redacts_app_passwords_and_labeled_secrets(self):
        cases = {
            "应用专用密码：abcd efgh ijkl mnop": ("abcd efgh ijkl mnop", "efgh ijkl"),
            "备用 qrstuvwxyzabcdef": ("qrstuvwxyzabcdef",),
            "密码：abc123": ("abc123",),
            "授权码=abc123": ("abc123",),
            "pwd: swordfish": ("swordfish",),
        }
        for raw, secrets in cases.items():
            out = security.sanitize_text(raw)
            for secret in secrets:
                self.assertNotIn(secret, out)
            self.assertIn("***", out)
        self.assertEqual(security.sanitize_text("仅作说明：test account"), "仅作说明：test account")
        self.assertEqual(security.sanitize_text("16 位授权码：网页版 设置"), "16 位授权码：网页版 设置")

    def test_email_error_and_details_are_sanitized(self):
        exc = server.EmailError(
            f"EMAIL_CONFIG_INVALID: password={self.password} url={self.proxy_url}",
            "EMAIL_CONFIG_INVALID",
            {"detail": f"secret {self.password}", "proxy": self.proxy_url},
        )
        for text in [str(exc), json.dumps(exc.to_payload(), ensure_ascii=False)]:
            self.assertNotIn(self.password, text)
            self.assertNotIn(self.proxy_password, text)
        self.assertIn("***", str(exc))

    def test_tool_call_proxy_auth_error_and_malformed_vault_do_not_leak(self):
        with self.assertRaises(server.EmailError) as ctx:
            server.call_tool("email_list_mailboxes", {"account": "security"})
        self.assertNotIn(self.proxy_password, str(ctx.exception))
        self.assertNotIn(self.password, str(ctx.exception))
        bad_vault = os.path.join(self.tmp.name, "bad.json")
        with open(bad_vault, "w", encoding="utf-8") as fh:
            fh.write('{"email": {"accounts": {"x": {"password": "broken-secret-12345"')  # 非法 JSON
        with mock.patch.dict(os.environ, {"EMAIL_VAULT_PATH": bad_vault}):
            with self.assertRaises(server.EmailError) as ctx2:
                vault.load_vault()
            self.assertEqual(ctx2.exception.code, "EMAIL_VAULT_UNAVAILABLE")
            self.assertNotIn("broken-secret-12345", str(ctx2.exception))

    def test_unexpected_internal_exception_does_not_leak_traceback_or_secret(self):
        logs = []

        def boom(name, args, **kwargs):
            raise RuntimeError(f"boom {self.password} {self.proxy_password}")

        out = protocol.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "email_list_accounts", "arguments": {}}},
            call_tool=boom,
            list_tools=server.list_tools,
        )
        body = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(self.password, body)
        self.assertNotIn(self.proxy_password, body)
        self.assertIn("EMAIL_INTERNAL_ERROR", body)


    def test_proxy_connect_failure_does_not_echo_url_or_secret(self):
        import socket
        import threading

        server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_sock.bind(("127.0.0.1", 0))
        server_sock.listen(1)
        port = server_sock.getsockname()[1]

        def run():
            try:
                conn, _ = server_sock.accept()
                conn.recv(2048)
                conn.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required " + self.proxy_password.encode() + b"\r\n\r\n"
                )
                conn.close()
            except Exception:
                pass

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            vault.load_vault()  # 登记动态秘密，验证统一脱敏
            with self.assertRaises(server.EmailError) as ctx:
                server._connect_via_proxy(("127.0.0.1", port), "imap.example.com", 993, 2)
            self.assertEqual(ctx.exception.code, "EMAIL_PROXY_ERROR")
            self.assertNotIn(self.proxy_password, str(ctx.exception))
            self.assertNotIn("proxyuser", str(ctx.exception))
            self.assertNotIn(self.proxy_url, str(ctx.exception))
        finally:
            server_sock.close()
            thread.join(timeout=2)

    def test_config_invalid_values_rejected_without_secret_output(self):
        from email_mcp import config

        invalid_sets = [
            {"EMAIL_MAX_MIME_DEPTH": "0", "EMAIL_TIMEOUT": "-1"},
            {"EMAIL_MAX_MCP_RESPONSE_BYTES": "0"},
            {"EMAIL_MAX_SEARCH_UIDS": "0"},
            {"EMAIL_MAX_SEARCH_BYTES": "1"},
            {"EMAIL_MAX_HEADER_BYTES": "1"},
        ]
        for env in invalid_sets:
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env):
                    with self.assertRaises(server.EmailError) as ctx:
                        config.load_config()
                    self.assertEqual(ctx.exception.code, "EMAIL_CONFIG_INVALID")
                    self.assertNotIn(self.password, str(ctx.exception))

    def test_child_stdio_stderr_and_stdout_no_proxy_or_vault_secret(self):
        env = {"EMAIL_MCP_ENABLE_WRITE": "1"}
        child = StdioProcess(self.vault_path, env)
        self.addCleanup(child.close)
        child.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "email_list_accounts", "arguments": {}}})
        out = child.recv()
        self.assertNotIn(self.password, json.dumps(out, ensure_ascii=False))
        self.assertNotIn(self.proxy_password, json.dumps(out, ensure_ascii=False))
        child.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "email_list_mailboxes", "arguments": {"account": "secure"}}})
        err = child.recv()
        self.assertTrue(err["result"]["isError"])
        self.assertNotIn(self.proxy_password, json.dumps(err, ensure_ascii=False))
        self.assertNotIn(self.proxy_password, child.stderr_text())
        self.assertNotIn(self.password, child.stderr_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
