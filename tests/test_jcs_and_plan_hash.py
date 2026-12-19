"""RFC 8785 (JCS) 规范化与 SHA-256 PlanHash 单元测试及跨语言黄金向量验证。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_connector.jcs import (
    MAX_SAFE_INTEGER,
    MIN_SAFE_INTEGER,
    JCSValidationError,
    build_approval_plan_payload,
    canonicalize_jcs,
    compute_approval_plan_hash,
    compute_plan_hash,
    compute_plan_hash_hex,
    verify_plan_hash,
)


def test_golden_vectors_exact_match(protocol_root: Path) -> None:
    """逐条校验 protocol/golden_vectors/jcs_plan_hash_v1.json 全部正向与等价向量。"""
    vec_file = protocol_root / "golden_vectors" / "jcs_plan_hash_v1.json"
    doc = json.loads(vec_file.read_text(encoding="utf-8"))

    assert doc["schema_version"] == "1.0"
    assert len(doc["vectors"]) >= 6
    assert len(doc["equivalence_pairs"]) >= 2

    for vec in doc["vectors"]:
        obj = json.loads(vec["input_json"])
        canonical = canonicalize_jcs(obj)
        hex_digest = compute_plan_hash_hex(obj)
        plan_hash = compute_plan_hash(obj)

        assert canonical == vec["canonical_json"], f"向量 {vec['id']} 规范化结果不一致"
        assert hex_digest == vec["sha256_hex"], f"向量 {vec['id']} SHA-256 不一致"
        assert plan_hash == vec["plan_hash"], f"向量 {vec['id']} PlanHash 不一致"

    for pair in doc["equivalence_pairs"]:
        ca = canonicalize_jcs(json.loads(pair["input_a_json"]))
        cb = canonicalize_jcs(json.loads(pair["input_b_json"]))
        assert ca == cb == pair["canonical_json"]
        assert compute_plan_hash(json.loads(pair["input_a_json"])) == pair["plan_hash"]
        assert compute_plan_hash(json.loads(pair["input_b_json"])) == pair["plan_hash"]


def test_utf16_key_sorting_differs_from_codepoint_order() -> None:
    """验证键排序严格采用 UTF-16 代码单元顺序（增补平面 😀 排在 \\ufb33 之前）。"""
    data = {"\ufb33": "bmp_high", "\U0001f600": "surrogate_pair"}
    # Python Unicode 码点排序中 U+FB33 < U+1F600，但 UTF-16 代理高字节 0xD83D < 0xFB33
    assert canonicalize_jcs(data) == '{"😀":"surrogate_pair","\ufb33":"bmp_high"}'


def test_rfc8785_number_formatting_boundaries() -> None:
    """验证 -0.0、科学计数法临界点及 IEEE 754 精度细节。"""
    assert canonicalize_jcs(-0.0) == "0"
    assert canonicalize_jcs(0.0) == "0"
    assert canonicalize_jcs(1.0) == "1"
    assert canonicalize_jcs(1e-6) == "0.000001"
    assert canonicalize_jcs(1e-7) == "1e-7"
    assert canonicalize_jcs(1e20) == "100000000000000000000"
    assert canonicalize_jcs(1e21) == "1e+21"
    assert canonicalize_jcs(5e-324) == "5e-324"
    assert canonicalize_jcs(333333333.33333329) == "333333333.3333333"
    assert canonicalize_jcs(True) == "true"
    assert canonicalize_jcs(False) == "false"
    assert canonicalize_jcs(None) == "null"
    assert canonicalize_jcs(MAX_SAFE_INTEGER) == "9007199254740991"
    assert canonicalize_jcs(MIN_SAFE_INTEGER) == "-9007199254740991"


@pytest.mark.parametrize(
    "invalid_value",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        MAX_SAFE_INTEGER + 1,
        MIN_SAFE_INTEGER - 1,
        "\ud800",
        {"\udfff": "bad_key"},
        {1: "non_str_key"},
        (1, 2),
        {1, 2},
        b"bytes",
    ],
)
def test_invalid_inputs_rejected(invalid_value) -> None:
    """所有超出 RFC 8785 跨语言安全范围或非法类型输入均应抛出 JCSValidationError。"""
    with pytest.raises(JCSValidationError):
        canonicalize_jcs(invalid_value)


def test_approval_plan_hash_and_tamper_detection() -> None:
    """验证 L3 审批意图 PlanHash 对参数键序免疫且对任何篡改敏感。"""
    h1 = compute_approval_plan_hash(
        session_id="sess-1",
        tool_name="Bash",
        tool_input={"b": 2, "a": 1, "cmd": "python train.py"},
        cwd="/lab/exp",
        options=["继续", "停止"],
    )
    h2 = compute_approval_plan_hash(
        session_id="sess-1",
        tool_name="Bash",
        tool_input={"cmd": "python train.py", "a": 1.0, "b": 2},
        cwd="/lab/exp",
        options=["继续", "停止"],
    )
    assert h1 == h2
    assert h1.startswith("sha256:") and len(h1) == 71

    payload = build_approval_plan_payload(
        session_id="sess-1",
        tool_name="Bash",
        tool_input={"cmd": "python train.py", "a": 1, "b": 2},
        cwd="/lab/exp",
        options=["继续", "停止"],
    )
    assert verify_plan_hash(payload, h1) is True

    # 篡改任一参数或破坏格式均校验失败
    tampered = dict(payload, tool_input={"cmd": "rm -rf /", "a": 1, "b": 2})
    assert verify_plan_hash(tampered, h1) is False
    assert verify_plan_hash(payload, "sha256:0000") is False


def test_cross_check_with_node_v8_if_available(protocol_root: Path) -> None:
    """若系统存在 Node.js，交叉验证所有黄金向量与 V8 ES6 序列化完全一致。"""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("当前环境未安装 node，跳过实时 V8 交叉对比")

    vec_file = protocol_root / "golden_vectors" / "jcs_plan_hash_v1.json"
    doc = json.loads(vec_file.read_text(encoding="utf-8"))
    raw_inputs = [v["input_json"] for v in doc["vectors"]]

    js = r"""
    const crypto = require("crypto");
    function jcsString(s) {
      let out = '"';
      for (let i = 0; i < s.length; i++) {
        const c = s.charCodeAt(i);
        if (c === 0x08) out += "\\b";
        else if (c === 0x09) out += "\\t";
        else if (c === 0x0a) out += "\\n";
        else if (c === 0x0c) out += "\\f";
        else if (c === 0x0d) out += "\\r";
        else if (c === 0x22) out += '\\"';
        else if (c === 0x5c) out += "\\\\";
        else if (c < 0x20) out += "\\u" + c.toString(16).padStart(4, "0");
        else out += s[i];
      }
      return out + '"';
    }
    function jcs(v) {
      if (v === null) return "null";
      if (typeof v === "boolean") return v ? "true" : "false";
      if (typeof v === "number") return Object.is(v, -0) ? "0" : v.toString();
      if (typeof v === "string") return jcsString(v);
      if (Array.isArray(v)) return "[" + v.map(jcs).join(",") + "]";
      const keys = Object.keys(v).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
      return "{" + keys.map(k => jcsString(k) + ":" + jcs(v[k])).join(",") + "}";
    }
    const items = JSON.parse(process.argv[1]);
    console.log(JSON.stringify(items.map(raw => {
      const c = jcs(JSON.parse(raw));
      const h = crypto.createHash("sha256").update(Buffer.from(c, "utf8")).digest("hex");
      return { canonical: c, sha256: h };
    })));
    """
    proc = subprocess.run(
        [node_bin, "-e", js, json.dumps(raw_inputs)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    node_results = json.loads(proc.stdout)
    for vec, nr in zip(doc["vectors"], node_results):
        obj = json.loads(vec["input_json"])
        assert canonicalize_jcs(obj) == nr["canonical"]
        assert compute_plan_hash_hex(obj) == nr["sha256"]
