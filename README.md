# tsuro

A local-first desktop agent for Ubuntu GNOME (Wayland). You give it a task in
plain English (typed or spoken); it plans, acts on your actual desktop, and
reports back. One loop, tiered tools:

    bash -> browser -> windows -> ui -> see

Everything runs on your machine. Only the model API leaves it.

## Why it is not a screenshot agent

Most desktop agents look at pixels. tsuro prefers structure and drops to
pixels only as a last resort, which makes it faster and cheaper per task:

1. **bash** - shell commands, app launches, URLs, system CLIs. A narrow static
   guard refuses catastrophic commands (mkfs, dd of=/dev/sd*, fork bombs,
   curl | sh).
2. **browser** - DOM-level control over the browser's own DevTools protocol.
   Client is hand-rolled: a pure-stdlib RFC 6455 WebSocket speaking Chrome CDP
   and Firefox/Zen WebDriver BiDi, zero new Python dependencies. `snapshot`
   returns visible text plus interactive elements as `@eN` refs; click/type/
   eval act on refs. No screenshots.
3. **windows** - list / focus / move / tile (2x2) / wait over D-Bus. Backed by
   a vendored GNOME Shell extension (derived from ws-dbus, MIT): GNOME's
   Shell.Introspect is AccessDenied on GNOME 50 and has no geometry or focus,
   so the project owns its D-Bus interface instead.
4. **ui** - semantic in-app control via AT-SPI over raw zbus: `tree` lists a
   window's interactive elements as `@eN` refs, click/type act on refs.
5. **see** - screenshot through the xdg portal plus vision, with a per-task
   screenshot budget (5), unchanged-image detection, and history pruning so
   only the newest image stays in context. Input: click, drag
   (press-move-release for drawing and rubber-band-select), type, and key
   combos, mapped from image pixels through a true EV_ABS uinput pointer.

The Rust CLI (`src/`) implements tiers 3-5 plus uinput typing/clicking over
ydotool. Contract: exactly one line of JSON on stdout, exit code mirrors ok.

## Voice, fully on device

- faster-whisper (int8, CPU) for STT, Silero v6 neural VAD fed directly as
  ONNX (2 MB model, onnxruntime, no torch). Nothing leaves the machine.
- Continuous listening with endpointing, push-to-talk (hold), and barge-in
  that cancels a running task only on a *confirmed* transcript - ambient
  noise and keyboard clacks never kill a task.
- Whisper's famous silence artifacts ("Thank you.", Amara.org subtitles) pass
  a hallucination filter and become noise events, not commands.
- Keys: `/voice` in the TUI, Alt+V / F9 in-terminal, Ctrl+Alt+V globally
  (registered by setup). Say "voice off" to leave.

## Safety model

- Default `yolo`: full auto. `/safe` gates destructive actions (rm, sudo,
  force-push, gsettings set, screen clicks, window close...) with a y/n key
  or a spoken yes/no. The classifier is static code; the model never rates
  its own actions.
- Declined calls reach the model as `user_declined` errors so it adapts
  instead of retrying.
- Every run writes a JSONL transcript (`~/.local/share/tsuro/runs/`, 0600):
  full audit trail of prompts, tool calls, and results.
- The agent is not sandboxed. You watch it work, like a terminal with hands.

## Setup

Requirements: Ubuntu 24.04+ with GNOME Wayland, uv, a Rust toolchain.

    scripts/setup.sh all          # build + extension + portal + udev + ydotool + hotkey
    echo "TSURO_API_KEY=sk-..." > .env && chmod 600 .env
    scripts/setup.sh doctor       # 7 core checks; every failure prints its fix

Then log out and back in once (GNOME caches extension JS; the input group
needs a new session). This is the only manual step.

`scripts/uninstall.sh` undoes all of it. `scripts/setup.sh desktop` adds a
launcher to the GNOME app grid.

## Run

    uv run python agent/tui.py                 # interactive
    uv run python agent/main.py "<task>"       # one-shot
    uv run python agent/tui.py --voice         # start in voice mode

TUI commands: /help /tools /model /safe /yolo /voice /redo /transcript
/clear /exit

Models: defaults to gpt-6-luna (tool+vision capable, fastest of four
benchmarked); `/model luna|haiku|kimi|ds` switches live, `TSURO_MODEL` and
`TSURO_API_BASE` override at launch. Any OpenAI-compatible chat-completions
endpoint works.

## Bench

`eval/` runs the real agent loop (real system prompt, bash toolset, fresh
workspace per run, subprocess isolation, 150 s cap) on 7 filesystem-graded
tasks. Graded by filesystem state, never by the model's own claims.

    uv run python eval/run.py [models...]

Current results (eval/results.md): gpt-6-luna, claude-haiku-5-5 and
glm-5.3-flash all 7/7 at 4-5 s/task; deepseek-v4.1-flash-fast 5/7, failing
multi-step tasks 0-for-3.

## Tests

70 offline unit tests - voice VAD and barge-in, the TUI loop, safety tables,
the browser client, run-task cancellation - no microphone, network, or model
needed, full suite in about a second:

    uv run python -m unittest discover -s tests

Live browser gates (real headless Zen + Chrome DOM flows):

    TSURO_LIVE_BROWSER_TESTS=1 uv run python -m unittest tests.test_browser -v

## Layout

    agent/    Python: tui, voice, llm, tools, safety, browser, mcp_server
    src/      Rust: window/input/vision/a11y CLI over zbus (single-line JSON)
    extension/  vendored GNOME Shell extension (tsuro-wm) for window control
    tests/    offline unit tests; live browser gates behind an env var
    eval/     filesystem-graded model benchmark
    scripts/  setup.sh, uninstall.sh, launcher, ydotoold user service

`agent/mcp_server.py` also exposes the tool tiers (bash/windows/ui/see) over
stdio MCP, so any MCP client can drive the same OS layer.

## Known limits

- GNOME Wayland on Ubuntu only; the one re-login is unavoidable.
- Voice is English (whisper base.en); replies are printed, never spoken.
- No sandbox: safe mode gates the destructive tier, it does not jail it.
