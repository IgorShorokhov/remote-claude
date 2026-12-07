import json
import os
from pathlib import Path

from fastapi import HTTPException

from . import backup_agent, config, opencode_client, rustvy


DEFAULT_MODEL = "claude-opus-5-5"
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def default_model(ids) -> str:
    if DEFAULT_MODEL in ids:
        return DEFAULT_MODEL
    opus = sorted((item for item in ids if item.startswith("claude-opus-")), reverse=True)
    return opus[0] if opus else (ids[0] if ids else DEFAULT_MODEL)


def private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(text)
    os.replace(temp, path)


def key_file(provider: str = "rustvy") -> Path:
    name = "provider-key" if provider == "rustvy" else "backup-provider-key"
    return opencode_client.root() / name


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
        default = model_definition(DEFAULT_MODEL, "Claude Opus 5.5", EFFORTS, True)
        return {DEFAULT_MODEL: default, "claude-sonnet-5-5": model_definition("claude-sonnet-5-5", "Claude Sonnet 5.5", EFFORTS, True)}
    result = {}
    for row in rows:
        efforts = [level for level in row.get("efforts") or EFFORTS if level in EFFORTS] or EFFORTS
        definition = model_definition(row["id"], row.get("label") or row["id"], efforts, bool(row.get("vision")))
        if row.get("context_k"):
            definition["limit"]["context"] = int(row["context_k"]) * 1000
        result[row["id"]] = definition
    return result


def _provider_block(provider: str, label: str, base_url: str, rows) -> dict:
    return {
        "name": label,
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": {"baseURL": base_url, "apiKey": "{file:" + str(key_file(provider)) + "}"},
        "models": model_catalog(rows),
    }


def configuration(base_url: str | None = None, rows=None, browser_socket=None, *,
                  backup_base_url: str | None = None, backup_rows=None) -> dict:
    mcp = {}
    if browser_socket:
        for name, script in (("laptop-browser", "browser_mcp.py"), ("laptop-pc", "pc_mcp.py")):
            mcp[name] = {"type": "local", "command": ["/usr/bin/python3", str(Path(__file__).with_name(script))],
                         "environment": {"PORTAL_BROWSER_SOCK": browser_socket, "PORTAL_DEVICE_USER": "{sessionID}"}}
    providers = {}
    if base_url:
        providers["rustvy"] = _provider_block("rustvy", "Rustvy provider", base_url, rows)
    if backup_base_url:
        providers["backup"] = _provider_block("backup", "API Agent provider", backup_base_url, backup_rows)
    default_ref = "rustvy/" + default_model([row["id"] for row in rows or []]) + "#max"
    if not base_url and backup_base_url:
        first = backup_rows[0]["id"] if backup_rows else DEFAULT_MODEL
        default_ref = "backup/" + first + "#medium"
    return {
        "$schema": "https://opencode.ai/config.json",
        "update": "disable",
        "model": default_ref,
        "default_agent": "build",
        "snapshots": False,
        "compaction": {"auto": True, "keep": {"tokens": 15000}, "buffer": "15%"},
        "plugins": [],
        "providers": providers,
        "mcp": {"servers": mcp},
        "policies": [
            {"action": "provider.use", "resource": "*", "effect": "deny"},
            {"action": "provider.use", "resource": "rustvy", "effect": "allow"},
            {"action": "provider.use", "resource": "backup", "effect": "allow"},
            {"action": "provider.use", "resource": "ollama", "effect": "deny"},
            {"action": "provider.use", "resource": "opencode", "effect": "deny"},
            {"action": "integration.use", "resource": "*", "effect": "deny"},
            {"action": "integration.use", "resource": "rustvy", "effect": "allow"},
            {"action": "integration.use", "resource": "backup", "effect": "allow"},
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
            {"action": "read", "resource": "*/backup-provider-key", "effect": "deny"},
            {"action": "read", "resource": "*/rustvy.key", "effect": "deny"},
            {"action": "read", "resource": "*/plusvibe.key", "effect": "deny"},
            {"action": "edit", "resource": "*/provider-key", "effect": "deny"},
            {"action": "edit", "resource": "*/backup-provider-key", "effect": "deny"},
            {"action": "shell", "resource": "*provider-key*", "effect": "deny"},
            {"action": "shell", "resource": "*rustvy.key*", "effect": "deny"},
            {"action": "shell", "resource": "*plusvibe.key*", "effect": "deny"},
            {"action": "shell", "resource": "*server-password*", "effect": "deny"},
        ],
    }


def _sync_key_file(provider: str, key: str) -> None:
    target = key_file(provider)
    try:
        current = target.read_text()
    except OSError:
        current = None
    if current != key:
        private(target, key)


def write(rows=None, backup_rows=None) -> Path:
    root = opencode_client.root()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    config_dir = root / "config" / "opencode"
    config_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(config_dir, 0o700)
    test_provider = os.environ.get("PORTAL_OPENCODE_TEST_PROVIDER") == "1"

    rustvy_base = None
    try:
        rkey = rustvy.transport_key()
        _sync_key_file("rustvy", rkey)
        rustvy_base = os.environ["PORTAL_OPENCODE_PROVIDER_URL"] if test_provider else rustvy.provider_config()["base_url"]
        if not rustvy_base.startswith("https://") and not test_provider:
            raise RuntimeError("OpenCode provider must use HTTPS outside tests")
    except HTTPException:
        if not backup_agent.key_path().exists() and backup_rows is None:
            raise

    backup_base = None
    if backup_agent.key_path().exists() or backup_rows is not None or rustvy_base is None:
        try:
            bkey = backup_agent.transport_key()
            _sync_key_file("backup", bkey)
            if test_provider and os.environ.get("PORTAL_BACKUP_OPENCODE_PROVIDER_URL"):
                backup_base = os.environ["PORTAL_BACKUP_OPENCODE_PROVIDER_URL"]
            else:
                backup_base = backup_agent.provider_config()["base_url"]
            if not backup_base.startswith("https://") and not test_provider:
                raise RuntimeError("OpenCode provider must use HTTPS outside tests")
        except HTTPException:
            if rustvy_base is None:
                raise

    data = configuration(
        rustvy_base,
        rows,
        os.environ.get("PORTAL_BROWSER_SOCK", "/run/agent-portal/browser.sock"),
        backup_base_url=backup_base,
        backup_rows=backup_rows,
    )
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
