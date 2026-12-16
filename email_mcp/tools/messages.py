"""IMAP 读取与标记已读工具（邮件列表、搜索、正文、附件、STORE）。"""
from __future__ import annotations

import inspect
import json

from .. import mime_parser
from ..config import load_config
from ..imap_client import fetch_raw, list_headers, search_uids
from ..security import EmailError, validate_no_crlf
from ..vault import get_account, require_write_allowed
from .schemas import TOOL_SPECS
from .validation import bool_arg, int_arg, string_arg, validate_arguments


def _call_connector(connector, account_id: str, acc: dict, cancel_token):
    if connector is None:
        from ..imap_client import connect_imap as connector
    if cancel_token is None:
        return connector(account_id, acc)
    try:
        sig = inspect.signature(connector)
        if "cancel_token" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            return connector(account_id, acc, cancel_token=cancel_token)
    except (TypeError, ValueError):
        pass
    return connector(account_id, acc)


def _mailbox_arg(args: dict, config) -> str:
    mailbox = string_arg(args, "mailbox", "INBOX", max_length=config.max_mailbox_chars)
    if mailbox == "":
        mailbox = "INBOX"
    validate_no_crlf(mailbox, "mailbox")
    return mailbox


def _close_imap(conn) -> None:
    try:
        conn.logout()
    except Exception:  # noqa: BLE001
        pass


def _scalar_text_arg(args: dict, name: str, default=None, *, required=False, max_length=100) -> str:
    return string_arg(args, name, default, required=required, max_length=max_length)


def tool_list_mailboxes(args: dict, *, config=None, cancel_token=None, connect_imap=None) -> dict:
    config = config or load_config()
    validate_arguments(TOOL_SPECS["email_list_mailboxes"]["inputSchema"], args)
    account_id = _scalar_text_arg(args, "account", required=True, max_length=128)
    validate_no_crlf(account_id, "account")
    acc = get_account(account_id)
    if cancel_token is not None:
        cancel_token.check()
    conn = None
    try:
        conn = _call_connector(connect_imap, account_id, acc, cancel_token)
        if cancel_token is not None:
            cancel_token.check()
        typ, data = conn.list()
        if typ != "OK":
            raise EmailError("EMAIL_LIST_FAILED: IMAP LIST 失败", "EMAIL_LIST_FAILED")
        from ..imap_client import parse_list_line

        mailboxes = []
        for line in data or []:
            if line is None:
                continue
            parsed = parse_list_line(line)
            if parsed:
                mailboxes.append(parsed)
        return {"account": account_id, "count": len(mailboxes), "mailboxes": mailboxes}
    finally:
        if conn is not None:
            _close_imap(conn)


def _list_common(args: dict, criteria: list[str], *, config, cancel_token, connect_imap) -> dict:
    account_id = _scalar_text_arg(args, "account", required=True, max_length=128)
    validate_no_crlf(account_id, "account")
    acc = get_account(account_id)
    mailbox = _mailbox_arg(args, config)
    limit = int_arg(args, "limit", 10, 1, 100)
    if cancel_token is not None:
        cancel_token.check()
    conn = None
    try:
        conn = _call_connector(connect_imap, account_id, acc, cancel_token)
        if cancel_token is not None:
            cancel_token.check()
        uids = search_uids(conn, criteria, mailbox, config=config)
        if cancel_token is not None:
            cancel_token.check()
        items = list_headers(conn, uids, limit, config=config)
        return {"account": account_id, "mailbox": mailbox, "total": len(uids), "messages": items}
    finally:
        if conn is not None:
            _close_imap(conn)


def tool_list_messages(args: dict, *, config=None, cancel_token=None, connect_imap=None) -> dict:
    config = config or load_config()
    validate_arguments(TOOL_SPECS["email_list_messages"]["inputSchema"], args)
    unread_only = bool_arg(args, "unread_only", False)
    criteria = ["UNSEEN"] if unread_only else ["ALL"]
    return _list_common(args, criteria, config=config, cancel_token=cancel_token, connect_imap=connect_imap)


def tool_search_messages(args: dict, *, config=None, cancel_token=None, connect_imap=None) -> dict:
    config = config or load_config()
    validate_arguments(TOOL_SPECS["email_search_messages"]["inputSchema"], args)
    query = string_arg(args, "query", required=True, max_length=config.max_query_chars).strip()
    if not query:
        raise EmailError("INVALID_ARGUMENT: query 不能为空", "INVALID_ARGUMENT")
    validate_no_crlf(query, "query")
    unread_only = bool_arg(args, "unread_only", False)
    escaped = query.replace("\\", "\\\\").replace('"', '\\"')
    criteria = ["CHARSET", "UTF-8", f'TEXT "{escaped}"']
    if unread_only:
        criteria.append("UNSEEN")
    return _list_common(args, criteria, config=config, cancel_token=cancel_token, connect_imap=connect_imap)


