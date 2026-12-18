"""Share MCP servers between the Claude apps on this computer.

One master list, ~/.config/claude-setup-sync/mcp.json (mode 600, never synced to the
library because it holds tokens), is kept the same in:

    code     Claude Code (terminal, VS Code extension, Desktop's Code tab):
             ~/.claude.json "mcpServers" (user scope), written with `claude mcp`
    desktop  Claude Desktop chat / Cowork: ~/.config/Claude/claude_desktop_config.json
             (command-only: an http server is run through `npx mcp-remote`)
    vscode   VS Code's own MCP list (Copilot): ~/.config/Code/User/mcp.json "servers"

Master format: {"servers": {name: {"def": <Claude Code style def>,
                                   "clients": ["code", "desktop", "vscode"]}}}

Each run, per app:
  - a server added in an app (by hand, `claude mcp add`, ...) is adopted into
    the master list and spread to every app;
  - a server edited in an app (it differs from what was last written there)
    is adopted, and the edit spreads;
  - a server removed by hand from one app is switched off for that app only;
  - everything else is written from the master list.
What was last written to each app is kept in ~/.local/state/claude-setup-sync/mcp-written.json.
Each file is backed up to ~/.local/state/claude-setup-sync/mcp-backups/ before a write.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import time
from pathlib import Path

import setup_sync as ss

MASTER_FILE = ss.CONFIG_FILE.parent / "mcp.json"
WRITTEN_FILE = ss.STATE_DIR / "mcp-written.json"
BACKUP_DIR = ss.STATE_DIR / "mcp-backups"
CODE_FILE = Path(os.environ.get("CLAUDE_JSON", ss.HOME / ".claude.json"))
XDG_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", ss.HOME / ".config"))
DESKTOP_FILE = XDG_CONFIG / "Claude/claude_desktop_config.json"
VSCODE_FILE = XDG_CONFIG / "Code/User/mcp.json"

CLIENTS = ("code", "desktop", "vscode")
CLIENT_LABELS = {"code": "Claude Code", "desktop": "Claude Desktop", "vscode": "VS Code"}
REMOTE_TYPES = ("http", "sse")

# Servers ticked "Share with my other computers" go to the file named by
# "mcp_shared_remotes" in config.json ("user@host:/path", reached over SSH; the
# first that answers wins). It holds tokens: keep it outside the git library,
# somewhere only you can read.
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR"]


# ---------------------------------------------------------------- formats

def norm(d: dict) -> dict:
    """Canonical Claude Code style def: no empty fields, type always set."""
    d = {k: v for k, v in d.items() if v not in (None, "", [], {})}
    if "url" in d:
        d.setdefault("type", "http")
    else:
        d["type"] = "stdio"
    return d


def h(d) -> str:
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]


def to_desktop(d: dict) -> dict:
    if d["type"] in REMOTE_TYPES:
        args = ["-y", "mcp-remote", d["url"]]
        if d["url"].startswith("http://"):
            args.append("--allow-http")
        if d["type"] == "sse":
            args += ["--transport", "sse-only"]
        for k, v in (d.get("headers") or {}).items():
            args += ["--header", f"{k}:{v}"]
        return {"command": "npx", "args": args}
    out = {"command": d["command"], "args": d.get("args", [])}
    if d.get("env"):
        out["env"] = d["env"]
    return out


def from_desktop(e: dict) -> dict:
    args = list(e.get("args") or [])
    if e.get("command") == "npx" and "mcp-remote" in args:
        i = args.index("mcp-remote")
        rest = args[i + 1:]
        if rest:
            d = {"type": "http", "url": rest[0]}
            headers, j = {}, 1
            while j < len(rest):
                if rest[j] == "--header" and j + 1 < len(rest):
                    k, _, v = rest[j + 1].partition(":")
                    headers[k.strip()] = v.strip()
                    j += 2
                elif rest[j] == "--transport" and j + 1 < len(rest):
                    if rest[j + 1] == "sse-only":
                        d["type"] = "sse"
                    j += 2
                else:
                    j += 1
            d["headers"] = headers
            return norm(d)
    return norm({"command": e.get("command"), "args": args, "env": e.get("env")})


def to_vscode(d: dict) -> dict:
    if d["type"] in REMOTE_TYPES:
        out = {"type": d["type"], "url": d["url"]}
        if d.get("headers"):
            out["headers"] = d["headers"]
        return out
    out = {"type": "stdio", "command": d["command"], "args": d.get("args", [])}
    if d.get("env"):
        out["env"] = d["env"]
    return out


def from_vscode(e: dict) -> dict:
    return norm({k: e.get(k) for k in ("type", "url", "headers", "command", "args", "env")})


def to_code(d: dict) -> dict:
    return d


RENDER = {"code": to_code, "desktop": to_desktop, "vscode": to_vscode}
PARSE = {"code": norm, "desktop": from_desktop, "vscode": from_vscode}


# ---------------------------------------------------------------- client files

def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def read_client(c: str) -> dict | None:
    """{name: raw entry} as the app has it, or None if the app is not installed."""
    if c == "code":
        return dict(_load(CODE_FILE).get("mcpServers") or {})
    if c == "desktop":
        if not DESKTOP_FILE.parent.exists():
            return None
        return dict(_load(DESKTOP_FILE).get("mcpServers") or {})
    if c == "vscode":
        if not VSCODE_FILE.parent.exists():
            return None
        return dict(_load(VSCODE_FILE).get("servers") or {})
    raise ValueError(c)


def backup(path: Path, c: str) -> None:
    if not path.exists():
        return
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    (BACKUP_DIR / f"{c}-{dt.datetime.now():%Y%m%d-%H%M%S}.json").write_bytes(path.read_bytes())
    old = sorted(BACKUP_DIR.glob(f"{c}-*.json"))
    for f in old[:-10]:
        f.unlink()


def write_json_file(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".claude-setup-sync-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)


def apply_client(c: str, puts: dict, removes: list[str]) -> None:
    """Write entries (already rendered for app c) and remove names."""
    if not puts and not removes:
        return
    if c == "code":
        backup(CODE_FILE, c)
        claude = ss.find_claude()
        for name in removes + [n for n in puts if n in (read_client("code") or {})]:
            p = subprocess.run([claude, "mcp", "remove", "-s", "user", name],
                               capture_output=True, text=True, timeout=60)
            if p.returncode != 0:
                ss.log(f"mcp: claude mcp remove {name}: {p.stderr.strip()[:200]}", always=True)
        for name, entry in puts.items():
            p = subprocess.run([claude, "mcp", "add-json", "-s", "user", name, json.dumps(entry)],
                               capture_output=True, text=True, timeout=60)
            if p.returncode != 0:
                raise RuntimeError(f"claude mcp add-json {name}: {p.stderr.strip()[:300]}")
        return
    path, key = (DESKTOP_FILE, "mcpServers") if c == "desktop" else (VSCODE_FILE, "servers")
    backup(path, c)
    data = _load(path)
    servers = dict(data.get(key) or {})
    for name in removes:
        servers.pop(name, None)
    servers.update(puts)
    data[key] = servers
    write_json_file(path, data)


# ---------------------------------------------------------------- master

def load_master() -> dict | None:
    try:
        return json.loads(MASTER_FILE.read_text())
    except FileNotFoundError:
        return None


def save_master(m: dict) -> None:
    MASTER_FILE.parent.mkdir(parents=True, exist_ok=True)
    if MASTER_FILE.exists() and MASTER_FILE.read_text() != json.dumps(m, indent=2, sort_keys=True) + "\n":
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        bak = BACKUP_DIR / f"master-{dt.datetime.now():%Y%m%d-%H%M%S-%f}.json"
        fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(MASTER_FILE.read_bytes())
        for f in sorted(BACKUP_DIR.glob("master-*.json"))[:-20]:
            f.unlink()
    tmp = MASTER_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(m, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, MASTER_FILE)


def initial_master(present: dict) -> dict:
    """First run: the union of every app. Claude Code's def wins a name clash;
    the other app's def is kept as <name>-<app> unless it is a duplicate."""
    servers: dict = {}
    for c in CLIENTS:
        for name, raw in (present.get(c) or {}).items():
            d = PARSE[c](raw)
            if name not in servers:
                servers[name] = {"def": d, "clients": list(CLIENTS)}
            elif servers[name]["def"] != d and not any(s["def"] == d for s in servers.values()):
                servers[f"{name}-{c}"] = {"def": d, "clients": list(CLIENTS)}
    return {"servers": servers}


