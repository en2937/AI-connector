from importlib import import_module

import pytest


@pytest.mark.parametrize(("old", "new"), [
    ("gateway.codex_adapter", "codex.codex_adapter"),
    ("gateway.codex_app_server", "codex.codex_app_server"),
    ("hooks.codex_hook", "codex.codex_hook"),
    ("gateway.workspace_registry", "antigravity.workspace_registry"),
    ("gateway.desktop_bridge", "antigravity.desktop_bridge"),
    ("hooks.antigravity_hook", "antigravity.antigravity_hook"),
    ("desktop_bridge_sidecar", "antigravity.desktop_bridge_sidecar"),
    ("dsh_plugin", "deepseek_harness.dsh_plugin"),
    ("dsh_adapter_template", "deepseek_harness.dsh_adapter_template"),
])
def test_old_imports_are_same_module(old, new):
    assert import_module(f"ai_connector.{old}") is import_module(f"ai_connector.{new}")
