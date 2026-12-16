#!/usr/bin/env python3
"""email-mcp：多账号邮箱 MCP Server（stdio，JSON-RPC 2.0，只用 Python 标准库）。

账号配置与密码只从 vault.json 读取（默认 C:/my/key/vault.json，可用 EMAIL_VAULT_PATH 覆盖）：
  vault.email.accounts.<id> = {
    "label", "address", "username", "password",
    "imap": {"host", "port", "tls", "starttls"},
    "smtp": {"host", "port", "tls", "starttls"},
    "proxy": "http://127.0.0.1:17890"   # 可选，IMAP/SMTP 走 HTTP CONNECT
  }

工具：
  email_list_accounts / email_list_mailboxes / email_list_messages /
  email_search_messages / email_read_message / email_get_attachment /
  email_send / email_mark_read
环境变量：
  EMAIL_VAULT_PATH    vault 路径
  EMAIL_MCP_READONLY  1/true 时只注册读工具并拒绝写工具
  EMAIL_TIMEOUT       连接超时秒（默认 20）
"""
from __future__ import annotations

import base64
import email
import imaplib
import json
import os
import re
import smtplib
import socket
import ssl
import sys
import traceback
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, make_msgid
from html.parser import HTMLParser
from urllib.parse import urlparse

SERVER_NAME = "email-mcp"
SERVER_VERSION = "0.1.0"
DEFAULT_VAULT_PATH = "C:/my/key/vault.json"
DEFAULT_TIMEOUT = 20.0


class EmailError(Exception):
    def __init__(self, message: str, code: str = "EMAIL_ERROR"):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- vault

def vault_path() -> str:
    return os.environ.get("EMAIL_VAULT_PATH") or DEFAULT_VAULT_PATH


def load_vault() -> dict:
    path = vault_path()
    if not os.path.isfile(path):
        raise EmailError(f"EMAIL_VAULT_UNAVAILABLE: vault 文件不存在：{path}", "EMAIL_VAULT_UNAVAILABLE")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        raise EmailError(f"EMAIL_VAULT_UNAVAILABLE: vault 不是合法 JSON：{exc}", "EMAIL_VAULT_UNAVAILABLE") from exc
    if not isinstance(data, dict):
        raise EmailError("EMAIL_VAULT_UNAVAILABLE: vault 顶层必须是对象", "EMAIL_VAULT_UNAVAILABLE")
    return data


def all_accounts() -> dict:
    vault = load_vault()
    accounts = ((vault.get("email") or {}).get("accounts") or {})
    if not isinstance(accounts, dict):
        raise EmailError("EMAIL_CONFIG_INVALID: email.accounts 必须是对象", "EMAIL_CONFIG_INVALID")
    return accounts


def get_account(account_id: str) -> dict:
    accounts = all_accounts()
    if not account_id or account_id not in accounts:
        raise EmailError(f"EMAIL_ACCOUNT_UNKNOWN: 未配置账号 {account_id!r}（可用：{', '.join(accounts) or '无'}）", "EMAIL_ACCOUNT_UNKNOWN")
    acc = accounts[account_id]
    if not isinstance(acc, dict):
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id} 必须是对象", "EMAIL_CONFIG_INVALID")
    return acc


def account_public(account_id: str, acc: dict) -> dict:
    imap = acc.get("imap") or {}
    smtp = acc.get("smtp") or {}
    password = acc.get("password")
    return {
        "id": account_id,
        "label": acc.get("label") or account_id,
        "address": acc.get("address") or "",
        "username": acc.get("username") or acc.get("address") or "",
        "imap": {"host": imap.get("host"), "port": imap.get("port"), "tls": imap.get("tls", True), "starttls": imap.get("starttls", False)},
        "smtp": {"host": smtp.get("host"), "port": smtp.get("port"), "tls": smtp.get("tls", True), "starttls": smtp.get("starttls", False)},
        "proxy": acc.get("proxy") or None,
        "readonly": bool(acc.get("readonly", False)),
        "has_password": isinstance(password, str) and password.strip() != "",
        "credential_missing": not (isinstance(password, str) and password.strip() != ""),
        "note": acc.get("note") or "",
    }


