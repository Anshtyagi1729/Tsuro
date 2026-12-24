"""tsuro TUI — a tiny interactive agent loop. ANSI colors, zero new dependencies
(beyond on-device faster-whisper for STT).

Usage: uv run python agent/tui.py [--voice]
Commands: /help /tools /model /safe /yolo /voice /redo /transcript /clear /exit
Ctrl-C at the prompt (or Ctrl-D, or /exit) quits; Ctrl-C during a task aborts
the task and your conversation context survives.
Voice mode (/voice, Alt+V, F9, or the global Ctrl+Alt+V) listens hands-free:
speak to act, talk again while it works to interrupt and redirect, say
"voice off" or press Ctrl-C to leave voice mode. Leaving voice mode never
cancels a running task — it waits for it to finish; Ctrl-C while waiting
cancels the task, and a second Ctrl-C detaches from it. It only listens —
replies are printed, never spoken.
"""

import json
import os
import queue
import re
import select
import sys
import termios
import threading
import time
import tty
import uuid

import llm
import safety
import tools
import voice
from main import SYSTEM, _patch_dangling_tool_calls, open_transcript, run_task, runs_dir

_COLOR = sys.stdout.isatty()
_IO_LOCK = threading.RLock()
_STATUS = {"text": None}


def paint(code, s):
    return f"\x1b[{code}m{s}\x1b[0m" if _COLOR else s


BOLD, DIM, CYAN, GREEN, YELLOW, RED = "1", "2", "36", "32", "33", "31"


def _draw_status_locked(text):
    """Ephemeral bottom status line (TTY only). Caller holds _IO_LOCK."""
    prev = _STATUS["text"]
    if not _COLOR:
        _STATUS["text"] = text
        return
    if text:
        if text != prev:
            sys.stdout.write("\r\x1b[K" + paint(DIM, text))
            sys.stdout.flush()
            _STATUS["text"] = text
    elif prev is not None:
        sys.stdout.write("\r\x1b[K")
        sys.stdout.flush()
        _STATUS["text"] = None


def status(text):
    with _IO_LOCK:
        _draw_status_locked(text)


def dim_line(text):
    with _IO_LOCK:
        _draw_status_locked(None)
        print(paint(DIM, text), flush=True)


def say(kind, text):
    with _IO_LOCK:
        _draw_status_locked(None)
        if kind == "action":
            print(paint(CYAN, f"  → {text}"), flush=True)
        elif kind == "reply":
            print(paint(GREEN + ";1", render(text)), flush=True)
        elif kind == "error":
            print(paint(RED, f"[error] {text}"), flush=True)
        else:
            print(paint(YELLOW, str(text)), flush=True)


def you_line(text):
    with _IO_LOCK:
        _draw_status_locked(None)
        print(paint(BOLD, "you: ") + text, flush=True)


def render(text):
    """Markdown-lite for the terminal: **bold** and `code`."""
    text = re.sub(r"\*\*(.+?)\*\*", lambda m: paint(BOLD, m.group(1)), str(text))
    text = re.sub(r"`([^`\n]+)`", lambda m: paint(CYAN, m.group(1)), text)
    return text


_VOICE_KEY_SEQS = (b"\x1bv", b"\x1bV", b"\x1b[20~")


def _is_voice_key(data: bytes) -> bool:
    """Alt+V (ESC v) or F9 (ESC [ 2 0 ~) — the in-terminal voice keys."""
    return any(seq in data for seq in _VOICE_KEY_SEQS)


def _scan_control_keys(pending, data):
    """Accumulate bytes across reads; return (exit_requested, new_pending).

    key sequences can split across os.read calls; keep the longest matching
    suffix so Alt+V/F9 never get lost between 50ms polls.
    """
    buf = pending + data
    if _is_voice_key(buf) or b"\x03" in buf or b"\x04" in buf:
        return True, b""
    keep = 0
    for seq in _VOICE_KEY_SEQS:
        for n in range(1, len(seq)):
            if buf.endswith(seq[:n]):
                keep = max(keep, n)
    return False, buf[-keep:] if keep else b""


def _enter_cbreak():
    """Switch stdin to cbreak (still allowing signals). Returns (fd, old)."""
    if not sys.stdin.isatty():
        return None, None
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    return fd, old


