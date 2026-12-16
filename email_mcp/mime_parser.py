"""邮件 MIME 解析：资源预算、正文限制与附件按目标解码。"""
from __future__ import annotations

import base64
import binascii
import quopri
import re
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser

from .security import EmailError, sanitize_text

_WHITESPACE_RE = re.compile(r"\s+")
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")
_ALLOWED_CTE = {"", "base64", "quoted-printable", "7bit", "8bit", "binary"}


class _TextExtractor(HTMLParser):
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


def plain_text_from_html(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # noqa: BLE001
        # HTML 解析器对畸形输入应尽量降级，不把异常原文返回给调用方。
        pass
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()


_plain_text_from_html = plain_text_from_html


def parse_message_bytes(raw: bytes, max_bytes: int | None = None):
    if max_bytes is not None and len(raw) > max_bytes:
        raise EmailError(
            f"EMAIL_MESSAGE_TOO_LARGE: 邮件原文 {len(raw)} 字节超过上限 {max_bytes}",
            "EMAIL_MESSAGE_TOO_LARGE",
        )
    try:
        return BytesParser(policy=policy.default).parsebytes(raw)
    except Exception:  # noqa: BLE001
        raise EmailError("EMAIL_MIME_PARSE_FAILED: 邮件原文无法解析为 MIME", "EMAIL_MIME_PARSE_FAILED") from None


def iter_parts_limited(msg, config):
    """显式栈遍历，先检查 Part 数量和嵌套深度，再继续解析/解码。"""
    stack = [(msg, 0)]
    parts: list[tuple[object, int]] = []
    while stack:
        part, depth = stack.pop()
        next_count = len(parts) + 1
        if next_count > config.max_mime_parts:
            raise EmailError(
                f"EMAIL_MIME_TOO_COMPLEX: MIME Part 数量超过上限 {config.max_mime_parts}",
                "EMAIL_MIME_TOO_COMPLEX",
            )
        if depth > config.max_mime_depth:
            raise EmailError(
                f"EMAIL_MIME_TOO_COMPLEX: MIME 嵌套深度超过上限 {config.max_mime_depth}",
                "EMAIL_MIME_TOO_COMPLEX",
            )
        parts.append((part, depth))
        try:
            is_multipart = part.is_multipart()
        except Exception:  # noqa: BLE001
            is_multipart = False
        if is_multipart:
            try:
                payload = part.get_payload()
            except Exception:  # noqa: BLE001
                payload = None
            if isinstance(payload, list):
                for child in reversed(payload):
                    stack.append((child, depth + 1))
    return parts


def is_attachment_part(part) -> bool:
    try:
        ctype = (part.get_content_type() or "").lower()
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
    except Exception:  # noqa: BLE001
        return False
    return bool(disp == "attachment" or (filename and disp != "inline") or (not ctype.startswith("text/") and filename))


def _raw_payload_text(part) -> str:
    payload = part.get_payload(decode=False)
    if isinstance(payload, list):
        raise EmailError("EMAIL_MIME_DECODE_FAILED: 附件 Part 结构异常", "EMAIL_MIME_DECODE_FAILED")
    if isinstance(payload, bytes):
        return payload.decode("latin-1", "replace")
    return str(payload or "")


def _cte(part) -> str:
    return str(part.get("Content-Transfer-Encoding") or "").strip().lower()


def _estimate_base64_size(encoded: str) -> int:
    cleaned = _WHITESPACE_RE.sub("", encoded)
    if not cleaned:
        return 0
    padding = len(cleaned) - len(cleaned.rstrip("="))
    return max(0, (len(cleaned) * 3) // 4 - padding)


def estimate_decoded_size(part) -> int:
    """不解码正文，估算附件解码后大小（避免列出附件时解码所有附件）。"""
    cte = _cte(part)
    if cte == "base64":
        return _estimate_base64_size(_raw_payload_text(part))
    if cte in ("", "7bit", "8bit", "binary", "quoted-printable"):
        try:
            raw = part.get_payload(decode=False)
            if isinstance(raw, bytes):
                return len(raw)
            return len(str(raw or "").encode("utf-8", "surrogateescape"))
        except Exception:  # noqa: BLE001
            return 0
    return 0


def decode_part_bounded(part, max_bytes: int) -> bytes:
    """严格校验 Content-Transfer-Encoding，在超限前拒绝，不静默截断。"""
    cte = _cte(part)
    if cte not in _ALLOWED_CTE:
        raise EmailError(
            f"EMAIL_MIME_DECODE_FAILED: 不支持的 Content-Transfer-Encoding：{sanitize_text(cte, 40)}",
            "EMAIL_MIME_DECODE_FAILED",
        )
    if cte == "base64":
        encoded = _raw_payload_text(part)
        cleaned = _WHITESPACE_RE.sub("", encoded)
        if not cleaned:
            return b""
        if len(cleaned) % 4 == 1 or not _BASE64_RE.fullmatch(cleaned):
            raise EmailError("EMAIL_MIME_DECODE_FAILED: base64 内容格式非法", "EMAIL_MIME_DECODE_FAILED")
        if _estimate_base64_size(cleaned) > max_bytes:
            raise EmailError(
                f"EMAIL_ATTACHMENT_TOO_LARGE: 附件解码后超过上限 {max_bytes}",
                "EMAIL_ATTACHMENT_TOO_LARGE",
            )
        if len(cleaned) % 4:
            cleaned += "=" * (-len(cleaned) % 4)
        try:
            payload = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError):
            raise EmailError("EMAIL_MIME_DECODE_FAILED: base64 内容格式非法", "EMAIL_MIME_DECODE_FAILED") from None
    elif cte == "quoted-printable":
        encoded = _raw_payload_text(part).encode("latin-1", "replace")
        try:
            payload = quopri.decodestring(encoded)
        except Exception:  # noqa: BLE001
            raise EmailError("EMAIL_MIME_DECODE_FAILED: quoted-printable 解码失败", "EMAIL_MIME_DECODE_FAILED") from None
    else:
        try:
            payload = part.get_payload(decode=True)
        except Exception:  # noqa: BLE001
            raise EmailError("EMAIL_MIME_DECODE_FAILED: 邮件正文解码失败", "EMAIL_MIME_DECODE_FAILED") from None
        if payload is None:
            payload = b""
        if not isinstance(payload, bytes):
            payload = str(payload).encode("utf-8", "replace")
    if len(payload) > max_bytes:
        raise EmailError(
            f"EMAIL_ATTACHMENT_TOO_LARGE: 附件解码后 {len(payload)} 字节超过上限 {max_bytes}",
            "EMAIL_ATTACHMENT_TOO_LARGE",
        )
    return payload


def collect_attachments(parts, config) -> list[dict]:
    attachments: list[dict] = []
    for part, _depth in parts:
        try:
            if part.is_multipart():
                continue
        except Exception:  # noqa: BLE001
            continue
        if not is_attachment_part(part):
            continue
        if len(attachments) >= config.max_attachment_count:
            raise EmailError(
                f"EMAIL_ATTACHMENT_TOO_MANY: 附件数量超过上限 {config.max_attachment_count}",
                "EMAIL_ATTACHMENT_TOO_MANY",
            )
        try:
            filename = part.get_filename() or f"attachment-{len(attachments)}"
            ctype = (part.get_content_type() or "application/octet-stream").lower()
        except Exception:  # noqa: BLE001
            filename = f"attachment-{len(attachments)}"
            ctype = "application/octet-stream"
        attachments.append(
            {
                "index": len(attachments),
                "filename": filename,
                "content_type": ctype,
                "size": estimate_decoded_size(part),
                "_part": part,
            }
        )
    return attachments


def _decode_text_part(part, max_bytes: int, max_chars: int) -> tuple[str, bool]:
    payload = decode_part_bounded(part, max_bytes)
    charset = part.get_content_charset() or "utf-8"
    try:
        text = payload.decode(charset, "replace")
    except (LookupError, UnicodeError):
        text = payload.decode("utf-8", "replace")
    if len(text) > max_chars:
        return text[:max_chars], True
    return text, False


def extract_message(raw: bytes, config, max_chars: int, include_html: bool) -> dict:
    msg = parse_message_bytes(raw, config.max_message_bytes)
    parts = iter_parts_limited(msg, config)
    attachments = collect_attachments(parts, config)
    text_parts: list[str] = []
    html_parts: list[str] = []
    body_budget_truncated = False
    html_budget_truncated = False
    for part, _depth in parts:
        try:
            if part.is_multipart():
                continue
        except Exception:  # noqa: BLE001
            continue
        if is_attachment_part(part):
            continue
        ctype = (part.get_content_type() or "").lower()
        if ctype == "text/plain":
            text, cut = _decode_text_part(part, config.max_message_bytes, config.max_body_chars)
            body_budget_truncated = body_budget_truncated or cut
            text_parts.append(text)
        elif ctype == "text/html":
            payload = decode_part_bounded(part, config.max_message_bytes)
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded_html = payload.decode(charset, "replace")
            except (LookupError, UnicodeError):
                decoded_html = payload.decode("utf-8", "replace")
            cut = len(decoded_html) > config.max_html_chars
            html = decoded_html[: config.max_html_chars] if cut else decoded_html
            html_budget_truncated = html_budget_truncated or cut
            html_parts.append(html)
            if not text_parts:
                plain = plain_text_from_html(decoded_html[: config.max_html_chars])
                if len(plain) > config.max_body_chars:
                    plain = plain[: config.max_body_chars]
                    body_budget_truncated = True
                text_parts.append(plain)
    body = "\n\n".join(p for p in text_parts if p).strip()
    truncated = body_budget_truncated
    if max_chars and len(body) > max_chars:
        body = body[:max_chars]
        truncated = True
    public_attachments = [
        {k: v for k, v in item.items() if k != "_part"}
        for item in attachments
    ]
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
        "attachments": public_attachments,
    }
    if include_html:
        html = "\n".join(p for p in html_parts if p)
        if len(html) > config.max_html_chars:
            html = html[: config.max_html_chars]
            html_budget_truncated = True
        result["html"] = html
        result["html_truncated"] = html_budget_truncated
    return result


