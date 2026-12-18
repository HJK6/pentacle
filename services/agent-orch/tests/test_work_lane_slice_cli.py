"""The grouped view uses one full detail read, including empty slices."""
import json

from test_work_lane_cli import _run, _wire


def test_slices_render_and_refuse_legacy_reply(monkeypatch, capsys):
    args = ["work-lane", "slices", "wl-demo", "--composite-stream-id", "home:assistant"]
    reply = {"type": "work_lanes.show.ok", "lane": {"version": 7, "lane_id": "wl-demo"},
             "projection": {"goals": [{"goal_id": "g1", "title": "First"},
                                      {"goal_id": "g2", "title": "Second"}], "goals_total": 2},
             "members_next": "spec_demo__more"}
    sent = _wire(monkeypatch, lambda _: reply)
    assert _run(args) == 1
    assert "support" in capsys.readouterr().err
    reply.update(slices=[{"slice_id": key, "lane_id": "wl-demo", "name": key.title()} for key in ("chat", "design")],
                 slice_links={"g1": "chat"})
    assert _run(args) == 0
    output = capsys.readouterr().out
    assert output.index("Direct") < output.index("Second") < output.index("Chat") < output.index("First") < output.index("Design")
    assert _run(args + ["--json"]) == 0
    groups = json.loads(capsys.readouterr().out)
    assert groups["version"] == 7 and groups["slices"][1]["goals"] == []
    assert len(sent) == 3 and all(r["type"] == "work_lanes.show" and r["with_slices"] for r in sent)
