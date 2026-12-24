"""Tool schemas + dispatch. Results are plain dicts; errors are data, not exceptions.

One convention across both halves (Python and Rust):
  {"ok": true, "data": ...} — the tool executed. A shell command that exits
  non-zero is still "ok"; its exit_code lives in data for the model to reason about.
  {"ok": false, "error": {"code", "message", "hint"}} — a tool-level failure.
"""

import base64
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import browser

ROOT = Path(__file__).resolve().parent.parent
TSURO_BIN = ROOT / "target" / "debug" / "tsuro"

BASH_TIMEOUT_S = 30
BASH_CAP = 3072  # per stream; head only
OS_TIMEOUT_S = 20  # `tile --match` may poll up to 5s inside the binary

# ---- bash guard: best-effort refusal of catastrophic commands (not a sandbox) ----

_BLOCKED_PATTERNS = [
    re.compile(r"\bmkfs(\.\w+)?\b"),
    re.compile(r"\bdd\b[^;|&]*of=/dev/(sd|nvme|hd|mmcblk)"),
    re.compile(r">\s*/dev/(sd|nvme)"),
    re.compile(r":\(\)\s*\{.*\};\s*:"),  # fork bomb
    re.compile(r"\bchmod\s+-R\s+777\s+/"),
    re.compile(r"\b(shutdown|reboot|poweroff|halt)\b"),
    re.compile(r"\b(?:curl|wget)\b[^|;]*\|\s*(?:sudo\s+)?(?:ba|z|fi|da)?sh\b"),  # download-pipe-to-shell
]

_ROOTY_TARGETS = {
    "/", "~", "$HOME", "/home", "/root", "/etc", "/usr", "/var",
    "/boot", "/bin", "/sbin", "/lib", "/opt", "/srv",
}


def _guard_reason(command: str):
    for pat in _BLOCKED_PATTERNS:
        if pat.search(command):
            return f"matches catastrophic pattern: {pat.pattern}"
    m = re.search(r"\brm\s+(?:-\S+\s+)*(.+)$", command)
    if m:
        for tok in re.split(r"\s+", m.group(1).strip()):
            tok = tok.rstrip("/") or tok
            if tok in _ROOTY_TARGETS:
                return f"rm targets a filesystem root: {tok}"
    return None


def _err(code, message, hint=None):
    e = {"code": code, "message": message}
    if hint:
        e["hint"] = hint
    return {"ok": False, "error": e}


def _cap(s, limit=BASH_CAP):
    s = s or ""
    if len(s) <= limit:
        return s
    return s[:limit] + "\n…[truncated]"


# ---- the run_os bridge: one argv in, one JSON line out ----

def run_os(*args):
    if not TSURO_BIN.exists():
        return _err("tsuro_binary_missing", f"{TSURO_BIN} not built", "run: cargo build")
    try:
        p = subprocess.run(
            [str(TSURO_BIN), *args], capture_output=True, text=True, timeout=OS_TIMEOUT_S
        )
    except subprocess.TimeoutExpired:
        return _err("tsuro_timeout", f"tsuro {' '.join(args)} exceeded {OS_TIMEOUT_S}s")
    stdout = (p.stdout or "").strip()
    line = stdout.splitlines()[-1] if stdout else ""
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        err_tail = (p.stderr or "").strip()[:200]
        return _err(
            "tsuro_bad_output",
            f"stdout={line[:120]!r} stderr={err_tail!r}",
            "contract violation — one JSON line expected; report this",
        )


# ---- bash ----

