#!/bin/sh
# Menu entry + icon for the native window. Usage: ./install-desktop.sh [path/to/claude-setup-ui]
set -e
here="$(cd "$(dirname "$0")" && pwd)"
bin="$(readlink -f "${1:-$here/target/release/claude-setup-ui}")"
[ -x "$bin" ] || { echo "binary not found: $bin (run: cargo build --release)"; exit 1; }
mkdir -p ~/.local/share/applications ~/.local/share/icons/hicolor/256x256/apps
cp "$here/assets/icon.png" ~/.local/share/icons/hicolor/256x256/apps/claude-setup-ui.png
cat > ~/.local/share/applications/claude-setup-ui.desktop <<DESK
[Desktop Entry]
Type=Application
Name=Claude Setup
Comment=Manage and sync Claude skills, plugins, MCP servers and memory
Exec=$bin
Icon=claude-setup-ui
Terminal=false
Categories=Utility;
StartupWMClass=claude-setup-ui
DESK
update-desktop-database ~/.local/share/applications 2>/dev/null || true
gtk-update-icon-cache -q ~/.local/share/icons/hicolor 2>/dev/null || true
echo "installed: $bin"
