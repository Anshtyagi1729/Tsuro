"""tsuro TUI — a tiny interactive agent loop. ANSI colors, zero new dependencies
(beyond on-device faster-whisper for voice).

Usage: uv run python agent/tui.py
Commands: /help /tools /model /voice /redo /transcript /clear /exit
Ctrl-C at the prompt (or Ctrl-D, or /exit) quits; Ctrl-C during a task aborts
the task and your conversation context survives. /voice listens on-device.
"""

import json
import os
import re
import select
import sys
import termios
import threading
import time
import tty
import uuid

import llm
import tools
import voice
from main import SYSTEM, _patch_dangling_tool_calls, open_transcript, run_task, runs_dir

_COLOR = sys.stdout.isatty()


def paint(code, s):
    return f"\x1b[{code}m{s}\x1b[0m" if _COLOR else s


BOLD, DIM, CYAN, GREEN, YELLOW, RED = "1", "2", "36", "32", "33", "31"


def say(kind, text):
    if kind == "action":
        print(paint(CYAN, f"  → {text}"), flush=True)
    elif kind == "reply":
        print(paint(GREEN + ";1", render(text)), flush=True)
    elif kind == "error":
        print(paint(RED, f"[error] {text}"), flush=True)
    else:
        print(paint(YELLOW, str(text)), flush=True)


def render(text):
    """Markdown-lite for the terminal: **bold** and `code`."""
    text = re.sub(r"\*\*(.+?)\*\*", lambda m: paint(BOLD, m.group(1)), str(text))
    text = re.sub(r"`([^`\n]+)`", lambda m: paint(CYAN, m.group(1)), text)
    return text


def _is_voice_key(data: bytes) -> bool:
    """Alt+V (ESC v) or F9 (ESC [ 2 0 ~) — the in-terminal voice keys."""
    return (
        data.startswith(b"\x1bv")
        or data.startswith(b"\x1bV")
        or data.startswith(b"\x1b[20~")
    )


def prompt_line(prompt):
    """cbreak prompt with hotkeys. Returns (line, None) | (None, 'voice') | (None, 'quit').

    Alt+V or F9 starts push-to-talk; the GNOME global keybinding touches the
    trigger file which is polled here too. Ctrl-C / Ctrl-D quit.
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


def voice_once(run_prompt):
    """Push-to-talk: hotkey starts, hotkey/silence stops, live indicator."""
    print(
        paint(RED + ";1", "\x1b[K● listening — press the voice key again (or just stop talking)"),
        flush=True,
    )
    stop = {"flag": False}
    res = {}

    def worker():
        try:
            pcm, dur = voice.record_utterance(lead_s=10.0, stop_check=lambda: stop["flag"])
            res["pcm"], res["dur"] = pcm, dur
        except Exception as e:
            res["err"] = str(e)

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    fd = sys.stdin.fileno()
    interactive = sys.stdin.isatty()
    old = None
    if interactive:
        old = termios.tcgetattr(fd)
        tty.setcbreak(fd)
    t0 = time.monotonic()
    shown = 0.0
    try:
        while t.is_alive():
            if voice.consume_trigger():
                stop["flag"] = True
            if interactive:
                r, _, _ = select.select([sys.stdin], [], [], 0.1)
                if r:
                    data = os.read(fd, 64)
                    if _is_voice_key(data) or data in (b"\r", b"\n") or data == b"\x03":
                        stop["flag"] = True
            elapsed = time.monotonic() - t0
            if elapsed - shown >= 0.5:
                shown = elapsed
                sys.stdout.write(f"\r\x1b[K● listening {elapsed:4.1f}s")
                sys.stdout.flush()
    except KeyboardInterrupt:
        stop["flag"] = True
    finally:
        if old is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        t.join(timeout=15)

    if "err" in res:
        say("error", f"recording failed: {res['err']}")
        return
    pcm, dur = res.get("pcm"), res.get("dur", 0.0)
    print(paint(DIM, f"\x1b[K○ stopped — " + (f"{dur}s captured" if pcm else "nothing heard")), flush=True)
    if not pcm:
        return
    try:
        text = voice.transcribe(pcm)
    except Exception as e:
        say("error", f"transcription failed: {e}")
        return
    if not text:
        say("note", "(nothing understood)")
        return
    print(paint(BOLD, "you: ") + text, flush=True)
    run_prompt(text)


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
        + paint(DIM, f" · tools: {names} · /help · Ctrl-C quits"),
        flush=True,
    )

    session = uuid.uuid4().hex[:12]
    transcript_path = runs_dir() / f"tui-{session}.jsonl"
    fh = open_transcript(transcript_path)

    def log(record):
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
        paint(DIM, f"voice: {'ready — ' + vwhy if vok else vwhy} · push to talk: Alt+V, F9, or the global Ctrl+Alt+V"),
        flush=True,
    )

    messages = [{"role": "system", "content": SYSTEM}]
    last_task = [None]

    def run_prompt(line):
        stats = {"actions": 0}

        def counted_say(kind, text):
            if kind == "action":
                stats["actions"] += 1
            say(kind, text)

        messages.append({"role": "user", "content": line})
        log({"event": "task", "prompt": line})
        t0 = time.monotonic()
        try:
            run_task(client, messages, toolset, log, counted_say)
        except llm.ApiError as e:
            say("error", str(e))
        except KeyboardInterrupt:
            _patch_dangling_tool_calls(messages)
            say("note", "[aborted] forced")
        print(
            paint(DIM, f"  done in {time.monotonic() - t0:.1f}s · {stats['actions']} actions"),
            flush=True,
        )

    def voice_loop():
        say("note", "voice on — speak after each [rec]; say 'voice off' or Ctrl-C to stop")
        while True:
            try:
                pcm, dur = voice.record_utterance()
            except KeyboardInterrupt:
                say("note", "voice off")
                return
            except Exception as e:
                say("error", f"recording failed: {e}")
                return
            if pcm is None:
                continue
            say("action", f"transcribing {dur}s of speech")
            try:
                text = voice.transcribe(pcm)
            except Exception as e:
                say("error", f"transcription failed: {e}")
                return
            if not text:
                say("note", "(nothing understood)")
                continue
            print(paint(BOLD, "you: ") + text, flush=True)
            if text.lower().strip(" .!?,") in ("exit voice", "voice off", "stop listening"):
                say("note", "voice off")
                return
            run_prompt(text)

    while True:
        line, act = prompt_line(paint(CYAN, "tsuro › "))
        if act == "quit":
            break
        if act == "voice":
            if vok:
                voice_once(run_prompt)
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
                say("note", f"model: {client.model} · override with TSURO_MODEL")
            elif cmd == "/transcript":
                say("note", f"transcript: {transcript_path}")
            elif cmd == "/redo":
                if last_task[0]:
                    say("note", f"redoing: {last_task[0]}")
                    run_prompt(last_task[0])
                else:
                    say("note", "nothing to redo yet")
            elif cmd == "/voice":
                if vok:
                    voice_loop()
                else:
                    say("error", f"voice unavailable: {vwhy}")
            elif cmd == "/help":
                say(
                    "note",
                    "/tools /model /voice /redo /transcript /clear /exit — "
                    "Alt+V, F9 or global Ctrl+Alt+V = push to talk; "
                    "Ctrl-C or Ctrl-D quits; Ctrl-C aborts a running task",
                )
            else:
                say("note", f"unknown command {cmd} — try /help")
            continue

        last_task[0] = line
        run_prompt(line)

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
