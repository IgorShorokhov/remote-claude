import hashlib
import json
import os
import stat
from pathlib import Path

from . import backup_agent, config, identity, opencode_client, users


DEFAULT_MODEL = "kimi-k3.1-pro-highspeed"
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(text)
    os.replace(temp, path)


def key_file() -> Path:
    return opencode_client.root() / "provider-key"


def model_definition(model: str, name: str, efforts: list[str], vision=False) -> dict:
    return {
        "name": name,
        "capabilities": {
            "tools": True,
            "input": ["text", "image"] if vision else ["text"],
            "output": ["text"],
            "reasoning": {"supported": True, "effort": efforts},
        },
        "limit": {"context": 262144, "output": 64000},
        "compatibility": {"maxTokensField": "max_tokens", "reasoningField": "reasoning_content"},
    }


def model_catalog(rows=None) -> dict:
    if rows is None:
        default = model_definition(DEFAULT_MODEL, "Kimi K3.1 Pro Highspeed", EFFORTS, True)
        return {DEFAULT_MODEL: default, "claude-sonnet-5-5": model_definition("claude-sonnet-5-5", "Claude Sonnet 5.5", EFFORTS, True)}
    result = {}
    for row in rows:
        efforts = [level for level in row.get("efforts") or EFFORTS if level in EFFORTS] or EFFORTS
        definition = model_definition(row["id"], row.get("label") or row["id"], efforts, bool(row.get("vision")))
        if row.get("context_k"):
            definition["limit"]["context"] = int(row["context_k"]) * 1000
        result[row["id"]] = definition
    return result


def configuration(base_url: str, rows=None, browser_socket=None) -> dict:
    mcp = {}
    if browser_socket:
        for name, script in (("laptop-browser", "browser_mcp.py"), ("laptop-pc", "pc_mcp.py")):
            mcp[name] = {"type": "local", "command": ["/usr/bin/python3", str(Path(__file__).with_name(script))],
                         "environment": {"PORTAL_BROWSER_SOCK": browser_socket, "PORTAL_DEVICE_USER": "{sessionID}"}}
    return {
        "$schema": "https://opencode.ai/config.json",
        "update": "disable",
        "model": "rustvy/" + DEFAULT_MODEL + "#max",
        "default_agent": "build",
        "snapshots": False,
        "compaction": {"auto": True, "keep": {"tokens": 15000}, "buffer": "15%"},
        "plugins": [],
        "providers": {
            "rustvy": {
                "name": "Rustvy provider",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": base_url, "apiKey": "{file:" + str(key_file()) + "}"},
                "models": model_catalog(rows),
            }
        },
        "mcp": {"servers": mcp},
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "rustvy", "effect": "allow"},
            {"action": "provider.use", "resource": "ollama", "effect": "deny"},
            {"action": "provider.use", "resource": "opencode", "effect": "deny"},
            {"action": "integration.use", "resource": "*", "effect": "deny"},
            {"action": "integration.use", "resource": "rustvy", "effect": "allow"},
            {"action": "integration.connect", "resource": "*", "effect": "deny"},
        ],
        "permissions": [
            {"action": "*", "resource": "*", "effect": "allow"},
            {"action": "read", "resource": "*.env", "effect": "deny"},
            {"action": "read", "resource": "*.env.*", "effect": "deny"},
            {"action": "read", "resource": "*.key", "effect": "deny"},
            {"action": "read", "resource": "*.pem", "effect": "deny"},
            {"action": "read", "resource": "*/.ssh/*", "effect": "deny"},
            {"action": "read", "resource": "*/server-password", "effect": "deny"},
            {"action": "read", "resource": "*/provider-key", "effect": "deny"},
            {"action": "edit", "resource": "*/provider-key", "effect": "deny"},
            {"action": "shell", "resource": "*provider-key*", "effect": "deny"},
            {"action": "shell", "resource": "*server-password*", "effect": "deny"},
        ],
    }


def write(rows=None) -> Path:
    root = opencode_client.root()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    config_dir = root / "config" / "opencode"
    config_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(config_dir, 0o700)
    key = backup_agent.transport_key()
    current = None
    try:
        current = key_file().read_text()
    except OSError:
        pass
    if current != key:
        private(key_file(), key)
    base = os.environ["PORTAL_OPENCODE_PROVIDER_URL"] if os.environ.get("PORTAL_OPENCODE_TEST_PROVIDER") == "1" else backup_agent.provider_config()["base_url"]
    if not base.startswith("https://") and os.environ.get("PORTAL_OPENCODE_TEST_PROVIDER") != "1":
        raise RuntimeError("OpenCode provider must use HTTPS outside tests")
    data = configuration(base, rows, os.environ.get("PORTAL_BROWSER_SOCK", "/run/agent-portal/browser.sock"))
    target = config_dir / "opencode.jsonc"
    private(target, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return target


def environment() -> dict[str, str]:
    root = opencode_client.root()
    home = root / "home"
    home.mkdir(exist_ok=True)
    os.chmod(home, 0o700)
    for name in ("data", "state", "cache"):
        path = root / name
        path.mkdir(exist_ok=True)
        os.chmod(path, 0o700)
    result = dict(os.environ)
    result.update({
        "HOME": str(config.HOME),
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_PASSWORD": opencode_client.password(),
        "NO_PROXY": "localhost,127.0.0.1,::1",
    })
    return result