def require_credential(account_id: str, acc: dict) -> tuple[str, str]:
    user = (acc.get("username") or acc.get("address") or "").strip()
    password = acc.get("password")
    if not user:
        raise EmailError(f"EMAIL_CREDENTIAL_MISSING: email.accounts.{account_id}.username/address 未配置", "EMAIL_CREDENTIAL_MISSING")
    if not isinstance(password, str) or not password.strip():
        raise EmailError(
            f"EMAIL_CREDENTIAL_MISSING: email.accounts.{account_id}.password 未配置（见 vault 里的 note）",
            "EMAIL_CREDENTIAL_MISSING",
        )
    return user, password.strip()


def is_readonly(acc: dict | None = None) -> bool:
    env = str(os.environ.get("EMAIL_MCP_READONLY", "")).strip().lower()
    if env in ("1", "true", "yes"):
        return True
    return bool(acc and acc.get("readonly"))


# --------------------------------------------------------------------------- proxy / sockets

def _timeout() -> float:
    raw = os.environ.get("EMAIL_TIMEOUT", "")
    try:
        value = float(raw)
        return value if value > 0 else DEFAULT_TIMEOUT
    except ValueError:
        return DEFAULT_TIMEOUT


def parse_proxy(proxy_url: str | None) -> tuple[str, int] | None:
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    if parsed.scheme not in ("http",):
        raise EmailError(f"EMAIL_PROXY_INVALID: 只支持 http:// 代理，收到 {proxy_url!r}", "EMAIL_PROXY_INVALID")
    if not parsed.hostname:
        raise EmailError(f"EMAIL_PROXY_INVALID: 代理缺少主机名：{proxy_url!r}", "EMAIL_PROXY_INVALID")
    return parsed.hostname, int(parsed.port or 80)


def _connect_via_proxy(proxy: tuple[str, int], host: str, port: int, timeout: float) -> socket.socket:
    sock = socket.create_connection(proxy, timeout=timeout)
    try:
        sock.settimeout(timeout)
        req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii")
        sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise EmailError(f"EMAIL_PROXY_ERROR: 代理在 CONNECT {host}:{port} 时断开", "EMAIL_PROXY_ERROR")
            buf += chunk
            if len(buf) > 16384:
                raise EmailError("EMAIL_PROXY_ERROR: 代理响应头过长", "EMAIL_PROXY_ERROR")
        status_line = buf.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 200 " not in status_line + " " or not status_line.startswith("HTTP/"):
            raise EmailError(f"EMAIL_PROXY_ERROR: CONNECT {host}:{port} 被拒：{status_line}", "EMAIL_PROXY_ERROR")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def _make_imap_ssl_class(proxy: tuple[str, int] | None, ctx: ssl.SSLContext):
    class _IMAP4SSL(imaplib.IMAP4_SSL):
        def __init__(self, host: str, port: int, timeout: float):
            self._proxy = proxy
            super().__init__(host, port, ssl_context=ctx, timeout=timeout)

        def _create_socket(self, timeout):  # noqa: D401
            if self._proxy is None:
                return super()._create_socket(timeout)
            sock = _connect_via_proxy(self._proxy, self.host, self.port, timeout or _timeout())
            return self.ssl_context.wrap_socket(sock, server_hostname=self.host)

    return _IMAP4SSL


def _make_imap_plain_class(proxy: tuple[str, int] | None):
    class _IMAP4(imaplib.IMAP4):
        def __init__(self, host: str, port: int, timeout: float):
            self._proxy = proxy
            super().__init__(host, port, timeout=timeout)

        def _create_socket(self, timeout):
            if self._proxy is None:
                return super()._create_socket(timeout)
            return _connect_via_proxy(self._proxy, self.host, self.port, timeout or _timeout())

    return _IMAP4


