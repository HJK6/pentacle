"""`agent-orch send-dashboard-link`: the link it builds on every destination, Design parity and refusals."""

from __future__ import annotations

import hashlib
import json

import pytest

import agent_orch.cli as cli
from test_send_image_cli import PNG, JPEG, _publish_wire


SEAT = "localhost:seat"
THREAD = "thr-" + "1" * 32


def _parse(*argv):
    return cli.build_parser().parse_args(["send-dashboard-link", *argv])


def _own_chat(monkeypatch, response=None):
    uploads, payloads = [], []

    async def upload(config, data, *, timeout):
        uploads.append(data)
        return {"type": "upload_blob.ok", "blob_sha": hashlib.sha256(data).hexdigest()}

    async def post(config, payload, *, timeout):
        payloads.append(payload)
        return response or {"type": "send_image.ok", "stream_id": SEAT, "event_id": 7, "content_kind": "text"}

    monkeypatch.setattr(cli, "load_config", lambda: object())
    monkeypatch.setattr(cli, "upload_blob_once", upload)
    monkeypatch.setattr(cli, "send_image_once", post)
    monkeypatch.setattr(cli, "_send_image_to_composite", lambda *a, **k: None)
    return uploads, payloads


def _thread(monkeypatch):
    calls = []

    async def assistant(config, payload, **kw):
        calls.append(("post", payload))
        return {"type": "thread_ledger.thread.post.ok", "event_id": 3}

    async def upload(config, data, **kw):
        calls.append(("upload", kw))
        return {"type": "upload_blob.ok", "upload_id": "up-1", "blob_sha": hashlib.sha256(data).hexdigest(),
                "bytes": len(data), "media_type": "image/png", "filename": kw.get("filename", "x.png"),
                "uploader": SEAT, "generation": "g1", "uploaded_at": "2026-01-01T00:00:00+00:00",
                "auth_kind": "seat", "seat_stream_id": SEAT, "seat_generation": "g1",
                "credential_id": None, "assistant_scope": None}

    monkeypatch.setattr(cli, "load_config", lambda: object())
    monkeypatch.setattr(cli, "assistant_once", assistant)
    monkeypatch.setattr(cli, "upload_blob_once", upload)
    return calls


def test_bare_link_is_text_only_with_the_default_line(monkeypatch, capsys):
    uploads, payloads = _own_chat(monkeypatch)
    args = _parse("sample-board", "--request-id", "fixture-1", "--from-stream-id", SEAT)
    assert args.func(args) == 0
    assert not uploads
    assert payloads == [{
        "type": "send_image", "from_stream_id": SEAT, "caller_stream_id": SEAT, "attachments": [],
        "caption": "Dashboard: sample-board", "dashboard_link": {"dashboard": "sample-board"},
        "request_id": "send-dashboard-link:sample-board:fixture-1",
    }]
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is True and "blob_sha" not in receipt and "source_path" not in receipt


def test_target_titles_and_picture_ride_the_image_send(tmp_path, monkeypatch):
    picture = tmp_path / "card.png"
    picture.write_bytes(PNG)
    uploads, payloads = _own_chat(monkeypatch)
    args = _parse("sample-adapter", "sample-shelf", "sample-item", "sample-view", "--title", " Sample item ",
                  "--subtitle", "Sample shelf", "--image", str(picture), "--from-stream-id", SEAT)
    assert args.func(args) == 0
    assert uploads == [PNG]
    payload, = payloads
    assert payload["dashboard_link"] == {"dashboard": "sample-adapter",
                                         "target": {"path": ["sample-shelf", "sample-item", "sample-view"]},
                                         "title": "Sample item", "subtitle": "Sample shelf"}
    assert payload["caption"] == "Sample item"
    assert payload["attachments"] == [{"key": hashlib.sha256(PNG).hexdigest(), "mime": "image/png", "bytes": len(PNG)}]
    assert payload["request_id"].startswith("send-dashboard-link:sample-adapter:")


def test_caption_wins_over_title(monkeypatch):
    _, payloads = _own_chat(monkeypatch)
    args = _parse("sample-adapter", "--title", "Sample", "--caption", "Look here", "--from-stream-id", SEAT)
    assert args.func(args) == 0
    assert payloads[0]["caption"] == "Look here"


