"""The shared client fixture operator_documents_v1.json is what this daemon does.

Every shape is produced by the real upload, send and echo code; only random
identifiers and times are replaced by fixed placeholders. Rewrite the file
with PENTACLE_WRITE_DOCUMENT_FIXTURE=1 after a deliberate contract change.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

import store_attachments as od
from sessions import VerbError
from test_managed_attachment_upload import fixture as upload_fixture, upload
from test_operator_documents import (
    CSV, CSV_SHA, FIXTURE, OPERATOR, PDF, PDF_SHA, REFUSALS, _comms, _doc, _refusal_rows, _row, _send,
)
from test_send_semantics import HOST, NAME, PNG, SHA

STABLE = {"upload_id": "upload-id-from-daemon", "uploaded_at": "2026-12-23T00:00:00+00:00",
          "credential_id": "fixture-operator", "uploader": "operator:fixture-operator",
          "receipt_id": "receipt-from-daemon"}


def _stable(value, keys=tuple(STABLE)):
    if isinstance(value, dict):
        return {k: (STABLE[k] if k in keys and isinstance(v, str) else _stable(v, keys)) for k, v in value.items()}
    if isinstance(value, list):
        return [_stable(v, keys) for v in value]
    return value


async def _upload_shapes(tmp_path):
    async with upload_fixture(tmp_path / "upload") as (blobs, _persistent):
        request = {"type": "upload_blob_init", "request_id": "doc-upload-1", "size_hint_bytes": len(PDF),
                   "purpose": "chat_attachment", "filename": "Fixture plan.pdf"}
        reply = await upload(blobs, PDF, rid="doc-upload-1", filename="Fixture plan.pdf", auth=OPERATOR)
        empty = await upload(blobs, b"", rid="doc-upload-2", filename="empty.txt", auth=OPERATOR)
        text = await upload(blobs, b"\xff not text", rid="doc-upload-3", filename="notes.txt", auth=OPERATOR)
        kind = await upload(blobs, b"MZ fixture", rid="doc-upload-4", filename="tool.exe", auth=OPERATOR)
    return {"request": request, "reply": _stable(reply),
            "refusals": {"empty": empty["error_code"], "not_text": text["error_code"], "unknown_type": kind["error_code"]}}


async def _send_shapes(tmp_path):
    comms, store, tmux, _ = await _comms(tmp_path / "send")
    try:
        await _row(store, upload_id="up-pdf")
        await _row(store, upload_id="up-csv", sha=CSV_SHA, size=len(CSV), mime="text/csv", filename="parts list.csv")
        shapes = {}
        for name, attachments, caption in (
            ("document", [_doc("up-pdf", mime="application/pdf", filename="Fixture plan.pdf", size=len(PDF))], "Please read"),
            ("mixed", [{"key": SHA, "mime": "image/png", "width": 4, "height": 4, "bytes": len(PNG)},
                       _doc("up-csv", sha=CSV_SHA, mime="text/csv", filename="parts list.csv", size=len(CSV))], ""),
        ):
            request = {"type": "send", "to_stream_id": f"{HOST}:{NAME}", "request_id": f"{name}-send",
                       "optimistic_id": f"{name}-optimistic", "message": caption, "attachments": attachments}
            result = await _send(comms, attachments, request_id=request["request_id"], message=caption,
                                 optimistic_id=request["optimistic_id"])
            wire = tmux.pastes[-1]
            echo = await store.stamp_event_with_send_receipt({"kind": "USER", "stream_id": f"{HOST}:{NAME}", "text": wire})
            row = {k: echo[k] for k in ("kind", "text", "attachments", "attachment_count", "request_id",
                                        "optimistic_id", "receipt_id") if k in echo}
            shapes[name] = {"request": request,
                            "result": _stable({k: result[k] for k in ("delivery", "state", "request_id", "receipt_id") if k in result}, ("receipt_id",)),
                            "operator_row": _stable(row, ("receipt_id",))}
        refusals = {}
        store.stop()
        (tmp_path / "refusals").mkdir()
        comms, store, tmux, _ = await _comms(tmp_path / "refusals")
        await _refusal_rows(store)
        for label, attachments, _code in REFUSALS:
            try:
                await _send(comms, attachments(), request_id="refused-" + label.replace(" ", "-"))
            except VerbError as exc:
                refusals[label] = exc.code
        os.environ[od.SETTING] = "0"
        try:
            await _send(comms, [_doc("up-pdf")], request_id="refused-disabled")
        except VerbError as exc:
            refusals["setting off"] = exc.code
        return shapes, refusals
    finally:
        store.stop()


def _build(tmp_path):
    (tmp_path / "upload").mkdir()
    (tmp_path / "send").mkdir()
    upload_shapes = asyncio.run(_upload_shapes(tmp_path))
    send_shapes, refusals = asyncio.run(_send_shapes(tmp_path))
    current = json.loads(FIXTURE.read_text())
    return {
        "version": 1,
        "ability": {"capability": od.ABILITY, "setting": od.SETTING,
                    "snapshot": {"type": "snapshot", "capabilities": {od.ABILITY: True}}},
        "types": {ext: mime for ext, (mime, _magic) in sorted(__import__("chat_attachment_types").MEDIA_TYPES.items())},
        "limits": {"attachments_per_message": od.MAX_ATTACHMENTS, "bytes_per_file": 25 * 1024 * 1024},
        "upload": upload_shapes,
        "send": send_shapes,
        "send_refusals": refusals,
        "sentences": current["sentences"],
    }


def test_shared_fixture_matches_the_daemon(tmp_path, monkeypatch):
    monkeypatch.setenv(od.SETTING, "1")
    built = _build(tmp_path)
    if os.environ.get("PENTACLE_WRITE_DOCUMENT_FIXTURE") == "1":
        FIXTURE.write_text(json.dumps(built, indent=2, ensure_ascii=False) + "\n")
    assert json.loads(FIXTURE.read_text()) == built
    assert all(od.DOCUMENT_LEAD not in json.dumps(v["operator_row"]) for v in built["send"].values())
