"""Only setting names and presence may cross the command boundary."""
from pathlib import Path
import plistlib
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/daemon_settings.py"
MARK = "synthetic-private-marker"


def invoke(home, *args):
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=home, text=True,
                          env={"HOME": str(home), "IGNORED": MARK}, capture_output=True, timeout=5)


@pytest.mark.parametrize("fmt", [plistlib.FMT_XML, plistlib.FMT_BINARY])
def test_launch_agent_prints_only_names_and_presence(tmp_path, fmt):
    path = tmp_path / f"{MARK}.plist"
    values = {"PATH": MARK + "\nEMBEDDED=extra", "EXPO_ACCESS_TOKEN": "", "HOME": "7791", "PENTACLE_MEMORY_ROOT": "0"}
    original = plistlib.dumps({"Label": MARK, "ProgramArguments": [MARK],
                               "EnvironmentVariables": values}, fmt=fmt)
    path.write_bytes(original)
    result = invoke(tmp_path, "--file", path)
    assert result.returncode == 0
    assert result.stdout == "EXPO_ACCESS_TOKEN\tnot set\nHOME\tset\nPATH\tset\nPENTACLE_MEMORY_ROOT\tset\n"
    assert not result.stderr
    assert path.read_bytes() == original
    result = invoke(tmp_path, "--file", path, "PATH", "AWS_REGION", "EXPO_ACCESS_TOKEN")
    assert result.returncode == 0
    assert result.stdout == "AWS_REGION\tnot set\nEXPO_ACCESS_TOKEN\tnot set\nPATH\tset\n"
    assert not result.stderr


def test_default_source_is_scoped_to_the_daemon(tmp_path):
    if sys.platform == "darwin":
        path = tmp_path / "Library/LaunchAgents/com.pentacle.chat-streamd-v2.plist"
        data = plistlib.dumps({"EnvironmentVariables": {"HOME": MARK}})
    else:
        path = tmp_path / ".config/pentacle/daemon.env"
        data = f"HOME={MARK}\n".encode()
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    result = invoke(tmp_path)
    assert (result.returncode, result.stdout, result.stderr) == (0, "HOME\tset\n", "")


def test_env_file_never_evaluates_values(tmp_path):
    path = tmp_path / "daemon.env"
    data = (f"# {MARK}\n; comment\n\nAWS_REGION={MARK}=more\nEXPO_ACCESS_TOKEN = ''\nEXPO_PROJECT_ID=\"\"\nHOME= \n"
            "PATH=$(touch unexpected)\nPENTACLE_MEMORY_ROOT=0\nPENTACLE_MEMORY_ROOT=\nWORK_LANES_REFRESH_MIN_S=' ' \n")
    path.write_text(data)
    result = invoke(tmp_path, "--file", path)
    assert result.returncode == 0
    assert result.stdout == ("AWS_REGION\tset\nEXPO_ACCESS_TOKEN\tnot set\nEXPO_PROJECT_ID\tnot set\n"
                             "HOME\tnot set\nPATH\tset\nPENTACLE_MEMORY_ROOT\tnot set\nWORK_LANES_REFRESH_MIN_S\tset\n")
    assert not result.stderr and not (tmp_path / "unexpected").exists()
    assert path.read_text() == data


@pytest.mark.parametrize("suffix, data", [
    ("plist", None), ("plist", plistlib.dumps([MARK])),
    ("plist", f"<plist><dict><key>{MARK}</key><integer>{MARK}</integer></dict></plist>".encode()),
    ("plist", plistlib.dumps({"EnvironmentVariables": {"BAD": [MARK]}})),
    ("plist", plistlib.dumps({"EnvironmentVariables": {"BAD\nKEY": MARK}})),
    ("env", f"FIRST=ok\n{MARK}\n".encode()),
    ("env", f"FIRST=ok\nTOKEN='{MARK}\nHIDDEN=inside\n".encode()),
    ("env", b"FIRST=ok\nBAD=\\\nHIDDEN=inside\n"),
    ("env", b"FIRST=ok\nBAD=\xff\n"), ("env", b"FIRST=ok\nBAD\tNAME=x\n"),
])
def test_errors_never_print_data_paths_or_partial_results(tmp_path, suffix, data):
    path = tmp_path / f"{MARK}.{suffix}"
    if data is not None:
        path.write_bytes(data)
    result = invoke(tmp_path, "--file", path)
    assert result.returncode != 0 and not result.stdout
    assert result.stderr == "Cannot read daemon settings. Check the file and format.\n"


