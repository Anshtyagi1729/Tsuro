"""On-device voice input. No spoken replies; text stays the primary interface.

Nothing leaves the machine. Model files download once into
$XDG_DATA_HOME/tsuro/models; every transcription after that is fully local.
Capture: parec (PipeWire/Pulse) with arecord fallback.

Input paths (all feed the same transcript pipeline):
  * hold-to-talk: the GNOME stone (or anything) rewrites the hold file
    ($XDG_RUNTIME_DIR/tsuro/voice.hold: "start"/"stop") — deterministic
    capture, no VAD needed. This is the reliable path.
  * hands-free: continuous listening with neural VAD endpointing
    (Silero ONNX) and a fallback energy segmenter. Barge-in cancels a
    running task only once a transcript is confirmed, so ambience and
    keyboard noise never kill a task.
  * one-shot: record_utterance() for scripted callers.

Transcripts pass a hallucination filter before they can act: whisper's
famous silence artifacts ("Thank you.", "...") and low-confidence noise
become ("noise", ...) events, not commands.
"""

import array
import importlib.util
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

RATE = 16000
CHUNK = 1600  # 100ms
CHUNK_S = CHUNK / RATE
FRAME_BYTES = CHUNK * 2


def _reason(msg):
    return msg


def _capture_cmd():
    """Raw 16k mono s16le PCM to stdout, or None with a reason.

    NOTE: parecord (file variant) dies instantly with "Failed to open audio
    file" — the raw-to-stdout tool is parec. Verified the hard way.
    """
    if shutil.which("parec"):
        return ["parec", "--format=s16le", "--rate=16000", "--channels=1"]
    if shutil.which("arecord"):
        return ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1"]
    return None


def available():
    """Cheap probe for the doctor line: capture tool + library present."""
    if _capture_cmd() is None:
        return False, "no audio capture tool (parec/arecord)"
    if importlib.util.find_spec("faster_whisper") is None:
        return False, "faster-whisper not installed (uv sync)"
    vad = "silero VAD" if importlib.util.find_spec("onnxruntime") is not None else "energy VAD"
    return True, f"on-device ({vad}), " + os.environ.get("TSURO_STT_MODEL", "base.en")


_model = None


def get_model():
    """Lazy-load the whisper model (CPU, int8). Downloads once."""
    global _model
    if _model is not None:
        return _model
    from faster_whisper import WhisperModel

    name = os.environ.get("TSURO_STT_MODEL", "base.en")
    root = os.path.join(
        os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")),
        "tsuro",
        "models",
    )
    _model = WhisperModel(name, device="cpu", compute_type="int8", download_root=root)
    return _model


