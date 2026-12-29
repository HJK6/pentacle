"""Composite-owned follow-up records, separate from immutable publications."""
from __future__ import annotations
import json
import logging
import os
import re
import time
import uuid
import unicodedata
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from retention import history_query

log=logging.getLogger('chat_streamd_v2.assistant_owed')
# The only refusals that mean the desk cannot publish right now; a reminder waits on these and nothing else.
DESK_UNAVAILABLE=frozenset({'assistant_publish_provenance_unverified','assistant_composite_projection_unavailable'})

FIELDS = ('owes', 'owes_due', 'owes_spec', 'owes_shipped', 'owes_kind', 'owes_lane', 'closes')
DDL = '''CREATE TABLE IF NOT EXISTS v2_assistant_owed (
 owed_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, label TEXT NOT NULL,
 source_kind TEXT NOT NULL, source_id TEXT NOT NULL, source_ids TEXT NOT NULL,
 opened_by TEXT NOT NULL DEFAULT '', due_at TEXT, spec_id TEXT, lane_id TEXT,
 state TEXT NOT NULL DEFAULT 'open', actor_stream_id TEXT NOT NULL,
 actor_generation TEXT NOT NULL, created_at TEXT NOT NULL, source_at TEXT NOT NULL,
 closed_at TEXT, closed_kind TEXT, closed_ref TEXT, closed_reason TEXT, due_notice_at TEXT)'''


# Delivered owed_due notices whose item still lacks its marker, and open items due without one.
UNMARKED=""" (
    SELECT source_stream_id, episode_id, min(delivered_at) AS first_delivery
    FROM v2_outbound_notices
    WHERE source_stream_id=? AND kind='owed_due' AND delivered_at IS NOT NULL
    GROUP BY source_stream_id, episode_id
) AS d
WHERE o.owed_id=d.episode_id AND o.stream_id=d.source_stream_id AND o.due_notice_at IS NULL
 AND NOT EXISTS (SELECT 1 FROM v2_promise_threads p WHERE p.owed_id=o.owed_id)"""
# A private task reminder never goes to the desk as a due notice; its text is private.
DUE="SELECT * FROM v2_assistant_owed WHERE stream_id=? AND state='open' AND due_at<=? AND due_notice_at IS NULL AND owed_id NOT IN (SELECT owed_id FROM v2_assistant_owed_followup WHERE kind='task') AND owed_id NOT IN (SELECT owed_id FROM v2_promise_threads) ORDER BY due_at LIMIT 100"
# A result or relink prompt has its own episode, link:<owed>:<kind>:<signature>, so the owed-item statements above never
# match it. Delivered prompts whose marker a lost callback never wrote: an index range over prompt episodes only.
LINK_UNMARKED="""SELECT n.notice_id,n.episode_id,n.metadata,n.delivered_at FROM v2_outbound_notices n
 WHERE n.kind='owed_due' AND n.delivered_at IS NOT NULL AND n.source_stream_id=? AND n.episode_id>='link:' AND n.episode_id<'link;'
 AND NOT EXISTS (SELECT 1 FROM v2_assistant_owed_link_notices m WHERE m.episode_id=n.episode_id) LIMIT 1"""
# One prompt has one live notice: a handoff carries a pending one under its original id, and an attempted one stays.
LINK_PENDING="""SELECT 1 FROM v2_outbound_notices WHERE kind='owed_due' AND source_stream_id=? AND episode_id=?
 AND delivered_at IS NULL AND terminal_at IS NULL
 AND ((recipient_stream_id=? AND json_extract(metadata,'$.generation')=?)
  OR attempts>0 OR lease_owner IS NOT NULL OR COALESCE(last_error,'')='submission_proof_pending' OR proof_binding IS NOT NULL) LIMIT 1"""
PENDING_OCCURRENCE="""SELECT 1 FROM v2_outbound_notices WHERE kind='owed_due' AND source_stream_id=? AND episode_id=?
 AND json_extract(metadata,'$.followup')=1 AND json_extract(metadata,'$.revision')=? AND json_extract(metadata,'$.occurrence')=?
 AND delivered_at IS NULL AND terminal_at IS NULL
 AND ((recipient_stream_id=? AND json_extract(metadata,'$.generation')=?)
  OR attempts>0 OR lease_owner IS NOT NULL OR COALESCE(last_error,'')='submission_proof_pending' OR proof_binding IS NOT NULL) LIMIT 1"""
PENDING_DUE="""SELECT 1 FROM v2_outbound_notices WHERE kind='owed_due' AND source_stream_id=? AND episode_id=?
 AND recipient_stream_id=? AND json_extract(metadata,'$.generation')=? AND delivered_at IS NULL AND terminal_at IS NULL LIMIT 1"""


def initialize(conn):
    conn.execute(DDL)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_assistant_owed_open ON v2_assistant_owed(stream_id,state,due_at)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_assistant_owed_publication ON v2_assistant_owed(opened_by,closed_ref)')
    import owed_followup
    owed_followup.initialize(conn)
    import owed_links
    owed_links.initialize(conn)
    import thread_promises
    thread_promises.initialize(conn)


def stamp(now=None):
    return datetime.fromtimestamp(time.time() if now is None else now,timezone.utc).isoformat(timespec='microseconds').replace('+00:00','Z')


def instant(value):
    if not isinstance(value,str): raise ValueError('assistant_owed_due_invalid')
    try:
        d=datetime.fromisoformat(value.replace('Z','+00:00'))
        if d.tzinfo is None: raise ValueError()
        return d.astimezone(timezone.utc)
    except ValueError as exc: raise ValueError('assistant_owed_due_invalid') from exc


def due(value,now,*,past=False):
    if value is None:return None
    match=re.fullmatch(r'\+(\d+)([mhd])',value) if isinstance(value,str) else None
    d=(instant(now)+timedelta(seconds=int(match[1])*{'m':60,'h':3600,'d':86400}[match[2]])) if match else instant(value)
    if not past and d<=instant(now):raise ValueError('assistant_owed_due_invalid')
    return d.isoformat(timespec='microseconds').replace('+00:00','Z')


def text(value,minimum=1,maximum=160):
    if (not isinstance(value,str) or not minimum<=len(value.strip())<=maximum
            or any(unicodedata.category(c).startswith('C') for c in value)):
        raise ValueError('assistant_owed_text_invalid')
    return value.strip()


def rowdict(row):
    if row is None:raise ValueError('assistant_owed_not_found')
    d=dict(row);d['source_ids']=json.loads(d['source_ids']);return d


