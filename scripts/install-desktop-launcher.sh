#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Put an "SDR Hub" icon in the application menu and on the Desktop.
set -eu

ROOT="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
chmod +x "$ROOT/scripts/sdr-hub" "$ROOT/scripts/install-desktop-launcher.sh"

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA_HOME/applications"
mkdir -p "$APP_DIR"
ICON="$ROOT/assets/sdr-hub.svg"

ENTRY="[Desktop Entry]
Version=1.0
Type=Application
Name=SDR Hub
GenericName=Shared SDR waterfall and IQ hub
Comment=See the band and antenna performance, and share one SDR between skimmers
Exec=\"$ROOT/scripts/sdr-hub\"
Path=$ROOT
Icon=$ICON
Terminal=false
Categories=HamRadio;Network;
StartupNotify=false
"

printf '%s' "$ENTRY" > "$APP_DIR/sdr-hub.desktop"
chmod +x "$APP_DIR/sdr-hub.desktop"
echo "Installed menu entry: $APP_DIR/sdr-hub.desktop"

DESKTOP_DIR="$HOME/Desktop"
if command -v xdg-user-dir >/dev/null 2>&1; then
  DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
fi
if [ -d "$DESKTOP_DIR" ]; then
  printf '%s' "$ENTRY" > "$DESKTOP_DIR/SDR Hub.desktop"
  chmod +x "$DESKTOP_DIR/SDR Hub.desktop"
  command -v gio >/dev/null 2>&1 && gio set "$DESKTOP_DIR/SDR Hub.desktop" metadata::trusted true >/dev/null 2>&1 || true
  echo "Installed desktop icon: $DESKTOP_DIR/SDR Hub.desktop"
else
  echo "No Desktop folder found; the application menu entry is installed."
fi
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
echo "Done. Open SDR Hub from the menu or the Desktop icon."
