"""Packet helpers that outlive the old controller: log scan, scrub gate and pin readback."""
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
import pytest

PACKET = Path(__file__).resolve().parents[1] / 'deploy/packet'

def load(name):
    spec = importlib.util.spec_from_file_location('packet_' + name.replace('-', '_'), PACKET / (name + '.py'))
    module = importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module

from deploy.packet.log_scan import freeze, lines, IncompleteScan


def test_stream_split_utf8_and_lines(tmp_path, monkeypatch):
    import deploy.packet.log_scan as module
    monkeypatch.setattr(module,'CHUNK_BYTES',3)
    path=tmp_path/'utf8.log';path.write_text('aé界\n'+('é'*10)+'\n')
    assert ''.join(lines(freeze(path)))==path.read_text()

@pytest.mark.parametrize('fault',['rotation','truncate','oversized','unfinished','invalid_utf8'])
def test_incomplete_ranges_fail(tmp_path, fault):
    path=tmp_path/'source';path.write_text('x\n');item=freeze(path)
    if fault=='rotation':path.rename(tmp_path/'old');path.write_text('x\n')
    elif fault=='truncate':path.write_text('')
    elif fault=='oversized':path.write_text('x'*(1024*1024+1)+'\n');item=freeze(path)
    elif fault=='unfinished':path.write_text('partial');item=freeze(path)
    else:path.write_bytes(b'\xff\n');item=freeze(path)
    with pytest.raises((IncompleteScan,UnicodeError)):
        list(lines(item))


def test_scrub_is_child_only():
    scrub=load('scrub-gate');source=dict(TMUX='secret',TMUX_PANE='secret',PENTACLE_ASSISTANT_TOKEN='secret',PATH='retained')
    clean,removed=scrub.scrub_environment(source)
    assert clean=={'PATH':'retained'} and len(removed)==3
    assert source['TMUX']=='secret'


def test_pin_census_includes_active_beyond_fifty(tmp_path):
    with sqlite3.connect(tmp_path/'sessions.db') as db:db.execute('create table kv(k,v)')
    with sqlite3.connect(tmp_path/'notifications.db') as db:
        db.execute('create table notifications(notification_id,state,error_context,firing_count,last_fired_at)')
        for i in range(51):db.execute('insert into notifications values(?,?,?,?,?)',(str(i),'open',json.dumps(dict(code='pin_drift',condition='recovered' if i<50 else 'active',episode_id=str(i))),1,0))
    out=tmp_path/'out.json'
    subprocess.run([sys.executable,str(PACKET/'pin-readback.py'),'--state-root',str(tmp_path),'--output',str(out)],capture_output=True,text=True,check=True)
    result=json.loads(out.read_text())
    assert result['pin_drift_census']==dict(complete=True,total=51,active=1)
    assert result['active_pin_drift_facts'][0]['notification_id']=='50'
