"""Run ONE eval task in a fresh workspace, as a subprocess (clean cwd/timeouts).

Usage: python eval/runner.py <model> <task-name>
Env: EVAL_WS = the workspace directory (created empty by the orchestrator).
Prints exactly one JSON line: {ok, tool_calls, wall_s, note, error?}
"""

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "eval"))

os.environ["TSURO_STONE"] = "0"  # no companion calls from eval runs

from tasks import TASK_BY_NAME  # noqa: E402
import llm  # noqa: E402
import tools  # noqa: E402
from main import SYSTEM, run_task  # noqa: E402


def main():
    model, task_name = sys.argv[1], sys.argv[2]
    ws = os.environ["EVAL_WS"]
    os.chdir(ws)
    task = TASK_BY_NAME[task_name]
    if task.get("setup"):
        task["setup"](ws)

    client = llm.LLM()
    client.set_model(model)
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": task["prompt"]},
    ]
    log = []
    t0 = time.monotonic()
    try:
        run_task(client, messages, [tools.BASH_SCHEMA], log.append, lambda *a: None)
    except Exception as e:  # API failures and the like
        print(json.dumps({"ok": False, "tool_calls": 0, "wall_s": round(time.monotonic() - t0, 1),
                          "note": f"run error: {e}"}))
        return
    wall = time.monotonic() - t0
    calls = sum(1 for e in log if e.get("event") == "tool")
    ok, note = task["check"](ws)
    if ok:
        note = ""
    print(json.dumps({"ok": ok, "tool_calls": calls, "wall_s": round(wall, 1), "note": note}))


if __name__ == "__main__":
    main()
