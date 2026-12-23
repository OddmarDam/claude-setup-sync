"""Web GUI for claude-setup-sync: `claude-setup-sync gui` opens it in the browser.

Serves one page on 127.0.0.1 and a small JSON API. Every API call needs the
per-launch token that is baked into the page, and the Host header must be
127.0.0.1/localhost, so other web pages cannot drive it.
"""
from __future__ import annotations

import io
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import setup_sync as ss
import mcp_share

GUI_FILE = ss.STATE_DIR / "gui.json"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_UPLOAD = 50 * 1024 * 1024
MAX_UNZIPPED = 200 * 1024 * 1024
IDLE_EXIT_SECONDS = 45


# ---------------------------------------------------------------- data

def frontmatter(skill_md: Path) -> dict:
    """name and description from a SKILL.md's YAML front matter (simple parser)."""
    out = {}
    try:
        lines = skill_md.read_text(errors="replace").splitlines()
    except OSError:
        return out
    if not lines or lines[0].strip() != "---":
        return out
    i = 1
    while i < len(lines) and lines[i].strip() != "---":
        m = re.match(r"^(name|description):\s*(.*)$", lines[i])
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val in (">", "|", ">-", "|-", ""):
                parts = []
                while i + 1 < len(lines) and (lines[i + 1].startswith((" ", "\t")) or not lines[i + 1].strip()):
                    i += 1
                    parts.append(lines[i].strip())
                val = " ".join(p for p in parts if p)
            out[key] = val.strip("\"'")
        i += 1
    return out


def base_state() -> dict:
    try:
        return json.loads(ss.BASE_FILE.read_text())
    except (OSError, ValueError):
        return {"skills": {}, "plugins": {"marketplaces": {}, "plugins": {}}}


def list_skills() -> list[dict]:
    cfg = ss.load_config()
    ignore = set(cfg["ignore_skills"])
    base = base_state()["skills"]
    local = ss.read_skills(ss.LOCAL_ROOTS, ignore)
    out = []
    for name, value in local.items():
        d = ss.skill_dir(ss.LOCAL_ROOTS, name)
        fm = frontmatter(d / "SKILL.md")
        bv = base.get(name)
        bv = bv if bv is None or ":" in bv else bv + ":1"
        out.append({
            "name": name,
            "title": fm.get("name", name),
            "description": fm.get("description", ""),
            "enabled": ss.is_enabled(value),
            "symlink": d.is_symlink(),
            "path": str(d),
            "synced": bv == value,
        })
    out.sort(key=lambda s: s["name"].lower())
    return out


def list_account_skills() -> list[dict]:
    out = []
    root = ss.SKILLS_DIR / "synced"
    for manifest in root.glob("*/manifest.json"):
        try:
            for sk in json.loads(manifest.read_text()).get("skills", []):
                out.append({"name": sk.get("name", sk.get("skillId", "?")),
                            "description": sk.get("description", "")})
        except (OSError, ValueError):
            pass
    out.sort(key=lambda s: s["name"].lower())
    return out


def plugin_description(install_path: str | None) -> str:
    if not install_path:
        return ""
    for rel in (".claude-plugin/plugin.json", "plugin.json"):
        f = Path(install_path) / rel
        if f.exists():
            try:
                return json.loads(f.read_text()).get("description", "")
            except (OSError, ValueError):
                return ""
    return ""


def list_plugins() -> dict:
    cfg = ss.load_config()
    ignore = set(cfg["ignore_plugins"])
    base = base_state()["plugins"]["plugins"]
    raw = json.loads(ss.claude("plugin", "list", "--json").stdout or "[]")
    mine, account = [], []
    for p in raw:
        pid = p["id"]
        item = {"id": pid, "name": pid.split("@")[0], "marketplace": pid.split("@")[-1],
                "enabled": bool(p.get("enabled")), "version": p.get("version", ""),
                "description": plugin_description(p.get("installPath"))}
        if p.get("scope") == "user" and not pid.endswith(ss.SKIP_PLUGIN_SUFFIXES):
            item["synced"] = pid in ignore or base.get(pid) == {"enabled": item["enabled"]}
            item["ignored"] = pid in ignore
            mine.append(item)
        else:
            item["scope"] = p.get("scope", "")
            account.append(item)
    mine.sort(key=lambda x: x["id"])
    account.sort(key=lambda x: x["id"])
    return {"plugins": mine, "account_plugins": account}


