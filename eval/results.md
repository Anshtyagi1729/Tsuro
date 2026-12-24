# tsuro agent eval — real loop, bash tier

7 graded filesystem tasks (create/sum/reverse/rename/search/json/tree) run through
the actual agent loop (real system prompt, bash-only toolset, fresh workspace per
run, subprocess isolation, 150s cap). Graded by filesystem state, not by claims.

Methodology: first pass single-run; every failed cell re-tried twice more —
score = pass on ANY of 3 attempts (capability, not one-sample luck);
speed = first-attempt walls under identical conditions.

| model | score | avg s/task | calls/task | notes |
|---|---|---|---|---|
| gpt-6-luna | 7/7 | 4.1 | 1.3 | flubbed 2 once, recovered on retry |
| claude-haiku-5-5 | 7/7 | 4.4 | 1.4 | clean first pass |
| glm-5.3-flash | 7/7 | 4.6 | **1.0** | everything in one bash call |
| deepseek-v4.1-flash-fast | 5/7 | **3.0** | 1.6 | 0/3 on 2-sum and 4-rename |

Genuine capability failures by deepseek-v4.1-flash-fast: the shell-pipeline sum
and the multi-file rename — both multi-step precision tasks — failed all three
attempts. Its 3s/task speed edge is real; the quality gap on multi-step work is
real too. The other three models are functionally tied at this tier; luna is
fastest of the perfect scorers, glm-5.3-flash the most tool-efficient.

Rerun: `uv run python eval/run.py` · plot: `uv run --with matplotlib python eval/plot.py`