def get(conn,stream,oid):
    return rowdict(conn.execute('SELECT * FROM v2_assistant_owed WHERE stream_id=? AND owed_id=?',(stream,oid)).fetchone())


def route(conn,stream,source):
    return history_query(conn,'SELECT * FROM v2_assistant_composite_routes WHERE stream_id=? AND input_identity=? LIMIT 1',(stream,source)).fetchone()


def operator_route(conn,stream,source):
    r=route(conn,stream,source)
    return bool(r and str(r['actor_stream_id'] or '').startswith('operator:') and not json.loads(r['route_json'] or '{}').get('desk_dispatch'))


def publication(conn,stream,key):
    r=conn.execute('SELECT * FROM v2_assistant_composite_publications WHERE stream_id=? AND publication_key=?',(stream,key)).fetchone()
    if r is None:raise ValueError('assistant_owed_source_invalid')
    return dict(r)


def source(conn,stream,kind,key):
    if kind=='message':
        r=route(conn,stream,key)
        if not operator_route(conn,stream,key):raise ValueError('assistant_owed_source_invalid')
        return dict(r)
    if kind=='publication':return publication(conn,stream,key)
    raise ValueError('assistant_owed_source_invalid')


def publication_inputs(conn,stream,key):
    """Every operator input a publication answered — for a combined
    acknowledgment or final, all members sharing its one event — so an owed item
    opened on that key refers to the full set. None if no such
    publication exists."""
    row=conn.execute('SELECT event_id FROM v2_assistant_composite_publications WHERE stream_id=? AND publication_key=?',(stream,key)).fetchone()
    if row is None:return None
    return sorted({r[0] for r in conn.execute(
        'SELECT reply_to_message_id FROM v2_assistant_composite_publications '
        'WHERE stream_id=? AND event_id=? AND reply_to_message_id IS NOT NULL',(stream,row['event_id'])).fetchall()})


def opening_stream(conn, item):
    # V2 retains its native publication and inputs. The composite owns the due scan.
    import thread_promises
    row = thread_promises.binding(conn, item["owed_id"])
    if row:
        publication_row = conn.execute("""SELECT stream_id FROM v2_assistant_composite_publications
            WHERE publication_key=? AND event_id=?""", (item["opened_by"], row["opening_event"])).fetchone()
        if row["home"]:  # A promise that came home from a finished thread keeps its original publication.
            return publication_row[0] if publication_row else item["stream_id"]
        if not publication_row:
            raise ValueError("assistant_owed_source_invalid")
        if publication_row[0] not in (item["stream_id"], "thread:" + row["thread_id"]):
            if not conn.execute("""SELECT 1 FROM v2_thread_chats c JOIN v2_promise_actions a
                ON a.thread_id=c.thread_id AND a.actor=c.stream_id AND a.generation=c.generation
                WHERE a.stream_id=? AND a.event_id=? AND a.publication_key=? AND c.stream_id=?""",
                (item["stream_id"], row["opening_event"], item["opened_by"], publication_row[0])).fetchone():
                raise ValueError("assistant_owed_source_invalid")
        return publication_row[0]
    return item["stream_id"]


