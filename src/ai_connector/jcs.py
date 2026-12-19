"""RFC 8785 (JSON Canonicalization Scheme, JCS) 规范化编码与 SHA-256 PlanHash 模块。

本模块仅依赖 Python 标准库，严格遵循 RFC 8785 规范：
1. 数值格式化：遵循 ECMAScript 7.1.12.1 (`Number::toString(10)`) 与 RFC 8785 Section 3.2.2.3；
2. 字符串转义：遵循 RFC 8785 Section 3.2.2.2，拒绝孤立 UTF-16 代理字符；
3. 对象键排序：按 UTF-16 代码单元顺序（而非 Unicode 码点顺序）升序排列；
4. 整型安全边界：限制在 IEEE 754 binary64 安全整数范围内 (`[-(2^53-1), 2^53-1]`)。
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
from typing import Any

MAX_SAFE_INTEGER = (1 << 53) - 1  # 9007199254740991
MIN_SAFE_INTEGER = -MAX_SAFE_INTEGER
PLAN_HASH_PREFIX = "sha256:"

_PLAN_HASH_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")

_CONTROL_ESCAPES: dict[int, str] = {
    0x08: r"\b",
    0x09: r"\t",
    0x0A: r"\n",
    0x0C: r"\f",
    0x0D: r"\r",
    0x22: r"\"",
    0x5C: r"\\",
}


class JCSValidationError(ValueError):
    """当输入无法按照 RFC 8785 规范进行安全规范化时抛出。"""


def _format_jcs_float(value: float) -> str:
    """将 IEEE 754 binary64 浮点数按 RFC 8785 / ES6 Number::toString(10) 格式化。"""
    if math.isnan(value) or math.isinf(value):
        raise JCSValidationError(f"RFC 8785 不允许非有限浮点数: {value!r}")

    # +0.0 与 -0.0 统一输出为 "0"
    if value == 0.0:
        return "0"

    sign = "-" if value < 0.0 else ""
    abs_val = -value if value < 0.0 else value

    # Python 3 的 repr(float) 基于 Gay dtoa，产出最短精确往返十进制表示
    raw = repr(abs_val)
    if "e" in raw:
        mant_str, exp_str = raw.split("e", 1)
        exp_val = int(exp_str)
    else:
        mant_str = raw
        exp_val = 0

    if "." in mant_str:
        int_part, frac_part = mant_str.split(".", 1)
        raw_digits = int_part + frac_part
        n = exp_val + len(int_part)
    else:
        raw_digits = mant_str
        n = exp_val + len(mant_str)

    # 剥离前导零并相应修正指数 n，再剥离尾部零
    stripped_leading = raw_digits.lstrip("0")
    leading_zeros = len(raw_digits) - len(stripped_leading)
    n -= leading_zeros
    digits = stripped_leading.rstrip("0")
    if not digits:
        return "0"

    k = len(digits)

    # 严格对齐 ECMAScript 7.1.12.1 四个分支
    if k <= n <= 21:
        mantissa = digits + ("0" * (n - k))
    elif 0 < n <= 21:
        mantissa = f"{digits[:n]}.{digits[n:]}"
    elif -6 < n <= 0:
        mantissa = "0." + ("0" * (-n)) + digits
    else:
        e = n - 1
        e_str = f"+{e}" if e >= 0 else str(e)
        if k == 1:
            mantissa = f"{digits}e{e_str}"
        else:
            mantissa = f"{digits[0]}.{digits[1:]}e{e_str}"

    return f"{sign}{mantissa}"


def _format_jcs_string(value: str) -> str:
    """按 RFC 8785 Section 3.2.2.2 编码字符串，并拒绝孤立代理码点。"""
    parts: list[str] = ['"']
    for ch in value:
        cp = ord(ch)
        if 0xD800 <= cp <= 0xDFFF:
            raise JCSValidationError(
                f"字符串包含非法孤立 UTF-16 代理码点: U+{cp:04X}"
            )
        escaped = _CONTROL_ESCAPES.get(cp)
        if escaped is not None:
            parts.append(escaped)
        elif cp < 0x20:
            parts.append(f"\\u{cp:04x}")
        else:
            # 正斜杠 '/' 与所有 >= 0x20 的合法 Unicode 字符按 UTF-8 原样输出
            parts.append(ch)
    parts.append('"')
    return "".join(parts)


def _utf16_sort_key(item: tuple[str, Any]) -> bytes:
    """生成 RFC 8785 Section 3.2.3 要求的 UTF-16 代码单元比较键。"""
    key = item[0]
    if not isinstance(key, str):
        raise JCSValidationError(f"JSON 对象键必须为 str 类型，实际为: {type(key).__name__}")
    try:
        # 严格模式编码 UTF-16-BE，既可检测孤立代理，又按 16 位代码单元字典序比较
        return key.encode("utf-16-be", errors="strict")
    except UnicodeEncodeError as exc:
        raise JCSValidationError(f"JSON 对象键包含非法 UTF-16 代理字符: {key!r}") from exc


def _encode_jcs_value(value: Any, parts: list[str]) -> None:
    """递归将 Python JSON 数据结构编码为 RFC 8785 规范字符串片段。"""
    if value is None:
        parts.append("null")
        return

    # bool 必须先于 int 判断，因为 bool 是 int 的子类
    if isinstance(value, bool):
        parts.append("true" if value else "false")
        return

    if isinstance(value, int):
        if value < MIN_SAFE_INTEGER or value > MAX_SAFE_INTEGER:
            raise JCSValidationError(
                f"整数 {value} 超出 IEEE 754 binary64 跨语言安全整数范围 "
                f"[{MIN_SAFE_INTEGER}, {MAX_SAFE_INTEGER}]"
            )
        parts.append(str(value))
        return

    if isinstance(value, float):
        parts.append(_format_jcs_float(value))
        return

    if isinstance(value, str):
        parts.append(_format_jcs_string(value))
        return

    if isinstance(value, list):
        parts.append("[")
        for idx, item in enumerate(value):
            if idx > 0:
                parts.append(",")
            _encode_jcs_value(item, parts)
        parts.append("]")
        return

    if isinstance(value, dict):
        sorted_items = sorted(value.items(), key=_utf16_sort_key)
        parts.append("{")
        for idx, (k, v) in enumerate(sorted_items):
            if idx > 0:
                parts.append(",")
            parts.append(_format_jcs_string(k))
            parts.append(":")
            _encode_jcs_value(v, parts)
        parts.append("}")
        return

    raise JCSValidationError(
        f"不支持的 JSON 数据类型 {type(value).__name__}，请先转换为标准 JSON 类型"
    )


def canonicalize_jcs(value: Any) -> str:
    """将输入数据结构序列化为符合 RFC 8785 (JCS) 的规范 JSON 字符串。"""
    parts: list[str] = []
    _encode_jcs_value(value, parts)
    return "".join(parts)


def canonicalize_jcs_bytes(value: Any) -> bytes:
    """将输入数据结构序列化为 UTF-8 编码的 RFC 8785 规范字节序列。"""
    return canonicalize_jcs(value).encode("utf-8", errors="strict")


def compute_plan_hash_hex(value: Any) -> str:
    """对输入结构计算 RFC 8785 规范化后的 64 位小写 SHA-256 摘要。"""
    return hashlib.sha256(canonicalize_jcs_bytes(value)).hexdigest()


def compute_plan_hash(value: Any) -> str:
    """计算带协议前缀的 PlanHash（格式：`sha256:<64位小写hex>`）。"""
    return f"{PLAN_HASH_PREFIX}{compute_plan_hash_hex(value)}"


def build_approval_plan_payload(
    *,
    tool_name: str,
    tool_input: dict[str, Any],
    session_id: str,
    cwd: str | None = None,
    options: list[str] | None = None,
    version: str = "1.0",
) -> dict[str, Any]:
    """构造用于 PlanHash 封签的不可变执行意图载荷。

    明确排除 `timestamp`、`request_id`、`voice_brief`、`timeout_seconds` 等易变字段，
    确保不同时间点或不同描述方式下对同一执行计划计算出完全相同的摘要。
    """
    if not isinstance(tool_name, str) or not tool_name:
        raise JCSValidationError("tool_name 必须为非空字符串")
    if not isinstance(tool_input, dict):
        raise JCSValidationError("tool_input 必须为 dict 对象")
    if not isinstance(session_id, str) or not session_id:
        raise JCSValidationError("session_id 必须为非空字符串")

    payload: dict[str, Any] = {
        "version": version,
        "session_id": session_id,
        "tool_name": tool_name,
        "tool_input": tool_input,
    }
    if cwd is not None:
        payload["cwd"] = cwd
    if options is not None:
        if not isinstance(options, list) or not all(isinstance(opt, str) for opt in options):
            raise JCSValidationError("options 必须为字符串列表")
        payload["options"] = options
    return payload


def compute_approval_plan_hash(
    *,
    tool_name: str,
    tool_input: dict[str, Any],
    session_id: str,
    cwd: str | None = None,
    options: list[str] | None = None,
    version: str = "1.0",
) -> str:
    """针对 L3 审批意图直接计算 SHA-256 PlanHash。"""
    payload = build_approval_plan_payload(
        tool_name=tool_name,
        tool_input=tool_input,
        session_id=session_id,
        cwd=cwd,
        options=options,
        version=version,
    )
    return compute_plan_hash(payload)


def verify_plan_hash(value: Any, expected_plan_hash: str) -> bool:
    """使用常量时间比对校验对象的 PlanHash 是否与预期值完全一致。"""
    if not isinstance(expected_plan_hash, str) or not _PLAN_HASH_PATTERN.match(
        expected_plan_hash
    ):
        return False
    actual = compute_plan_hash(value)
    return hmac.compare_digest(actual, expected_plan_hash)
