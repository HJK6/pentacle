"""What ffprobe and ffmpeg make of made-up films. Written against 6.1.1."""
import asyncio
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import pytest

from chat_video_fixture import make_film
from chat_video_prepare import REMUX_GROWTH_BYTES, NotPlayable, Preparer, Tracks, choose_tracks

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg and ffprobe")


async def nothing():
    return None


def prepare(source, folder, *, seconds=60.0, before_copy=nothing):
    folder.mkdir(exist_ok=True)
    preparer = Preparer(shutil.which("ffmpeg"), shutil.which("ffprobe"), seconds=seconds)
    return asyncio.run(preparer.prepare(Path(source), folder, "film", before_copy))


def probe(path):
    return json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                                     check=True, capture_output=True).stdout)


def tags(path):
    """Every tag of a film and its tracks, names in small letters."""
    found = probe(path)
    return {name.lower(): value for part in (found["format"], *found["streams"]) for name, value in part.get("tags", {}).items()}


def packets(path, track):
    """The compressed bytes of one track, to prove that nothing was encoded again."""
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{track}", "-c", "copy", "-f", "hash", "-"],
                          check=True, capture_output=True).stdout


def boxes(path):
    data, offset, names = Path(path).read_bytes(), 0, []
    while offset + 8 <= len(data):
        size = int.from_bytes(data[offset:offset + 4], "big")
        names.append(data[offset + 4:offset + 8].decode("latin-1"))
        offset += size if size > 1 else int.from_bytes(data[offset + 8:offset + 16], "big") if size == 1 else len(data)
    return names


@pytest.mark.parametrize("change,good", [
    ({}, True), ({"width": 16384}, True), ({"width": 16385}, False), ({"height": 16385}, False), ({"height": 0}, False),
    ({"width": 9000, "sample_aspect_ratio": "2:1"}, False), ({"duration": "86400"}, True), ({"duration": "86400.1"}, False),
    ({"duration": "0"}, False), ({"duration": "nan"}, False),
])
def test_a_film_stays_in_the_bounds_every_client_draws(change, good):
    stream = {"index": 0, "codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 320, "height": 180}
    probed = {"format": {"duration": change.get("duration", "60")}, "streams": [{**stream, **change}]}
    if good:
        assert choose_tracks(probed).video == 0
    else:
        with pytest.raises(NotPlayable):
            choose_tracks(probed)


@pytest.mark.parametrize("extra,marks", [
    (("-metadata", "location=+10.0000+020.0000/", "-metadata", "title=synthetic"), {"location", "title"}),
    (("-movflags", "use_metadata_tags", "-metadata", "com.apple.quicktime.location.ISO6709=+10.0000+020.0000/",
      "-metadata", "com.apple.quicktime.make=synthetic"),
     {"com.apple.quicktime.location.iso6709", "com.apple.quicktime.make"}),
], ids=["old tags", "phone tags"])
def test_the_index_comes_first_and_nothing_is_encoded_again(tmp_path, extra, marks):
    source = make_film(tmp_path / "in.mov", extra=extra)
    assert marks <= tags(source).keys(), "the made-up film must carry them, or this proves nothing"
    assert boxes(source).index("mdat") < boxes(source).index("moov")
    film = prepare(source, tmp_path / "work")
    assert boxes(film.path).index("moov") < boxes(film.path).index("mdat")
    assert packets(source, 0) == packets(film.path, 0) and packets(source, 1) == packets(film.path, 1)
    assert (film.width, film.height) == (320, 180) and 1900 <= film.duration_ms <= 2200
    assert film.size == film.path.stat().st_size
    left = tags(film.path)
    assert not left.keys() & {*marks, "location-eng"} and not {"synthetic", "+10.0000+020.0000/"} & set(left.values())
    assert film.still.startswith(b"\xff\xd8\xff") and (film.still_width, film.still_height) == (320, 180)
    assert sorted(path.name for path in (tmp_path / "work").iterdir()) == ["film.mp4"]


@pytest.mark.parametrize("turn", [90, 270])
def test_a_turned_film_stays_turned(tmp_path, turn):
    flat = make_film(tmp_path / "flat.mp4")
    source = tmp_path / "turned.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-display_rotation:v:0", str(turn), "-i", str(flat), "-c", "copy", str(source)], check=True)
    film = prepare(source, tmp_path / "work")
    assert (film.width, film.height) == (180, 320) and (film.still_width, film.still_height) == (180, 320)

    def rotation(path):
        return [side["rotation"] for side in probe(path)["streams"][0]["side_data_list"] if "rotation" in side]
    assert rotation(film.path) == rotation(source) != []


def test_a_wide_film_gets_a_small_still(tmp_path):
    film = prepare(make_film(tmp_path / "in.mp4", size="1920x1080", seconds=1), tmp_path / "work")
    assert (film.width, film.height) == (1920, 1080) and (film.still_width, film.still_height) == (1280, 720)


