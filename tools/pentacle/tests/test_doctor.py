"""Diagnostic dependency and privacy contracts, including hostile subprocess text."""
import argparse
import contextlib
import io
import json
import os
import plistlib
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from pentacle import discovery as d
from pentacle.cli import doctor_text, parser, version_text
from pentacle.doctor import CHECKS, Snapshot, evaluate, private_config
from pentacle.install import atomic_json, identity, release_manifest


class DoctorTest(unittest.TestCase):
    def facts(self):
        return {**{key: "ok" for key, *_ in CHECKS}, "transactions": []}

    def test_busy_agents_without_clear_assignments_are_listed_once_each(self):
        from pentacle.doctor import report
        snapshot = object.__new__(Snapshot)
        snapshot.daemon = None
        snapshot.identity = {}
        snapshot.facts = lambda **kwargs: self.facts()
        snapshot.assignment_gaps = lambda: {"available": True, "agents": [
            {"stream_id": "fixture:one", "age_s": 186, "reason": "missing"},
            {"stream_id": "fixture:two", "age_s": 212, "reason": "ambiguous"},
        ]}
        rows = [c for c in report(snapshot)["checks"] if c["id"].startswith("atlas.assignment.")]
        self.assertEqual(len(rows), 2)
        self.assertIn("fixture:one", rows[0]["finding"])
        self.assertIn("186", rows[0]["finding"])
        self.assertIn("ambiguous", rows[1]["finding"])
        self.assertEqual([r["status"] for r in rows], ["warn", "warn"])

    def test_assignment_probe_uses_installed_client_and_rejects_untrusted_fields(self):
        snap = Snapshot.__new__(Snapshot)
        snap.python, snap.root, snap.daemon = sys.executable, Path.cwd(), {}
        snap.cli_environment = lambda: {}
        agent = {"stream_id": "fixture:qa", "age_s": 0, "reason": "missing"}
        reply = unittest.mock.Mock(returncode=0)
        with patch.object(d, "run", return_value=reply) as run:
            for change in ({}, {"stream_id": "a:private\ntext"}, {"age_s": -1}, {"reason": "private"}):
                gaps = {"available": False, "agents": [{**agent, **change}]}
                reply.stdout = json.dumps({"unattended_work": {"assignment_gaps": gaps}})
                self.assertEqual(snap.assignment_gaps(), None if change else gaps)
            self.assertEqual(run.call_args.args[0][2:6], ["agent_orch.cli", "work", "unattended", "--json"])
            self.assertIn(str(snap.root / "services/agent-orch"), run.call_args.kwargs["env"]["PYTHONPATH"])

    def test_every_check_failure_and_dependency_skip(self):
        for failed, *_ in CHECKS:
            if failed == "install.transaction":
                continue
            with self.subTest(check=failed):
                facts = self.facts()
                facts[failed] = "fail"
                actual = {c["id"]: c for c in evaluate(facts, live=True)}
                self.assertEqual(actual[failed]["status"], "fail")
                for check_id, dependencies, *_ in CHECKS:
                    blocked = [key for key in dependencies if actual[key]["status"] != "ok"]
                    self.assertEqual(actual[check_id]["blocked_by"], blocked)
                    if blocked:
                        self.assertEqual(actual[check_id]["status"], "skip")

    def test_web_sign_in_is_a_warning_and_other_answers_are_distinct_failures(self):
        from pentacle.doctor import report
        for state, status, exit_code in (("ok", "ok", 0), ("challenge", "warn", 0), ("status", "fail", 1), ("none", "fail", 1)):
            with self.subTest(state=state):
                snapshot = object.__new__(Snapshot)
                snapshot.daemon = None
                facts = self.facts()
                facts["web.reachable"] = state
                snapshot.identity = {}
                with patch.object(Snapshot, "facts", return_value=facts, create=True):
                    value = report(snapshot, live=True)
                checks = {c["id"]: c for c in value["checks"]}
                self.assertEqual(checks["web.reachable"]["status"], status)
                self.assertEqual(checks["web.commit"]["status"], "ok" if state == "ok" else "skip")
                self.assertEqual(1 if value["summary"]["fail"] else 0, exit_code)
                findings = {s: {c["id"]: c for c in evaluate({**self.facts(), "web.reachable": s}, live=True)}["web.reachable"]["finding"]
                            for s in ("challenge", "status", "none")}
        self.assertIn("unverified", findings["challenge"])
        self.assertIn("sign-in", findings["challenge"])
        self.assertEqual(len(set(findings.values())), 3)

    def test_web_state_comes_from_the_health_answer_and_prepare_needs_a_healthy_payload(self):
        args = argparse.Namespace(install="/nonexistent", config="/nonexistent/config.js", daemon_url="ws://127.0.0.1:1",
                                  web_url="http://127.0.0.1:2", release_remote="https://example.invalid/r.git")
        for state, payload in (("challenge", None), ("status", None), ("none", None), ("ok", {"ok": True})):
            with self.subTest(state=state), patch.object(d, "web_health", return_value=(state, payload)), \
                    patch.object(d, "config", return_value=None), patch.object(d, "welcome", return_value=None), \
                    patch.object(d, "listener", return_value=None), patch("pentacle.doctor.release_manifest", return_value={"source": "none", "data": None}), \
                    patch("pentacle.doctor.identity", return_value={}):
                snapshot = Snapshot(args)
                self.assertEqual(snapshot.web_state, state)
                self.assertEqual(snapshot.web, payload)

    def test_python_requirements_check_works_without_pip(self):
        import subprocess
        from pentacle.doctor import PYTHON_DEPS
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            venv = root / "venv"
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True)
            python = str(venv / "bin/python")
            self.assertNotEqual(subprocess.run([python, "-c", "import pip"], capture_output=True).returncode, 0)
            site = next((venv / "lib").glob("python*/site-packages"))
            for name, version in (("Demo_Pkg", "1.2.0"), ("other", "2.10.1"), ("early", "1.0a2"), ("late", "1.0.post1"), ("local-build", "1.0+local")):
                info = site / f"{name}-{version}.dist-info"
                info.mkdir()
                (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
            requirements = root / "requirements.txt"
            def check(text):
                requirements.write_text(text)
                return subprocess.run([python, "-c", PYTHON_DEPS, str(requirements)], capture_output=True, text=True).returncode
            self.assertEqual(check("# fixture\ndemo-pkg==1.2.0\nother>=2.9,<3\n\n"), 0)
            self.assertNotEqual(check("demo-pkg==1.2.0\nmissing-pkg==1.0\n"), 0)
            self.assertNotEqual(check("demo-pkg==1.3.0\n"), 0)
            self.assertNotEqual(check("other>=2.11\n"), 0)
            # Pre-release numbers count; epochs and local versions are refused without packaging.
            # Exclusive bounds follow PEP 440: <V refuses pre-releases of V, >V refuses post-releases of V.
            self.assertNotEqual(check("early>=1.0a1,<1.0\n"), 0)
            self.assertEqual(check("early>=1.0a1,<1.0b1\n"), 0)
            self.assertEqual(check("early<1.1\n"), 0)
            self.assertNotEqual(check("late>1.0\n"), 0)
            self.assertEqual(check("late>1.0.post0\n"), 0)
            self.assertEqual(check("late>0.9\n"), 0)
            self.assertNotEqual(check("early>=1.0a10\n"), 0)
            self.assertNotEqual(check("early>=1.0b1\n"), 0)
            self.assertNotEqual(check("local-build==1.0\n"), 0)
            self.assertNotEqual(check("demo-pkg>=1!1.0\n"), 0)

    def test_node_dependency_listing_gets_two_minutes(self):
        snap = object.__new__(Snapshot)
        snap.root, snap.python = Path("/install"), sys.executable
        snap.identity = {"install": {"commit": "a"*40, "version": None}, "latest": {"commit": None},
                         "daemon": {"commit": None}, "web": {"build_commit": None}}
        snap.manifest = {"source": "none"}
        snap.daemon = snap.web = snap.daemon_process = snap.daemon_unit = snap.config = None
        snap.web_state = "none"
        snap.daemon_url = "ws://127.0.0.1:1"
        snap.config_path = Path("/install/config.js")
        calls = []
        def run(argv, **options):
            calls.append((list(argv), options))
            return d.subprocess.CompletedProcess(argv, 0, "v22.12.0\n", "")
        with patch.object(d, "run", side_effect=run), patch("shutil.which", return_value="/usr/bin/tool"):
            snap.facts()
        listing = [options for argv, options in calls if argv[:2] == ["npm", "ls"]]
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0].get("timeout"), 120)

    def test_live_is_opt_in(self):
        facts = self.facts()
        facts["live.reply"] = "fail"
        self.assertEqual(evaluate(facts)[-1]["status"], "skip")
        self.assertEqual(evaluate(facts, live=True)[-1]["status"], "fail")

    def test_doctor_accepts_pip_cli_launcher_when_venv_path_contains_spaces(self):
        import subprocess
        import shlex
        with tempfile.TemporaryDirectory(prefix="doctor space ") as folder:
            root = Path(folder)
            venv = root / ".venv"
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True)
            python = str(venv / "bin/python")
            package = root / "services/agent-orch/agent_orch"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("")
            site = next((venv / "lib").glob("python*/site-packages"))
            (site / "fixture.pth").write_text(str(package.parent) + "\n")
            executable = venv / "bin/agent-orch"
            # pip/distlib's shell trampoline is used for long or spaced paths.
            executable.write_text('#!/bin/sh\n' + "'''exec' " + shlex.quote(python) + ' "$0" "$@"\n' + "' '''\nimport agent_orch\n")
            executable.chmod(0o700)
            snap = object.__new__(Snapshot)
            snap.root, snap.python = root, python
            snap.identity = {"install": {"commit": "a"*40, "version": None}, "latest": {"commit": None},
                             "daemon": {"commit": None}, "web": {"build_commit": None}}
            snap.manifest = {"source": "none"}
            snap.daemon = snap.web = snap.daemon_process = snap.daemon_unit = snap.config = None
            snap.web_state = "none"
            snap.daemon_url = "ws://127.0.0.1:1"
            snap.config_path = root / "config.js"
            with patch.dict(os.environ, {"PATH": str(venv / "bin") + os.pathsep + os.environ["PATH"]}):
                self.assertEqual(snap.facts()["deps.cli"], "ok")

    def test_doctor_interpreter_uses_macos_launcher_environment(self):
        snap = object.__new__(Snapshot)
        snap.root = Path("/install")
        snap.daemon_process = d.Process(12, ["/framework/Python", "main.py"], snap.root,
                                       {"__PYVENV_LAUNCHER__": "/install/venv space/bin/python"})
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(snap.interpreter(), "/install/venv space/bin/python")

    def test_raw_fixture_fields_cannot_reach_either_output_form(self):
        markers = ["TOKEN_SEED", "UNKNOWN_KEY_SEED", "CONFIG_VALUE_SEED", "THROWN_SEED",
                   "PROVIDER_STDOUT_SEED", "PROVIDER_STDERR_SEED", "URL_QUERY_SEED", "OUTSIDE_DIRECTORY_SEED"]
        facts = self.facts()
        facts["raw"] = markers
        for check_id, *_ in CHECKS:
            facts[check_id] = "fail"
        value = {"schema_version": 1, "identity": {"schema_version": 1,
                 "install": {"commit": None, "version": None, "release_remote": "custom"},
                 "daemon": {"commit": None}, "web": {"build_commit": None, "build_id": None},
                 "latest": {"commit": None, "version": None}, "manifest": {"source": "none", "fetched_at": None}, "behind_releases": None},
                 "checks": evaluate(facts, live=True), "summary": {"ok": 0, "warn": 0, "fail": 0, "skip": 0}}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            doctor_text(value)
        combined = output.getvalue() + json.dumps(value)
        for marker in [*markers, socket.gethostname(), str(Path.home())]:
            self.assertNotIn(marker, combined)

    def test_config_loader_stdout_stderr_and_exception_are_contained(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # Reproduce the bundled loader boundary even when core no longer ships Web.
            source_root = root / "bundled"
            source_root.mkdir()
            (source_root / "config-loader.js").write_text("""
exports.loadConfig = () => {
  const config = require(process.env.PENTACLE_CONFIG);
  return {config, warnings: [{code: 'unknown-top-level', key: Object.keys(config)[0]}]};
};
""")
            config = root / "private.js"
            config.write_text("console.log('CONFIG_VALUE_SEED'); console.error('STDERR_SEED'); throw Error('THROWN_SEED');")
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                value = d.config(source_root, config)
            self.assertIsNone(value)
            self.assertEqual(out.getvalue() + err.getvalue(), "")
            config.write_text("module.exports={UNKNOWN_KEY_SEED:'CONFIG_VALUE_SEED', chatStream:{url:'ws://127.0.0.1:1/?URL_QUERY_SEED',tokenPath:'TOKEN_PATH_SEED'}}")
            value = d.config(source_root, config)
            self.assertEqual(value["warnings"], ["unknown-top-level"])
            self.assertNotIn("UNKNOWN_KEY_SEED", json.dumps(value))
            self.assertNotIn("CONFIG_VALUE_SEED", json.dumps(value))

    def test_empty_provider_paths_warn_and_skipped_reply_is_explicit(self):
        snap = object.__new__(Snapshot)
        snap.daemon_url = "ws://127.0.0.1:1/"
        for flags in ([], ["--claude-bin", "", "--codex-bin", ""]):
            with self.subTest(flags=flags):
                snap.daemon_process = d.Process(12, ["python", "main.py", *flags], Path("/install"), {})
                checks = evaluate({**self.facts(), "providers.executables": snap.provider_status()})
                provider = next(c for c in checks if c["id"] == "providers.executables")
                self.assertEqual(provider["status"], "warn")
                for flag in ("--claude-bin", "--codex-bin"):
                    self.assertIn(flag, provider["fix"])
        with patch("pentacle.cli.version_text"), contextlib.redirect_stdout(io.StringIO()) as out:
            doctor_text({"identity": {}, "checks": checks, "summary": {"warn": 1}})
        self.assertIn("doctor --live", out.getvalue())

    def test_provider_stdout_and_stderr_are_not_findings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            provider = root / "provider"
            provider.write_text("#!/bin/sh\necho PROVIDER_STDOUT_SEED\necho PROVIDER_STDERR_SEED >&2\nexit 1\n")
            provider.chmod(0o700)
            snapshot = object.__new__(Snapshot)
            snapshot.daemon_url = "ws://127.0.0.1:1/?URL_QUERY_SEED"
            snapshot.daemon_process = d.Process(os.getpid(), [sys.executable, "--claude-bin", str(provider)], root, dict(os.environ))
            self.assertEqual(snapshot.provider_status(), "warn")
            provider.unlink()
            self.assertEqual(snapshot.provider_status(), "fail")

    def test_probe_environment_uses_install_shared_code_and_omits_invoking_seat(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = root / "token"
            token.write_text("FIXTURE_CREDENTIAL")
            snapshot = object.__new__(Snapshot)
            snapshot.root, snapshot.config = root, {"token_path": str(token)}
            snapshot.daemon_url = "ws://127.0.0.1:18791"
            snapshot.daemon_process = d.Process(123, ["python", "--local-host", "local"], root)
            with patch.dict(os.environ, {"AGENT_ORCH_STREAM_ID": "example:caller", "AGENT_ORCH_STREAM_TOKEN": "INVOKER_TOKEN", "PENTACLE_STREAM_ID": "example:caller", "PYTHONPATH": "/unrelated/source"}):
                env = snapshot.cli_environment()
            self.assertEqual(env["PYTHONPATH"], str(root / "services"))
            self.assertNotIn("AGENT_ORCH_STREAM_ID", env)
            self.assertNotIn("AGENT_ORCH_STREAM_TOKEN", env)
            self.assertNotIn("PENTACLE_STREAM_ID", env)
            self.assertEqual(env["AGENT_ORCH_TOKEN"], "FIXTURE_CREDENTIAL")

    def test_private_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config_dir = root / "config"
            config_dir.mkdir(mode=0o700)
            token = config_dir / "token"
            token.write_text("TOKEN_SEED")
            token.chmod(0o600)
            self.assertTrue(private_config(config_dir / "config.js", token))
            token.chmod(0o644)
            self.assertFalse(private_config(config_dir / "config.js", token))

    def test_loopback_is_literal_and_remote_discovery_is_skipped(self):
        for value in ("ws://127.0.0.1:1", "ws://[::1]:1", "ws://localhost:1"):
            self.assertTrue(d.loopback(value))
        for value in ("ws://example.invalid:1", "ws://192.0.2.1:1", "broken"):
            self.assertFalse(d.loopback(value))
            self.assertIsNone(d.listener(value))

    def test_common_options_work_before_and_after_command(self):
        for argv in (["--json", "--install", "/tmp/install", "doctor"],
                     ["doctor", "--json", "--install", "/tmp/install"]):
            parsed = parser().parse_args(argv)
            self.assertTrue(parsed.json)
            self.assertEqual(parsed.install, "/tmp/install")

    def test_only_explicit_release_remote_is_fetched_and_missing_cache_is_truthful(self):
        with tempfile.TemporaryDirectory() as folder:
            for remote in ("https://github.com/HJK6/pentacle.git", "https://example.invalid/fork.git"):
                calls = []
                def command(argv, **kwargs):
                    calls.append(argv)
                    return __import__("subprocess").CompletedProcess(argv, 1, "", "SECRET_STDERR")
                with patch("pentacle.install.run", side_effect=command):
                    result = release_manifest(Path(folder), remote)
                self.assertEqual(calls, [["git", "-C", Path(folder), "fetch", remote, "main"]])
                self.assertEqual(result["source"], "none")
                self.assertIsNone(result["data"])
                self.assertEqual(result["release_remote"], "official" if "github.com" in remote else "custom")


class AtlasNamesTest(unittest.TestCase):
    def test_shared_json_counts_names_by_kind_and_only_terminal_prints_titles(self):
        from pentacle.cli import main
        snap = unittest.mock.Mock(identity={})
        snap.assignment_gaps.return_value = None
        snap.facts.return_value = {key: 'ok' for key, *_ in CHECKS}
        titles = [['lane', 'A' * 21, 20], ['project', 'B' * 21, 20],
                  ['goal', 'C' * 33, 32], ['goal', 'D' * 34, 32]]
        snap.atlas_names.return_value = titles
        shared, terminal = io.StringIO(), io.StringIO()
        with patch('pentacle.doctor.Snapshot', return_value=snap), patch('pentacle.cli.version_text'):
            with contextlib.redirect_stdout(shared):
                self.assertEqual(main(['doctor', '--json']), 0)
            with contextlib.redirect_stdout(terminal):
                self.assertEqual(main(['doctor']), 0)
        result = json.loads(shared.getvalue())
        for _, title, _ in titles:
            self.assertNotIn(title, shared.getvalue())
            self.assertIn(title, terminal.getvalue())
        warnings = {c['id']: c['finding'] for c in result['checks'] if c['status'] == 'warn'}
        self.assertEqual(result['summary']['warn'], 3)
        self.assertEqual(warnings, {'atlas.names.lane': '1 long lane name.',
                                    'atlas.names.project': '1 long project name.',
                                    'atlas.names.goal': '2 long goal names.'})

    def test_warning_lists_only_long_names_and_never_fails_doctor(self):
        from pentacle.doctor import report
        snap = unittest.mock.Mock(identity={})
        snap.assignment_gaps.return_value = None
        snap.facts.return_value = {key: 'ok' for key, *_ in CHECKS}
        snap.atlas_names.return_value = [['lane', 'A' * 21, 20], ['project', 'B' * 21, 20],
                                         ['goal', 'C' * 33, 32]]
        result = report(snap, show_titles=True)
        self.assertEqual(result['summary']['fail'], 0)
        warnings = [c for c in result['checks'] if c['status'] == 'warn']
        self.assertEqual(len(warnings), 3)
        for item, (kind, title, limit) in zip(warnings, snap.atlas_names.return_value):
            self.assertIn(kind, item['finding'].lower())
            self.assertIn(title, item['finding'])
            self.assertIn(str(limit), item['fix'])

    def test_no_service_or_permission_skips_the_check_without_echoing_errors(self):
        from pentacle.doctor import report
        snap = Snapshot.__new__(Snapshot)
        snap.identity, snap.python, snap.root = {}, sys.executable, Path.cwd()
        snap.cli_environment = lambda: {}
        snap.facts = lambda **kw: {key: 'ok' for key, *_ in CHECKS}
        with patch.object(d, 'run', return_value=unittest.mock.Mock(returncode=1, stdout='private')) as run:
            for snap.daemon in (None, {'type': 'welcome'}):
                result = report(snap)
                self.assertNotIn('private', json.dumps(result))
                self.assertEqual(result['summary']['fail'], 0)
                self.assertIn('atlas.names', [c['id'] for c in result['checks'] if c['status'] == 'skip'])
            self.assertEqual(run.call_count, 2)
            self.assertEqual([call.args[0][2] for call in run.call_args_list],
                             ['agent_orch.cli', '_shared.atlas_names'])

    def test_diagnostics_render_only_validated_titles_on_one_line(self):
        from pentacle.doctor import report
        snap = Snapshot.__new__(Snapshot)
        snap.identity, snap.python, snap.root, snap.daemon = {}, sys.executable, Path.cwd(), {}
        snap.cli_environment = lambda: {}
        snap.facts = lambda **kw: {key: 'ok' for key, *_ in CHECKS}
        raw = unittest.mock.Mock(returncode=0)
        with patch.object(d, 'run', return_value=raw):
            raw.stdout = json.dumps([['lane', 'Example legacy name\nwith a break', 20]])
            warning = report(snap, show_titles=True)['checks'][-1]
            self.assertEqual(warning['status'], 'warn')
            self.assertIn('name with a break', warning['finding'])
            for raw.stdout in ('[]', 'private error', '[["unknown", "private", 1]]'):
                value = report(snap)
                self.assertEqual(value['checks'][-1]['status'], 'ok' if raw.stdout == '[]' else 'skip')
                self.assertNotIn('private', json.dumps(value))

    def test_finished_lanes_and_their_goals_and_hidden_projects_do_not_warn(self):
        import asyncio
        services = Path(__file__).resolve().parents[3] / 'services'
        with patch.object(sys, 'path', [str(services), *sys.path]):
            from _shared.atlas_names import long_names

        async def read(request):
            if request['type'] == 'work_lanes.list':
                lanes = [{'state': 'paused', 'title': 'Visible paused lane name', 'goals_total': 0, 'goals': []}]
                if request.get('include_done'):
                    lanes.extend({'state': 'done', 'title': f'Finished example lane {i}', 'goals_total': 0, 'goals': []}
                                 for i in range(32))
                    lanes[-1].update(goals_total=1, goals=[{'state': 'not_started', 'title': 'X' * 33}])
                return {'type': 'work_lanes.list.ok', 'lanes': lanes}
            self.assertEqual(request['type'], 'work_projects.list')
            return {'type': 'work_projects.list.ok',
                    'projects': [{'title': 'Hidden project heading', 'open_lanes': 1},
                                 {'title': 'Visible project heading', 'open_lanes': 2}]}

        self.assertEqual(asyncio.run(long_names(read)),
                         [['lane', 'Visible paused lane name', 20], ['project', 'Visible project heading', 20]])

    def test_authenticated_reads_expand_only_incomplete_goals_and_follow_both_cursors(self):
        import asyncio
        services = Path(__file__).resolve().parents[3] / 'services'
        with patch.object(sys, 'path', [str(services), *sys.path]):
            from _shared.atlas_names import long_names
        calls = []
        short = {'state': 'in_progress', 'title': 'é' * 32}
        long = {'state': 'not_started', 'title': 'Z' * 33}
        pages = [
            {'lanes': [{'lane_id': 'x', 'title': 'A' * 21, 'goals': [short], 'goals_total': 1}],
             'next_before_updated_at': 'time', 'next_before_lane_id': 'x'},
            {'lanes': [{'lane_id': 'y', 'title': 'B' * 20, 'goals': [long], 'goals_total': 2}]},
            {'projection': {'goals': [long, dict(long, state='done')]}},
            {'projects': [{'title': 'C' * 20, 'open_lanes': 2}], 'next_after_project_id': 'p', 'next_after_created_at': 'time'},
            {'projects': [{'title': 'D' * 21, 'open_lanes': 2}]},
        ]

        async def read(request):
            calls.append(dict(request))
            return {'type': request['type'] + '.ok', **pages.pop(0)}

        self.assertEqual(asyncio.run(long_names(read)),
                         [['lane', 'A' * 21, 20], ['goal', 'Z' * 33, 32], ['project', 'D' * 21, 20]])
        self.assertEqual([c['type'] for c in calls], ['work_lanes.list', 'work_lanes.list', 'work_lanes.show',
                                                       'work_projects.list', 'work_projects.list'])
        self.assertEqual(calls[1]['before_lane_id'], 'x')
        self.assertEqual(calls[2]['lane_id'], 'y')
        self.assertEqual(calls[4]['after_project_id'], 'p')


if __name__ == "__main__":
    unittest.main()
