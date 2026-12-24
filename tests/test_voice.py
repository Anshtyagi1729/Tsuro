"""Offline tests for voice mode: VAD, continuous session, cancellation, TUI loop.

Run: uv run python -m unittest discover -s tests -v
No microphone, network or model download needed. The real Silero model is
never instantiated: every SileroSegmenter test injects a scripted FakeVAD.
"""

import array
import io
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import main as agent_main  # noqa: E402
import tui as agent_tui  # noqa: E402
import voice  # noqa: E402


def tone(amplitude=0, frames=1):
    """Mono 16k s16le PCM frames of a constant amplitude."""
    samples = array.array("h", [amplitude] * (voice.CHUNK * frames))
    return samples.tobytes()


def split_frames(pcm):
    size = voice.FRAME_BYTES
    return [pcm[i : i + size] for i in range(0, len(pcm), size)]


class SegmenterTest(unittest.TestCase):
    def make(self, **kw):
        opts = dict(calibration_frames=4, silence_s=0.3, max_s=5.0, min_s=0.12)
        opts.update(kw)
        return voice.Segmenter(**opts)

    def test_speech_endpointing_with_preroll_and_tail(self):
        seg = self.make()
        events = []
        for frame in split_frames(tone(10, 4)):
            events += seg.feed(frame)
        self.assertEqual(events, [])
        self.assertTrue(seg.ready)

        # Two frames of pre-roll, four loud frames, three quiet frames.
        for frame in split_frames(tone(10, 2) + tone(2000, 4) + tone(10, 3)):
            events += seg.feed(frame)
        starts = [e for e in events if e[0] == "start"]
        ends = [e for e in events if e[0] == "end"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(len(ends), 1)
        pcm, seconds = ends[0][1]
        self.assertIsNotNone(pcm)
        # pre-roll (up to 4 frames) + 4 voiced + 3 quiet frames
        self.assertEqual(len(pcm) % voice.FRAME_BYTES, 0)
        self.assertGreaterEqual(seconds, 0.8)
        self.assertFalse(seg.speaking)

    def test_single_loud_frame_does_not_trigger(self):
        seg = self.make()
        events = []
        for frame in split_frames(tone(10, 4) + tone(2000, 1) + tone(10, 4)):
            events += seg.feed(frame)
        self.assertEqual(events, [])

    def test_too_short_speech_ends_without_audio(self):
        seg = self.make(min_s=0.5)
        events = []
        for frame in split_frames(tone(10, 4) + tone(2000, 2) + tone(10, 3)):
            events += seg.feed(frame)
        self.assertEqual([e[0] for e in events], ["start", "end"])
        pcm, _seconds = events[1][1]
        self.assertIsNone(pcm)

    def test_mute_reset_drops_in_flight_speech(self):
        seg = self.make()
        for frame in split_frames(tone(10, 4) + tone(2000, 3)):
            seg.feed(frame)
        self.assertTrue(seg.speaking)
        seg.reset_stream()
        self.assertFalse(seg.speaking)
        self.assertEqual(seg.active_frames, 0)
        # Silence after a reset must not emit an end event.
        events = []
        for frame in split_frames(tone(10, 3)):
            events += seg.feed(frame)
        self.assertEqual(events, [])

    def test_forced_hold_bypasses_calibration(self):
        # Fresh, NOT calibrated: the rising edge must start on the first feed.
        seg = self.make()
        self.assertFalse(seg.ready)
        seg.forced = True
        self.assertEqual(seg.feed(tone(0, 1)), [("start", None)])
        self.assertTrue(seg.speaking)
        self.assertTrue(seg._forced_speaking)

        # Held: every frame is collected regardless of energy.
        self.assertEqual(seg.feed(tone(0, 1)), [])
        self.assertEqual(seg.feed(tone(2000, 1)), [])

        # Falling edge (forced flipped False between feeds) emits everything.
        seg.forced = False
        events = seg.feed(tone(0, 1))
        self.assertEqual([e[0] for e in events], ["end"])
        pcm, seconds = events[0][1]
        self.assertEqual(pcm, tone(0, 2) + tone(2000, 1))
        self.assertEqual(seconds, 0.3)
        self.assertFalse(seg.speaking)

        # reset_stream clears the hold flags too.
        seg.forced = True
        self.assertEqual(seg.feed(tone(0, 1)), [("start", None)])
        seg.reset_stream()
        self.assertFalse(seg._forced_speaking)
        seg.forced = False
        self.assertEqual(seg.feed(tone(0, 1)), [])


class FakeVAD:
    """Scripted speech probabilities, one value per 32ms VAD chunk.

    When the script runs dry the chunk reads as silence (0.0). Every call
    gets exactly one 512-sample float32 frame, like the real Silero ONNX
    session.
    """

    def __init__(self, probs):
        self.probs = list(probs)
        self.calls = 0

    def prob(self, samples_f32):
        self.calls += 1
        self.last_len = len(samples_f32)
        if self.probs:
            return float(self.probs.pop(0))
        return 0.0


class SileroSegmenterTest(unittest.TestCase):
    FAST = dict(
        threshold=0.5,
        start_s=0.064,  # 2 consecutive voiced 32ms chunks
        silence_s=0.096,  # 3 consecutive quiet chunks
        max_s=5.0,
        min_s=0.05,  # 2 voiced chunks
        pre_s=0.1,  # 1 frame of pre-roll
    )

    def make(self, probs=(), **kw):
        opts = dict(self.FAST)
        opts.update(kw)
        vad = FakeVAD(probs)
        return voice.SileroSegmenter(vad=vad, **opts), vad

    def feed_all(self, seg, pcm):
        events = []
        for frame in split_frames(pcm):
            events += seg.feed(frame)
        return events

    def test_ready_property_and_chunk_shape(self):
        seg, vad = self.make()
        self.assertTrue(seg.ready)
        self.feed_all(seg, tone(0, 2))
        self.assertGreater(vad.calls, 0)
        self.assertEqual(vad.last_len, voice.SILERO_CHUNK)

    def test_sustained_speech_start_then_end_with_valid_pcm(self):
        probs = [0.0] * 9 + [0.9] * 15 + [0.0] * 9
        seg, _vad = self.make(probs)
        events = self.feed_all(seg, tone(0, 3) + tone(2000, 5) + tone(0, 3))
        self.assertEqual([e[0] for e in events], ["start", "end"])
        pcm, seconds = events[1][1]
        self.assertIsNotNone(pcm)
        self.assertEqual(len(pcm) % voice.FRAME_BYTES, 0)
        # pre-roll (the onset frame) + 5 voiced frames + one quiet tail frame
        self.assertEqual(pcm, tone(2000, 5) + tone(0, 1))
        self.assertEqual(seconds, 0.6)
        self.assertFalse(seg.speaking)

    def test_vad_end_sets_last_speech_ratio(self):
        probs = [0.0] * 9 + [0.9] * 15 + [0.0] * 9
        seg, _vad = self.make(probs)
        self.feed_all(seg, tone(0, 3) + tone(2000, 5) + tone(0, 3))
        ratio = seg.last_speech_ratio
        self.assertIsInstance(ratio, float)
        self.assertGreaterEqual(ratio, 0.0)
        self.assertLessEqual(ratio, 1.0)
        self.assertGreaterEqual(ratio, 0.5)  # the utterance was mostly voiced

    def test_single_blip_does_not_trigger(self):
        # One isolated voiced 32ms chunk never sustains start_s.
        seg, _vad = self.make([0.9] + [0.0] * 20)
        events = self.feed_all(seg, tone(0, 6))
        self.assertEqual(events, [])
        self.assertFalse(seg.speaking)

    def test_too_short_speech_ends_without_audio(self):
        # Two voiced chunks open the utterance; zero voiced chunks inside it.
        probs = [0.0] * 9 + [0.9] * 2 + [0.0] * 6
        seg, _vad = self.make(probs)
        events = self.feed_all(seg, tone(0, 3) + tone(2000, 2) + tone(0, 2))
        self.assertEqual([e[0] for e in events], ["start", "end"])
        pcm, _seconds = events[1][1]
        self.assertIsNone(pcm)

    def test_forced_rising_edge_starts_on_first_feed(self):
        # No calibration phase at all: start lands on the very first feed,
        # even though every VAD chunk reads as silence.
        seg, vad = self.make()
        seg.forced = True
        self.assertEqual(seg.feed(tone(0, 1)), [("start", None)])
        self.assertTrue(seg.speaking)
        self.assertTrue(seg._forced_speaking)
        self.assertEqual(vad.calls, 3)  # chunks still fed for state continuity

    def test_forced_falling_edge_emits_pcm_and_no_ratio(self):
        seg, _vad = self.make()
        seg.forced = True
        self.assertEqual(seg.feed(tone(0, 1)), [("start", None)])
        self.assertEqual(seg.feed(tone(0, 1)), [])
        self.assertEqual(seg.feed(tone(2000, 1)), [])
        seg.forced = False
        events = seg.feed(tone(0, 1))
        self.assertEqual([e[0] for e in events], ["end"])
        pcm, seconds = events[0][1]
        # Deterministic capture: everything held, silence or not.
        self.assertEqual(pcm, tone(0, 2) + tone(2000, 1))
        self.assertEqual(seconds, 0.3)
        self.assertIsNone(seg.last_speech_ratio)

    def test_forced_hold_shorter_than_min_s_ends_without_audio(self):
        seg, _vad = self.make(min_s=0.25)
        seg.forced = True
        self.assertEqual(seg.feed(tone(0, 1)), [("start", None)])
        self.assertEqual(seg.feed(tone(0, 1)), [])
        seg.forced = False
        events = seg.feed(tone(0, 1))
        self.assertEqual([e[0] for e in events], ["end"])
        pcm, seconds = events[0][1]
        self.assertEqual(seconds, 0.2)
        self.assertIsNone(pcm)

    def test_reset_stream_drops_in_flight_speech(self):
        # Pre-reset feeds consume exactly 15 scripted values (9 idle, 6
        # voiced); the script is all-silence from the reset onwards.
        probs = [0.0] * 9 + [0.9] * 6 + [0.0] * 9
        seg, _vad = self.make(probs)
        self.feed_all(seg, tone(0, 3) + tone(2000, 2))
        self.assertTrue(seg.speaking)
        seg.reset_stream()
        self.assertFalse(seg.speaking)
        self.assertFalse(seg._forced_speaking)
        # Silence after a reset must not emit an end event.
        events = self.feed_all(seg, tone(0, 5))
        self.assertEqual(events, [])


class PlausibleTranscriptTest(unittest.TestCase):
    def test_empty_and_punctuation_only_rejected(self):
        self.assertFalse(voice.plausible_transcript(""))
        self.assertFalse(voice.plausible_transcript("..."))
        self.assertFalse(voice.plausible_transcript("   "))

    def test_hallucination_set_rejected(self):
        self.assertFalse(voice.plausible_transcript("Thank you."))
        self.assertFalse(voice.plausible_transcript("you"))
        self.assertFalse(voice.plausible_transcript("Bye."))
        self.assertFalse(voice.plausible_transcript("Okay."))
        self.assertFalse(voice.plausible_transcript("Silence."))

    def test_amara_subtitles_rejected(self):
        self.assertFalse(
            voice.plausible_transcript("Subtitles by the Amara.org community")
        )
        # startswith("subtitles by") and contains("amara org") both fire.
        self.assertFalse(voice.plausible_transcript("subtitles by martin"))
        self.assertFalse(voice.plausible_transcript("please visit amara.org!"))

    def test_env_blocklist_rejects_normalized_match(self):
        with mock.patch.dict(os.environ, {"TSURO_VOICE_BLOCKLIST": "shut the door"}):
            self.assertFalse(voice.plausible_transcript("Shut the door."))
            self.assertFalse(voice.plausible_transcript("SHUT  THE DOOR"))
            # Other phrases still pass while the blocklist is active.
            self.assertTrue(voice.plausible_transcript("open the browser"))

    def test_low_speech_ratio_rejected(self):
        self.assertFalse(
            voice.plausible_transcript("open the browser", speech_ratio=0.05)
        )
        self.assertTrue(
            voice.plausible_transcript("open the browser", speech_ratio=0.9)
        )

    def test_high_no_speech_rejected(self):
        self.assertFalse(
            voice.plausible_transcript("open the browser", no_speech=0.9)
        )
        self.assertTrue(voice.plausible_transcript("open the browser", no_speech=0.05))

    def test_low_logprob_rejected_unless_ratio_strong(self):
        self.assertFalse(
            voice.plausible_transcript(
                "open the browser", speech_ratio=0.1, avg_logprob=-2.0
            )
        )
        self.assertFalse(
            voice.plausible_transcript("open the browser", avg_logprob=-2.0)
        )
        # A strong ratio rescues a shaky logprob.
        self.assertTrue(
            voice.plausible_transcript(
                "open the browser", speech_ratio=0.5, avg_logprob=-2.0
            )
        )

    def test_good_stats_accepted(self):
        self.assertTrue(
            voice.plausible_transcript(
                "open the browser", no_speech=0.05, avg_logprob=-0.3
            )
        )
        self.assertTrue(voice.plausible_transcript("open the browser"))

    def test_stop_words_are_never_filtered(self):
        self.assertTrue(voice.plausible_transcript("stop"))
        self.assertTrue(voice.plausible_transcript("Cancel."))


class TranscribeWrapperTest(unittest.TestCase):
    def test_transcribe_returns_text_only_without_touching_the_model(self):
        # Sub-half-second audio returns before the whisper model is loaded.
        with mock.patch.object(voice, "get_model") as get_model:
            self.assertEqual(voice.transcribe(b"\x00\x00" * 100), "")
        get_model.assert_not_called()


class VoiceSessionTest(unittest.TestCase):
    def run_session(self, transcribe_fn, stop_on, timeout=5.0):
        """Drive a VoiceSession over a fake capture command; collect events."""
        # A fake capture command that emits one complete spoken phrase.
        pcm = tone(10, 4) + tone(10, 2) + tone(2000, 4) + tone(10, 3)
        payload = array.array("h")
        payload.frombytes(pcm)
        script = (
            "import array, sys; "
            f"sys.stdout.buffer.write(array.array('h', {list(payload)}).tobytes()); "
            "sys.stdout.buffer.flush()"
        )
        cmd = [sys.executable, "-c", script]
        heard = {}

        def fake_transcribe(raw):
            heard["pcm"] = raw
            return transcribe_fn(raw)

        with mock.patch.object(voice, "_capture_cmd", return_value=cmd):
            session = voice.VoiceSession(
                # Inject the energy segmenter: deterministic, no Silero model.
                segmenter=voice.Segmenter(
                    calibration_frames=4, silence_s=0.3, max_s=5.0
                ),
                transcribe_fn=fake_transcribe,
            )
            self.assertEqual(session.vad, "injected")
            session.start()
            events = []
            try:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    try:
                        event = session.events.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    events.append(event)
                    if event[0] in stop_on:
                        break
            finally:
                session.stop()
                session.join(timeout=2)
        return events, heard

    def test_capture_to_transcript_events(self):
        events, heard = self.run_session(
            lambda raw: "open the browser", stop_on=("transcript",)
        )
        kinds = [e[0] for e in events]
        self.assertIn("speech_start", kinds)
        self.assertIn("transcribing", kinds)
        self.assertIn("transcript", kinds)
        transcript = [e for e in events if e[0] == "transcript"][0][1]
        self.assertEqual(transcript[0], "open the browser")
        self.assertIsNotNone(heard.get("pcm"))

    def test_hallucinated_dict_becomes_noise_not_transcript(self):
        def fake(raw):
            return {"text": "thank you.", "no_speech": 0.9, "avg_logprob": -1.5}

        events, _heard = self.run_session(fake, stop_on=("noise",))
        kinds = [e[0] for e in events]
        self.assertIn("noise", kinds)
        self.assertNotIn("transcript", kinds)
        noise = [e for e in events if e[0] == "noise"][0][1]
        self.assertEqual(noise[0], "thank you.")

    def test_good_dict_becomes_transcript(self):
        def fake(raw):
            return {"text": "open the browser", "no_speech": 0.05, "avg_logprob": -0.3}

        events, _heard = self.run_session(fake, stop_on=("transcript",))
        kinds = [e[0] for e in events]
        self.assertIn("transcript", kinds)
        transcript = [e for e in events if e[0] == "transcript"][0][1]
        self.assertEqual(transcript[0], "open the browser")

    def test_hold_toggles_segmenter_forced_flag(self):
        seg = voice.Segmenter(calibration_frames=4)
        session = voice.VoiceSession(segmenter=seg, transcribe_fn=lambda raw: "")
        session.hold(True)
        self.assertTrue(seg.forced)
        session.hold(False)
        self.assertFalse(seg.forced)


class RunTaskCancelTest(unittest.TestCase):
    def test_cancel_mid_tool_batch_patches_dangling_calls(self):
        cancel = threading.Event()

        class FakeClient:
            last_latency = 0.01

            def chat(self, messages, tools):
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "bash", "arguments": '{"command":"one"}'},
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {"name": "bash", "arguments": '{"command":"two"}'},
                        },
                    ],
                }

        def fake_dispatch(name, args):
            cancel.set()
            return {"ok": True, "data": {"exit_code": 0, "stdout": "one"}}

        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}]
        logs = []
        notes = []
        with mock.patch.object(agent_main.tools, "dispatch", side_effect=fake_dispatch) as dispatch:
            result = agent_main.run_task(
                FakeClient(),
                messages,
                [],
                logs.append,
                lambda kind, text: notes.append((kind, text)),
                cancel=cancel,
            )
        self.assertIsNone(result)
        self.assertEqual(dispatch.call_count, 1)  # second call never ran
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "tool", "tool"])
        self.assertEqual(messages[-1]["tool_call_id"], "call_2")
        self.assertIn("user_abort", messages[-1]["content"])
        self.assertEqual(logs[-1]["event"], "done")
        self.assertTrue(logs[-1].get("interrupted"))
        self.assertIn(("note", "[interrupted]"), notes)


