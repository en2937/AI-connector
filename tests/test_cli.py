"""ai-conn CLI 基础命令单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

from ai_connector import __version__
from ai_connector.cli import main


def test_cli_version(capsys) -> None:
    """ai-conn --version 应输出版本号并以 0 退出。"""
    try:
        main(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    captured = capsys.readouterr()
    assert __version__ in captured.out


def test_cli_init_and_config_commands(capsys, tmp_config_path: Path) -> None:
    """ai-conn init、config validate 与 config show 完整闭环。"""
    rc = main(["init", "--config", str(tmp_config_path)])
    assert rc == 0
    assert tmp_config_path.is_file()
    assert (tmp_config_path.parent / "state.db").is_file()

    rc_val = main(["config", "validate", "--config", str(tmp_config_path)])
    assert rc_val == 0

    capsys.readouterr()
    rc_show = main(["config", "show", "--config", str(tmp_config_path)])
    assert rc_show == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["config_version"] == "1.0"
    assert shown["approval"]["fail_closed"] is True


def test_cli_plan_hash_json_and_file(capsys, tmp_path: Path) -> None:
    """ai-conn plan-hash 支持内联 JSON 与 --file 输入。"""
    rc = main(["plan-hash", '{"b":2,"a":1}'])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["canonical_json"] == '{"a":1,"b":2}'
    assert out["plan_hash"].startswith("sha256:")

    payload_file = tmp_path / "plan.json"
    payload_file.write_text('{"a": 1.0, "b": 2}', encoding="utf-8")
    rc2 = main(["plan-hash", "--file", str(payload_file)])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["plan_hash"] == out["plan_hash"]
