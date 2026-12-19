# Windows shared desktop gateway supervisor

The optional current-user supervisor starts one gateway when Codex Desktop,
Antigravity, or DeepSeek Harness is present, and stops only the gateway it owns
after all three have been absent for 12 seconds. A failed desktop scan cannot
trigger shutdown. It never stops a pre-existing/manual gateway. Codex CLI/
app-server and Electron helper processes are excluded.

Read-only desktop detection:
```powershell
& .\.venv\Scripts\python.exe -B -m ai_connector.windows_gateway_supervisor --detect
```

Before using a current-user logon task, choose exactly one gateway owner:

1. Keep the Antigravity desktop **bridge** sidecar for integration. Back up and
   disable only its separate **gateway** sidecar registration.
2. Back up the DeepSeek Harness Cordis profile and disable only the
   **gateway-autostart** plugin. Keep its Agent adapter and other mounts.
3. Verify that flight commands have finished and no manually-started gateway
   is using the configured IPC port. Verify the Feishu credentials are
   available to the login-launch environment. Then register the supervisor
   as a current-user logon task with this repository as its working directory.
   The executable is the repo venv Python (with a hidden window or pythonw);
   arguments are `-B -m ai_connector.windows_gateway_supervisor --channel feishu`.
4. Validate starting and stopping with each actual desktop app before relying on
   automatic delivery. To roll back, disable the logon task and restore the
   backed-up autostart configuration.

Do not combine old and new autostart mechanisms: a newly started gateway held
by an existing app cannot be taken over by this supervisor, and can disappear
when its owning app closes.
