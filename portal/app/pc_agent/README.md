# Computer agent

Through it Claude in the portal chats runs commands and edits files on the account owner's computer (Windows, Linux, macOS). Decision 217.

```
Claude (chat) ──MCP stdio──► pc_mcp.py ──unix socket──► portal (browser_bridge.py)
                                                           │ WebSocket /ext/bridge, token of kind pc
                                                           ▼
                                             portal_agent.py on the computer (outgoing connection)
```

- `portal_agent.py`: one file, standard library only, Python 3.9+. Commands `setup`, `run`, `pause`, `resume`, `status`, `uninstall`.
- `setup_windows.cmd`, `setup_unix.sh`: installer templates; the portal fills in the address, the agent (base64) and a pinned Python build (`python-embed.json`: version, addresses and SHA-256 for amd64 and arm64). Download: `GET /api/devices/download/windows|unix|agent`.
- Windows: installed per user in `%LOCALAPPDATA%\ClaudePortal` without administrator rights, with its own embeddable Python, autostart in `HKCU\...\Run`, Start menu shortcuts (Pause, Resume, Status, Remove). Linux: a systemd user unit or XDG autostart. macOS: a LaunchAgent.
- The `activity.log` next to the settings records the time and the command or path, never file contents. Pause: the `paused` file.
- Updating the agent: raise `VERSION` in `portal_agent.py` and deploy the portal. A computer with an older version gets the new file with its SHA-256 on connect, checks it, keeps the old one as `portal_agent.py.bak` and restarts (decision 226). This can be switched off in the settings window. Agents older than 0.3.2 are updated by hand.
- Updating the pinned Python: download the new embeddable package, compute SHA-256, edit `python-embed.json`.
- Test: `portal/tests/test_pc_agent.py` (a real server and agent processes on Linux). The Windows branches are only checked by how commands are built.