def _restore_term(fd, old):
    if fd is not None and old is not None:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def prompt_line(prompt):
    """cbreak prompt with hotkeys. Returns (line, None) | (None, 'voice') | (None, 'quit').

    Alt+V or F9 toggles hands-free voice mode; the GNOME global keybinding
    touches the trigger file which is polled here too. Ctrl-C / Ctrl-D quit.
    """
    if not sys.stdin.isatty():
        # non-interactive (piped/mock): plain input, still honor the trigger
        try:
            line = input(prompt).strip()
        except EOFError:
            return None, "quit"
        except KeyboardInterrupt:
            return None, "quit"
        if voice.consume_trigger():
            return None, "voice"
        return line, None

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    buf = []
    esc = b""
    try:
        sys.stdout.write(prompt)
        sys.stdout.flush()
        while True:
            if voice.consume_trigger():
                print()
                return None, "voice"
            r, _, _ = select.select([sys.stdin], [], [], 0.25)
            if not r:
                continue
            data = os.read(fd, 64)
            i = 0
            while i < len(data):
                b = data[i]
                if esc:
                    esc += data[i : i + 1]
                    seq_done = esc in (b"\x1bv", b"\x1bV", b"\x1b[20~")
                    if seq_done:
                        print()
                        return None, "voice"
                    if esc.startswith(b"\x1b["):
                        if len(esc) >= 6:
                            esc = b""  # unknown F-key/arrow — drop
                    elif len(esc) >= 2:
                        esc = b""  # unknown alt-combo — drop
                    i += 1
                    continue
                if b == 0x1B:
                    esc = b"\x1b"
                    i += 1
                    continue
                if b in (0x0A, 0x0D):
                    print()
                    return "".join(buf), None
                if b in (0x7F, 0x08):
                    if buf:
                        buf.pop()
                        sys.stdout.write("\b \b")
                        sys.stdout.flush()
                    i += 1
                    continue
                if b == 0x03:  # Ctrl-C quits at the prompt
                    print()
                    return None, "quit"
                if b == 0x04:  # Ctrl-D quits on an empty line
                    if not buf:
                        print()
                        return None, "quit"
                    i += 1
                    continue
                if 32 <= b < 127:
                    ch = chr(b)
                    buf.append(ch)
                    sys.stdout.write(ch)
                    sys.stdout.flush()
                i += 1
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


_EXIT_WORDS = {
    "voice off",
    "turn off voice",
    "voice mode off",
    "voice mode off please",
    "stop listening",
    "exit voice",
    "exit voice mode",
    "end voice",
    "end voice mode",
}
_STOP_WORDS = {
    "stop",
    "stop it",
    "stop now",
    "cancel",
    "cancel that",
    "abort",
    "never mind",
    "nevermind",
    "wait",
    "hold on",
}


def _phrase(text):
    return re.sub(r"[^a-z0-9' ]+", "", text.lower()).strip()


class _ConfirmBridge:
    """Carries safe-mode confirm requests from the task thread to the voice loop.

    confirm(name, args) (task thread) queues a request for each destructive
    call and blocks until the loop answers; the loop polls, prints the prompt
    and answers via y/n keys or a spoken yes/no while the prompt is pending.
    A task cancelled while asking declines implicitly.
    """

    def __init__(self):
        self.requests = queue.Queue()
        self.active = None  # (reason, summary, answer-dict, done-event)
        self.cancel = None  # current task's cancel event, set by start_task
        self._closed = False
        self._lock = threading.Lock()

    def confirm(self, name, args):
        reason = safety.risky(name, args)
        if reason is None:
            return True
        answer = {"value": False}
        done = threading.Event()
        with self._lock:
            if self._closed:
                return False
            self.requests.put((reason, safety.describe(name, args), answer, done))
        while not done.wait(0.2):
            if self.cancel is not None and self.cancel.is_set():
                break
        return answer["value"]

    def close(self):
        """Decline active/queued prompts and refuse future ones (voice exit).

        Called once the voice loop stops listening: any task still finishing
        must never block forever on a confirmation nobody can answer.
        """
        with self._lock:
            self._closed = True
            pending = [self.active] if self.active is not None else []
            self.active = None
            while True:
                try:
                    pending.append(self.requests.get_nowait())
                except queue.Empty:
                    break
            for _reason, _summary, answer, done in pending:
                answer["value"] = False
                done.set()

    def poll(self):
        """Lift the oldest queued request into `active`; returns it or None."""
        if self.active is not None:
            return None
        try:
            self.active = self.requests.get_nowait()
        except queue.Empty:
            return None
        return self.active

    def answer(self, ok):
        _reason, _summary, answer, done = self.active
        answer["value"] = ok
        done.set()
        self.active = None
        say("note", "[allowed]" if ok else "[declined]")


