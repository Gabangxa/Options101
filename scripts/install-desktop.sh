#!/usr/bin/env bash
# Install Options101 as a desktop app for this user, on Linux with systemd:
#
#   - a background service, options101.service, that runs the app from login on 127.0.0.1:8000
#   - an "Options101" entry in the applications menu that opens it in its own window
#   - an `options101` command that does the same from any folder
#
#   scripts/install-desktop.sh              install, or update after moving the repository
#   scripts/install-desktop.sh --uninstall  remove all three
#
# Everything goes in your home folder; no sudo. The command and the icon are links into this
# repository, so `git pull` updates them. After a pull that changes Python code, restart the
# service: systemctl --user restart options101
set -euo pipefail

REPO="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd -P)"
NAME=options101
PORT=8000
LAUNCHER="$REPO/scripts/options101-launch"
ICON_SRC="$REPO/src/cryptoptions/app/static/icon.svg"
UNIT="$HOME/.config/systemd/user/$NAME.service"
BIN="$HOME/.local/bin/$NAME"
APPS="$HOME/.local/share/applications"
DESKTOP="$APPS/$NAME.desktop"
ICON="$HOME/.local/share/icons/hicolor/scalable/apps/$NAME.svg"

die() { echo "$*" >&2; exit 1; }
running() { curl -fs -o /dev/null --max-time 2 "http://127.0.0.1:$PORT/api/status"; }

# ~/.local/bin/options101 may be something else, such as a pipx install: never replace or
# remove it unless it is this repository's launcher.
bin_is_ours() { [ ! -e "$BIN" ] && [ ! -L "$BIN" ] || [ "$(readlink -f "$BIN")" = "$LAUNCHER" ]; }

uninstall() {
  systemctl --user disable --now "$NAME.service" 2>/dev/null || true
  rm -f "$UNIT" "$DESKTOP" "$ICON"
  if bin_is_ours; then rm -f "$BIN"; else echo "Left $BIN alone: it is not this repository's launcher."; fi
  systemctl --user daemon-reload
  update-desktop-database "$APPS" 2>/dev/null || true
  echo "Removed the Options101 service, menu entry, icon and command."
  echo "Its window settings are in ~/.local/share/$NAME; delete that folder too if you want them gone."
}

install() {
  [ "$(uname -s)" = Linux ] || die "This installer is for Linux."
  systemctl --user show-environment >/dev/null 2>&1 || die "This needs systemd user services (systemctl --user)."
  command -v curl >/dev/null || die "This needs curl: sudo apt install curl"
  bin_is_ours || die "$BIN already exists and is not this repository's launcher. Move it away and run this again."

  if [ ! -x "$REPO/.venv/bin/options101" ]; then
    echo "Setting up the app's Python environment in $REPO/.venv (first time only)..."
    python3 -m venv "$REPO/.venv" || die "Could not create it. On Ubuntu, Debian and Mint: sudo apt install python3-venv"
    "$REPO/.venv/bin/pip" install --quiet -e "$REPO[app]"
  fi

  mkdir -p "$(dirname "$UNIT")" "$(dirname "$BIN")" "$APPS" "$(dirname "$ICON")"
  chmod +x "$LAUNCHER"
  ln -sfn "$LAUNCHER" "$BIN"
  ln -sfn "$ICON_SRC" "$ICON"

  cat >"$UNIT" <<EOF
[Unit]
Description=Options101 crypto options desk on http://127.0.0.1:$PORT (read-only)

[Service]
Type=simple
# The app reads your Bybit key from .env in the folder it starts in.
WorkingDirectory=$REPO
Environment=PYTHONUNBUFFERED=1
ExecStart="$REPO/.venv/bin/options101" --no-browser --port $PORT
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

  cat >"$DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Options101
GenericName=Crypto options desk
Comment=Bybit crypto options: prices, what-ifs and trade ideas
Exec="$BIN"
Icon=$ICON
Terminal=false
Categories=Office;Finance;
Keywords=options;crypto;bybit;
StartupNotify=true
StartupWMClass=Options101
EOF
  if command -v desktop-file-validate >/dev/null; then desktop-file-validate "$DESKTOP"; fi
  update-desktop-database "$APPS" 2>/dev/null || true

  if running && ! systemctl --user is-active --quiet "$NAME.service"; then
    echo "Note: a copy of Options101 started by hand is using port $PORT. The service takes over"
    echo "within a few seconds of it stopping."
  fi
  systemctl --user daemon-reload
  systemctl --user --quiet enable "$NAME.service"
  # restart rather than start, so that running this again applies an update
  systemctl --user restart "$NAME.service"
  for _ in $(seq 40); do
    if running; then break; fi
    sleep 0.25
  done
  running || echo "The service has not answered yet. If it does not, see why with: journalctl --user -u $NAME -n 50"

  echo "Installed Options101:"
  echo "  - it runs in the background from login, on http://127.0.0.1:$PORT"
  echo "  - open it from the applications menu, or type: $NAME"
  echo "  - stop or restart it: systemctl --user stop $NAME, systemctl --user restart $NAME"
  echo "  - its log: journalctl --user -u $NAME"
  echo "  - remove it: $REPO/scripts/install-desktop.sh --uninstall"
}

case "${1:-}" in
  "") install ;;
  --uninstall) uninstall ;;
  *) die "Usage: scripts/install-desktop.sh [--uninstall]" ;;
esac