def connect_imap(account_id: str, acc: dict):
    cfg = acc.get("imap") or {}
    host = cfg.get("host")
    port = int(cfg.get("port") or 993)
    if not host:
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.imap.host 未配置", "EMAIL_CONFIG_INVALID")
    user, password = require_credential(account_id, acc)
    proxy = parse_proxy(acc.get("proxy"))
    ctx = ssl.create_default_context()
    timeout = _timeout()
    use_tls = bool(cfg.get("tls", True))
    try:
        if use_tls:
            conn = _make_imap_ssl_class(proxy, ctx)(host, port, timeout)
        else:
            conn = _make_imap_plain_class(proxy)(host, port, timeout)
            if bool(cfg.get("starttls", True)):
                conn.starttls(ssl_context=ctx)
    except EmailError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise EmailError(f"EMAIL_IMAP_CONNECT_FAILED: {host}:{port}：{exc}", "EMAIL_IMAP_CONNECT_FAILED") from exc
    try:
        typ, _ = conn.login(user, password)
        if typ != "OK":
            raise EmailError(f"EMAIL_LOGIN_FAILED: {refine_imap_error(conn)}", "EMAIL_LOGIN_FAILED")
    except EmailError:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
        raise
    except imaplib.IMAP4.error as exc:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
        raise EmailError(f"EMAIL_LOGIN_FAILED: {exc}", "EMAIL_LOGIN_FAILED") from exc
    return conn


def connect_smtp(account_id: str, acc: dict):
    cfg = acc.get("smtp") or {}
    host = cfg.get("host")
    port = int(cfg.get("port") or 465)
    if not host:
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.smtp.host 未配置", "EMAIL_CONFIG_INVALID")
    user, password = require_credential(account_id, acc)
    proxy = parse_proxy(acc.get("proxy"))
    ctx = ssl.create_default_context()
    timeout = _timeout()
    use_tls = bool(cfg.get("tls", True))

    class _SMTP(smtplib.SMTP):
        def _get_socket(self, host, port, timeout):  # noqa: D401
            if proxy is None:
                return super()._get_socket(host, port, timeout)
            return _connect_via_proxy(proxy, host, port, timeout or _timeout())

    class _SMTPSSL(smtplib.SMTP_SSL):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("context", ctx)
            super().__init__(*args, **kwargs)

        def _get_socket(self, host, port, timeout):
            if proxy is None:
                return super()._get_socket(host, port, timeout)
            sock = _connect_via_proxy(proxy, host, port, timeout or _timeout())
            return ctx.wrap_socket(sock, server_hostname=host)

    try:
        if use_tls:
            conn = _SMTPSSL(host, port, timeout=timeout)
        else:
            conn = _SMTP(host, port, timeout=timeout)
            conn.ehlo()
            if bool(cfg.get("starttls", True)):
                conn.starttls(context=ctx)
                conn.ehlo()
    except EmailError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise EmailError(f"EMAIL_SMTP_CONNECT_FAILED: {host}:{port}：{exc}", "EMAIL_SMTP_CONNECT_FAILED") from exc
    try:
        conn.login(user, password)
    except Exception as exc:  # noqa: BLE001
        try:
            conn.quit()
        except Exception:  # noqa: BLE001
            pass
        raise EmailError(f"EMAIL_LOGIN_FAILED: {exc}", "EMAIL_LOGIN_FAILED") from exc
    return conn


def refine_imap_error(conn) -> str:
    try:
        return str(conn.error)
    except Exception:  # noqa: BLE001
        return "login rejected"


# --------------------------------------------------------------------------- IMAP helpers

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


def _decode_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except Exception:  # noqa: BLE001
        return value


