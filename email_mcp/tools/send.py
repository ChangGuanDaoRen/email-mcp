"""发信工具：严格地址/头校验、写权限检查与不可回滚发送阶段处理。"""
from __future__ import annotations

import inspect
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from ..config import load_config
from ..security import EmailError, parse_recipient_list, validate_no_crlf
from ..vault import get_account, require_write_allowed
from .schemas import TOOL_SPECS
from .validation import string_arg, validate_arguments


def _call_smtp_connector(connector, account_id: str, acc: dict, cancel_token):
    if connector is None:
        from ..smtp_client import connect_smtp as connector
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


def _dedupe_cross_fields(fields: dict[str, list[str]]) -> None:
    seen: set[str] = set()
    for name, addresses in fields.items():
        for address in addresses:
            key = address.lower()
            if key in seen:
                raise EmailError(f"INVALID_ARGUMENT: 收件人重复：{name} 中存在重复地址", "INVALID_ARGUMENT")
            seen.add(key)


def tool_send(args: dict, *, config=None, cancel_token=None, connect_smtp=None) -> dict:
    config = config or load_config()
    validate_arguments(TOOL_SPECS["email_send"]["inputSchema"], args)
    account_id = string_arg(args, "account", required=True, max_length=128)
    validate_no_crlf(account_id, "account")
    acc = get_account(account_id)
    require_write_allowed(acc)

    sender_list = parse_recipient_list(
        (acc.get("address") or "").strip(),
        "account.address",
        max_recipients=1,
        max_address_chars=config.max_address_chars,
    )
    if not sender_list:
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id}.address 未配置", "EMAIL_CONFIG_INVALID")
    address = sender_list[0]

    to = parse_recipient_list(
        args.get("to"), "to", max_recipients=config.max_recipients, max_address_chars=config.max_address_chars
    )
    if not to:
        raise EmailError("INVALID_ARGUMENT: to 不能为空", "INVALID_ARGUMENT")
    cc = parse_recipient_list(
        args.get("cc", ""), "cc", max_recipients=config.max_recipients, max_address_chars=config.max_address_chars
    ) if "cc" in args else []
    bcc = parse_recipient_list(
        args.get("bcc", ""), "bcc", max_recipients=config.max_recipients, max_address_chars=config.max_address_chars
    ) if "bcc" in args else []
    _dedupe_cross_fields({"to": to, "cc": cc, "bcc": bcc})
    total_recipients = len(to) + len(cc) + len(bcc)
    if total_recipients > config.max_recipients:
        raise EmailError(f"INVALID_ARGUMENT: 收件人总数超过上限 {config.max_recipients}", "INVALID_ARGUMENT")

    subject = string_arg(args, "subject", required=True, max_length=config.max_subject_chars)
    validate_no_crlf(subject, "subject")
    body = string_arg(args, "body", required=True, max_length=config.max_send_body_chars)
    html = string_arg(args, "html", None, max_length=config.max_send_html_chars) if "html" in args else None
    if len(body) + (len(html) if html else 0) > config.max_send_body_chars + config.max_send_html_chars:
        raise EmailError("INVALID_ARGUMENT: 邮件正文总长度超过上限", "INVALID_ARGUMENT")
    in_reply_to = string_arg(args, "in_reply_to", None, max_length=config.max_header_chars) if "in_reply_to" in args else None
    references = string_arg(args, "references", None, max_length=config.max_header_chars) if "references" in args else None
    if in_reply_to is not None:
        validate_no_crlf(in_reply_to, "in_reply_to")
    if references is not None:
        validate_no_crlf(references, "references")

    msg = EmailMessage()
    msg["From"] = address
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=address.split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")

    if cancel_token is not None:
        cancel_token.check()
    conn = _call_smtp_connector(connect_smtp, account_id, acc, cancel_token)
    try:
        if cancel_token is not None:
            cancel_token.check()
            # 发送阶段无法安全回滚：进入 send_message 前不再让取消自动关闭连接。
            cancel_token.clear_closers()
        try:
            refused = conn.send_message(msg, from_addr=address, to_addrs=to + cc + bcc)
        except Exception:  # noqa: BLE001
            raise EmailError(
                "EMAIL_SEND_UNCERTAIN: SMTP 发送阶段连接中断或失败，邮件可能已经投递，结果不确定；未自动重试",
                "EMAIL_SEND_UNCERTAIN",
                {"uncertain": True},
            ) from None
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
    finally:
        try:
            conn.quit()
        except Exception:  # noqa: BLE001
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
