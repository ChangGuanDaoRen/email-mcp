"""IMAP 连接、TLS/STARTTLS 强制、客户端取消与邮件头/原文获取。"""
from __future__ import annotations

import base64
import email
import imaplib
import re
import socket
import time

from . import security
from .config import load_config
from .security import EmailError, parse_proxy, sanitize_text
from .vault import require_credential


def _timeout() -> float:
    return load_config().timeout


def _open_socket(host: str, port: int, timeout: float, proxy: tuple[str, int] | None, cancel_token):
    if cancel_token is not None:
        cancel_token.check()
    if proxy is not None:
        return _connect_via_proxy(proxy, host, port, timeout, cancel_token=cancel_token)
    sock = socket.create_connection((host, port), timeout=timeout)
    if cancel_token is not None:
        cancel_token.register_closer(lambda: security.close_socket_quietly(sock))
    return sock


def _connect_via_proxy(
    proxy: tuple[str, int],
    host: str,
    port: int,
    timeout: float,
    cancel_token=None,
) -> socket.socket:
    if cancel_token is not None:
        cancel_token.check()
    sock = None
    try:
        sock = socket.create_connection(proxy, timeout=timeout)
        if cancel_token is not None:
            cancel_token.register_closer(lambda: security.close_socket_quietly(sock))
            cancel_token.check()
        deadline = time.monotonic() + timeout
        # 短轮询超时让取消能在不同平台的阻塞 recv 中及时生效。
        sock.settimeout(min(max(timeout, 0.05), 0.2))
        req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii")
        sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            if cancel_token is not None:
                cancel_token.check()
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                if time.monotonic() >= deadline:
                    raise EmailError(f"EMAIL_PROXY_ERROR: 代理 CONNECT {host}:{port} 响应超时", "EMAIL_PROXY_ERROR")
                continue
            if not chunk:
                raise EmailError(f"EMAIL_PROXY_ERROR: 代理在 CONNECT {host}:{port} 时断开", "EMAIL_PROXY_ERROR")
            buf += chunk
            if len(buf) > 16384:
                raise EmailError("EMAIL_PROXY_ERROR: 代理响应头过长", "EMAIL_PROXY_ERROR")
        sock.settimeout(timeout)
        if cancel_token is not None:
            cancel_token.check()
        status_line = buf.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 200 " not in status_line + " " or not status_line.startswith("HTTP/"):
            safe_line = sanitize_text(status_line, 200)
            raise EmailError(f"EMAIL_PROXY_ERROR: CONNECT {host}:{port} 被拒：{safe_line}", "EMAIL_PROXY_ERROR")
        if cancel_token is not None:
            cancel_token.check()
        return sock
    except EmailError:
        if sock is not None:
            security.close_socket_quietly(sock)
        raise
    except Exception:
        if sock is not None:
            security.close_socket_quietly(sock)
        if cancel_token is not None and cancel_token.cancelled:
            raise EmailError("EMAIL_CANCELLED: 请求已取消", "EMAIL_CANCELLED") from None
        raise EmailError(f"EMAIL_PROXY_ERROR: 无法通过代理 CONNECT {host}:{port}", "EMAIL_PROXY_ERROR") from None


def _make_imap_ssl_class(proxy: tuple[str, int] | None, ctx, cancel_token=None):
    class _IMAP4SSL(imaplib.IMAP4_SSL):
        def __init__(self, host: str, port: int, timeout: float):
            self._proxy = proxy
            self._cancel_token = cancel_token
            super().__init__(host, port, ssl_context=ctx, timeout=timeout)

        def _create_socket(self, timeout):
            actual_timeout = timeout or _timeout()
            sock = _open_socket(self.host, self.port, actual_timeout, self._proxy, self._cancel_token)
            try:
                wrapped = self.ssl_context.wrap_socket(sock, server_hostname=self.host)
            except Exception:
                security.close_socket_quietly(sock)
                if self._cancel_token is not None and self._cancel_token.cancelled:
                    raise EmailError("EMAIL_CANCELLED: 请求已取消", "EMAIL_CANCELLED") from None
                raise
            if self._cancel_token is not None:
                self._cancel_token.register_closer(lambda: security.close_socket_quietly(wrapped))
            return wrapped

    return _IMAP4SSL