def test_pixels_that_are_not_square_show_as_seen(tmp_path):
    film = prepare(make_film(tmp_path / "in.mp4", size="720x576", seconds=1, extra=("-vf", "setsar=64/45")), tmp_path / "work")
    assert (film.width, film.height) == (1024, 576) == (film.still_width, film.still_height)


def test_the_aac_sound_is_chosen_whatever_its_position(tmp_path):
    source = make_film(tmp_path / "in.mov", audio=(
        "-map", "1:a", "-map", "1:a", "-c:a:0", "pcm_s16le", "-c:a:1", "aac", "-disposition:a:0", "default", "-disposition:a:1", "0"))
    assert [s["codec_name"] for s in probe(source)["streams"]] == ["h264", "pcm_s16le", "aac"]
    film = prepare(source, tmp_path / "work")
    assert [s["codec_name"] for s in probe(film.path)["streams"]] == ["h264", "aac"]


def test_the_main_picture_is_chosen_over_a_small_one(tmp_path):
    source = tmp_path / "in.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90", "-f", "lavfi", "-i", "testsrc2=size=320x180",
                    "-map", "0:v", "-map", "1:v", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-t", "1",
                    "-disposition:v:0", "0", "-disposition:v:1", "default", str(source)], check=True)
    film = prepare(source, tmp_path / "work")
    assert (film.width, film.height) == (320, 180) and len(probe(film.path)["streams"]) == 1


def test_a_film_without_sound_is_fine(tmp_path):
    film = prepare(make_film(tmp_path / "in.mp4", audio=()), tmp_path / "work")
    assert [s["codec_name"] for s in probe(film.path)["streams"]] == ["h264"]


@pytest.mark.parametrize("before", ["hev1", "hvc1"])
def test_hevc_gets_the_tag_apple_players_need(tmp_path, before):
    source = make_film(tmp_path / "in.mp4", seconds=1, video=("-c:v", "libx265", "-pix_fmt", "yuv420p", "-tag:v", before))
    film = prepare(source, tmp_path / "work")
    picture = probe(film.path)["streams"][0]
    assert (picture["codec_name"], picture["codec_tag_string"]) == ("hevc", "hvc1")


def refused(source, tmp_path, **kwargs):
    with pytest.raises(NotPlayable):
        prepare(source, tmp_path / "work", **kwargs)
    # The still is gone, and a partial copy is the caller's to remove with the upload.
    assert {path.name for path in (tmp_path / "work").iterdir()} <= {"film.mp4"}


@pytest.mark.parametrize("video,audio,name", [
    (("-c:v", "mpeg4"), (), "in.mp4"),
    (("-c:v", "libx264", "-pix_fmt", "yuv444p"), (), "in.mp4"),
    (("-c:v", "libx264", "-pix_fmt", "yuv420p"), ("-map", "1:a", "-c:a", "pcm_s16le"), "in.mov"),
])
def test_other_formats_are_refused(tmp_path, video, audio, name):
    refused(make_film(tmp_path / name, seconds=1, video=video, audio=audio), tmp_path)


def test_a_sound_file_is_no_film(tmp_path):
    source = tmp_path / "in.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine", "-t", "1", "-c:a", "aac", str(source)], check=True)
    refused(source, tmp_path)


@pytest.mark.parametrize("body", [
    b"", b"not a film at all" * 100,
    b"#EXTM3U\n#EXTINF:1,\nfile:///etc/hostname\n",
    b"ffconcat version 1.0\nfile '/etc/hostname'\n",
])
def test_a_file_in_disguise_is_refused(tmp_path, body):
    source = tmp_path / "in.mp4"
    source.write_bytes(body)
    refused(source, tmp_path)


def test_a_film_cut_short_is_refused(tmp_path):
    source = make_film(tmp_path / "in.mp4")
    source.write_bytes(source.read_bytes()[:-2000])  # the index lies at the end
    refused(source, tmp_path)


def _grow(data, path, extra):
    """Add `extra` to the size of each box named in `path`, from the outside in."""
    start, end = 0, len(data)
    for name in path:
        offset = start
        while data[offset + 4:offset + 8] != name:
            offset += int.from_bytes(data[offset:offset + 4], "big")
            assert offset < end
        size = int.from_bytes(data[offset:offset + 4], "big")
        data[offset:offset + 4] = (size + extra).to_bytes(4, "big")
        start, end = offset + 8, offset + size
    return offset, size


