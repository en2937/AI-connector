"""pytest 共享 Fixture，提供离线 Schema 注册表与临时路径。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from ai_connector.protocol import get_protocol_root


@pytest.fixture(scope="session")
def protocol_root() -> Path:
    """返回仓库根目录下的 protocol/ 路径。"""
    return get_protocol_root()


@pytest.fixture(scope="session")
def schema_registry(protocol_root: Path) -> Registry:
    """离线加载 protocol/schemas/ 下所有 JSON Schema，禁止任何网络请求。"""
    registry = Registry()
    schemas_dir = protocol_root / "schemas"
    for schema_file in sorted(schemas_dir.glob("*.schema.json")):
        schema_data = json.loads(schema_file.read_text(encoding="utf-8"))
        resource = Resource.from_contents(schema_data)
        schema_id = schema_data.get("$id")
        if schema_id:
            registry = registry.with_resource(schema_id, resource)
    return registry


@pytest.fixture(scope="session")
def make_validator(
    protocol_root: Path, schema_registry: Registry
) -> Callable[[str], Draft202012Validator]:
    """按文件名构造离线 Draft 2020-12 Schema 验证器。"""

    def _factory(schema_filename: str) -> Draft202012Validator:
        schema_path = protocol_root / "schemas" / schema_filename
        schema_data = json.loads(schema_path.read_text(encoding="utf-8"))
        return Draft202012Validator(
            schema_data,
            registry=schema_registry,
            format_checker=FormatChecker(),
        )

    return _factory


@pytest.fixture()
def tmp_db_path(tmp_path: Path) -> Path:
    """提供独立测试用 SQLite 文件路径。"""
    return tmp_path / "state.db"


@pytest.fixture()
def tmp_config_path(tmp_path: Path) -> Path:
    """提供独立测试用 config.toml 路径。"""
    return tmp_path / "config.toml"
