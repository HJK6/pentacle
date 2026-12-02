"""The packet log scan that outlives the old controller."""
import pytest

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