def run_bash(command, background=False):
    """Run a shell command. background=True: detach immediately (GUI apps).

    Foreground calls capture output; a backgrounded GUI app would otherwise
    inherit our pipes and block capture until it exits (or the 30s timeout).
    """
    reason = _guard_reason(command)
    if reason:
        return _err(
            "blocked_command",
            f"refused: {reason}",
            "the guard is intentionally narrow; do the task a safer way",
        )
    if background:
        p = subprocess.Popen(
            ["bash", "-lc", command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return {"ok": True, "data": {"pid": p.pid, "launched": command}}
    try:
        p = subprocess.run(
            ["bash", "-lc", command], capture_output=True, text=True, timeout=BASH_TIMEOUT_S
        )
    except subprocess.TimeoutExpired:
        return _err(
            "bash_timeout",
            f"command exceeded {BASH_TIMEOUT_S}s",
            "for GUI apps use background=true; otherwise redirect with >/dev/null 2>&1",
        )
    return {
        "ok": True,
        "data": {
            "exit_code": p.returncode,
            "stdout": _cap(p.stdout),
            "stderr": _cap(p.stderr),
            "truncated": len(p.stdout or "") > BASH_CAP or len(p.stderr or "") > BASH_CAP,
        },
    }


# ---- windows ----

def _need(args, key):
    if key not in args:
        raise ValueError(f"missing required argument: {key}")
    return args[key]


def run_windows(args):
    action = args.get("action")
    if action == "list":
        cmd = ["windows"]
        if args.get("match"):
            cmd.append(str(args["match"]))
        return run_os(*cmd)
    if action == "focus":
        return run_os("focus", str(_need(args, "id")))
    if action == "move":
        return run_os(
            "move", *(str(_need(args, k)) for k in ("id", "x", "y", "w", "h"))
        )
    if action == "wait":
        return run_os(
            "wait", str(_need(args, "match")),
            "--count", str(args.get("count", 1)),
            "--timeout-ms", str(args.get("timeout_ms", 5000)),
        )
    if action == "tile":
        ids = args.get("ids") or []
        if ids:
            return run_os("tile", "2x2", *(str(i) for i in ids))
        match = args.get("match")
        if not match:
            return _err(
                "bad_request",
                "tile needs ids or match",
                "pass the 4 ids from windows list, or match + count",
            )
        return run_os(
            "tile", "2x2",
            "--match", str(match),
            "--count", str(args.get("count", 4)),
            "--timeout-ms", str(args.get("timeout_ms", 5000)),
        )
    return _err("bad_request", f"unknown windows action: {action!r}", "use list|focus|move|tile")


# ---- see ----

def run_see(args):
    action = args.get("action")
    if action == "screenshot":
        r = run_os("shot")
        if not r.get("ok"):
            return r
        data = r.get("data", {})
        try:
            png = Path(data["path"]).read_bytes()
        except (OSError, KeyError) as e:
            return _err("screenshot_read_failed", str(e))
        # `_image` is lifted out by the loop and attached as a follow-up user
        # message — the tool message itself stays text-only.
        return {
            "ok": True,
            "data": data,
            "_image": {"url": "data:image/png;base64," + base64.b64encode(png).decode()},
        }
    if action == "click-xy":
        return run_os("click-xy", str(_need(args, "x")), str(_need(args, "y")))
    if action == "drag":
        return run_os(
            "drag",
            *(str(_need(args, k)) for k in ("x1", "y1", "x2", "y2")),
        )
    if action == "type":
        return run_os("type", str(_need(args, "text")))
    if action == "press":
        return run_os("key", str(_need(args, "keys")))
    return _err("bad_request", f"unknown see action: {action!r}", "use screenshot|click-xy|drag|type|press")


def _can_click():
    """Synthetic input is ready: ydotool installed and either /dev/uinput is
    directly writable or the ydotoold socket is up (daemon does the uinput)."""
    if shutil.which("ydotool") is None:
        return False
    if os.access("/dev/uinput", os.W_OK):
        return True
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.exists(os.path.join(runtime, ".ydotool_socket"))


def see_schema(can_click):
    actions = ["screenshot", "click-xy", "drag", "type", "press"] if can_click else ["screenshot"]
    note = (
        ""
        if can_click
        else " Input actions are not available on this machine yet (needs scripts/setup.sh udev + ydotool)."
    )
    return {
        "type": "function",
        "function": {
            "name": "see",
            "description": "Look at the screen and act on it. screenshot captures the whole screen and "
            "attaches the image. click-xy clicks at x,y given as pixel coordinates in the latest "
            "screenshot image (tsuro maps them to the screen). drag presses at x1,y1, moves, and "
            "releases at x2,y2 — draw a stroke or rubber-band-select in canvas apps (pick the shape "
            "tool with click-xy first). type types text into the focused control. press sends a key "
            "combo like 'ctrl+l', 'Return', 'Tab'. Click a field first if it is not focused. Use see "
            "only when bash/windows cannot reveal or do it." + note,
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": actions},
                    "x": {"type": "integer", "description": "click-xy: pixel x in the latest screenshot"},
                    "y": {"type": "integer", "description": "click-xy: pixel y in the latest screenshot"},
                    "x1": {"type": "integer", "description": "drag: start pixel x in the latest screenshot"},
                    "y1": {"type": "integer", "description": "drag: start pixel y in the latest screenshot"},
                    "x2": {"type": "integer", "description": "drag: end pixel x in the latest screenshot"},
                    "y2": {"type": "integer", "description": "drag: end pixel y in the latest screenshot"},
                    "text": {"type": "string", "description": "type: literal text to type"},
                    "keys": {"type": "string", "description": "press: key combo like ctrl+l or Return"},
                },
                "required": ["action"],
            },
        },
    }