class ControlKeyTest(unittest.TestCase):
    def test_alt_v_and_f9_split_across_reads(self):
        hit, buf = agent_tui._scan_control_keys(b"", b"\x1b")
        self.assertFalse(hit)
        self.assertEqual(buf, b"\x1b")
        hit, buf = agent_tui._scan_control_keys(buf, b"v")
        self.assertTrue(hit)
        self.assertEqual(buf, b"")

        pending = b""
        for chunk in (b"\x1b[", b"20"):
            hit, pending = agent_tui._scan_control_keys(pending, chunk)
            self.assertFalse(hit)
        hit, pending = agent_tui._scan_control_keys(pending, b"~")
        self.assertTrue(hit)
        self.assertEqual(pending, b"")
        hit, pending = agent_tui._scan_control_keys(b"", b"hello")
        self.assertFalse(hit)
        self.assertEqual(pending, b"")


class HoldSignalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="tsuro-hold-test-")
        self._tmp = tmp
        self._patch = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp})
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(self._rm_tmp)

    def _rm_tmp(self):
        import shutil

        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_missing_file_returns_none(self):
        self.assertIsNone(voice.consume_hold())

    def test_round_trip_start_then_stop_exactly_once(self):
        self.assertIsNone(voice.consume_hold())  # still missing
        voice.hold_signal("start")
        self.assertEqual(voice.consume_hold(), "start")
        self.assertIsNone(voice.consume_hold())  # same rewrite: only once
        voice.hold_signal("stop")
        self.assertEqual(voice.consume_hold(), "stop")
        self.assertIsNone(voice.consume_hold())

    def test_unknown_content_ignored(self):
        voice.hold_signal("blarg")
        self.assertIsNone(voice.consume_hold())