@pytest.mark.parametrize("arg", ["--values", "--show", "--file=" + MARK, "NAME=" + MARK])
def test_no_raw_value_mode_or_argument_echo(tmp_path, arg):
    path = tmp_path / "daemon.env"
    path.write_text(f"KEY={MARK}\n")
    result = invoke(tmp_path, "--file", path, arg)
    assert result.returncode != 0 and not result.stdout
    assert result.stderr and MARK not in result.stderr and "Traceback" not in result.stderr


def test_installer_rendered_plist(tmp_path):
    from .test_daemon_service_install import _params, installer

    home = tmp_path / "home"
    home.mkdir()
    params = _params(["--release-checkout", str(SCRIPT.parents[3]), "--python", sys.executable,
                      "--tmux-bin", sys.executable], home)
    path = tmp_path / "daemon.plist"
    path.write_bytes(installer.render_launchd(params)[f"{installer.LABEL}.plist"])
    result = invoke(home, "--file", path)
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == "PATH\tset\nPENTACLE_SPAWN_RESERVATION_TTL_S\tset\nWORK_LANES_REFRESH_MIN_S\tset\n"


def test_launch_agent_default_and_release_label(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import daemon_settings

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("PENTACLE_RELEASE_LAUNCHD_LABEL", raising=False)
    folder = tmp_path / "Library/LaunchAgents"
    assert daemon_settings.default_file() == folder / "com.pentacle.chat-streamd-v2.plist"
    monkeypatch.setenv("PENTACLE_RELEASE_LAUNCHD_LABEL", "org.example.daemon")
    assert daemon_settings.default_file() == folder / "org.example.daemon.plist"


@pytest.mark.parametrize("data", [
    "PENTACLE_MEMORY_ROOT=c3ludGhldGlj\nTUFSS0VSCg==\n",
    "MARKERVALUE=PENTACLE_MEMORY_ROOT\n",
    "# old setting \\\nMARKERPART=rest\n",
    "PENTACLE_MARKERVALUE=swapped\n",
])
def test_unknown_names_in_damaged_env_are_counted_only(tmp_path, data):
    path = tmp_path / "daemon.env"
    path.write_text(data)
    result = invoke(tmp_path, "--file", path)
    expected = "PENTACLE_MEMORY_ROOT\tset\n" if data.startswith("PENTACLE_MEMORY_ROOT=") else ""
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == expected + "1 entry with an unknown name\n"


def test_swapped_plist_entries_are_counted_only(tmp_path):
    path = tmp_path / "daemon.plist"
    path.write_bytes(plistlib.dumps({"EnvironmentVariables": {
        "MARKERVALUE": "PENTACLE_MEMORY_ROOT", "WORK_UNKNOWN": "", "HOME": MARK}}))
    result = invoke(tmp_path, "--file", path)
    assert (result.returncode, result.stdout, result.stderr) == (
        0, "HOME\tset\n2 entries with an unknown name\n", "")


def test_unknown_arguments_never_echo(tmp_path):
    path = tmp_path / "daemon.env"
    path.write_text("MARKERVALUE=HOME\n")
    for name in ("MARKERVALUE", "MISTYPEDVALUE", "AGENT_ORCH_MISTYPEDVALUE"):
        result = invoke(tmp_path, "--file", path, name)
        assert (result.returncode, result.stdout, result.stderr) == (0, "1 entry with an unknown name\n", "")


def test_video_and_retention_settings_are_known(tmp_path):
    path = tmp_path / "daemon.env"
    path.write_text(f"PENTACLE_OPERATOR_VIDEOS=1\nPENTACLE_RETENTION_BATCH={MARK}\n")
    names = ["PENTACLE_OPERATOR_VIDEOS", "PENTACLE_OPERATOR_VIDEO_RECEIVERS",
             *("PENTACLE_CHAT_VIDEO_" + name for name in (
                 "MAX_BYTES", "FREE_FLOOR_BYTES", "NOTICE_BYTES", "PREPARE_SECONDS", "FFMPEG", "FFPROBE")),
             *("PENTACLE_RETENTION_" + name for name in (
                 "INTERVAL_S", "FIRST_DELAY_S", "BATCH", "MAX_ROWS", "TAIL_KEEP", "VACUUM_MIN_BYTES"))]
    result = invoke(tmp_path, "--file", path, *names)
    given = {"PENTACLE_OPERATOR_VIDEOS", "PENTACLE_RETENTION_BATCH"}
    assert result.stdout == "".join(f"{name}\t{'set' if name in given else 'not set'}\n" for name in sorted(names))