# ---- ui (semantic AT-SPI) ----

def run_ui(args):
    action = args.get("action")
    win = [str(args["win_id"])] if "win_id" in args else []
    if action == "tree":
        return run_os("uitree", *win)
    if action == "press":
        return run_os("key", str(_need(args, "keys")))
    if action == "click":
        return run_os("uiclick", str(_need(args, "ref")), *win)
    if action == "type":
        return run_os("uitype", str(_need(args, "ref")), str(_need(args, "text")), *win)
    return _err("bad_request", f"unknown ui action: {action!r}", "use tree|click|type|press")


BROWSER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "browser",
        "description": "Browser control over DevTools (Chrome CDP / Firefox+Zen "
        "BiDi), no screenshots. launch starts/attaches with remote debugging; "
        "snapshot gives visible page text + interactive elements as @eN refs "
        "(valid until the next snapshot); click/type act on refs; open/tabs/eval/"
        "back/forward/reload/close manage the page. Fall back to see for visual "
        "layout, captchas, video/canvas, or sites that reject synthetic clicks.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "launch", "tabs", "open", "snapshot", "click", "type",
                        "press", "eval", "back", "forward", "reload", "close",
                    ],
                },
                "url": {"type": "string", "description": "open/launch: URL (scheme optional)"},
                "new_tab": {
                    "type": "boolean",
                    "description": "open: create a new tab instead of navigating current",
                },
                "tab": {"type": "string", "description": "tab id from tabs/open; default current tab"},
                "ref": {"type": "string", "description": "click/type: @eN from the latest snapshot"},
                "text": {"type": "string", "description": "type: literal text to enter"},
                "submit": {
                    "type": "boolean",
                    "description": "type: submit the field's form after typing",
                },
                "keys": {
                    "type": "string",
                    "description": "press: key combo like Enter, Escape, Tab, ctrl+a",
                },
                "script": {
                    "type": "string",
                    "description": "eval: JS expression/statements, awaited; JSON-serializable result",
                },
                "browser": {
                    "type": "string",
                    "enum": ["auto", "zen", "chrome", "firefox"],
                    "description": "launch: which browser (default auto prefers zen)",
                },
            },
            "required": ["action"],
        },
    },
}

