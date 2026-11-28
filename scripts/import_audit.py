"""Installed only in the disposable witness venv by import_audit_gate."""
import importlib.abc
import importlib.machinery
import json
import os
from pathlib import Path
import sys

_config = json.loads(Path(__file__).with_name('import_audit_config.json').read_text())
_output = Path(_config['output'])
_names = _config['names']


def _record(**values):
    values.update(pid=os.getpid(), ppid=os.getppid(), exe=sys.executable, argv0=sys.argv[0])
    data = (json.dumps(values, separators=(',', ':')) + '\n').encode()
    fd = os.open(_output / (str(os.getpid()) + '.jsonl'), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname not in _names:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        _record(name=fullname, origin=spec.origin if spec else None, ok=bool(spec), allowed=_names[fullname])
        return spec


_record(start=True)
sys.meta_path.insert(sys.meta_path.index(importlib.machinery.PathFinder), _Finder())
