from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CERT = os.path.join(HERE, "fixtures", "test-local-cert.pem")
KEY = os.path.join(HERE, "fixtures", "test-local-key.pem")

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def make_raw_mail(attachments=None, body_text="你好，这是一封测试邮件。\n第二行。", html=None, cte=None):
    msg = EmailMessage()
    msg["From"] = "Alice <alice@example.com>"
    msg["To"] = "user@example.com"
    msg["Subject"] = "测试主题"
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="example.com")
    msg.set_content(body_text)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    if cte is not None:
        # 测试畸形 Content-Transfer-Encoding 时手工构建。
        del msg["Content-Transfer-Encoding"]
    for att in attachments or []:
        msg.add_attachment(att["data"], maintype="application", subtype="octet-stream", filename=att.get("filename", "a.bin"))
    raw = msg.as_bytes()
    if cte is not None:
        raw = raw.replace(b"Content-Transfer-Encoding: base64", b"Content-Transfer-Encoding: " + cte.encode("ascii"), 1)
    return raw


def write_vault(directory, accounts):
    path = os.path.join(directory, "vault.json")
    data = {"email": {"accounts": accounts}}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    return path


def temp_vault_dir():
    return tempfile.TemporaryDirectory(prefix="email-mcp-test-")


class FakeIMAP:
    def __init__(self, raw=None, size=None, login_error=False):
        self.raw = raw if raw is not None else make_raw_mail()
        self.size = size if size is not None else len(self.raw)
        self.logged_out = False
        self.login_error = login_error
        self.login_args = None
        self.selected = []
        self.stored = []
        self.search_calls = []
        self.queries = []

    def login(self, user, password):
        self.login_args = (user, password)
        if self.login_error:
            self.error = "AUTHENTICATIONFAILED"
            raise self.error
        return ("OK", [b"logged in"])

    def logout(self):
        self.logged_out = True
        return ("BYE", [b"bye"])

    def close(self):
        self.logged_out = True

    def select(self, mailbox, readonly=False):
        self.selected.append((mailbox, readonly))
        return ("OK", [b"1"])

    def list(self):
        return (
            "OK",
            [
                b'(\\HasNoChildren) "/" "INBOX"',
                b'(\\HasNoChildren) "/" "&V4NXPpCuTvY-"',
                b'(\\HasNoChildren) "/" "Sent"',
            ],
        )

    def uid(self, command, *args):
        self.search_calls.append((command, args))
        if command == "SEARCH":
            return ("OK", [b"101 102"])
        if command == "FETCH":
            uid, query = args[0], args[1]
            self.queries.append((uid, query))
            if query == "(RFC822.SIZE)":
                return ("OK", [(f"1 (UID {uid} RFC822.SIZE {self.size})".encode(), b"")])
            if "RFC822.SIZE" in query:
                header = (
                    f"From: Alice <alice@example.com>\r\nTo: someone@example.com\r\n"
                    f"Subject: Mail {uid}\r\nDate: Tue, 16 Dec 2026 08:00:00 +0800\r\n"
                    f"Message-ID: <m{uid}@example.com>\r\n\r\n"
                ).encode("utf-8")
                meta = (
                    f"1 (UID {uid} FLAGS (\\Seen) RFC822.SIZE {self.size} "
                    f"BODY[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)] {{{len(header)}}}"
                ).encode()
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
        self.fail_on_send = False
        self.fail_on_quit = False
        self.send_attempts = 0

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.send_attempts += 1
        if self.fail_on_send:
            raise ConnectionResetError("connection reset during DATA")
        self.sent.append((msg, from_addr, to_addrs))
        return {}

    def quit(self):
        if self.fail_on_send:
            raise ConnectionResetError("connection lost")
        if self.fail_on_quit:
            raise OSError("quit failed")
        self.logged_out = True

    def close(self):
        self.logged_out = True


def trusted_tls_context(original=None):
    from email_mcp import security

    ctx = (original or security.create_tls_context)()
    ctx.load_verify_locations(cafile=CERT)
    return ctx


