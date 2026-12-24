# tsuro — build plan & status

A fast, minimal, whole-desktop agent for Ubuntu 24.04 / GNOME Wayland.
One loop, tiered tools: **bash → browser → windows → ui → see**.
Live status as of 2026-12-23.

## Where we are

| Phase | Status | Notes |
|---|---|---|
| **0** Loop, LLM client, bash, transcripts | ✅ done, live-gated | gpt-6-luna default (fastest of 6 candidates measured; /model haiku/kimi/ds for alternates); `.env` loaded; guard, background launches, JSONL transcripts |
| **0.5** OS prerequisites | ✅ done | extension installed + enabled, **needs one more re-login** to load the `has_focus` fix; portal screenshot permission granted (PermissionStore, revocable); `udev` + `ydotool` done; `tsuro-ydotoold` user service active (runs via `sg input`, no root daemon) |
| **1** Tier 1 — `windows` | ✅ built, fixed, 🟡 gate on re-login | `src/wm.rs` + vendored `extension/`; fixed GNOME 50 `Meta.Window` call (`win.has_focus()`, was `appears_focused`); reload at next login |
| **2** Tier 3 — `see` | ✅ live | `see.screenshot` verified (model read the screen, 9.5s); `see.click-xy` **live-verified** via ydotool (absolute move + left click); `browser` key/press still to add |
| **3** Tier 2 — `ui` (AT-SPI) | ✅ live-gated | `ui tree/click/type/press` over raw zbus AT-SPI with `@eN` refs; verified: "set a 30s timer" in 19.8s, 11 calls, zero screenshots; hands-free voice mode on-device (faster-whisper base.en int8, continuous VAD, barge-in cancels the task, listen-only — no TTS; `/voice`, Alt+V, F9, global Ctrl+Alt+V toggle) |
| **3.5** Browser DevTools — `browser` | ✅ live (unit + headless gate) | pure-stdlib RFC6455 client; Zen/Firefox WebDriver BiDi + Chrome CDP; actions launch/tabs/open/snapshot/click/type/press/eval/back/forward/reload/close; `@eN` refs + visible text, no screenshots; `TSURO_LIVE_BROWSER_TESTS=1` runs headless Zen+Chrome DOM flows; `see` stays fallback for visual/canvas/captcha |
| **5** Voice 2.0 | ✅ live-validated | Silero v6 neural VAD (direct ONNX, 2MB model + onnxruntime, **no torch**; 64-sample context contract — verified on real speech: 10/10 utterances, transcripts plausible); whisper hallucination filter (`noise` events, never commands); barge-in only on confirmed transcripts — ambience can't kill tasks; push-to-talk hold file (`voice.hold`) → deterministic capture; `uv sync --extra voice` |
| **6** Stone companion | ⏸ reverted | GNOME stone companion changes reverted; the core agent (TUI, voice, tiered tools, safety) is intact. Re-add later if on-screen presence is wanted. |
| **7** Deployability | ✅ done | `scripts/setup.sh doctor` (7 core ok/fail checks + warn-only voice/browser, fix hints, right exit codes); `scripts/setup.sh desktop` + `scripts/tsuro` launcher (idempotent); one re-login remains the only manual step |
| **8** Safety dial | ✅ done | `yolo` default (user's choice) with `/safe` opt-in: static destructive classifier (`agent/safety.py` — rm/sudo/--force-push/gsettings/click-xy/window-close ask first; read-only device listings pass by design), `user_declined` tool contract, voice confirm via y/n key or spoken yes/no (a spoken "stop" during a prompt also halts the task) |
| **4** Bench & hardening | ✅ eval live | `eval/` — 7 filesystem-graded tasks × real agent loop (bash-only toolset, per-run subprocess isolation, 150s cap); `uv run python eval/run.py [models...]`; results land in `eval/results.md`; iterate prompt/pruning on the numbers |

**What works right now** (no re-login needed):
```bash
uv run python agent/tui.py                 # interactive, Ctrl-C exits, /exit, Ctrl-D
uv run python agent/main.py "<task>"       # one-shot
scripts/setup.sh doctor                    # verify the install: 7 core checks
```
Tools available today: `bash`, `browser` (DevTools), `see` (screenshots + vision). `windows` and `click-xy` show up automatically after the unlock step. Voice: `/voice` in the TUI or global Ctrl+Alt+V; push-to-talk arrives with the stone after re-login.

## The one-time unlock (needs your password + one re-login)

```bash
cd ~/Documents/Tsuro
scripts/setup.sh udev       # sudo: /dev/uinput rule + add you to input group
scripts/setup.sh ydotool    # sudo: apt install ydotool (ships ydotoold)
scripts/setup.sh ytdlp      # sudo, optional: real video IDs for the demo
```
Then **log out and back in once** (GNOME caches extension JS; group change needs new session).

Verify after re-login:
```bash
target/debug/tsuro windows          # -> {"ok":true,"data":{"windows":[...]}}
stat -c %a /dev/uinput              # -> 660, and you can write (group input)
```
If either fails: `scripts/setup.sh ext` / `scripts/setup.sh udev` and check `journalctl --user -b -g tsuro`.

## Next steps, in order

### 1. Gate: Phase 1 north-star demo (~5 min, after re-login)
Prompt: *"Open Chrome and open 4 different PewDiePie videos in a 2×2 grid"*
- 4 backgrounded Chrome launches (`bash` with `background:true`, or `yt-dlp ytsearch4:pewdiepie --get-id`)
- one `windows {action:"tile", match:"chrome", count:4}` call
- **Pass:** 4 windows tiled 2×2, ≤20s total, zero clicks, zero screenshots.
- Fix anything that shows up in `windows list` output (frame/focused fields, match by wm_class `Google-chrome`).

### 2. Finish Phase 2 — input (`input.rs`)
- `tsuro click-xy <x> <y>` → ydotool absolute move + click. **Precision gate:** 5 known points, <10px error. On failure: `gsettings set org.gnome.desktop.peripherals.mouse accel-profile 'flat'`, else custom uinput `EV_ABS` device (~100 LOC, evdev).
- `tsuro type <text>`, `tsuro key <combo>` (used by Tier 2's typing fallback).
- Optional: `tsuro shot --window <id>` — crop to window frame from `wm.rs` when available.
- Wire into the `see` schema: `click-xy` appears only when `_can_click()` is true.
- **Pass:** click a target on a canvas/no-DOM test page by sight; `see` tool can click a button it sees.

### 3. Phase 3 — Tier 2 semantic UI (`a11y.rs`, `refs.rs`)
- `ui {action:"tree", win_id}` → pruned interactive nodes with ephemeral `@eN` refs (cap ~150 nodes, names ≤80 chars).
- `ui click @eN` (`Action.DoAction(0)`, fallback: extents center → uinput click).
- `ui type @eN "text"` (`GrabFocus` + `EditableText.SetTextContents`, fallback uinput type).
- `ui press <keys>` → uinput keys.
- Focus-before-type via `wm.rs`; stale refs → `{"code":"stale_ref","hint":"re-run ui tree"}`.
- `sparse:true` when <3 interactive nodes or tree unusable → agent escalates to `see`.
- Launch Chrome with `--force-renderer-accessibility` for the AT-SPI path.
- **Pass:** toggle a GNOME Settings option via AT-SPI; activate a link in Chrome; a canvas app correctly escalates `sparse`→`see`.

### 4. Phase 4 — bench (`eval/`)
- 12 tasks in `eval/tasks.md`, `eval/run.py` reads transcripts → success / turns / latency / max tier.
- Failure injection: extension disabled, portal denied, stale refs, Chrome without a11y.
- Tune system prompt + pruning until stable over 3 runs.
- **Pass:** ≥90% Tier-1 tasks, ≥70% overall, no catastrophic action in any transcript.

## Known good decisions (don't relitigate)
- **Tiered tools, no MCP/frameworks:** bash, browser, windows, ui, see. `browser` speaks the browser's own DevTools protocol (BiDi for Zen/Firefox, CDP for Chrome) with zero new Python deps; screenshots are the explicit fallback, not the default browser path.
- **Vendored WM extension** (`tsuro-wm@tsuro`, MIT, derived from ws-dbus): GNOME 50 `Shell.Introspect` is AccessDenied, upstream has no geometry/focus and no shell-50 metadata. We own it.
- **Screenshots via portal only**; GNOME 50 can't parent the permission dialog for host apps, so `setup.sh portal` writes the PermissionStore grant (`''` → `yes`); `uninstall.sh` revokes it.
- **uinput via ydotool**; input precision is measured, not assumed.
- **Model:** gpt-6-luna (fastest tool calls of 6 candidates measured, tool+vision verified); alternates via `/model haiku|kimi|ds`; `TSURO_MODEL` overrides.
- **Safety:** print-as-you-go + Ctrl-C abort; narrow bash guard; transcripts 0600; `.env` 0600 and gitignored. The agent is not sandboxed — you watch it, like Skydive.
- **Off switch:** `scripts/uninstall.sh` undoes everything.