@pytest.mark.parametrize("argv", [
    ["Sample"], ["s"], ["a" * 65], ["sample-board", "a", "b", "c", "d"], ["sample-board", "Bad"],
    ["sample-board", "a/b"], ["sample-board", "--title", " "], ["sample-board", "--subtitle", ""],
    ["sample-board", "--request-id", "bad id"], ["sample-board", "--thread", "thr-bad"],
    ["sample-board", "--thread", THREAD, "--note-type", "result"],
    ["design", "only-project"], ["design", "p", "d", "v", "extra"], ["design", "p", "d", "--title", "T"],
    ["design", "p", "d", "--image", "x.png"],
])
def test_bad_input_is_refused_before_any_send(argv, monkeypatch):
    uploads, payloads = _own_chat(monkeypatch)
    args = _parse(*argv, "--from-stream-id", SEAT)
    assert args.func(args) == 2
    assert not uploads and not payloads


@pytest.mark.parametrize("content", [JPEG, b"", None])
def test_image_must_be_a_readable_png(tmp_path, monkeypatch, content, capsys):
    picture = tmp_path / "card.png"
    if content is not None:
        picture.write_bytes(content)
    uploads, payloads = _own_chat(monkeypatch)
    args = _parse("sample-board", "--image", str(picture), "--from-stream-id", SEAT)
    assert args.func(args) == 2
    assert not uploads and not payloads
    assert "--image must be" in capsys.readouterr().err


def test_image_over_the_limit_is_refused(tmp_path, monkeypatch):
    picture = tmp_path / "card.png"
    picture.write_bytes(PNG)
    monkeypatch.setattr(cli, "SEND_IMAGE_MAX_BYTES", 4)
    uploads, payloads = _own_chat(monkeypatch)
    args = _parse("sample-board", "--image", str(picture), "--from-stream-id", SEAT)
    assert args.func(args) == 2
    assert not uploads and not payloads


def test_older_daemon_refusal_is_printed(monkeypatch, capsys):
    refusal = {"type": "send_image.error", "error_code": "dashboard_link_invalid",
               "error": "A Design link needs a target and recorded preview"}
    _own_chat(monkeypatch, refusal)
    args = _parse("sample-board", "--from-stream-id", SEAT)
    assert args.func(args) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["error_code"] == "dashboard_link_invalid"
    assert err["error"] == "A Design link needs a target and recorded preview"


def test_front_desk_publishes_a_bare_link_without_upload(monkeypatch, capsys):
    calls = _publish_wire(monkeypatch, {"type": "assistant.publish.ok", "event_id": 9})
    args = _parse("sample-board", "--request-id", "fixture-2", "--note-type", "result", "--ref", "report:r1",
                  "--tag", "management", "--from-stream-id", SEAT)
    assert args.func(args) == 0
    assert [kind for kind, _ in calls] == ["binding", "publish"]
    payload = calls[1][1]
    assert payload["tags"] == ["management"]
    assert payload["attachment_ids"] == []
    assert payload["message"] == "Dashboard: sample-board"
    assert payload["dashboard_link"] == {"dashboard": "sample-board"}
    assert payload["request_id"] == "send-dashboard-link:sample-board:fixture-2"
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is True and "upload_id" not in receipt


def test_front_desk_prints_the_daemon_refusal(monkeypatch, capsys):
    _publish_wire(monkeypatch, {"type": "assistant.publish.error", "error_code": "dashboard_link_invalid",
                                "error": "A Design link needs a target and recorded preview"})
    args = _parse("sample-board", "--note-type", "result", "--ref", "report:r1", "--from-stream-id", SEAT)
    assert args.func(args) == 1
    err = capsys.readouterr().err
    assert "dashboard_link_invalid" in err and "A Design link needs a target and recorded preview" in err


