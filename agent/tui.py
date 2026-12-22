"""tsuro TUI — a tiny interactive agent loop. ANSI colors, zero new dependencies
(beyond on-device faster-whisper for voice).

Usage: uv run python agent/tui.py
Commands: /help /tools /model /voice /redo /transcript /clear /exit
Ctrl-C at the prompt (or Ctrl-D, or /exit) quits; Ctrl-C during a task aborts
the task and your conversation context survives. /voice listens on-device.
"""

import json
import re
import sys
import time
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
    print(paint(DIM, f"voice: {'ready — ' + vwhy if vok else vwhy} · /voice to talk"), flush=True)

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
        try:
            line = input(paint(CYAN, "tsuro › ")).strip()
        except EOFError:
            break
        except KeyboardInterrupt:
            # universal muscle memory: Ctrl-C at the prompt quits
            print()
            break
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
                    "Ctrl-C or Ctrl-D quits; Ctrl-C aborts a running task; "
                    "/voice runs speech-to-text on-device",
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