def open_item(conn,stream,args,actor,generation,now,*,opened_by='',source_ids=None,followup=True,threaded=False,source_stream=None):
    label=text(args.get('label'))
    if bool(args.get('message_id'))==bool(args.get('publication_key')):raise ValueError('assistant_owed_source_invalid')
    kind='message' if args.get('message_id') else 'publication';key=args.get('message_id') or args.get('publication_key')
    src=source(conn,source_stream or stream,kind,key)
    if args.get('spec_id') is not None and args.get('lane_id') is not None:raise ValueError('assistant_owed_target_invalid')
    import owed_links
    lane=text(args['lane_id']) if args.get('lane_id') is not None else None
    declared=None
    # A private task reminder is never work; every other opening is classified once enforcement is on.
    if followup and owed_links.enabled():
        declared=owed_links.declaration(args.get('spec_id'),args.get('shipped_spec_id'),args.get('commitment'),lane)
        spec=declared['links'][0][0] if len(declared['links'])==1 else None
    else:
        spec=owed_links.legacy_request(args.get('spec_id'),args.get('shipped_spec_id'),args.get('commitment'))
        spec=text(spec) if spec is not None else None
    if not opened_by:
        prior=conn.execute('SELECT * FROM v2_assistant_owed WHERE stream_id=? AND source_kind=? AND source_id=? AND label=? ORDER BY created_at LIMIT 1',(stream,kind,key,label)).fetchone()
        if prior:
            work=owed_links.work_row(conn,prior['owed_id'])
            # Compared with the immutable classified opening even after a rollback; legacy rows keep their old recovery.
            if work and work['origin']=='opening':
                try:asked=declared or owed_links.declaration(args.get('spec_id'),args.get('shipped_spec_id'),args.get('commitment'),lane)
                except ValueError:asked=None
                if asked is None or owed_links.canonical(asked)!=work['declared_json']:
                    raise ValueError('assistant_owed_conflict: this promise was opened with other links; use owed relink for a recorded correction')
            return rowdict(prior)
    if not threaded:
        import home_handover
        payload = json.loads(src["canonical_payload_json"]) if kind == "publication" else {}
        ref = payload.get("ref") or payload.get("_home_work_source")
        home_handover.require_sources(conn, stream, source_ids or ([key] if kind == "message" else []), ref=ref)
    deadline=due(args.get('due'),now)
    oid='owed-'+uuid.uuid4().hex[:12]
    conn.execute('INSERT INTO v2_assistant_owed(owed_id,stream_id,label,source_kind,source_id,source_ids,opened_by,due_at,spec_id,lane_id,actor_stream_id,actor_generation,created_at,source_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (oid,stream,label,kind,key,json.dumps(source_ids or ([key] if kind=='message' else [])),opened_by,deadline,spec,lane,actor or '',generation or '',now,src['created_at']))
    if declared:owed_links.record_opening(conn,stream,oid,declared,opened_by or f'{kind}:{key}',now)
    if followup and not threaded:
        import owed_followup
        owed_followup.open_promise(conn,stream,oid,args,instant(now))
    return get(conn,stream,oid)


def close_item(conn,stream,oid,kind,ref,reason,now,*,direct_result=False,evidence_stream=None,
               allow_legacy_lane_card=False):
    import thread_promises
    item=get(conn,stream,oid)
    if item['state']!='open':raise ValueError('assistant_owed_not_open')
    import owed_followup
    task=owed_followup.kind_of(conn,oid)=='task'
    # A task reminder closes only on the user's own done or cancel; delivery, a desk void or reading a nudge never completes it.
    if task!=(kind in {'done','cancelled'}):raise ValueError('assistant_owed_task_close_invalid')
    import owed_links
    # Classified work keeps these rules after a rollback too: no reason-only void, and delivery only once every link is met.
    promise = thread_promises.binding(conn,oid)
    if direct_result and (not promise or kind != 'delivered'):
        raise ValueError('assistant_owed_evidence_invalid')
    if promise and not direct_result:
        raise ValueError('thread_promise_direct_required')
    if kind=='void':owed_links.refuse_void(conn,oid);reason=text(reason,20,300);ref=''
    elif kind=='delivered':
        evidence=publication(conn,evidence_stream or stream,ref)
        if instant(evidence['created_at'])<=instant(item['source_at']):raise ValueError('assistant_owed_evidence_invalid')
        legacy_card = (allow_legacy_lane_card and not owed_links.work_row(conn,oid)
                       and evidence.get("publish_kind") == "lane_update" and not item['opened_by'])
        if not direct_result and not legacy_card and not delivering(conn,stream,item,evidence):
            raise ValueError('assistant_owed_evidence_invalid: cite a later delivering final or result note, not the opening or an acknowledgment')
        if not direct_result:owed_links.require_met(conn,oid)
    elif kind in {'withdrawn','superseded','done','cancelled'}:
        evidence=source(conn,evidence_stream or stream,'message',ref)
        anchor = publication(conn,opening_stream(conn,item),item['opened_by'])['created_at'] if item['opened_by'] and not task else item['source_at']
        if instant(evidence['created_at'])<=instant(anchor):raise ValueError('assistant_owed_evidence_invalid')
    else:raise ValueError('assistant_owed_evidence_invalid')
    if promise:
        from thread_promise_notices import retire_unclaimed
        retire_unclaimed(conn,stream,oid,promise["revision"],now)
    conn.execute("UPDATE v2_assistant_owed SET state='closed',closed_at=?,closed_kind=?,closed_ref=?,closed_reason=? WHERE owed_id=?",(now,kind,ref,reason,oid))
    return get(conn,stream,oid)


def delivering(conn,stream,item,evidence):
    """The inline --closes rule for a cited prior publication: a final or a proactive result note, never the opening.

    The opening is its whole event: a batched final stores one key per answered input, and none of them proves delivery."""
    opening=[k for k in (item['opened_by'],item['source_id'] if item['source_kind']=='publication' else None) if k]
    if evidence['publication_key'] in opening:return False
    if opening and conn.execute('SELECT 1 FROM v2_assistant_composite_publications WHERE stream_id=? AND event_id=? AND publication_key IN ('
                                +','.join('?'*len(opening))+') LIMIT 1',(stream,evidence['event_id'],*opening)).fetchone():return False
    if item['opened_by'] and conn.execute(
            'SELECT 1 FROM v2_assistant_composite_publications WHERE stream_id=? AND publication_key=? AND event_id>=?',
            (stream,item['opened_by'],evidence['event_id'])).fetchone():return False
    payload=json.loads(evidence['canonical_payload_json'] or '{}')
    return (payload.get('publish_kind')=='prose' and payload.get('response_state')=='final'
            or not payload.get('dispatch_id') and payload.get('note_type')=='result')


def publication_effects(conn,stream,key,payload,flags,actor,generation,*,duplicate=False,primary=False,owes_supported=False):
    """Called after publication's duplicate lookup, within its write transaction."""
    opened=conn.execute('SELECT * FROM v2_assistant_owed WHERE stream_id=? AND opened_by=?',(stream,key)).fetchone()
    closed=[r[0] for r in conn.execute("SELECT owed_id FROM v2_assistant_owed WHERE stream_id=? AND closed_ref=? AND closed_kind='delivered' ORDER BY owed_id",(stream,key))]
    if duplicate:
        if flags:
            expected=None if not opened else dict(opened)
            label=flags.get('owes')
            replay_closes=flags.get('closes',[])
            if (not isinstance(replay_closes,list) or any(not isinstance(i,str) for i in replay_closes)
                    or ('owes' in flags and label is None)
                    or (expected and label in (None,'none'))
                    or (label not in (None,'none') and (not expected or text(label)!=expected['label']))
                    or sorted(set(replay_closes))!=closed):
                raise ValueError('assistant_publish_conflict')
            if expected and label is not None:
                if (due(flags.get('owes_due'),expected['created_at'],past=True)!=expected['due_at']
                    or flags.get('owes_lane')!=expected['lane_id'] or not same_targets(conn,expected,flags)):
                    raise ValueError('assistant_publish_conflict')
            elif any(flags.get(f) is not None for f in ('owes_due','owes_spec','owes_shipped','owes_kind','owes_lane')):
                raise ValueError('assistant_publish_conflict')
        return {'owed_id':opened['owed_id'] if opened else None,'closed_owed_ids':closed}
    if 'owes' in flags and flags['owes'] != 'none':text(flags['owes'])
    final=payload.get('publish_kind')=='prose' and payload.get('response_state')=='final'
    head=payload.get('reply_to_message_id');ids=payload.get('reply_to_message_ids') or ([head] if head else [])
    import thread_promises
    direct_mode = primary and (thread_promises.enabled() or thread_promises.cutover(conn,stream))
    required=(not direct_mode and payload.get('dispatch_id') and final and ids
              and all(operator_route(conn,stream,i) for i in ids))
    setting = os.environ.get('PENTACLE_ASSISTANT_OWES_REQUIRED')
    enforce = (primary and owes_supported) if setting is None else setting.lower() in {'1','true','yes','on'}
    if required and enforce and 'owes' not in flags:
        raise ValueError('assistant_publish_owes_required: use --owes none or --owes "<label>"')
    if any(flags.get(f) is not None for f in ('owes_due','owes_spec','owes_shipped','owes_kind','owes_lane')) and flags.get('owes') in (None,'none'):
        raise ValueError('assistant_owed_target_invalid')
    now=publication(conn,stream,key)['created_at']
    oid=None
    if flags.get('owes') not in (None,'none'):
        if payload.get('dispatch_id') and not final:
            raise ValueError('assistant_owed_publication_invalid: acknowledge without owed flags, '
                             'then open against the acknowledgment key, or use a final with --owes')
        args={'label':flags['owes'],'due':flags.get('owes_due'),'spec_id':flags.get('owes_spec'),'lane_id':flags.get('owes_lane'),
              'shipped_spec_id':flags.get('owes_shipped'),'commitment':flags.get('owes_kind')}
        args['message_id' if head else 'publication_key']=head or key
        oid=open_item(conn,stream,args,actor,generation,now,opened_by=key,source_ids=ids)['owed_id']
    closes=flags.get('closes',[])
    if not isinstance(closes,list) or any(not isinstance(i,str) for i in closes):raise ValueError('assistant_owed_not_found')
    if closes and not (final or not payload.get('dispatch_id') and payload.get('note_type')=='result'):
        raise ValueError('assistant_owed_publication_invalid')
    for i in sorted(set(closes)):close_item(conn,stream,i,'delivered',key,None,now)
    return {'owed_id':oid,'closed_owed_ids':sorted(set(closes))}


def same_targets(conn,expected,flags):
    """A retry names the opening's exact targets: its recorded declaration, else the legacy single spec."""
    import owed_links
    work=owed_links.work_row(conn,expected['owed_id'])
    if work and work['origin']=='opening':
        try:declared=owed_links.declaration(flags.get('owes_spec'),flags.get('owes_shipped'),flags.get('owes_kind'),flags.get('owes_lane'))
        except ValueError:return False
        return owed_links.canonical(declared)==work['declared_json']
    try:spec=owed_links.legacy_request(flags.get('owes_spec'),flags.get('owes_shipped'),flags.get('owes_kind'))
    except ValueError:return False
    return spec==expected['spec_id']


class OwedItems:
    def __init__(self,composite):self.composite=composite;self.store=composite.store;self.server=None;self.outbound=None;self.clock=time.time;self.faults={};self.link_cursor=''
    def binding(self,conn):
        from store_assistant_binding import _binding_conn
        return _binding_conn(conn,self.composite._env_binding(),name=self.composite.config.name,include_target=False)
    def authorize(self,conn,auth,write):
        if auth.get('scoped_principal') or auth.get('dot_principal'):raise ValueError('assistant_owed_unauthorized')
        if auth.get('operator_authenticated') is True and str(auth.get('operator_principal') or '').startswith('operator:'):return
        actor=auth.get('stream_id');generation=auth.get('session_generation')
        if not auth.get('token_verified') or auth.get('scoped_principal') or auth.get('dot_principal'):raise ValueError('assistant_owed_unauthorized')
        from store_routing import _assistant_actor_conn
        _assistant_actor_conn(conn,actor,generation)
        binding=self.binding(conn)
        if binding.get('stream_id')==actor and binding.get('generation')==generation:return
        rulings=getattr(self.server,'lane_rulings',None)
        if not write and rulings:
            advisor=rulings.binding_conn(conn)
            if advisor.get('state') in {'ready','same_primary'} and advisor.get('stream_id')==actor and advisor.get('generation')==generation:return
        raise ValueError('assistant_owed_unauthorized')
    def home_scope(self, conn, auth):
        """A bulk desk read may include only the current verified private destination."""
        import thread_promises
        stream = self.composite.config.stream_id
        if auth.get("operator_authenticated"):
            return thread_promises.operator_home(conn, self.composite, auth)
        if not auth.get("token_verified") or auth.get("scoped_principal") or auth.get("dot_principal"):
            return None
        desk = self.binding(conn)
        if (auth.get("stream_id"), auth.get("session_generation")) != (desk["stream_id"], desk["generation"]):
            return None
        row = conn.execute("""SELECT p.thread_id FROM v2_promise_threads p
            JOIN v2_assistant_owed o USING(owed_id) WHERE p.home=1 AND o.stream_id=? LIMIT 1""",
            (stream,)).fetchone()
        if row and thread_promises.home(conn, stream, row[0]) == row[0]:
            from store_routing import _assistant_actor_conn
            _assistant_actor_conn(conn, desk["stream_id"], desk["generation"])
            return row[0]
        return None

    def ordinary_handler(self, conn, auth, oid):
        import thread_direct, thread_promises
        if not (oid and auth.get("token_verified") is True) or auth.get("dot_principal") or auth.get("scoped_principal"):
            return False
        row = thread_promises.binding(conn, oid)
        if not row or row["home"] or thread_direct.audience(conn, row["thread_id"]) is not None:
            return False
        actor, generation = auth.get("stream_id"), auth.get("session_generation")
        return thread_promises.handler(conn, actor, generation, row["thread_id"])

    def visible(self,conn,auth,oid):
        import thread_promises
        row=thread_promises.binding(conn,oid)
        if not row:return True
        stream=self.composite.config.stream_id
        if auth.get("operator_authenticated"):
            home = thread_promises.operator_home(conn, self.composite, auth)
            if not row["home"]:
                import thread_direct
                return bool(home and home != row["thread_id"] and thread_direct.audience(conn, row["thread_id"]) is None)
            return home == row["thread_id"]
        return bool(row["home"] and self.home_scope(conn, auth) == row["thread_id"])
    async def questions(self):
        """Open operator question counts per spec from the reader the brief uses, or None when it is unavailable."""
        import owed_links
        return await owed_links.question_counts(self.store,self.composite,getattr(self.server,'notify',None))
    async def request(self,action,args,auth):
        stream=self.composite.config.stream_id
        if action=="checkins":
            from thread_promises import checkins
            return await self.store.read_feature(lambda conn:checkins(conn,self.composite,auth,args))
        if action=='queue':
            asked=await self.questions()
            def read(conn):
                import owed_links
                self.authorize(conn,auth,False)
                home = self.home_scope(conn, auth)
                result=owed_links.queue_conn(conn,stream,self.stamp(),questions=asked,home=home)
                if args.get('group'):result['rows']=[r for r in result['rows'] if r['group']==args['group']]
                return dict(result,promises=owed_links.promise_groups(conn,stream,home=home))
            return await self.store.read_feature(read)
        def op(conn):
            conn.execute('BEGIN IMMEDIATE')
            try:
                import owed_followup,owed_links
                now=self.stamp();nowdt=instant(now)
                import thread_promises
                oid=args.get('owed_id')
                tracked = oid and thread_promises.binding(conn, oid)
                from assistant_composite import primary_assistant_name
                primary = self.composite.config.name == primary_assistant_name()
                active = primary and (thread_promises.enabled() or thread_promises.cutover(conn, stream))
                task = isinstance(oid, str) and owed_followup.kind_of(conn, oid) == "task"
                import thread_duties
                duty = isinstance(oid, str) and thread_duties.is_item(conn, stream, oid)
                refuses = (action == "open" and active or action in {"close", "relink"} and (tracked or active) and not task and not duty
                           or action in owed_followup.ACTIONS and tracked)
                if refuses:
                    raise ValueError("thread_promise_direct_required")
                if not (action == "show" and self.ordinary_handler(conn, auth, oid)):
                    self.authorize(conn,auth,action in {'open','close','relink','reconcile'}|set(owed_followup.ACTIONS))
                    if oid and not self.visible(conn,auth,oid):
                        raise ValueError("assistant_owed_not_found")
                if action=='reconcile':
                    if not primary:
                        raise ValueError("assistant_owed_unauthorized")
                    from thread_promise_migration import reconcile
                    result=reconcile(conn,stream,args,auth,self.binding(conn),now,
                                     getattr(self.composite,"thread_ledger",None))
                elif action=='open':
                    src_ids=publication_inputs(conn,stream,args['publication_key']) if args.get('publication_key') else None
                    result={'item':open_item(conn,stream,args,auth.get('stream_id'),auth.get('session_generation'),now,source_ids=src_ids)}
                elif action=='close':
                    options=[(k,args[k]) for k in ('delivered_by','withdrawn_by','superseded_by','void') if args.get(k)]
                    if len(options)!=1:raise ValueError('assistant_owed_evidence_invalid')
                    k,ref=options[0];kind={'delivered_by':'delivered','withdrawn_by':'withdrawn','superseded_by':'superseded','void':'void'}[k]
                    result={'item':close_item(conn,stream,oid,kind,ref,args.get('reason'),now,
                                              allow_legacy_lane_card=not active)}
                elif action=='remind':result={'item':owed_followup.attach(conn,owed_followup.remind(conn,stream,args,auth.get('stream_id'),auth.get('session_generation'),now,nowdt))}
                elif action in owed_followup.ACTIONS:result={'item':owed_followup.attach(conn,owed_followup.act(conn,stream,action,args,now,nowdt,direct_promises=active))}
                elif action=='relink':
                    item=get(conn,stream,args.get('owed_id'))
                    owed_links.relink(conn,stream,item,args,auth.get('stream_id') or auth.get('operator_principal'),now)
                    result={'item':self.shown(conn,get(conn,stream,item['owed_id'])),'history':owed_links.history(conn,item['owed_id'])}
                elif action=='show':
                    item=get(conn,stream,args.get('owed_id'))
                    if duty:
                        conn.commit();return {'item':self.shown(conn,item),'source_text':item['label']}
                    src=source(conn,opening_stream(conn,item),item['source_kind'],item['source_id'])
                    body=src.get('body') if item['source_kind']=='message' else json.loads(src['canonical_payload_json']).get('message','')
                    result={'item':self.shown(conn,item),'source_text':body}
                    if owed_links.work_row(conn,item['owed_id']):result['history']=owed_links.history(conn,item['owed_id'])
                elif action=='list':
                    where="state='open'";params=[stream]
                    if args.get('void'):where="closed_kind='void'"
                    elif args.get('closed'):where="state='closed' AND closed_kind<>'void'"
                    if args.get('since'):
                        cutoff=due(args['since'],now,past=True);where+=' AND closed_at>=?';params.append(cutoff)
                    rows=conn.execute('SELECT * FROM v2_assistant_owed WHERE stream_id=? AND '+where+' ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END,due_at,created_at,owed_id',params)
                    result={'items':[self.shown(conn,rowdict(r)) for r in rows if self.visible(conn,auth,r['owed_id'])]}
                else:raise ValueError('assistant_owed_action_invalid')
                conn.commit();return result
            except ValueError as exc:
                conn.rollback()
                from thread_promise_refusals import DIRECT_REQUIRED, record
                if str(exc) == DIRECT_REQUIRED:
                    record(conn, self, "assistant.owed." + action, args, auth, exc)
                raise
            except BaseException:conn.rollback();raise
        from thread_promise_notices import writer
        async with writer(self.store):
            return await self.store.submit(op)
    def shown(self,conn,item):
        """An item with its follow-up and, once classified, its commitment, links and derived progress."""
        import owed_followup,owed_links
        import thread_promises
        p=thread_promises.binding(conn,item["owed_id"])
        if p:
            item.update(thread_id=p["thread_id"],revision=p["revision"],current_key=p["current_key"],
                        opening_event=p["opening_event"],original_due=p["original_due"],
                        overdue=item["state"]=="open" and item["due_at"]<=self.stamp())
        elif item['source_kind']=='thread':
            import thread_duties
            item['thread_id'],item['work']=thread_duties.split(item['source_id'])
            item['command']=thread_duties.command(conn,item)
        item=owed_followup.attach(conn,item)
        return owed_links.attach(conn,item) if owed_links.work_row(conn,item['owed_id']) else item

    def attach(self,outbound):
        self.outbound=outbound
        if self not in outbound.owed:outbound.owed.append(self)
        # One dispatcher handles multiple composites through each row's source stream.
        outbound.register_kind('owed_due',guard=self.dispatch_guard,on_delivered=self.dispatch_delivered,lock_factory=self.delivery_locks)
    def owner(self,row):
        return next((x for x in self.outbound.owed if x.composite.config.stream_id==row['source_stream_id']),None)
    async def dispatch_guard(self,row):
        from outbound_notices import NoticeDecision
        owner=self.owner(row)
        return await owner.guard(row) if owner else NoticeDecision.terminal('assistant_owed_unavailable','composite unavailable')
    async def dispatch_delivered(self,row):
        owner=self.owner(row)
        if owner:await owner.delivered(row)
    @asynccontextmanager
    async def delivery_locks(self,row):
        meta = row.get("metadata") or {}
        if isinstance(meta, str):
            meta = json.loads(meta)
        if meta.get("promise_revision"):
            # Promise input takes graph then routing at before_body, like reparent.
            yield
            return
        async with self.store.routing_integrity_lifecycle_lock(row['recipient_stream_id']):yield
    def stamp(self):return stamp() if self.clock is time.time else stamp(self.clock())
    def followup_notice(self,conn,row,target,generation,occurrence,revision,label):
        """Queue one internal follow-up for the current desk. Identity: reminder, schedule revision, occurrence, recipient."""
        from store_routing import _insert_outbound_notice_conn
        from outbound_notices import ensure_notice_marker
        stream=self.composite.config.stream_id
        nid=f"owed_due:{row['owed_id']}:r{revision}:o{occurrence}:{target}:{generation}"
        # One occurrence has one live notice: a handoff carries the pending one under its original id, and an
        # attempted one stays until the queue reconciles it. Neither is answered with a second notice.
        if conn.execute(PENDING_OCCURRENCE,(stream,row['owed_id'],revision,str(occurrence),target,generation)).fetchone():return
        body=f"Owed item follow-up {occurrence}: {row['owed_id']}\n{row['label']}\nDue: {row['due_at']}\nSource: {row['source_id']}"
        _insert_outbound_notice_conn(conn,notice_id=nid,kind='owed_due',dedupe_key=nid,recipient_stream_id=target,tell_id=nid,
            body=ensure_notice_marker(nid,body),source_stream_id=stream,episode_id=row['owed_id'],
            metadata={'owed_id':row['owed_id'],'generation':generation,'followup':1,'revision':revision,'occurrence':str(occurrence)})
    def link_prompts(self,conn,stream,target,generation):
        """Queue each due result or relink prompt in this tick's page for the current desk through the owed_due kind;
        enforcement only. Returns the cursor for the next page."""
        import owed_links
        from store_routing import _insert_outbound_notice_conn
        from outbound_notices import ensure_notice_marker
        # Outbox completion is durable before its callback; recover that crash gap first.
        for n in conn.execute(LINK_UNMARKED.replace(' LIMIT 1',''),(stream,)).fetchall():
            owed_links.mark_delivered(conn,n['episode_id'],json.loads(n['metadata']),n['notice_id'],n['delivered_at'])
        if not (owed_links.enabled() and target and generation):return self.link_cursor
        due,cursor=owed_links.prompt_page(conn,stream,self.link_cursor)
        for prompt in due:
            if conn.execute(LINK_PENDING,(stream,prompt['episode'],target,generation)).fetchone():continue
            # A notice retired as stale at dispatch leaves the condition free to recur under the next identity.
            base=nid=f"owed_{prompt['kind']}:{prompt['owed_id']}:{prompt['signature']}:{target}:{generation}";retry=0
            while (prior:=conn.execute('SELECT terminal_at,delivered_at FROM v2_outbound_notices WHERE notice_id=?',(nid,)).fetchone()) and prior['terminal_at'] and not prior['delivered_at']:
                retry+=1;nid=f'{base}:r{retry}'
            _insert_outbound_notice_conn(conn,notice_id=nid,kind='owed_due',dedupe_key=nid,recipient_stream_id=target,tell_id=nid,
                body=ensure_notice_marker(nid,owed_links.prompt_body(prompt)),source_stream_id=stream,episode_id=prompt['episode'],
                metadata={'owed_id':prompt['owed_id'],'generation':generation,'link_notice':prompt['kind'],'signature':prompt['signature']})
        return cursor
    def settle(self,conn,notice,delivered_at):
        """Record one delivered follow-up. Only the current schedule revision advances; any other lands as a stale receipt."""
        import owed_followup as fup
        meta=notice['metadata'];meta=json.loads(meta) if isinstance(meta,str) else meta
        oid,rev,occ=meta['owed_id'],int(meta['revision']),str(meta['occurrence']);key=f'{oid}:{rev}:{occ}'
        if conn.execute('SELECT 1 FROM v2_assistant_owed_receipt WHERE notice_key=?',(key,)).fetchone():return
        f=fup.row(conn,oid);item=conn.execute("SELECT state FROM v2_assistant_owed WHERE owed_id=?",(oid,)).fetchone()
        current=bool(f and item and item['state']=='open' and f['revision']==rev and f['state']=='active' and f['sent']+1==int(occ))
        conn.execute('INSERT INTO v2_assistant_owed_receipt(notice_key,owed_id,revision,occurrence,recipient,kind,state,due_at,delivered_at) VALUES(?,?,?,?,?,?,?,?,?)',
            (key,oid,rev,occ,notice['recipient_stream_id'],'promise','delivered' if current else 'stale',f['next_at'] if f else None,delivered_at))
        if current:
            after=dict(f,sent=f['sent']+1)
            nxt=fup.iso(instant(delivered_at)+timedelta(seconds=f['interval_s'])) if fup.remaining(after) else None
            conn.execute('UPDATE v2_assistant_owed_followup SET sent=?,last_sent_at=?,next_at=?,updated_at=? WHERE owed_id=?',(after['sent'],delivered_at,nxt,delivered_at,oid))
    def fault(self,f,exc):
        """Report a reminder that cannot be processed, once per schedule revision; the others carry on."""
        key=(f['owed_id'],f['revision'])
        if key not in self.faults:
            self.faults[key]=str(exc).split(':',1)[0]
            log.error('subsystem=assistant_owed action=followup_failed owed_id=%s revision %s error=%s',f['owed_id'],f['revision'],self.faults[key])
    def followups(self,conn,stream,now,nowdt,target,generation):
        """Reconcile, arm and send follow-ups inside the writer. Returns task events for fanout after commit."""
        import owed_followup as fup
        # An outbox completion is durable before its callback; recover that crash gap before any retry.
        for n in conn.execute("SELECT * FROM v2_outbound_notices WHERE kind='owed_due' AND source_stream_id=? AND delivered_at IS NOT NULL AND json_extract(metadata,'$.followup')=1 "
                "AND NOT EXISTS (SELECT 1 FROM v2_assistant_owed_receipt r WHERE r.notice_key=json_extract(metadata,'$.owed_id')||':'||json_extract(metadata,'$.revision')||':'||json_extract(metadata,'$.occurrence'))",(stream,)).fetchall():
            self.settle(conn,dict(n),n['delivered_at'])
        for f in conn.execute("SELECT f.*,o.due_notice_at FROM v2_assistant_owed_followup f JOIN v2_assistant_owed o ON o.owed_id=f.owed_id "
                "WHERE f.stream_id=? AND f.kind='promise' AND f.state='active' AND f.next_at IS NULL AND f.sent=0 AND o.state='open' AND o.due_notice_at IS NOT NULL",(stream,)).fetchall():
            if fup.remaining(dict(f)):
                conn.execute('UPDATE v2_assistant_owed_followup SET next_at=? WHERE owed_id=?',(fup.iso(instant(f['due_notice_at'])+timedelta(seconds=f['interval_s'])),f['owed_id']))
        if not (target and generation):return []
        for f in conn.execute("SELECT f.*,o.label,o.due_at,o.source_id,o.owed_id AS oid FROM v2_assistant_owed_followup f JOIN v2_assistant_owed o ON o.owed_id=f.owed_id "
                "WHERE f.stream_id=? AND f.kind='promise' AND f.state='active' AND f.next_at<=? AND o.state='open' ORDER BY f.next_at LIMIT 100",(stream,fup.iso(nowdt))).fetchall():
            try:
                if fup.remaining(dict(f)):self.followup_notice(conn,dict(f,owed_id=f['oid']),target,generation,f['sent']+1,f['revision'],f['label'])
            except Exception as exc:self.fault(dict(f,owed_id=f['oid']),exc)
        events=[]
        for f in conn.execute("SELECT f.* FROM v2_assistant_owed_followup f JOIN v2_assistant_owed o ON o.owed_id=f.owed_id WHERE f.stream_id=? AND f.kind='task' "
                "AND f.state='active' AND f.next_at<=? AND o.state='open' ORDER BY f.next_at LIMIT 50",(stream,fup.iso(nowdt))).fetchall():
            try:events.extend(self.nudge(conn,dict(f),now,nowdt,target,generation))
            except Exception as exc:self.fault(f,exc)
        return events
    def nudge(self,conn,f,now,nowdt,target,generation):
        """One private task nudge: guard, receipt, chat publication and next time commit together or not at all."""
        import owed_followup as fup
        from store_routing import _record_publication_conn
        snoozed=f['snooze_until'] is not None
        dated=bool(f['local_time'] and f['next_occ'] and not snoozed);skipped=0
        if snoozed:occ=f"s{f['revision']}"
        elif dated:occ,skipped=fup.current_slot(f,nowdt)
        else:occ=str(f['sent']+1)
        oid,rev=f['owed_id'],f['revision'];key=f'{oid}:{rev}:{occ}';pub=f'reminder:{oid}:r{rev}:o{occ}'
        stream=self.composite.config.stream_id
        after=dict(f,sent=f['sent']+1);stamped=stamp(now)
        last=occ if dated else f['last_occ']
        nxt,nocc=fup.reschedule(after,nowdt,min_date=fup.date.fromisoformat(last) if last else None,base=f['cadence_at'] or (None if snoozed else f['next_at']))
        event={'stream_id':stream,'provider':'composite','kind':'ASSIST_TEXT','text':f['body'],'message_id':'publication:'+pub,
            'reply_to_message_id':None,'reply_to_question_id':None,'publish_kind':'prose','attachments':[],'timestamp':stamped,
            'note_type':'reminder','ref':'owed:'+oid,'origin':'daemon_reminder',
            'raw':{'assistant_composite':True,'publish_kind':'prose','dispatch_id':'','reply_to_message_id':None,'reply_to_question_id':None,
                'actor_stream_id':target,'attachment_ids':[],'evidence_refs':[],'response_state':'final',
                # Authorized by the bound desk but never the desk's own turn: no actor_generation, so the turn mirror cannot claim it.
                'origin':'daemon_reminder','published_by':{'stream_id':target,'generation':generation},'note_type':'reminder','ref':'owed:'+oid}}
        payload={'composite_stream_id':stream,'dispatch_id':'','reply_to_message_id':None,'reply_to_question_id':None,'publish_kind':'prose',
            'message':f['body'],'attachment_ids':[],'evidence_refs':[],'response_state':'final','note_type':'reminder','ref':'owed:'+oid}
        conn.execute('SAVEPOINT nudge')
        try:
            if conn.execute('SELECT 1 FROM v2_assistant_owed_receipt WHERE notice_key=?',(key,)).fetchone():stored=None
            else:
                try:
                    stored=_record_publication_conn(conn,stream_id=stream,publication_key=pub,dispatch_id='',reply_to_message_id=None,reply_to_question_id=None,
                        publish_kind='prose',attachment_ids=[],evidence_refs=[],canonical_payload=payload,event=event,actor_stream_id=target,
                        actor_generation=generation,proactive_binding_name=self.composite.config.name,proactive_env_binding=self.composite._env_binding())
                except ValueError as exc:
                    if str(exc).split(':',1)[0] not in DESK_UNAVAILABLE:raise
                    # The bound desk cannot publish now; keep the reminder due and retry on a later pass.
                    conn.execute('ROLLBACK TO nudge');conn.execute('RELEASE nudge');return []
                conn.execute('INSERT INTO v2_assistant_owed_receipt(notice_key,owed_id,revision,occurrence,recipient,kind,publication_key,collapsed,due_at,delivered_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (key,oid,rev,occ,target,'task',pub,skipped,f['next_at'],stamped))
            conn.execute('UPDATE v2_assistant_owed_followup SET sent=sent+?,last_sent_at=?,next_at=?,next_occ=?,last_occ=?,cadence_at=?,snooze_until=NULL,updated_at=? WHERE owed_id=? AND revision=?',
                (1 if stored else 0,stamped if stored else f['last_sent_at'],nxt,nocc,last,None if f['local_time'] else nxt,stamped,oid,rev))
            conn.execute('RELEASE nudge')
        except BaseException:
            conn.execute('ROLLBACK TO nudge');conn.execute('RELEASE nudge');raise
        return [stored['event']] if stored else []
    async def tick(self):
        import thread_promise_notices as reminders
        from store_routing import _insert_outbound_notice_conn
        from outbound_notices import ensure_notice_marker
        import thread_duties
        stream=self.composite.config.stream_id;stamped=self.stamp();nowdt=instant(stamped);now=nowdt.timestamp()
        ledger=getattr(self.composite,'thread_ledger',None)
        if ledger is not None and ledger.composite_stream==stream:
            try:await thread_duties.reconcile(ledger)
            except Exception:log.exception('subsystem=assistant_owed action=duties_unread')  # Reminders do not wait for it.
        def op(conn):
            conn.execute('BEGIN IMMEDIATE')
            try:
                # Outbox completion is durable before its callback; recover that crash gap.
                conn.execute('UPDATE v2_assistant_owed AS o SET due_notice_at=d.first_delivery FROM'+UNMARKED,(stream,))
                binding=self.binding(conn);target=binding.get('stream_id');generation=binding.get('generation')
                if target and generation:
                    rows=conn.execute(DUE,(stream,stamped)).fetchall()
                    for row in rows:
                        nid=f"owed_due:{row['owed_id']}:{target}:{generation}"
                        # A handoff carries the pending notice under its original id; it is this pair's reference.
                        if conn.execute(PENDING_DUE,(stream,row['owed_id'],target,generation)).fetchone():continue
                        body=f"Owed item due: {row['owed_id']}\n{row['label']}\nDue: {row['due_at']}\nSource: {row['source_id']}"
                        if row['source_kind']=='thread':
                            ids=thread_duties.ids(row)
                            body+=('\nIDs: '+', '.join(ids) if ids else '')+'\n'+thread_duties.command(conn,row)
                        _insert_outbound_notice_conn(conn,notice_id=nid,kind='owed_due',dedupe_key=nid,
                            recipient_stream_id=target,tell_id=nid,body=ensure_notice_marker(nid,body),source_stream_id=stream,
                            episode_id=row['owed_id'],metadata={'owed_id':row['owed_id'],'generation':generation})
                reminders.due(conn,stream,binding,stamped,self.store,self)
                cursor=self.link_prompts(conn,stream,target,generation)
                events=self.followups(conn,stream,now,nowdt,target,generation)
                conn.commit();return events,cursor
            except BaseException:conn.rollback();raise
        # The writer runs unless the reader finds neither a marker to repair nor a due row.
        def page(conn):
            # One page of whole promises per tick; a page with nothing due moves the cursor on without the writer.
            import owed_links
            due,cursor=owed_links.prompt_page(conn,stream,self.link_cursor)
            if not due:self.link_cursor=cursor
            return due
        def probe(conn):
            import owed_links
            binding=self.binding(conn)
            return bool(reminders.due(conn,stream,binding,stamped,self.store,self,probe=True)
                or conn.execute('SELECT 1 FROM v2_assistant_owed AS o,'+UNMARKED+' LIMIT 1',(stream,)).fetchone()
                or conn.execute(LINK_UNMARKED,(stream,)).fetchone()
                or owed_links.enabled() and binding.get('stream_id') and binding.get('generation') and page(conn)
                or binding.get('stream_id') and binding.get('generation') and conn.execute(DUE,(stream,stamped)).fetchone()
                # Only what followups() would act on: an open item, and a promise to arm only once its due notice is delivered.
                or conn.execute("SELECT 1 FROM v2_assistant_owed_followup f JOIN v2_assistant_owed o ON o.owed_id=f.owed_id WHERE f.stream_id=? AND f.state='active' AND o.state='open' "
                    "AND (f.next_at<=? OR (f.kind='promise' AND f.next_at IS NULL AND f.sent=0 AND o.due_notice_at IS NOT NULL AND (f.max_extra IS NULL OR f.max_extra>0))) LIMIT 1",(stream,stamped)).fetchone()
                or conn.execute("SELECT 1 FROM v2_outbound_notices WHERE kind='owed_due' AND source_stream_id=? AND delivered_at IS NOT NULL AND json_extract(metadata,'$.followup')=1 "
                    "AND NOT EXISTS (SELECT 1 FROM v2_assistant_owed_receipt r WHERE r.notice_key=json_extract(metadata,'$.owed_id')||':'||json_extract(metadata,'$.revision')||':'||json_extract(metadata,'$.occurrence')) LIMIT 1",(stream,)).fetchone())
        try:
            if not await self.store.read_feature(probe):return
        except Exception:pass  # unknown: the writer decides
        events,self.link_cursor=await self.store.submit(op)
        await self.fanout(events)
    async def fanout(self,events):
        """Best-effort live delivery after commit; the durable event already holds the nudge for any reader."""
        composite=self.composite
        for event in events or []:
            try:
                if composite.broadcast is not None:await composite.broadcast({'type':'chat.event','event':event})
                await composite.refresh_activity()
                composite._advance_summary(event)
                if composite.reply_push is not None:await composite.reply_push(stream_id=composite.config.stream_id,message_id=event['message_id'],text=event['text'])
            except Exception:logging.getLogger('chat_streamd_v2.assistant_owed').exception('reminder fanout failed')
    async def guard(self,row):
        from outbound_notices import NoticeDecision
        def check(conn):
            import owed_followup as fup
            binding=self.binding(conn)
            meta=row['metadata'];meta=json.loads(meta) if isinstance(meta,str) else meta
            if meta.get('promise_revision'):
                import thread_promise_notices
                return thread_promise_notices.current(conn,self.composite.config.stream_id,meta,
                    row['recipient_stream_id'],binding,self.stamp(),self.store)
            try:item=get(conn,self.composite.config.stream_id,meta['owed_id'] if meta.get('link_notice') else row['episode_id'])
            except ValueError:return False
            import thread_promises
            if thread_promises.binding(conn,item['owed_id']):return False
            from store_routing import _assistant_actor_conn
            try:_assistant_actor_conn(conn,row['recipient_stream_id'],meta['generation'])
            except ValueError:return False
            if meta.get('link_notice'):
                import owed_links
                if conn.execute('SELECT 1 FROM v2_assistant_owed_link_notices WHERE episode_id=?',(row['episode_id'],)).fetchone():return False
                # Recheck at dispatch: enablement and the condition and signature of the full current link set.
                if not owed_links.enabled():return False
                current=owed_links.current_prompt(conn,item)
                if not current or current['episode']!=row['episode_id']:return False
            elif meta.get('followup'):
                f=fup.row(conn,item['owed_id'])
                if not (f and f['state']=='active' and f['revision']==meta['revision'] and f['sent']+1==int(meta['occurrence']) and item['due_notice_at'] is not None):return False
            elif item['due_notice_at'] is not None:return False
            return (item['state']=='open'
                and binding.get('stream_id')==row['recipient_stream_id'] and binding.get('generation')==meta['generation'])
        current = await self.store.submit(check)
        if current is None:
            return NoticeDecision.defer('assistant_owed_paused','wait for promise writer readiness')
        if not current:return NoticeDecision.terminal('assistant_owed_stale','item closed or binding changed')
        return None
    async def delivered(self,row):
        def op(conn):
            meta=row['metadata'];meta=json.loads(meta) if isinstance(meta,str) else meta
            conn.execute('BEGIN IMMEDIATE')
            try:
                if meta.get('promise_revision'):
                    import thread_promise_notices
                    thread_promise_notices.mark(conn,self.composite.config.stream_id,meta,self.stamp())
                elif meta.get('link_notice'):
                    import owed_links
                    owed_links.mark_delivered(conn,row['episode_id'],meta,row['notice_id'],self.stamp())
                elif meta.get('followup'):self.settle(conn,row,self.stamp())
                else:conn.execute('UPDATE v2_assistant_owed SET due_notice_at=COALESCE(due_notice_at,?) WHERE owed_id=? AND stream_id=? AND owed_id NOT IN (SELECT owed_id FROM v2_promise_threads)',(self.stamp(),row['episode_id'],self.composite.config.stream_id))
                conn.commit()
            except BaseException:conn.rollback();raise
        await self.store.submit(op)
    async def reminder_for(self,input_identity):
        """The reminder a nudge reply names by its reply target, for the dispatch envelope."""
        import owed_followup as fup
        # A reader error leaves the dispatch without a reminder reference rather than guessing one.
        try:return await self.store.read_feature(lambda conn:fup.reply_reminder(conn,self.composite.config.stream_id,input_identity))
        except Exception:return None
    async def nudge_receipt(self,publication_key):
        import owed_followup as fup
        # A reader error admits nothing: the reply stays unresolved, as for any unknown target.
        try:return bool(await self.store.read_feature(lambda conn:fup.nudge_owner(conn,self.composite.config.stream_id,'publication:'+publication_key)))
        except Exception:return False
