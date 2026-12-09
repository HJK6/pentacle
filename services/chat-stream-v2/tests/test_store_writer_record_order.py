"""A store call is recorded before its caller resumes, on the writer as on the reader.

Recorder-based tests install their recorder after setup writes; if a setup
write's record lands after its caller resumed, it is counted as a later call.
"""
import asyncio
import time

import store_call_diag
from store import Store


def test_a_call_is_recorded_before_its_caller_resumes(monkeypatch):
    seen = []
    record = store_call_diag.StoreCallDiag.record

    def slow(diag, name, *args):
        time.sleep(0.2)  # A loaded writer thread.
        seen.append(name)
        return record(diag, name, *args)

    monkeypatch.setattr(store_call_diag.StoreCallDiag, "record", slow)

    def write_op(conn):
        return 'written'

    def read_op(conn):
        return 'read'

    async def run():
        store = Store(':memory:')
        store.start()
        try:
            assert await store.submit(write_op) == 'written'
            assert store_call_diag.call_name(write_op) in seen
            assert await store.read(read_op) == 'read'
            assert store_call_diag.call_name(read_op) in seen
        finally:
            store.stop()

    asyncio.run(run())
