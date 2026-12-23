# claude-setup-sync

`claude-setup-sync` keeps your Claude setup the same everywhere:

- **Skills and plugins** on every computer, through a git library you own
- **MCP servers** in every Claude app on a computer (Claude Code, Claude Desktop, VS Code), and, if you tick them, on your other computers too
- **Claude's memory** (what it has learned about you and your projects), through a folder on a machine you own, never git
- **Your rules** for Claude, listed and editable in one place
- **A project index** of the code folders on each computer, for Claude to look things up in

It comes with a native window and a small web GUI, **Claude Setup**. Linux, Python 3.10+ standard library only for the engine, systemd user units. The native window is optional (Rust).

Your skills and plugin list live in a **library**: a branch (`library` by default) in one or more git repos that you own, for example a private GitHub repo and a repo on your NAS. claude-setup-sync commits to it; you never have to touch it.

Formerly called `skill-sync`. Running `install.sh` removes the old install, and the first run moves its folders to the new names.

## What syncs

| Synced by claude-setup-sync | Already synced by the claude.ai account (left alone) |
|---|---|
| Your own skills: `~/.claude/skills/<name>/`, and switched-off ones in `~/.claude/skills-disabled/<name>/` | `~/.claude/skills/synced/` |
| Plugin marketplaces (`claude plugin marketplace add …`) | Plugins ending in `@synced` |
| Installed plugins and whether each is enabled | Built-in plugins (`@builtin`) |

Adding, editing, removing, enabling or disabling on one computer does the same on all of them.

## MCP servers

Every Claude app on this computer gets the same MCP servers:

