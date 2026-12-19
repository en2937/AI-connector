from pathlib import PureWindowsPath
from unittest.mock import patch
import pytest

from ai_connector.gateway import codex_app_server as rpc


def test_recognizes_only_standard_packaged_codex():
    base = r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1212.5555.0_x64__2p2nqsd0c76g0"
    assert rpc._is_packaged_codex(PureWindowsPath(base + r"\app\resources\codex.EXE"))
    assert not rpc._is_packaged_codex(PureWindowsPath(base + r"\codex.exe"))
    assert not rpc._is_packaged_codex(PureWindowsPath(r"D:\my-codex\codex.exe"))


def test_missing_custom_binary_not_replaced(tmp_path):
    with patch.object(rpc.subprocess, "Popen", side_effect=FileNotFoundError), patch.object(
            rpc, "_registered_windows_codex") as lookup:
        with pytest.raises(FileNotFoundError):
            rpc._spawn_codex([str(tmp_path / "codex.exe")], tmp_path)
        lookup.assert_not_called()


@pytest.mark.skipif(rpc.os.name != "nt", reason="Windows packaging fallback")
def test_missing_registered_binary_retries_with_active_cli(tmp_path):
    old = r"C:\Program Files\WindowsApps\OpenAI.Codex_1.2.3.4_x64__2p2nqsd0c76g0\app\resources\codex.exe"
    current = old.replace("1.2.3.4", "2.3.4.5")
    with patch.object(rpc.subprocess, "Popen", side_effect=[FileNotFoundError, "child"]) as run, patch.object(
            rpc, "_registered_windows_codex", return_value=current):
        assert rpc._spawn_codex([old, "app-server"], tmp_path) == "child"
        assert [call.args[0] for call in run.call_args_list] == [[old, "app-server"], [current, "app-server"]]
