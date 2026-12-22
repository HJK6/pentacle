"""Optional Apple runtime for the established large-v3 live speech contract."""
import threading
from types import SimpleNamespace

import numpy as np


class AppleWhisperModel:
    repository = 'mlx-community/whisper-large-v3-mlx'

    def __init__(self, model, device, compute_type):
        if (model, device, compute_type) != ('large-v3', 'metal', 'float16'):
            raise ValueError('Apple ASR requires large-v3/metal/float16; no fallback')
        import mlx_whisper
        from mlx import core as mx
        self.runtime = mlx_whisper
        self._clear_cache = mx.clear_cache
        self.lock = threading.RLock()
        # Compile before publishing readiness. This is internal silence, never
        # a capture event, wake result or retained recording.
        self._decode(np.zeros(16000, dtype=np.float32),
                     path_or_hf_repo=self.repository, language='en',
                     condition_on_previous_text=False, verbose=None)

    def _decode(self, audio, **options):
        with self.lock:
            try:
                return self.runtime.transcribe(audio, **options)
            finally:
                # Different input lengths leave reusable Metal buffers in MLX.
                # Return unused buffers before the next caller, keeping live weights.
                self._clear_cache()

    def transcribe(self, audio, *, beam_size=1, language='en', vad_filter=False,
                   condition_on_previous_text=False, hotwords=None, initial_prompt=None,
                   clip_timestamps=None):
        if beam_size != 1 or vad_filter:
            raise ValueError('Apple live ASR supports beam_size=1 and external VAD only')
        # Only the upload route's first-window rescore clips, to the first window.
        if clip_timestamps not in (None, '0,30'):
            raise ValueError('Apple live ASR clips only to the first window ("0,30")')
        options = dict(path_or_hf_repo=self.repository, language=language,
                       condition_on_previous_text=condition_on_previous_text, verbose=None)
        if clip_timestamps is not None:
            options['clip_timestamps'] = clip_timestamps
        # MLX greedy decoding is the established beam_size=1 path. MLX has no
        # beam-search implementation; refuse other beam counts explicitly.
        if initial_prompt is not None or hotwords:
            options['initial_prompt'] = initial_prompt if initial_prompt is not None else hotwords
        result = self._decode(audio, **options)
        segments = [SimpleNamespace(**segment) for segment in result['segments']]
        return iter(segments), SimpleNamespace(language=result['language'])