def list_marketplaces() -> list[dict]:
    raw = json.loads(ss.claude("plugin", "marketplace", "list", "--json").stdout or "[]")
    return [{"name": m["name"], "source": m.get("repo") or m.get("url") or m.get("path") or "",
             "protected": m["name"] in ss.PROTECTED_MARKETPLACES} for m in raw]


_available_cache: dict = {"t": 0.0, "items": []}


def search_available(query: str, limit: int = 60) -> list[dict]:
    if time.time() - _available_cache["t"] > 600 or not _available_cache["items"]:
        data = json.loads(ss.claude("plugin", "list", "--available", "--json").stdout or "{}")
        _available_cache["items"] = data.get("available", [])
        _available_cache["t"] = time.time()
    installed = {p["id"] for p in json.loads(ss.claude("plugin", "list", "--json").stdout or "[]")}
    q = query.lower().strip()
    hits = []
    for a in _available_cache["items"]:
        hay = f"{a.get('name', '')} {a.get('description', '')} {a.get('marketplaceName', '')}".lower()
        if q and q not in hay:
            continue
        hits.append({"id": a["pluginId"], "name": a.get("name", ""), "description": a.get("description", ""),
                     "marketplace": a.get("marketplaceName", ""), "installs": a.get("installCount", 0),
                     "installed": a["pluginId"] in installed})
    hits.sort(key=lambda h: (q not in h["name"].lower(), -(h["installs"] or 0)))
    return hits[:limit]


def log_tail(lines: int = 60) -> list[str]:
    try:
        return ss.LOG_FILE.read_text().splitlines()[-lines:]
    except OSError:
        return []


# ---------------------------------------------------------------- background sync

class SyncWorker:
    def __init__(self):
        self.event = threading.Event()
        self.running = False
        self.retry_failed = False
        self.last_time: float | None = None
        self.last_error: str | None = None
        threading.Thread(target=self._loop, daemon=True).start()

    def request(self, retry_failed: bool = False):
        if retry_failed:
            self.retry_failed = True
        self.event.set()

    def _loop(self):
        while True:
            self.event.wait()
            time.sleep(1.0)            # gather a burst of clicks into one sync
            self.event.clear()
            retry, self.retry_failed = self.retry_failed, False
            self.running = True
            try:
                with ss.SyncLock(blocking=True):
                    ss.sync(retry_failed=retry)
                self.last_error = None
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                ss.log(f"ERROR (gui sync): {e}")
            finally:
                self.running = False
                self.last_time = time.time()

    def status(self) -> dict:
        last = None
        for line in reversed(log_tail(200)):
            if " synced: " in line or line.endswith(" in sync") or " in sync except " in line or "ERROR" in line \
                    or "not reachable; nothing done" in line:
                last = line
                break
        failed = [{"name": n, "error": f["error"]} for n, f in ss.read_failed().items()]
        # Also given as "error", so a native window built before "failed" existed shows it.
        error = self.last_error or "; ".join(f"{f['name']}: {f['error']}" for f in failed) or None
        return {"running": self.running, "error": error, "sync_error": self.last_error,
                "failed": failed, "last_line": last}


# ---------------------------------------------------------------- actions

def _check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name) or name in ss.SKIP_SKILL_DIRS:
        raise ValueError(f"not a valid skill name: {name!r}")
    return name


def skill_toggle(name: str, enabled: bool) -> str:
    with ss.SyncLock(blocking=True):
        ss.set_skill_enabled(_check_name(name), bool(enabled))
    return f"{name} {'enabled' if enabled else 'disabled'}"


def skill_remove(name: str) -> str:
    _check_name(name)
    with ss.SyncLock(blocking=True):
        kept = ss.stash_local(name, "removed")
        ss.remove_skill(ss.LOCAL_ROOTS, name)
    return f"{name} removed (copy kept in {kept})"


def _find_skill_root(folder: Path) -> Path:
    if (folder / "SKILL.md").exists():
        return folder
    subs = [d for d in folder.iterdir() if d.is_dir() and not d.name.startswith((".", "__MACOSX"))]
    if len(subs) == 1 and (subs[0] / "SKILL.md").exists():
        return subs[0]
    raise ValueError("no SKILL.md found at the top of it")


