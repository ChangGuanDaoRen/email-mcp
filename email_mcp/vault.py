"""vault 读取、账号公开信息与读写权限判定。"""
from __future__ import annotations

import json
import os

from .config import DEFAULT_VAULT_PATH, load_config
from .security import EmailError, parse_proxy, register_secret, sanitize_text


def vault_path() -> str:
    return load_config().vault_path or DEFAULT_VAULT_PATH


def _register_account_secrets(data: dict) -> None:
    try:
        accounts = ((data.get("email") or {}).get("accounts") or {})
    except Exception:  # noqa: BLE001
        return
    if not isinstance(accounts, dict):
        return
    for acc in accounts.values():
        if not isinstance(acc, dict):
            continue
        password = acc.get("password")
        if isinstance(password, str):
            register_secret(password)
        proxy = acc.get("proxy")
        if isinstance(proxy, str) and proxy.strip():
            register_secret(proxy.strip())
            try:
                from urllib.parse import urlparse

                parsed = urlparse(proxy.strip())
                register_secret(parsed.username or "")
                register_secret(parsed.password or "")
            except Exception:  # noqa: BLE001
                pass


def load_vault() -> dict:
    path = vault_path()
    if not os.path.isfile(path):
        raise EmailError(f"EMAIL_VAULT_UNAVAILABLE: vault 文件不存在：{path}", "EMAIL_VAULT_UNAVAILABLE")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        raise EmailError("EMAIL_VAULT_UNAVAILABLE: vault 不是合法 JSON", "EMAIL_VAULT_UNAVAILABLE") from None
    if not isinstance(data, dict):
        raise EmailError("EMAIL_VAULT_UNAVAILABLE: vault 顶层必须是对象", "EMAIL_VAULT_UNAVAILABLE")
    _register_account_secrets(data)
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
        raise EmailError(
            f"EMAIL_ACCOUNT_UNKNOWN: 未配置账号 {sanitize_text(account_id, 100)!r}（可用：{', '.join(str(k) for k in accounts) or '无'}）",
            "EMAIL_ACCOUNT_UNKNOWN",
        )
    acc = accounts[account_id]
    if not isinstance(acc, dict):
        raise EmailError(f"EMAIL_CONFIG_INVALID: email.accounts.{account_id} 必须是对象", "EMAIL_CONFIG_INVALID")
    return acc


def account_public(account_id: str, acc: dict) -> dict:
    imap = acc.get("imap") if isinstance(acc.get("imap"), dict) else {}
    smtp = acc.get("smtp") if isinstance(acc.get("smtp"), dict) else {}
    password = acc.get("password")
    proxy_value = acc.get("proxy")
    if isinstance(password, str):
        register_secret(password)
    if isinstance(proxy_value, str) and proxy_value.strip():
        register_secret(proxy_value.strip())
        try:
            from urllib.parse import urlparse

            parsed_proxy = urlparse(proxy_value.strip())
            register_secret(parsed_proxy.username or "")
            register_secret(parsed_proxy.password or "")
        except Exception:  # noqa: BLE001
            pass
    proxy_enabled = isinstance(proxy_value, str) and proxy_value.strip() != ""
    public = {
        "id": account_id,
        "label": acc.get("label") or account_id,
        "address": acc.get("address") or "",
        "username": acc.get("username") or acc.get("address") or "",
        "imap": {
            "host": imap.get("host"),
            "port": imap.get("port"),
            "tls": bool(imap.get("tls", True)),
            "starttls": bool(imap.get("starttls", False)),
        },
        "smtp": {
            "host": smtp.get("host"),
            "port": smtp.get("port"),
            "tls": bool(smtp.get("tls", True)),
            "starttls": bool(smtp.get("starttls", False)),
        },
        "proxy_enabled": proxy_enabled,
        "readonly": bool(acc.get("readonly", False)),
        "has_password": isinstance(password, str) and password.strip() != "",
        "credential_missing": not (isinstance(password, str) and password.strip() != ""),
        "note": sanitize_text(acc.get("note") or "", 1000),
    }
    if proxy_enabled:
        try:
            host, port = parse_proxy(proxy_value) or ("", 0)
            if host:
                public["proxy_host"] = host
                public["proxy_port"] = port
        except EmailError:
            # 非法代理配置不返回原始值，也不在列表接口抛错。
            pass
    return public


def require_credential(account_id: str, acc: dict) -> tuple[str, str]:
    user = (acc.get("username") or acc.get("address") or "").strip()
    password = acc.get("password")
    if not user:
        raise EmailError(
            f"EMAIL_CREDENTIAL_MISSING: email.accounts.{account_id}.username/address 未配置",
            "EMAIL_CREDENTIAL_MISSING",
        )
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


def write_enabled() -> bool:
    env = str(os.environ.get("EMAIL_MCP_ENABLE_WRITE", "")).strip().lower()
    return env in ("1", "true", "yes")


def require_write_allowed(acc: dict | None = None) -> None:
    # 全局硬只读与账号级 readonly 都优先于写开关，返回明确只读错误。
    if is_readonly():
        raise EmailError("EMAIL_READONLY: 当前 EMAIL_MCP_READONLY 已开启，拒绝写操作", "EMAIL_READONLY")
    if acc is not None and acc.get("readonly"):
        raise EmailError("EMAIL_READONLY: 该账号配置为只读，拒绝写操作", "EMAIL_READONLY")
    if not write_enabled():
        raise EmailError(
            "EMAIL_WRITE_DISABLED: 写操作默认关闭；管理员需设置 EMAIL_MCP_ENABLE_WRITE=1 才启用",
            "EMAIL_WRITE_DISABLED",
        )
