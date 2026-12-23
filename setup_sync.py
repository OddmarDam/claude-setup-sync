#!/usr/bin/env python3
"""claude-setup-sync: keep your Claude setup (skills, plugins, MCP servers) the same on every computer.

The library is a git repo on the NAS. It holds
    skills/<name>/...   copies of ~/.claude/skills/<name>
    plugins.json        marketplaces and plugins (with their on/off state)

Each run compares three states per skill or plugin: the last sync on this
computer (base), this computer now (local) and the library (remote).
Whatever changed since the last sync wins; adds, edits and removals go
both ways. If both sides changed the same skill, the library wins and the
local copy is kept under ~/.local/state/claude-setup-sync/conflicts/.

Skills and plugins that come from the claude.ai account (skills/synced,
@synced, @builtin) already sync through the account and are left alone.

MCP servers are shared between the Claude apps on this computer (mcp_share.py).
Claude's memory is shared between computers through a NAS-only store (memory_share.py).

Standard library only. Run `claude-setup-sync --help`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", HOME / ".claude"))
SKILLS_DIR = CLAUDE_DIR / "skills"
# Disabled skills live here: Claude Code does not load them, claude-setup-sync still syncs them.
DISABLED_DIR = CLAUDE_DIR / "skills-disabled"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "claude-setup-sync"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "claude-setup-sync"
CONFIG_FILE = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "claude-setup-sync/config.json"
LIBRARY = DATA_DIR / "library"
# Until 2026-12 the tool was called skill-sync; its folders are moved on first run.
OLD_DIRS = [
    (Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "skill-sync", DATA_DIR),
    (Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "skill-sync", STATE_DIR),
    (Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "skill-sync", CONFIG_FILE.parent),
]
BASE_FILE = STATE_DIR / "base.json"
LOG_FILE = STATE_DIR / "sync.log"
# Plugin and marketplace commands that failed on this computer in the last sync.
FAILED_FILE = STATE_DIR / "failed.json"
RETRY_HOURS = 24

DEFAULT_CONFIG = {
    # Branch of the repo that holds the library (the tool's code is on main).
    "branch": "library",
    # Git repos that hold the library, set in config.json (see
    # config.example.json). Every reachable remote is fetched, merged and pushed
    # to, so they all stay the same. An entry that is a list holds alternative
    # URLs for one repo (e.g. a NAS on the LAN and over a VPN): the first that
    # answers is used. A normal (non-bare) repo with the library branch checked
    # out works too (receive.denyCurrentBranch=updateInstead), so the files can
    # be browsed there.
    "remotes": [],
    # Where MCP servers ticked "Share with my other computers" are kept:
    # "user@host:/path/file.json" over SSH, alternatives first-that-answers.
    # Empty: sharing between computers is off.
    "mcp_shared_remotes": [],
    # Where Claude's memory (CLAUDE.md and projects/*/memory) is kept:
    # "user@host:/path/to/folder" over SSH, alternatives first-that-answers.
    # It holds personal details, so it is never put in git. Empty: memory not synced.
    "memory_remotes": [],
    # Folders whose sub-folders are indexed as projects for the `my-projects`
    # skill (index file: ~/.local/share/claude-setup-sync/project-index.md),
    # and single extra repos outside them.
    "project_roots": ["~/dev"],
    "project_extra": [],
    # Skill folder names never synced (besides "synced" and dot-folders).
    "ignore_skills": [],
    # Plugin ids never synced.
    "ignore_plugins": [],
}

SKIP_SKILL_DIRS = {"synced"}          # claude.ai account sync owns this
SKIP_PLUGIN_SUFFIXES = ("@synced", "@builtin", "@skills-dir")
PROTECTED_MARKETPLACES = {"claude-plugins-official"}
SKIP_FILES = {".git", "__pycache__", ".DS_Store", "Thumbs.db", "desktop.ini", "@eaDir", "#recycle"}
LIBRARY_GITIGNORE = "".join(f"{n}\n" for n in sorted(SKIP_FILES - {".git"}))

VERBOSE = False


# ---------------------------------------------------------------- helpers

def log(msg: str, *, always: bool = False) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as f:
        f.write(line + "\n")
    if VERBOSE or always:
        print(msg)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text()))
    return cfg


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True,
        env: dict | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.update(env or {})
    p = subprocess.run(cmd, cwd=cwd, env=full_env, capture_output=True, text=True,
                       timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed ({p.returncode}): {p.stderr.strip() or p.stdout.strip()}")
    return p


GIT_ENV = {"GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=5 -o LogLevel=ERROR",
           "GIT_TERMINAL_PROMPT": "0"}


def git(*args: str, check: bool = True, timeout: int = 60) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd=LIBRARY, check=check, env=GIT_ENV, timeout=timeout)


def find_claude() -> str:
    found = shutil.which("claude")
    if found:
        return found
    for cand in (HOME / ".local/bin/claude", HOME / ".claude/local/claude",
                 HOME / ".npm-global/bin/claude", Path("/usr/local/bin/claude")):
        if cand.exists():
            return str(cand)
    raise RuntimeError("claude CLI not found on PATH")


def claude(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return run([find_claude(), *args], check=check, timeout=300)


# ---------------------------------------------------------------- skills

def dir_hash(path: Path) -> str:
    """Content hash of a skill folder: relative paths, bytes and exec bit."""
    h = hashlib.sha256()
    for root, dirs, files in os.walk(path, followlinks=True):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_FILES)
        for name in sorted(files):
            if name in SKIP_FILES:
                continue
            fp = Path(root) / name
            rel = fp.relative_to(path).as_posix()
            h.update(rel.encode() + b"\0")
            h.update(b"x" if os.access(fp, os.X_OK) else b"-")
            h.update(fp.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


# A skill's sync value is "<content hash>:1" (enabled) or "<content hash>:0" (disabled).
# Roots are (enabled folder, disabled folder), on this computer or in the library.
LOCAL_ROOTS = (SKILLS_DIR, DISABLED_DIR)
LIBRARY_ROOTS = (LIBRARY / "skills", LIBRARY / "skills-disabled")


def skill_folders(root: Path, ignore: set[str] = frozenset()):
    if not root.is_dir():
        return
    for d in sorted(root.iterdir()):
        if (d.is_dir() and not d.name.startswith(".") and d.name not in SKIP_SKILL_DIRS
                and d.name not in ignore and (d / "SKILL.md").exists()):
            yield d


def read_skills(roots: tuple[Path, Path], ignore: set[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for d in skill_folders(roots[1], ignore):
        out[d.name] = dir_hash(d) + ":0"
    for d in skill_folders(roots[0], ignore):   # enabled wins if both exist
        out[d.name] = dir_hash(d) + ":1"
    return out


def skill_dir(roots: tuple[Path, Path], name: str) -> Path | None:
    for root in roots:
        if (root / name).is_dir() or (root / name).is_symlink():
            return root / name
    return None


def is_enabled(value: str) -> bool:
    return value.endswith(":1")


def remove_skill(roots: tuple[Path, Path], name: str) -> None:
    for root in roots:
        d = root / name
        if d.is_symlink() or d.is_file():
            d.unlink()
        elif d.exists():
            shutil.rmtree(d)


def place_skill(src: Path, roots: tuple[Path, Path], name: str, enabled: bool) -> None:
    """Put a copy of src at roots[enabled]/name and remove the other one."""
    target = roots[0 if enabled else 1] / name
    other = roots[1 if enabled else 0] / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() != target.resolve() or not target.exists():
        copy_skill(src, target)
    if other.is_symlink() or other.exists():
        remove_skill((other.parent,), name)


def set_skill_enabled(name: str, enabled: bool) -> None:
    """Move a skill on this computer between skills/ and skills-disabled/."""
    cur = skill_dir(LOCAL_ROOTS, name)
    if cur is None:
        raise RuntimeError(f"no skill named {name}")
    target = LOCAL_ROOTS[0 if enabled else 1] / name
    if cur == target:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise RuntimeError(f"{target} already exists")
    os.rename(cur, target)


def copy_skill(src: Path, dst: Path) -> None:
    tmp = dst.parent / f".{dst.name}.claude-setup-sync-tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    shutil.copytree(src, tmp, symlinks=False,
                    ignore=shutil.ignore_patterns(*SKIP_FILES))
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.exists():
        shutil.rmtree(dst)
    tmp.rename(dst)


def stash_local(name: str, kind: str) -> Path | None:
    """Keep a copy of a local skill before it is replaced or removed."""
    src = skill_dir(LOCAL_ROOTS, name)
    if src is None:
        return None
    dest = STATE_DIR / kind / f"{name}-{dt.datetime.now():%Y%m%d-%H%M%S}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest, symlinks=True)
    return dest


# ---------------------------------------------------------------- plugins

def read_local_plugins(ignore: set[str]) -> dict:
    mkts = json.loads(claude("plugin", "marketplace", "list", "--json").stdout or "[]")
    plugins = json.loads(claude("plugin", "list", "--json").stdout or "[]")
    out_m = {}
    for m in mkts:
        src = {k: m[k] for k in ("source", "repo", "url", "path", "ref") if k in m}
        out_m[m["name"]] = src
    out_p = {}
    for p in plugins:
        pid = p["id"]
        if (p.get("scope") != "user" or pid.endswith(SKIP_PLUGIN_SUFFIXES)
                or pid in ignore):
            continue
        out_p[pid] = {"enabled": bool(p.get("enabled"))}
    return {"marketplaces": out_m, "plugins": out_p}


def marketplace_arg(src: dict) -> str:
    for key in ("repo", "url", "path"):
        if src.get(key):
            return src[key]
    raise RuntimeError(f"cannot add marketplace from {src}")


# ---------------------------------------------------------------- 3-way merge

def merge(base: dict, local: dict, remote: dict, label: str):
    """Yield (key, action, value). action: to_remote | to_local | conflict."""
    for key in sorted(set(base) | set(local) | set(remote)):
        b, l, r = base.get(key), local.get(key), remote.get(key)
        if l == r:
            continue
        if l == b:
            yield key, "to_local", r
        elif r == b:
            yield key, "to_remote", l
        elif l is None:                 # removed here, changed there: keep it
            yield key, "to_local", r
        elif r is None:                 # changed here, removed there: keep it
            yield key, "to_remote", l
        else:                           # both changed: library wins
            yield key, "conflict", r


# ---------------------------------------------------------------- library repo

def commit_edits_on_server(url: str, branch: str) -> None:
    """Edits made straight in the NAS library folder (e.g. over Samba) are
    committed there, so they sync like any other change and do not block pushes.
    Only for ssh remotes given by absolute path (a repo with a working tree)."""
    if ":" not in url:
        return
    host, path = url.split(":", 1)
    if not path.startswith("/"):
        return
    script = (f"cd {shlex.quote(path)} 2>/dev/null"
              f" && [ \"$(git symbolic-ref -q --short HEAD)\" = {shlex.quote(branch)} ]"
              " && git rev-parse -q --verify HEAD >/dev/null"
              " && git add -A && { git diff --cached --quiet || git -c user.name=claude-setup-sync"
              " -c user.email=claude-setup-sync@nas commit -q -m 'edited in the library folder'; }")
    p = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR",
             host, script], check=False, timeout=60)
    if p.returncode != 0 and p.stderr.strip():
        log(f"could not commit library-folder edits: {' '.join(p.stderr.split())[:200]}")


def fetch_all(groups: list, branch: str) -> list[tuple[str, str, bool]]:
    """Fetch the library branch from every reachable remote.
    Returns [(ref name, url, has_branch)] for the reachable ones."""
    if not (LIBRARY / ".git").exists():
        LIBRARY.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "-q", "-b", branch], cwd=LIBRARY)
    reachable = []
    for i, group in enumerate(groups):
        for url in (group if isinstance(group, list) else [group]):
            p = git("ls-remote", "--heads", url, branch, check=False, timeout=30)
            if p.returncode != 0:
                log(f"remote {url} not reachable: {' '.join(p.stderr.split())[:200]}")
                if VERBOSE:
                    print(f"remote {url} not reachable")
                continue
            name = f"r{i}"
            has = bool(p.stdout.strip())
            if has:
                commit_edits_on_server(url, branch)
                git("fetch", "-q", url, f"+refs/heads/{branch}:refs/remotes/{name}/{branch}", timeout=120)
            reachable.append((name, url, has))
            break
    return reachable


def prepare_library(reachable: list, branch: str) -> bool:
    """Check out the first remote's branch and merge the others into it
    (on a clash the earlier remote in the list wins). Returns True if any
    remote already had the branch."""
    refs = [f"refs/remotes/{n}/{branch}" for n, _, has in reachable if has]
    if not refs:
        shutil.rmtree(LIBRARY / ".git")
        run(["git", "init", "-q", "-b", branch], cwd=LIBRARY)
        git("clean", "-q", "-fdx")
        return False
    git("checkout", "-q", "-B", branch, refs[0])
    git("reset", "-q", "--hard", refs[0])
    git("clean", "-q", "-fdx")
    for ref in refs[1:]:
        p = git("-c", "user.name=claude-setup-sync", "-c", "user.email=claude-setup-sync@localhost",
                "merge", "-q", "--no-edit", "--allow-unrelated-histories", "-X", "ours", ref, check=False)
        if p.returncode != 0:
            git("merge", "--abort", check=False)
            log(f"could not merge {ref}: {' '.join((p.stderr or p.stdout).split())[:200]}", always=True)
    return True


def push_all(reachable: list, branch: str) -> None:
    """Push the library branch to every reachable remote that is behind.
    Raises if none of them took it."""
    head = git("rev-parse", "HEAD").stdout.strip()
    ok = failed = 0
    for name, url, has in reachable:
        if has and git("rev-parse", f"refs/remotes/{name}/{branch}").stdout.strip() == head:
            ok += 1
            continue
        p = git("push", "-q", url, f"HEAD:refs/heads/{branch}", check=False, timeout=120)
        if p.returncode == 0:
            ok += 1
            log(f"pushed library to {url}", always=VERBOSE)
        else:
            failed += 1
            log(f"push to {url} failed: {' '.join(p.stderr.split())[:300]}", always=True)
    if ok == 0 and failed:
        raise RuntimeError("could not push the library to any remote")


def read_remote(ignore_s: set[str], ignore_p: set[str]) -> tuple[dict, dict]:
    skills = read_skills(LIBRARY_ROOTS, ignore_s)
    pj = LIBRARY / "plugins.json"
    plugins = json.loads(pj.read_text()) if pj.exists() else {"marketplaces": {}, "plugins": {}}
    plugins["plugins"] = {k: v for k, v in plugins.get("plugins", {}).items() if k not in ignore_p}
    plugins.setdefault("marketplaces", {})
    return skills, plugins


# ---------------------------------------------------------------- sync

def read_failed() -> dict:
    """{"plugin <id>": {"command", "error", "time"}} for what the last sync could not do."""
    try:
        return json.loads(FAILED_FILE.read_text())
    except (OSError, ValueError):
        return {}


def sync(dry_run: bool = False, retry_failed: bool = False) -> int:
    cfg = load_config()
    ignore_s, ignore_p = set(cfg["ignore_skills"]), set(cfg["ignore_plugins"])

    # MCP servers are shared between the apps on this computer only (they hold
    # tokens, so they never go to the library). Needs no network.
    if not dry_run:
        try:
            import mcp_share
            mcp_share.share()
        except Exception as e:  # noqa: BLE001 - never let MCP sharing stop the skill sync
            log(f"mcp: ERROR: {e}", always=True)

    # Claude's memory goes to its own NAS-only store (memory_share.py), never to git.
    try:
        import memory_share
        memory_share.share(dry_run=dry_run)
    except Exception as e:  # noqa: BLE001 - never let memory sync stop the skill sync
        log(f"memory: ERROR: {e}", always=True)

    # Index this computer's projects for Claude (local files only).
    try:
        import project_index
        project_index.refresh()
    except Exception as e:  # noqa: BLE001
        log(f"project index: ERROR: {e}", always=True)

    branch = cfg["branch"]
    if not cfg["remotes"]:
        log(f"no library remotes set in {CONFIG_FILE}; skills and plugins not synced")
        return 0
    reachable = fetch_all(cfg["remotes"], branch)
    if not reachable:
        log("library not reachable; nothing done", always=VERBOSE)
        return 0
    has_main = prepare_library(reachable, branch)

    base = json.loads(BASE_FILE.read_text()) if BASE_FILE.exists() else None
    first_run = base is None
    base = base or {"skills": {}, "plugins": {"marketplaces": {}, "plugins": {}}}
    base["skills"] = {k: (v if ":" in v else v + ":1") for k, v in base["skills"].items()}

    local_s = read_skills(LOCAL_ROOTS, ignore_s)
    local_p = read_local_plugins(ignore_p)
    remote_s, remote_p = read_remote(ignore_s, ignore_p)

    s_actions = list(merge(base["skills"], local_s, remote_s, "skill"))
    m_actions = list(merge(base["plugins"]["marketplaces"], local_p["marketplaces"],
                           remote_p["marketplaces"], "marketplace"))
    p_actions = list(merge(base["plugins"]["plugins"], local_p["plugins"],
                           remote_p["plugins"], "plugin"))

    # A first run on a computer never deletes anything: it takes the union.
    if first_run:
        s_actions = [(k, a, v) for k, a, v in s_actions if v is not None]
        m_actions = [(k, a, v) for k, a, v in m_actions if v is not None]
        p_actions = [(k, a, v) for k, a, v in p_actions if v is not None]

    def describe(kind, key, action, value):
        verb = "remove" if value is None else ("add/update" if action != "conflict" else "conflict, library wins:")
        where = "library" if action == "to_remote" else "this computer"
        return f"{kind} {key}: {verb} on {where}"

    plan = [(f"{kind} {a[0]}", describe(kind, *a))
            for kind, actions in (("skill", s_actions), ("marketplace", m_actions), ("plugin", p_actions))
            for a in actions]
    if dry_run:
        print("\n".join(text for _, text in plan) if plan else "In sync, nothing to do.")
        return 0

    # 1. Library side: write, commit, push to every reachable remote.
    #    Abort before touching this computer if no remote takes the push.
    lib_changes = []
    for name, action, value in s_actions:
        if action != "to_remote":
            continue
        if value is None:
            remove_skill(LIBRARY_ROOTS, name)
            lib_changes.append(f"-{name}")
        else:
            place_skill(skill_dir(LOCAL_ROOTS, name), LIBRARY_ROOTS, name, is_enabled(value))
            lib_changes.append(f"+{name}" if is_enabled(value) else f"+{name}(off)")
    new_remote_p = json.loads(json.dumps(remote_p))
    for section, actions in (("marketplaces", m_actions), ("plugins", p_actions)):
        for key, action, value in actions:
            if action != "to_remote":
                continue
            if value is None:
                new_remote_p[section].pop(key, None)
                lib_changes.append(f"-{key}")
            else:
                new_remote_p[section][key] = value
                lib_changes.append(f"+{key}")
    gi = LIBRARY / ".gitignore"
    if not gi.exists() or gi.read_text() != LIBRARY_GITIGNORE:
        gi.write_text(LIBRARY_GITIGNORE)
        lib_changes.append(".gitignore")
    if lib_changes or not has_main:
        (LIBRARY / "plugins.json").write_text(json.dumps(new_remote_p, indent=2, sort_keys=True) + "\n")
        git("add", "-A")
        if git("status", "--porcelain").stdout.strip():
            msg = f"{socket.gethostname()}: {' '.join(lib_changes) or 'initial library'}"
            git("commit", "-q", "-m", msg)
            log(f"library commit: {msg}", always=VERBOSE)
    push_all(reachable, branch)

    # 2. This computer: skills.
    for name, action, value in s_actions:
        if action == "to_remote":
            continue
        cur = skill_dir(LOCAL_ROOTS, name)
        if action == "conflict":
            kept = stash_local(name, "conflicts")
            log(f"conflict on skill {name}: library wins, local copy kept in {kept}", always=True)
        if cur is not None and cur.is_symlink():
            same_content = value is not None and local_s.get(name, "")[:-2] == value[:-2]
            if same_content:                 # only switched on/off: move the link
                set_skill_enabled(name, is_enabled(value))
            else:
                log(f"skill {name} is a symlink here; left alone", always=True)
            continue
        if value is None:
            kept = stash_local(name, "removed")
            remove_skill(LOCAL_ROOTS, name)
            log(f"removed skill {name} (copy kept in {kept})", always=VERBOSE)
        else:
            place_skill(skill_dir(LIBRARY_ROOTS, name), LOCAL_ROOTS, name, is_enabled(value))
            log(f"installed skill {name}{'' if is_enabled(value) else ' (disabled)'}", always=VERBOSE)

    # 3. This computer: marketplaces, then plugins.
    earlier, failed = read_failed(), {}

    def attempt(kind: str, key: str, *cmd: str) -> bool:
        """Run a claude command. One that failed is not repeated for RETRY_HOURS,
        unless retry_failed is set or the command is a different one."""
        name, shown = f"{kind} {key}", " ".join(cmd)
        prev = earlier.get(name)
        if (prev and prev["command"] == shown and not retry_failed
                and 0 <= time.time() - prev["time"] < RETRY_HOURS * 3600):
            failed[name] = prev
            return False
        try:
            p = claude(*cmd, check=False)
            rc, err = p.returncode, " ".join((p.stderr.strip() or p.stdout.strip()).split())
        except subprocess.TimeoutExpired:
            rc, err = "timeout", "no answer from claude"
        log(f"{shown}: rc={rc} {err[:500] if rc != 0 else ''}".rstrip(), always=VERBOSE or rc != 0)
        if rc != 0:
            failed[name] = {"command": shown, "error": err[:500], "time": time.time()}
        return rc == 0

    for name, action, value in m_actions:
        if action == "to_remote":
            continue
        if value is None:
            if name not in PROTECTED_MARKETPLACES:
                attempt("marketplace", name, "plugin", "marketplace", "remove", name)
        elif name not in local_p["marketplaces"]:
            attempt("marketplace", name, "plugin", "marketplace", "add", marketplace_arg(value))
    for pid, action, value in p_actions:
        if action == "to_remote":
            continue
        cur = local_p["plugins"].get(pid)
        if value is None:
            attempt("plugin", pid, "plugin", "uninstall", pid)
            continue
        if cur is None:
            if not attempt("plugin", pid, "plugin", "install", pid):
                continue
            cur = {"enabled": True}
        if cur["enabled"] != value["enabled"]:
            attempt("plugin", pid, "plugin", "enable" if value["enabled"] else "disable", pid)
    FAILED_FILE.write_text(json.dumps(failed, indent=2, sort_keys=True) + "\n")

    # 4. Base = what this computer actually has now, so a failed install stays pending.
    new_base = {"skills": read_skills(LOCAL_ROOTS, ignore_s),
                "plugins": read_local_plugins(ignore_p)}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    BASE_FILE.write_text(json.dumps(new_base, indent=2, sort_keys=True) + "\n")

    done = [text for name, text in plan if name not in failed]
    if done:
        log("synced: " + "; ".join(done), always=VERBOSE)
    if failed:
        log(f"in sync except {len(failed)} failed: {', '.join(failed)}"
            f" (retried after {RETRY_HOURS} h, or with Sync now)", always=VERBOSE)
    elif not done:
        log("in sync")
    return 0


def status() -> int:
    cfg = load_config()
    ignore_s, ignore_p = set(cfg["ignore_skills"]), set(cfg["ignore_plugins"])
    flat = [u for g in cfg["remotes"] for u in (g if isinstance(g, list) else [g])]
    print(f"Library: branch {cfg['branch']} on {', '.join(flat)}")
    print(f"Last sync state: {BASE_FILE if BASE_FILE.exists() else 'never synced'}")
    print("\nSkills on this computer (synced by claude-setup-sync):")
    for n, v in read_skills(LOCAL_ROOTS, ignore_s).items() or [("(none)", ":1")]:
        print(f"  {n}{'' if is_enabled(v) else '  (disabled)'}")
    lp = read_local_plugins(ignore_p)
    print("\nPlugins on this computer (synced by claude-setup-sync):")
    for pid, v in lp["plugins"].items() or [("(none)", {"enabled": True})]:
        print(f"  {pid}{'' if v['enabled'] else '  (disabled)'}")
    print("\nNot touched (claude.ai account sync): ~/.claude/skills/synced, @synced, @builtin")
    print("\nPending changes:")
    return sync(dry_run=True)


class SyncLock:
    """File lock shared by the sync and the GUI. blocking=False raises BlockingIOError."""

    def __init__(self, blocking: bool = False):
        self.blocking = blocking

    def __enter__(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.f = (STATE_DIR / "lock").open("w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            self.f.close()
            raise
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def migrate_old_dirs() -> None:
    """Move skill-sync's folders to the claude-setup-sync names (once)."""
    moved = []
    for old, new in OLD_DIRS:           # move all first: log() creates STATE_DIR
        if old.is_dir() and not old.is_symlink() and not new.exists():
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
            moved.append(f"{old} -> {new}")
    for m in moved:
        log(f"renamed tool: moved {m}")


