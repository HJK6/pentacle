"""A report row's publication identity (report question cards spec, item 2).

``revision`` starts at 1, rises only when the same row is published again, and does not move
when the review status or the read mark is set. A card names one row and one revision.
"""

from __future__ import annotations

import json
import sqlite3

from _shared.assets_store import AssetStore, asset_metadata

BODY = json.dumps({"schema_version": 1, "title": "Migration", "sections": [
    {"id": "s1", "title": "Hosts", "status": "reference", "blocks": [
        {"id": "b1", "type": "para", "runs": [{"type": "text", "text": "The new host replaced the old Mac mini."}]}]}]})
ROW = {"host": "fixture", "session_name": "v2-producer", "stream_id": "fixture:v2-producer"}


def _publish(store, **extra):
    return store.publish_asset(**ROW, title="Migration", content_type="report", body=BODY,
                               asset_id="migration", **extra)


def test_revision_starts_at_one_and_rises_only_on_publish(tmp_path):
    store = AssetStore(tmp_path / "assets.db")
    first = _publish(store)
    assert first["revision"] == 1
    assert asset_metadata(first)["revision"] == 1
    store.set_review_status(host="fixture", session_name="v2-producer", asset_id="migration", review_status="approved")
    store.set_read(host="fixture", session_name="v2-producer", asset_id="migration", read=True)
    assert store.find_assets_by_id("migration")[0]["revision"] == 1
    assert _publish(store)["revision"] == 2
    assert _publish(store)["revision"] == 3


def test_publishing_again_clears_the_comments_of_the_old_publication(tmp_path):
    store = AssetStore(tmp_path / "assets.db")
    _publish(store)
    store.add_comment(host="fixture", session_name="v2-producer", asset_id="migration", section_id="s1",
                      block_id="b1", body="Name the old host", author="operator")
    assert len(store.list_comments(host="fixture", session_name="v2-producer", asset_id="migration")) == 1
    _publish(store)
    assert store.list_comments(host="fixture", session_name="v2-producer", asset_id="migration") == []


def test_v1_unmatched_spec_upsert_preserves_original_row_and_comments(tmp_path):
    store = AssetStore(tmp_path / "assets.db")
    first = _publish(store, spec_id="original", now="2026-01-01T00:00:00Z")
    key = dict(host="fixture", session_name="v2-producer", asset_id="migration")
    store.add_comment(**key, section_id="s1", block_id="b1", body="Name the old host", author="operator")
    before = store.list_comments(**key)
    second = _publish(store, spec_id="other", now="2026-01-02T00:00:00Z")
    assert store.find_assets_by_id("migration") == [second]
    assert second["spec_id"] == "original" and second["revision"] == 2
    assert second["created_at"] == first["created_at"] != second["updated_at"]
    assert len(before) == 1 and store.list_comments(**key) == before


def test_two_publishers_of_one_asset_id_are_two_rows_with_their_own_revisions(tmp_path):
    store = AssetStore(tmp_path / "assets.db")
    _publish(store)
    _publish(store)
    other = store.publish_asset(host="fixture", session_name="v2-other", stream_id="fixture:v2-other", title="Migration",
                                content_type="report", body=BODY, asset_id="migration")
    assert other["revision"] == 1
    assert sorted(r["revision"] for r in store.find_assets_by_id("migration")) == [1, 2]


def test_an_existing_store_gains_revision_one(tmp_path):
    path = tmp_path / "assets.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE assets (host TEXT NOT NULL, session_name TEXT NOT NULL, stream_id TEXT NOT NULL,
        asset_id TEXT NOT NULL, title TEXT NOT NULL, content_type TEXT NOT NULL, body TEXT NOT NULL, tags TEXT NOT NULL,
        producer TEXT NOT NULL, read_at TEXT, created_at TEXT, updated_at TEXT, PRIMARY KEY (host, session_name, asset_id))""")
    conn.execute("INSERT INTO assets VALUES ('fixture','v2-producer','fixture:v2-producer','migration','Migration','report',?,'[]','p',NULL,'t','t')", (BODY,))
    conn.commit()
    conn.close()
    store = AssetStore(path)
    assert store.find_assets_by_id("migration")[0]["revision"] == 1
    assert _publish(store)["revision"] == 2
