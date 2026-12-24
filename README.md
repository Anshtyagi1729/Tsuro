# tsuro

A fast, minimal, whole-desktop AI agent for Ubuntu GNOME (Wayland).
Terminal brain, desktop soul - one loop, tiered tools:
bash -> browser -> windows -> ui -> see.
Everything runs on your machine; only the model API leaves it.

## What it is

tsuro is a local desktop agent that can control your computer: launch apps,
browse the web, manage windows, click and type, read the screen, and take
actions through a simple terminal interface with an optional hands-free
voice mode. It is designed to be transparent, auditable, and under your
control at all times.

## Features

Interactive TUI - ANSI-colored terminal loop with /help, /safe, /yolo,
/voice, /redo, /transcript, /clear, /exit

Voice mode - on-device STT (faster-whisper + Silero VAD), push-to-talk,
hands-free barge-in, whisper hallucination filter

Tiered tools - bash -> browser (DevTools/CDP) -> windows -> ui (AT-SPI) ->
see (screenshots)

Safety dial - /safe gates destructive actions (rm, sudo, clicks, window
close...); static classifier, no model judgment

Transcripts - full audit trail of every action, 0600 permissions, JSONL
format

One-shot mode - uv run python agent/main.py "<task>" for single tasks

MCP server - agent/mcp_server.py exposes tsuro tools to OpenCode / any MCP
client

Off switch - scripts/uninstall.sh fully undoes setup

## Requirements

Ubuntu 24.04+ (GNOME Wayland)
uv (https://docs.astral.sh/uv/)
Rust toolchain
sudo for two setup steps (uinput rule + ydotool)

## Setup (one command)

git clone <repo>
cd tsuro

# 1. Build everything and configure the desktop
scripts/setup.sh all

# 2. Add your API key (chmod 600 .env)
echo "TSURO_API_KEY=sk-..." > .env
chmod 600 .env

# 3. Log out and back in once (GNOME caches extension JS;
#    the input group needs a new session)

Then verify:

scripts/setup.sh doctor     # 7 core checks, all should be ok

## Run

# Interactive agent (recommended)
uv run python agent/tui.py

# One-shot task
uv run python agent/main.py "open the calculator and compute 17 * 23"

# Voice mode (hands-free)
uv run python agent/tui.py --voice
  /voice        - toggle hands-free listening
  Alt+V / F9    - in-terminal voice keys
  Ctrl+Alt+V    - global hotkey (from setup)
  Say "voice off" or press Ctrl-C to exit voice mode

TUI commands: /help /tools /model /safe /yolo /voice /redo /transcript
/clear /exit

## How it works

tsuro uses a single loop: the model proposes a tool call, tsuro executes
it, the result is fed back, and the loop repeats until the task is done.

Tool tiers (cheapest first):

1. bash - shell commands, app launches, URLs, system CLIs
2. browser - DOM-level control over Chrome DevTools / Firefox WebDriver
   BiDi (no screenshots)
3. windows - GNOME window list/focus/move/tile/wait over D-Bus
4. ui - semantic AT-SPI in-app control (@eN refs, no screenshots)
5. see - screenshot + vision input (explicit fallback)

Safety: Destructive actions (rm, sudo, screen clicks, window close,
gsettings set...) ask for confirmation in /safe mode. The classifier is
static code - the model never rates its own actions. Transcripts are
written with 0600 permissions; .env is 0600 and gitignored.

## Project structure

tsuro/
  agent/     Python agent: tui, voice, llm, tools, safety, browser,
             mcp_server
  extension/ GNOME shell extension (tsuro-wm, D-Bus window control)
  scripts/   setup.sh, tsuro launcher, uninstall
  src/       Rust CLI (windows, see, ui, a11y over zbus/AT-SPI)
  tests/     Offline unit tests (70 tests, no mic/network/model)
  eval/      Task benchmarks: eval/run.py [models...]
  plan.md    Build plan & status
  pyproject.toml
  Cargo.toml
  .env       your API key (gitignored, 0600)

## Troubleshooting

scripts/setup.sh doctor - every FAIL prints its fix
Extension problems: journalctl --user -b -g tsuro
Transcripts: ~/.local/share/tsuro/runs/*.jsonl
Voice issues: scripts/setup.sh voicekey re-registers the global hotkey
Full uninstall: scripts/uninstall.sh

## License

Private - not for public distribution.
