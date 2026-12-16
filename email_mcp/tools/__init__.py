"""工具注册、列表过滤与统一执行入口。"""
from __future__ import annotations

from ..config import load_config
from ..security import EmailError, sanitize_text
from ..vault import is_readonly, require_write_allowed, write_enabled
from .accounts import tool_list_accounts
from .messages import (
    tool_get_attachment,
    tool_list_mailboxes,
    tool_list_messages,
    tool_mark_read,
    tool_read_message,
    tool_search_messages,
)
from .schemas import TOOL_SPECS, tool_specs
from .send import tool_send


def list_tools() -> list[dict]:
    out = []
    for spec in tool_specs():
        if spec["kind"] == "write" and (is_readonly() or not write_enabled()):
            continue
        out.append(
            {
                "name": spec["name"],
                "description": spec["description"],
                "inputSchema": spec["inputSchema"],
                "annotations": spec["annotations"],
            }
        )
    return out


def call_tool(
    name: str,
    args: dict,
    *,
    config=None,
    cancel_token=None,
    connect_imap=None,
    connect_smtp=None,
) -> dict:
    if not isinstance(name, str) or not name:
        raise EmailError("UNKNOWN_TOOL: 工具名必须是非空字符串", "UNKNOWN_TOOL")
    spec = TOOL_SPECS.get(name)
    if spec is None:
        raise EmailError(f"UNKNOWN_TOOL: {sanitize_text(name, 100)}", "UNKNOWN_TOOL")
    if not isinstance(args, dict):
        raise EmailError("INVALID_ARGUMENT: arguments 必须是对象", "INVALID_ARGUMENT")
    if spec["kind"] == "write" and is_readonly():
        raise EmailError("EMAIL_READONLY: 当前 EMAIL_MCP_READONLY 已开启，拒绝写操作", "EMAIL_READONLY")
    cfg = config or load_config()
    if name == "email_list_accounts":
        return tool_list_accounts(args, config=cfg)
    if name == "email_list_mailboxes":
        return tool_list_mailboxes(
            args, config=cfg, cancel_token=cancel_token, connect_imap=connect_imap
        )
    if name == "email_list_messages":
        return tool_list_messages(
            args, config=cfg, cancel_token=cancel_token, connect_imap=connect_imap
        )
    if name == "email_search_messages":
        return tool_search_messages(
            args, config=cfg, cancel_token=cancel_token, connect_imap=connect_imap
        )
    if name == "email_read_message":
        return tool_read_message(
            args, config=cfg, cancel_token=cancel_token, connect_imap=connect_imap
        )
    if name == "email_get_attachment":
        return tool_get_attachment(
            args, config=cfg, cancel_token=cancel_token, connect_imap=connect_imap
        )
    if name == "email_send":
        return tool_send(args, config=cfg, cancel_token=cancel_token, connect_smtp=connect_smtp)
    if name == "email_mark_read":
        return tool_mark_read(
            args, config=cfg, cancel_token=cancel_token, connect_imap=connect_imap
        )
    raise EmailError(f"UNKNOWN_TOOL: {sanitize_text(name, 100)}", "UNKNOWN_TOOL")