def test_front_desk_link_with_picture_uploads_it(tmp_path, monkeypatch):
    picture = tmp_path / "card.png"
    picture.write_bytes(PNG)
    calls = _publish_wire(monkeypatch, {"type": "assistant.publish.ok", "event_id": 9})
    args = _parse("sample-adapter", "a", "--image", str(picture), "--note-type", "result", "--ref", "report:r1",
                  "--from-stream-id", SEAT)
    assert args.func(args) == 0
    assert [kind for kind, _ in calls] == ["binding", "upload", "publish"]
    assert calls[2][1]["attachment_ids"] == ["up-1"]
    assert calls[2][1]["dashboard_link"] == {"dashboard": "sample-adapter", "target": {"path": ["a"]}}


def test_thread_post_key_is_bounded_stable_and_distinct(monkeypatch):
    longest = cli.dashboard_thread_key("a" * 64, "r" * 128)
    assert len(longest) <= 120 and len(longest) == len(cli.dashboard_thread_key("ab", "r"))
    assert cli.dashboard_thread_key("sample-board", "one") == cli.dashboard_thread_key("sample-board", "one")
    assert cli.dashboard_thread_key("sample-board", "one") != cli.dashboard_thread_key("sample-board", "two")
    assert cli.dashboard_thread_key("sample-board", "one") != cli.dashboard_thread_key("sample-other", "one")
    calls = _thread(monkeypatch)
    for target in (["a"], ["b"]):
        args = _parse("sample-adapter", *target, "--thread", THREAD, "--request-id", "r" * 128)
        assert args.func(args) == 0
    first, retry = calls[0][1], calls[1][1]
    # Same request id: the retry reuses the key and the daemon reports the conflict, not a second post.
    assert first["key"] == retry["key"] == cli.dashboard_thread_key("sample-adapter", "r" * 128)
    assert first == {"type": "thread_ledger.thread.post", "thread_id": THREAD, "key": first["key"],
                     "message": "Dashboard: sample-adapter",
                     "dashboard_link": {"dashboard": "sample-adapter", "target": {"path": ["a"]}}}
    args = _parse("sample-adapter", "b", "--thread", THREAD, "--request-id", "fixture-3")
    assert args.func(args) == 0
    assert calls[2][1]["key"] != first["key"]


def test_thread_link_with_picture_uploads_under_the_derived_key(tmp_path, monkeypatch):
    picture = tmp_path / "card.png"
    picture.write_bytes(PNG)
    calls = _thread(monkeypatch)
    args = _parse("sample-adapter", "a", "--image", str(picture), "--thread", THREAD, "--request-id", "fixture-4")
    assert args.func(args) == 0
    key = cli.dashboard_thread_key("sample-adapter", "fixture-4")
    assert calls[0] == ("upload", {"timeout": 30.0, "purpose": "chat_attachment", "filename": "card.png",
                                   "request_id": f"{THREAD}:{key}"})
    assert calls[1][1]["attachment_ids"] == ["up-1"] and calls[1][1]["key"] == key


def _design_requests(monkeypatch, tmp_path, argv):
    picture = tmp_path / "phone.png"
    picture.write_bytes(PNG)
    sha = hashlib.sha256(PNG).hexdigest()
    link = {"dashboard": "design", "target": {"project_id": "sample", "design_id": "board", "view_id": "phone"},
            "title": "Phone", "subtitle": "Board", "revision_id": "a" * 64}
    monkeypatch.setattr(cli, "_resolve_design_preview", lambda *a: (picture, sha, link))
    _, payloads = _own_chat(monkeypatch)
    thread = _thread(monkeypatch)
    for extra in (["--from-stream-id", SEAT], ["--thread", THREAD]):
        args = cli.build_parser().parse_args([*argv, "--caption", "Review", "--request-id", "fixture-5", *extra])
        assert args.func(args) == 0
    return payloads, thread


def test_design_through_the_new_command_is_the_same_request(tmp_path, monkeypatch):
    old = _design_requests(monkeypatch, tmp_path, ["send-design-link", "sample", "board", "phone"])
    new = _design_requests(monkeypatch, tmp_path, ["send-dashboard-link", "design", "sample", "board", "phone"])
    assert old == new
    own, thread = new
    assert own[0]["request_id"] == "send-design-link:fixture-5"
    post, = [payload for kind, payload in thread if kind == "post"]
    assert post["key"] == "design:" + hashlib.sha256(b"fixture-5").hexdigest()
