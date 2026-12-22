"""On-device voice input: microphone capture + faster-whisper (CPU, int8).

Nothing leaves the machine. The model file downloads once into
$XDG_DATA_HOME/tsuro/models and every transcription after that is fully
local. Capture: parecord (PipeWire/Pulse) with arecord fallback.
"""

import array
import importlib.util
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

RATE = 16000
CHUNK = 1600  # 100ms
CHUNK_S = CHUNK / RATE


def _reason(msg):
    return msg


def _capture_cmd():
    """Raw 16k mono s16le PCM to stdout, or None with a reason."""
    if shutil.which("parecord"):
        return ["parecord", "--format=s16le", "--rate=16000", "--channels=1"]
    if shutil.which("arecord"):
        return ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1"]
    return None


def available():
    """Cheap probe for the doctor line: capture tool + library present."""
    if _capture_cmd() is None:
        return False, "no audio capture tool (parecord/arecord)"
    if importlib.util.find_spec("faster_whisper") is None:
        return False, "faster-whisper not installed (uv sync)"
    return True, "on-device, " + os.environ.get("TSURO_STT_MODEL", "base.en")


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


def record_utterance(lead_s=8.0, max_s=12.0, silence_s=1.2, stop_check=None):
    """Record one utterance. Returns (pcm_bytes, seconds) or (None, 0).

    Energy-based endpointing: calibrates the noise floor for the first 0.5s,
    then waits for speech and stops after `silence_s` of quiet. `stop_check`
    is polled every 100ms so a hotkey can cut recording short. Raises
    KeyboardInterrupt cleanly on Ctrl-C (the capture process is killed).
    """
    cmd = _capture_cmd()
    if cmd is None:
        raise RuntimeError("no audio capture tool available")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    chunks = []
    try:
        # calibrate the noise floor from the first 0.5s
        floor = 50.0
        for _ in range(5):
            pcm = p.stdout.read(CHUNK * 2)
            if not pcm:
                break
            chunks.append(pcm)
            floor = max(floor, _rms(pcm))
        threshold = max(floor * 4.0, 100.0)

        spoken = False
        quiet = 0.0
        pre = list(chunks)  # keep ~0.5s of pre-roll
        waited = 0.0
        while waited < lead_s and len(chunks) * CHUNK_S < max_s:
            if stop_check is not None and stop_check():
                if spoken:
                    break
                return None, 0.0
            pcm = p.stdout.read(CHUNK * 2)
            if not pcm:
                break
            rms = _rms(pcm)
            if not spoken:
                # waiting for speech; refresh pre-roll, extend the wait budget
                pre.append(pcm)
                if len(pre) * CHUNK_S > 0.6:
                    pre.pop(0)
                if rms > threshold:
                    spoken = True
                    chunks = list(pre)
                    chunks.append(pcm)
                    quiet = 0.0
                waited += CHUNK_S
            else:
                chunks.append(pcm)
                if rms < threshold:
                    quiet += CHUNK_S
                    if quiet >= silence_s:
                        break
                else:
                    quiet = 0.0

        if not spoken:
            return None, 0.0
        pcm = b"".join(chunks)
        return pcm, round(len(chunks) * CHUNK_S, 2)
    finally:
        p.kill()
        p.wait()


def transcribe(pcm: bytes):
    """PCM (16k mono s16le) -> text. Fully local. Empty string on silence."""
    try:
        import numpy as np

        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    except ImportError:
        # numpy ships with faster-whisper; this is a belt-and-braces path
        return ""
    if audio.size < RATE // 2:
        return ""
    lang = os.environ.get("TSURO_STT_LANG", "en")
    segments, _ = get_model().transcribe(
        audio,
        language=None if lang == "auto" else lang,
        beam_size=1,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300},
    )
    return " ".join(s.text.strip() for s in segments).strip()


if __name__ == "__main__":
    # smoke test: record one utterance and transcribe it
    ok, why = available()
    print("voice:", "ready" if ok else why, file=sys.stderr)
    print("recording... speak now (max 12s, stop with 1.2s of silence)", file=sys.stderr)
    pcm, dur = record_utterance()
    if pcm is None:
        print("no speech detected", file=sys.stderr)
        sys.exit(0)
    print(f"captured {dur}s, {len(pcm)} bytes", file=sys.stderr)
    print("transcript:", transcribe(pcm))