def _parse_fetch_header(meta: bytes, literal: bytes | None) -> dict:
    text = meta.decode("latin-1", "replace")
    flags = []
    m_flags = re.search(r"FLAGS \(([^)]*)\)", text)
    if m_flags:
        flags = [f for f in m_flags.group(1).split() if f]
    size = None
    m_size = re.search(r"RFC822\.SIZE (\d+)", text)
    if m_size:
        size = int(m_size.group(1))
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


def _search_uids(conn, criteria_list: list[str], mailbox: str) -> list[str]:
    typ, _ = conn.select(quote_mailbox(mailbox), readonly=True)
    if typ != "OK":
        raise EmailError(f"EMAIL_MAILBOX_FAILED: 无法打开邮箱 {mailbox}", "EMAIL_MAILBOX_FAILED")
    typ, data = conn.uid("SEARCH", *criteria_list)
    if typ != "OK":
        raise EmailError("EMAIL_SEARCH_FAILED: IMAP SEARCH 失败", "EMAIL_SEARCH_FAILED")
    raw = data[0] if data else b""
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.encode("ascii", "ignore")
    return [part.decode("ascii", "ignore") for part in raw.split() if part]


def _list_headers(conn, uids: list[str], limit: int) -> list[dict]:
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
        for part in data:
            if isinstance(part, tuple) and len(part) >= 2:
                meta = part[0] if isinstance(part[0], bytes) else str(part[0]).encode()
                literal = part[1] if isinstance(part[1], bytes) else str(part[1]).encode()
                break
            if isinstance(part, bytes):
                meta += part
        info = _parse_fetch_header(meta, literal)
        items.append({"uid": int(uid), **info})
    return items


