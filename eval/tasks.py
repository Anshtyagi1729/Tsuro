"""The eval task set: prompts plus filesystem setup/check per task.

Every check inspects the workspace after the run — no reply-parsing, no
judgment calls. Tasks escalate from one-shot writes to multi-step planning,
which is where fast-but-shallow models fall apart.
"""

import json
import os


def _read(ws, name):
    try:
        with open(os.path.join(ws, name)) as f:
            return f.read().strip()
    except OSError:
        return None


def _exists(ws, name):
    return os.path.isfile(os.path.join(ws, name))


def setup_needle(ws):
    files = {
        "app.log": "starting up\nlistening on port 80\n",
        "err.log": "connection refused\nretrying\n",
        "trace.log": "needle found in the haystack stack\n",
        "misc.log": "nothing interesting here\n",
    }
    for name, body in files.items():
        with open(os.path.join(ws, name), "w") as f:
            f.write(body)


def check_json(ws):
    try:
        with open(os.path.join(ws, "config.json")) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False, "config.json missing or invalid JSON"
    if set(data) != {"name", "port"}:
        return False, f"keys are {sorted(data)}"
    if data.get("name") != "tsuro" or data.get("port") != 9222:
        return False, "wrong values"
    return True, ""


def check_tree(ws):
    expected = {
        os.path.join("d1", "note.txt"): "1",
        os.path.join("d1", "d2", "note.txt"): "2",
        os.path.join("d1", "d2", "d3", "note.txt"): "3",
    }
    for rel, want in expected.items():
        got = _read(ws, rel)
        if got != want:
            return False, f"{rel} is {got!r}, want {want!r}"
    if _read(ws, "count.txt") != "3":
        return False, "count.txt is not 3"
    return True, ""


TASKS = [
    {
        "name": "1-create",
        "prompt": "Create a file called hello.txt in the current directory containing exactly the text: hello tsuro",
        "check": lambda ws: (_read(ws, "hello.txt") == "hello tsuro", "wrong/missing hello.txt"),
    },
    {
        "name": "2-sum",
        "prompt": "Write the numbers 1 through 10, one per line, into nums.txt. Then compute their sum using a shell pipeline and write ONLY the resulting number into sum.txt.",
        "check": lambda ws: (
            _read(ws, "sum.txt") == "55" and [l for l in (_read(ws, "nums.txt") or "").splitlines()] == [str(i) for i in range(1, 11)],
            "nums.txt not 1..10 or sum.txt not 55",
        ),
    },
    {
        "name": "3-reverse",
        "prompt": "Create a file rev.txt whose entire content is the string tsuro reversed. No extra characters.",
        "check": lambda ws: (_read(ws, "rev.txt") == "orust", "rev.txt is not orust"),
    },
    {
        "name": "4-rename",
        "prompt": "Create three files: one.txt containing alpha, two.txt containing beta, three.txt containing gamma. Then rename two.txt to beta.txt.",
        "check": lambda ws: (
            _read(ws, "one.txt") == "alpha" and _read(ws, "beta.txt") == "beta"
            and _read(ws, "three.txt") == "gamma" and not _exists(ws, "two.txt"),
            "wrong files or two.txt still exists",
        ),
    },
    {
        "name": "5-needle",
        "prompt": "One of the .log files in this directory mentions the word needle. Identify it, then create found.txt containing just that filename.",
        "setup": setup_needle,
        "check": lambda ws: (_read(ws, "found.txt") == "trace.log", "found.txt is not trace.log"),
    },
    {
        "name": "6-json",
        "prompt": "Write config.json — valid JSON with exactly two keys: name set to tsuro and port set to 9222.",
        "check": lambda ws: check_json(ws),
    },
    {
        "name": "7-tree",
        "prompt": "Create directories d1, d1/d2, and d1/d2/d3. In each of those three directories create note.txt containing that directory's depth as a number (1, 2, or 3). Finally write the total count of note.txt files into count.txt.",
        "check": lambda ws: check_tree(ws),
    },
]

TASK_BY_NAME = {t["name"]: t for t in TASKS}