def typed_confirm(name, args):
    """Blocking y/n gate for typed mode (main thread, canonical stdin)."""
    reason = safety.risky(name, args)
    if reason is None:
        return True
    say("note", f"[confirm] {reason}: {safety.describe(name, args)} (y/n)")
    choice = "n"
    while True:
        line = sys.stdin.readline()
        choice = line.strip().lower()[:1]
        if choice in ("y", "n") or not line:  # EOF declines
            break
    allowed = choice == "y"
    say("note", "[allowed]" if allowed else "[declined]")
    return allowed


def voice_mode(run_prompt, safe=False):
    """Hands-free voice mode: continuous listening and barge-in, no TTS.

    Tasks run on a worker thread so capture stays live. Barge-in only fires on
    a CONFIRMED transcript — ambient noise and whisper hallucinations never
    kill a task (run_task polls the cancel event between turns/tools); the
    transcript that follows either stops it or starts a new task with the
    conversation context intact. Exiting voice mode does NOT cancel a running
    task: the loop stops listening and waits for it to finish, with safe-mode
    prompts declined so it cannot hang; Ctrl-C while waiting cancels the task
    and a second Ctrl-C detaches (leaves it running in the background). Holding
    the stone (anything that rewrites the hold file) captures deterministically
    while held. `run_prompt(line, cancel=...)` executes one task; replies are
    printed only.

    safe=True gates destructive calls: the task thread asks, the loop prints
    "[confirm] …" and a pending prompt is answered with a y/n keypress or a
    spoken yes/no; any other utterance declines the prompt and runs as a
    command. Toggling safe mode mid-voice is v1-out-of-scope — use /safe and
    /yolo in typed mode; voice mode picks the mode up at entry.
    """
    session = voice.VoiceSession()
    bridge = _ConfirmBridge() if safe else None

    worker = None
    cancel = None
    pending = []
    last_barge = 0.0
    holding = False

    def running():
        return worker is not None and worker.is_alive()

    def start_task(text):
        nonlocal worker, cancel
        event = threading.Event()
        cancel = event
        if bridge is not None:
            bridge.cancel = event

        def target():
            try:
                if bridge is not None:
                    run_prompt(text, cancel=event, confirm=bridge.confirm)
                else:
                    run_prompt(text, cancel=event)
            except Exception as e:  # never kill the voice loop on a task failure
                say("error", f"task failed: {e}")

        worker = threading.Thread(target=target, name="tsuro-task", daemon=True)
        worker.start()

    say("note", "voice on — talk naturally; say 'voice off' or Ctrl-C to exit (running task keeps going)")
    fd, old_term = _enter_cbreak()
    keybuf = b""
    try:
        session.start()
        while True:
            # Global hotkey and in-terminal keys toggle voice mode off.
            if voice.consume_trigger():
                break
            sig = voice.consume_hold()
            if sig == "start":
                session.hold(True)
                holding = True
            elif sig == "stop":
                session.hold(False)
                holding = False
            data = b""
            if fd is not None:
                try:
                    r, _, _ = select.select([sys.stdin], [], [], 0)
                except (OSError, ValueError):
                    r = []
                if r:
                    try:
                        data = os.read(fd, 64)
                    except OSError:
                        data = b""
                    exit_key, keybuf = _scan_control_keys(keybuf, data)
                    if exit_key:
                        break

            if bridge is not None:
                request = bridge.poll()
                if request is not None:
                    say(
                        "note",
                        f"[confirm] {request[0]}: {request[1]} — press y/n, or say yes/no",
                    )
                if bridge.active is not None:
                    for byte in data:
                        if byte in (0x79, 0x59):  # y / Y
                            bridge.answer(True)
                            break
                        if byte in (0x6E, 0x4E):  # n / N
                            bridge.answer(False)
                            break

            try:
                event, payload = session.events.get(timeout=0.05)
            except queue.Empty:
                event, payload = None, None

            if event == "transcript":
                text, _seconds = payload
                you_line(text)
                norm = _phrase(text)
                if bridge is not None and bridge.active is not None:
                    if norm in safety.YES:
                        bridge.answer(True)
                        continue
                    if norm in safety.NO:
                        bridge.answer(False)
                        if norm not in _STOP_WORDS:
                            continue
                        # "stop"/"cancel" during a prompt also halt the task —
                        # falling through to the stop-word handling below.
                    else:
                        say("note", "[declined by new command]")
                        bridge.answer(False)
                if norm in _EXIT_WORDS:
                    break
                if norm in _STOP_WORDS:
                    had_task = (
                        running()
                        or (cancel is not None and cancel.is_set())
                        or (time.monotonic() - last_barge < 8.0)
                    )
                    if had_task:
                        pending.clear()
                        if cancel is not None:
                            cancel.set()
                        if not running():
                            say("note", "stopped")
                        last_barge = 0.0
                    else:
                        say("note", "nothing is running — say 'voice off' to exit voice mode")
                    continue
                last_barge = 0.0
                if running():
                    if cancel is not None and not cancel.is_set():
                        cancel.set()
                    pending.append(text)
                    last_barge = time.monotonic()
                else:
                    if worker is not None:
                        worker.join(timeout=0)
                        worker = cancel = None
                    start_task(text)
            elif event == "noise":
                # Hallucinated/low-confidence transcript: never cancels or starts.
                say("note", f"(ignored: {payload[0]!r})")
            elif event == "empty":
                say("note", "(didn't catch that)")
            elif event == "error":
                say("error", payload)
            elif event == "stopped":
                say("note", "voice listener stopped")
                break

            # Reap a finished task; run whatever the user said during barge-in.
            if worker is not None and not worker.is_alive():
                worker.join(timeout=0)
                worker = None
                cancel = None
                if bridge is not None:
                    bridge.cancel = None
                    if bridge.active is not None:  # task ended with a prompt pending
                        bridge.active = None
                        say("note", "[declined]")
                if pending:
                    start_task(pending.pop(0))

            if bridge is not None and bridge.active is not None:
                status("◆ needs you — y/n")
            elif holding:
                status("◉ push-to-talk…")
            elif session.hearing:
                status(f"◉ hearing you… {session.hearing_seconds:.1f}s")
            elif session.transcribing:
                status("… transcribing")
            elif running():
                status("● listening · working…  (talk to interrupt)")
            else:
                status("● listening")

    except KeyboardInterrupt:
        pass
    finally:
        session.stop()
        if worker is not None and worker.is_alive():
            if bridge is not None:
                bridge.close()
            say("note", "voice off — finishing task (Ctrl-C cancels, again detaches)")
            cancel_sent = False
            while worker.is_alive():
                try:
                    worker.join(timeout=0.1)
                except KeyboardInterrupt:
                    if cancel_sent:
                        say("note", "detached — task still running")
                        break
                    cancel_sent = True
                    if cancel is not None:
                        cancel.set()
                    say("note", "cancelling task… (Ctrl-C again detaches)")
        _restore_term(fd, old_term)
        with _IO_LOCK:
            _draw_status_locked(None)
        if worker is None or not worker.is_alive():
            say("note", "voice off")


