#!/usr/bin/env python3
"""Share Claude's memory between your computers (opt-in, NAS only).

Synced: ~/.claude/CLAUDE.md and every ~/.claude/projects/<project>/memory/ folder.
These hold personal details, so they go to the store set in `memory_remotes`
(config.json: "user@host:/path/to/folder" over SSH, alternatives first-that-answers),
never to git or GitHub.

Each run copies the store to a local mirror (rsync), compares three states per
file (last sync = base, this computer = local, store = remote), applies the
changes both ways and copies the mirror back. Whatever changed since the last
sync wins. A memory folder that is moved away or replaced as a whole is not a
deletion: the store's copy is put back. If both sides changed the same file, MEMORY.md is merged line by
line (nothing is dropped unless one side removed it); any other file keeps the
newer version and the older one is saved under
~/.local/state/claude-setup-sync/memory-backups/. An edit beats a delete.
Everything this run overwrites or deletes locally is backed up there first.

Project folders are named after the working directory path, so two computers
share a project's memory only when its path is the same on both.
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
from pathlib import Path

import setup_sync as ss

MIRROR = ss.STATE_DIR / "memory-mirror"
BASE_FILE = ss.STATE_DIR / "memory-base.json"
BACKUP_ROOT = ss.STATE_DIR / "memory-backups"
INDEX_NAME = "MEMORY.md"
SSH_OPTS = "ssh -o BatchMode=yes -o ConnectTimeout=5 -o LogLevel=ERROR"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR"]


# ---------------------------------------------------------------- local files

def local_files() -> dict[str, Path]:
    """key (path under ~/.claude, with /) -> file."""
    out: dict[str, Path] = {}
    top = ss.CLAUDE_DIR / "CLAUDE.md"
    if top.is_file():
        out["CLAUDE.md"] = top
    projects = ss.CLAUDE_DIR / "projects"
    if projects.is_dir():
        for mem in sorted(projects.glob("*/memory")):
            for f in sorted(mem.rglob("*")):
                if f.is_file() and f.name not in ss.SKIP_FILES:
                    out[f.relative_to(ss.CLAUDE_DIR).as_posix()] = f
    return out


def mirror_files() -> dict[str, Path]:
    out: dict[str, Path] = {}
    if MIRROR.is_dir():
        for f in sorted(MIRROR.rglob("*")):
            if f.is_file():
                out[f.relative_to(MIRROR).as_posix()] = f
    return out


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ---------------------------------------------------------------- store (NAS)

def _remotes() -> list[str]:
    return list(ss.load_config().get("memory_remotes") or [])


def _split(spec: str) -> tuple[str, str]:
    host, _, path = spec.partition(":")
    return host, path.rstrip("/")


def _ssh(host: str, cmd: str, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(SSH + [host, cmd], capture_output=True, text=True, timeout=timeout)


def lock(spec: str) -> bool:
    """Take the store's lock (a directory next to it; a lock older than 2 min is stale)."""
    host, path = _split(spec)
    lk = shlex.quote(path + ".lock")
    cmd = (f"umask 077; mkdir -p {shlex.quote(path)}; "
           f"if [ -d {lk} ] && [ -n \"$(find {lk} -maxdepth 0 -mmin +2)\" ]; then rmdir {lk}; fi; "
           f"mkdir {lk}")
    try:
        return _ssh(host, cmd).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def unlock(spec: str) -> None:
    host, path = _split(spec)
    try:
        _ssh(host, f"rmdir {shlex.quote(path + '.lock')}")
    except subprocess.TimeoutExpired:
        pass


def rsync(src: str, dst: str) -> None:
    p = subprocess.run(["rsync", "-a", "--delete", "-e", SSH_OPTS, src, dst],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"rsync failed: {p.stderr.strip()[:200]}")


def pull(spec: str) -> None:
    host, path = _split(spec)
    MIRROR.mkdir(parents=True, exist_ok=True)
    rsync(f"{host}:{path}/", f"{MIRROR}/")


