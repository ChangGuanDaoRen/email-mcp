"""工具参数运行时校验：与工具 inputSchema 一致，未知字段与类型严格拒绝。"""
from __future__ import annotations

from ..security import EmailError

MAX_SAFE_UINT = 2147483647


def _bad(field: str, reason: str) -> EmailError:
    return EmailError(f"INVALID_ARGUMENT: {field} {reason}", "INVALID_ARGUMENT")


def _validate_value(field: str, value, schema: dict) -> None:
    if "oneOf" in schema:
        last_error = None
        for option in schema["oneOf"]:
            try:
                _validate_value(field, value, option)
                return
            except EmailError as exc:
                last_error = exc
        raise last_error or _bad(field, "不符合允许的类型")
    expected = schema.get("type")
    if expected == "string":
        if not isinstance(value, str):
            raise _bad(field, "必须是字符串")
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise _bad(field, f"长度不能小于 {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise _bad(field, f"长度不能超过 {schema['maxLength']}")
    elif expected == "integer":
        if type(value) is not int:
            raise _bad(field, "必须是整数（不接受布尔值或浮点数）")
        if "minimum" in schema and value < schema["minimum"]:
            raise _bad(field, f"不能小于 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise _bad(field, f"不能大于 {schema['maximum']}")
    elif expected == "boolean":
        if type(value) is not bool:
            raise _bad(field, "必须是布尔值 true/false")
    elif expected == "array":
        if not isinstance(value, list):
            raise _bad(field, "必须是数组")
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise _bad(field, f"元素数量不能少于 {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise _bad(field, f"元素数量不能超过 {schema['maxItems']}")
        item_schema = schema.get("items")
        for index, item in enumerate(value):
            if item_schema:
                _validate_value(f"{field}[{index}]", item, item_schema)
    elif expected == "object":
        if not isinstance(value, dict):
            raise _bad(field, "必须是对象")
        _validate_object(field, value, schema)
    else:
        raise _bad(field, "Schema 类型不支持")


def _validate_object(prefix: str, value: dict, schema: dict) -> None:
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    for key in required:
        if key not in value:
            label = f"{prefix}.{key}" if prefix else key
            raise _bad(label, "为必填参数")
    if schema.get("additionalProperties") is False:
        for key in value:
            if key not in properties:
                label = f"{prefix}.{key}" if prefix else str(key)
                raise _bad(label, "是未知字段")
    for key, item in value.items():
        if key in properties:
            label = f"{prefix}.{key}" if prefix else key
            _validate_value(label, item, properties[key])
        elif schema.get("additionalProperties") is True:
            continue
        else:
            label = f"{prefix}.{key}" if prefix else str(key)
            raise _bad(label, "是未知字段")


def validate_arguments(schema: dict, args) -> dict:
    if not isinstance(args, dict):
        raise EmailError("INVALID_ARGUMENT: arguments 必须是对象", "INVALID_ARGUMENT")
    _validate_object("", args, schema)
    return args


def int_arg(args: dict, name: str, default=None, minimum=None, maximum=None) -> int:
    if name not in args:
        if default is None:
            raise EmailError(f"INVALID_ARGUMENT: 缺少参数 {name}", "INVALID_ARGUMENT")
        value = default
    else:
        value = args[name]
    if type(value) is not int:
        raise EmailError(f"INVALID_ARGUMENT: {name} 必须是整数", "INVALID_ARGUMENT")
    if minimum is not None and value < minimum:
        raise EmailError(f"INVALID_ARGUMENT: {name} 不能小于 {minimum}", "INVALID_ARGUMENT")
    if maximum is not None and value > maximum:
        raise EmailError(f"INVALID_ARGUMENT: {name} 不能大于 {maximum}", "INVALID_ARGUMENT")
    return value


def bool_arg(args: dict, name: str, default: bool) -> bool:
    if name not in args:
        return default
    value = args[name]
    if type(value) is not bool:
        raise EmailError(f"INVALID_ARGUMENT: {name} 必须是布尔值 true/false", "INVALID_ARGUMENT")
    return value


def string_arg(args: dict, name: str, default=None, *, required: bool = False, max_length: int = 500) -> str:
    if name not in args:
        if required:
            raise EmailError(f"INVALID_ARGUMENT: 缺少参数 {name}", "INVALID_ARGUMENT")
        return default
    value = args[name]
    if not isinstance(value, str):
        raise EmailError(f"INVALID_ARGUMENT: {name} 必须是字符串", "INVALID_ARGUMENT")
    if len(value) > max_length:
        raise EmailError(f"INVALID_ARGUMENT: {name} 长度不能超过 {max_length}", "INVALID_ARGUMENT")
    return value


_int_arg = int_arg