def _plain_text_from_html(html: str) -> str:
    class _Text(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts: list[str] = []
            self._skip = 0

        def handle_starttag(self, tag, attrs):  # noqa: D401
            if tag in ("script", "style"):
                self._skip += 1
            elif tag in ("br", "p", "div", "li", "tr"):
                self.parts.append("\n")

        def handle_endtag(self, tag):
            if tag in ("script", "style"):
                self._skip = max(0, self._skip - 1)

        def handle_data(self, data):
            if not self._skip:
                self.parts.append(data)

    parser = _Text()
    parser.feed(html or "")
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()


def _extract_message(raw: bytes, max_chars: int, include_html: bool) -> dict:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments = []
    index = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if disp == "attachment" or (filename and disp != "inline") or (
            not ctype.startswith("text/") and filename
        ):
            attachments.append(
                {
                    "index": index,
                    "filename": filename or f"attachment-{index}",
                    "content_type": ctype,
                    "size": len(payload),
                }
            )
            index += 1
            continue
        if ctype == "text/plain":
            text_parts.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
        elif ctype == "text/html":
            html = payload.decode(part.get_content_charset() or "utf-8", "replace")
            html_parts.append(html)
            if not text_parts:
                text_parts.append(_plain_text_from_html(html))
    body = "\n\n".join(p for p in text_parts if p).strip()
    truncated = False
    if max_chars and len(body) > max_chars:
        body = body[:max_chars]
        truncated = True
    result = {
        "subject": str(msg.get("Subject") or ""),
        "from": str(msg.get("From") or ""),
        "to": str(msg.get("To") or ""),
        "cc": str(msg.get("Cc") or ""),
        "date": str(msg.get("Date") or ""),
        "message_id": str(msg.get("Message-ID") or ""),
        "in_reply_to": str(msg.get("In-Reply-To") or ""),
        "references": str(msg.get("References") or ""),
        "body": body,
        "truncated": truncated,
        "attachments": attachments,
    }
    if include_html:
        result["html"] = "\n".join(html_parts)
    return result


# --------------------------------------------------------------------------- tools

TOOL_DEFS = [
    {
        "name": "email_list_accounts",
        "kind": "read",
        "description": "列出 vault 里配置的邮箱账号（地址、服务器、是否已填密码、是否只读），不会输出密码。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "run": lambda args: {
            "accounts": [account_public(k, v) for k, v in sorted(all_accounts().items()) if isinstance(v, dict)]
        },
    },
    {
        "name": "email_list_mailboxes",
        "kind": "read",
        "description": "列出指定账号的邮箱文件夹（IMAP LIST）。",
        "inputSchema": {
            "type": "object",
            "properties": {"account": {"type": "string", "description": "账号 id（如 qq / school / gmail / outlook）"}},
            "required": ["account"],
            "additionalProperties": False,
        },
        "run": lambda args: tool_list_mailboxes(args),
    },
    {
        "name": "email_list_messages",
        "kind": "read",
        "description": "列出邮箱里最新的邮件（只取邮件头：发件人/收件人/主题/日期/大小/未读标志），不改变已读状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "mailbox": {"type": "string", "description": "文件夹，默认 INBOX"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "最多返回几封，默认 10"},
                "unread_only": {"type": "boolean", "description": "只看未读"},
            },
            "required": ["account"],
            "additionalProperties": False,
        },
        "run": lambda args: tool_list_messages(args),
    },
    {
        "name": "email_search_messages",
        "kind": "read",
        "description": "在邮箱里按关键词搜索（IMAP SEARCH TEXT，服务端全文搜索），返回符合条件的邮件头列表。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "query": {"type": "string", "description": "搜索关键词"},
                "mailbox": {"type": "string", "description": "文件夹，默认 INBOX"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "最多返回几封，默认 10"},
                "unread_only": {"type": "boolean", "description": "只看未读"},
            },
            "required": ["account", "query"],
            "additionalProperties": False,
        },
        "run": lambda args: tool_search_messages(args),
    },
    {
        "name": "email_read_message",
        "kind": "read",
        "description": "按 UID 读取一封邮件的正文（plain text，HTML 自动转文本；不标记已读），并列出附件清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "uid": {"type": "integer", "minimum": 1},
                "mailbox": {"type": "string", "description": "文件夹，默认 INBOX"},
                "max_chars": {"type": "integer", "minimum": 100, "maximum": 100000, "description": "正文最大字符数，默认 8000"},
                "include_html": {"type": "boolean", "description": "是否同时返回原始 HTML"},
            },
            "required": ["account", "uid"],
            "additionalProperties": False,
        },
        "run": lambda args: tool_read_message(args),
    },
    {
        "name": "email_get_attachment",
        "kind": "read",
        "description": "按 UID 和附件 index 读取附件内容（base64；默认上限 5MB）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "uid": {"type": "integer", "minimum": 1},
                "index": {"type": "integer", "minimum": 0},
                "mailbox": {"type": "string", "description": "文件夹，默认 INBOX"},
                "max_bytes": {"type": "integer", "minimum": 1, "maximum": 10485760},
            },
            "required": ["account", "uid", "index"],
            "additionalProperties": False,
        },
        "run": lambda args: tool_get_attachment(args),
    },
    {
        "name": "email_send",
        "kind": "write",
        "description": "以指定账号发送邮件（SMTP）。to/cc/bcc 用逗号分隔或多个地址字符串。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "to": {"type": "string", "description": "收件人，逗号分隔"},
                "subject": {"type": "string"},
                "body": {"type": "string", "description": "正文（纯文本）"},
                "html": {"type": "string", "description": "可选 HTML 正文"},
                "cc": {"type": "string"},
                "bcc": {"type": "string"},
                "in_reply_to": {"type": "string"},
                "references": {"type": "string"},
            },
            "required": ["account", "to", "subject", "body"],
            "additionalProperties": False,
        },
        "run": lambda args: tool_send(args),
    },
    {
        "name": "email_mark_read",
        "kind": "write",
        "description": "按 UID 标记邮件已读/未读（IMAP STORE \\Seen）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string"},
                "uid": {"type": "integer", "minimum": 1},
                "mailbox": {"type": "string", "description": "文件夹，默认 INBOX"},
                "read": {"type": "boolean", "description": "true 标记已读，false 标记未读，默认 true"},
            },
            "required": ["account", "uid"],
            "additionalProperties": False,
        },
        "run": lambda args: tool_mark_read(args),
    },
]