def push(spec: str) -> None:
    host, path = _split(spec)
    rsync(f"{MIRROR}/", f"{host}:{path}/")


# ---------------------------------------------------------------- merge

def merge_index(base: str, local: str, remote: str) -> str:
    """Three-way line merge of MEMORY.md: keep every line either side has,
    except lines one side removed since the last sync."""
    b, l, r = base.splitlines(), local.splitlines(), remote.splitlines()
    removed = (set(b) - set(l)) | (set(b) - set(r))
    out = [x for x in l if x not in removed or not x.strip()]
    seen = set(out)
    # remote-only lines go after the line that precedes them on the remote side
    prev = None
    for x in r:
        if x not in seen and x not in removed and x.strip():
            at = out.index(prev) + 1 if prev in out else len(out)
            out.insert(at, x)
            seen.add(x)
        if x.strip():
            prev = x
    return "\n".join(out).rstrip("\n") + "\n"


def stash(stamp: str, key: str, src: Path, why: str) -> None:
    dst = BACKUP_ROOT / stamp / why / key
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def put(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp-sync")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def forget_vanished(base: dict[str, str], base_text: dict[str, str],
                    local: dict[str, Path]) -> list[str]:
    """A memory folder can be moved away as a whole (Claude Code does this to
    ~/.claude/.cloud-memory-backups) and later get a fresh MEMORY.md. That is
    not an edit: when no synced note is left and no line of the old index
    survives, forget the folder was ever synced here, so the store's copy comes
    back instead of being deleted. Returns the folders affected."""
    folders: dict[str, list[str]] = {}
    for key in base:
        parts = key.split("/")
        if parts[0] == "projects":
            folders.setdefault("/".join(parts[:3]), []).append(key)
    gone = []
    for d, keys in sorted(folders.items()):
        index = f"{d}/{INDEX_NAME}"
        if any(k in local for k in keys if k != index):
            continue
        if index in local:
            if sha(local[index]) == base.get(index):      # untouched (it may be empty)
                continue
            old = {x for x in base_text.get(index, "").splitlines() if x.strip()}
            if old & set(local[index].read_text(errors="replace").splitlines()):
                continue
        gone.append(d)
        for key in keys:
            del base[key]
            base_text.pop(key, None)
    return gone


