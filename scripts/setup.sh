#!/usr/bin/env bash
# tsuro one-time setup. Idempotent. Two steps need sudo; one log-out/in after.
# Usage: scripts/setup.sh [all|build|ext|udev|ydotool]   (default: all)
set -euo pipefail
cd "$(dirname "$0")/.."

EXT_UUID="tsuro-wm@tsuro"
EXT_DIR="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

say() { printf '\n== %s ==\n' "$*"; }

step_build() {
  say "Rust binary (debug)"
  cargo build
  say "Python env"
  uv sync
}

step_ext() {
  say "GNOME extension: $EXT_UUID"
  mkdir -p "$EXT_DIR"
  cp extension/extension.js extension/metadata.json "$EXT_DIR/"
  # Enable now; actually activates at next log-in (GNOME caches JS modules).
  cur="$(gsettings get org.gnome.shell enabled-extensions)"
  case "$cur" in
    *"$EXT_UUID"*) : ;;
    "@as []") gsettings set org.gnome.shell enabled-extensions "['$EXT_UUID']" ;;
    *) gsettings set org.gnome.shell enabled-extensions "$(printf '%s' "$cur" | sed "s/']\$/', '$EXT_UUID']/")" ;;
  esac
  echo "installed to $EXT_DIR (active after next log-out/in)"
}

step_portal() {
  say "xdg portal screenshot permission (no sudo)"
  # GNOME 50 cannot parent the portal's permission dialog for host processes
  # (verified: instant deny + "Failed to associate portal window with parent
  # window" in the journal), so the grant lives in the portal's PermissionStore.
  # It keys host apps by '' — equivalent to clicking "Allow": silent
  # screenshots for unsandboxed processes run by your user. Revocable:
  # scripts/uninstall.sh.
  gdbus call --session \
    --dest org.freedesktop.impl.portal.PermissionStore \
    --object-path /org/freedesktop/impl/portal/PermissionStore \
    --method org.freedesktop.impl.portal.PermissionStore.Set \
    screenshot true screenshot "{'': ['yes']}" "<''>" >/dev/null
  echo "screenshot permission granted for host apps (revoke: scripts/uninstall.sh)"
}

step_udev() {
  say "uinput permissions (sudo)"
  sudo tee /etc/udev/rules.d/60-tsuro-uinput.rules >/dev/null <<'EOF'
# tsuro agent: allow uinput group members to create virtual input devices
KERNEL=="uinput", GROUP="input", MODE="0660"
EOF
  sudo udevadm control --reload-rules
  sudo udevadm trigger --name-match=uinput || true
  if ! id -nG | grep -qw input; then
    sudo usermod -aG input "$USER"
    echo "added $USER to group 'input' (takes effect after next log-out/in)"
  fi
}

step_ydotool() {
  say "ydotool (sudo apt; daemon runs as your user, no root service)"
  sudo apt-get install -y ydotool
  mkdir -p "$HOME/.config/systemd/user"
  cp scripts/tsuro-ydotoold.service "$HOME/.config/systemd/user/tsuro-ydotoold.service"
  systemctl --user daemon-reload
  systemctl --user enable tsuro-ydotoold.service
  systemctl --user restart tsuro-ydotoold.service 2>/dev/null || true
  echo "ydotoold user service enabled (starts at login; sg input handles group)"
}

step_voicekey() {
  say "global voice hotkey: Ctrl+Alt+V (no sudo)"
  local SCHEMA='org.gnome.settings-daemon.plugins.media-keys'
  local KEY='/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings'
  local cur idx path
  cur="$(gsettings get $SCHEMA custom-keybindings)"
  if printf '%s' "$cur" | grep -q "voice.trigger"; then
    echo "hotkey already registered (Ctrl+Alt+V)"
  else
    idx=0
    while printf '%s' "$cur" | grep -q "custom$idx/"; do idx=$((idx+1)); done
    path="$KEY/custom$idx/"
    case "$cur" in
      "@as []") gsettings set $SCHEMA custom-keybindings "['$path']" ;;
      *) gsettings set $SCHEMA custom-keybindings "$(printf '%s' "$cur" | sed "s|'\]\$|', '$path']|")" ;;
    esac
    gsettings set org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$path name 'tsuro voice'
    gsettings set org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$path \
      command "mkdir -p /run/user/$(id -u)/tsuro && touch /run/user/$(id -u)/tsuro/voice.trigger"
    gsettings set org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$path binding '<Control><Alt>v'
    echo "Ctrl+Alt+V registered — press it anywhere to push to talk"
  fi
}

step_ytdlp() {
  say "yt-dlp (sudo, optional — resolves video URLs for demos)"
  sudo apt-get install -y yt-dlp
}

case "${1:-all}" in
  build) step_build ;;
  ext) step_ext ;;
  portal) step_portal ;;
  udev) step_udev ;;
  ydotool) step_ydotool ;;
  voicekey) step_voicekey ;;
  ytdlp) step_ytdlp ;;
  all) step_build; step_ext; step_portal; step_udev; step_ydotool; step_voicekey ;;
  *) echo "usage: $0 [all|build|ext|portal|udev|ydotool|voicekey|ytdlp]" >&2; exit 2 ;;
esac

say "Reminder"
if [ -z "${TSURO_API_KEY:-}" ] && [ ! -f .env ]; then
  echo "!! no TSURO_API_KEY in env or .env — the agent will refuse to start."
fi
echo "Log out and back in once (extension JS cache + input group), then:"
echo "  cargo test && target/debug/tsuro windows && uv run python agent/main.py \"run date via bash and tell me the time\""