TOOLS_BY_NAME = {t["name"]: t for t in TOOL_DEFS}


def _int_arg(args: dict, name: str, default=None, minimum=None, maximum=None) -> int:
    value = args.get(name, default)
    if value is None:
        raise EmailError(f"INVALID_ARGUMENT: 缺少参数 {name}", "INVALID_ARGUMENT")
    try:
        ivalue = int(value)
    except (TypeError, ValueError):
        raise EmailError(f"INVALID_ARGUMENT: {name} 必须是整数", "INVALID_ARGUMENT")
    if minimum is not None and ivalue < minimum:
        raise EmailError(f"INVALID_ARGUMENT: {name} 不能小于 {minimum}", "INVALID_ARGUMENT")
    if maximum is not None and ivalue > maximum:
        raise EmailError(f"INVALID_ARGUMENT: {name} 不能大于 {maximum}", "INVALID_ARGUMENT")
    return ivalue


def _mailbox_arg(args: dict) -> str:
    return str(args.get("mailbox") or "INBOX")


def tool_list_mailboxes(args: dict) -> dict:
    account_id = str(args.get("account") or "")
    acc = get_account(account_id)
    conn = connect_imap(account_id, acc)
    try:
        typ, data = conn.list()
        if typ != "OK":
            raise EmailError("EMAIL_LIST_FAILED: IMAP LIST 失败", "EMAIL_LIST_FAILED")
        mailboxes = []
        for line in data or []:
            if line is None:
                continue
            parsed = parse_list_line(line)
            if parsed:
                mailboxes.append(parsed)
        return {"account": account_id, "count": len(mailboxes), "mailboxes": mailboxes}
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


def _list_common(args: dict, criteria: list[str]) -> dict:
    account_id = str(args.get("account") or "")
    acc = get_account(account_id)
    mailbox = _mailbox_arg(args)
    limit = _int_arg(args, "limit", 10, 1, 100)
    conn = connect_imap(account_id, acc)
    try:
        uids = _search_uids(conn, criteria, mailbox)
        items = _list_headers(conn, uids, limit)
        return {"account": account_id, "mailbox": mailbox, "total": len(uids), "messages": items}
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


def tool_list_messages(args: dict) -> dict:
    criteria = ["UNSEEN"] if args.get("unread_only") else ["ALL"]
    return _list_common(args, criteria)


