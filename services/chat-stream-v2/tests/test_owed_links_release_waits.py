"""Work links on the installed shipment and waiting facts: release outcomes and expected waits together."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from test_assistant_owed import run, owed
from test_assistant_owed_links import final, index, observe, link_notices, links_on  # noqa: F401
from test_owed_followup import setup, tick
from test_assistant_owed_links_repair import play

SHIPPED = 'spec_phone__secret_entry_card'
MOBILE = 'spec_phone__secret_entry_mobile'
WAITING = 'spec_layer6__fewer_wakes'
DUE = 'spec_layer6__comparison'


async def release(h, spec, outcome='deployed', report='report-1', withdraws=None):
    def op(c):
        import release_accountability
        release_accountability.ensure_schema(c)
        entry = {'spec_id': spec, 'outcome': outcome, 'candidate': 'build-90060', 'evidence': ['qa'], 'installed': ['readback'],
                 **({'withdraws': withdraws} if withdraws else {})}
        with c:
            c.execute('INSERT INTO v2_release_outcomes VALUES (?,?,?,?,?,?,?)',
                      (report, spec, 'host:lead', 'g1', outcome, json.dumps(entry), datetime.now(timezone.utc).timestamp()))
    await h.store.submit(op)


async def wait(h, spec, until):
    def op(c):
        with c:
            c.execute("""INSERT OR REPLACE INTO v2_work_item_deferrals(spec_id,until_at,deferred_by,reason,wait_kind,registered_at)
                VALUES (?,?,?,?,'expected',?)""", (spec, until, 'host:lead', 'Thirty-day comparison window', '2026-12-09T00:00:00Z'))
    await h.store.submit(op)


def stamp(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace('+00:00', 'Z')


def test_shipment_proof_and_waits_drive_links_and_queue(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h)
        await observe(h, SHIPPED, 'in_progress'); await observe(h, MOBILE, 'in_progress')
        await observe(h, WAITING, 'blocked'); await observe(h, DUE, 'blocked')
        await wait(h, WAITING, stamp(20)); await wait(h, DUE, stamp(-1))
        work, _ = await final(h, 'card', owes_shipped=[SHIPPED], owes_spec=[MOBILE])
        oid = work['owed_id']
        outcomes = lambda item: {l['spec_id']: l['outcome'] for l in item['links']}
        # The release table exists but holds nothing for the item: shipment is not yet proven.
        await release(h, 'spec_other__item')
        assert outcomes((await owed(h, 'show', owed_id=oid))['item']) == {SHIPPED: 'open', MOBILE: 'open'}
        # Verified deployment before acceptance meets only the shipped link.
        await release(h, SHIPPED, report='report-ship')
        item = (await owed(h, 'show', owed_id=oid))['item']
        assert outcomes(item) == {SHIPPED: 'met', MOBILE: 'open'} and item['progress'] == 'open'
        queue = await owed(h, 'queue')
        rows = {r['spec_id']: r for r in queue['rows']}
        assert (rows[SHIPPED]['group'], rows[SHIPPED]['reason']) == ('attention', 'shipped, closure pending')
        assert rows[WAITING]['group'] == 'waiting' and rows[WAITING]['wait']['state'] == 'waiting'
        assert (rows[DUE]['group'], rows[DUE]['reason']) == ('attention', 'wait due for review')
        await tick(h)
        assert await link_notices(h) == []
        # A withdrawal of the deployment removes the proof again.
        await release(h, SHIPPED, outcome='withdrawn', report='report-withdraw', withdraws='report-ship')
        assert outcomes((await owed(h, 'show', owed_id=oid))['item'])[SHIPPED] == 'open'
        await release(h, SHIPPED, report='report-ship-2')
        await observe(h, MOBILE, 'completed'); await tick(h)
        result, = await link_notices(h)
        assert 'result ready' in result['body'] and SHIPPED in result['body']
    run(tmp_path, body)


def test_waiting_and_parked_links_stay_open_until_the_work_finishes(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h)
        await observe(h, WAITING, 'blocked')
        await wait(h, WAITING, stamp(20))
        work, _ = await final(h, 'layer6', owes_spec=[WAITING])
        assert (await owed(h, 'show', owed_id=work['owed_id']))['item']['progress'] == 'open'
        await tick(h)
        assert await link_notices(h) == []
        assert {p['owed_id']: p['progress'] for p in (await owed(h, 'queue'))['promises']}[work['owed_id']] == 'open'
    run(tmp_path, body)


def test_deployment_and_future_wait_on_the_same_item(tmp_path, links_on):
    """One item carries both facts: Waiting with its reason, review date and shipped marker until review, in the queue
    and the brief, never closure attention early."""
    from test_assistant_owed_links_repair import brief_line
    reason = 'Thirty-day comparison window'

    async def body(h):
        setup(h)
        await index(h)
        await observe(h, WAITING, 'blocked'); await observe(h, MOBILE, 'completed')
        until = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=20)).isoformat().replace('+00:00', 'Z')
        await wait(h, WAITING, until)
        work, _ = await final(h, 'ship', owes_shipped=[WAITING], owes_spec=[MOBILE])
        oid = work['owed_id']

        async def state():
            row = {r['spec_id']: r for r in (await owed(h, 'queue'))['rows']}[WAITING]
            item = (await owed(h, 'show', owed_id=oid))['item']
            return item['progress'], row['group'], row['reason'], row['shipped'], row['wait']

        async def shown(shipped):
            line = await brief_line(h, WAITING)
            assert line.startswith('  waiting ') and until in line and reason in line and (' shipped' in line) == shipped, line
        waiting = {'state': 'waiting', 'until': until, 'reason': reason}
        assert await state() == ('open', 'waiting', None, False, waiting)
        await shown(False)
        await release(h, WAITING, report='report-1')
        assert await state() == ('met', 'waiting', None, True, waiting)
        await shown(True)
        await tick(h)
        assert len(await link_notices(h)) == 1
        # Withdrawn before dispatch: the marker goes, the wait stays, and the queued result is retired undelivered.
        await release(h, WAITING, outcome='withdrawn', report='report-2', withdraws='report-1')
        assert await state() == ('open', 'waiting', None, False, waiting)
        await shown(False)
        assert await play(h) == []
        # Redeployed, the marker returns and the result is delivered once.
        await release(h, WAITING, report='report-3')
        assert await state() == ('met', 'waiting', None, True, waiting)
        await shown(True)
        await tick(h)
        assert len(await play(h)) == 1
        # At review time closure asks for attention; the wait's reason stays in the detail.
        await wait(h, WAITING, stamp(-1))
        progress, group, why, shipped, detail = await state()
        assert (group, why, shipped, detail['state'], detail['reason']) == ('attention', 'wait due for review', True, 'due', reason)
    run(tmp_path, body)


def test_release_record_fault_leaves_closure_unclaimed_and_the_display_available(tmp_path, monkeypatch):
    """The closure marker reads the release record through the same guard as shipment(): a store fault there
    claims no shipment and keeps the queue and the brief Work section available, with the flag off."""
    import sqlite3
    import owed_links
    import release_accountability
    from test_assistant_owed_links_repair import brief_line
    monkeypatch.delenv(owed_links.ENV, raising=False)

    async def body(h):
        await index(h)
        await observe(h, SHIPPED, 'in_progress')
        await release(h, SHIPPED)
        row = {r['spec_id']: r for r in (await owed(h, 'queue'))['rows']}[SHIPPED]
        assert (row['group'], row['reason'], row['shipped']) == ('attention', 'shipped, closure pending', True)

        def fault(conn, spec):
            raise sqlite3.OperationalError('release record unavailable')
        monkeypatch.setattr(release_accountability, 'release_state_conn', fault)
        row = {r['spec_id']: r for r in (await owed(h, 'queue'))['rows']}[SHIPPED]
        assert (row['group'], row['shipped']) == ('active', False)
        assert (await brief_line(h, SHIPPED)).startswith('  active ')
    run(tmp_path, body)