_extract_message = extract_message


def get_attachment(raw: bytes, config, index: int, max_bytes: int) -> dict:
    msg = parse_message_bytes(raw, config.max_message_bytes)
    parts = iter_parts_limited(msg, config)
    attachments = collect_attachments(parts, config)
    if index < 0 or index >= len(attachments):
        raise EmailError(
            f"EMAIL_ATTACHMENT_NOT_FOUND: index {index} 超出范围（共 {len(attachments)} 个附件）",
            "EMAIL_ATTACHMENT_NOT_FOUND",
        )
    item = attachments[index]
    effective_limit = min(max_bytes, config.max_attachment_bytes)
    payload = decode_part_bounded(item["_part"], effective_limit)
    if len(payload) > effective_limit:
        raise EmailError(
            f"EMAIL_ATTACHMENT_TOO_LARGE: 附件 {len(payload)} 字节超过上限 {effective_limit}",
            "EMAIL_ATTACHMENT_TOO_LARGE",
        )
    content_base64 = base64.b64encode(payload).decode("ascii")
    if len(content_base64) > config.max_attachment_return_bytes:
        raise EmailError(
            f"EMAIL_ATTACHMENT_TOO_LARGE: base64 结果超过返回上限 {config.max_attachment_return_bytes}",
            "EMAIL_ATTACHMENT_TOO_LARGE",
        )
    return {
        "index": index,
        "filename": item["filename"],
        "content_type": item["content_type"],
        "size": len(payload),
        "encoding": "base64",
        "content_base64": content_base64,
    }
