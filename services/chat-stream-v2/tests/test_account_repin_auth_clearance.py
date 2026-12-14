"""A done same-generation relogin clears the auth failure that blocks repin."""
import asyncio

import pytest
from sessions import VerbError
from test_account_repin import host_journey
from test_account_runtime import AUTH


def relogin_request(old,operation_id="relogin-one"):
    return {"action":"relogin","host":old.host,"provider":old.provider,"account":old.alias,
            "login_generation":old.generation,"operation_id":operation_id,"_auth_context":AUTH}


async def failed_then_relogin(tmp_path,monkeypatch,*,relogin=True):
    store,runtime,host,old,request,calls,native,logins,cell,pin=await host_journey(tmp_path,monkeypatch)
    await runtime.record_failure(old,"auth")
    if relogin:
        reply=await runtime.operation(relogin_request(old))
        assert reply["result"]["outcome"]=="healthy" and reply["result"]["relogin_probe"]=="ok"
    return store,runtime,host,old,request,calls


def test_repin_after_same_generation_relogin_clears_the_auth_failure(tmp_path,monkeypatch):
    async def run():
        store,runtime,host,old,request,calls=await failed_then_relogin(tmp_path,monkeypatch)
        try:
            failure=await runtime.run(lambda a:a.conn.execute("SELECT kind FROM v2_account_failures WHERE binding_key=?",(old.key,)).fetchone())
            assert failure["kind"]=="auth"  # the row is never deleted
            result=await runtime.operation(request)
            assert result["result"]["outcome"]=="repinned"
        finally: store.stop()
    asyncio.run(run())


def test_auth_failure_without_relogin_still_refuses(tmp_path,monkeypatch):
    async def run():
        store,runtime,host,old,request,calls=await failed_then_relogin(tmp_path,monkeypatch,relogin=False)
        try:
            with pytest.raises(VerbError): await runtime.operation(request)
            assert "repin" not in calls
        finally: store.stop()
    asyncio.run(run())


def test_relogin_receipt_older_than_a_new_auth_failure_still_refuses(tmp_path,monkeypatch):
    async def run():
        store,runtime,host,old,request,calls=await failed_then_relogin(tmp_path,monkeypatch)
        try:
            await runtime.record_failure(old,"auth")  # advances the health revision past the receipt
            with pytest.raises(VerbError): await runtime.operation(request)
            assert "repin" not in calls
        finally: store.stop()
    asyncio.run(run())


def test_relogin_receipt_of_another_generation_still_refuses(tmp_path,monkeypatch):
    async def run():
        store,runtime,host,old,request,calls=await failed_then_relogin(tmp_path,monkeypatch)
        try:
            other=old.key.rsplit(":",1)[0]+":another-generation"
            def move(a):
                a.conn.execute("UPDATE v2_account_recovery SET binding_key=? WHERE binding_key=?",(other,old.key));a.conn.commit()
            await runtime.run(move)
            with pytest.raises(VerbError): await runtime.operation(request)
            assert "repin" not in calls
        finally: store.stop()
    asyncio.run(run())


def test_failed_relogin_leaves_the_auth_failure_blocking(tmp_path,monkeypatch):
    async def run():
        store,runtime,host,old,request,calls,native,logins,cell,pin=await host_journey(tmp_path,monkeypatch)
        try:
            await runtime.record_failure(old,"auth")
            real=runtime.executor.execute
            async def refuse(account,action,op,generation=None,**kw):
                if action in {"observe-bound","enroll"}: return {"outcome":"provider_auth_failed" if action=="observe-bound" else "human_reseed_required"}
                return await real(account,action,op,generation,**kw)
            monkeypatch.setattr(runtime.executor,"execute",refuse)
            reply=await runtime.operation(relogin_request(old))
            assert reply["result"].get("outcome")!="healthy"
            monkeypatch.setattr(runtime.executor,"execute",real)
            with pytest.raises(VerbError): await runtime.operation(request)
            assert "repin" not in calls
        finally: store.stop()
    asyncio.run(run())
