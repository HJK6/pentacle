"""POST /transcribe adapter route (spec § Shared contract item 1 / C4).

The route reads raw audio, requires prompt_profile=fleet, calls the SAME model
instance as live capture with the fleet initial_prompt override at beam=1, applies
the correction map, and returns {text, language, duration_s, model, compute,
segments, vocabulary_version}. A stubbed model stands in for MLX so the route is
tested without weights; the C4 test proves the route serializes on the model's own
lock against a concurrent live-path inference (no second model, no bypass).
"""

import json
import os
import tempfile
import threading
import time
import unittest
import unittest.mock as mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import mic_server


class FakeSegment:
    def __init__(self, start, end, text):
        self.start, self.end, self.text = start, end, text


class FakeWhisperModel:
    """Mimics AppleWhisperModel: transcribe acquires a shared RLock during work."""

    def __init__(self, text="hello Thirdhost", hold_s=0.0, raise_exc=None):
        self.lock = threading.RLock()
        self.calls = []
        self.hold_intervals = []
        self.text = text
        self.hold_s = hold_s
        self.raise_exc = raise_exc

    def transcribe(self, audio, *, beam_size=1, language="en", vad_filter=False,
                   condition_on_previous_text=False, hotwords=None, initial_prompt=None):
        with self.lock:
            t0 = time.monotonic()
            if self.hold_s:
                time.sleep(self.hold_s)
            self.calls.append({
                "audio": audio, "beam_size": beam_size, "language": language,
                "vad_filter": vad_filter, "initial_prompt": initial_prompt,
            })
            t1 = time.monotonic()
            self.hold_intervals.append((t0, t1))
            if self.raise_exc:
                raise self.raise_exc
        info = SimpleNamespace(language="en", duration=1.5)
        return iter([FakeSegment(0.0, 1.5, self.text)]), info


class ScriptedWhisperModel(FakeWhisperModel):
    """Returns `prompted` for the prompted call and `rescore` for the clipped one."""

    def __init__(self, refuse_clip=False):
        super().__init__()
        self.prompted, self.rescore, self.refuse_clip = [], [], refuse_clip

    def transcribe(self, audio, *, beam_size=1, language="en", vad_filter=False,
                   condition_on_previous_text=False, hotwords=None, initial_prompt=None,
                   clip_timestamps=None):
        if clip_timestamps is not None and self.refuse_clip:
            raise ValueError("clip_timestamps unsupported")
        self.calls.append({
            "audio": audio, "beam_size": beam_size, "language": language,
            "vad_filter": vad_filter, "initial_prompt": initial_prompt,
            "clip_timestamps": clip_timestamps,
        })
        segments = self.rescore if clip_timestamps is not None else self.prompted
        return iter(segments), SimpleNamespace(language="en")


class SpeechSegmentDecisionTest(unittest.TestCase):
    def test_without_prompt_the_cutoff_applies_and_no_rescore_is_requested(self):
        rescore = mock.Mock(return_value=0.1)
        segments = [SimpleNamespace(text='a', no_speech_prob=0.78, seek=0),
                    SimpleNamespace(text='b', no_speech_prob=0.03, seek=0)]
        for prompt in (None, ''):
            with self.subTest(prompt=prompt):
                decision = mic_server.speech_segments(segments, prompt, rescore)
                self.assertEqual([s.text for s in decision.kept], ['b'])
        rescore.assert_not_called()

    def test_segments_without_seek_keep_the_cutoff(self):
        rescore = mock.Mock(return_value=0.1)
        decision = mic_server.speech_segments(
            [SimpleNamespace(text='a', no_speech_prob=0.78)], 'prompt', rescore)
        self.assertEqual(decision.kept, [])
        rescore.assert_not_called()


class TranscribeRouteTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        vf = os.path.join(self.dir, "vocab.txt")
        cf = os.path.join(self.dir, "corr.json")
        with open(vf, "w", encoding="utf-8") as h:
            h.write("Zephyr, Samplehost, Thirdhost")
        with open(cf, "w", encoding="utf-8") as h:
            h.write(json.dumps({"toth": "Thirdhost"}))
        self.env = mock.patch.dict(os.environ, {
            "MIC_VOCABULARY_FILE": vf,
            "MIC_NAME_CORRECTIONS": cf,
            "MIC_WHISPER_MODEL": "large-v3",
            "MIC_WHISPER_COMPUTE_TYPE": "float16",
        }, clear=False)
        self.env.start()
        mock.patch.object(mic_server, "audio_duration_s", return_value=1.5).start()
        self.speech_probe = mic_server.audio_has_speech
        self.speech_mock = mock.patch.object(mic_server, "audio_has_speech", return_value=True).start()

        self.model = FakeWhisperModel()
        mic_server.always_on_listener = SimpleNamespace(whisper_model=self.model, running=True)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), mic_server.MicHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        mic_server.always_on_listener = None
        mock.patch.stopall()

    def post_audio(self, path, data=b"AUDIODATA", content_type="audio/mp4"):
        req = urllib.request.Request(
            self.base + path, data=data, method="POST",
            headers={"Content-Type": content_type},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode()
            return e.code, (json.loads(body) if body else {})

    def test_status_carries_the_configured_microphone_name(self):
        # Existing HTTP status transports the same value recognition consumes.
        with mock.patch.object(mic_server, "ASSISTANT_NAME", "Aster"):
            with urllib.request.urlopen(self.base + "/status", timeout=5) as response:
                status = json.loads(response.read().decode())
        self.assertEqual(status["assistant_name"], "Aster")

    def test_missing_fleet_vocabulary_fails_before_model(self):
        os.unlink(os.environ['MIC_VOCABULARY_FILE'])
        status, _ = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 503)
        self.assertEqual(self.model.calls, [])

    def test_duration_cap_rejects_before_inference(self):
        with mock.patch.object(mic_server, 'audio_duration_s', return_value=600.01, create=True):
            status, _ = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 413)
        self.assertEqual(self.model.calls, [])

    def test_happy_path_applies_fleet_prompt_and_corrections(self):
        self.model.text = "hello toth"  # correction map should fix -> Thirdhost
        status, body = self.post_audio("/transcribe?prompt_profile=fleet")
        self.assertEqual(status, 200)
        self.assertEqual(body["text"], "hello Thirdhost")
        self.assertEqual(body["model"], "large-v3")
        self.assertEqual(body["compute"], "float16")
        self.assertTrue(body["vocabulary_version"].startswith("fleet-"))
        self.assertEqual(len(body["segments"]), 1)
        # The fleet initial_prompt override and greedy beam=1 were passed through.
        call = self.model.calls[-1]
        self.assertEqual(call["beam_size"], 1)
        self.assertFalse(call["vad_filter"])
        self.assertEqual(call["initial_prompt"], "Zephyr, Samplehost, Thirdhost")

    def test_missing_profile_is_400(self):
        status, body = self.post_audio("/transcribe")
        self.assertEqual(status, 400)
        self.assertEqual(self.model.calls, [])

    def test_unknown_profile_is_400(self):
        status, _ = self.post_audio("/transcribe?prompt_profile=other")
        self.assertEqual(status, 400)

    def test_unsupported_mime_is_400(self):
        status, _ = self.post_audio("/transcribe?prompt_profile=fleet", content_type="audio/ogg")
        self.assertEqual(status, 400)

    def test_empty_body_is_400(self):
        status, _ = self.post_audio("/transcribe?prompt_profile=fleet", data=b"")
        self.assertEqual(status, 400)

    def test_no_model_is_503(self):
        mic_server.always_on_listener = None
        status, _ = self.post_audio("/transcribe?prompt_profile=fleet")
        self.assertEqual(status, 503)

    def test_too_large_is_413(self):
        big = b"x" * (mic_server.MicHandler.TRANSCRIBE_MAX_BYTES + 1)
        status, _ = self.post_audio("/transcribe?prompt_profile=fleet", data=big)
        self.assertEqual(status, 413)
        self.assertEqual(self.model.calls, [])

    def test_decode_failure_is_400(self):
        self.model.raise_exc = RuntimeError("bad audio")
        status, _ = self.post_audio("/transcribe?prompt_profile=fleet")
        self.assertEqual(status, 400)

    def test_wav_mime_accepted(self):
        status, body = self.post_audio("/transcribe?prompt_profile=fleet", content_type="audio/wav")
        self.assertEqual(status, 200)

    def test_no_speech_segment_does_not_become_outgoing_text(self):
        # High decoder confidence can override Whisper's default silence skip.
        # The upload route must use the acoustic no-speech evidence, not words.
        segment = SimpleNamespace(start=0, end=3, text="Thank you for watching!",
                                  no_speech_prob=0.98, avg_logprob=-0.1)
        with mock.patch.object(self.model, 'transcribe', return_value=(
                iter([segment]), SimpleNamespace(language='en'))):
            status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertEqual(body['text'], '')
        self.assertEqual(body['segments'], [])

    def test_short_speech_including_reported_phrase_is_preserved(self):
        for words in ('Yes.', 'Thank you for watching!'):
            with self.subTest(words=words):
                segment = SimpleNamespace(start=0, end=0.2, text=words,
                                          no_speech_prob=0.02, avg_logprob=-0.1)
                with mock.patch.object(self.model, 'transcribe', return_value=(
                        iter([segment]), SimpleNamespace(language='en'))):
                    status, body = self.post_audio('/transcribe?prompt_profile=fleet')
                self.assertEqual(status, 200)
                self.assertEqual(body['text'], words)

    def test_encoded_silence_is_suppressed_before_asr(self):
        import io
        import wave
        data = io.BytesIO()
        with wave.open(data, 'wb') as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes(bytes(16000 * 2))
        self.speech_mock.side_effect = self.speech_probe
        status, body = self.post_audio('/transcribe?prompt_profile=fleet',
                                       data.getvalue(), 'audio/wav')
        self.assertEqual(status, 200)
        self.assertEqual(body['text'], '')
        self.assertEqual(self.model.calls, [])

    def test_room_noise_cannot_send_even_when_whisper_would_accept_it(self):
        import io
        import wave
        import numpy as np

        data = io.BytesIO()
        samples = np.random.default_rng(55).normal(0, .002, 48000)
        with wave.open(data, 'wb') as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes((samples * 32768).astype('<i2').tobytes())

        self.speech_mock.side_effect = self.speech_probe
        segment = SimpleNamespace(start=0, end=29.98, text='Unrelated words',
                                  no_speech_prob=0.0, avg_logprob=-0.54, seek=0)
        with mock.patch.object(mic_server, 'upload_speech_detected', return_value=False) as vad, \
                mock.patch.object(self.model, 'transcribe', return_value=(
                    iter([segment]), SimpleNamespace(language='en'))) as decode:
            status, body = self.post_audio('/transcribe?prompt_profile=fleet',
                                           data.getvalue(), 'audio/wav')
        self.assertEqual(status, 200)
        self.assertEqual(body['text'], '')
        self.assertEqual(body['segments'], [])
        vad.assert_called_once()
        decode.assert_not_called()

    def test_quiet_encoded_signal_is_not_rejected_by_energy_floor(self):
        import io
        import math
        import struct
        import wave
        data = io.BytesIO()
        with wave.open(data, 'wb') as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            # -80 dBFS amplitude, 200 ms: proves only the signal floor, not ASR.
            out.writeframes(b''.join(struct.pack('<h', round(3 * math.sin(i / 8)))
                                    for i in range(3200)))
        self.speech_mock.side_effect = self.speech_probe
        self.model.text = 'Yes.'
        with mock.patch.object(mic_server, 'upload_speech_detected', return_value=True) as vad:
            status, body = self.post_audio('/transcribe?prompt_profile=fleet',
                                           data.getvalue(), 'audio/wav')
        self.assertAlmostEqual(max(abs(vad.call_args.args[0])), 0.5)
        self.assertEqual(status, 200)
        self.assertEqual(body['text'], 'Yes.')
        self.assertEqual(len(self.model.calls), 1)

    def test_no_speech_cutoff_keeps_boundary_and_filters_only_silent_segments(self):
        segments = [SimpleNamespace(start=0, end=0.2, text='Yes.', no_speech_prob=0.6),
                    SimpleNamespace(start=0.2, end=1, text=' phantom', no_speech_prob=0.61)]
        with mock.patch.object(self.model, 'transcribe', return_value=(
                iter(segments), SimpleNamespace(language='en'))):
            status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertEqual(body['text'], 'Yes.')
        self.assertEqual(len(body['segments']), 1)

    def test_C4_route_serializes_with_live_path_on_the_shared_lock(self):
        """The upload route and a concurrent live-path inference never overlap:
        both acquire the SAME model lock, so their hold intervals are disjoint."""
        self.model.hold_s = 0.15

        route_done = threading.Event()

        def run_route():
            self.post_audio("/transcribe?prompt_profile=fleet")
            route_done.set()

        t = threading.Thread(target=run_route)
        t.start()
        # Give the route a moment to enter the request, then fire a live-path call
        # on this thread directly against the same model.
        time.sleep(0.03)
        segs, _ = self.model.transcribe(b"live", beam_size=1, language="en", vad_filter=False)
        list(segs)
        t.join(timeout=5)
        self.assertTrue(route_done.is_set())

        self.assertEqual(len(self.model.hold_intervals), 2)
        (a0, a1), (b0, b1) = sorted(self.model.hold_intervals)
        # Disjoint: the earlier interval ends before the later one begins.
        self.assertLessEqual(a1, b0 + 1e-6, "route and live-path inference overlapped")

    # First-window rescore (voice_send_drops_start). With conditioning off the
    # fleet prompt reaches only the first 30 s window and can inflate that
    # window's no_speech_prob; a flagged first window is judged prompt-free.

    def seg(self, start, end, text, nsp, seek, alp=-0.2):
        return SimpleNamespace(start=start, end=end, text=text, no_speech_prob=nsp,
                               avg_logprob=alp, seek=seek)

    def scripted(self, prompted, rescore, model=None):
        """Route model answering the prompted call and the prompt-free rescore."""
        model = model or ScriptedWhisperModel()
        model.prompted, model.rescore = prompted, rescore
        mic_server.always_on_listener = SimpleNamespace(whisper_model=model, running=True)
        return model

    def truncated_take(self, first_nsp=0.78):
        return [self.seg(0.0, 6.0, 'One two three', first_nsp, 0),
                self.seg(6.0, 13.0, ' four five six', first_nsp, 0),
                self.seg(13.0, 20.0, ' seven eight', first_nsp, 0),
                self.seg(20.0, 27.0, ' nine ten', 0.03, 2000),
                self.seg(27.0, 34.0, ' eleven', 0.03, 2000)]

    def test_flagged_first_window_is_rescued_by_prompt_free_score(self):
        model = self.scripted(self.truncated_take(), [self.seg(0.0, 20.0, 'x', 0.1, 0)])
        status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertEqual(body['text'], 'One two three four five six seven eight nine ten eleven')
        self.assertEqual(body['segments'][0]['start'], 0.0)
        self.assertEqual(len(model.calls), 2)
        rescore = model.calls[1]
        self.assertIsNone(rescore['initial_prompt'])
        self.assertEqual(rescore['clip_timestamps'], mic_server.FIRST_WINDOW_CLIP)
        self.assertEqual((rescore['beam_size'], rescore['language'], rescore['vad_filter']),
                         (1, 'en', False))
        self.assertEqual(rescore['audio'], model.calls[0]['audio'])

    def test_flagged_first_window_still_dropped_when_prompt_free_score_is_high(self):
        model = self.scripted(self.truncated_take(), [self.seg(0.0, 20.0, 'x', 0.87, 0)])
        status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertEqual(body['text'], 'nine ten eleven')
        self.assertEqual(len(model.calls), 2)

    def test_rescore_without_first_window_segment_counts_as_no_speech(self):
        for rescore in ([], [self.seg(30.0, 31.0, 'x', 0.0, 3000)]):
            with self.subTest(rescore=len(rescore)):
                self.scripted(self.truncated_take(), rescore)
                status, body = self.post_audio('/transcribe?prompt_profile=fleet')
                self.assertEqual(status, 200)
                self.assertEqual(body['text'], 'nine ten eleven')

    def test_unflagged_first_window_makes_exactly_one_transcription(self):
        take = self.truncated_take(first_nsp=0.2)
        model = self.scripted(take, [])
        status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertEqual(body['text'], 'One two three four five six seven eight nine ten eleven')
        self.assertEqual(len(model.calls), 1)

    def test_later_window_above_cutoff_is_dropped_without_rescore(self):
        take = self.truncated_take(first_nsp=0.2) + [self.seg(81.0, 111.0, ' phantom', 0.87, 8100)]
        model = self.scripted(take, [])
        status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertNotIn('phantom', body['text'])
        self.assertEqual(len(model.calls), 1)

    def test_rescore_runs_at_most_once_per_request(self):
        take = self.truncated_take() + [self.seg(81.0, 111.0, ' phantom', 0.87, 8100)]
        model = self.scripted(take, [self.seg(0.0, 20.0, 'x', 0.1, 0)])
        status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertEqual(len(model.calls), 2)
        self.assertNotIn('phantom', body['text'])

    def test_model_without_lock_attribute_still_rescores(self):
        model = ScriptedWhisperModel()
        del model.lock
        self.scripted(self.truncated_take(), [self.seg(0.0, 20.0, 'x', 0.1, 0)], model)
        status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertTrue(body['text'].startswith('One two three'))

    def test_model_refusing_the_clip_option_keeps_the_old_rule(self):
        take = self.truncated_take()
        legacy = mock.Mock(spec=['transcribe'])
        legacy.transcribe.side_effect = lambda audio, *, beam_size=1, language='en', \
            vad_filter=False, initial_prompt=None: (iter(take), SimpleNamespace(language='en'))
        refusing = ScriptedWhisperModel(refuse_clip=True)
        for model in (legacy, refusing):
            with self.subTest(model=type(model).__name__):
                if model is refusing:
                    self.scripted(take, [], model)
                else:
                    mic_server.always_on_listener = SimpleNamespace(whisper_model=model, running=True)
                status, body = self.post_audio('/transcribe?prompt_profile=fleet')
                self.assertEqual(status, 200)
                self.assertEqual(body['text'], 'nine ten eleven')

    def test_dropped_segments_are_logged_once_without_transcript_text(self):
        self.scripted(self.truncated_take(), [self.seg(0.0, 20.0, 'x', 0.87, 0)])
        with mock.patch.object(mic_server, 'log') as log, \
                mock.patch.object(mic_server, 'audio_duration_s', return_value=34.4):
            status, _ = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual(status, 200)
        self.assertEqual(log.call_count, 1)
        line = log.call_args.args[0]
        self.assertIn('dropped 3 segment(s)', line)
        self.assertIn('20.0s of 34.4s audio', line)
        self.assertIn('0.87', line)
        for word in ('One', 'four', 'seven', 'nine', 'eleven'):
            self.assertNotIn(word, line)

    def test_logged_dropped_seconds_never_exceed_the_audio(self):
        self.scripted([self.seg(0.0, 30.0, 'phantom words', 0.8, 0)],
                      [self.seg(0.0, 30.0, 'x', 0.8, 0)])
        with mock.patch.object(mic_server, 'log') as log:
            status, body = self.post_audio('/transcribe?prompt_profile=fleet')
        self.assertEqual((status, body['text']), (200, ''))
        self.assertIn('1.5s of 1.5s audio', log.call_args.args[0])

    def test_nothing_dropped_logs_nothing(self):
        self.scripted(self.truncated_take(), [self.seg(0.0, 20.0, 'x', 0.1, 0)])
        with mock.patch.object(mic_server, 'log') as log:
            self.post_audio('/transcribe?prompt_profile=fleet')
        log.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class AudioDurationProbeTest(unittest.TestCase):
    def test_real_wav_duration_including_silence(self):
        import wave
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'silent.wav'
            with wave.open(str(path), 'wb') as out:
                out.setnchannels(1)
                out.setsampwidth(1)
                out.setframerate(8000)
                out.writeframes(b'\x80' * 8000 * 601)
            self.assertAlmostEqual(mic_server.audio_duration_s(str(path)), 601, places=2)


class UploadDetectorTest(unittest.TestCase):
    def test_real_detector_rejects_background_noise_and_short_clicks(self):
        # The portable suite omits the model. Run this with mic-server requirements.
        import importlib.util
        if importlib.util.find_spec("silero_vad") is None:
            self.skipTest("requires silero-vad")
        import numpy as np

        t = np.arange(48000) / 16000
        room = np.random.default_rng(55).normal(0, .002, t.size)
        fan = room + .007 * np.sin(2 * np.pi * 120 * t)
        breath = room * (.12 + 6 * np.sin(np.pi * t / 1.2) ** 6)
        click = np.zeros(160)
        click[80] = .5
        for name, audio in (("room", room), ("fan", fan), ("breath", breath),
                            ("click", click), ("long tail", np.r_[click, np.zeros(35 * 16000)])):
            with self.subTest(name=name):
                pcm = (audio * (.5 / abs(audio).max())).astype('f4')
                self.assertFalse(mic_server.upload_speech_detected(pcm))