def _make_imap_plain_class(proxy: tuple[str, int] | None, cancel_token=None):
    class _IMAP4(imaplib.IMAP4):
        def __init__(self, host: str, port: int, timeout: float):
            self._proxy = proxy
            self._cancel_token = cancel_token
            super().__init__(host, port, timeout=timeout)

        def _create_socket(self, timeout):
            return _open_socket(self.host, self.port, timeout or _timeout(), self._proxy, self._cancel_token)

    return _IMAP4


def connect_imap(account_id: str, acc: dict, cancel_token=None):
    cfg = acc.get("imap") if isinstance(acc.get("imap"), dict) else {}
    host = cfg.get("host")
    if not host:
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.imap.host 未配置", "EMAIL_CONFIG_INVALID")
    try:
        port = int(cfg.get("port") or 993)
    except (TypeError, ValueError):
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.imap.port 非法", "EMAIL_CONFIG_INVALID") from None
    if port < 1 or port > 65535:
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.imap.port 非法", "EMAIL_CONFIG_INVALID")

    user, password = require_credential(account_id, acc)
    mode = security.resolve_tls_mode(cfg, "imap", account_id)
    proxy = parse_proxy(acc.get("proxy"))
    ctx = security.create_tls_context()
    timeout = _timeout()
    if cancel_token is not None:
        cancel_token.check()
    conn = None
    try:
        if mode == "ssl":
            conn = _make_imap_ssl_class(proxy, ctx, cancel_token)(host, port, timeout)
        else:
            conn = _make_imap_plain_class(proxy, cancel_token)(host, port, timeout)
            if not getattr(conn, "capabilities", ()) or "STARTTLS" not in conn.capabilities:
                raise EmailError(f"EMAIL_TLS_FAILED: IMAP 服务器 {host}:{port} 不支持 STARTTLS", "EMAIL_TLS_FAILED")
            conn.starttls(ssl_context=ctx)
        if cancel_token is not None:
            cancel_token.check()
        typ, _ = conn.login(user, password)
        if typ != "OK":
            raise EmailError(f"EMAIL_LOGIN_FAILED: {refine_imap_error(conn)}", "EMAIL_LOGIN_FAILED")
        return conn
    except EmailError:
        if conn is not None:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
        raise
    except imaplib.IMAP4.error as exc:
        if conn is not None:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
        if cancel_token is not None and cancel_token.cancelled:
            raise EmailError("EMAIL_CANCELLED: 请求已取消", "EMAIL_CANCELLED") from None
        safe = sanitize_text(exc, 300)
        code = "EMAIL_TLS_FAILED" if ("SSL" in safe or "TLS" in safe or "certificate" in safe.lower()) else "EMAIL_LOGIN_FAILED"
        raise EmailError(f"{code}: {safe}", code) from None
    except Exception as exc:  # noqa: BLE001
        if conn is not None:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
        if cancel_token is not None and cancel_token.cancelled:
            raise EmailError("EMAIL_CANCELLED: 请求已取消", "EMAIL_CANCELLED") from None
        safe = sanitize_text(exc, 300)
        code = "EMAIL_TLS_FAILED" if any(k in safe.lower() for k in ("ssl", "tls", "certificate", "starttls")) else "EMAIL_IMAP_CONNECT_FAILED"
        raise EmailError(f"{code}: 无法连接 IMAP {host}:{port}：{safe}", code) from None


def connect_imap_legacy(account_id: str, acc: dict):
    """仅保留给可能的旧导入路径：等价于 connect_imap。"""
    return connect_imap(account_id, acc)


def refine_imap_error(conn) -> str:
    try:
        return sanitize_text(conn.error, 300)
    except Exception:  # noqa: BLE001
        return "login rejected"


def quote_mailbox(mailbox: str) -> str:
    name = str(mailbox or "INBOX")
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def decode_imap_utf7(text: str) -> str:
    """解码 modified UTF-7（IMAP 邮箱名），失败就原样返回。"""
    if "&" not in text:
        return text
    try:
        out = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch != "&":
                out.append(ch)
                i += 1
                continue
            end = text.find("-", i + 1)
            if end == -1:
                out.append(text[i:])
                break
            chunk = text[i + 1:end]
            if chunk == "":
                out.append("&")
            else:
                b64 = chunk.replace(",", "/")
                b64 += "=" * (-len(b64) % 4)
                out.append(base64.b64decode(b64).decode("utf-16-be"))
            i = end + 1
        return "".join(out)
    except Exception:  # noqa: BLE001
        return text