class FakeSession:
    def __init__(self):
        self.events = queue.Queue()
        self.started = False
        self.stopped = False
        self.muted = False
        self.hearing = False
        self.hearing_seconds = 0.0
        self.transcribing = 0
        self.hold_calls = []

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def hold(self, on):
        self.hold_calls.append(on)


class VoiceModeTuiTest(unittest.TestCase):
    def test_noise_never_cancels_transcript_barges_in_then_exits(self):
        session = FakeSession()
        calls = []
        started = threading.Event()
        noise_seen = threading.Event()
        noise_read = threading.Event()
        noise_ack = threading.Event()  # set when the loop prints the ignored-noise note
        noise_state = {}
        second_started = threading.Event()
        finishing = threading.Event()   # loop is in finally, waiting for the task
        release_second = threading.Event()
        exit_cancel_state = {}
        lock = threading.Lock()

        def run_prompt(text, cancel=None):
            with lock:
                calls.append(text)
            if text == "first task":
                started.set()
                noise_seen.wait(timeout=5)
                # speech_start AND the noise event have been chewed and the
                # measurement taken before the barge-in transcript is sent.
                noise_state["cancelled_by_noise"] = cancel.is_set()
                noise_read.set()
                cancel.wait(timeout=5)
                return
            if text == "second task":
                second_started.set()
                exit_cancel_state["cancel"] = cancel
                # Waiting for the voice loop to exit; exiting must not cancel.
                release_second.wait(timeout=5)
                return

        hold_seq = iter(["start", "stop"])

        def fake_consume_hold():
            return next(hold_seq, None)

        real_say = agent_tui.say

        def ack_say(kind, text):
            if "ignored" in text:
                noise_ack.set()
            if "finishing task" in text:
                finishing.set()
            return real_say(kind, text)

        def produce():
            session.events.put(("transcript", ("first task", 0.5)))
            started.wait(timeout=5)
            # Barge-in attempt via ambience: speech_start + a noise event.
            session.events.put(("speech_start", None))
            session.events.put(("noise", ("blah", 0.5)))
            noise_ack.wait(timeout=5)   # the loop has really consumed the noise
            noise_seen.set()           # task takes its measurement now…
            noise_read.wait(timeout=5)  # …and only then may we barge in.
            session.events.put(("transcript", ("second task", 1.0)))
            second_started.wait(timeout=5)
            session.events.put(("transcript", ("voice off", 0.5)))
            # Loop is now waiting in finally for the running task; it must
            # not have set the task's cancel event.
            finishing.wait(timeout=5)
            exit_cancel_state["cancelled"] = exit_cancel_state["cancel"].is_set()
            release_second.set()

        with mock.patch.object(agent_tui.voice, "VoiceSession", return_value=session), \
             mock.patch.object(agent_tui.voice, "consume_trigger", return_value=False), \
             mock.patch.object(agent_tui.voice, "consume_hold", side_effect=fake_consume_hold), \
             mock.patch.object(agent_tui, "_enter_cbreak", return_value=(None, None)), \
             mock.patch.object(agent_tui, "say", side_effect=ack_say):
            producer = threading.Thread(target=produce, daemon=True)
            producer.start()
            buf = io.StringIO()
            with redirect_stdout(buf):
                agent_tui.voice_mode(run_prompt)
            producer.join(timeout=5)

        self.assertEqual(calls, ["first task", "second task"])
        self.assertFalse(noise_state["cancelled_by_noise"])
        self.assertTrue(second_started.is_set())
        self.assertTrue(finishing.is_set())
        self.assertFalse(exit_cancel_state["cancelled"])
        self.assertTrue(session.started)
        self.assertTrue(session.stopped)
        # The hold file delivered start then stop; session.hold saw both.
        self.assertEqual(session.hold_calls, [True, False])
        out = buf.getvalue()
        self.assertIn("(ignored: 'blah')", out)
        self.assertIn("you: second task", out)
        self.assertIn("voice off", out)

    def test_bridge_close_declines_active_and_future_prompts(self):
        bridge = agent_tui._ConfirmBridge()
        results = []

        def ask():
            results.append(bridge.confirm("see", {"action": "drag"}))

        first = threading.Thread(target=ask, daemon=True)
        first.start()
        deadline = time.time() + 2
        while bridge.requests.empty() and time.time() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(bridge.poll())  # first request is now active
        second = threading.Thread(target=ask, daemon=True)
        second.start()
        while bridge.requests.empty() and time.time() < deadline:
            time.sleep(0.01)
        bridge.close()
        first.join(timeout=2)
        second.join(timeout=2)
        self.assertEqual(results, [False, False])
        self.assertFalse(bridge.confirm("see", {"action": "drag"}))

    def test_exit_phrase_runs_nothing(self):
        session = FakeSession()
        session.events.put(("transcript", ("voice off.", 0.4)))
        calls = []
        with mock.patch.object(agent_tui.voice, "VoiceSession", return_value=session), \
             mock.patch.object(agent_tui.voice, "consume_trigger", return_value=False), \
             mock.patch.object(agent_tui.voice, "consume_hold", return_value=None), \
             mock.patch.object(agent_tui, "_enter_cbreak", return_value=(None, None)):
            buf = io.StringIO()
            with redirect_stdout(buf):
                agent_tui.voice_mode(lambda *a, **k: calls.append(a))
        self.assertEqual(calls, [])
        self.assertTrue(session.stopped)


if __name__ == "__main__":
    unittest.main()
