"""Subprocess controls for the test-only moved-module observer."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import sys
import tempfile
import unittest
from unittest import mock
import venv

sys.path.insert(0, str(Path(__file__).resolve().parent))
import import_audit_gate as audit


class ImportAuditTests(unittest.TestCase):
    def test_isolated_children_and_bad_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            envdir = root / 'venv'
            venv.EnvBuilder(with_pip=False).create(envdir)
            python = envdir / 'bin/python'
            source = root / 'moved'
            source.mkdir()
            (source / 'witness_example.py').write_text('VALUE = 1\n')
            evidence = root / 'evidence'
            audit.install(envdir, evidence, {'witness_example': str(source)})
            program = 'import sys;sys.path.insert(0, sys.argv[1]);import witness_example'
            for flags in ([], ['-I']):
                completed = subprocess.run([str(python), *flags, '-c', program, str(source)], env={'PATH': os.defpath})
                self.assertEqual(completed.returncode, 0)
            self.assertEqual(audit.verdict(evidence), [])
            elsewhere = root / 'elsewhere'
            elsewhere.mkdir()
            (elsewhere / 'witness_example.py').write_text('VALUE = 2\n')
            subprocess.run([str(python), '-c', program, str(elsewhere)], check=True)
            self.assertTrue(audit.verdict(evidence))

    def test_missing_import_is_reported_even_when_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            envdir = root / 'venv'
            venv.EnvBuilder(with_pip=False).create(envdir)
            audit.install(envdir, root / 'evidence', {'witness_missing': str(root)})
            code = 'try:\n import witness_missing\nexcept ImportError:\n pass\n'
            subprocess.run([str(envdir / 'bin/python'), '-c', code], check=True)
            self.assertTrue(audit.verdict(root / 'evidence'))

    def test_moved_tree_requires_complete_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / 'scripts'
            scripts.mkdir()
            selection = scripts / 'test-selection.json'
            selection.write_text('{}')
            service = root / 'services/chat-stream-v2'
            (service / 'features/workflow').mkdir(parents=True)
            moved = service / 'features/workflow/recurrence.py'
            moved.write_text('')
            with self.assertRaisesRegex(ValueError, 'moved tree and module map differ'):
                audit.mapping(root)
            selection.write_text(json.dumps({'module_aliases': {
                'services/chat-stream-v2/features/workflow/recurrence.py':
                'services/chat-stream-v2/recurrence.py'}}))
            self.assertEqual(set(audit.mapping(root)), {'recurrence'})

    def test_node_and_no_site(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            envdir = root / 'venv'
            venv.EnvBuilder(with_pip=False).create(envdir)
            python = envdir / 'bin/python'
            source = root / 'moved'
            source.mkdir()
            (source / 'witness_example.py').write_text('VALUE = 1\n')
            evidence = root / 'evidence'
            audit.install(envdir, evidence, {'witness_example': str(source)})
            node = shutil.which('node')
            if node:
                code = "require('child_process').execFileSync(process.argv[1], ['-c', process.argv[2], process.argv[3]])"
                program = 'import sys;sys.path.insert(0, sys.argv[1]);import witness_example'
                subprocess.run([node, '-e', code, str(python), program, str(source)], check=True)
                self.assertEqual(audit.verdict(evidence), [])
            no_site = subprocess.run([str(python), '-S', '-c', 'pass'])
            self.assertEqual(no_site.returncode, 0)
            trace = root / 'trace'
            trace.with_name('trace.123').write_text(f'execve("{python}", ["{python}", "-S", "-c", "pass"], 0x0) = 0\n')
            self.assertIn('unwitnessed Python interpreter: python no_site gate_venv', audit.trace_verdict(trace, evidence, envdir))

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('strace'), 'Linux exec census')
    def test_real_trace_keeps_maximal_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            envdir = root / 'venv'
            venv.EnvBuilder(with_pip=False).create(envdir)
            audit.install(envdir, root / 'evidence', {})
            trace = root / 'trace'
            subprocess.run([shutil.which('strace'), *audit.TRACE_OPTIONS, '-o', str(trace),
                            str(envdir / 'bin/python'), '-c', 'pass', 'x' * 131071], check=True)
            self.assertEqual(audit.trace_verdict(trace, root / 'evidence', envdir), [])

    def test_exec_census_rejects_missing_start_and_foreign_interpreter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / 'evidence'
            evidence.mkdir()
            envdir = root / 'venv'
            python = envdir / 'bin/python'
            trace = root / 'trace'
            def line(pid, exe, args):
                return f'execve({json.dumps(str(exe))}, {json.dumps(args)}, 0x0) = 0\n'
            trace.with_name('trace.11').write_text(line(11, python, [str(python), '-I', '-c', 'pass']))
            self.assertIn('Python exec missing observer start', audit.trace_verdict(trace, evidence, envdir))
            (evidence / '11.jsonl').write_text(json.dumps({'start': True, 'pid': 11}) + '\n')
            self.assertEqual(audit.trace_verdict(trace, evidence, envdir), [])
            # killed before site ran: nothing could import, so no start is owed; a normal exit still owes one
            trace.with_name('trace.14').write_text(line(14, python, [str(python), '-c', 'pass']) + '+++ killed by SIGKILL +++\n')
            self.assertEqual(audit.trace_verdict(trace, evidence, envdir), [])
            trace.with_name('trace.14').write_text(line(14, python, [str(python), '-c', 'pass']) + '+++ exited with 0 +++\n')
            self.assertEqual(audit.trace_verdict(trace, evidence, envdir), ['Python exec missing observer start'])
            trace.with_name('trace.14').unlink()
            trace.with_name('trace.11').unlink()
            trace.with_name('trace.12').write_text(line(12, '/usr/bin/python3', ['/usr/bin/python3', '-c', 'pass']))
            self.assertIn('unwitnessed Python interpreter: python3 outside_venv system', audit.trace_verdict(trace, evidence, envdir))
            code = 'signal.signal(signal.SIGINT, signal.SIG_DFL);os.execvp(sys.argv[1], sys.argv[1:])'
            trace.with_name('trace.12').unlink()
            trace.with_name('trace.13').write_text(line(13, python, [str(python), '-I', '-S', '-c', code]))
            self.assertIn('trampoline did not exec', audit.trace_verdict(trace, evidence, envdir))
            with trace.with_name('trace.13').open('a') as stream:
                stream.write(line(13, '/usr/bin/true', ['/usr/bin/true']))
            self.assertEqual(audit.trace_verdict(trace, evidence, envdir), [])

    def test_unwitnessed_interpreter_names_its_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'evidence').mkdir()
            envdir = root / 'venv'
            trace = root / 'trace'
            def finding(exe, flag='-c'):
                trace.with_name('trace.7').write_text(f'execve("{exe}", ["{exe}", "{flag}", "pass"], 0x0) = 0\n')
                return audit.trace_verdict(trace, root / 'evidence', envdir)
            env = {'RUNNER_TEMP': str(root / 'temp'), 'RUNNER_TOOL_CACHE': str(root / 'cache')}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(finding(envdir / 'bin/python', '-S'),
                                 ['unwitnessed Python interpreter: python no_site gate_venv'])
                self.assertEqual(finding(root / 'temp/test-venv/bin/python'),
                                 ['unwitnessed Python interpreter: python outside_venv runner_temp'])
                self.assertEqual(finding(root / 'cache/Python/3.13.1/x64/bin/python3.13'),
                                 ['unwitnessed Python interpreter: python3.13 outside_venv toolcache'])
                self.assertEqual(finding('/usr/bin/python3'),
                                 ['unwitnessed Python interpreter: python3 outside_venv system'])
                # sharing a string prefix with RUNNER_TEMP is not being under it
                self.assertEqual(finding(root / 'temp-old/bin/python'),
                                 ['unwitnessed Python interpreter: python outside_venv other'])
                del os.environ['RUNNER_TEMP']
                self.assertEqual(finding(root / 'temp/test-venv/bin/python'),
                                 ['unwitnessed Python interpreter: python outside_venv other'])

    def test_test_tmp_and_checkout_locations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'evidence').mkdir()
            envdir = root / 'venv'
            trace = root / 'trace'
            def finding(exe, **roots):
                trace.with_name('trace.7').write_text(f'execve("{exe}", ["{exe}", "-c", "pass"], 0x0) = 0\n')
                return audit.trace_verdict(trace, root / 'evidence', envdir, **roots)
            roots = {'test_tmp': root / 'ge/abc', 'checkout': root / 'work'}
            with mock.patch.dict(os.environ, {'RUNNER_TEMP': str(root / 'temp')}):
                self.assertEqual(finding(root / 'ge/abc/b/test0/venv/bin/python', **roots),
                                 ['unwitnessed Python interpreter: python outside_venv test_tmp'])
                self.assertEqual(finding(root / 'work/.venv/bin/python3', **roots),
                                 ['unwitnessed Python interpreter: python3 outside_venv checkout'])
                # None (the default) never matches
                self.assertEqual(finding(root / 'ge/abc/b/test0/venv/bin/python'),
                                 ['unwitnessed Python interpreter: python outside_venv other'])
                self.assertEqual(finding(root / 'work/.venv/bin/python3'),
                                 ['unwitnessed Python interpreter: python3 outside_venv other'])

    def test_frozen_lookup_remains_frozen(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            envdir = root / 'venv'
            venv.EnvBuilder(with_pip=False).create(envdir)
            (root / '__hello__.py').write_text("raise RuntimeError('source won')\n")
            audit.install(envdir, root / 'evidence', {'__hello__': str(root)})
            code = "import sys;sys.path.insert(0,sys.argv[1]);import __hello__;assert __hello__.__spec__.origin == 'frozen'"
            subprocess.run([str(envdir / 'bin/python'), '-I', '-c', code, str(root)], check=True)

    def test_per_pid_trace_and_c_escaped_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / 'evidence'
            evidence.mkdir()
            envdir = root / 'venv'
            python = envdir / 'bin/python'
            (evidence / '42.jsonl').write_text(json.dumps({'start': True, 'pid': 42}) + '\n')
            trace = root / 'trace'
            trace.with_name('trace.42').write_text(
                f'execve("{python}", ["{python}", "-I", "-c", "pass", "\\303\\251\\v"], 0x0) = 0\n')
            self.assertEqual(audit.trace_verdict(trace, evidence, envdir), [])

    def test_none_origin_does_not_hide_other_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records = [{'start': True, 'pid': 1}, {'ok': True, 'name': 'n', 'origin': None, 'allowed': '/tmp'},
                       {'ok': False, 'name': 'missing'}]
            (root / '1.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records))
            self.assertEqual(len(audit.verdict(root)), 2)

    def test_release_archive_has_no_installed_hook_files(self):
        repo = Path(__file__).resolve().parent.parent
        archive = subprocess.run(['git', 'archive', 'HEAD'], cwd=repo, check=True, capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
            names = {Path(name).name for name in stream.getnames()}
        for installed in (audit.HOOK, audit.OBSERVER, audit.CONFIG):
            self.assertNotIn(installed, names)


if __name__ == '__main__':
    unittest.main()