| App | File it reads |
|---|---|
| Claude Code (terminal, VS Code extension, Desktop's Code tab) | `~/.claude.json` (user scope, written with `claude mcp`) |
| Claude Desktop chat / Cowork | `~/.config/Claude/claude_desktop_config.json` |
| VS Code's own MCP (Copilot) | `~/.config/Code/User/mcp.json` |

The master list is `~/.config/claude-setup-sync/mcp.json` (mode 600). It holds tokens, so it is **not** put in the library and never goes to GitHub.

- A server added or edited in any app is copied to the others at the next run.
- A server removed by hand from one app is switched off for that app only. Remove it everywhere from the GUI.
- Claude Desktop only runs local commands, so a URL server is run there through `npx -y mcp-remote <url>` (needs Node). Restart Desktop to load changes.
- A command server whose program is not installed on this computer is shown as "not installed here" and given to no app.
- Each app's file and the master list are backed up to `~/.local/state/claude-setup-sync/mcp-backups/` before every write.
- Plugin MCP servers and claude.ai connectors are left alone: they come with their plugin or your account.

### Sharing with your other computers (opt-in)

MCP servers stay on this computer unless you tick **Share with my other computers** in the GUI. A shared server, token included, goes to the file set in `mcp_shared_remotes` (read and written over SSH, e.g. your home folder on a NAS), never to git. Every computer exchanges it at each sync when it can reach that file.

- The newest change to a shared server wins, on every computer.
- Removing a shared server removes it on every computer. Unticking Share stops sharing; the other computers keep their copy as a local server.
- Which apps get a server stays a per-computer choice.

`claude-setup-sync mcp` shares them now and prints which app has which server.

## Memory

Claude keeps notes per working folder in `~/.claude/projects/<folder-slug>/memory/` (a `MEMORY.md` index plus one file per note). They are what lets Claude know you without being told again. This syncs them, plus your global `~/.claude/CLAUDE.md`, between computers so every computer knows the same things.

- The store is a folder on a machine you own, set in `memory_remotes` (SSH, e.g. your home folder on a NAS). It is **never put in git or on GitHub**: memory is personal.
- Transfer is `rsync` over SSH. Each file is merged three ways (last synced copy, local, remote): the newer change wins, the loser is saved to `~/.local/state/claude-setup-sync/memory-backups/`, an edit beats a delete, and a delete spreads to the other computers (they keep a backup). The exception: when every synced note in a folder is gone and no line of the old `MEMORY.md` is left (Claude Code moves whole folders to `~/.claude/.cloud-memory-backups`), nothing is deleted and the store's copy is put back. To remove a project's notes for good, keep at least one of the old lines in `MEMORY.md`, such as a heading.
- `MEMORY.md` is merged line by line, so two computers that each added a note both keep it.
- A lock folder on the remote stops two computers writing at once; it is treated as stale after 2 minutes.
- The folder names come from the path of your working folder, so the **home path must be the same on every computer** (e.g. `/home/you`).

`claude-setup-sync memory` syncs it now. `claude-setup-sync dry-run` previews. The **Memory** tab shows status and the files per project, and can sync, preview and open the backups.

## Rules

The **Rules** tab lists what you have told Claude to do, and lets you edit it:

- **Global rules** are the bullets between `<!-- rules:start -->` and `<!-- rules:end -->` in `~/.claude/CLAUDE.md`. Add, edit, switch off, switch on and delete. A switched-off rule moves to a comment block right after the list, so it is kept in the file.
- **Project rules** are the `feedback` notes in each project's memory. Switching one off removes it from that project's `MEMORY.md` and marks it `disabled: true`.
- Each project's own `CLAUDE.md` is listed read-only.
- Every change is backed up to `~/.local/state/claude-setup-sync/rules-backups/` first. The tab shows an estimate of the tokens the global rules cost on every message.

Global rules and project rules both travel with the memory sync: `~/.claude/CLAUDE.md` is one of the files it keeps in step (see Memory), as long as `memory_remotes` is set.

## Project index

On every run, `claude-setup-sync` scans the folders in `project_roots` (one level deep) plus `project_extra`, and writes `~/.local/share/claude-setup-sync/project-index.md`: one row per project with path, a one-line description (from `CLAUDE.md` or the README), stack, last commit, git remote, which docs exist and published ports. It only rewrites the file when something changed, uses local files only, and is **not synced**: each computer indexes its own folders.

It is meant to be read by a skill (for example a `my-projects` skill that tells Claude to look in the index before building something new), so Claude knows about your other projects without loading them into every conversation.

## When it runs

- At login (30 s after the user session starts)
- About 10 s after anything changes in `~/.claude/skills/`, the plugin lists or `settings.json`
- Every 15 minutes (this also picks up edits inside a skill's files)

Each run fetches every remote it can reach, merges them, and pushes the result to all of them. Away from home it syncs through GitHub alone, and the NAS copy catches up at the next sync from home. Editing files straight in the NAS folder works too: the next sync commits the edit and spreads it.

## Install

1. Make an empty **private** git repo for your library (on GitHub, a NAS, any git server you reach over SSH).
2. Clone this repo and write your settings:

   ```bash
   git clone <this repo> ~/dev/claude-setup-sync
   mkdir -p ~/.config/claude-setup-sync
   cp ~/dev/claude-setup-sync/config.example.json ~/.config/claude-setup-sync/config.json
   # edit remotes (and mcp_shared_remotes if you want to share MCP servers between computers)
   ~/dev/claude-setup-sync/install.sh
   ```

3. On your other computers, do the same with the same `config.json`.

The first run on a computer only adds things: it merges that computer's skills and plugins with the library and deletes nothing.

### Settings (`~/.config/claude-setup-sync/config.json`)

| Key | What |
|---|---|
| `remotes` | Git repos that hold the library. An entry that is a list holds alternative URLs for one repo (e.g. LAN and VPN address of a NAS); the first that answers is used. Empty: skills and plugins are not synced. |
| `branch` | Library branch, default `library` |
| `mcp_shared_remotes` | `user@host:/path/file.json` for MCP servers shared between computers, over SSH. Keep it somewhere only you can read: it holds tokens. Empty: sharing is off. |
| `memory_remotes` | `user@host:/path/memory` for the memory store, over SSH (a list of alternative addresses for one machine). Empty: memory is not synced. |
| `project_roots` | Folders whose subfolders are indexed, default `["~/dev"]` |
| `project_extra` | Single project folders outside `project_roots` |
| `ignore_skills`, `ignore_plugins` | Names never synced |

## Native window

`native/` is a small Rust + [Slint](https://slint.dev) window with the same tabs as the web GUI: Skills, Plugins, MCP servers (read-only), Rules, Memory and Sync. It is a thin client over the local engine and starts it if it is not running.

```bash
cd native
cargo build --release
./install-desktop.sh      # adds "Claude Setup" to the app menu
```

`install.sh` hides the web GUI's menu entry; the native window has its own. Adding or removing skills, plugins, marketplaces and MCP servers is still done in the web GUI.

## GUI

Run `claude-setup-sync gui`. It opens in your browser:

- **Skills:** switch each skill on/off, view it, open its folder, remove it, create a new one, or add one from a `.zip`/`.skill` file (drag it onto the page) or a folder
- **Plugins:** switch on/off, update, uninstall, and search your marketplaces to install new ones
- **Marketplaces:** add or remove
- **MCP servers:** every MCP server on this computer, with a tick box per Claude app and one to share it with your other computers; add, edit (tokens stay hidden as •••; you are warned before an edit removes or replaces one; an authorization helper builds the header) or remove
- **Rules** and **Memory:** as described above
- **Sync:** where the library is, and the log

Every change syncs to your other computers within a few seconds. A switched-off skill moves to `~/.claude/skills-disabled/`, which Claude Code does not load. Skills and plugins from your claude.ai account are listed read-only.

The manager stops by itself about 45 s after you close its tab. It listens only on `127.0.0.1` and needs a token that changes every time it starts.

## Commands

| Command | What it does |
|---|---|
| `claude-setup-sync` | Sync now. In a terminal, or with `--retry`, it also retries failed plugin installs |
| `claude-setup-sync status` | Show what is synced and what would change |
| `claude-setup-sync dry-run` | Show what a sync would change, without doing it |
| `claude-setup-sync log` | Show the end of the log |
| `claude-setup-sync gui` | Open the Claude Setup in your browser |
| `claude-setup-sync mcp` | Share MCP servers between the Claude apps now, and list them |
| `claude-setup-sync memory` | Sync Claude's memory with the store in `memory_remotes` now |

## Where things are

| What | Where |
|---|---|
| Library | The `library` branch of the repos in `remotes` |
| Local clone of the library | `~/.local/share/claude-setup-sync/library` |
| Last-sync state, log, failed plugin installs | `~/.local/state/claude-setup-sync/` (`base.json`, `sync.log`, `failed.json`) |
| Skills removed or overwritten by a sync (backup copies) | `~/.local/state/claude-setup-sync/removed/` and `conflicts/` |
| Settings | `~/.config/claude-setup-sync/config.json` (see above) |
| MCP master list | `~/.config/claude-setup-sync/mcp.json` (mode 600) |
| Memory | `~/.claude/projects/*/memory/`; local mirror, last-synced state and backups in `~/.local/state/claude-setup-sync/` (`memory-mirror`, `memory-base.json`, `memory-backups/`) |
| Rule backups | `~/.local/state/claude-setup-sync/rules-backups/` |
| Project index | `~/.local/share/claude-setup-sync/project-index.md` |

## Rules

- **Two library remotes disagree on a file:** the one listed first in `remotes` wins.
- **Both sides changed the same skill:** the library wins. The local version is copied to `conflicts/`.
- **Removed on one side, edited on the other:** the edit is kept.
- **A plugin fails to install** (e.g. it needs config values or asks you to approve a command): it is logged, the GUI shows "1 failed, see Sync tab" instead of "In sync", and it is retried after 24 hours. **Sync now**, or `claude-setup-sync` in a terminal, retries at once. Install it by hand with `claude plugin install <id>`, or, if its repo no longer exists, uninstall it on a computer that has it or put it in `ignore_plugins`.
- **A skill folder that is a symlink** (a skill you are developing in a repo) is uploaded but never overwritten locally.
- The `claude-plugins-official` marketplace is never removed.