# ---------------------------------------------------------------- sync

def share(dry_run: bool = False, remote: bool = True) -> list[str]:
    """Bring every app in line with the master list. Returns what changed."""
    present = {c: read_client(c) for c in CLIENTS}
    installed = [c for c in CLIENTS if present[c] is not None]
    master = load_master()
    changes: list[str] = []
    if master is None:
        master = initial_master(present)
        changes.append(f"created master list with {len(master['servers'])} servers")
    written = json.loads(WRITTEN_FILE.read_text()) if WRITTEN_FILE.exists() else {}
    servers = master["servers"]

    # 1. Adopt what changed in an app since the last write.
    for c in installed:
        last = written.get(c)            # None: never written to this app yet
        cur = present[c]
        for name, raw in cur.items():
            d = PARSE[c](raw)
            if name not in servers:
                if last is not None and name in last and last[name] == h(raw):
                    continue             # removed from master; step 2 removes it here
                servers[name] = {"def": d, "clients": list(CLIENTS)}
                changes.append(f"{name}: new in {CLIENT_LABELS[c]}, shared")
            elif last is not None and name in last and last[name] != h(raw) and servers[name]["def"] != d:
                servers[name]["def"] = d
                changes.append(f"{name}: changed in {CLIENT_LABELS[c]}, shared")
            elif last is not None and name not in last and c not in servers[name]["clients"]:
                servers[name]["clients"].append(c)        # added back by hand: on again there
                changes.append(f"{name}: added again in {CLIENT_LABELS[c]}, on there")
        if last is not None:
            for name in last:
                if name in servers and name not in cur and c in servers[name]["clients"]:
                    servers[name]["clients"].remove(c)
                    changes.append(f"{name}: removed in {CLIENT_LABELS[c]}, now off there")

    # 1b. Shared servers: exchange with the shared store (newest change wins per server).
    restamp(master)
    if remote and not dry_run:
        changes += exchange_shared(master)

    # 2. Write the master list to every app (skipping servers whose program
    #    is not installed on this computer).
    plan = {}
    for c in installed:
        cur, last = present[c], written.get(c) or {}
        puts, removes = {}, []
        for name, s in servers.items():
            want = c in s["clients"] and installed_here(s["def"])
            if want:
                if name not in cur or PARSE[c](cur[name]) != s["def"]:
                    puts[name] = RENDER[c](s["def"])
            elif name in cur and name in last:
                removes.append(name)
        for name in cur:
            if name not in servers and name in last:
                removes.append(name)
        for name in puts:
            changes.append(f"{name}: written to {CLIENT_LABELS[c]}")
        for name in removes:
            changes.append(f"{name}: removed from {CLIENT_LABELS[c]}")
        plan[c] = (puts, removes)

    if dry_run:
        return changes
    save_master(master)
    for c, (puts, removes) in plan.items():
        try:
            apply_client(c, puts, removes)
        except Exception as e:  # noqa: BLE001 - one app failing must not stop the others
            ss.log(f"mcp: writing {CLIENT_LABELS[c]} failed: {e}", always=True)
    # Record what each app holds now, for the next run's change detection.
    new_written = {}
    for c in installed:
        cur = read_client(c) or {}
        new_written[c] = {n: h(raw) for n, raw in cur.items()
                          if n in servers and c in servers[n]["clients"] and installed_here(servers[n]["def"])}
    WRITTEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    WRITTEN_FILE.write_text(json.dumps(new_written, indent=2, sort_keys=True) + "\n")
    for line in changes:
        ss.log(f"mcp: {line}")
    return changes


