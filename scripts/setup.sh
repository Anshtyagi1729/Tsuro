#!/usr/bin/env bash
# tsuro one-time setup. Idempotent. Two steps need sudo; one log-out/in after.
# Usage: scripts/setup.sh [all|doctor]
#   all     — build Rust binary + Python env, install GNOME extension,
#             grant portal screenshot permission, set up uinput + ydotool,
#             register the Ctrl+Alt+V voice hotkey (default)
#   doctor  — verify the install: 7 core checks, each ✘ prints its fix
# Individual steps (build, ext, portal, udev, ydotool, voicekey, ytdlp,
# desktop) remain available for advanced users.
set -euo pipefail
cd "$(dirname "$0")/.."

EXT_UUID="tsuro-wm@tsuro"
EXT_DIR="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

say() { printf '\n== %s ==\n' "$*"; }

step_build() {
  say "Rust binary (debug)"
  cargo build
  say "Python env (voice extras: onnxruntime for Silero VAD)"
  uv sync --extra voice
}

step_ext() {
  say "GNOME extension: $EXT_UUID"
  mkdir -p "$EXT_DIR"
  cp extension/*.js extension/metadata.json "$EXT_DIR/"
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
  # GNOME cannot parent the portal's permission dialog for host processes,
  # so the grant lives in the portal's PermissionStore. Equivalent to
  # clicking "Allow" — silent screenshots for unsandboxed user processes.
  # Revocable: scripts/uninstall.sh.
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
    echo "Ctrl+Alt+V registered — press it anywhere to toggle hands-free voice mode"
  fi
}

step_ytdlp() {
  say "yt-dlp (sudo, optional — resolves video URLs for demos)"
  sudo apt-get install -y yt-dlp
}

step_doctor() {
  # Standalone verification: prints every check, exits 0 only when CORE passes.
  # Non-core (voice/browsing extras) are warnings and never fail the run.
  say "tsuro doctor"
  local pass=0 total=0 warn=0
  local out
  ok()   { printf '  ok   %s\n' "$1"; }
  fail() { printf '  FAIL %s — %s\n' "$1" "$2"; }
  dwarn(){ printf '  warn %s — %s\n' "$1" "$2"; }

  ok_core() { ok "$1"; pass=$((pass+1)); }
  bad_core() { fail "$1" "$2"; }

  # CORE 1: rust binary
  total=$((total+1))
  if [ -x target/debug/tsuro ]; then
    ok_core "rust binary (target/debug/tsuro)"
  else
    bad_core "rust binary (target/debug/tsuro)" "run scripts/setup.sh build"
  fi

  # CORE 2: extension ACTIVE
  total=$((total+1))
  out="$(gnome-extensions info "$EXT_UUID" 2>&1 || true)"
  case "$out" in
    *ACTIVE*) ok_core "gnome extension $EXT_UUID is ACTIVE" ;;
    *"doesn.t exist"*)
      bad_core "gnome extension $EXT_UUID" "not installed — run scripts/setup.sh all, then log out/in" ;;
    *)
      bad_core "gnome extension $EXT_UUID" "installed but not ACTIVE — run scripts/setup.sh all, then log out/in" ;;
  esac

  # CORE 3: portal screenshot permission
  total=$((total+1))
  out="$(gdbus call --session \
    --dest org.freedesktop.impl.portal.PermissionStore \
    --object-path /org/freedesktop/impl/portal/PermissionStore \
    --method org.freedesktop.impl.portal.PermissionStore.Lookup \
    screenshot screenshot 2>/dev/null || true)"
  case "$out" in
    *"''"*'yes'*) ok_core "portal screenshot permission granted" ;;
    *) bad_core "portal screenshot permission" "run scripts/setup.sh all" ;;
  esac

  # CORE 4a: uinput device mode
  total=$((total+1))
  if [ "$(stat -c %a /dev/uinput 2>/dev/null || true)" = 660 ]; then
    ok_core "/dev/uinput mode 660 (group-writable)"
  else
    bad_core "/dev/uinput mode 660" "run scripts/setup.sh all (sudo), then log out/in"
  fi

  # CORE 4b: input group membership
  total=$((total+1))
  if id -nG | grep -qw input; then
    ok_core "user is in group 'input'"
  else
    bad_core "user in group 'input'" "run scripts/setup.sh all (sudo), then log out/in"
  fi

  # CORE 5: ydotool daemon
  total=$((total+1))
  if [ "$(systemctl --user is-active tsuro-ydotoold 2>/dev/null || true)" = active ]; then
    ok_core "ydotoold user service active"
  else
    bad_core "ydotoold user service" \
      "run scripts/setup.sh all, then: systemctl --user start tsuro-ydotoold"
  fi

  # CORE 6: python env
  total=$((total+1))
  if uv run python -c "import httpx, faster_whisper" >/dev/null 2>&1; then
    ok_core "python env (httpx + faster_whisper importable)"
  else
    bad_core "python env (httpx + faster_whisper)" "run scripts/setup.sh build"
  fi

  # NON-CORE 7: voice stack (warnings only)
  if command -v parec >/dev/null 2>&1 || command -v arecord >/dev/null 2>&1; then
    ok "voice capture tool (parec/arecord)"
  else
    warn=$((warn+1))
    dwarn "voice capture tool" "install parec (pulseaudio-utils) or arecord (alsa-utils)"
  fi
  if uv run python -c "import onnxruntime" >/dev/null 2>&1; then
    ok "onnxruntime (Silero VAD)"
  else
    warn=$((warn+1))
    dwarn "onnxruntime (Silero VAD)" "run: uv sync --extra voice"
  fi
  local model="${XDG_DATA_HOME:-$HOME/.local/share}/tsuro/models/silero-vad.onnx"
  if [ -f "$model" ]; then
    ok "silero-vad model present"
  else
    warn=$((warn+1))
    dwarn "silero-vad model" "model auto-downloads on first voice use"
  fi

  # NON-CORE 8: global voice hotkey
  local out2=0
  for p in $(printf '%s' "$(gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings 2>/dev/null || true)" |
             grep -oE '/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom[0-9]+/'); do
    cmd="$(gsettings get "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$p" command 2>/dev/null || true)"
    case "$cmd" in *voice.trigger*) out2=1 ;; esac
  done
  if [ "$out2" = 1 ]; then
    ok "global voice hotkey (Ctrl+Alt+V)"
  else
    warn=$((warn+1))
    dwarn "global voice hotkey (Ctrl+Alt+V)" "run scripts/setup.sh all"
  fi

  # NON-CORE 9: browser control
  if command -v zen >/dev/null 2>&1 || command -v google-chrome >/dev/null 2>&1 \
    || command -v chromium >/dev/null 2>&1; then
    ok "browser control (zen/google-chrome/chromium in PATH)"
  else
    warn=$((warn+1))
    dwarn "browser control" "needs zen, google-chrome, or chromium in PATH (launched with --remote-debugging-port)"
  fi

  printf '\n%s/%s core checks passed' "$pass" "$total"
  [ "$warn" -gt 0 ] && printf ' (%s non-core warning%s)' "$warn" "$([ "$warn" -eq 1 ] || echo s)"
  echo
  [ "$pass" -eq "$total" ]
}

step_desktop() {
  say "desktop launcher (GNOME app grid)"
  cat > "$HOME/.local/share/applications/tsuro.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=tsuro
Comment=Local desktop agent
Exec=$PWD/scripts/tsuro
Terminal=true
Categories=Utility;System;
Keywords=agent;voice;desktop;
EOF
  echo "installed: $HOME/.local/share/applications/tsuro.desktop"
  echo "shows up in GNOME's app grid search (refresh if needed: nautilus -q)"
}

case "${1:-all}" in
  all) step_build; step_ext; step_portal; step_udev; step_ydotool; step_voicekey ;;
  build) step_build ;;
  ext) step_ext ;;
  portal) step_portal ;;
  udev) step_udev ;;
  ydotool) step_ydotool ;;
  voicekey) step_voicekey ;;
  ytdlp) step_ytdlp ;;
  desktop) step_desktop ;;
  doctor) step_doctor || exit $? ;;
  *) echo "usage: $0 [all|build|ext|portal|udev|ydotool|voicekey|ytdlp|desktop|doctor]" >&2; exit 2 ;;
esac

say "Done"
if [ -z "${TSURO_API_KEY:-}" ] && [ ! -f .env ]; then
  echo "!! no TSURO_API_KEY in env or .env — the agent will refuse to start."
  echo "   Put TSURO_API_KEY=sk-... in .env (chmod 600 .env)"
fi
echo
echo "Next: log out and back in once (extension JS cache + input group), then:"
echo "  scripts/setup.sh doctor   # verify everything is green"
echo "  uv run python agent/tui.py   # interactive agent (Ctrl-C quits, /help)"
echo "  uv run python agent/main.py \"<task>\"   # one-shot task"