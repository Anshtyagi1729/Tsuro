"""tsuro agent loop: system prompt + tools + a plain while loop. Nothing else."""

import json
import os
import sys
import time
import uuid
from pathlib import Path

import llm
import tools

MAX_TURNS = 15
WALL_CAP_S = 300.0

SYSTEM = """You are tsuro, a desktop agent on Ubuntu GNOME (Wayland). You complete tasks by acting, not describing.

Preference order: 1. bash (launch apps/URLs, files, gsettings, system CLIs) 2. windows (list/focus/move/tile) 3. ui (in-app controls) 4. see (screenshot + coordinate clicks — only when ui reports sparse:true or the task is inherently visual).

Rules: Use the cheapest tier that can finish the task; never screenshot when bash/windows/ui can do it. Only call tools that are actually available in this conversation. After each action, read the returned after-state; if the goal is not met, re-plan — never repeat a failing action more than once. @eN refs (ui tool) are valid only for the latest tree; re-run tree after navigation or stale_ref errors. Combine independent launches into one bash call. Follow error hints or change strategy. Finish with a concise summary of what you did."""


def runs_dir():
    base = os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
    d = Path(base) / "tsuro" / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def echo(msg):
    print(msg, flush=True)


def summarize(args):
    s = json.dumps(args, ensure_ascii=False)
    return s if len(s) <= 70 else s[:67] + "…"


def prune_images(messages):
    """Keep only the newest screenshot in history; older ones just waste tokens."""
    image_at = [
        i
        for i, m in enumerate(messages)
        if isinstance(m.get("content"), list)
        and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
    ]
    for i in image_at[:-1]:
        messages[i]["content"] = [
            {"type": "text", "text": "[screenshot pruned]"}
            if isinstance(p, dict) and p.get("type") == "image_url"
            else p
            for p in messages[i]["content"]
        ]


def main():
    prompt = " ".join(sys.argv[1:]).strip()
    if not prompt:
        echo('usage: uv run python agent/main.py "<task>"')
        return 2

    try:
        client = llm.LLM()
    except llm.ApiError as e:
        echo(f"[fatal] {e}")
        return 1

    run_id = uuid.uuid4().hex[:12]
    echo(f"tsuro {run_id} · model {client.model} · session {client.session[:8]}")
    toolset = tools.build_toolset()
    echo(f"tools: {', '.join(t['function']['name'] for t in toolset)}")

    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": prompt},
    ]

    transcript_path = runs_dir() / f"{run_id}.jsonl"
    with transcript_path.open("w") as fh:

        def log(record):
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()

        log({
            "event": "run",
            "run_id": run_id,
            "model": client.model,
            "prompt": prompt,
            "tools": [t["function"]["name"] for t in toolset],
        })

        t0 = time.monotonic()
        final_text = ""
        turn = 0
        for turn in range(1, MAX_TURNS + 1):
            if time.monotonic() - t0 > WALL_CAP_S:
                echo("[stop] wall-clock cap reached")
                break
            try:
                msg = client.chat(messages, toolset)
            except llm.ApiError as e:
                echo(f"[fatal] {e}")
                log({"event": "api_error", "turn": turn, "error": str(e)})
                return 1

            messages.append(msg)
            log({"event": "assistant", "turn": turn, "latency_s": client.last_latency, "message": msg})

            if msg.get("content"):
                echo(f"[tsuro] {msg['content']}")
                final_text = msg["content"]

            calls = msg.get("tool_calls") or []
            if not calls:
                break

            for tc in calls:
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {"_raw": tc["function"]["arguments"]}
                result = tools.dispatch(name, args)
                echo(f"  → {name} {summarize(args)}")
                log({"event": "tool", "turn": turn, "tool": name, "args": args, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

            prune_images(messages)
        else:
            echo(f"[stop] turn cap ({MAX_TURNS}) reached without a final answer")

        log({
            "event": "done",
            "turns": turn,
            "duration_s": round(time.monotonic() - t0, 1),
            "final": final_text,
        })

    echo(f"transcript: {transcript_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