# ---------------------------------------------------------------- installed here?

_flatpak_cache: dict = {}


def installed_here(d: dict) -> bool:
    """Is the program a command server runs installed on this computer?"""
    if d.get("type") != "stdio":
        return True
    cmd = d.get("command") or ""
    if "/" in cmd:
        found = os.access(os.path.expanduser(cmd), os.X_OK)
    else:
        found = shutil.which(cmd) is not None
    if not found:
        return False
    if os.path.basename(cmd) == "flatpak":
        args = d.get("args") or []
        if "run" in args:
            app = next((a for a in args[args.index("run") + 1:] if not a.startswith("-")), None)
            if app:
                if app not in _flatpak_cache:
                    p = subprocess.run(["flatpak", "info", app], capture_output=True, timeout=30)
                    _flatpak_cache[app] = p.returncode == 0
                return _flatpak_cache[app]
    return True


# ---------------------------------------------------------------- shared between computers

def stamp(e: dict) -> str:
    return h([e["def"], bool(e.get("shared"))])


def restamp(master: dict) -> None:
    """Note the time of every local change to a server's def or shared flag."""
    now = time.time()
    for e in master["servers"].values():
        st = stamp(e)
        if e.get("stamp") != st:
            e["stamp"], e["updated"] = st, now


def _remotes() -> list[str]:
    return list(ss.load_config().get("mcp_shared_remotes") or [])


