# Schema timing before sealing a release packet

Measure every startup schema step, including index creation, table rebuilds and
backfills. Start with an authorized SQLite online backup or retained stopped
pair that matches the serving prior. Prepare two independent writable copies.
Keep the source snapshot and the release rollback preimage outside both copies.
The approved capture receipt records the method, prior commit, capture time,
snapshot and live paths, and the per-file sizes and digests from `file_state`.

The reviewed packet builder uses `deploy.packet.schema_timing.rehearse` with the
exact prior and candidate, the capture receipt, the ordered schema operations
and their expected catalog and migration checkpoint changes. Run the complete
candidate Store initializer on the control copy. The comparison includes each
database's `user_version`. For a backfill, declare its data checkpoint in the
inventory and provide the corresponding read-only projection. Review an empty
inventory with the same independent initializer.

Write the returned timing receipt to the release evidence directory and bind
its exact file SHA256 in the approved handoff. Before seal, call
`build_packet_section` with those bytes and their approved digest, the reviewed
inventory and scope, the serving prior's activation time, and any prebuild
proofs and artifact bytes. The returned `pentacle.release-schema-timing.v1`
section carries the ordered step IDs, per-step timing and complete initialization
result, raw and canonical receipt digests, and the prebuild proofs. Embed it in
the same packet whose approved digest is checked at apply.

A step that takes more than 20 seconds must be completed outside the restart.
Use a separately coordinated prebuild only for additive, idempotent steps with
proved prior compatibility. Take a fresh clone after prebuild, re-time the step
and the complete inventory, and confirm the final schema matches the original
rehearsal. Each proof binds the retiming receipt and the prior-code compatibility
receipt to their approved artifacts. The packet's apply adapter passes current
schema fingerprints from `readback_fingerprint` to `verify_packet_section`.
The fingerprints cover schema and versions. The two disposable copies carry
the data-checkpoint comparison. A slower incompatible step needs a compatible
migration plan before release admission.
