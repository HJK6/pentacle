"""An operator's document upload is kept while a message refers to it. Synthetic data only."""
import asyncio

import pytest

import store_attachments as od
from test_managed_attachment_retention import age, path, sweep
from test_managed_attachment_upload import fixture, upload
from test_operator_documents import OPERATOR, PDF


@pytest.fixture(autouse=True)
def documents_on(monkeypatch):
    monkeypatch.setenv(od.SETTING, "1")


def _descriptor(receipt):
    return {"key": receipt["blob_sha"], "mime": receipt["media_type"], "filename": receipt["filename"],
            "size": receipt["bytes"], "upload_id": receipt["upload_id"]}


@pytest.mark.parametrize("referenced_by", ["send receipt", "operator row"])
def test_document_referred_to_by_a_message_is_kept(tmp_path, referenced_by):
    async def run():
        async with fixture(tmp_path) as (blobs, store):
            r = await upload(blobs, PDF, filename="Fixture plan.pdf", auth=OPERATOR)
            # A sweep between the upload and the send's acceptance keeps the fresh upload.
            assert (await sweep(store, tmp_path))["deleted"] == 0
            if referenced_by == "send receipt":
                await store.append_send_receipt(
                    to_stream_id="fixture-host:agent", request_id="doc-send", receipt_id="receipt-doc",
                    state="accepted", wire_text="wire", display_text="", attachments=[_descriptor(r)],
                    delivery="accepted", submission_confirmed=False, optimistic_id="doc-opt")
            else:
                await store.append_session_event("fixture-host:agent", {
                    "stream_id": "fixture-host:agent", "kind": "USER", "text": "", "timestamp": "2026-10-03T00:00:00+00:00",
                    "attachments": [_descriptor(r)], "attachment_count": 1}, identity="doc-row", limit=100)
            await age(store, r, hours=25)
            assert (await sweep(store, tmp_path))["deleted"] == 0
            assert path(tmp_path, r).exists()
    asyncio.run(run())


def test_document_never_sent_is_collected_after_a_day(tmp_path):
    async def run():
        async with fixture(tmp_path) as (blobs, store):
            r = await upload(blobs, PDF, filename="Fixture plan.pdf", auth=OPERATOR)
            await age(store, r, hours=23.5)
            assert (await sweep(store, tmp_path))["deleted"] == 0
            await age(store, r, hours=25)
            assert (await sweep(store, tmp_path))["deleted"] == 1
            assert not path(tmp_path, r).exists()
    asyncio.run(run())