def _split(spec: str) -> tuple[str, str]:
    host, _, path = spec.partition(":")
    return host, path


def remote_read() -> tuple[str | None, dict]:
    """(spec that answered, contents) or (None, {}) when the NAS is not reachable."""
    for spec in _remotes():
        host, path = _split(spec)
        q = shlex.quote(path)
        try:
            p = subprocess.run(SSH + [host, f"if [ -f {q} ]; then cat {q}; else echo '{{}}'; fi"],
                               capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            continue
        if p.returncode == 0:
            return spec, json.loads(p.stdout or "{}")
    return None, {}


def remote_write(spec: str, data: dict) -> None:
    host, path = _split(spec)
    q, d = shlex.quote(path), shlex.quote(os.path.dirname(path))
    cmd = f"umask 077 && mkdir -p {d} && cat > {q}.tmp && mv -f {q}.tmp {q}"
    p = subprocess.run(SSH + [host, cmd], input=json.dumps(data, indent=2, sort_keys=True) + "\n",
                       capture_output=True, text=True, timeout=20)
    if p.returncode != 0:
        raise RuntimeError(f"writing shared MCP list on {host}: {p.stderr.strip()[:200]}")


def merge_shared(master: dict, remote: dict, host: str) -> tuple[list[str], bool]:
    """Merge the shared list into the master list and back; the newest change to
    each server wins. Returns (changes here, whether the shared list changed)."""
    R = remote.setdefault("servers", {})
    L = master["servers"]
    T = master.setdefault("removed", {})
    changes, dirty = [], False
    names = set(R) | {n for n, e in L.items() if e.get("was_shared")} | set(T)
    for n in sorted(names):
        r, e = R.get(n), L.get(n)
        rts = r["updated"] if r else -1.0
        if e is not None and e.get("was_shared"):
            state, lts = ("shared" if e.get("shared") else "unshared"), e.get("updated", 0.0)
        elif n in T and e is None:
            state, lts = "removed", T[n]
        else:
            state, lts = None, -1.0           # never shared from here
        if state and lts > rts:               # this computer has the newest change: publish it
            R[n] = {"state": state, "updated": lts, "by": host}
            if state == "shared":
                R[n]["def"] = e["def"]
            dirty = True
        elif r and rts > lts:                 # another computer has the newest change: take it
            by = r.get("by", "another computer")
            if r["state"] == "shared":
                if e is None:
                    L[n] = e = {"def": r["def"], "clients": list(CLIENTS)}
                    changes.append(f"{n}: shared from {by}, added")
                elif e["def"] != r["def"] or not e.get("shared"):
                    changes.append(f"{n}: updated from {by}")
                e["def"], e["shared"], e["was_shared"], e["shared_from"] = r["def"], True, True, by
                e["updated"] = rts
                e["stamp"] = stamp(e)
                T.pop(n, None)
            elif r["state"] == "unshared" and e is not None and e.get("was_shared"):
                if e.get("shared"):
                    changes.append(f"{n}: no longer shared ({by} stopped sharing it); kept here")
                e["shared"], e["updated"] = False, rts
                e["stamp"] = stamp(e)
            elif r["state"] == "removed":
                if e is not None and e.get("was_shared"):
                    L.pop(n)
                    changes.append(f"{n}: removed on {by}, removed here too")
                T[n] = rts
    return changes, dirty


def exchange_shared(master: dict) -> list[str]:
    if not _remotes():
        return []
    try:
        spec, remote = remote_read()
    except (OSError, ValueError) as e:
        ss.log(f"mcp: reading shared list failed: {e}", always=True)
        return []
    if spec is None:
        ss.log("mcp: shared store not reachable; shared MCP servers not exchanged")
        return []
    changes, dirty = merge_shared(master, remote, socket.gethostname())
    if dirty:
        try:
            remote_write(spec, remote)
        except (OSError, RuntimeError) as e:
            ss.log(f"mcp: {e}", always=True)
    return changes


# ---------------------------------------------------------------- edits (GUI / CLI)

def _edit(fn) -> list[str]:
    """Adopt pending app changes, edit the master list, then write it out
    (and to the shared store, for shared servers)."""
    share(remote=False)
    m = load_master()
    m.setdefault("removed", {})
    fn(m["servers"], m)
    save_master(m)
    return share()


def _tombstone(m: dict, name: str) -> None:
    """A shared server removed (or renamed) here is removed on the other computers too."""
    if m["servers"].get(name, {}).get("was_shared"):
        m["removed"][name] = time.time()


def set_clients(name: str, clients: list[str]) -> list[str]:
    bad = set(clients) - set(CLIENTS)
    if bad:
        raise ValueError(f"unknown app: {', '.join(bad)}")

    def f(s, m):
        s[name]["clients"] = [c for c in CLIENTS if c in clients]
    return _edit(f)


def set_shared(name: str, shared: bool) -> list[str]:
    if shared and not _remotes():
        raise ValueError(f"set mcp_shared_remotes in {ss.CONFIG_FILE} first (see config.example.json)")

    def f(s, m):
        s[name]["shared"] = bool(shared)
        if shared:
            s[name]["was_shared"] = True
            m["removed"].pop(name, None)
    return _edit(f)


def remove(name: str) -> list[str]:
    def f(s, m):
        _tombstone(m, name)
        s.pop(name)
    return _edit(f)


def rename(old: str, new: str) -> list[str]:
    def f(s, m):
        if new in s:
            raise ValueError(f"{new} already exists")
        _tombstone(m, old)
        s[new] = s.pop(old)
        if s[new].get("shared"):
            m["removed"].pop(new, None)
    return _edit(f)


def add(name: str, d: dict, clients: list[str] | None = None) -> list[str]:
    d = norm(d)
    if d["type"] == "stdio" and not d.get("command"):
        raise ValueError("a command server needs a command")
    if d["type"] in REMOTE_TYPES and not d.get("url"):
        raise ValueError("a remote server needs a url")

    def f(s, m):
        if name in s:
            raise ValueError(f"{name} already exists")
        s[name] = {"def": d, "clients": list(clients or CLIENTS)}
    return _edit(f)


MASK = "•••"
SECRET_FLAGS = ("--token", "--api-key", "--key", "--password", "--secret")


def secrets_of(d: dict) -> dict:
    """{slot: value} for every value that is hidden in the GUI."""
    out = {}
    for k, v in (d.get("headers") or {}).items():
        out[f"header {k}"] = v
    for k, v in (d.get("env") or {}).items():
        out[f"env {k}"] = v
    if d.get("url"):
        parts = d["url"].split("/", 3)
        if len(parts) > 3 and parts[3]:
            out["URL path"] = parts[3]
    args = d.get("args") or []
    for i, a in enumerate(args[:-1]):
        if a in SECRET_FLAGS:
            out[f"{a} value"] = args[i + 1]
    return out


def unmask(new: dict, old: dict) -> dict:
    """Put the old secret back wherever the edited def still says •••."""
    new = json.loads(json.dumps(new))
    for field in ("headers", "env"):
        for k, v in (new.get(field) or {}).items():
            if v == MASK:
                if k not in (old.get(field) or {}):
                    raise ValueError(f"give a value for {field[:-1] if field == 'headers' else 'env'} {k}")
                new[field][k] = old[field][k]
    if new.get("url") and f"/{MASK}" in new["url"]:
        path = secrets_of(old).get("URL path")
        if path is None:
            raise ValueError("the URL still has ••• in it; type the full URL")
        new["url"] = new["url"].replace(f"/{MASK}", "/" + path, 1)
    args = new.get("args") or []
    old_secrets = secrets_of(old)
    for i, a in enumerate(args):
        if a == MASK:
            flag = args[i - 1] if i else None
            if f"{flag} value" not in old_secrets:
                raise ValueError(f"argument {i + 1} is •••; type its value")
            args[i] = old_secrets[f"{flag} value"]
    return new


def lost_secrets(old: dict, new: dict) -> list[str]:
    """What an edit would throw away: secrets removed or replaced."""
    o, n = secrets_of(old), secrets_of(new)
    out = []
    for slot, v in o.items():
        if slot not in n:
            out.append(f"{slot} (removed)")
        elif n[slot] != v:
            out.append(f"{slot} (replaced)")
    return out


def edit(old_name: str, new_name: str, d: dict, confirm: bool = False) -> dict:
    """Change a server's name and/or definition. Without confirm, an edit that
    removes or replaces a secret is not saved and the lost slots are returned."""
    m = load_master() or {"servers": {}}
    if old_name not in m["servers"]:
        raise ValueError(f"no server named {old_name}")
    if new_name != old_name and new_name in m["servers"]:
        raise ValueError(f"{new_name} already exists")
    old = m["servers"][old_name]["def"]
    new = norm(unmask(d, old))
    if new["type"] == "stdio" and not new.get("command"):
        raise ValueError("a command server needs a command")
    if new["type"] in REMOTE_TYPES and not new.get("url"):
        raise ValueError("a URL server needs a URL")
    lost = lost_secrets(old, new)
    if lost and not confirm:
        return {"saved": False, "lost": lost}

    def f(s, m):
        if new_name != old_name:
            _tombstone(m, old_name)
            if s[old_name].get("shared"):
                m["removed"].pop(new_name, None)
        entry = s.pop(old_name)
        entry["def"] = new
        s[new_name] = entry
    _edit(f)
    return {"saved": True, "lost": lost}


def redact(d: dict) -> dict:
    """A def safe to show: header values, env values and URL paths hidden."""
    out = dict(d)
    if out.get("headers"):
        out["headers"] = {k: MASK for k in out["headers"]}
    if out.get("env"):
        out["env"] = {k: MASK for k in out["env"]}
    if out.get("url"):
        parts = out["url"].split("/", 3)
        out["url"] = "/".join(parts[:3]) + (f"/{MASK}" if len(parts) > 3 and parts[3] else "")
    if out.get("args"):
        args, hide = [], False
        for a in out["args"]:
            args.append(MASK if hide else a)
            hide = a in SECRET_FLAGS
        out["args"] = args
    return out


def listing() -> dict:
    """For the GUI and `claude-setup-sync mcp`: every server, redacted, and where it is."""
    m = load_master() or {"servers": {}}
    present = {c: read_client(c) for c in CLIENTS}
    rows = []
    for name, s in sorted(m["servers"].items()):
        rows.append({
            "name": name,
            "type": s["def"]["type"],
            "def": redact(s["def"]),
            "secrets": sorted(secrets_of(s["def"])),
            "clients": s["clients"],
            "present": [c for c in CLIENTS if present[c] is not None and name in present[c]],
            "shared": bool(s.get("shared")),
            "shared_from": s.get("shared_from"),
            "installed": installed_here(s["def"]),
        })
    import socket
    return {"servers": rows, "host": socket.gethostname(), "sharing": bool(_remotes()),
            "apps": [{"id": c, "label": CLIENT_LABELS[c], "installed": present[c] is not None}
                     for c in CLIENTS]}
