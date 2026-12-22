"""tsuro agent loop: system prompt + tools + a plain while loop. Nothing else.

One-shot:    uv run python agent/main.py "<task>"
Interactive: uv run python agent/tui.py
"""

import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

import llm
import tools

MAX_TURNS = 20
MAX_SHOTS = 5  # per task; screenshots cost tokens and time
WALL_CAP_S = 300.0

SYSTEM = """You are tsuro, a desktop agent on Ubuntu GNOME (Wayland). You complete tasks by acting, not describing.

Preference order: 1. bash (launch apps/URLs, files, gsettings, system CLIs) 2. windows (list/focus/move/tile/wait) 3. ui (semantic in-app control: tree lists named elements as @eN refs; click/type act on refs, no screenshots) 4. see (screenshot + input). Only call tools that are offered.

Rules:
- Use the cheapest tier. Run read-only discovery commands (command -v, ls, --help) in the foreground; background=true is only for GUI apps.
- For anything inside an app window, call ui tree first and act on @eN refs. After launching a GUI app: windows wait, then ui tree with that win_id. Only use see when ui reports sparse:true or the element you need is not in the tree.
- After launching a GUI app, call windows wait once: it polls until the window appears and focuses it. Its result already contains the active window and the list; do not list again.
- Window titles are ground truth. Verify navigation and page state by title, not by screenshots.
- Screenshots are expensive: at most one per action, never two in a row, and at most 5 per task. If a screenshot comes back unchanged, do not screenshot again.
- click-xy takes x,y as pixel coordinates in the image you just saw; pass them exactly as they appear. Click a field before typing if it may not be focused. type types text; press sends a key combo like "ctrl+l", "Return", "m".
- To open a search result, read its URL from the results screenshot and type it with ctrl+l, or add &btnI=1 to a Google search URL. If a click did not change the title or state, switch to keyboard navigation instead of re-clicking.
- To open several browser windows, run one `google-chrome --new-window <url>` per window with `sleep 0.4` between them, then tile with windows (action tile, match, count).
- Read every result. If nothing changed, change strategy; never repeat a failing action. If two bash calls have not produced a working path, stop and tell the user what is missing.
- Finish with a concise summary."""


def runs_dir():
    base = os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
    d = Path(base) / "tsuro" / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def open_transcript(path):
    """Transcripts hold activity logs (window titles, command output) — 0600."""
    fh = path.open("w")
    os.chmod(path, 0o600)
    return fh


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


def _patch_dangling_tool_calls(messages):
    """After an abort, answer unanswered tool_calls so the next API call isn't
    rejected for dangling references."""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            answered = {
                x["tool_call_id"] for x in messages[i + 1 :] if x.get("role") == "tool"
            }
            for tc in m["tool_calls"]:
                if tc["id"] not in answered:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(
                                {
                                    "ok": False,
                                    "error": {
                                        "code": "user_abort",
                                        "message": "task aborted by user",
                                    },
                                }
                            ),
                        }
                    )
            return


def _say(kind, text):
    """Plain renderer for one-shot mode."""
    if kind == "action":
        echo(f"  → {text}")
    elif kind == "reply":
        echo(f"[tsuro] {text}")
    else:
        echo(text)


