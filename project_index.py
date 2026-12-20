#!/usr/bin/env python3
"""Index the projects on this computer for Claude (the `my-projects` skill reads it).

Scans the folders in `project_roots` (config.json, default ~/dev) one level deep,
plus any extra git repos listed in `project_extra`, and writes one table to
~/.local/share/claude-setup-sync/project-index.md: name, path, what it is
(first line of CLAUDE.md or README), stack, last commit, git remote, docs and
published ports. Local files only, no network. The file is per computer and is
not synced (each computer indexes its own folders). It is rewritten only when
the content changes.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import setup_sync as ss

OUT = ss.DATA_DIR / "project-index.md"
MARKERS = [("Cargo.toml", "rust"), ("package.json", "node"), ("pyproject.toml", "python"),
           ("requirements.txt", "python"), ("go.mod", "go"), ("platformio.ini", "platformio"),
           ("Dockerfile", "docker"), ("docker-compose.yml", "docker"), ("compose.yaml", "docker"),
           ("CMakeLists.txt", "c/c++"), ("Makefile", "make")]
EXT = {".py": "python", ".rs": "rust", ".js": "js", ".ts": "ts", ".yaml": "yaml", ".yml": "yaml",
       ".tex": "latex", ".sc": "solidcraft", ".f3d": "fusion", ".step": "cad", ".stl": "cad",
       ".ino": "arduino", ".sh": "shell", ".html": "html", ".md": "docs"}
DOCS = ["CLAUDE.md", "AGENTS.md", "HANDOVER.md", "README.md", "TODO.md"]


def git(repo: Path, *args: str) -> str:
    try:
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=10)
        return p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def first_line(d: Path) -> str:
    for name in ("CLAUDE.md", "README.md", "readme.md", "AGENTS.md", "HANDOVER.md"):
        f = d / name
        if not f.is_file():
            continue
        for line in f.read_text(errors="replace").splitlines():
            t = re.sub(r"<[^>]+>|!\[[^\]]*\]\([^)]*\)|\[([^\]]*)\]\([^)]*\)", r"\1", line)
            t = re.sub(r"^[#>*\-\s]+", "", t).strip()
            t = re.sub(r"^(CLAUDE|README|AGENTS)\.md\s*[-:–—]\s*", "", t)
            if len(t) > 8 and not t.startswith(("---", "@", "http", "Source:", "English")) \
                    and "·" not in t and "|" not in t[:3]:
                return t[:110].replace("|", "/")
    return ""


def stack(d: Path) -> str:
    found: list[str] = []
    for fname, tag in MARKERS:
        if (d / fname).exists() and tag not in found:
            found.append(tag)
    counts: dict[str, int] = {}
    try:
        for f in d.iterdir():
            if f.is_file() and f.suffix in EXT:
                counts[EXT[f.suffix]] = counts.get(EXT[f.suffix], 0) + 1
    except OSError:
        pass
    for tag, _ in sorted(counts.items(), key=lambda kv: -kv[1]):
        if tag not in found and tag != "docs":
            found.append(tag)
    return ", ".join(found[:4])


def ports(d: Path) -> str:
    """Host ports published under `ports:` in a compose file."""
    out: set[int] = set()
    for name in ("docker-compose.yml", "compose.yaml", "docker-compose.yaml"):
        f = d / name
        if not f.is_file():
            continue
        in_ports = False
        for line in f.read_text(errors="replace").splitlines():
            if re.match(r"\s*ports:\s*$", line):
                in_ports = True
                continue
            if in_ports:
                m = re.match(r"\s*-\s*[\"']?(?:[\d.]+:)?(?:\$\{\w+:-)?(\d{2,5})\}?:\d{2,5}", line)
                if m:
                    out.add(int(m.group(1)))
                elif line.strip() and not line.strip().startswith("#"):
                    in_ports = False
    return ",".join(str(p) for p in sorted(out))


def remote(d: Path) -> str:
    r = git(d, "remote", "get-url", "origin")
    if not r:
        return ""
    r = re.sub(r"^git@([^:]+):", r"\1/", r)
    r = re.sub(r"^(ssh|https?)://([^@/]+@)?", "", r)
    return r.removesuffix(".git")[:60]


def scan(roots: list[Path], extra: list[Path]) -> list[Path]:
    seen: dict[Path, None] = {}
    for root in roots:
        if root.is_dir():
            for d in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                if d.is_dir() and not d.name.startswith("."):
                    seen[d] = None
    for d in extra:
        if d.is_dir():
            seen[d] = None
    return list(seen)


def build() -> str:
    cfg = ss.load_config()
    roots = [Path(p).expanduser() for p in cfg.get("project_roots") or ["~/dev"]]
    extra = [Path(p).expanduser() for p in cfg.get("project_extra") or []]
    rows = []
    for d in scan(roots, extra):
        is_git = (d / ".git").exists()
        last = git(d, "log", "-1", "--format=%cs") if is_git else ""
        docs = ",".join(n.removesuffix(".md") for n in DOCS if (d / n).is_file())
        rows.append((d.name, str(d).replace(str(Path.home()), "~"), first_line(d), stack(d), last or "-",
                     remote(d) if is_git else ("no git" if not is_git else ""), docs, ports(d)))
    lines = ["# Project index for this computer (generated, do not edit)", "",
             "Written by `claude-setup-sync` from the folders listed in `project_roots` "
             "(default `~/dev`). Open a project's own CLAUDE.md before working in it.", "",
             "| Project | Path | What | Stack | Last commit | Git remote | Docs | Ports |",
             "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append("| " + " | ".join(c.replace("|", "/") for c in r) + " |")
    return "\n".join(lines) + "\n"


def refresh() -> bool:
    """Rewrite the index when it changed. Returns True if it was rewritten."""
    text = build()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    if OUT.exists() and OUT.read_text() == text:
        return False
    tmp = OUT.with_name(OUT.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(OUT)
    return True


if __name__ == "__main__":
    changed = refresh()
    print(f"{OUT} {'updated' if changed else 'unchanged'}")
