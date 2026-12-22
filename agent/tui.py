"""tsuro TUI — a tiny interactive agent loop. ANSI colors, zero new dependencies.

Usage: uv run python agent/tui.py
Commands: /help /tools /model /clear /exit
Ctrl-C at the prompt (or Ctrl-D, or /exit) quits; Ctrl-C during a task aborts
the task and your conversation context survives.
"""

import json
import sys
import time
import uuid

import llm
import tools
from main import SYSTEM, _patch_dangling_tool_calls, open_transcript, run_task, runs_dir

_COLOR = sys.stdout.isatty()


def paint(code, s):
    return f"\x1b[{code}m{s}\x1b[0m" if _COLOR else s


BOLD, DIM, CYAN, GREEN, YELLOW, RED = "1", "2", "36", "32", "33", "31"


def say(kind, text):
    if kind == "action":
        print(paint(CYAN, f"  → {text}"), flush=True)
    elif kind == "reply":
        print(paint(GREEN + ";1", str(text)), flush=True)
    elif kind == "error":
        print(paint(RED, f"[error] {text}"), flush=True)
    else:
        print(paint(YELLOW, str(text)), flush=True)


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

    messages = [{"role": "system", "content": SYSTEM}]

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
                log({"event": "clear"})
                say("note", "conversation cleared")
            elif cmd == "/tools":
                say("note", f"tools: {names}")
            elif cmd == "/model":
                say("note", f"model: {client.model} · override with TSURO_MODEL")
            elif cmd == "/help":
                say(
                    "note",
                    "/tools /model /clear /exit — Ctrl-C or Ctrl-D quits; "
                    "Ctrl-C during a running task aborts it",
                )
            else:
                say("note", f"unknown command {cmd} — try /help")
            continue

        messages.append({"role": "user", "content": line})
        log({"event": "task", "prompt": line})
        t0 = time.monotonic()
        try:
            run_task(client, messages, toolset, log, say)
        except llm.ApiError as e:
            say("error", str(e))
        except KeyboardInterrupt:
            # a second Ctrl-C landed during the abort patching — never crash
            _patch_dangling_tool_calls(messages)
            say("note", "[aborted] forced")
        print(paint(DIM, f"  done in {time.monotonic() - t0:.1f}s"), flush=True)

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