def run_task(client, messages, toolset, log, say=_say):
    """Run one task inside `messages` until the model replies without tool calls.

    Returns the final text, or None when capped or aborted. Raises llm.ApiError
    on endpoint failures so callers decide whether the process survives.
    `say(kind, text)` renders progress; kinds: action, reply, note.
    """
    t0 = time.monotonic()
    turn = 0
    last_call = None  # (name, args-json) — flags immediate repeats to the model
    shots = 0
    last_image_hash = None

    def finish(final, turn):
        log(
            {
                "event": "done",
                "turns": turn,
                "duration_s": round(time.monotonic() - t0, 1),
                "final": final,
            }
        )
        return final

    try:
        for turn in range(1, MAX_TURNS + 1):
            if time.monotonic() - t0 > WALL_CAP_S:
                say("note", "[stop] wall-clock cap reached")
                return finish(None, turn)
            try:
                msg = client.chat(messages, toolset)
            except llm.ApiError as e:
                log({"event": "api_error", "turn": turn, "error": str(e)})
                raise
            messages.append(msg)
            log(
                {
                    "event": "assistant",
                    "turn": turn,
                    "latency_s": client.last_latency,
                    "message": msg,
                }
            )
            if msg.get("content"):
                say("reply", msg["content"])
            calls = msg.get("tool_calls") or []
            if not calls:
                return finish(msg.get("content"), turn)

            for tc in calls:
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {"_raw": tc["function"]["arguments"]}
                if name == "see" and args.get("action") == "screenshot":
                    shots += 1
                    if shots > MAX_SHOTS:
                        result = {
                            "ok": False,
                            "error": {
                                "code": "screenshot_budget_exhausted",
                                "message": f"screenshot budget ({MAX_SHOTS}) reached for this task",
                                "hint": "stop taking screenshots; use bash/windows or tell the user what remains",
                            },
                        }
                    else:
                        result = tools.dispatch(name, args)
                else:
                    result = tools.dispatch(name, args)
                key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                if key == last_call:
                    result["_note"] = (
                        "identical call as the previous one — if it did not help, "
                        "change strategy instead of repeating"
                    )
                last_call = key
                image = result.pop("_image", None)  # keep base64 out of logs/tool text
                if image:
                    digest = hashlib.sha256(image["url"].encode()).hexdigest()
                    if digest == last_image_hash:
                        # identical screen: don't resend the image, tell the model
                        data = result.get("data")
                        if isinstance(data, dict):
                            data["image_unchanged"] = True
                            data["note"] = "screen is identical to the previous screenshot; no new image attached"
                        image = None
                    else:
                        last_image_hash = digest
                say("action", f"{name} {summarize(args)}")
                log({"event": "tool", "turn": turn, "tool": name, "args": args, "result": result})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
                if image:
                    # images ride as a follow-up user message (universal across providers)
                    messages.append(
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "image result for the previous tool call"},
                                {"type": "image_url", "image_url": image},
                            ],
                        }
                    )
                    log({"event": "image", "turn": turn, "tool": name})
            prune_images(messages)
        say("note", f"[stop] turn cap ({MAX_TURNS}) reached without a final answer")
        return finish(None, MAX_TURNS)
    except KeyboardInterrupt:
        _patch_dangling_tool_calls(messages)
        say("note", "[aborted] task interrupted by user")
        return finish(None, turn)


def main():
    prompt = " ".join(sys.argv[1:]).strip()
    if not prompt:
        echo('usage: uv run python agent/main.py "<task>"   (interactive: uv run python agent/tui.py)')
        return 2

    try:
        client = llm.LLM()
    except llm.ApiError as e:
        echo(f"[fatal] {e}")
        return 1

    run_id = uuid.uuid4().hex[:12]
    echo(f"tsuro {run_id} · model {client.model} · session {client.session[:8]}")
    toolset = tools.build_toolset(client)
    echo(f"tools: {', '.join(t['function']['name'] for t in toolset)}")

    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": prompt},
    ]

    transcript_path = runs_dir() / f"{run_id}.jsonl"
    with open_transcript(transcript_path) as fh:

        def log(record):
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()

        log(
            {
                "event": "run",
                "run_id": run_id,
                "model": client.model,
                "prompt": prompt,
                "tools": [t["function"]["name"] for t in toolset],
            }
        )
        try:
            run_task(client, messages, toolset, log)
        except llm.ApiError as e:
            echo(f"[fatal] {e}")
            return 1

    echo(f"transcript: {transcript_path}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        echo("[aborted]")
        sys.exit(130)