class _LineServer:
    server_ctx = None

    def __init__(self, handler, *, use_tls=False, starttls=False, cert_ok=True):
        self.handler = handler
        self.use_tls = use_tls
        self.starttls = starttls
        self.cert_ok = cert_ok
        self.commands = []
        self.command_states = []
        self.errors = []
        self.closed = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _ssl_ctx(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(CERT, KEY)
        return ctx

    def _run(self):
        try:
            conn, _ = self.sock.accept()
            raw = conn
            if self.use_tls:
                raw = self._ssl_ctx().wrap_socket(raw, server_side=True)
            self.handler(self, raw)
        except Exception as exc:  # noqa: BLE001
            self.errors.append(exc)
        finally:
            try:
                self.sock.close()
            except Exception:
                pass
            self.closed.set()
            try:
                raw.close()
            except Exception:
                pass

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass
        self._thread.join(timeout=3)


class LocalIMAPServer(_LineServer):
    def __init__(self, *, mode="ssl", support_starttls=None, fail_login=False, accept_auth=True):
        self.mode = mode
        self.fail_login = fail_login
        self.accept_auth = accept_auth
        self.starttls_supported = (mode == "starttls") if support_starttls is None else support_starttls
        self.logged_in = False
        super().__init__(self._handle, use_tls=(mode == "ssl"), starttls=(mode == "starttls"))

    def _handle(self, server, conn):
        tls_active = self.mode == "ssl"
        conn.sendall(b"* OK [CAPABILITY IMAP4rev1 STARTTLS AUTH=PLAIN] ready\r\n")
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                break
            buf += data
            while b"\r\n" in buf:
                line, buf = buf.split(b"\r\n", 1)
                if not line:
                    continue
                self.commands.append(line)
                self.command_states.append((line, tls_active))
                parts = line.split(b" ", 2)
                tag = parts[0]
                cmd = parts[1].upper() if len(parts) > 1 else b""
                if cmd == b"CAPABILITY":
                    caps = b"IMAP4rev1 AUTH=PLAIN"
                    if not tls_active and self.starttls_supported:
                        caps += b" STARTTLS"
                    conn.sendall(b"* CAPABILITY " + caps + b"\r\n" + tag + b" OK CAPABILITY\r\n")
                elif cmd == b"STARTTLS":
                    if not self.starttls_supported or tls_active:
                        conn.sendall(tag + b" BAD STARTTLS unsupported\r\n")
                        continue
                    conn.sendall(tag + b" OK begin tls\r\n")
                    conn = self._ssl_ctx().wrap_socket(conn, server_side=True)
                    tls_active = True
                    buf = b""
                elif cmd == b"LOGIN":
                    if self.fail_login or not self.accept_auth:
                        conn.sendall(tag + b" NO [AUTHENTICATIONFAILED] Invalid credentials\r\n")
                    else:
                        self.logged_in = True
                        conn.sendall(tag + b" OK logged in\r\n")
                elif cmd == b"LOGOUT":
                    conn.sendall(b"* BYE\r\n" + tag + b" OK logout\r\n")
                    try:
                        conn.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    conn.close()
                    return
                else:
                    conn.sendall(tag + b" OK done\r\n")
        conn.close()


class LocalSMTPServer(_LineServer):
    def __init__(self, *, mode="ssl", support_starttls=None, fail_auth=False):
        self.mode = mode
        self.fail_auth = fail_auth
        self.starttls_supported = (mode == "starttls") if support_starttls is None else support_starttls
        self.auth_seen = False
        super().__init__(self._handle, use_tls=(mode == "ssl"), starttls=(mode == "starttls"))

    def _handle(self, server, conn):
        tls_active = self.mode == "ssl"
        conn.sendall(b"220 localhost ESMTP\r\n")
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                break
            buf += data
            while b"\r\n" in buf:
                line, buf = buf.split(b"\r\n", 1)
                if not line:
                    continue
                self.commands.append(line)
                self.command_states.append((line, tls_active))
                cmd = line.split(b" ", 1)[0].upper()
                if cmd == b"EHLO":
                    caps = [b"250-localhost"]
                    if not tls_active and self.starttls_supported:
                        caps.append(b"250-STARTTLS")
                    caps.append(b"250 AUTH PLAIN")
                    conn.sendall(b"\r\n".join(caps) + b"\r\n")
                elif cmd == b"STARTTLS":
                    if not self.starttls_supported or tls_active:
                        conn.sendall(b"454 STARTTLS unavailable\r\n")
                        continue
                    conn.sendall(b"220 Ready to start TLS\r\n")
                    conn = self._ssl_ctx().wrap_socket(conn, server_side=True)
                    tls_active = True
                    buf = b""
                elif cmd == b"AUTH":
                    self.auth_seen = True
                    if self.fail_auth:
                        conn.sendall(b"535 5.7.8 Authentication credentials invalid\r\n")
                    else:
                        conn.sendall(b"235 2.7.0 Authentication successful\r\n")
                elif cmd == b"QUIT":
                    conn.sendall(b"221 Bye\r\n")
                    conn.close()
                    return
                else:
                    conn.sendall(b"250 OK\r\n")
        conn.close()


class StdioProcess:
    def __init__(self, vault_path, extra_env=None):
        env = dict(os.environ)
        env["EMAIL_VAULT_PATH"] = vault_path
        env.pop("EMAIL_MCP_READONLY", None)
        env.pop("EMAIL_MCP_ENABLE_WRITE", None)
        if extra_env:
            env.update(extra_env)
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "server.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.lines: queue.Queue = queue.Queue()
        self.stderr_lines: list[str] = []
        self._out_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._err_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._out_thread.start()
        self._err_thread.start()

    def _read_stdout(self):
        for line in self.proc.stdout:
            self.lines.put(line)

    def _read_stderr(self):
        for line in self.proc.stderr:
            self.stderr_lines.append(line.decode("utf-8", "replace"))

    def send(self, obj):
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def send_raw(self, text):
        self.proc.stdin.write(text.encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def recv(self, timeout=5.0):
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError("等待 stdout 超时；stderr=" + "".join(self.stderr_lines))
        return json.loads(line.decode("utf-8"))

    def recv_for_id(self, msg_id, timeout=5.0):
        deadline = time.time() + timeout
        seen = []
        while time.time() < deadline:
            remaining = max(0.05, deadline - time.time())
            line = self.lines.get(timeout=remaining) if not self.lines.empty() else None
            if line is None:
                try:
                    line = self.lines.get(timeout=0.1)
                except queue.Empty:
                    continue
            obj = json.loads(line.decode("utf-8"))
            if obj.get("id") == msg_id:
                return obj
            seen.append(obj)
        raise AssertionError(f"未收到 id={msg_id!r} 的响应，已收到 {seen!r}")

    def stderr_text(self):
        return "".join(self.stderr_lines)

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self._out_thread.join(timeout=2)
        self._err_thread.join(timeout=2)
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except Exception:
                pass


@contextlib.contextmanager
def admin_ctx():
    from unittest import mock

    from email_mcp import security

    original = security.create_tls_context
    with mock.patch.object(
        security, "create_tls_context", side_effect=lambda *a, **k: trusted_tls_context(original)
    ), mock.patch("socket.getfqdn", return_value="localhost.localdomain"):
        yield