def tool_search_messages(args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        raise EmailError("INVALID_ARGUMENT: query 不能为空", "INVALID_ARGUMENT")
    escaped = query.replace("\\", "\\\\").replace('"', '\\"')
    criteria = ["CHARSET", "UTF-8", f'TEXT "{escaped}"']
    if args.get("unread_only"):
        criteria.append("UNSEEN")
    return _list_common(args, criteria)


def _fetch_raw(conn, uid: int, mailbox: str) -> bytes:
    typ, _ = conn.select(quote_mailbox(mailbox), readonly=True)
    if typ != "OK":
        raise EmailError(f"EMAIL_MAILBOX_FAILED: 无法打开邮箱 {mailbox}", "EMAIL_MAILBOX_FAILED")
    typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK" or not data:
        raise EmailError(f"EMAIL_MESSAGE_NOT_FOUND: 未找到 UID {uid}", "EMAIL_MESSAGE_NOT_FOUND")
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2:
            raw = part[1]
            return raw if isinstance(raw, bytes) else str(raw).encode("utf-8", "replace")
    raise EmailError(f"EMAIL_MESSAGE_NOT_FOUND: UID {uid} 没有内容", "EMAIL_MESSAGE_NOT_FOUND")


def tool_read_message(args: dict) -> dict:
    account_id = str(args.get("account") or "")
    acc = get_account(account_id)
    uid = _int_arg(args, "uid", minimum=1)
    mailbox = _mailbox_arg(args)
    max_chars = _int_arg(args, "max_chars", 8000, 100, 100000)
    conn = connect_imap(account_id, acc)
    try:
        raw = _fetch_raw(conn, uid, mailbox)
        parsed = _extract_message(raw, max_chars, bool(args.get("include_html")))
        return {"account": account_id, "mailbox": mailbox, "uid": uid, **parsed}
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


def tool_get_attachment(args: dict) -> dict:
    account_id = str(args.get("account") or "")
    acc = get_account(account_id)
    uid = _int_arg(args, "uid", minimum=1)
    index = _int_arg(args, "index", minimum=0)
    mailbox = _mailbox_arg(args)
    max_bytes = _int_arg(args, "max_bytes", 5 * 1024 * 1024, 1, 10 * 1024 * 1024)
    conn = connect_imap(account_id, acc)
    try:
        raw = _fetch_raw(conn, uid, mailbox)
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        attachments = []
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            disp = (part.get_content_disposition() or "").lower()
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if disp == "attachment" or (filename and disp != "inline") or (not ctype.startswith("text/") and filename):
                attachments.append((filename or f"attachment-{len(attachments)}", ctype, payload))
        if index >= len(attachments):
            raise EmailError(f"EMAIL_ATTACHMENT_NOT_FOUND: index {index} 超出范围（共 {len(attachments)} 个附件）", "EMAIL_ATTACHMENT_NOT_FOUND")
        filename, ctype, payload = attachments[index]
        if len(payload) > max_bytes:
            raise EmailError(f"EMAIL_ATTACHMENT_TOO_LARGE: 附件 {len(payload)} 字节超过上限 {max_bytes}", "EMAIL_ATTACHMENT_TOO_LARGE")
        return {
            "account": account_id,
            "uid": uid,
            "index": index,
            "filename": filename,
            "content_type": ctype,
            "size": len(payload),
            "encoding": "base64",
            "content_base64": base64.b64encode(payload).decode("ascii"),
        }
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


def _split_addresses(value: str | list[str] | None) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [v.strip() for v in str(value).split(",") if v.strip()]


def tool_send(args: dict) -> dict:
    account_id = str(args.get("account") or "")
    acc = get_account(account_id)
    if is_readonly(acc):
        raise EmailError(f"EMAIL_READONLY: 账号 {account_id} 或全局已开启只读", "EMAIL_READONLY")
    to = _split_addresses(args.get("to"))
    if not to:
        raise EmailError("INVALID_ARGUMENT: to 不能为空", "INVALID_ARGUMENT")
    subject = str(args.get("subject") or "")
    body = str(args.get("body") or "")
    html = args.get("html")
    address = (acc.get("address") or "").strip()
    if not address:
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.address 未配置", "EMAIL_CONFIG_INVALID")

    msg = EmailMessage()
    msg["From"] = address
    msg["To"] = ", ".join(to)
    cc = _split_addresses(args.get("cc"))
    if cc:
        msg["Cc"] = ", ".join(cc)
    bcc = _split_addresses(args.get("bcc"))
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=address.split("@")[-1])
    if args.get("in_reply_to"):
        msg["In-Reply-To"] = str(args["in_reply_to"])
    if args.get("references"):
        msg["References"] = str(args["references"])
    msg.set_content(body)
    if html:
        msg.add_alternative(str(html), subtype="html")

    conn = connect_smtp(account_id, acc)
    try:
        refused = conn.send_message(msg, from_addr=address, to_addrs=to + cc + bcc)
        return {
            "ok": True,
            "account": account_id,
            "from": address,
            "to": to,
            "cc": cc,
            "bcc_count": len(bcc),
            "subject": subject,
            "message_id": msg["Message-ID"],
            "refused": {str(k): str(v) for k, v in (refused or {}).items()},
        }
    except Exception as exc:  # noqa: BLE001
        raise EmailError(f"EMAIL_SEND_FAILED: {exc}", "EMAIL_SEND_FAILED") from exc
    finally:
        try:
            conn.quit()
        except Exception:  # noqa: BLE001
            pass


