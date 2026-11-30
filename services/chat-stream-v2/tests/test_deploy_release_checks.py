"""A serving coordinated candidate is never rolled back by late checks."""
import pytest


@pytest.mark.parametrize('old_pid,expected', [(None, True), (123, False)])
def test_coordinated_reports_preserve_outgoing_writer_basis(tmp_path, old_pid, expected):
    from types import SimpleNamespace
    from deploy.coordinated_runtime import Runtime
    runtime = object.__new__(Runtime)
    runtime.repo, runtime.service = tmp_path, object()
    runtime.runner = lambda *a: pytest.fail('no native execution')
    runtime.old_pid, runtime.old_start, runtime.log_offsets = old_pid, None, {}
    observed = []
    def checks(*args, **kwargs):
        observed.append(kwargs['no_outgoing_writer'])
        return {'fleet_smoke':{'outcome':'passed'}, 'slow_consumer':{'outcome':'passed'}, 'front_desk':{'outcome':'passed'}}
    runtime.d = SimpleNamespace(_read_stamp=lambda *a:{}, _write_stamp=lambda *a:None,
                               BootReadback=lambda **k:object(), run_post_release_checks=checks)
    result = runtime.post_checks({'source':{'target':{'sha':'a'*40}}}, {'boot':{}})
    assert result['outcome'] == 'passed' and observed == [expected]
