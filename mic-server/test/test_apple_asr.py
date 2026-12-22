import sys
from types import SimpleNamespace

import pytest


def test_apple_backend_rejects_changed_model_or_compute():
    from apple_asr import AppleWhisperModel
    for options in [('small.en', 'metal', 'float16'), ('large-v3', 'cpu', 'int8')]:
        with pytest.raises(ValueError, match='large-v3/metal/float16'):
            AppleWhisperModel(*options)


def test_apple_backend_warms_once_and_keeps_hints_explicit(monkeypatch):
    calls = []
    core = SimpleNamespace(clear_cache=lambda: None)
    monkeypatch.setitem(sys.modules, 'mlx', SimpleNamespace(core=core))
    fake = SimpleNamespace(transcribe=lambda audio, **kw: calls.append((audio, kw)) or
        dict(text='Recognized words.', language='en', segments=[dict(text='Recognized words.')]))
    monkeypatch.setitem(sys.modules, 'mlx_whisper', fake)
    from apple_asr import AppleWhisperModel
    model = AppleWhisperModel('large-v3', 'metal', 'float16')
    assert len(calls) == 1
    assert 'initial_prompt' not in calls[0][1]
    segments, info = model.transcribe('wake.wav', beam_size=1, language='en',
        vad_filter=False, condition_on_previous_text=False, hotwords='Hey Zephyr')
    assert [segment.text for segment in segments] == ['Recognized words.']
    assert info.language == 'en'
    assert calls[-1][1]['initial_prompt'] == 'Hey Zephyr'
    model.transcribe('message.wav', beam_size=1, language='en',
        vad_filter=False, condition_on_previous_text=False)
    assert 'initial_prompt' not in calls[-1][1]
    assert all(call[1]['path_or_hf_repo'] == 'mlx-community/whisper-large-v3-mlx' for call in calls)
    with pytest.raises(ValueError, match='beam_size=1'):
        model.transcribe('upload.wav', beam_size=5)
    assert 'clip_timestamps' not in calls[-1][1]
    model.transcribe('upload.wav', beam_size=1, language='en', vad_filter=False,
        clip_timestamps='0,30')
    assert calls[-1][1]['clip_timestamps'] == '0,30'
    assert 'initial_prompt' not in calls[-1][1]
    for clip in ('0,60', '30,60', '0'):
        with pytest.raises(ValueError, match='first window'):
            model.transcribe('upload.wav', clip_timestamps=clip)


def test_apple_releases_unused_buffers_before_unlock_even_on_error(monkeypatch):
    import apple_asr

    events = []

    class Lock:
        def __enter__(self):
            events.append('lock')

        def __exit__(self, *exc):
            events.append('unlock')

    def decode(audio, **options):
        events.append('decode')
        if isinstance(audio, str) and audio == 'bad.wav':
            raise ValueError('invalid audio')
        return dict(segments=[dict(text='OK')], language='en')

    monkeypatch.setattr(apple_asr, 'threading', SimpleNamespace(RLock=Lock))
    monkeypatch.setitem(sys.modules, 'mlx_whisper', SimpleNamespace(transcribe=decode))
    core = SimpleNamespace(clear_cache=lambda: events.append('clear'))
    monkeypatch.setitem(sys.modules, 'mlx', SimpleNamespace(core=core))

    model = apple_asr.AppleWhisperModel('large-v3', 'metal', 'float16')
    model.transcribe('upload.wav', initial_prompt='sample')
    with pytest.raises(ValueError, match='invalid audio'):
        model.transcribe('bad.wav')
    segments, info = model.transcribe('upload.wav', clip_timestamps='0,30')
    assert [s.text for s in segments] == ['OK'] and info.language == 'en'
    assert events == ['lock', 'decode', 'clear', 'unlock'] * 4


def test_listener_selects_one_apple_model_handle(monkeypatch):
    from .test_voice_capture_finish import listener_module
    monkeypatch.setenv('MIC_WHISPER_BACKEND', 'mlx')
    monkeypatch.setenv('MIC_WHISPER_MODEL', 'large-v3')
    monkeypatch.setenv('MIC_WHISPER_DEVICE', 'metal')
    monkeypatch.setenv('MIC_WHISPER_COMPUTE_TYPE', 'float16')
    module = listener_module(monkeypatch)
    calls = []
    monkeypatch.setitem(sys.modules, 'silero_vad', SimpleNamespace(load_silero_vad=lambda:lambda:None))
    monkeypatch.setitem(sys.modules, 'apple_asr', SimpleNamespace(AppleWhisperModel=lambda *args:calls.append(args) or object()))
    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=lambda *a,**k:pytest.fail('second ASR residency')))
    listener = module.AlwaysOnListener()
    listener.load_models()
    assert listener.whisper_model is not None
    assert calls == [('large-v3', 'metal', 'float16')]
