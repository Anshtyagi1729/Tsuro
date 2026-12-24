"""Model eval: real agent loop, bash-only toolset, filesystem-graded tasks.

Every (model, task) runs in its own subprocess with a fresh workspace and a
hard timeout, so one stuck model can't poison the rest. Results print as a
matrix and land in eval/results.md.

Usage: uv run python eval/run.py [model_id ...]   (defaults to the 4 under test)
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))

from tasks import TASKS  # noqa: E402

MODELS = [
    "gpt-6-luna",
    "claude-haiku-5-5",
    "glm-5.3-flash",
    "deepseek-v4.1-flash-fast",
]
RUN_TIMEOUT_S = 150


def run_one(model, task):
    ws = tempfile.mkdtemp(prefix=f"tsuro-eval-{task['name']}-", dir="/tmp/opencode")
    env = dict(os.environ, EVAL_WS=ws, TSURO_STONE="0")
    cmd = ["uv", "run", "python", "eval/runner.py", model, task["name"]]
    try:
        proc = subprocess.run(
            cmd, cwd=ROOT, env=env, capture_output=True, text=True,
            timeout=RUN_TIMEOUT_S,
        )
        line = next((l for l in proc.stdout.splitlines() if l.startswith("{")), "")
        result = json.loads(line) if line else {
            "ok": False, "tool_calls": 0, "wall_s": RUN_TIMEOUT_S,
            "note": f"no result line (exit {proc.returncode}): {proc.stderr.strip()[:200]}",
        }
    except subprocess.TimeoutExpired:
        result = {"ok": False, "tool_calls": 0, "wall_s": RUN_TIMEOUT_S,
                  "note": f"timeout after {RUN_TIMEOUT_S}s"}
    finally:
        shutil.rmtree(ws, ignore_errors=True)
    return result


def main():
    models = sys.argv[1:] or MODELS
    results = {}  # (model, task) -> result
    t_all = time.monotonic()
    for model in models:
        for task in TASKS:
            r = run_one(model, task)
            results[(model, task["name"])] = r
            mark = "✓" if r["ok"] else "✗"
            print(f"[{time.monotonic()-t_all:6.1f}s] {mark} {model:26} {task['name']:12}"
                  f" {r['tool_calls']:2} calls {r['wall_s']:5.1f}s  {r['note']}",
                  flush=True)

    # Capability retries: one sample can fluke-fail, so failed cells get two
    # more shots. Score = pass on any attempt; wall/calls stay first-attempt.
    for model in models:
        for task in TASKS:
            r = results[(model, task["name"])]
            if r["ok"]:
                continue
            for _ in range(2):
                retry = run_one(model, task)
                if retry["ok"]:
                    r["ok"] = True
                    r["note"] = "passed on retry"
                    break
            print(f"  retry {model} {task['name']}: {'✓' if r['ok'] else '✗'}"
                  f" ({r['note']})", flush=True)

    # ---- matrix ----
    width = max(len(m) for m in models) + 2
    header = f"{'task':<12}" + "".join(f"{m[:width-2]:>{width}}" for m in models)
    lines = [header, "-" * len(header)]
    for task in TASKS:
        row = f"{task['name']:<12}"
        for m in models:
            r = results[(m, task["name"])]
            row += f"{('✓' if r['ok'] else '✗'):>{width}}"
        lines.append(row)
    lines += ["", f"{'score':<12}"]
    for m in models:
        score = sum(1 for t in TASKS if results[(m, t["name"])]["ok"])
        calls = [results[(m, t["name"])]["tool_calls"] for t in TASKS]
        walls = [results[(m, t["name"])]["wall_s"] for t in TASKS]
        lines.append(
            f"  {m:{width}} {score}/{len(TASKS)}   avg {sum(calls)/len(calls):.1f} calls,"
            f" {sum(walls)/len(walls):5.1f}s/task   total {sum(walls):6.1f}s"
        )

    out = "\n".join(lines)
    print("\n" + out)
    (ROOT / "eval" / "results.md").write_text(out + "\n")


if __name__ == "__main__":
    main()