def _install_skill_folder(src: Path, fallback_name: str) -> str:
    root = _find_skill_root(src)
    name = frontmatter(root / "SKILL.md").get("name") or (root.name if root != src else fallback_name)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    _check_name(name)
    if ss.skill_dir(ss.LOCAL_ROOTS, name) is not None:
        raise ValueError(f"a skill named {name} already exists; remove it first")
    with ss.SyncLock(blocking=True):
        ss.place_skill(root, ss.LOCAL_ROOTS, name, True)
    return name


def _safe_extract(data: bytes, dest: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        total = 0
        for info in z.infolist():
            p = Path(info.filename)
            if p.is_absolute() or ".." in p.parts:
                raise ValueError(f"unsafe path in archive: {info.filename}")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"archive contains a symlink: {info.filename}")
            total += info.file_size
            if total > MAX_UNZIPPED:
                raise ValueError("archive is too large")
        z.extractall(dest)


def skill_upload(data: bytes, filename: str) -> str:
    if len(data) > MAX_UPLOAD:
        raise ValueError("file is too large")
    with tempfile.TemporaryDirectory(dir=ss.STATE_DIR) as tmp:
        _safe_extract(data, Path(tmp))
        stem = Path(filename or "skill").stem
        return f"added skill {_install_skill_folder(Path(tmp), stem)}"


def skill_import(path: str) -> str:
    p = Path(os.path.expanduser(path.strip()))
    if p.is_dir():
        return f"added skill {_install_skill_folder(p, p.name)}"
    if p.is_file() and p.suffix.lower() in (".zip", ".skill"):
        return skill_upload(p.read_bytes(), p.name)
    raise ValueError(f"{p} is not a folder or a .zip/.skill file")


def skill_new(name: str, description: str) -> str:
    _check_name(name)
    if ss.skill_dir(ss.LOCAL_ROOTS, name) is not None:
        raise ValueError(f"a skill named {name} already exists")
    desc = " ".join((description or "").split()) or "Describe when Claude should use this skill."
    d = ss.SKILLS_DIR / name
    with ss.SyncLock(blocking=True):
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\nWrite the instructions here.\n")
    open_path(d / "SKILL.md")
    return f"created skill {name}"


def skill_read(name: str) -> str:
    d = ss.skill_dir(ss.LOCAL_ROOTS, _check_name(name))
    if d is None:
        raise ValueError(f"no skill named {name}")
    return (d / "SKILL.md").read_text(errors="replace")


def open_path(p: Path) -> None:
    if sys.platform.startswith("linux"):
        cmd = ["xdg-open", str(p)]
    elif sys.platform == "darwin":
        cmd = ["open", str(p)]
    else:
        os.startfile(str(p))  # type: ignore[attr-defined]
        return
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _cli(*args: str) -> str:
    with ss.SyncLock(blocking=True):
        p = ss.claude(*args, check=False)
    msg = " ".join((p.stdout.strip() or p.stderr.strip()).split())[:400]
    if p.returncode != 0:
        raise RuntimeError(msg or f"claude {' '.join(args)} failed")
    return msg


