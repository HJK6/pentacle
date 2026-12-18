BEGIN TRANSACTION;
CREATE TABLE asset_comments (
                    comment_id TEXT NOT NULL PRIMARY KEY,
                    host TEXT NOT NULL,
                    session_name TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    section_id TEXT NOT NULL,
                    block_id TEXT NOT NULL,
                    run_index INTEGER,
                    excerpt TEXT NOT NULL,
                    body TEXT NOT NULL,
                    author TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    resolved INTEGER NOT NULL DEFAULT 0,
                    resolved_by TEXT,
                    resolved_at TEXT,
                    resolution_note TEXT,
                    parent_comment_id TEXT
                );
INSERT INTO "asset_comments" VALUES('e508b95e-b666-4e1f-9ddc-dcf5c4d61e7a','fixture','v2-test','plan','intro','p',NULL,'Review west','phone','operator','2026-12-18T07:24:05.675422Z','2026-12-18T07:24:05.675422Z',0,NULL,NULL,NULL,NULL);
INSERT INTO "asset_comments" VALUES('cec72167-f60f-400b-bc63-63f32483abf4','fixture','v2-test','plan','intro','p',NULL,'Review west','phone','operator','2026-12-18T07:24:05.677399Z','2026-12-18T07:24:05.677399Z',0,NULL,NULL,NULL,NULL);
CREATE TABLE assets (
                    host TEXT NOT NULL,
                    session_name TEXT NOT NULL,
                    stream_id TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    body TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    producer TEXT NOT NULL,
                    read_at TEXT,
                    created_at TEXT,
                    updated_at TEXT, review_status TEXT NOT NULL DEFAULT 'pending_review', spec_id TEXT, revision INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (host, session_name, asset_id)
                );
INSERT INTO "assets" VALUES('fixture','v2-test','fixture:v2-test','plan','Capacity','report','{
  "schema_version": 1,
  "sections": [
    {
      "blocks": [
        {
          "id": "p",
          "runs": [
            "Review ",
            {
              "text": "west",
              "type": "code"
            }
          ],
          "type": "para"
        }
      ],
      "id": "intro",
      "status": "reference",
      "title": "Workers"
    }
  ],
  "title": "Capacity"
}
','[]','fixture:v2-test',NULL,'2026-12-18T07:24:05.670707Z','2026-12-18T07:24:05.670707Z','pending_review','spec_demo__report',1);
INSERT INTO "assets" VALUES('fixture','v2-test','fixture:v2-test','later','Capacity','report','{
  "schema_version": 1,
  "sections": [
    {
      "blocks": [
        {
          "id": "p",
          "runs": [
            "Review ",
            {
              "text": "west",
              "type": "code"
            }
          ],
          "type": "para"
        }
      ],
      "id": "intro",
      "status": "reference",
      "title": "Workers"
    }
  ],
  "title": "Capacity"
}
','[]','fixture:v2-test',NULL,'2026-12-18T07:24:05.687702Z','2026-12-18T07:24:05.687702Z','pending_review','spec_demo__report',1);
CREATE TABLE catalog_owner_transfers (audit_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, request_id TEXT NOT NULL, details TEXT NOT NULL);
CREATE INDEX idx_assets_session_updated ON assets(host, session_name, updated_at DESC);
CREATE INDEX idx_assets_spec_updated ON assets(spec_id, updated_at DESC);
CREATE INDEX idx_assets_spec_asset ON assets(spec_id, asset_id);
CREATE INDEX idx_assets_spec_producer_asset ON assets(spec_id, producer, asset_id);
CREATE INDEX idx_asset_comments_asset ON asset_comments(host, session_name, asset_id, resolved, created_at);
COMMIT;
