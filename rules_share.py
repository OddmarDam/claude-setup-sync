#!/usr/bin/env python3
"""List and edit Claude's rules (used by the GUIs).

Global rules are the bullets between `<!-- rules:start -->` and
`<!-- rules:end -->` in ~/.claude/CLAUDE.md. A rule that is switched off keeps
its place in the file, inside the `<!-- rules:disabled ... -->` comment right
after the list, where Claude does not act on it.

Per-project rules are the "feedback" memory files under
~/.claude/projects/*/memory/. Switching one off removes its line from that
project's MEMORY.md (so Claude is not pointed at it) and marks the file
`disabled: true`; switching it on adds the line back. Project CLAUDE.md files
are listed read-only (edit them in your editor).

Every write is backed up first under ~/.local/state/claude-setup-sync/rules-backups/.
"""
from __future__ import annotations

import datetime as dt
import glob
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import setup_sync as ss

GLOBAL_FILE = ss.CLAUDE_DIR / "CLAUDE.md"
BACKUP_DIR = ss.STATE_DIR / "rules-backups"
START, END = "<!-- rules:start -->", "<!-- rules:end -->"
DIS_START, DIS_END = "<!-- rules:disabled", "-->"
INDEX = "MEMORY.md"


def rid(text: str) -> str:
    return "g:" + hashlib.sha1(text.encode()).hexdigest()[:10]


def tokens(text: str) -> int:
    return int(len(text) / 3.6)