def run_sync(dry_run: bool = False) -> list[str]:
    """One exchange with the store. Returns what changed (human text)."""
    if not _remotes():
        return []
    changes: list[str] = []
    spec = None
    for s in _remotes():
        try:
            if lock(s):
                spec = s
                break
        except (OSError, subprocess.SubprocessError):
            continue
    if spec is None:
        ss.log("memory: store not reachable or locked; memory not synced")
        return []
    try:
        pull(spec)
        base_all = json.loads(BASE_FILE.read_text()) if BASE_FILE.exists() else {}
        base = base_all.get("files", {})
        base_text = base_all.get("index_text", {})
        L, R = local_files(), mirror_files()
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        for folder in forget_vanished(base, base_text, L):
            changes.append(f"{folder}: folder was moved or replaced here, not treated as a deletion")
        new_base: dict[str, str] = {}
        new_text: dict[str, str] = {}
        mirror_dirty = False
        me = socket.gethostname()

        for key in sorted(set(L) | set(R) | set(base)):
            lp, rp = L.get(key), R.get(key)
            lh = sha(lp) if lp else None
            rh = sha(rp) if rp else None
            bh = base.get(key)

            def settle(h: str | None, p: Path | None) -> None:
                if h is not None:
                    new_base[key] = h
                    if p is not None and p.name == INDEX_NAME:
                        new_text[key] = p.read_text(errors="replace")

            if lh == rh:
                settle(lh, lp)
                continue
            l_changed, r_changed = lh != bh, rh != bh
            if l_changed and not r_changed:                       # push (or push the delete)
                if lp:
                    changes.append(f"{key}: sent to the store")
                    if not dry_run:
                        put(lp, MIRROR / key)
                        mirror_dirty = True
                    settle(lh, lp)
                else:
                    changes.append(f"{key}: deleted here, deleted in the store")
                    if not dry_run:
                        stash(stamp, key, rp, "deleted-in-store")
                        rp.unlink()
                        mirror_dirty = True
                continue
            if r_changed and not l_changed:                       # pull (or pull the delete)
                dst = ss.CLAUDE_DIR / key
                if rp:
                    changes.append(f"{key}: updated from the store" if lp else f"{key}: added from the store")
                    if not dry_run:
                        if lp:
                            stash(stamp, key, lp, "overwritten")
                        put(rp, dst)
                    settle(rh, rp)
                else:
                    changes.append(f"{key}: deleted elsewhere, deleted here")
                    if not dry_run and lp:
                        stash(stamp, key, lp, "deleted-here")
                        lp.unlink()
                continue
            # both changed since the last sync
            if lp and rp:
                if lp.name == INDEX_NAME:
                    merged = merge_index(base_text.get(key, ""), lp.read_text(errors="replace"),
                                         rp.read_text(errors="replace"))
                    changes.append(f"{key}: merged line by line")
                    if not dry_run:
                        stash(stamp, key, lp, "merged-local")
                        tmp = MIRROR / (key + ".merge")
                        tmp.write_text(merged)
                        os.replace(tmp, MIRROR / key)
                        put(MIRROR / key, lp)
                        mirror_dirty = True
                    new_base[key] = hashlib.sha256(merged.encode()).hexdigest()
                    new_text[key] = merged
                else:
                    local_newer = lp.stat().st_mtime >= rp.stat().st_mtime
                    changes.append(f"{key}: changed on both sides, kept the newer "
                                   f"({'this computer' if local_newer else 'the store'}); older copy backed up")
                    if not dry_run:
                        if local_newer:
                            stash(stamp, key, rp, "lost-store-version")
                            put(lp, MIRROR / key)
                            mirror_dirty = True
                        else:
                            stash(stamp, key, lp, "lost-local-version")
                            put(rp, lp)
                    settle(lh if local_newer else rh, lp if local_newer else rp)
            elif lp:                                              # edited here, deleted there: keep the edit
                changes.append(f"{key}: edited here but deleted elsewhere, kept")
                if not dry_run:
                    put(lp, MIRROR / key)
                    mirror_dirty = True
                settle(lh, lp)
            else:                                                 # edited there, deleted here: keep the edit
                changes.append(f"{key}: edited elsewhere but deleted here, restored")
                if not dry_run:
                    put(rp, ss.CLAUDE_DIR / key)
                settle(rh, rp)

        if not dry_run:
            if mirror_dirty:
                push(spec)
            BASE_FILE.write_text(json.dumps({"files": new_base, "index_text": new_text,
                                             "by": me}, indent=1, sort_keys=True))
    finally:
        unlock(spec)
    return changes


def share(dry_run: bool = False) -> list[str]:
    try:
        changes = run_sync(dry_run)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        ss.log(f"memory: ERROR: {e}", always=True)
        return []
    for c in changes:
        ss.log(f"memory: {c}", always=dry_run or ss.VERBOSE)
    return changes


# ---------------------------------------------------------------- status (GUI)

def status() -> dict:
    """What the GUI shows: the store, the local files per project, last sync, backups."""
    files = local_files()
    projects: dict[str, list[str]] = {}
    top = []
    for key in files:
        if key == "CLAUDE.md":
            top.append(key)
            continue
        _, slug, _, *rest = key.split("/")
        projects.setdefault(slug, []).append("/".join(rest))
    backups = sorted(p.name for p in BACKUP_ROOT.iterdir() if p.is_dir()) if BACKUP_ROOT.is_dir() else []
    last = BASE_FILE.stat().st_mtime if BASE_FILE.exists() else None
    return {
        "enabled": bool(_remotes()),
        "remotes": _remotes(),
        "global": top,
        "projects": [{"slug": s, "files": sorted(f)} for s, f in sorted(projects.items())],
        "file_count": len(files),
        "last_sync": last,
        "backups": len(backups),
        "backup_dir": str(BACKUP_ROOT),
    }
