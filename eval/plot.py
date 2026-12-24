"""Plot eval results as a postable PNG: score bars + speed-vs-quality scatter.

Usage: uv run --with matplotlib python eval/plot.py [log-file] [out.png]
Default log: /tmp/opencode/eval-full.log (the run.py stream), out: eval/results.png
"""

import re
import sys

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

BG = "#14171c"
FG = "#e6e9ee"
GRID = "#2a2f37"
PALETTE = {
    "gpt-6-luna": "#74c0ff",          # listening blue
    "claude-haiku-5-5": "#f0b429",    # working amber
    "glm-5.3-flash": "#6ddb83",       # done green
    "deepseek-v4.1-flash-fast": "#e05252",  # needs-you red
}
FALLBACK = "#9aa0a6"
LINE_RE = re.compile(
    r"\[[^\]]*\] ([✓✗]) (\S+)\s+(\S+)\s+(\d+) calls\s+([\d.]+)s"
)


def parse(log_path):
    """Group attempts per (model, task) cell.

    Score = pass on ANY attempt (capability, not luck of one sample);
    speed and call counts come from each cell's FIRST attempt so every
    model is measured under identical conditions.
    """
    cells = {}
    for line in Path(log_path).read_text().splitlines():
        m = LINE_RE.search(line)
        if not m:
            continue
        mark, model, task, ncalls, wall = m.groups()
        cells.setdefault((model, task), []).append(
            (mark == "✓", int(ncalls), float(wall))
        )
    scores, walls, calls = {}, {}, {}
    for (model, task), attempts in cells.items():
        first_ok, first_calls, first_wall = attempts[0]
        scores.setdefault(model, [0, 0])
        scores[model][1] += 1
        if any(ok for ok, _, _ in attempts):
            scores[model][0] += 1
        walls.setdefault(model, []).append(first_wall)
        calls.setdefault(model, []).append(first_calls)
    return scores, walls, calls


def main():
    log = sys.argv[1] if len(sys.argv) > 1 else "/tmp/opencode/eval-full.log"
    out = sys.argv[2] if len(sys.argv) > 2 else "eval/results.png"
    scores, walls, calls = parse(log)
    if not scores:
        sys.exit(f"no results parsed from {log}")

    models = sorted(scores, key=lambda m: (-scores[m][0], sum(walls[m])))
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.5, 6.2), dpi=200)
    fig.patch.set_facecolor(BG)

    # ---- panel 1: tasks passed ----
    ax1.set_facecolor(BG)
    ys = range(len(models))
    vals = [scores[m][0] for m in models]
    colors = [PALETTE.get(m, FALLBACK) for m in models]
    ax1.barh(list(ys), vals, color=colors, height=0.55, zorder=3)
    ax1.barh(list(ys), [scores[models[0]][1]] * len(models),
             color=GRID, height=0.55, zorder=2)  # track up to full
    ax1.set_yticks(list(ys), models, color=FG, fontsize=11)
    for y, v in zip(ys, vals):
        total = scores[models[y]][1]
        ax1.text(v + 0.12, y, f"{v}/{total}", va="center", color=FG, fontsize=11)
    ax1.set_xlim(0, scores[models[0]][1] + 0.8)
    ax1.set_title("tasks passed  (7 graded filesystem checks)", color=FG, fontsize=13, loc="left")
    ax1.invert_yaxis()
    for sp in ax1.spines.values():
        sp.set_visible(False)
    ax1.tick_params(colors=FG, labelbottom=False, length=0)

    # ---- panel 2: speed vs quality ----
    ax2.set_facecolor(BG)
    for m in models:
        x = sum(walls[m]) / len(walls[m])
        y = scores[m][0]
        c = PALETTE.get(m, FALLBACK)
        size = 260 + 40 * (sum(calls[m]) / len(calls[m]))
        ax2.scatter(x, y, s=size, color=c, zorder=3, edgecolors=BG, linewidths=1.5)
        ax2.annotate(
            m, (x, y), xytext=(14, -4), textcoords="offset points",
            color=FG, fontsize=10.5,
        )
    ax2.set_xlabel("avg seconds per task  →  slower", color=FG, fontsize=12)
    ax2.set_ylabel("tasks passed (of 7)", color=FG, fontsize=12)
    ax2.set_ylim(-0.4, 7.6)
    ax2.invert_xaxis()  # left = fast: the best corner is top-left
    ax2.annotate("fast & sharp", xy=(0.06, 0.94), xycoords="axes fraction",
                 color="#6ddb83", fontsize=10, style="italic")
    ax2.grid(color=GRID, alpha=0.6, zorder=1)
    for sp in ax2.spines.values():
        sp.set_color(GRID)
    ax2.tick_params(colors=FG, labelsize=10)

    fig.suptitle("tsuro agent eval — real loop, bash tier, 7 tasks",
                 color=FG, fontsize=16, fontweight="bold", x=0.02, ha="left", y=0.98)
    fig.text(0.02, 0.925,
             "same system prompt · bash-only toolset · fresh workspace per run · graded by filesystem state",
             color=FALLBACK, fontsize=10)
    fig.tight_layout(rect=[0, 0, 1, 0.90])
    fig.savefig(out, facecolor=BG, bbox_inches="tight")
    print(f"wrote {out}")
    for m in models:
        print(f"  {m:26} {scores[m][0]}/{scores[m][1]}"
              f"  avg {sum(walls[m])/len(walls[m]):5.1f}s"
              f"  {sum(calls[m])/len(calls[m]):.1f} calls/task")


if __name__ == "__main__":
    main()