def backup(path: Path) -> None:
    d = BACKUP_DIR / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, d / (path.parent.name + "__" + path.name))


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp-rules")
    tmp.write_text(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------- global rules

def _bullets(block: str) -> list[str]:
    """Bullets of a block; indented lines continue the bullet above."""
    out: list[str] = []
    for line in block.splitlines():
        if line.startswith("- "):
            out.append(line[2:].strip())
        elif line.startswith("  ") and out and line.strip():
            out[-1] += " " + line.strip()
    return out


def _split(text: str):
    a, b = text.find(START), text.find(END)
    if a < 0 or b < a:
        raise ValueError(f"{GLOBAL_FILE} has no rules block ({START} ... {END})")
    before, active, after = text[:a], text[a + len(START):b], text[b + len(END):]
    dis = []
    m = re.match(r"\s*" + re.escape(DIS_START) + r"\n(.*?)\n?" + re.escape(DIS_END), after, re.S)
    if m:
        dis = _bullets(m.group(1))
        after = after[m.end():]
    return before, _bullets(active), dis, after


def _join(before: str, active: list[str], dis: list[str], after: str) -> str:
    a = "\n".join(f"- {r}" for r in active)
    d = "\n".join(f"- {r}" for r in dis)
    return (before + START + "\n" + a + ("\n" if a else "") + END + "\n" +
            DIS_START + "\n" + d + ("\n" if d else "") + DIS_END + after)


def global_rules() -> list[dict]:
    _, active, dis, _ = _split(GLOBAL_FILE.read_text())
    return ([{"id": rid(t), "scope": "global", "label": "Global", "text": t, "enabled": True,
              "editable": True} for t in active] +
            [{"id": rid(t), "scope": "global", "label": "Global", "text": t, "enabled": False,
              "editable": True} for t in dis])


def _edit_global(action: str, rule_id: str | None, text: str | None) -> str:
    raw = GLOBAL_FILE.read_text()
    before, active, dis, after = _split(raw)
    find = lambda lst: next((i for i, t in enumerate(lst) if rid(t) == rule_id), None)
    text = (text or "").strip().replace("\n", " ")
    if action == "add":
        if not text:
            raise ValueError("the rule is empty")
        active.append(text)
        msg = "rule added"
    else:
        ia, idis = find(active), find(dis)
        if ia is None and idis is None:
            raise ValueError("that rule changed or is gone: reload and try again")
        lst, i = (active, ia) if ia is not None else (dis, idis)
        if action == "edit":
            if not text:
                raise ValueError("the rule is empty")
            lst[i] = text
            msg = "rule saved"
        elif action == "delete":
            lst.pop(i)
            msg = "rule deleted"
        elif action == "disable" and ia is not None:
            dis.append(active.pop(ia))
            msg = "rule switched off"
        elif action == "enable" and idis is not None:
            active.append(dis.pop(idis))
            msg = "rule switched on"
        else:
            msg = "no change"
    new = _join(before, active, dis, after)
    if new != raw:
        backup(GLOBAL_FILE)
        write_atomic(GLOBAL_FILE, new)
    return msg


# ---------------------------------------------------------------- project rules

def _frontmatter(t: str):
    m = re.match(r"---\n(.*?)\n---\n?", t, re.S)
    return (m.group(1), t[m.end():]) if m else ("", t)


def _fm(fm: str, key: str) -> str:
    m = re.search(rf"^\s*{key}:\s*(.*)$", fm, re.M)
    return m.group(1).strip().strip('"') if m else ""


def _slug_label(slug: str) -> str:
    s = slug.replace(str(Path.home()).replace("/", "-"), "~", 1)
    return s.replace("-dev-", "/dev/") or "~"


def project_rules() -> list[dict]:
    out = []
    for f in sorted(glob.glob(str(ss.CLAUDE_DIR / "projects/*/memory/*.md"))):
        p = Path(f)
        if p.name == INDEX:
            continue
        fm, body = _frontmatter(p.read_text(errors="replace"))
        if _fm(fm, "type") != "feedback":
            continue
        idx = p.parent / INDEX
        listed = idx.exists() and f"({p.name})" in idx.read_text(errors="replace")
        rel = p.relative_to(ss.CLAUDE_DIR).as_posix()
        out.append({"id": "p:" + rel, "scope": "project", "label": _slug_label(p.parent.parent.name),
                    "title": _fm(fm, "name") or p.stem, "text": body.strip(),
                    "enabled": listed and _fm(fm, "disabled") != "true", "editable": True})
    return out


def _safe_project_file(rule_id: str) -> Path:
    rel = rule_id[2:]
    p = (ss.CLAUDE_DIR / rel).resolve()
    root = (ss.CLAUDE_DIR / "projects").resolve()
    if root not in p.parents or p.suffix != ".md" or p.parent.name != "memory" or not p.is_file():
        raise ValueError("not a memory file")
    return p


def _edit_project(action: str, rule_id: str, text: str | None) -> str:
    p = _safe_project_file(rule_id)
    raw = p.read_text()
    fm, body = _frontmatter(raw)
    idx = p.parent / INDEX
    name, desc = _fm(fm, "name") or p.stem, _fm(fm, "description")
    line = f"- [{name}]({p.name}) — {desc}"
    if action == "edit":
        if not (text or "").strip():
            raise ValueError("the rule is empty")
        backup(p)
        write_atomic(p, f"---\n{fm}\n---\n\n{text.strip()}\n")
        return "rule saved"
    if action == "disable":
        backup(p)
        if "disabled:" not in fm:
            write_atomic(p, f"---\n{fm}\ndisabled: true\n---\n{body}")
        if idx.exists():
            backup(idx)
            kept = [l for l in idx.read_text().splitlines() if f"({p.name})" not in l]
            write_atomic(idx, "\n".join(kept) + "\n")
        return "rule switched off"
    if action == "enable":
        backup(p)
        fm2 = re.sub(r"^disabled:.*\n?", "", fm + "\n", flags=re.M).rstrip("\n")
        write_atomic(p, f"---\n{fm2}\n---\n{body}")
        if idx.exists() and f"({p.name})" not in idx.read_text():
            backup(idx)
            write_atomic(idx, idx.read_text().rstrip("\n") + "\n" + line + "\n")
        return "rule switched on"
    if action == "delete":
        backup(p)
        if idx.exists():
            backup(idx)
            kept = [l for l in idx.read_text().splitlines() if f"({p.name})" not in l]
            write_atomic(idx, "\n".join(kept) + "\n")
        p.unlink()
        return "rule deleted (backup kept)"
    raise ValueError("unknown action")


# ---------------------------------------------------------------- project CLAUDE.md files

def project_files() -> list[dict]:
    out = []
    for f in sorted(glob.glob(str(Path.home() / "dev/*/CLAUDE.md"))):
        p = Path(f)
        out.append({"id": "f:" + str(p), "scope": "file", "label": p.parent.name,
                    "title": "CLAUDE.md", "text": f"{len(p.read_text(errors='replace').splitlines())} lines · {p}",
                    "enabled": True, "editable": False})
    return out


# ---------------------------------------------------------------- API

def listing() -> dict:
    g = global_rules()
    on = [r for r in g if r["enabled"]]
    return {"global": g, "projects": project_rules(), "files": project_files(),
            "always_on_tokens": tokens(GLOBAL_FILE.read_text()),
            "rules_tokens": tokens("\n".join(r["text"] for r in on))}


def act(body: dict) -> dict:
    action, rule_id, text = body.get("action"), body.get("id"), body.get("text")
    if action == "open":
        path = (rule_id or "")[2:] if (rule_id or "").startswith("f:") else str(ss.CLAUDE_DIR / "CLAUDE.md")
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return {"message": "opened in your editor"}
    if action not in ("add", "edit", "delete", "enable", "disable"):
        raise ValueError("unknown action")
    with ss.SyncLock(blocking=True):
        if action == "add" or (rule_id or "").startswith("g:"):
            msg = _edit_global(action, rule_id, text)
        elif (rule_id or "").startswith("p:"):
            msg = _edit_project(action, rule_id, text)
        else:
            raise ValueError("unknown rule")
    return {"message": msg}
