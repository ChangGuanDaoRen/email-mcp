"""统一安全基础：错误脱敏、代理解析、TLS 上下文、取消令牌、地址校验。"""
from __future__ import annotations

import re
import socket
import ssl
import threading
from email.utils import getaddresses
from urllib.parse import urlparse

SAFE_INTEGER_MAX = 9007199254740991
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_URL_CRED_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")
_KV_SECRET_RE = re.compile(r"(?i)\b(password|passwd|pwd|token|secret|authorization|proxy-authorization)\s*[:=]\s*\S+")
_CN_KV_SECRET_RE = re.compile(r"(密码|授权码|口令)\s*[:=：]\s*[!-~]+")
_APP_PASSWORD_RE = re.compile(r"(?<![A-Za-z0-9])[a-z]{4}(?:[ -]?[a-z]{4}){3}(?![A-Za-z0-9])")

_secrets_lock = threading.Lock()
_known_secrets: set[str] = set()


def register_secret(value: object) -> None:
    """登记动态秘密值（vault 密码等），确保任何输出文本都会脱敏。"""
    if not isinstance(value, str):
        return
    text = value.strip()
    if len(text) < 4:
        return
    with _secrets_lock:
        _known_secrets.add(text)


def _secret_list() -> list[str]:
    with _secrets_lock:
        return sorted(_known_secrets, key=len, reverse=True)


def sanitize_text(value: object, max_length: int = 1200) -> str:
    """统一脱敏：移除已登记秘密、URL 用户信息和常见 key=value 秘密。"""
    text = str(value if value is not None else "")
    for secret in _secret_list():
        if secret and secret in text:
            text = text.replace(secret, "***")
    text = _APP_PASSWORD_RE.sub("***", text)
    text = _URL_CRED_RE.sub(r"\1***@", text)
    text = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=***", text)
    text = _CN_KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=***", text)
    if len(text) > max_length:
        text = text[:max_length] + "…"
    return text


def sanitize_value(value: object) -> object:
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        return {sanitize_text(k, 200): sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_value(v) for v in value]
    return value


class EmailError(Exception):
    """可安全返回给调用方的业务错误；消息在构造时统一脱敏。"""

    def __init__(self, message: str, code: str = "EMAIL_ERROR", details: dict | None = None):
        self.code = str(code or "EMAIL_ERROR")
        self.details = sanitize_value(details) if isinstance(details, dict) else None
        super().__init__(sanitize_text(message))

    def to_payload(self) -> dict:
        payload = {"ok": False, "error": str(self), "code": self.code}
        if self.details:
            payload.update(self.details)
        return payload


class CancellationToken:
    """线程安全取消令牌；取消时关闭可中止的本地 socket/连接。"""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._closers: list[object] = []

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            closers = list(self._closers)
            self._closers.clear()
        for closer in closers:
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass

    def check(self) -> None:
        if self._event.is_set():
            raise EmailError("EMAIL_CANCELLED: 请求已取消", "EMAIL_CANCELLED")

    def register_closer(self, closer) -> None:
        with self._lock:
            if self._event.is_set():
                run_now = True
            else:
                self._closers.append(closer)
                run_now = False
        if run_now:
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass

    def clear_closers(self) -> None:
        """用于不可安全中断的发送阶段：不再自动关闭已建立的连接。"""
        with self._lock:
            self._closers.clear()


def close_socket_quietly(sock) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:  # noqa: BLE001
        pass
    try:
        sock.close()
    except Exception:  # noqa: BLE001
        pass


def parse_proxy(proxy_url: str | None) -> tuple[str, int] | None:
    """解析只支持无认证的 http:// 代理；错误消息绝不包含原始代理 URL。"""
    if proxy_url is None or str(proxy_url).strip() == "":
        return None
    text = str(proxy_url).strip()
    try:
        parsed = urlparse(text)
        username = parsed.username
        password = parsed.password
        hostname = parsed.hostname
        port = parsed.port or 80
    except ValueError:
        raise EmailError("EMAIL_PROXY_INVALID: 代理配置格式非法", "EMAIL_PROXY_INVALID") from None
    if parsed.scheme != "http":
        raise EmailError("EMAIL_PROXY_INVALID: 只支持 http:// 协议代理", "EMAIL_PROXY_INVALID")
    if username is not None or password is not None or "@" in parsed.netloc:
        raise EmailError("EMAIL_PROXY_INVALID: 代理 URL 不允许包含用户名或密码", "EMAIL_PROXY_INVALID")
    if not hostname:
        raise EmailError("EMAIL_PROXY_INVALID: 代理配置缺少主机名", "EMAIL_PROXY_INVALID")
    if not isinstance(port, int) or port < 1 or port > 65535:
        raise EmailError("EMAIL_PROXY_INVALID: 代理端口非法", "EMAIL_PROXY_INVALID")
    return hostname, port


