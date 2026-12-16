#!/usr/bin/env python3
"""email-mcp v1.0：多账号邮箱 MCP Server（stdio，MCP 2026-07-28 + 旧版握手双兼容）。

实现拆分在 email_mcp 包；本文件保留启动入口与兼容导出。
凭据只从 vault.json 读取（EMAIL_VAULT_PATH），日志/错误/工具输出统一脱敏。
写操作默认关闭，需管理员显式设置 EMAIL_MCP_ENABLE_WRITE=1。
"""
from __future__ import annotations

import sys

from email_mcp import __version__
from email_mcp.config import (
    DEFAULT_TIMEOUT,
    DEFAULT_VAULT_PATH,
    SERVER_NAME,
    SERVER_VERSION,
    load_config,
)
from email_mcp.imap_client import (
    _connect_via_proxy,
    _decode_header,
    _list_headers,
    _parse_fetch_header,
    _search_uids,
    decode_imap_utf7,
    fetch_raw,
    list_headers,
    parse_fetch_header,
    parse_list_line,
    quote_mailbox,
    refine_imap_error,
    search_uids,
    connect_imap as _imap_connect,
)
from email_mcp import imap_client, mime_parser, protocol, security, smtp_client, tools, vault as vault_mod
from email_mcp.mime_parser import (
    _plain_text_from_html,
    extract_message,
    get_attachment,
    plain_text_from_html,
)
from email_mcp.protocol import (
    DEFAULT_INSTRUCTIONS as INSTRUCTIONS,
    LEGACY_PROTOCOL_VERSIONS,
    MODERN_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpStdioServer,
    handle_request as _protocol_handle_request,
    write_message as _protocol_write_message,
)
from email_mcp.security import (
    CancellationToken,
    EmailError,
    parse_proxy,
    validate_no_crlf,
)
from email_mcp.smtp_client import connect_smtp as _smtp_connect
from email_mcp.tools import call_tool as _tools_call_tool, list_tools as _tools_list_tools
from email_mcp.tools.schemas import TOOL_SPECS, tool_specs
from email_mcp.tools.validation import int_arg
from email_mcp.vault import (
    account_public,
    all_accounts,
    get_account,
    is_readonly,
    load_vault,
    require_credential,
    require_write_allowed,
    vault_path,
    write_enabled,
)

__all__ = [
    "SERVER_NAME",
    "SERVER_VERSION",
    "DEFAULT_VAULT_PATH",
    "DEFAULT_TIMEOUT",
    "MODERN_PROTOCOL_VERSION",
    "LEGACY_PROTOCOL_VERSIONS",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "EmailError",
    "TOOL_DEFS",
    "TOOLS_BY_NAME",
    "list_tools",
    "call_tool",
    "handle_request",
    "write_message",
    "main",
]


def _timeout() -> float:
    return load_config().timeout


def connect_imap(account_id: str, acc: dict, cancel_token=None):
    return _imap_connect(account_id, acc, cancel_token=cancel_token)


def connect_smtp(account_id: str, acc: dict, cancel_token=None):
    return _smtp_connect(account_id, acc, cancel_token=cancel_token)


def _int_arg(args: dict, name: str, default=None, minimum=None, maximum=None) -> int:
    return int_arg(args, name, default, minimum, maximum)


def _split_addresses(value):
    if value is None:
        return []
    config = load_config()
    return security.parse_recipient_list(
        value, "addresses", max_recipients=config.max_recipients, max_address_chars=config.max_address_chars
    )


def _fetch_raw(conn, uid: int, mailbox: str):
    return fetch_raw(conn, uid, mailbox, load_config().max_message_bytes)


def _extract_message(raw: bytes, max_chars: int, include_html: bool) -> dict:
    return extract_message(raw, load_config(), max_chars, include_html)


def call_tool(name: str, args: dict, *, cancel_token=None, config=None) -> dict:
    return _tools_call_tool(
        name,
        args,
        config=config,
        cancel_token=cancel_token,
        connect_imap=connect_imap,
        connect_smtp=connect_smtp,
    )


def list_tools() -> list[dict]:
    return _tools_list_tools()


def tool_list_accounts(args: dict, **kwargs) -> dict:
    return call_tool("email_list_accounts", args, **kwargs)


def tool_list_mailboxes(args: dict, **kwargs) -> dict:
    return call_tool("email_list_mailboxes", args, **kwargs)


def tool_list_messages(args: dict, **kwargs) -> dict:
    return call_tool("email_list_messages", args, **kwargs)


def tool_search_messages(args: dict, **kwargs) -> dict:
    return call_tool("email_search_messages", args, **kwargs)


def tool_read_message(args: dict, **kwargs) -> dict:
    return call_tool("email_read_message", args, **kwargs)


def tool_get_attachment(args: dict, **kwargs) -> dict:
    return call_tool("email_get_attachment", args, **kwargs)


def tool_send(args: dict, **kwargs) -> dict:
    return call_tool("email_send", args, **kwargs)


def tool_mark_read(args: dict, **kwargs) -> dict:
    return call_tool("email_mark_read", args, **kwargs)


def _run_named(name: str):
    def runner(args: dict):
        return call_tool(name, args)

    return runner


TOOL_DEFS = []
for _spec in tool_specs():
    TOOL_DEFS.append(
        {
            "name": _spec["name"],
            "kind": _spec["kind"],
            "description": _spec["description"],
            "inputSchema": _spec["inputSchema"],
            "annotations": _spec["annotations"],
            "run": _run_named(_spec["name"]),
        }
    )
TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOL_DEFS}


def write_message(obj: dict) -> None:
    _protocol_write_message(obj)


def handle_request(message: dict):
    return _protocol_handle_request(
        message,
        call_tool=call_tool,
        list_tools=list_tools,
        server_name=SERVER_NAME,
        server_version=SERVER_VERSION,
        instructions=INSTRUCTIONS,
    )


def _log_stderr(message: str) -> None:
    try:
        sys.stderr.write(f"[email-mcp] {security.sanitize_text(message, 800)}\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    try:
        config = load_config()
    except EmailError as exc:
        _log_stderr(f"配置错误：{exc}")
        return 2
    server = McpStdioServer(
        call_tool=call_tool,
        list_tools=list_tools,
        max_inflight=config.max_inflight,
        max_response_bytes=config.max_mcp_response_bytes,
        server_name=SERVER_NAME,
        server_version=SERVER_VERSION,
        instructions=INSTRUCTIONS,
        logger=_log_stderr,
    )
    try:
        return server.serve()
    except BrokenPipeError:
        return 0
    except Exception as exc:  # noqa: BLE001
        _log_stderr(f"运行失败：{security.sanitize_text(exc, 300)}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
