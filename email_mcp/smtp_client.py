"""SMTP 连接：强制隐式 TLS 或 STARTTLS，禁止明文认证。"""
from __future__ import annotations

import smtplib
import socket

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
        from .imap_client import _connect_via_proxy

        return _connect_via_proxy(proxy, host, port, timeout, cancel_token=cancel_token)
    sock = socket.create_connection((host, port), timeout=timeout)
    if cancel_token is not None:
        cancel_token.register_closer(lambda: security.close_socket_quietly(sock))
    return sock


def connect_smtp(account_id: str, acc: dict, cancel_token=None):
    cfg = acc.get("smtp") if isinstance(acc.get("smtp"), dict) else {}
    host = cfg.get("host")
    if not host:
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.smtp.host 未配置", "EMAIL_CONFIG_INVALID")
    try:
        port = int(cfg.get("port") or 465)
    except (TypeError, ValueError):
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.smtp.port 非法", "EMAIL_CONFIG_INVALID") from None
    if port < 1 or port > 65535:
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.smtp.port 非法", "EMAIL_CONFIG_INVALID")

    user, password = require_credential(account_id, acc)
    mode = security.resolve_tls_mode(cfg, "smtp", account_id)
    proxy = parse_proxy(acc.get("proxy"))
    ctx = security.create_tls_context()
    timeout = _timeout()
    if cancel_token is not None:
        cancel_token.check()
    conn = None
    try:
        class _SMTP(smtplib.SMTP):
            def _get_socket(self, host, port, timeout):  # noqa: D401
                return _open_socket(host, port, timeout or _timeout(), proxy, cancel_token)

        class _SMTPSSL(smtplib.SMTP_SSL):
            def __init__(self, *args, **kwargs):
                kwargs.setdefault("context", ctx)
                super().__init__(*args, **kwargs)

            def _get_socket(self, host, port, timeout):
                sock = _open_socket(host, port, timeout or _timeout(), proxy, cancel_token)
                try:
                    wrapped = self.context.wrap_socket(sock, server_hostname=host)
                except Exception:
                    security.close_socket_quietly(sock)
                    if cancel_token is not None and cancel_token.cancelled:
                        raise EmailError("EMAIL_CANCELLED: 请求已取消", "EMAIL_CANCELLED") from None
                    raise
                if cancel_token is not None:
                    cancel_token.register_closer(lambda: security.close_socket_quietly(wrapped))
                return wrapped

        if mode == "ssl":
            conn = _SMTPSSL(host, port, timeout=timeout)
        else:
            conn = _SMTP(host, port, timeout=timeout)
            conn.ehlo()
            if not conn.has_extn("starttls"):
                raise EmailError(f"EMAIL_TLS_FAILED: SMTP 服务器 {host}:{port} 不支持 STARTTLS", "EMAIL_TLS_FAILED")
            conn.starttls(context=ctx)
            conn.ehlo()
        if cancel_token is not None:
            cancel_token.check()
        conn.login(user, password)
        return conn
    except EmailError:
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        raise
    except smtplib.SMTPAuthenticationError as exc:
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        raise EmailError(f"EMAIL_LOGIN_FAILED: {sanitize_text(exc, 300)}", "EMAIL_LOGIN_FAILED") from None
    except Exception as exc:  # noqa: BLE001
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        if cancel_token is not None and cancel_token.cancelled:
            raise EmailError("EMAIL_CANCELLED: 请求已取消", "EMAIL_CANCELLED") from None
        safe = sanitize_text(exc, 300)
        low = safe.lower()
        if any(k in low for k in ("ssl", "tls", "certificate", "starttls", "wrong version")):
            raise EmailError(f"EMAIL_TLS_FAILED: SMTP TLS 连接失败：{safe}", "EMAIL_TLS_FAILED") from None
        if any(k in low for k in ("authentication", "auth", "login")):
            raise EmailError(f"EMAIL_LOGIN_FAILED: {safe}", "EMAIL_LOGIN_FAILED") from None
        raise EmailError(f"EMAIL_SMTP_CONNECT_FAILED: 无法连接 SMTP {host}:{port}：{safe}", "EMAIL_SMTP_CONNECT_FAILED") from None
