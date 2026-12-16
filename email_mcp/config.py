"""集中配置与环境变量校验；非法回退/越界值在启动或调用时明确拒绝。"""
from __future__ import annotations

import os
from dataclasses import dataclass

from .security import EmailError

SERVER_NAME = "email-mcp"
SERVER_VERSION = "1.0.0"
DEFAULT_VAULT_PATH = "C:/my/key/vault.json"
DEFAULT_TIMEOUT = 20.0


@dataclass(frozen=True)
class Config:
    vault_path: str
    timeout: float
    max_inflight: int
    max_message_bytes: int
    max_mime_parts: int
    max_mime_depth: int
    max_body_chars: int
    max_html_chars: int
    max_attachment_bytes: int
    max_attachment_return_bytes: int
    max_attachment_count: int
    max_mcp_response_bytes: int
    max_search_uids: int
    max_search_bytes: int
    max_header_bytes: int
    max_recipients: int
    max_subject_chars: int
    max_header_chars: int
    max_query_chars: int
    max_mailbox_chars: int
    max_address_chars: int
    max_send_body_chars: int
    max_send_html_chars: int


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    text = str(raw).strip()
    if not text.isdigit() or str(int(text)) != text:
        raise EmailError(f"EMAIL_CONFIG_INVALID: {name} 必须是正整数", "EMAIL_CONFIG_INVALID")
    value = int(text)
    if value < minimum or value > maximum:
        raise EmailError(f"EMAIL_CONFIG_INVALID: {name} 超出范围 {minimum}-{maximum}", "EMAIL_CONFIG_INVALID")
    return value


def _env_timeout() -> float:
    raw = os.environ.get("EMAIL_TIMEOUT", "")
    if str(raw).strip() == "":
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        raise EmailError("EMAIL_CONFIG_INVALID: EMAIL_TIMEOUT 必须是正数", "EMAIL_CONFIG_INVALID") from None
    if value <= 0 or value != value or value > 600:
        raise EmailError("EMAIL_CONFIG_INVALID: EMAIL_TIMEOUT 必须是 0-600 之间的正数", "EMAIL_CONFIG_INVALID")
    return value


def load_config() -> Config:
    return Config(
        vault_path=os.environ.get("EMAIL_VAULT_PATH") or DEFAULT_VAULT_PATH,
        timeout=_env_timeout(),
        max_inflight=_env_int("EMAIL_MCP_MAX_INFLIGHT", 4, 1, 32),
        max_message_bytes=_env_int("EMAIL_MAX_MESSAGE_BYTES", 20 * 1024 * 1024, 128, 100 * 1024 * 1024),
        max_mime_parts=_env_int("EMAIL_MAX_MIME_PARTS", 200, 2, 5000),
        max_mime_depth=_env_int("EMAIL_MAX_MIME_DEPTH", 16, 1, 64),
        max_body_chars=_env_int("EMAIL_MAX_BODY_CHARS", 200000, 10, 2 * 1024 * 1024),
        max_html_chars=_env_int("EMAIL_MAX_HTML_CHARS", 200000, 10, 2 * 1024 * 1024),
        max_attachment_bytes=_env_int("EMAIL_MAX_ATTACHMENT_BYTES", 10 * 1024 * 1024, 16, 50 * 1024 * 1024),
        max_attachment_return_bytes=_env_int(
            "EMAIL_MAX_ATTACHMENT_RETURN_BYTES", 16 * 1024 * 1024, 64, 64 * 1024 * 1024
        ),
        max_attachment_count=_env_int("EMAIL_MAX_ATTACHMENT_COUNT", 50, 1, 1000),
        max_mcp_response_bytes=_env_int("EMAIL_MAX_MCP_RESPONSE_BYTES", 24 * 1024 * 1024, 128, 128 * 1024 * 1024),
        max_search_uids=_env_int("EMAIL_MAX_SEARCH_UIDS", 5000, 1, 100000),
        max_search_bytes=_env_int("EMAIL_MAX_SEARCH_BYTES", 1024 * 1024, 64, 64 * 1024 * 1024),
        max_header_bytes=_env_int("EMAIL_MAX_HEADER_BYTES", 256 * 1024, 128, 16 * 1024 * 1024),
        max_recipients=_env_int("EMAIL_MAX_RECIPIENTS", 50, 1, 200),
        max_subject_chars=500,
        max_header_chars=2000,
        max_query_chars=500,
        max_mailbox_chars=255,
        max_address_chars=320,
        max_send_body_chars=500000,
        max_send_html_chars=500000,
    )