def create_tls_context() -> ssl.SSLContext:
    """强制证书校验、主机名校验与最低 TLS 1.2。"""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def resolve_tls_mode(cfg: dict, section: str, account_id: str) -> str:
    """返回 ssl 或 starttls；拒绝 tls/starttls 同时关闭。"""
    if not isinstance(cfg, dict):
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.{section} 必须是对象", "EMAIL_CONFIG_INVALID")
    tls = cfg.get("tls", True)
    starttls = cfg.get("starttls", False)
    if not isinstance(tls, bool) or not isinstance(starttls, bool):
        raise EmailError(
            f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.{section}.tls/starttls 必须是布尔值",
            "EMAIL_CONFIG_INVALID",
        )
    if tls:
        return "ssl"
    if starttls:
        return "starttls"
    raise EmailError(
        f"EMAIL_TLS_REQUIRED: email.accounts.{account_id}.{section} 必须启用 tls 或 starttls，拒绝明文认证",
        "EMAIL_TLS_REQUIRED",
    )


def validate_no_crlf(value: str, field: str) -> str:
    if "\r" in value or "\n" in value or "\x00" in value:
        raise EmailError(f"INVALID_ARGUMENT: {field} 不允许包含 CR/LF 或 NUL", "INVALID_ARGUMENT")
    return value


def parse_recipient_list(value: object, field: str, *, max_recipients: int, max_address_chars: int) -> list[str]:
    """解析邮箱地址：字符串按 RFC 邮箱列表解析（保留逗号分隔兼容），数组每项必须是单个地址。"""
    if isinstance(value, str):
        if len(value) > max_recipients * (max_address_chars + 4) + 1024:
            raise EmailError(f"INVALID_ARGUMENT: {field} 过长", "INVALID_ARGUMENT")
        validate_no_crlf(value, field)
        pairs = getaddresses([value])
        if not value.strip():
            return []
        if any(not addr for _, addr in pairs):
            raise EmailError(f"INVALID_ARGUMENT: {field} 包含无法解析的邮箱地址", "INVALID_ARGUMENT")
    elif isinstance(value, list):
        if len(value) > max_recipients:
            raise EmailError(f"INVALID_ARGUMENT: {field} 收件人数量超过上限 {max_recipients}", "INVALID_ARGUMENT")
        pairs = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise EmailError(f"INVALID_ARGUMENT: {field} 数组项必须是非空字符串", "INVALID_ARGUMENT")
            validate_no_crlf(item, field)
            parsed = getaddresses([item])
            if len(parsed) != 1 or not parsed[0][1]:
                raise EmailError(f"INVALID_ARGUMENT: {field} 数组每项必须是单个合法邮箱地址", "INVALID_ARGUMENT")
            pairs.append(parsed[0])
    else:
        raise EmailError(f"INVALID_ARGUMENT: {field} 必须是字符串或字符串数组", "INVALID_ARGUMENT")

    result: list[str] = []
    seen: set[str] = set()
    for _, addr in pairs:
        address = addr.strip()
        if len(address) > max_address_chars:
            raise EmailError(f"INVALID_ARGUMENT: {field} 地址超过长度上限", "INVALID_ARGUMENT")
        if not _EMAIL_RE.fullmatch(address):
            raise EmailError(f"INVALID_ARGUMENT: {field} 包含非法邮箱地址", "INVALID_ARGUMENT")
        key = address.lower()
        if key in seen:
            raise EmailError(f"INVALID_ARGUMENT: {field} 包含重复收件人", "INVALID_ARGUMENT")
        seen.add(key)
        result.append(address)
    if len(result) > max_recipients:
        raise EmailError(f"INVALID_ARGUMENT: {field} 收件人数量超过上限 {max_recipients}", "INVALID_ARGUMENT")
    return result