def tool_read_message(args: dict, *, config=None, cancel_token=None, connect_imap=None) -> dict:
    config = config or load_config()
    validate_arguments(TOOL_SPECS["email_read_message"]["inputSchema"], args)
    account_id = _scalar_text_arg(args, "account", required=True, max_length=128)
    validate_no_crlf(account_id, "account")
    acc = get_account(account_id)
    uid = int_arg(args, "uid", minimum=1, maximum=4294967295)
    mailbox = _mailbox_arg(args, config)
    max_chars = int_arg(args, "max_chars", 8000, 100, 100000)
    include_html = bool_arg(args, "include_html", False)
    if cancel_token is not None:
        cancel_token.check()
    conn = None
    try:
        conn = _call_connector(connect_imap, account_id, acc, cancel_token)
        if cancel_token is not None:
            cancel_token.check()
        raw = fetch_raw(conn, uid, mailbox, config.max_message_bytes, cancel_token=cancel_token)
        if cancel_token is not None:
            cancel_token.check()
        parsed = mime_parser.extract_message(raw, config, max_chars, include_html)
        return {"account": account_id, "mailbox": mailbox, "uid": uid, **parsed}
    finally:
        if conn is not None:
            _close_imap(conn)


def tool_get_attachment(args: dict, *, config=None, cancel_token=None, connect_imap=None) -> dict:
    config = config or load_config()
    validate_arguments(TOOL_SPECS["email_get_attachment"]["inputSchema"], args)
    account_id = _scalar_text_arg(args, "account", required=True, max_length=128)
    validate_no_crlf(account_id, "account")
    acc = get_account(account_id)
    uid = int_arg(args, "uid", minimum=1, maximum=4294967295)
    index = int_arg(args, "index", minimum=0, maximum=100000)
    mailbox = _mailbox_arg(args, config)
    max_bytes = int_arg(args, "max_bytes", 5 * 1024 * 1024, 1, 10485760)
    if cancel_token is not None:
        cancel_token.check()
    conn = None
    try:
        conn = _call_connector(connect_imap, account_id, acc, cancel_token)
        if cancel_token is not None:
            cancel_token.check()
        raw = fetch_raw(conn, uid, mailbox, config.max_message_bytes, cancel_token=cancel_token)
        if cancel_token is not None:
            cancel_token.check()
        attachment = mime_parser.get_attachment(raw, config, index, max_bytes)
        result = {"account": account_id, "uid": uid, **attachment}
        final_json = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(final_json) > config.max_attachment_return_bytes:
            raise EmailError(
                f"EMAIL_ATTACHMENT_TOO_LARGE: 附件结果 JSON {len(final_json)} 字节超过上限 {config.max_attachment_return_bytes}",
                "EMAIL_ATTACHMENT_TOO_LARGE",
            )
        return result
    finally:
        if conn is not None:
            _close_imap(conn)


def tool_mark_read(args: dict, *, config=None, cancel_token=None, connect_imap=None) -> dict:
    config = config or load_config()
    validate_arguments(TOOL_SPECS["email_mark_read"]["inputSchema"], args)
    account_id = _scalar_text_arg(args, "account", required=True, max_length=128)
    validate_no_crlf(account_id, "account")
    acc = get_account(account_id)
    require_write_allowed(acc)
    uid = int_arg(args, "uid", minimum=1, maximum=4294967295)
    mailbox = _mailbox_arg(args, config)
    read = bool_arg(args, "read", True)
    store_flag = "+FLAGS" if read else "-FLAGS"
    if cancel_token is not None:
        cancel_token.check()
    conn = None
    try:
        conn = _call_connector(connect_imap, account_id, acc, cancel_token)
        if cancel_token is not None:
            cancel_token.check()
        typ, _ = conn.select(quote_mailbox_local(mailbox), readonly=False)
        if typ != "OK":
            raise EmailError(f"EMAIL_MAILBOX_FAILED: 无法打开邮箱 {mailbox}", "EMAIL_MAILBOX_FAILED")
        if cancel_token is not None:
            cancel_token.check()
        typ, _ = conn.uid("STORE", str(uid), store_flag, "(\\Seen)")
        if typ != "OK":
            raise EmailError(f"EMAIL_MARK_FAILED: UID {uid} 更新失败", "EMAIL_MARK_FAILED")
        return {"ok": True, "account": account_id, "mailbox": mailbox, "uid": uid, "read": read}
    finally:
        if conn is not None:
            _close_imap(conn)


def quote_mailbox_local(mailbox: str) -> str:
    from ..imap_client import quote_mailbox

    return quote_mailbox(mailbox)