def plugin_action(action: str, pid: str) -> str:
    if not isinstance(pid, str) or not re.match(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+$", pid):
        raise ValueError(f"not a plugin id: {pid!r}")
    if pid.endswith(ss.SKIP_PLUGIN_SUFFIXES):
        raise ValueError("plugins from your claude.ai account are managed in claude.ai")
    if action not in ("install", "uninstall", "enable", "disable", "update"):
        raise ValueError(f"unknown action {action}")
    _available_cache["t"] = 0 if action in ("install", "uninstall") else _available_cache["t"]
    return _cli("plugin", action, pid) or f"{action} {pid}: done"


def marketplace_action(action: str, value: str) -> str:
    value = (value or "").strip()
    if not value or value.startswith("-"):
        raise ValueError("give a GitHub owner/repo, a git URL or a path")
    if action == "remove" and value in ss.PROTECTED_MARKETPLACES:
        raise ValueError(f"{value} is never removed")
    if action not in ("add", "remove"):
        raise ValueError(f"unknown action {action}")
    _available_cache["t"] = 0
    return _cli("plugin", "marketplace", action, value) or f"marketplace {action} {value}: done"


def _pairs(text: str, sep: str, what: str) -> dict:
    out = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        k, ok, v = line.partition(sep)
        if not ok or not k.strip():
            raise ValueError(f"{what} line must look like Name{sep}value: {line.strip()[:40]}")
        out[k.strip()] = v.strip()
    return out


def mcp_def_from_form(body: dict) -> dict:
    if body.get("kind") == "url":
        d = {"type": body.get("transport") or "http", "url": (body.get("url") or "").strip()}
        hdrs = _pairs(body.get("headers") or body.get("header") or "", ":", "header")
        if hdrs:
            d["headers"] = hdrs
        return d
    import shlex
    parts = shlex.split(body.get("command") or "")
    if not parts:
        raise ValueError("give the command that starts the server")
    d = {"type": "stdio", "command": parts[0], "args": parts[1:]}
    env = _pairs(body.get("env") or "", "=", "env")
    if env:
        d["env"] = env
    return d


def mcp_action(body: dict):
    action, name = body.get("action", ""), body.get("name", "")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError("name: letters, digits, . _ - only")
    with ss.SyncLock(blocking=True):
        if action == "clients":
            mcp_share.set_clients(name, list(body.get("clients") or []))
            return f"{name}: updated"
        if action == "share":
            mcp_share.set_shared(name, bool(body.get("shared")))
            return f"{name}: " + ("shared with your other computers" if body.get("shared")
                                  else "no longer shared; the other computers keep their copy")
        if action == "remove":
            mcp_share.remove(name)
            return f"{name}: removed from every app"
        if action == "add":
            mcp_share.add(name, mcp_def_from_form(body))
            return f"{name}: added to every app"
        if action == "edit":
            new_name = body.get("new_name") or name
            if not NAME_RE.match(new_name):
                raise ValueError("name: letters, digits, . _ - only")
            r = mcp_share.edit(name, new_name, mcp_def_from_form(body), confirm=bool(body.get("confirm")))
            if not r["saved"]:
                return {"needs_confirm": True, "lost": r["lost"]}
            return f"{new_name}: saved in every app" + (" (old token kept in backups)" if r["lost"] else "")
    raise ValueError(f"unknown action {action}")


# ---------------------------------------------------------------- HTTP

class App:
    def __init__(self, token: str, auto_exit: bool):
        self.token = token
        self.auto_exit = auto_exit
        self.last_ping = time.time()
        self.worker = SyncWorker()


def make_handler(app: App, port_ref: list):
    class Handler(BaseHTTPRequestHandler):
        server_version = "claude-setup-sync-gui"

        def log_message(self, *a):  # quiet
            pass

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            return host in (f"127.0.0.1:{port_ref[0]}", f"localhost:{port_ref[0]}")

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            path = self.path.split("?")[0]
            if path == "/":
                html = PAGE.replace("__TOKEN__", app.token)
                return self._send(200, html.encode(), "text/html; charset=utf-8")
            return self._api("GET")

        def do_POST(self):
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            return self._api("POST")

        def _api(self, method: str):
            if not secrets.compare_digest(self.headers.get("X-Token", ""), app.token):
                return self._json({"error": "bad token"}, 403)
            path, _, qs = self.path.partition("?")
            params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_UPLOAD:
                return self._json({"error": "too large"}, 413)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) if raw and path != "/api/skill/upload" else {}
                result = self._route(method, path, body, raw, params)
                return self._json(result)
            except (ValueError, RuntimeError, OSError) as e:
                return self._json({"error": str(e)}, 400)

        def _route(self, method, path, body, raw, params):
            w = app.worker
            if path == "/api/ping":
                app.last_ping = time.time()
                return {"ok": True, "sync": w.status()}
            if method == "GET" and path == "/api/skills":
                return {"skills": list_skills(), "account_skills": list_account_skills()}
            if method == "GET" and path == "/api/plugins":
                return list_plugins()
            if method == "GET" and path == "/api/marketplaces":
                return {"marketplaces": list_marketplaces()}
            if method == "GET" and path == "/api/available":
                from urllib.parse import unquote_plus
                return {"results": search_available(unquote_plus(params.get("q", "")))}
            if method == "GET" and path == "/api/skill/read":
                from urllib.parse import unquote_plus
                return {"text": skill_read(unquote_plus(params.get("name", "")))}
            if method == "GET" and path == "/api/mcp":
                return mcp_share.listing()
            if method == "POST" and path == "/api/mcp":
                r = mcp_action(body)
                return r if isinstance(r, dict) else {"message": r}
            if method == "GET" and path == "/api/rules":
                import rules_share
                return rules_share.listing()
            if method == "POST" and path == "/api/rules":
                import rules_share
                return rules_share.act(body)
            if method == "GET" and path == "/api/memory":
                import memory_share
                d = memory_share.status()
                d["log"] = [l for l in log_tail(300) if " memory: " in l][-15:]
                return d
            if method == "POST" and path == "/api/memory":
                import memory_share
                action = body.get("action")
                if action == "open-backups":
                    memory_share.BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
                    open_path(memory_share.BACKUP_ROOT)
                    return {"message": "opened the backup folder"}
                if action not in ("sync", "preview"):
                    raise ValueError("unknown action")
                if not ss.load_config().get("memory_remotes"):
                    raise ValueError("memory_remotes is not set in config.json")
                with ss.SyncLock(blocking=True):
                    changes = memory_share.run_sync(dry_run=action == "preview")
                if action == "sync":
                    for c in changes:
                        ss.log(f"memory: {c}")
                return {"changes": changes, "preview": action == "preview",
                        "message": "" if action == "preview" else
                        (f"memory synced: {len(changes)} change(s)" if changes else "memory already in step")}
            if method == "GET" and path == "/api/sync":
                cfg = ss.load_config()
                flat = [u for g in cfg["remotes"] for u in (g if isinstance(g, list) else [g])]
                return {"remotes": flat, "branch": cfg["branch"], "log": log_tail(), "status": w.status()}
            if method != "POST":
                raise ValueError("not found")
            msg = None
            if path == "/api/sync":
                w.request(retry_failed=True)
                return {"message": "sync started"}
            if path == "/api/skill/toggle":
                msg = skill_toggle(body.get("name"), body.get("enabled"))
            elif path == "/api/skill/remove":
                msg = skill_remove(body.get("name"))
            elif path == "/api/skill/open":
                d = ss.skill_dir(ss.LOCAL_ROOTS, _check_name(body.get("name")))
                if d is None:
                    raise ValueError("no such skill")
                open_path(d)
                return {"message": f"opened {d}"}
            elif path == "/api/skill/import":
                msg = skill_import(body.get("path", ""))
            elif path == "/api/skill/upload":
                from urllib.parse import unquote
                msg = skill_upload(raw, unquote(self.headers.get("X-Filename", "skill.zip")))
            elif path == "/api/skill/new":
                msg = skill_new(body.get("name", ""), body.get("description", ""))
            elif path == "/api/plugin":
                msg = plugin_action(body.get("action", ""), body.get("id", ""))
            elif path == "/api/marketplace":
                msg = marketplace_action(body.get("action", ""), body.get("value", ""))
            else:
                raise ValueError("not found")
            w.request()
            return {"message": msg}

    return Handler