UI_SCHEMA = {
    "type": "function",
    "function": {
        "name": "ui",
        "description": "Semantic in-app control, no screenshots. tree: list a window's "
        "interactive elements as @eN refs with roles and names. click: activate a ref. "
        "type: set text on a ref. press: send a key combo. Refs are valid only until the "
        "next ui tree of that window; results always name what was acted on, so a stale "
        "ref is visible. Prefer ui over see for anything inside a window.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["tree", "click", "type", "press"]},
                "win_id": {
                    "type": "integer",
                    "description": "window id from windows list; default: focused window or most recent tree",
                },
                "ref": {"type": "string", "description": "@eN from the latest ui tree"},
                "text": {"type": "string", "description": "type: text to set on the ref"},
                "keys": {"type": "string", "description": "press: combo like ctrl+l or Return"},
            },
            "required": ["action"],
        },
    },
}


# ---- schemas ----

BASH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a shell command on the host (30s timeout, ~4KB output). "
        "The preferred tool for: launching apps, opening URLs, files, gsettings, "
        "pactl, yt-dlp — anything the shell can do. Launch GUI apps that keep "
        "running (browsers, editors) with background=true. Combine independent "
        "commands into one call.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "background": {
                    "type": "boolean",
                    "description": "Detach and return immediately (no output captured). "
                    "Use for GUI apps that keep running: browsers, editors, media players.",
                },
            },
            "required": ["command"],
        },
    },
}

WINDOWS_SCHEMA = {
    "type": "function",
    "function": {
        "name": "windows",
        "description": "GNOME window control: list / focus / move / tile / wait. Window ids "
        "come from list. wait polls until count windows match and focuses the newest one "
        "(use it right after launching a GUI app). Results include the active window and "
        "the list, so no re-check is needed.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "focus", "move", "tile", "wait"]},
                "match": {
                    "type": "string",
                    "description": "list/wait: filter by wm_class/title substring. "
                    "tile: poll until count windows match.",
                },
                "id": {"type": "integer"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "w": {"type": "integer"},
                "h": {"type": "integer"},
                "layout": {"type": "string", "enum": ["2x2"]},
                "ids": {"type": "array", "items": {"type": "integer"}, "description": "tile: 4 window ids"},
                "count": {"type": "integer", "description": "tile with match: windows to wait for (default 4)"},
                "timeout_ms": {"type": "integer", "description": "tile with match: poll budget in ms (default 5000)"},
            },
            "required": ["action"],
        },
    },
}


# ---- entry points used by the loop ----

def dispatch(name, args):
    """Execute one tool call. Always returns a JSON-serializable dict, errors included."""
    if name == "bash":
        return run_bash(args.get("command", ""), background=args.get("background") is True)
    if name == "windows":
        try:
            return run_windows(args)
        except ValueError as e:
            return _err("bad_request", str(e), "check the required arguments for this action")
    if name == "browser":
        return browser.run(args if isinstance(args, dict) else {})
    if name == "see":
        try:
            return run_see(args)
        except ValueError as e:
            return _err("bad_request", str(e), "screenshot needs no args; click-xy needs x and y")
    if name == "ui":
        try:
            return run_ui(args)
        except ValueError as e:
            return _err("bad_request", str(e), "check the required arguments for this action")
    return _err("unknown_tool", f"no tool named {name!r}", "call only advertised tools")


def build_toolset(client):
    """Register the tools that actually work on this machine right now."""
    toolset = [BASH_SCHEMA]
    if browser.available():
        toolset.append(BROWSER_SCHEMA)
    probe = run_os("windows")
    if probe.get("ok"):
        toolset.append(WINDOWS_SCHEMA)
    else:
        err = probe.get("error", {})
        hint = err.get("hint") or err.get("message") or "?"
        print(f"[doctor] windows tool off for this run: {err.get('code', '?')} — {hint}")
    if client.probe_vision():
        toolset.append(see_schema(_can_click()))
    else:
        print("[doctor] see tool off: this model is text-only on the endpoint")
    probe = run_os("uicheck")
    if probe.get("ok"):
        toolset.append(UI_SCHEMA)
    else:
        err = probe.get("error", {})
        print(f"[doctor] ui tool off: {err.get('code', '?')} — {err.get('hint') or err.get('message', '?')}")
    return toolset
