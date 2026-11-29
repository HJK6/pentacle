"""Ordered search paths for flat service modules."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
DIRECTORIES = ('.', 'core/transport', 'core/history', 'core/lifecycle', 'core/ingest',
               'core/runtime', 'features/accounts', 'features/assistant', 'features/work',
               'features/usage', 'features/consent', 'features/voice',
               'features/operations', 'features/workflow', 'features/client')


def install():
    paths = [str((ROOT / name).resolve()) for name in DIRECTORIES]
    positions = [sys.path.index(p) for p in paths if p in sys.path]
    index = min(positions) if positions else 0
    sys.path[:] = [p for p in sys.path if p not in paths]
    sys.path[index:index] = paths