def test_a_film_that_points_to_outside_data_reads_nothing_else(tmp_path):
    source = make_film(tmp_path / "in.mov", audio=(), source="color=c=blue")
    outside = tmp_path / "outside.mov"
    make_film(outside, audio=(), source="color=c=red")
    # An alias record as old MOV files used it, naming the other film by its full path.
    text = str(outside).encode().replace(b"/", b":")
    body = (b"\0\0\0\0" + b"\0" * 10 + bytes([1]) + b"v".ljust(27, b"\0") + b"\0" * 12 + bytes([11]) + b"outside.mov".ljust(63, b"\0")
            + b"\0" * 16 + b"\0\1\0\1" + b"\0" * 16
            + b"\0\2" + len(text).to_bytes(2, "big") + text + (b"\0" if len(text) % 2 else b"") + b"\xff\xff\0\0")
    alias = (len(body) + 8).to_bytes(4, "big") + b"alis" + body
    data = bytearray(source.read_bytes())
    # The index is the last box, so growing it moves no film data.
    assert boxes(source)[-1] == "moov"
    where, size = _grow(data, (b"moov", b"trak", b"mdia", b"minf", b"dinf", b"dref"), len(alias) - 12)
    entry = where + 16  # box header, version and count
    assert data[entry + 4:entry + 8] in (b"url ", b"alis") and size == 28
    data[entry:entry + 12] = alias
    source.write_bytes(data)
    assert probe(source)["streams"], "the made-up film must still open, or this proves nothing"
    strace = shutil.which("strace")

    def watch(file):
        return (strace, "-f", "-A", "-e", "trace=open,openat", "-o", str(file)) if strace else ()
    # Control: with references allowed the tool does open the other film, and the watch below sees that.
    seen, opened = tmp_path / "seen.txt", tmp_path / "opened.txt"
    log = subprocess.run([*watch(seen), "ffmpeg", "-v", "debug", "-enable_drefs", "1", "-use_absolute_path", "1", "-i", str(source),
                          "-frames:v", "1", "-f", "null", "-"], capture_output=True, text=True).stderr
    assert re.search(r"Opening '[^']*outside\.mov' for reading", log)
    if strace:
        assert re.search(r'outside\.mov", .*( = \d|unfinished)', seen.read_text())
        preparer = Preparer(shutil.which("ffmpeg"), shutil.which("ffprobe"), seconds=60)
        preparer._low = watch(opened)
        (tmp_path / "work").mkdir()
        with pytest.raises(NotPlayable):
            asyncio.run(preparer.prepare(source, tmp_path / "work", "film", nothing))
        assert "in.mov" in opened.read_text() and "outside.mov" not in opened.read_text()
    else:
        refused(source, tmp_path)


def test_an_expanding_copy_cannot_write_past_its_reservation(tmp_path):
    source = tmp_path / "original"
    source.write_bytes(b"source")
    copy = tmp_path / "copy"
    limit = source.stat().st_size + REMUX_GROWTH_BYTES
    tool = tmp_path / "tool"
    tool.write_text(f"#!{sys.executable}\nimport sys\n"
                    f"with open(sys.argv[-1][5:], 'wb') as out: out.write(b'x' * {limit + 4096})\n")
    tool.chmod(0o755)
    preparer = Preparer(str(tool), str(tool), seconds=10)
    with pytest.raises(NotPlayable):
        asyncio.run(preparer._copy(source, Tracks(0, None, "h264", 320, 180, 1), copy))
    assert 0 < copy.stat().st_size <= limit


def test_the_time_limit_stops_the_tools(tmp_path):
    sleeper = tmp_path / "tool"
    sleeper.write_text("#!/bin/sh\necho $$ > %s\nexec sleep 60\n" % (tmp_path / "pid"))
    sleeper.chmod(0o755)
    (tmp_path / "work").mkdir()
    started = time.monotonic()
    with pytest.raises(NotPlayable):
        asyncio.run(Preparer(str(sleeper), str(sleeper), seconds=1.0).prepare(tmp_path / "in.mp4", tmp_path / "work", "film", nothing))
    assert time.monotonic() - started < 20
    pid = int((tmp_path / "pid").read_text())
    assert not Path(f"/proc/{pid}").exists() or subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode


def test_the_tools_run_low_without_shell_or_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_SECRET", "never")
    tool = tmp_path / "tool"
    tool.write_text("#!/bin/sh\n/usr/bin/env > %s\nnice > %s\nprintf '%%s\\n' \"$@\" > %s\nexit 1\n" % (
        tmp_path / "env", tmp_path / "nice", tmp_path / "args"))
    tool.chmod(0o755)
    source = tmp_path / "$(touch hacked).mp4"
    with pytest.raises(NotPlayable):
        asyncio.run(Preparer(str(tool), str(tool), seconds=20).prepare(source, tmp_path, "film", nothing))
    assert "SYNTHETIC_SECRET" not in (tmp_path / "env").read_text()
    assert (tmp_path / "nice").read_text().strip() == "19"
    assert f"file:{source}" in (tmp_path / "args").read_text().splitlines()
    assert not list(tmp_path.glob("hacked"))
