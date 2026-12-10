"""Stopped-preimage contract against owned SQLite files on APFS."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="APFS clone and macOS lsof")


@pytest.fixture
def stores(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    for name in ("sessions.db", "sessions_archive.db"):
        with closing(sqlite3.connect(state / name)) as db:
            db.execute("create table fixture (value)")
            db.execute("insert into fixture values ('retained')")
            db.commit()
    return state


@contextmanager
def reader(path, duration):
    code = (
        "import sqlite3, sys, time\n"
        "db = sqlite3.connect(sys.argv[1])\n"
        "db.execute('select * from fixture').fetchall()\n"
        "print('ready', flush=True)\n"
        "time.sleep(float(sys.argv[2]))\n"
        "db.close()\n"
    )
    with subprocess.Popen([sys.executable, "-c", code, str(path), str(duration)],
                          stdout=subprocess.PIPE, text=True) as process:
        try:
            assert process.stdout.readline().strip() == "ready"
            yield process
        finally:
            if process.poll() is None:
                process.terminate()


def invoke(stores, dest):
    return subprocess.run(
        [sys.executable, "-I", str(DEPLOY / "preimage_clone_pair.py"), str(dest), str(stores / "sessions.db")],
        capture_output=True, text=True, timeout=40,
    )


def test_transient_archive_reader_clears_before_pair_clone(stores, tmp_path):
    destination = tmp_path / "preimage"
    with reader(stores / "sessions_archive.db", 3) as holder:
        started = time.monotonic()
        result = invoke(stores, destination)
        assert result.returncode == 0, result
        assert time.monotonic() - started >= 2
        assert holder.poll() == 0
    receipt = json.loads(result.stdout)
    assert [file["name"] for file in receipt["files"]] == ["sessions.db", "sessions_archive.db"]
    assert json.loads((destination / "receipt.json").read_text()) == receipt


def test_persistent_reader_is_named_at_bound(stores, tmp_path, monkeypatch, capsys):
    from deploy import preimage_clone_pair as preimage

    destination = tmp_path / "preimage"
    with reader(stores / "sessions.db", 20) as holder:
        now = 1000
        pauses = []

        def sleep(seconds):
            nonlocal now
            now += seconds
            pauses.append(seconds)

        monkeypatch.setattr(preimage, "monotonic", lambda: now)
        monkeypatch.setattr(preimage, "sleep", sleep)
        with pytest.raises(SystemExit, match=rf"30s.*{holder.pid}.*Python"):
            preimage.main([str(destination), str(stores / "sessions.db")])
        assert sum(pauses) == 30
        assert holder.poll() is None
    assert not destination.exists()
    assert capsys.readouterr().out == ""


def test_final_quiescence_check_sees_reader_after_clean_poll(stores, tmp_path, monkeypatch, capsys):
    from deploy import preimage_clone_pair as preimage

    destination = tmp_path / "preimage"
    observe = preimage.inspect_holders
    checks = []
    with reader(stores / "sessions.db", 20) as holder:

        def inspection(sources, timeout):
            # A reader arriving after the first inspection is visible to every
            # later real lsof invocation until the fixture releases the process.
            checks.append(None if not checks else observe(sources, timeout))
            return checks[-1] or {}

        def release(seconds):
            assert not destination.exists()
            assert not (destination / "receipt.json").exists()
            if holder.poll() is None:
                holder.terminate()
                holder.wait(timeout=5)

        monkeypatch.setattr(preimage, "inspect_holders", inspection)
        monkeypatch.setattr(preimage, "sleep", release)
        preimage.main([str(destination), str(stores / "sessions.db")])
        assert holder.pid in checks[1]
        assert checks[2:] == [{}, {}]
    assert json.loads(capsys.readouterr().out)["dest"] == str(destination.resolve())
