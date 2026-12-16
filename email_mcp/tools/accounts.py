"""账号列表工具。"""
from __future__ import annotations

from ..config import load_config
from ..vault import account_public, all_accounts
from .schemas import TOOL_SPECS
from .validation import validate_arguments


def tool_list_accounts(args: dict, *, config=None) -> dict:
    _config = config or load_config()
    validate_arguments(TOOL_SPECS["email_list_accounts"]["inputSchema"], args)
    return {
        "accounts": [account_public(k, v) for k, v in sorted(all_accounts().items()) if isinstance(v, dict)]
    }
