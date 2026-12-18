BEGIN TRANSACTION;
CREATE TABLE agent_questions (
                    question_id TEXT NOT NULL PRIMARY KEY,
                    schema_version INTEGER NOT NULL,
                    created_at TEXT,
                    updated_at TEXT,
                    answered_at TEXT,
                    producer_stream_id TEXT,
                    producer_provider TEXT,
                    spec_id TEXT,
                    dedup_key TEXT,
                    notification_id TEXT,
                    state TEXT NOT NULL,
                    envelope TEXT NOT NULL,
                    answer TEXT,
                    producer_session_generation TEXT,
                    snoozed_until TEXT
                );
INSERT INTO "agent_questions" VALUES('q1',1,'2026-12-18T07:24:05.684189Z','2026-12-18T07:24:05.684189Z',NULL,'fixture:v2-test',NULL,'spec_demo__report','dk-q1','a14e4f73-8fda-4451-809b-6a8c99e1c120','open','{"allow_custom":true,"answer":null,"answered_at":null,"body":"The host migration report is ready for review. Open it from this card to read it, then accept it, reject it with a reason, or comment on parts of it and submit that feedback.","card":{"kind":"review","report":{"asset_id":"plan","revision":1,"stream_id":"fixture:v2-test","title":"Host migration report"},"subkind":"report","v":1},"context":null,"created_at":"2026-12-18T07:24:05.684189Z","dedup_key":"dk-q1","options":[{"label":"Accept","value":"accept"},{"label":"Reject","value":"reject"},{"label":"Submit feedback","value":"feedback"}],"producer_session_generation":"51ebf15f7f244e969cb844697728df76","producer_stream_id":"fixture:v2-test","question_id":"q1","response_mode":"single_choice","schema_version":1,"spec_id":"spec_demo__report","title":"Accept the host migration report?","ttl_seconds":null,"updated_at":"2026-12-18T07:24:05.684189Z"}',NULL,'51ebf15f7f244e969cb844697728df76',NULL);
INSERT INTO "agent_questions" VALUES('later',1,'2026-12-18T07:24:05.692180Z','2026-12-18T07:24:05.692180Z',NULL,'fixture:v2-test',NULL,'spec_demo__report','dk-later','f2bdda72-2ef4-4469-81ea-8652e7b93f07','open','{"allow_custom":true,"answer":null,"answered_at":null,"body":"The host migration report is ready for review. Open it from this card to read it, then accept it, reject it with a reason, or comment on parts of it and submit that feedback.","card":{"kind":"review","report":{"asset_id":"later","revision":1,"stream_id":"fixture:v2-test","title":"Host migration report"},"subkind":"report","v":1},"context":null,"created_at":"2026-12-18T07:24:05.692180Z","dedup_key":"dk-later","options":[{"label":"Accept","value":"accept"},{"label":"Reject","value":"reject"},{"label":"Submit feedback","value":"feedback"}],"producer_session_generation":"51ebf15f7f244e969cb844697728df76","producer_stream_id":"fixture:v2-test","question_id":"later","response_mode":"single_choice","schema_version":1,"spec_id":"spec_demo__report","title":"Accept the host migration report?","ttl_seconds":null,"updated_at":"2026-12-18T07:24:05.692180Z"}',NULL,'51ebf15f7f244e969cb844697728df76','2040-01-01T00:00:00Z');
CREATE TABLE notification_markers (
                    marker TEXT NOT NULL PRIMARY KEY,
                    cutoff TEXT,
                    counts TEXT,
                    created_at TEXT
                );
CREATE TABLE notifications (
                    notification_id TEXT NOT NULL PRIMARY KEY,
                    created_at TEXT,
                    updated_at TEXT,
                    producer TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT,
                    dedup_key TEXT,
                    state TEXT NOT NULL,
                    actions TEXT,
                    resolution TEXT,
                    ttl_seconds INTEGER,
                    expires_at TEXT,
                    resolved_at TEXT,
                    answer_to_stream_id TEXT,
                    first_fired_at TEXT,
                    last_fired_at TEXT,
                    firing_count INTEGER,
                    firing_history TEXT,
                    last_resurfaced_at TEXT
                , error_key TEXT, error_context TEXT);
INSERT INTO "notifications" VALUES('a14e4f73-8fda-4451-809b-6a8c99e1c120','2026-12-18T07:24:05.684189Z','2026-12-18T07:24:05.684189Z','agent_question.v1','info','Accept the host migration report?','The host migration report is ready for review. Open it from this card to read it, then accept it, reject it with a reason, or comment on parts of it and submit that feedback.','dk-q1','open','[{"kind": "yes_no", "action_id": "a0", "label": "Accept", "choice": true, "value": {"schema_version": 1, "question_id": "q1", "answer": "accept"}}, {"kind": "yes_no", "action_id": "a1", "label": "Reject", "choice": false, "value": {"schema_version": 1, "question_id": "q1", "answer": "reject"}}, {"kind": "yes_no", "action_id": "a2", "label": "Submit feedback", "choice": false, "value": {"schema_version": 1, "question_id": "q1", "answer": "feedback"}}]',NULL,NULL,NULL,NULL,'fixture:v2-test','2026-12-18T07:24:05.684189Z','2026-12-18T07:24:05.684189Z',1,'["2026-12-18T07:24:05.684189Z"]','2026-12-18T07:24:05.684189Z',NULL,NULL);
INSERT INTO "notifications" VALUES('f2bdda72-2ef4-4469-81ea-8652e7b93f07','2026-12-18T07:24:05.692180Z','2026-12-18T07:24:05.692180Z','agent_question.v1','info','Accept the host migration report?','The host migration report is ready for review. Open it from this card to read it, then accept it, reject it with a reason, or comment on parts of it and submit that feedback.','dk-later','open','[{"kind": "yes_no", "action_id": "a0", "label": "Accept", "choice": true, "value": {"schema_version": 1, "question_id": "later", "answer": "accept"}}, {"kind": "yes_no", "action_id": "a1", "label": "Reject", "choice": false, "value": {"schema_version": 1, "question_id": "later", "answer": "reject"}}, {"kind": "yes_no", "action_id": "a2", "label": "Submit feedback", "choice": false, "value": {"schema_version": 1, "question_id": "later", "answer": "feedback"}}]',NULL,NULL,NULL,NULL,'fixture:v2-test','2026-12-18T07:24:05.692180Z','2026-12-18T07:24:05.692180Z',1,'["2026-12-18T07:24:05.692180Z"]','2026-12-18T07:24:05.692180Z',NULL,NULL);
CREATE UNIQUE INDEX notifications_error_key ON notifications(error_key) WHERE error_key IS NOT NULL;
CREATE UNIQUE INDEX idx_notifications_open_dedup ON notifications(producer, dedup_key) WHERE state='open' AND dedup_key IS NOT NULL;
CREATE INDEX idx_notifications_state ON notifications(state);
CREATE INDEX idx_agent_questions_notification_id ON agent_questions(notification_id);
CREATE INDEX idx_agent_questions_producer_stream ON agent_questions(producer_stream_id);
CREATE INDEX idx_agent_questions_spec_id ON agent_questions(spec_id);
CREATE INDEX idx_agent_questions_state ON agent_questions(state);
CREATE UNIQUE INDEX idx_agent_questions_open_dedup ON agent_questions(dedup_key) WHERE state='open' AND dedup_key IS NOT NULL;
COMMIT;
