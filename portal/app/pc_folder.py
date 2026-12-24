"""Whole folders between this server and the user's computer, for heavy work that should not run here (decision 346).

Part of the laptop-pc MCP server: standard library only. A folder travels as one packed file. The server remembers what it sent, so the next
time only the changed files go. On the computer everything stays inside the target folder.
"""
import fnmatch
import hashlib
import json
import os
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path

try:
    from . import browser_mcp as bm
except ImportError:  # started by path, not as part of the package
    import browser_mcp as bm

BASE = "RemoteClaude"
MARK = ".remote-claude-sync"
STATE = Path(os.environ.get("PORTAL_PC_FOLDER_STATE", str(Path.home() / ".cache/remote-claude-sync")))
JUNK = ("node_modules", ".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".gradle", ".cache", ".DS_Store")
SECRET = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "id_rsa*", "id_ed25519*", ".credentials*", ".netrc", ".npmrc", ".pypirc")
MOST_FILES = 60000


def _skipped(parts, patterns) -> bool:
    return any(fnmatch.fnmatch(part, p) for part in parts for p in patterns)


def listing(root: Path, exclude=()) -> tuple[list[str], list[str]]:
    """The files to send and the ones left out because they look like secrets. In a git repository its ignore rules hold."""
    git = subprocess.run(["git", "-C", str(root), "ls-files", "-coz", "--exclude-standard"], capture_output=True)
    if git.returncode == 0:
        found = [os.fsdecode(n) for n in git.stdout.split(b"\0") if n]
    else:
        found = []
        for folder, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in JUNK)
            found += [os.path.relpath(os.path.join(folder, f), root) for f in files]
    chosen, secret = [], []
    for name in dict.fromkeys(found):
        parts = name.split("/")
        path = root / name
        if _skipped(parts, JUNK) or any(fnmatch.fnmatch(name, p) or _skipped(parts, (p,)) for p in exclude) or path.is_symlink() or not path.is_file():
            continue
        (secret if _skipped(parts, SECRET) and not name.endswith((".example", ".sample")) else chosen).append(name)
    if len(chosen) > MOST_FILES:
        raise bm.Failure(f"{len(chosen)} files are too many. Send a smaller folder or use exclude.")
    return chosen, secret


def _stamp(root: Path, names) -> dict:
    out = {}
    for name in names:
        info = (root / name).stat()
        out[name] = [info.st_size, info.st_mtime_ns, info.st_mode & 0o111]
    return out


def _windows(info: dict) -> bool:
    return str(info.get("os") or info.get("system") or "").lower().startswith("win")


def _place(info: dict, path: str) -> str:
    """The folder on the computer as an absolute path; a relative one starts at the home folder."""
    home = str(info.get("home") or "")
    if path == "~" or path.startswith(("~/", "~\\")):
        path = path[2:]
    absolute = path.startswith(("/", "\\")) or path[1:2] == ":"
    full = path if absolute else home + "/" + path
    if full.rstrip("/\\") in ("", home.rstrip("/\\")) or len(full.rstrip("/\\")) < 4:
        raise bm.Failure("Choose a folder of its own on the computer, not the home folder or a disk.")
    return full


def _quoted(text: str, windows: bool) -> str:
    return "'" + (text.replace("'", "''") if windows else text.replace("'", "'\\''")) + "'"


def _shell(remote, device, windows: bool, command: str, wait: int = 300) -> str:
    args = {"command": command, "timeout_s": wait, **({"shell": "powershell"} if windows else {})}
    result = remote("pc_run", args, device, wait + 20)
    if result.get("exit_code") != 0:
        raise bm.Failure("The computer could not do it: " + str(result.get("stderr") or result.get("stdout") or "no answer").strip()[-600:])
    return str(result.get("stdout") or "").strip()


def _size(count: int) -> str:
    return f"{count / 1048576:.1f} MB" if count >= 1048576 else f"{max(1, count // 1024)} KB"


