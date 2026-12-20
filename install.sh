#!/usr/bin/env bash
# Install claude-setup-sync for the current user (Linux, systemd user units).
# Also removes an older install under the tool's old name, skill-sync; its
# folders are moved to the new names by the first run.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"

# Old name (skill-sync): stop it so it cannot run while its folders move.
if systemctl --user list-unit-files 'skill-sync.*' 2>/dev/null | grep -q skill-sync; then
  systemctl --user disable --now skill-sync.path skill-sync.timer 2>/dev/null || true
  systemctl --user stop skill-sync.service 2>/dev/null || true
fi
pkill -f "skill-sync gui" 2>/dev/null || true
rm -f ~/.local/bin/skill-sync ~/.local/share/applications/skill-manager.desktop
rm -f ~/.config/systemd/user/skill-sync.service ~/.config/systemd/user/skill-sync.path ~/.config/systemd/user/skill-sync.timer

mkdir -p ~/.local/bin ~/.config/systemd/user
chmod +x "$here/setup_sync.py"
ln -sf "$here/setup_sync.py" ~/.local/bin/claude-setup-sync
for u in claude-setup-sync.service claude-setup-sync.path claude-setup-sync.timer; do
  ln -sf "$here/systemd/$u" ~/.config/systemd/user/$u
done
mkdir -p ~/.local/share/applications
cat > ~/.local/share/applications/claude-setup.desktop <<DESKTOP
[Desktop Entry]
Type=Application
Name=Claude Setup (web)
Comment=Browser version of Claude Setup (the native window has its own menu entry)
Exec=$HOME/.local/bin/claude-setup-sync gui
Icon=claude-setup-ui
Terminal=false
Categories=Utility;
NoDisplay=true
DESKTOP
systemctl --user daemon-reload
systemctl --user enable --now claude-setup-sync.path claude-setup-sync.timer
echo "Installed. First sync:"
~/.local/bin/claude-setup-sync -v