def _rms(pcm: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0
    acc = 0.0
    for s in samples:
        acc += float(s) * float(s)
    return math.sqrt(acc / len(samples))


def trigger_path():
    """The global hotkey (Ctrl+Alt+V) touches this file to summon voice."""
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(base, "tsuro", "voice.trigger")


def _baseline_mtime():
    try:
        return os.path.getmtime(trigger_path())
    except OSError:
        return -1.0  # file absent: its first-ever touch must fire


_last_trigger_mtime = _baseline_mtime()


def consume_trigger():
    """True exactly once per touch of the trigger file."""
    global _last_trigger_mtime
    try:
        mtime = os.path.getmtime(trigger_path())
    except OSError:
        _last_trigger_mtime = -1.0
        return False
    if mtime != _last_trigger_mtime:
        _last_trigger_mtime = mtime
        return True
    return False


def hold_path():
    """Push-to-talk signal file: the stone holds -> "start", releases -> "stop"."""
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(base, "tsuro", "voice.hold")


_hold_state = (None, None)  # (mtime, content) last delivered


def consume_hold():
    """'start'/'stop' exactly once per rewrite of the hold file, else None."""
    global _hold_state
    try:
        mtime = os.path.getmtime(hold_path())
    except OSError:
        _hold_state = (None, None)
        return None
    if mtime == _hold_state[0]:
        return None
    try:
        content = Path(hold_path()).read_text().strip()
    except OSError:
        return None
    _hold_state = (mtime, content)
    return content if content in ("start", "stop") else None


def hold_signal(content):
    """Write a hold signal (the extension-side contract; used by tests/tools)."""
    path = Path(hold_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    os.utime(path)


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class Segmenter:
    """Energy-based VAD / endpointing over fixed 100ms PCM frames.

    feed(frame) returns zero or more of:
      ("start", None)            speech just crossed the threshold
      ("end", (pcm, seconds))    an utterance ended (pcm is None if too short)

    The first few frames calibrate the ambient noise floor. A short pre-roll
    keeps the first syllable from being clipped; trailing quiet is included so
    whisper sees a natural tail.
    """

    def __init__(
        self,
        *,
        calibration_frames=4,
        silence_s=1.2,
        max_s=20.0,
        min_s=0.12,
        pre_s=0.4,
        start_ratio=3.5,
        floor_min=40.0,
        onset_frames=2,
    ):
        self.calibration_frames = calibration_frames
        self.silence_s = silence_s
        self.max_s = max_s
        self.min_s = min_s
        self.pre_frames = max(0, round(pre_s / CHUNK_S))
        self.start_ratio = start_ratio
        self.floor_min = floor_min
        self.onset_frames = max(1, onset_frames)
        self.calibrated = 0
        self._cal_rms = []
        self.floor = floor_min
        self.threshold = 100.0
        self.pre = deque(maxlen=self.pre_frames)
        self.speaking = False
        self.forced = False  # push-to-talk hold flag (read between feeds)
        self._forced_speaking = False
        self.chunks = []
        self.quiet_s = 0.0
        self.active_frames = 0
        self.voiced_frames = 0
        self._onset = 0

    @property
    def ready(self):
        return self.calibrated >= self.calibration_frames

    def reset_stream(self):
        """Drop in-flight audio (e.g. barge-in cleanup) but keep calibration."""
        self.speaking = False
        self._forced_speaking = False
        self.chunks = []
        self.quiet_s = 0.0
        self.active_frames = 0
        self.voiced_frames = 0
        self._onset = 0
        self.pre.clear()

    def flush(self):
        """Force-finish the current utterance (used by push-to-talk stop)."""
        if not self.speaking:
            return None
        pcm = b"".join(self.chunks)
        seconds = round(len(self.chunks) * CHUNK_S, 2)
        self.speaking = False
        self._forced_speaking = False
        self.chunks = []
        self.quiet_s = 0.0
        self.active_frames = 0
        self.voiced_frames = 0
        self._onset = 0
        return pcm, seconds

    def feed(self, frame):
        events = []
        rms = _rms(frame)

        # Push-to-talk rising edge: start immediately, bypass calibration/VAD.
        if self.forced and not self.speaking:
            self.speaking = True
            self._forced_speaking = True
            self.chunks = list(self.pre)
            self.pre.clear()
            self.quiet_s = 0.0
            self.active_frames = 0
            self.voiced_frames = 0
            self._onset = 0
            events.append(("start", None))

        if self._forced_speaking:
            if not self.forced:
                # Release happened between feeds: emit everything held.
                pcm = b"".join(self.chunks)
                seconds = round(len(self.chunks) * CHUNK_S, 2)
                valid = self.active_frames * CHUNK_S >= self.min_s - 1e-9
                self.speaking = False
                self._forced_speaking = False
                self.chunks = []
                self.quiet_s = 0.0
                self.active_frames = 0
                self.voiced_frames = 0
                self._onset = 0
                events.append(("end", (pcm if valid else None, seconds)))
                return events
            self.chunks.append(frame)
            self.active_frames += 1
            self.voiced_frames += 1
            if self.active_frames * CHUNK_S >= self.max_s - 1e-9:
                pcm = b"".join(self.chunks)
                seconds = round(len(self.chunks) * CHUNK_S, 2)
                valid = self.active_frames * CHUNK_S >= self.min_s - 1e-9
                self.speaking = False
                self._forced_speaking = False  # fresh start next feed if still held
                self.chunks = []
                self.quiet_s = 0.0
                self.active_frames = 0
                self.voiced_frames = 0
                self._onset = 0
                events.append(("end", (pcm if valid else None, seconds)))
            return events

        if not self.ready:
            self._cal_rms.append(rms)
            self.calibrated += 1
            self.pre.append(frame)
            if self.ready:
                # Median resists a single loud click while calibrating.
                noise = sorted(self._cal_rms)[len(self._cal_rms) // 2]
                self.floor = max(self.floor_min, noise)
                self.threshold = max(self.floor * self.start_ratio, 100.0)
                self._onset = 0
            return events

        if not self.speaking:
            if rms > self.threshold:
                # Require a couple of consecutive loud frames: a keyboard clack
                # shouldn't interrupt a task or start a whisper decode.
                self._onset += 1
                self.pre.append(frame)
                if self._onset >= self.onset_frames:
                    self.speaking = True
                    self.chunks = list(self.pre)
                    self.pre.clear()
                    self.quiet_s = 0.0
                    self.active_frames = self._onset
                    self.voiced_frames = self._onset
                    self._onset = 0
                    events.append(("start", None))
                return events
            self._onset = 0
            self.pre.append(frame)
            # Track slow ambient drift so the threshold does not go stale.
            self.floor = max(self.floor_min, 0.98 * self.floor + 0.02 * rms)
            self.threshold = max(self.floor * self.start_ratio, 100.0)
            return events

        self.chunks.append(frame)
        self.active_frames += 1
        if rms < self.threshold:
            self.quiet_s += CHUNK_S
        else:
            self.quiet_s = 0.0
            self.voiced_frames += 1

        if self.quiet_s >= self.silence_s - 1e-9 or self.active_frames * CHUNK_S >= self.max_s:
            pcm = b"".join(self.chunks)
            seconds = round(len(self.chunks) * CHUNK_S, 2)
            valid = self.voiced_frames * CHUNK_S >= self.min_s
            self.speaking = False
            self.chunks = []
            self.quiet_s = 0.0
            self.active_frames = 0
            self.voiced_frames = 0
            self._onset = 0
            events.append(("end", (pcm if valid else None, seconds)))
        return events


def record_utterance(lead_s=8.0, max_s=12.0, silence_s=1.2, stop_check=None):
    """Record one utterance. Returns (pcm_bytes, seconds) or (None, 0).

    Push-to-talk / one-shot path. `stop_check` is polled every 100ms so a
    hotkey can cut recording short. Raises KeyboardInterrupt cleanly on
    Ctrl-C (the capture process is killed).
    """
    cmd = _capture_cmd()
    if cmd is None:
        raise RuntimeError("no audio capture tool available")
    p = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    seg = Segmenter(
        calibration_frames=5, silence_s=silence_s, max_s=max_s, min_s=0.1
    )
    waited = 0.0
    speaking = False
    try:
        while True:
            if stop_check is not None and stop_check():
                if speaking:
                    got = seg.flush()
                    return got if got else (None, 0.0)
                return None, 0.0
            frame = p.stdout.read(FRAME_BYTES)
            if not frame:
                if speaking:
                    got = seg.flush()
                    if got:
                        return got
                break
            if len(frame) < FRAME_BYTES:
                frame += b"\x00" * (FRAME_BYTES - len(frame))
            for kind, payload in seg.feed(frame):
                if kind == "start":
                    speaking = True
                else:
                    pcm, seconds = payload
                    if pcm:
                        return pcm, seconds
                    speaking = False
            if seg.ready and not speaking:
                waited += CHUNK_S
                if waited >= lead_s:
                    return None, 0.0
    finally:
        p.kill()
        p.wait()
    return None, 0.0


SILERO_CHUNK = 512  # samples per VAD call: 32ms at 16k
SILERO_URL = "https://github.com/snakers4/silero-vad/raw/v6.3/src/silero_vad/data/silero-vad.onnx"


def _silero_model_path() -> Path:
    """Locate (or atomically download) silero-vad.onnx under $XDG_DATA_HOME."""
    root = (
        Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        / "tsuro"
        / "models"
    )
    path = root / "silero-vad.onnx"
    if path.exists():
        return path
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / (path.name + ".part")
    try:
        with urllib.request.urlopen(SILERO_URL, timeout=60) as resp, open(tmp, "wb") as f:
            shutil.copyfileobj(resp, f)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


class _SileroVAD:
    """Thin wrapper over the Silero v6 ONNX session; stateful per-stream.

    The upstream wrapper feeds each 512-sample chunk PREPENDED with a
    rolling 64-sample context (576 in). Plain 512-sample inputs run without
    erroring but output near-zero probabilities on speech — verified the
    hard way, so the context is part of the contract.
    """

    CONTEXT = 64  # samples carried between chunks @16k

    def __init__(self, model_path):
        import numpy as np
        import onnxruntime as ort

        self._np = np
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(model_path), providers=["CPUExecutionProvider"], sess_options=opts
        )
        self._state = np.zeros((2, 1, 128), np.float32)
        self._context = np.zeros((1, self.CONTEXT), np.float32)

    def prob(self, samples_f32) -> float:
        np = self._np
        x = np.concatenate([self._context, samples_f32[None]], axis=1)
        prob, self._state = self._session.run(
            None,
            {
                "input": x,
                "state": self._state,
                "sr": np.array(RATE, dtype=np.int64),
            },
        )
        self._context = x[:, -self.CONTEXT:]
        return float(prob[0][0])


class SileroSegmenter:
    """Neural VAD / endpointing with the same protocol as `Segmenter`.

    feed(frame) -> [("start", None) | ("end", (pcm|None, seconds))]. The model
    sees every 32ms chunk (even idle, for state continuity); endpointing is
    thresholded probability counting: `start_s` of consecutive voiced chunks
    opens, `silence_s` of quiet closes, `max_s` caps. Push-to-talk `forced`
    mirrors the energy segmenter's hold semantics exactly.
    """

    def __init__(
        self,
        *,
        vad=None,
        threshold=0.5,
        start_s=0.24,
        silence_s=1.0,
        max_s=20.0,
        min_s=0.2,
        pre_s=0.4,
    ):
        import numpy as np

        self._np = np
        self.vad = vad if vad is not None else _SileroVAD(_silero_model_path())
        self.threshold = threshold
        self.start_s = start_s
        self.silence_s = silence_s
        self.max_s = max_s
        self.min_s = min_s
        self.pre = deque(maxlen=max(0, round(pre_s / CHUNK_S)))
        self.speaking = False
        self.forced = False
        self._forced_speaking = False
        self.last_speech_ratio = None  # voiced/total chunks of the last utterance
        self.chunks = []
        self._buf = b""
        self._streak = 0
        self._quiet = 0.0
        self._speech_chunks = 0
        self._total_chunks = 0

    @property
    def ready(self):
        return True

    def reset_stream(self):
        """Drop in-flight audio (e.g. barge-in cleanup) but keep the model."""
        self.speaking = False
        self._forced_speaking = False
        self.chunks = []
        self._buf = b""
        self._streak = 0
        self._quiet = 0.0
        self._speech_chunks = 0
        self._total_chunks = 0
        self.pre.clear()

    def flush(self):
        """Force-finish the current utterance."""
        if not self.speaking:
            return None
        pcm = b"".join(self.chunks)
        seconds = round(len(self.chunks) * CHUNK_S, 2)
        self._finish()
        return pcm, seconds

    def _finish(self):
        total = self._total_chunks
        self.last_speech_ratio = (self._speech_chunks / total) if total else 0.0
        self.speaking = False
        self._forced_speaking = False
        self.chunks = []
        self._quiet = 0.0
        self._speech_chunks = 0
        self._total_chunks = 0

    def _emit_end(self, events, *, forced):
        pcm = b"".join(self.chunks)
        seconds = round(len(self.chunks) * CHUNK_S, 2)
        if forced:
            valid = seconds >= self.min_s - 1e-9
        else:
            valid = self._speech_chunks * (SILERO_CHUNK / RATE) >= self.min_s - 1e-9
        self._finish()
        if forced:
            # Deterministic capture: the user chose to hold the stone — no
            # VAD evidence to filter on (whisper's own gates still apply).
            self.last_speech_ratio = None
        events.append(("end", (pcm if valid else None, seconds)))

    def feed(self, frame):
        np = self._np
        events = []

        # Push-to-talk rising edge: start immediately, bypass the VAD.
        if self.forced and not self.speaking:
            self.speaking = True
            self._forced_speaking = True
            self.chunks = list(self.pre)
            self.pre.clear()
            self._streak = 0
            self._quiet = 0.0
            self._speech_chunks = 0
            self._total_chunks = 0
            events.append(("start", None))

        if self._forced_speaking:
            if not self.forced:
                # Release happened between feeds: emit everything held.
                self._emit_end(events, forced=True)
                return events
            self.chunks.append(frame)
            if len(self.chunks) * CHUNK_S >= self.max_s - 1e-9:
                self._emit_end(events, forced=True)
                # a fresh start happens on the next feed if still held
        elif self.speaking:
            self.chunks.append(frame)
        else:
            self.pre.append(frame)

        self._buf += frame
        step = SILERO_CHUNK * 2
        while len(self._buf) >= step:
            samples = np.frombuffer(self._buf[:step], dtype=np.int16)
            self._buf = self._buf[step:]
            prob = self.vad.prob(samples.astype(np.float32) / 32768.0)
            chunk_s = SILERO_CHUNK / RATE

            if not self.speaking:
                self._streak = self._streak + 1 if prob >= self.threshold else 0
                if self._streak * chunk_s >= self.start_s - 1e-9:
                    self.speaking = True
                    self.chunks = list(self.pre)
                    self.pre.clear()
                    self._quiet = 0.0
                    self._speech_chunks = 0
                    self._total_chunks = 0
                    events.append(("start", None))
                continue

            self._total_chunks += 1
            if prob >= self.threshold:
                self._speech_chunks += 1
                self._quiet = 0.0
            else:
                self._quiet += chunk_s
            if self._forced_speaking:
                continue  # endpoints come from the hold flag, not the VAD
            if (
                self._quiet >= self.silence_s - 1e-9
                or self._speech_chunks * chunk_s >= self.max_s - 1e-9
            ):
                self._emit_end(events, forced=False)
        return events


def make_segmenter(*, silence_s=None, max_s=None, min_s=None):
    """Silero neural VAD if runtime + model are usable, else the energy one."""
    try:
        seg = SileroSegmenter(
            silence_s=silence_s if silence_s is not None else _env_float("TSURO_VOICE_SILENCE", 1.0),
            max_s=max_s if max_s is not None else _env_float("TSURO_VOICE_MAX", 20.0),
            min_s=min_s if min_s is not None else 0.2,
        )
        return seg, "silero"
    except Exception:  # ImportError (no onnxruntime), OSError (download/offline)
        seg = Segmenter(
            calibration_frames=4,
            silence_s=silence_s if silence_s is not None else _env_float("TSURO_VOICE_SILENCE", 1.2),
            max_s=max_s if max_s is not None else _env_float("TSURO_VOICE_MAX", 20.0),
            min_s=min_s if min_s is not None else 0.12,
        )
        return seg, "energy"


def transcribe_detailed(pcm: bytes):
    """PCM -> {"text", "no_speech", "avg_logprob"}; Nones when whisper is silent."""
    try:
        import numpy as np

        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    except ImportError:
        # numpy ships with faster-whisper; this is a belt-and-braces path
        return {"text": "", "no_speech": None, "avg_logprob": None}
    if audio.size < RATE // 2:
        return {"text": "", "no_speech": None, "avg_logprob": None}
    lang = os.environ.get("TSURO_STT_LANG", "en")
    segments, _ = get_model().transcribe(
        audio,
        language=None if lang == "auto" else lang,
        beam_size=1,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300},
    )
    texts = []
    no_speech = None
    avg_logprob = None
    for s in segments:
        texts.append(s.text.strip())
        no_speech = s.no_speech_prob if no_speech is None else max(no_speech, s.no_speech_prob)
        avg_logprob = s.avg_logprob if avg_logprob is None else min(avg_logprob, s.avg_logprob)
    return {"text": " ".join(texts).strip(), "no_speech": no_speech, "avg_logprob": avg_logprob}


def transcribe(pcm: bytes):
    """PCM (16k mono s16le) -> text. Fully local. Empty string on silence."""
    return transcribe_detailed(pcm)["text"]


_HALLUCINATIONS = {
    "thank you",
    "thank you so much",
    "thanks",
    "thanks for watching",
    "you",
    "bye",
    "bye bye",
    "ok",
    "okay",
    "hmm",
    "mm",
    "mhm",
    "amara org",
    "subtitles by the amara org community",
    "please subscribe",
    "please subscribe to my channel",
    "silence",
    "music",
}


def _norm_text(text):
    text = "".join(c if c.isalnum() or c == " " else " " for c in text.lower())
    return " ".join(text.split())


def plausible_transcript(text, *, speech_ratio=None, no_speech=None, avg_logprob=None):
    """False for whisper silence artifacts / low-confidence noise.

    Empty or too-short transcripts, the famous hallucination set, blocklisted
    phrases (TSURO_VOICE_BLOCKLIST), and utterances whose VAD/confidence
    numbers say "this wasn't real speech" all get rejected.
    """
    norm = _norm_text(text or "")
    if not norm:
        return False
    if norm in _HALLUCINATIONS or norm.startswith("subtitles by") or "amara org" in norm:
        return False
    blocklist = os.environ.get("TSURO_VOICE_BLOCKLIST")
    if blocklist:
        for entry in blocklist.split(","):
            if entry.strip() and norm == _norm_text(entry):
                return False
    if speech_ratio is not None and speech_ratio < 0.20:
        return False
    if no_speech is not None and no_speech > 0.60:
        return False
    if avg_logprob is not None and avg_logprob < -1.0 and (speech_ratio is None or speech_ratio < 0.35):
        return False
    return True


class VoiceSession:
    """Continuous listening: capture/VAD thread + transcription thread.

    Events on `self.events` (queue.Queue):
      ("speech_start", None)
      ("speech_end", seconds)       speech ended but was too short/noisy
      ("transcribing", seconds)     utterance queued for whisper
      ("transcript", (text, secs))
      ("noise", (text, secs))       whisper heard words that failed the
                                    hallucination filter
      ("empty", seconds)            whisper heard no words
      ("error", message)
      ("stopped", None)

    Capture keeps running while whisper transcribes, so barge-in is detected
    promptly even while a previous utterance is still being decoded.
    """

    def __init__(
        self,
        *,
        segmenter=None,
        silence_s=None,
        max_s=None,
        transcribe_fn=None,
    ):
        self.events = queue.Queue()
        self._transcribe = transcribe_fn or transcribe_detailed
        if segmenter is not None:
            self._seg = segmenter
            self.vad = "injected"
        else:
            self._seg, self.vad = make_segmenter(silence_s=silence_s, max_s=max_s)
        self._stop = threading.Event()
        self._audio_q = queue.Queue()
        self._proc_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._proc = None
        self._threads = []
        self._started = False
        self._hearing = False
        self._hearing_since = 0.0
        self._transcribing = 0

    # ---- observable state (for the live TUI indicator) ----

    @property
    def hearing(self):
        with self._state_lock:
            return self._hearing

    @property
    def hearing_seconds(self):
        with self._state_lock:
            return time.monotonic() - self._hearing_since if self._hearing else 0.0

    @property
    def transcribing(self):
        with self._state_lock:
            return self._transcribing

    def _set_hearing(self, active):
        with self._state_lock:
            self._hearing = active
            self._hearing_since = time.monotonic() if active else 0.0

    def _bump_transcribing(self, delta):
        with self._state_lock:
            self._transcribing = max(0, self._transcribing + delta)

    # ---- lifecycle ----

    def start(self):
        if self._started:
            return
        self._started = True
        for target, name in (
            (self._capture_loop, "voice-capture"),
            (self._transcribe_loop, "voice-stt"),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self):
        if self._stop.is_set():
            return
        self._stop.set()
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
        self._audio_q.put(None)

    def join(self, timeout=None):
        for t in self._threads:
            t.join(timeout)

    def hold(self, on: bool):
        """Push-to-talk: the capture thread consumes this flag on its next feed.

        A plain bool write is atomic enough under the GIL; no lock.
        """
        self._seg.forced = on

    # ---- capture thread ----

    def _capture_loop(self):
        cmd = _capture_cmd()
        if cmd is None:
            self.events.put(("error", "no audio capture tool available"))
            self.events.put(("stopped", None))
            return
        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            with self._proc_lock:
                self._proc = proc
            while not self._stop.is_set():
                frame = proc.stdout.read(FRAME_BYTES)
                if not frame:
                    if not self._stop.is_set():
                        self.events.put(("error", "microphone capture stopped unexpectedly"))
                    break
                if len(frame) < FRAME_BYTES:
                    if self._stop.is_set():
                        break
                    frame += b"\x00" * (FRAME_BYTES - len(frame))
                for kind, payload in self._seg.feed(frame):
                    if kind == "start":
                        self._set_hearing(True)
                        self.events.put(("speech_start", None))
                    else:
                        pcm, seconds = payload
                        self._set_hearing(False)
                        if pcm:
                            ratio = getattr(self._seg, "last_speech_ratio", None)
                            self._bump_transcribing(1)
                            self.events.put(("transcribing", seconds))
                            self._audio_q.put((pcm, seconds, ratio))
                        else:
                            self.events.put(("speech_end", seconds))
        except OSError as e:
            if not self._stop.is_set():
                self.events.put(("error", f"audio capture failed: {e}"))
        finally:
            with self._proc_lock:
                self._proc = None
            if proc is not None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1)
                except (OSError, subprocess.SubprocessError):
                    pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
            self._set_hearing(False)
            self.events.put(("stopped", None))

    # ---- transcription thread ----

    def _transcribe_loop(self):
        while True:
            item = self._audio_q.get()
            if item is None or self._stop.is_set():
                return
            pcm, seconds, ratio = item
            try:
                result = self._transcribe(pcm)
            except Exception as e:  # never kill the listener on a decode failure
                self._bump_transcribing(-1)
                self.events.put(("error", f"transcription failed: {e}"))
                continue
            self._bump_transcribing(-1)
            # transcribe_fn may return the detailed dict or a plain string
            if isinstance(result, str):
                text, no_speech, avg_logprob = result, None, None
            else:
                text = result.get("text", "")
                no_speech = result.get("no_speech")
                avg_logprob = result.get("avg_logprob")
            if plausible_transcript(
                text, speech_ratio=ratio, no_speech=no_speech, avg_logprob=avg_logprob
            ):
                self.events.put(("transcript", (text.strip(), seconds)))
            elif text.strip():
                self.events.put(("noise", (text.strip(), seconds)))
            else:
                self.events.put(("empty", seconds))


if __name__ == "__main__":
    # smoke test: record one utterance and transcribe it
    ok, why = available()
    print("voice:", "ready" if ok else why, file=sys.stderr)
    seg, backend = make_segmenter()
    print(f"vad backend: {backend} ({type(seg).__name__})", file=sys.stderr)
    print("recording... speak now (max 12s, stop with 1.2s of silence)", file=sys.stderr)
    pcm, dur = record_utterance()
    if pcm is None:
        print("no speech detected", file=sys.stderr)
        sys.exit(0)
    print(f"captured {dur}s, {len(pcm)} bytes", file=sys.stderr)
    print("transcript:", transcribe(pcm))