def parse_list_line(line: bytes | str) -> dict | None:
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    match = re.match(r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.*)$', line.strip())
    if not match:
        return None
    name = match.group("name").strip()
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    delim = match.group("delim")
    return {
        "name": name,
        "display_name": decode_imap_utf7(name),
        "delimiter": None if delim == "NIL" else delim.strip('"'),
        "flags": [f.strip() for f in match.group("flags").split() if f.strip()],
    }


def decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except Exception:  # noqa: BLE001
        return value


_decode_header = decode_header


def parse_fetch_header(meta: bytes, literal: bytes | None) -> dict:
    text = meta.decode("latin-1", "replace")
    flags = []
    m_flags = re.search(r"FLAGS \(([^)]*)\)", text)
    if m_flags:
        flags = [f for f in m_flags.group(1).split() if f]
    size = None
    m_size = re.search(r"RFC822\.SIZE (\d+)", text)
    if m_size:
        size = int(m_size.group(1))
    from email import policy
    from email.parser import BytesParser

    msg = BytesParser(policy=policy.default).parsebytes(literal or b"")
    return {
        "subject": str(msg.get("Subject") or ""),
        "from": str(msg.get("From") or ""),
        "to": str(msg.get("To") or ""),
        "date": str(msg.get("Date") or ""),
        "message_id": str(msg.get("Message-ID") or ""),
        "size": size,
        "flags": flags,
        "seen": "\\Seen" in flags,
    }


_parse_fetch_header = parse_fetch_header


def search_uids(conn, criteria_list: list[str], mailbox: str, config=None) -> list[str]:
    cfg = config or load_config()
    typ, _ = conn.select(quote_mailbox(mailbox), readonly=True)
    if typ != "OK":
        raise EmailError(f"EMAIL_MAILBOX_FAILED: 无法打开邮箱 {mailbox}", "EMAIL_MAILBOX_FAILED")
    typ, data = conn.uid("SEARCH", *criteria_list)
    if typ != "OK":
        raise EmailError("EMAIL_SEARCH_FAILED: IMAP SEARCH 失败", "EMAIL_SEARCH_FAILED")
    pieces = []
    total_bytes = 0
    for part in data or []:
        if part is None:
            continue
        if isinstance(part, bytes):
            piece = part
        elif isinstance(part, str):
            piece = part.encode("utf-8", "replace")
        else:
            piece = str(part).encode("utf-8", "replace")
        total_bytes += len(piece)
        if total_bytes > cfg.max_search_bytes:
            raise EmailError(
                f"EMAIL_SEARCH_TOO_LARGE: IMAP SEARCH 原始响应超过上限 {cfg.max_search_bytes} 字节",
                "EMAIL_SEARCH_TOO_LARGE",
            )
        if piece:
            pieces.append(piece)
    raw = b" ".join(pieces)
    if raw.strip() == b"":
        return []
    result: list[str] = []
    for part in raw.split():
        if len(result) + 1 > cfg.max_search_uids:
            raise EmailError(
                f"EMAIL_SEARCH_TOO_LARGE: IMAP SEARCH UID 数量超过上限 {cfg.max_search_uids}",
                "EMAIL_SEARCH_TOO_LARGE",
            )
        try:
            token = part.decode("ascii")
        except UnicodeDecodeError:
            raise EmailError("EMAIL_SEARCH_FAILED: IMAP SEARCH 返回非 ASCII UID", "EMAIL_SEARCH_FAILED") from None
        if not token.isdigit() or int(token) <= 0:
            raise EmailError("EMAIL_SEARCH_FAILED: IMAP SEARCH 返回非法 UID", "EMAIL_SEARCH_FAILED")
        result.append(token)
    return result


_search_uids = search_uids


