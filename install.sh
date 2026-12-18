#!/usr/bin/env bash
# Install skill-sync for the current user (Linux, systemd user units).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"

mkdir -p ~/.local/bin ~/.config/systemd/user
ln -sf "$here/skill_sync.py" ~/.local/bin/skill-sync
chmod +x "$here/skill_sync.py"
for u in skill-sync.service skill-sync.path skill-sync.timer; do
  ln -sf "$here/systemd/$u" ~/.config/systemd/user/$u
done
mkdir -p ~/.local/share/applications
cat > ~/.local/share/applications/skill-manager.desktop <<DESKTOP
[Desktop Entry]
Type=Application
Name=Skill Manager
Comment=Manage and sync Claude Code skills and plugins
Exec=$HOME/.local/bin/skill-sync gui
Icon=preferences-system
Terminal=false
Categories=Utility;
DESKTOP
systemctl --user daemon-reload
systemctl --user enable --now skill-sync.path skill-sync.timer
echo "Installed. First sync:"
~/.local/bin/skill-sync -v
