# claude-setup-sync

`claude-setup-sync` keeps your Claude setup the same everywhere:

- **Skills and plugins** on every computer, through a git library you own
- **MCP servers** in every Claude app on a computer (Claude Code, Claude Desktop, VS Code), and, if you tick them, on your other computers too

It comes with a small web GUI, **Claude Setup**. Linux, Python 3.10+ standard library only, systemd user units.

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
| `ignore_skills`, `ignore_plugins` | Names never synced |

## GUI

Open **Claude Setup** from the app menu, or run `claude-setup-sync gui`. It opens in your browser:

- **Skills:** switch each skill on/off, view it, open its folder, remove it, create a new one, or add one from a `.zip`/`.skill` file (drag it onto the page) or a folder
- **Plugins:** switch on/off, update, uninstall, and search your marketplaces to install new ones
- **Marketplaces:** add or remove
- **MCP servers:** every MCP server on this computer, with a tick box per Claude app and one to share it with your other computers; add, edit (tokens stay hidden as •••; you are warned before an edit removes or replaces one; an authorization helper builds the header) or remove
- **Sync:** where the library is, and the log

Every change syncs to your other computers within a few seconds. A switched-off skill moves to `~/.claude/skills-disabled/`, which Claude Code does not load. Skills and plugins from your claude.ai account are listed read-only.

The manager stops by itself about 45 s after you close its tab. It listens only on `127.0.0.1` and needs a token that changes every time it starts.

## Commands

| Command | What it does |
|---|---|
| `claude-setup-sync` | Sync now |
| `claude-setup-sync status` | Show what is synced and what would change |
| `claude-setup-sync dry-run` | Show what a sync would change, without doing it |
| `claude-setup-sync log` | Show the end of the log |
| `claude-setup-sync gui` | Open the Claude Setup in your browser |
| `claude-setup-sync mcp` | Share MCP servers between the Claude apps now, and list them |

## Where things are

| What | Where |
|---|---|
| Library | The `library` branch of the repos in `remotes` |
| Local clone of the library | `~/.local/share/claude-setup-sync/library` |
| Last-sync state, log | `~/.local/state/claude-setup-sync/` |
| Skills removed or overwritten by a sync (backup copies) | `~/.local/state/claude-setup-sync/removed/` and `conflicts/` |
| Settings | `~/.config/claude-setup-sync/config.json` (see above) |
| MCP master list | `~/.config/claude-setup-sync/mcp.json` (mode 600) |

## Rules

- **Two library remotes disagree on a file:** the one listed first in `remotes` wins.
- **Both sides changed the same skill:** the library wins. The local version is copied to `conflicts/`.
- **Removed on one side, edited on the other:** the edit is kept.
- **A plugin fails to install** (e.g. it needs config values or asks you to approve a command): it is logged and retried on every run. Install it by hand once with `claude plugin install <id>`.
- **A skill folder that is a symlink** (a skill you are developing in a repo) is uploaded but never overwritten locally.
- The `claude-plugins-official` marketplace is never removed.
