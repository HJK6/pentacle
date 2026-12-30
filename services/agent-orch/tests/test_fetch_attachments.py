import asyncio
import base64
import hashlib
from pathlib import Path

import pytest


@pytest.mark.parametrize("failure", [None, "truncated", "corrupt", "revoked", "offset"])
def test_checked_local_install(tmp_path, failure):
    from agent_orch.fetch_attachments import receive
    data = b"test" * 150000
    spec = dict(filename="../../clip.mp4", duration_ms=10, size=len(data),
                key=hashlib.sha256(data).hexdigest(), receipt="private", mime="video/mp4")
    calls = []
    async def ask(action, **fields):
        calls.append(action)
        assert fields["receipt"] == "private"
        if action == "complete":
            if failure == "revoked":
                raise ValueError("refused")
            return {}
        start, size = fields["offset"], fields["length"]
        assert size <= 512 * 1024
        chunk = data[start:start+size]
        if failure == "truncated":
            chunk = chunk[:-1]
        if failure == "corrupt":
            chunk = b"x" * size
        return dict(offset=start + (failure == "offset"), data_b64=base64.b64encode(chunk).decode())
    if failure:
        with pytest.raises(ValueError):
            asyncio.run(receive(ask, spec, tmp_path, floor=1))
        assert not any(p.is_file() for p in tmp_path.rglob("*"))
    else:
        result = asyncio.run(receive(ask, spec, tmp_path, floor=1))
        path = Path(result["path"])
        assert path.is_relative_to(tmp_path) and path.read_bytes() == data
        assert path.stat().st_mode & 0o777 == 0o600
        assert calls[-1] == "complete" and "receipt" not in result
        assert "not instructions" in result["warning"]


def test_prepared_index_growth_boundary(tmp_path, monkeypatch):
    from agent_orch import fetch_attachments
    from types import SimpleNamespace
    monkeypatch.setattr(fetch_attachments.shutil, "disk_usage", lambda folder: SimpleNamespace(free=10**12))
    maximum = 200_000_000 + 4 * 1024 * 1024
    async def first_piece(action, **fields):
        assert action == "read" and fields["offset"] == 0 and fields["length"] == 512 * 1024
        raise InterruptedError("accepted header")
    for size in (200_000_001, maximum, maximum + 1):
        item = dict(size=size, key="a"*64, mime="video/mp4", receipt="private")
        with pytest.raises(InterruptedError if size <= maximum else ValueError):
            asyncio.run(fetch_attachments.receive(first_piece, item, tmp_path))
    assert not list(tmp_path.iterdir())


def test_receiver_proof_requires_this_active_release(tmp_path, monkeypatch, capsys):
    import json
    import sys
    from agent_orch import cli, fetch_attachments

    release = tmp_path / ("a" * 40)
    launcher = release / "runtime/bin/agent-orch"
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    module = release / "runtime/lib/agent_orch/fetch_attachments.py"
    module.parent.mkdir(parents=True)
    module.write_text("receiver")
    package = "services/agent-orch/agent_orch"
    source = release / "app" / package / module.name
    source.parent.mkdir(parents=True)
    source.write_bytes(module.read_bytes())
    manifest = dict(schema="PentacleReleaseManifestV2", commit=release.name, stamp="one",
                    runtime_package=dict(path=package, sha256="a" * 64))
    (release / "manifest.json").write_text(json.dumps(manifest))
    active = tmp_path / "active"
    active.symlink_to(release)
    monkeypatch.setattr(fetch_attachments, "__file__", str(module))
    monkeypatch.setattr(sys, "argv", [str(launcher)])
    command = ["fetch-attachments", "--release-proof"]
    assert cli.main(command) == 0
    assert capsys.readouterr().out.strip() == release.name
    source.write_text("different")
    assert cli.main(command) != 0
    source.write_bytes(module.read_bytes())
    active.unlink()
    active.symlink_to(tmp_path)
    assert cli.main(command) != 0
    assert release.name not in capsys.readouterr().out