def list_headers(conn, uids: list[str], limit: int, config=None) -> list[dict]:
    cfg = config or load_config()
    items = []
    for uid in reversed(uids[-limit:]):
        typ, data = conn.uid(
            "FETCH",
            uid,
            "(FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])",
        )
        if typ != "OK" or not data:
            continue
        meta = b""
        literal = None
        total_bytes = 0
        saw_component = False
        for part in data:
            if part is None:
                continue
            if isinstance(part, tuple) and len(part) >= 2:
                meta_raw, literal_raw = part[0], part[1]
                meta_bytes = meta_raw if isinstance(meta_raw, bytes) else str(meta_raw).encode("utf-8", "replace")
                literal_bytes = literal_raw if isinstance(literal_raw, bytes) else str(literal_raw).encode("utf-8", "replace")
                total_bytes += len(meta_bytes) + len(literal_bytes)
                if total_bytes > cfg.max_header_bytes:
                    raise EmailError(
                        f"EMAIL_HEADER_TOO_LARGE: UID {uid} 邮件头响应超过上限 {cfg.max_header_bytes} 字节",
                        "EMAIL_HEADER_TOO_LARGE",
                    )
                meta = meta_bytes
                literal = literal_bytes
                saw_component = True
                break
            if isinstance(part, bytes):
                total_bytes += len(part)
                if total_bytes > cfg.max_header_bytes:
                    raise EmailError(
                        f"EMAIL_HEADER_TOO_LARGE: UID {uid} 邮件头响应超过上限 {cfg.max_header_bytes} 字节",
                        "EMAIL_HEADER_TOO_LARGE",
                    )
                if part:
                    meta += part
                    saw_component = True
        if not saw_component:
            continue
        if literal is None and b"(" not in meta:
            continue
        try:
            info = parse_fetch_header(meta, literal)
        except Exception:  # noqa: BLE001
            continue
        items.append({"uid": int(uid), **info})
    return items


_list_headers = list_headers


def _select(conn, mailbox: str, readonly: bool) -> None:
    typ, _ = conn.select(quote_mailbox(mailbox), readonly=readonly)
    if typ != "OK":
        raise EmailError(f"EMAIL_MAILBOX_FAILED: 无法打开邮箱 {mailbox}", "EMAIL_MAILBOX_FAILED")


def _fetch_size(conn, uid: int) -> int | None:
    typ, data = conn.uid("FETCH", str(uid), "(RFC822.SIZE)")
    if typ != "OK" or not data:
        return None
    fragments = []
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2:
            meta = part[0]
        elif isinstance(part, bytes):
            meta = part
        else:
            meta = str(part).encode("utf-8", "replace")
        if isinstance(meta, bytes):
            fragments.append(meta)
        else:
            fragments.append(str(meta).encode("utf-8", "replace"))
    text = b" ".join(fragments).decode("latin-1", "replace")
    match = re.search(r"RFC822\.SIZE\s+(\d+)", text, re.IGNORECASE)
    return int(match.group(1)) if match else None


def fetch_raw(conn, uid: int, mailbox: str, max_message_bytes: int | None = None, cancel_token=None) -> bytes:
    cfg = None
    if max_message_bytes is None:
        cfg = load_config()
        max_message_bytes = cfg.max_message_bytes
    if cancel_token is not None:
        cancel_token.check()
    _select(conn, mailbox, readonly=True)
    if cancel_token is not None:
        cancel_token.check()
    size = _fetch_size(conn, uid)
    if size is None:
        raise EmailError(f"EMAIL_MESSAGE_SIZE_UNKNOWN: 无法取得 UID {uid} 的 RFC822.SIZE，拒绝整封下载", "EMAIL_MESSAGE_SIZE_UNKNOWN")
    if size > max_message_bytes:
        raise EmailError(
            f"EMAIL_MESSAGE_TOO_LARGE: 邮件大小 {size} 字节超过上限 {max_message_bytes}",
            "EMAIL_MESSAGE_TOO_LARGE",
        )
    if cancel_token is not None:
        cancel_token.check()
    typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK" or not data:
        raise EmailError(f"EMAIL_MESSAGE_NOT_FOUND: 未找到 UID {uid}", "EMAIL_MESSAGE_NOT_FOUND")
    if cancel_token is not None:
        cancel_token.check()
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2:
            raw = part[1]
            if not isinstance(raw, bytes):
                raw = str(raw).encode("utf-8", "replace")
            if len(raw) > max_message_bytes:
                raise EmailError(
                    f"EMAIL_MESSAGE_TOO_LARGE: 邮件实际大小 {len(raw)} 字节超过上限 {max_message_bytes}",
                    "EMAIL_MESSAGE_TOO_LARGE",
                )
            return raw
    raise EmailError(f"EMAIL_MESSAGE_NOT_FOUND: UID {uid} 没有内容", "EMAIL_MESSAGE_NOT_FOUND")


_fetch_raw = fetch_raw