def main() -> int:
    global VERBOSE
    migrate_old_dirs()
    ap = argparse.ArgumentParser(prog="claude-setup-sync", description=__doc__.split("\n\n")[0])
    ap.add_argument("command", nargs="?", default="sync",
                    choices=["sync", "status", "dry-run", "log", "gui", "mcp", "memory"])
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--retry", action="store_true",
                    help="sync: retry failed plugin installs now (always done when run in a terminal)")
    ap.add_argument("--no-browser", action="store_true", help="gui: don't open a browser")
    ap.add_argument("--port", type=int, default=0, help="gui: port (default: a free one)")
    args = ap.parse_args()
    VERBOSE = args.verbose or args.command in ("status", "dry-run") or sys.stdout.isatty()

    if args.command == "log":
        print(LOG_FILE.read_text()[-4000:] if LOG_FILE.exists() else "no log yet")
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if args.command == "mcp":
        import mcp_share
        with SyncLock(blocking=True):
            changes = mcp_share.share()
        print("\n".join(changes) or "MCP servers: all apps in step.")
        lst = mcp_share.listing()
        apps = [a for a in lst["apps"] if a["installed"]]
        print("\n" + f"{'server':<20}" + "".join(f"{a['label']:<16}" for a in apps))
        for r in lst["servers"]:
            print(f"{r['name']:<20}" + "".join(f"{'on' if a['id'] in r['clients'] else '-':<16}" for a in apps))
        print(f"\nMaster list: {mcp_share.MASTER_FILE}")
        shared = [r["name"] for r in lst["servers"] if r["shared"]]
        print("Shared with your other computers: " + (", ".join(shared) or "none") +
              ". The rest stay on this computer.")
        return 0
    if args.command == "memory":
        import memory_share
        with SyncLock(blocking=True):
            changes = memory_share.share()
        print("\n".join(changes) or "Memory: in step with the store.")
        return 0
    if args.command == "gui":
        import setup_gui
        return setup_gui.serve(port=args.port, open_browser=not args.no_browser)

    try:
        with SyncLock():
            if args.command == "status":
                return status()
            return sync(dry_run=args.command == "dry-run",
                        retry_failed=args.retry or sys.stdout.isatty())
    except BlockingIOError:
        log("another sync is running; skipped")
        return 0
    except Exception as e:  # noqa: BLE001 - log everything, never crash silently
        log(f"ERROR: {e}", always=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
