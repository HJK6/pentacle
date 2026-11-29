"""The portable mic suite must never open an audio output device."""
import os
from pathlib import Path
import subprocess
import sys
import pytest

_SERVICES_ROOT = str(Path(__file__).resolve().parents[2] / 'services')
if _SERVICES_ROOT not in sys.path:
    sys.path.insert(0, _SERVICES_ROOT)
# The tmux socket belt: TMUX_TMPDIR is session-private and TMUX is dropped before anything runs.
pytest_plugins = ['_shared.tmux_belt']


@pytest.fixture(autouse=True)
def forbid_real_audio_output(monkeypatch):
    monkeypatch.setenv('MIC_SPEAKER_SINK', 'null')
    original = subprocess.Popen
    def guarded(argv, *args, **kwargs):
        command = argv if isinstance(argv, str) else ' '.join(map(str, argv))
        if any(word in command for word in ('afplay', 'SwitchAudioSource', 'set volume', 'assistant_speak.sh')):
            pytest.fail('The test suite attempted real audio playback')
        return original(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', guarded)
