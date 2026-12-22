#!/usr/bin/env bash
# tsuro uninstall — full undo of scripts/setup.sh. Run after log-in if the
# extension is active; every part is independent and safe to run repeatedly.
set -euo pipefail

EXT_UUID="tsuro-wm@tsuro"
EXT_DIR="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

say() { printf '\n== %s ==\n' "$*"; }

say "GNOME extension (no sudo)"
rm -rf "$EXT_DIR"
if gnome-extensions list 2>/dev/null | grep -q "$EXT_UUID"; then
  gnome-extensions disable "$EXT_UUID" 2>/dev/null || true
fi
cur="$(gsettings get org.gnome.shell enabled-extensions)"
case "$cur" in
  *"$EXT_UUID"*)
    new="$(printf '%s' "$cur" \
      | sed -e "s/, '$EXT_UUID'//" \
            -e "s/'$EXT_UUID', //" \
            -e "s/\['$EXT_UUID'\]/@as []/")"
    gsettings set org.gnome.shell enabled-extensions "$new"
    ;;
esac
echo "removed $EXT_DIR and cleared its enabled-extensions entry"

say "uinput rule + input group (sudo)"
sudo rm -f /etc/udev/rules.d/60-tsuro-uinput.rules
sudo udevadm control --reload-rules
sudo udevadm trigger --name-match=uinput || true
if id -nG | grep -qw input; then
  sudo gpasswd -d "$USER" input || true
  echo "removed $USER from group 'input' (takes effect after next log-out/in)"
fi

say "global voice hotkey (no sudo)"
for p in $(gsettings get org.gnome.settings-daemon.plugins.media-keys custom-keybindings 2>/dev/null | grep -o "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom[0-9]*/" || true); do
  cmd="$(gsettings get "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$p" command 2>/dev/null || true)"
  case "$cmd" in
    *voice.trigger*) gsettings set "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$p" binding '' ;;
  esac
done
rm -f "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/tsuro/voice.trigger"
echo "voice hotkey unbound"

say "ydotool (sudo)"
systemctl --user disable --now tsuro-ydotoold.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/tsuro-ydotoold.service"
systemctl --user daemon-reload 2>/dev/null || true
sudo apt-get remove -y ydotool

say "xdg portal screenshot permission (no sudo)"
gdbus call --session \
  --dest org.freedesktop.impl.portal.PermissionStore \
  --object-path /org/freedesktop/impl/portal/PermissionStore \
  --method org.freedesktop.impl.portal.PermissionStore.Set \
  screenshot true screenshot "{'': ['no']}" "<''>" >/dev/null 2>&1 || true
echo "screenshot permission revoked for host apps (was: granted)"

say "local state (no sudo): transcripts and run files"
rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/tsuro"

say "Done"
echo "Log out/in to finish. ~/Documents/Tsuro is just source code —"
echo "delete that folder (and the GitHub repo) if you want tsuro fully gone."