def main():
    try:
        client = llm.LLM()
    except llm.ApiError as e:
        say("error", str(e))
        return 1

    toolset = tools.build_toolset(client)
    names = ", ".join(t["function"]["name"] for t in toolset)
    print(
        paint(BOLD, f"tsuro · {client.model}")
        + paint(DIM, f" · tools: {names} · /help /safe /yolo · Ctrl-C quits"),
        flush=True,
    )

    session = uuid.uuid4().hex[:12]
    transcript_path = runs_dir() / f"tui-{session}.jsonl"
    fh = open_transcript(transcript_path)

    log_lock = threading.Lock()

    def log(record):
        with log_lock:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()

    log(
        {
            "event": "session",
            "session": session,
            "model": client.model,
            "tools": [t["function"]["name"] for t in toolset],
        }
    )

    vok, vwhy = voice.available()
    print(
        paint(
            DIM,
            f"voice: {'ready — ' + vwhy if vok else vwhy} · "
            "/voice or Alt+V/F9/Ctrl+Alt+V toggles voice mode",
        ),
        flush=True,
    )

    messages = [{"role": "system", "content": SYSTEM}]
    safe = False
    last_task = [None]

    def run_prompt(line, cancel=None, confirm=None):
        stats = {"actions": 0}

        def counted_say(kind, text):
            if kind == "action":
                stats["actions"] += 1
            say(kind, text)

        last_task[0] = line
        messages.append({"role": "user", "content": line})
        log({"event": "task", "prompt": line})
        t0 = time.monotonic()
        try:
            run_task(client, messages, toolset, log, counted_say, cancel=cancel, confirm=confirm)
        except llm.ApiError as e:
            say("error", str(e))
        except KeyboardInterrupt:
            _patch_dangling_tool_calls(messages)
            say("note", "[aborted] forced")
        except Exception as e:  # keep the TUI/voice loop alive on a task bug
            say("error", f"task failed: {e}")
        stopped = cancel is not None and cancel.is_set()
        dim_line(
            f"  {'stopped' if stopped else 'done'} in {time.monotonic() - t0:.1f}s · "
            f"{stats['actions']} actions"
        )

    if "--voice" in sys.argv[1:]:
        if vok:
            voice_mode(run_prompt, safe)
        else:
            say("error", f"voice unavailable: {vwhy}")

    while True:
        line, act = prompt_line(paint(CYAN, "tsuro › "))
        if act == "quit":
            break
        if act == "voice":
            if vok:
                voice_mode(run_prompt, safe)
            else:
                say("error", f"voice unavailable: {vwhy}")
            continue
        if not line:
            continue

        if line.startswith("/"):
            cmd = line.split()[0].lower()
            if cmd in ("/exit", "/quit"):
                break
            if cmd == "/clear":
                messages = [{"role": "system", "content": SYSTEM}]
                last_task[0] = None
                log({"event": "clear"})
                say("note", "conversation cleared")
            elif cmd == "/tools":
                say("note", f"tools: {names}")
            elif cmd == "/model":
                arg = line.split(None, 1)[1].strip().lower() if len(line.split()) > 1 else ""
                name = llm.MODELS.get(arg, arg or None)
                if name:
                    client.set_model(name)
                    toolset = tools.build_toolset(client)
                    names = ", ".join(t["function"]["name"] for t in toolset)
                    say("note", f"model: {name} · tools: {names}")
                else:
                    say("note", f"model: {client.model} · /model luna | /model ds "
                                f"· TSURO_MODEL overrides at launch")
            elif cmd == "/transcript":
                say("note", f"transcript: {transcript_path}")
            elif cmd == "/safe":
                safe = True
                say("note", "safe mode on — destructive actions ask first (y/n)")
            elif cmd == "/yolo":
                safe = False
                say("note", "yolo mode — no confirmation gates")
            elif cmd == "/redo":
                if last_task[0]:
                    say("note", f"redoing: {last_task[0]}")
                    run_prompt(last_task[0], confirm=typed_confirm if safe else None)
                else:
                    say("note", "nothing to redo yet")
            elif cmd == "/voice":
                if vok:
                    voice_mode(run_prompt, safe)
                else:
                    say("error", f"voice unavailable: {vwhy}")
            elif cmd == "/help":
                say(
                    "note",
                    "/tools /model [luna|ds] /safe /yolo /voice /redo /transcript /clear /exit — "
                    "/safe gates destructive actions with a y/n prompt, /yolo turns "
                    "the gates off; voice mode (/voice, Alt+V, F9, global Ctrl+Alt+V): "
                    "talk to act, talk again to interrupt, 'voice off' or Ctrl-C exits "
                    "without cancelling a running task (Ctrl-C while waiting cancels it, "
                    "again detaches); Ctrl-C or Ctrl-D at the prompt quits; "
                    "Ctrl-C aborts a running task",
                )
            else:
                say("note", f"unknown command {cmd} — try /help")
            continue

        run_prompt(line, confirm=typed_confirm if safe else None)

    log({"event": "session_end", "messages": len(messages)})
    fh.close()
    print(paint(DIM, f"transcript: {transcript_path}"), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nbye.")
        sys.exit(130)