def send(args: dict, device, remote, push) -> list:
    root = Path(os.path.abspath(os.path.expanduser(str(args.get("from") or ""))))
    if not args.get("from") or not root.is_dir():
        raise bm.Failure(f"{root} is not a folder on this server.")
    info = remote("pc_info", {}, device)
    windows = _windows(info)
    target = _place(info, str(args.get("path") or f"{BASE}/{root.name}"))
    names, secret = listing(root, args.get("exclude") or ())
    if not names:
        raise bm.Failure("There is nothing to send in this folder.")
    now = _stamp(root, names)
    key = hashlib.sha256(json.dumps([str(info.get("host")), str(info.get("user")), target, str(root)]).encode()).hexdigest()[:32]
    kept = STATE / (key + ".json")
    try:
        before = json.loads(kept.read_text())
    except (OSError, ValueError):
        before = {}
    q = lambda text: _quoted(text, windows)
    mark = (f"New-Item -ItemType Directory -Force -Path {q(target)} | Out-Null; Get-Content -LiteralPath {q(target + '/' + MARK)} -ErrorAction SilentlyContinue; exit 0"
            if windows else f"mkdir -p {q(target)} && cat {q(target + '/' + MARK)} 2>/dev/null; true")
    there = _shell(remote, device, windows, mark)
    known = before.get("files", {}) if there and there == before.get("id") else {}
    changed = [n for n in names if known.get(n) != now[n]]
    gone = [n for n in known if n not in now]
    if not changed and not gone:
        return [bm.text(f"{target} on the computer is already up to date ({len(names)} files).")]
    sync = str(uuid.uuid4())
    with tempfile.TemporaryDirectory() as temp:
        pack = os.path.join(temp, "pack.tgz")
        with open(os.path.join(temp, "gone"), "w", encoding="utf-8", newline="\n") as stream:
            stream.write("".join(n + "\n" for n in gone if "\n" not in n))
        with tarfile.open(pack, "w:gz", compresslevel=5, format=tarfile.PAX_FORMAT) as tar:
            tar.add(os.path.join(temp, "gone"), MARK + ".gone")
            for name in changed:
                tar.add(root / name, name, recursive=False)
        size = os.path.getsize(pack)
        push({"from": pack, "path": target + "/" + MARK + ".tgz"}, device)
    if windows:
        done = (f"$ErrorActionPreference='Stop'; Set-Location -LiteralPath {q(target)}; tar -xzf {MARK}.tgz; if ($LASTEXITCODE) {{ exit 1 }}; "
                f"Get-Content -LiteralPath {MARK}.gone -Encoding UTF8 | Where-Object {{ $_ }} | ForEach-Object {{ Remove-Item -LiteralPath $_ -Force -ErrorAction SilentlyContinue }}; "
                f"Remove-Item {MARK}.tgz, {MARK}.gone; Set-Content -LiteralPath {MARK} -Value {q(sync)}; exit 0")
    else:
        done = (f"cd {q(target)} && tar -xzf {MARK}.tgz && while IFS= read -r f; do rm -f -- \"$f\"; done < {MARK}.gone && "
                f"rm -f {MARK}.tgz {MARK}.gone && printf %s {q(sync)} > {MARK}")
    _shell(remote, device, windows, done)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    kept.write_text(json.dumps({"id": sync, "files": now}))
    note = f" Left out as possible secrets: {', '.join(secret[:8])}{' and more' if len(secret) > 8 else ''}." if secret else ""
    return [bm.text(f"Sent {len(changed)} of {len(names)} files ({_size(size)} packed) to {target} on the computer"
                    f"{f', removed {len(gone)}' if gone else ''}. Run there with pc_run, cwd={target}.{note}")]


def bring(args: dict, device, remote, pull) -> list:
    if not args.get("to") or not args.get("path"):
        raise bm.Failure("Both 'path' (on the computer) and 'to' (a folder on this server) are needed.")
    to = Path(os.path.abspath(os.path.expanduser(str(args["to"]))))
    if to.exists() and not to.is_dir():
        raise bm.Failure("'to' must be a folder on this server.")
    info = remote("pc_info", {}, device)
    windows = _windows(info)
    path = _place(info, str(args["path"]))
    q = lambda text: _quoted(text, windows)
    name = f".remote-claude-{uuid.uuid4().hex}.tgz"
    packed = path.rstrip("/\\") + name
    skip = " ".join(f"--exclude {q(p)}" for p in (*JUNK, MARK, *(args.get("exclude") or ())))
    if windows:
        pack = f"tar -czf {q(packed)} {skip} -C {q(path)} .; exit $LASTEXITCODE"
        drop = f"Remove-Item -LiteralPath {q(packed)} -Force -ErrorAction SilentlyContinue; exit 0"
    else:
        pack = f"COPYFILE_DISABLE=1 tar -czf {q(packed)} {skip} -C {q(path)} ."
        drop = f"rm -f {q(packed)}"
    try:
        _shell(remote, device, windows, pack)
        with tempfile.TemporaryDirectory() as temp:
            local = os.path.join(temp, "pack.tgz")
            pull({"path": packed, "to": local}, device)
            to.mkdir(parents=True, exist_ok=True)
            with tarfile.open(local) as tar:
                members = [m for m in tar.getmembers() if m.isfile() or m.isdir()]
                tar.extractall(to, members, filter="data")
            size = os.path.getsize(local)
    except tarfile.TarError as error:
        raise bm.Failure(f"The packed folder could not be opened: {error}") from None
    finally:
        try:
            _shell(remote, device, windows, drop, 60)
        except bm.Failure:
            pass
    return [bm.text(f"Copied {sum(m.isfile() for m in members)} files ({_size(size)} packed) from {path} to {to}.")]
