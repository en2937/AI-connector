from unittest import TestCase
from unittest.mock import Mock
from ai_connector.windows_gateway_supervisor import desktop_agents, Supervisor


class SupervisorTests(TestCase):
    def test_transitions_and_failed_scan(self):
        child = Mock()
        start = Mock(return_value=child)
        supervisor = Supervisor(start, Mock(return_value=False), grace=3)
        supervisor.tick(set(), 0)
        supervisor.tick({"codex"}, 1)
        supervisor.tick({"codex", "dsh"}, 2)
        supervisor.tick({"dsh"}, 3)
        child.stop.assert_not_called()
        supervisor.tick(set(), 4)
        supervisor.tick(None, 10)
        child.stop.assert_not_called()
        supervisor.tick(set(), 11)
        supervisor.tick(set(), 14)
        child.stop.assert_called_once()
        start.assert_called_once()

    def test_unowned_gateway_is_never_stopped(self):
        start = Mock()
        supervisor = Supervisor(start, Mock(return_value=True))
        supervisor.tick({"codex"}, 1)
        supervisor.tick(set(), 20)
        supervisor.close()
        start.assert_not_called()

    def test_desktop_vs_auxiliary(self):
        def row(name, root, args=""):
            path = root + "/" + name
            return dict(Name=name, ExecutablePath=path, CommandLine='"' + path + '" ' + args)
        codex = "C:/Program Files/WindowsApps/OpenAI.Codex_1_x64"
        aux = [row("codex.exe", codex + "/app/resources", "app-server"),
               row("ChatGPT.exe", "C:/Apps/ChatGPT"),
               row("ChatGPT.exe", codex + "/app", "--type=renderer"),
               row("DeepSeek Harness.exe", "D:/DSH", "cli.js"),
               row("Antigravity.exe", "C:/Apps/Antigravity", "--type=gpu-process")]
        self.assertEqual(desktop_agents(aux), set())
        self.assertEqual(desktop_agents(aux + [
            row("ChatGPT.exe", codex + "/app"), row("DeepSeek Harness.exe", "D:/DSH"),
            row("Antigravity.exe", "C:/Apps/Antigravity")]), {"codex", "dsh", "antigravity"})


def test_supervisor_owns_real_isolated_mock_gateway(tmp_path, tmp_config_path):
    from test_agent_task_bus import _agent, _delegation, _make_daemon, _client
    ws = tmp_path / "workspace"
    ws.mkdir()
    _channel, daemon = _make_daemon(
        tmp_path, tmp_config_path, agents=(_agent("a", (ws,)),),
        delegation=_delegation(default_agent="a"),
    )

    def start():
        daemon.start()
        return daemon

    supervisor = Supervisor(start, lambda: False, grace=3)
    try:
        supervisor.tick({"codex"}, 1)
        assert _client(daemon).get_status()["channel_connected"] is True
        supervisor.tick({"codex", "dsh"}, 2)
        supervisor.tick({"dsh"}, 3)
        assert _client(daemon).get_status()["channel_connected"] is True
        supervisor.tick(set(), 4)
        supervisor.tick(set(), 7)
        assert supervisor.gateway is None
    finally:
        supervisor.close()