def tool_mark_read(args: dict) -> dict:
    account_id = str(args.get("account") or "")
    acc = get_account(account_id)
    if is_readonly(acc):
        raise EmailError(f"EMAIL_READONLY: 账号 {account_id} 或全局已开启只读", "EMAIL_READONLY")
    uid = _int_arg(args, "uid", minimum=1)
    mailbox = _mailbox_arg(args)
    read = bool(args.get("read", True))
    store_flag = "+FLAGS" if read else "-FLAGS"
    conn = connect_imap(account_id, acc)
    try:
        typ, _ = conn.select(quote_mailbox(mailbox), readonly=False)
        if typ != "OK":
            raise EmailError(f"EMAIL_MAILBOX_FAILED: 无法打开邮箱 {mailbox}", "EMAIL_MAILBOX_FAILED")
        typ, _ = conn.uid("STORE", str(uid), store_flag, "(\\Seen)")
        if typ != "OK":
            raise EmailError(f"EMAIL_MARK_FAILED: UID {uid} 更新失败", "EMAIL_MARK_FAILED")
        return {"ok": True, "account": account_id, "mailbox": mailbox, "uid": uid, "read": read}
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


def list_tools() -> list[dict]:
    readonly_env = is_readonly()
    out = []
    for tool in TOOL_DEFS:
        if readonly_env and tool["kind"] == "write":
            continue
        out.append({"name": tool["name"], "description": tool["description"], "inputSchema": tool["inputSchema"]})
    return out


def call_tool(name: str, args: dict) -> dict:
    tool = TOOLS_BY_NAME.get(name)
    if not tool:
        raise EmailError(f"UNKNOWN_TOOL: {name}", "UNKNOWN_TOOL")
    if tool["kind"] == "write" and is_readonly():
        raise EmailError("EMAIL_READONLY: 当前 EMAIL_MCP_READONLY 已开启，拒绝写工具", "EMAIL_READONLY")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise EmailError("INVALID_ARGUMENT: arguments 必须是对象", "INVALID_ARGUMENT")
    required = tool["inputSchema"].get("required") or []
    for key in required:
        if args.get(key) is None:
            raise EmailError(f"INVALID_ARGUMENT: 缺少必填参数 {key}", "INVALID_ARGUMENT")
    return tool["run"](args)


# --------------------------------------------------------------------------- JSON-RPC stdio

def write_message(obj: dict) -> None:
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.buffer.write(data.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def handle_request(message: dict) -> dict | None:
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    if method == "notifications/initialized" or (isinstance(method, str) and method.startswith("notifications/")):
        return None
    if method == "initialize":
        proto = params.get("protocolVersion") or "2025-06-18"
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": list_tools()}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            value = call_tool(name, args)
            text = json.dumps(value, ensure_ascii=False, indent=2)
            result = {"content": [{"type": "text", "text": text}]}
            if isinstance(value, dict):
                result["structuredContent"] = value
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}
        except EmailError as exc:
            payload = {"ok": False, "error": str(exc), "code": exc.code}
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": True,
                },
            }
        except Exception as exc:  # noqa: BLE001
            payload = {"ok": False, "error": str(exc), "code": "EMAIL_INTERNAL_ERROR"}
            sys.stderr.write(traceback.format_exc())
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": True,
                },
            }
    if msg_id is None:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            write_message({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
            continue
        try:
            reply = handle_request(message)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(traceback.format_exc())
            if message.get("id") is not None:
                reply = {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32603, "message": str(exc)}}
            else:
                reply = None
        if reply is not None:
            write_message(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