def _existing_gui() -> str | None:
    """URL of a GUI that is already running, if any."""
    try:
        info = json.loads(GUI_FILE.read_text())
        req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/ping", method="POST",
                                     headers={"X-Token": info["token"]})
        with urllib.request.urlopen(req, timeout=2) as r:
            if r.status == 200:
                return f"http://127.0.0.1:{info['port']}/"
    except Exception:  # noqa: BLE001
        pass
    return None


def serve(port: int = 0, open_browser: bool = True) -> int:
    ss.VERBOSE = False
    url = _existing_gui()
    if url:
        print(f"Claude Setup is already running: {url}")
        if open_browser:
            webbrowser.open(url)
        return 0
    token = secrets.token_urlsafe(24)
    app = App(token, auto_exit=open_browser)
    port_ref = [0]
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app, port_ref))
    port_ref[0] = httpd.server_address[1]
    url = f"http://127.0.0.1:{port_ref[0]}/"
    ss.STATE_DIR.mkdir(parents=True, exist_ok=True)
    GUI_FILE.write_text(json.dumps({"port": port_ref[0], "token": token}))
    os.chmod(GUI_FILE, 0o600)
    print(f"Claude Setup: {url}  (Ctrl+C to stop)")

    if app.auto_exit:
        def watchdog():
            while True:
                time.sleep(5)
                if time.time() - app.last_ping > IDLE_EXIT_SECONDS and not app.worker.running:
                    httpd.shutdown()
                    return
        threading.Thread(target=watchdog, daemon=True).start()
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        try:
            GUI_FILE.unlink()
        except OSError:
            pass
    return 0


PAGE = (Path(__file__).resolve().parent / "gui.html").read_text() if (Path(__file__).resolve().parent / "gui.html").exists() else "gui.html missing"
