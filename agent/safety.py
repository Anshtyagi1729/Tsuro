"""Static safety gate for tsuro tool calls (safe mode).

risky(name, args) is a pure classifier: it returns a short human reason when
a tool call is destructive and None otherwise — no I/O, no model judgment, so
the model never rates its own actions. The classifier is intentionally narrow
(first match wins); anything not listed below passes.

browser is v1-ungated by design: its actions are DOM-level (@eN refs, not
pixels), precise, and fully logged in the transcript, so they never trip a
confirmation gate.
"""

import re
import shlex

_ROOT_TOOLS = {"sudo", "su", "doas", "pkexec"}
_DESTRUCTIVE = {
    "rm", "rmdir", "dd", "shred", "kill", "pkill", "killall",
    "shutdown", "reboot", "halt", "poweroff", "crontab",
    "fdisk", "sfdisk", "parted", "wipefs",
}
_UNINSTALLERS = {
    "apt": {"remove", "purge", "autoremove"},
    "apt-get": {"remove", "purge", "autoremove"},
    "dnf": {"remove"},
    "snap": {"remove"},
    "flatpak": {"uninstall"},
}
_SYSTEMCTL = {"stop", "disable", "mask", "reboot", "poweroff"}

# Normalized answers for the voice confirm; compare with _norm(text).
YES = {"yes", "yeah", "yep", "sure", "do it", "go ahead", "confirm", "allow", "ok", "okay"}
NO = {"no", "nope", "stop", "cancel", "don't", "dont", "never mind", "nevermind"}


def _norm(text):
    """Normalize a phrase for YES/NO matching (same semantics as tui._phrase)."""
    return re.sub(r"[^a-z0-9' ]+", "", text.lower()).strip()


def _cap(text, limit=120):
    return text if len(text) <= limit else text[:limit]


def _sub(argv):
    """First non-flag token after argv[0] — the subcommand, when there is one."""
    for arg in argv[1:]:
        if not arg.startswith("-"):
            return arg
    return ""


def _bash_reason(argv):
    argv0 = argv[0]
    sub = _sub(argv)
    if argv0 in _ROOT_TOOLS:
        return f"{argv0} (runs as root)"
    if argv0 in _DESTRUCTIVE:
        return f"{argv0} (destructive)"
    if argv0.startswith("mkfs"):
        return "mkfs (formats a disk)"
    if argv0 == "git" and sub == "push" and any(a in {"--force", "-f"} for a in argv[1:]):
        return "git push --force (rewrites remote history)"
    if argv0 == "pacman" and any(a.startswith("-R") for a in argv[1:]):
        return "pacman (uninstalls packages)"
    if argv0 in _UNINSTALLERS and sub in _UNINSTALLERS[argv0]:
        return f"{argv0} (uninstalls packages)"
    if (argv0 == "gsettings" and sub == "set") or (argv0 == "dconf" and sub == "write"):
        return "changes system settings"
    if argv0 == "systemctl" and sub in _SYSTEMCTL:
        return f"systemctl {sub}"
    if argv0 in {"chmod", "chown"} and any(a.startswith("-R") for a in argv[1:]):
        return f"{argv0} -R (recursive permissions)"
    devices = [a for a in argv
               if a.startswith(("/dev/sd", "/dev/nvme", "/dev/mmcblk"))]
    if devices:
        # Only write-capable commands and redirections trip this — gating
        # read-only listings (lsblk, fdisk -l, smartctl) would train
        # reflexive approvals and erode the gate.
        if argv0 in {"dd", "cp", "mv", "tee", "cat", "rsync", "ddrescue", "badblocks", "nvme"}:
            return f"{argv0} (writes to a raw disk device)"
        if ">" in argv or ">>" in argv:
            return "redirects output to a raw disk device"
    return None


def risky(name, args):
    """Return a short reason string when the tool call is destructive, else None."""
    args = args if isinstance(args, dict) else {}
    if name == "bash":
        try:
            argv = shlex.split(args.get("command", ""))
        except ValueError:
            return "command could not be parsed for review"
        return _bash_reason(argv) if argv else None
    if name == "see" and args.get("action") == "click-xy":
        return "click on screen (acts blindly on pixels)"
    if name == "see" and args.get("action") == "drag":
        return "drag on screen (acts blindly on pixels)"
    if name == "windows" and args.get("action") == "close":
        return "closing a window (may lose unsaved work)"
    return None


def describe(name, args):
    """One-line summary of the call, for the confirm prompt."""
    args = args if isinstance(args, dict) else {}
    if name == "bash":
        return _cap(str(args.get("command", "")))
    if name == "see" and args.get("action") == "click-xy":
        return f"click at ({args.get('x')}, {args.get('y')})"
    if name == "see" and args.get("action") == "drag":
        return (
            f"drag ({args.get('x1')}, {args.get('y1')}) to ({args.get('x2')}, {args.get('y2')})"
        )
    if name == "windows" and args.get("action") == "close":
        return f"close window {args.get('id') or args.get('match')}"
    return _cap(f"{name} {args}")
