#!/usr/bin/env python3
"""Focused tests for scripts/gate_env.py and scripts/lib/gate_attempts.py.

Standalone (stdlib unittest, no pytest): `python3 scripts/test_gate_env.py`.
Setup faults are reproduced with disposable counterparts (fake executables and
injected runners); no real permission is weakened.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
import hashlib
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "lib"))
_spec = importlib.util.spec_from_file_location("gate_env", HERE / "gate_env.py")
ge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ge)
_web_spec = importlib.util.spec_from_file_location('gate_web', HERE / 'gate_web.py')
gw = importlib.util.module_from_spec(_web_spec)
_web_spec.loader.exec_module(gw)
ga = ge.ga
REAL_CONFIG = json.loads((HERE / "gate-env.json").read_text())


def done(rc=0, out="", err=""):
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


def fake_exe(folder: Path, name: str, version_line: str, rc: int = 0) -> Path:
    path = folder / name
    path.write_text("#!/bin/sh\necho '%s'\nexit %d\n" % (version_line, rc))
    path.chmod(0o755)
    return path


class Tmp(unittest.TestCase):
    def setUp(self):
        routing_file = os.environ.pop("PENTACLE_GATE_ROUTING", None)
        if routing_file is not None:
            self.addCleanup(os.environ.__setitem__, "PENTACLE_GATE_ROUTING", routing_file)
        self._t = tempfile.TemporaryDirectory(prefix="ge-t-")
        self.tmp = Path(os.path.realpath(self._t.name))
        self.addCleanup(self._t.cleanup)


class AttemptReceipts(Tmp):
    def writer(self, **kw):
        return ga.AttemptWriter(self.tmp / "ev", kw.pop("attempt_id", ga.new_attempt_id()), identity={"spec_id": "s", "series_id": "x", "purpose": "acceptance"})

    def test_lifecycle_events_are_immutable_and_ordered(self):
        w = self.writer()
        w.emit("started")
        w.emit("prepared")
        w.emit("subject_started")
        w.emit("terminal", outcome="pass")
        names = sorted(p.name for p in w.dir.iterdir())
        self.assertEqual(names, ["0001-started.json", "0002-prepared.json", "0003-subject_started.json", "0004-terminal.json"])
        folded = ga.fold_attempt(w.dir)
        self.assertEqual((folded["status"], folded["primary_outcome"]), ("complete", "pass"))
        with self.assertRaises(ga.AttemptError):
            w.emit("terminal", outcome="pass")  # exactly one terminal

    def test_early_terminal_and_invalid_transition(self):
        w = self.writer()
        w.emit("started")
        with self.assertRaises(ga.AttemptError):
            w.emit("subject_started")  # cannot skip prepared
        with self.assertRaises(ga.AttemptError):
            w.emit("terminal", outcome="made_up")
        w.emit("terminal", outcome="setup_failure")
        self.assertEqual(ga.fold_attempt(w.dir)["primary_outcome"], "setup_failure")

    def test_crash_leaves_visible_incomplete_attempt(self):
        w = self.writer()
        w.emit("started")
        w.emit("prepared")
        folded = ga.fold_attempt(w.dir)
        self.assertEqual((folded["status"], folded["primary_outcome"], folded["last_state"]), ("incomplete", "incomplete", "prepared"))
        self.assertEqual(ga.build_index(self.tmp / "ev")["attempts"][0]["status"], "incomplete")

    def test_tamper_missing_sequence_and_event_after_terminal_invalidate(self):
        w = self.writer()
        for s in ("started", "prepared"):
            w.emit(s)
        w.emit("terminal", outcome="pass")
        (w.dir / "0002-prepared.json").unlink()
        self.assertIn("missing or duplicate sequence", ga.fold_attempt(w.dir)["problems"])
        w2 = self.writer()
        w2.emit("started")
        w2.emit("terminal", outcome="pass")
        body = json.loads((w2.dir / "0002-terminal.json").read_text())
        body["outcome"] = "setup_failure"
        (w2.dir / "0002-terminal.json").write_text(json.dumps(body))
        self.assertTrue(any("digest mismatch" in p for p in ga.fold_attempt(w2.dir)["problems"]))
        w3 = self.writer()
        w3.emit("started")
        w3.emit("terminal", outcome="pass")
        extra = json.loads((w3.dir / "0002-terminal.json").read_text())
        extra["seq"] = 3
        (w3.dir / "0003-prepared.json").write_text(json.dumps(extra))
        self.assertEqual(ga.fold_attempt(w3.dir)["status"], "invalid")

    def test_exclusive_create_refuses_second_owner(self):
        a = self.writer(attempt_id="same")
        a.emit("started")
        b = self.writer(attempt_id="same")
        with self.assertRaises(ga.AttemptError):
            b.emit("started")  # conflicting digest for sequence 1

    def test_index_is_derived_and_drift_is_reported(self):
        w = self.writer()
        w.emit("started")
        ga.write_index(self.tmp / "ev")
        self.assertEqual(ga.validate_index(self.tmp / "ev"), [])
        w.emit("terminal", outcome="pass")
        self.assertTrue(ga.validate_index(self.tmp / "ev"))
        self.assertEqual(ga.fold_attempt(w.dir)["status"], "complete")  # events stay authoritative

    def test_observations_and_manifest_are_idempotent_and_conflicts_fail(self):
        w = self.writer()
        w.emit("started")
        ga.record_observation(w.dir, "child1", {"outcome": "pass"})
        ga.record_observation(w.dir, "child1", {"outcome": "pass"})
        with self.assertRaises(ga.AttemptError):
            ga.record_observation(w.dir, "child1", {"outcome": "pass", "x": 1})
        self.assertEqual(ga.fold_attempt(w.dir)["status"], "incomplete")  # children never allocate root state
        manifest = self.tmp / "m.json"
        entry = {"attempt_id": w.attempt_id, "spec_id": "s"}
        ga.register_in_manifest(manifest, entry)
        ga.register_in_manifest(manifest, entry)
        self.assertEqual(len(json.loads(manifest.read_text())["attempts"]), 1)
        with self.assertRaises(ga.AttemptError):
            ga.register_in_manifest(manifest, dict(entry, spec_id="other"))
        manifest.write_text("not json")
        with self.assertRaises(ga.AttemptError):
            ga.register_in_manifest(manifest, entry)  # never overwrites a corrupt manifest


class ConfigFailsClosed(Tmp):
    def write(self, mutate):
        cfg = json.loads(json.dumps(REAL_CONFIG))
        mutate(cfg)
        path = self.tmp / "gate-env.json"
        path.write_text(json.dumps(cfg))
        return path

    def test_checked_in_config_loads(self):
        config = ge.load_config(HERE / "gate-env.json")
        self.assertEqual(config["schema"], "pentacle.gate-env.v1")
        workers = {name: target["unit_workers"] for name, target in config["profiles"]["pentacle"]["targets"].items()
                   if "unit_workers" in target}
        self.assertGreaterEqual(workers["v2-unit"], 2)
        self.assertEqual(workers.pop("v2-contract"), 2)
        self.assertTrue(all(value == workers["v2-unit"] for value in workers.values()))
        shard = config["profiles"]["pentacle"]["targets"]["v2-unit-ci-shard"]
        self.assertEqual((shard['gate'], shard['shardable'], shard.get('unit_workers', 1)), ('unit', True, 1))
        self.assertEqual(shard['timeout_s'], shard['max_timeout_s'])

    def test_shard_arguments_require_a_shardable_target_and_valid_pair(self):
        cases = [
            ("v2-merge", ["--shard-index", "0", "--shard-count", "6"]),
            ("v2-unit-ci-shard", ["--shard-index", "0"]),
            ("v2-unit-ci-shard", ["--shard-count", "6"]),
            ("v2-unit-ci-shard", ["--shard-index", "-1", "--shard-count", "6"]),
            ("v2-unit-ci-shard", ["--shard-index", "6", "--shard-count", "6"]),
        ]
        for index, (target, shard_args) in enumerate(cases):
            with self.subTest(target=target, shard_args=shard_args):
                evidence = self.tmp / ("ev-%d" % index)
                code = ge.main(["run", "--profile", "pentacle", "--workspace", str(self.tmp / "ws"),
                                "--evidence-dir", str(evidence), "--target", target, *shard_args])
                self.assertNotEqual(code, 0)
                self.assertEqual(ga.build_index(evidence)["attempts"][0]["primary_outcome"], "setup_failure")

    def test_malformed_variants_are_refused(self):
        bad = {
            "schema": lambda c: c.update(schema="other"),
            "target kind": lambda c: c["profiles"]["pentacle"]["targets"]["v2-unit"].update(kind="shell"),
            "timeout over max": lambda c: c["profiles"]["pentacle"]["targets"]["v2-unit"].update(timeout_s=99999),
            "unknown capability set": lambda c: c["profiles"]["pentacle"]["targets"]["v2-unit"].update(capabilities="nope"),
            "invalid required selection": lambda c: c["profiles"]["pentacle"]["targets"]["v2-pytest"].update(required_select="tests/test_x.py"),
            "no targets": lambda c: c["profiles"]["pentacle"].update(targets={}),
            "deadline budget": lambda c: c["deadline"].update(slack_s=-1),
            "tmux platform pins": lambda c: c["tools"]["tmux"].update(exact_major_minor={"darwin": "3.7"}),
            "zsh minimum": lambda c: c["tools"]["zsh"].update(minimum=5.9),
            "lsof rule": lambda c: c["tools"].update(lsof="optional"),
            "browser minimum": lambda c: c["tools"]["chrome"].update(minimum_major=True),
            "umask": lambda c: c.update(umask="099"),
        }
        for label, mutate in bad.items():
            with self.subTest(label), self.assertRaises(ge.SetupFailure):
                ge.load_config(self.write(mutate))
        broken = self.tmp / "broken.json"
        broken.write_text("{")
        with self.assertRaises(ge.SetupFailure):
            ge.load_config(broken)
        with self.assertRaises(ge.SetupFailure):
            ge.load_config(self.tmp / "missing.json")


class CLIInstructionInput(Tmp):
    def snapshot(self):
        root = self.tmp / "instructions"
        names = ["AGENTS.md", "docs/config/agent_orchestration.md"] + ["agents/" + name for name in
            ("qa_baseline.md", "documentation_baseline.md", "doc_qa_baseline.md", "nexus_baseline.md", "lead_baseline.md", "evaluator_baseline.md")]
        rows = []
        for name in names:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic snapshot\n")
            rows.append({"path": name, "sha256": ge.file_digest(path)})
        (root / "instruction-manifest.json").write_text(json.dumps({"files": rows, "provenance": {
            "source_root": str(self.tmp), "source_git_head": "a" * 40, "observed_at": "synthetic", "scope": "synthetic-only"}}))
        for path in [*root.rglob("*"), root]:
            path.chmod(0o555 if path.is_dir() else 0o444)
        def writable():
            for path in [root, *root.rglob("*")]:
                path.chmod(0o755 if path.is_dir() else 0o644)
        self.addCleanup(writable)
        return root

    def test_peer_rejects_a_different_valid_snapshot_before_preparing(self):
        root = self.snapshot()
        with mock.patch.dict(os.environ, {ge.ENV_NAME: str(root)}), mock.patch.object(ge, "ensure_python_env") as prepare:
            rc = ge.main(["run", "--workspace", str(self.tmp / "w"), "--profile", "pentacle",
                          "--target", "cli-pytest", "--select", "tests", "--pass-env", ge.ENV_NAME,
                          "--instruction-digest", "0"*64, "--evidence-dir", str(self.tmp / "out")])
            self.assertEqual(rc, 3)
            prepare.assert_not_called()
            [terminal] = (self.tmp / "out/attempts").glob("*/*terminal.json")
            self.assertEqual(json.loads(terminal.read_text())["first_failure"]["code"], "dependencies")

    def test_only_cli_declares_input_and_values_are_not_ambient(self):
        profile = REAL_CONFIG["profiles"]["pentacle"]
        self.assertEqual([name for name, target in profile["targets"].items() if ge.ENV_NAME in target.get("pass_env", [])], ["cli-pytest"])
        root = self.snapshot()
        identity = ge.instruction_snapshot(str(root))
        self.assertEqual(len(identity["files"]), 8)
        self.assertEqual(identity, ge.instruction_snapshot(str(root)))
        env = ge.build_env(REAL_CONFIG, profile, profile["targets"]["cli-pytest"], checkout=self.tmp, toolchain={},
            venv=None, home=self.tmp / "home", tmp=self.tmp / "tmp", locale_name="C.UTF-8", evidence=self.tmp,
            attempt_id="input", pass_env={ge.ENV_NAME: str(root)}, ambient={ge.ENV_NAME: "/untrusted"})
        self.assertEqual(env[ge.ENV_NAME], str(root))

    def test_absent_malformed_writable_and_content_drift_refuse(self):
        for value in (None, "relative", str(self.tmp / "absent")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ge.instruction_snapshot(value)
        root = self.snapshot()
        path = root / "AGENTS.md"
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "writable"):
            ge.instruction_snapshot(str(root))
        path.write_text("changed\n")
        path.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "content drift"):
            ge.instruction_snapshot(str(root))

    def test_extra_baseline_symlink_and_malformed_manifest_refuse(self):
        root = self.snapshot()
        (root / "agents").chmod(0o755)
        extra = root / "agents/extra_baseline.md"
        extra.write_text("unexpected\n")
        extra.chmod(0o444)
        (root / "agents").chmod(0o555)
        with self.assertRaisesRegex(ValueError, "membership"):
            ge.instruction_snapshot(str(root))
        (root / "agents").chmod(0o755)
        extra.unlink()
        extra.symlink_to(root / "AGENTS.md")
        with self.assertRaisesRegex(ValueError, "symlink"):
            ge.instruction_snapshot(str(root))
        extra.unlink()
        (root / "agents").chmod(0o555)
        manifest = root / "instruction-manifest.json"
        manifest.chmod(0o644)
        manifest.write_text("{")
        manifest.chmod(0o444)
        with self.assertRaisesRegex(ValueError, "malformed"):
            ge.instruction_snapshot(str(root))


class ToolchainResolution(Tmp):
    def config(self):
        cfg = ge.load_config()
        cfg["search_path"] = {"darwin": [], "linux": []}
        cfg["system_path"] = []
        return cfg

    def test_daemon_node_closure_with_separate_tool_directories(self):
        cfg = self.config()
        profile = cfg["profiles"]["pentacle"]
        dirs = {name: self.tmp / name for name in ("python", "tmux", "node")}
        for folder in dirs.values():
            folder.mkdir()
        fake_exe(dirs["python"], "python3.13", "Python 3.13.15")
        fake_exe(dirs["tmux"], "tmux", "tmux 3.4")
        fake_exe(dirs["node"], "node", "v22.4.1")
        ambient = os.pathsep.join(str(p) for p in dirs.values())
        for name in ("v2-unit", "v2-smoke", "v2-merge", "v2-merge-ci", "v2-pytest"):
            with self.subTest(target=name):
                target = profile["targets"][name]
                self.assertIn("node", target["needs"])
                tools, failures = ge.resolve_toolchain(cfg, target["needs"], ambient_path=ambient, system="linux")
                self.assertEqual(failures, [])
                env = ge.build_env(cfg, profile, target, checkout=self.tmp / "co", toolchain=tools,
                                   venv=None, home=self.tmp / "h", tmp=self.tmp / "t", locale_name="C.UTF-8",
                                   evidence=self.tmp / "e", attempt_id="split-tools", pass_env={}, ambient={})
                child = subprocess.run(["node", "--version"], env=env, capture_output=True, text=True)
                self.assertEqual((child.returncode, child.stdout.strip()), (0, "v22.4.1"))

    def test_missing_node_has_named_setup_diagnostic(self):
        tools, failures = ge.resolve_toolchain(self.config(), ["node"], ambient_path=str(self.tmp), system="linux")
        self.assertEqual(tools, {})
        self.assertEqual([f["code"] for f in failures], ["missing_node"])
        self.assertIn("node 22", failures[0]["detail"])

    def test_wrong_node_major_is_rejected_and_right_one_found(self):
        old, new = self.tmp / "old", self.tmp / "new"
        old.mkdir(), new.mkdir()
        fake_exe(old, "node", "v20.1.0")
        fake_exe(new, "node", "v22.4.1")
        fake_exe(new, "npm", "10.9.0")
        found, failures = ge.resolve_toolchain(self.config(), ["node", "npm"], ambient_path="%s:%s" % (old, new), system="linux")
        self.assertEqual(failures, [])
        self.assertEqual(found["node"]["version"], "22.4.1")
        self.assertEqual(Path(found["npm"]["path"]).parent, new)  # npm comes from node's own directory

    def test_missing_npm_is_a_setup_failure_not_a_guessed_path(self):
        d = self.tmp / "n"
        d.mkdir()
        fake_exe(d, "node", "v22.4.1")
        found, failures = ge.resolve_toolchain(self.config(), ["node", "npm"], ambient_path=str(d), system="linux")
        self.assertEqual([f["code"] for f in failures], ["toolchain"])
        self.assertIn("npm", failures[0]["detail"])
        self.assertNotIn("npm-cli.js", failures[0]["detail"] + failures[0]["remediation"])

    def test_env_node_shebang_npm_is_resolved_with_its_own_directory_on_path(self):
        # Real npm is `#!/usr/bin/env node`; the version probe must find node next to it (regression: first npm cold run).
        d = self.tmp / "n"
        d.mkdir()
        fake_exe(d, "node", "v22.4.1")
        (d / "npm").write_text("#!/usr/bin/env node\n")
        (d / "npm").write_text("#!/bin/sh\nnode --version >/dev/null 2>&1 || exit 127\necho 10.9.0\n")
        (d / "npm").chmod(0o755)
        found, failures = ge.resolve_toolchain(self.config(), ["node", "npm"], ambient_path=str(d), system="linux")
        self.assertEqual((failures, found["npm"]["version"]), ([], "10.9.0"))

    def test_npm_that_does_not_run_is_rejected(self):
        d = self.tmp / "n"
        d.mkdir()
        fake_exe(d, "node", "v22.4.1")
        fake_exe(d, "npm", "boom", rc=1)
        _, failures = ge.resolve_toolchain(self.config(), ["node", "npm"], ambient_path=str(d), system="linux")
        self.assertTrue(failures and "does not report a version" in failures[0]["detail"])

    def test_independent_faults_are_reported_together(self):
        _, failures = ge.resolve_toolchain(self.config(), ["python", "node", "npm", "tmux"], ambient_path=str(self.tmp), system="linux")
        self.assertGreaterEqual(len(failures), 3)

    def test_tmux_uses_its_own_version_flag(self):
        d = self.tmp / "t"
        d.mkdir()
        (d / "tmux").write_text('#!/bin/sh\n[ "$1" = "-V" ] && echo "tmux 3.5a" && exit 0\nexit 1\n')
        (d / "tmux").chmod(0o755)
        found, failures = ge.resolve_toolchain(self.config(), ["tmux"], ambient_path=str(d), system="linux")
        self.assertEqual((failures, found["tmux"]["version"]), ([], "3.5"))


class ChildEnvironment(Tmp):
    def build(self, **kw):
        profile = REAL_CONFIG["profiles"]["pentacle"]
        target = dict(profile["targets"]["v2-unit"], **kw.pop("target", {}))
        tool = {"tmux": {"path": "/opt/homebrew/bin/tmux"}, "python": {"path": "/x/python"}}
        return ge.build_env(REAL_CONFIG, profile, target, checkout=self.tmp / "co", toolchain=tool, venv=self.tmp / "venv", home=self.tmp / "h", tmp=self.tmp / "t",
                            locale_name="en_US.UTF-8", evidence=self.tmp / "e", attempt_id="a1", pass_env=kw.pop("pass_env", {}), ambient=kw.pop("ambient", {}))

    def test_hostile_ambient_flags_cannot_reach_the_child(self):
        hostile = {"MAKEFLAGS": "-j99", "TMUX": "/tmp/x,1,0", "AWS_SECRET_ACCESS_KEY": "s", "PYTEST_ADDOPTS": "-k nothing", "HOME": "/real/home",
                   "PYTHONPATH": "/evil", "LC_ALL": "C", "NODE_OPTIONS": "--require=/evil.js", "V2_UNIT_TIMEOUT_S": "1"}
        with mock.patch.dict(os.environ, hostile):
            env = self.build(ambient=dict(os.environ))
        for name in ("MAKEFLAGS", "TMUX", "AWS_SECRET_ACCESS_KEY", "PYTEST_ADDOPTS", "NODE_OPTIONS", "V2_UNIT_TIMEOUT_S"):
            self.assertNotIn(name, env)
        self.assertEqual(env["HOME"], str(self.tmp / "h"))
        self.assertEqual(env["LC_ALL"], "en_US.UTF-8")
        self.assertNotIn("/evil", env["PYTHONPATH"])
        self.assertEqual(env["PENTACLE_TEST_STRICT_CAPABILITIES"], "1")
        self.assertTrue(env["PATH"].startswith(str(self.tmp / "venv" / "bin")))
        self.assertNotIn("/real/home", json.dumps(env))

    def test_only_individually_declared_names_pass(self):
        with self.assertRaises(ge.SetupFailure):
            self.build(pass_env={"SOAK_TIER": "short"})
        env = self.build(target={"pass_env": ["SOAK_TIER"]}, pass_env={"SOAK_TIER": "short"})
        self.assertEqual(env["SOAK_TIER"], "short")
        with self.assertRaises(ge.SetupFailure):
            self.build(target={"pass_env": ["bad name"]}, pass_env={"bad name": "x"})

    def test_pytest_addopts_only_as_fixed_profile_value(self):
        self.assertEqual(self.build(target={"pytest_addopts": "-p no:cacheprovider"})["PYTEST_ADDOPTS"], "-p no:cacheprovider")


class Layout(Tmp):
    def test_good_layout_has_no_findings(self):
        co, ws, ev = self.tmp / "co", self.tmp / "ws", self.tmp / "ev"
        for p in (co, ws, ev):
            p.mkdir()
        home, tmp, base = ge.scratch_paths(ws, self.tmp / "t", "abcdef0123")
        self.assertEqual(ge.check_layout(co, ws, ev, home, tmp, base, 200), [])
        self.assertEqual(base.parent, tmp)

    def test_home_or_evidence_under_basetemp_and_checkout_are_refused(self):
        co, ws = self.tmp / "co", self.tmp / "ws"
        co.mkdir(), ws.mkdir()
        tmp = self.tmp / "t"
        base = tmp / "b"
        findings = ge.check_layout(co, ws, base / "ev", base / "home", tmp, base, 200)
        self.assertGreaterEqual(len([f for f in findings if "nested" in f["detail"]]), 2)
        inside = ge.check_layout(co, ws, co / "ev", ws / "h", tmp, base, 200)
        self.assertTrue(any("source checkout" in f["detail"] for f in inside))
        outside = ge.check_layout(co, ws, self.tmp / "ev", ws / "h", tmp, ws / "elsewhere", 200)
        self.assertTrue(any("not under TMPDIR" in f["detail"] for f in outside))

    def test_long_tmpdir_is_refused_with_socket_reason(self):
        findings = ge.check_layout(self.tmp / "co", self.tmp / "ws", self.tmp / "ev", self.tmp / "h", self.tmp / ("x" * 60), self.tmp / ("x" * 60) / "b", 48)
        self.assertTrue(any("socket" in f["detail"] for f in findings))


class PreflightFaults(Tmp):
    """Disposable counterparts of the two B07 setup failures, plus the rest."""

    def test_denied_ps_is_a_setup_failure_before_subject_launch(self):
        def denied(*a, **k):
            raise PermissionError(1, "Operation not permitted")
        with mock.patch.object(ge.sys, "platform", "darwin"):
            failures = ge.check_process_listing(denied, {"PATH": "/bin"})
        self.assertEqual([f["code"] for f in failures], ["capability"])
        self.assertIn("ps", failures[0]["detail"])

    def test_ps_with_no_rows_is_refused(self):
        with mock.patch.object(ge.sys, "platform", "darwin"):
            self.assertTrue(ge.check_process_listing(lambda *a, **k: done(0, ""), {}))
            self.assertEqual(ge.check_process_listing(lambda *a, **k: done(0, " 1 1 Ss\n"), {}), [])

    def test_dependency_mismatch_and_missing_are_reported(self):
        req = self.tmp / "r.txt"
        req.write_text("websockets==17.0.1\nboto3>=1.34\n# c\n")
        wrong = lambda *a, **k: done(0, json.dumps([["websockets", "16.0"]]))  # noqa: E731
        failures = ge.check_dependencies(wrong, Path("/v/python"), {}, [req])
        self.assertEqual(len(failures), 2)
        right = lambda *a, **k: done(0, json.dumps([["websockets", "17.0.1"], ["boto3", "1.40"]]))  # noqa: E731
        self.assertEqual(ge.check_dependencies(right, Path("/v/python"), {}, [req]), [])

    def test_required_capability_absence_refuses(self):
        out = json.dumps({"tmux usable": ["absent", "tmux executable unavailable"], "ps argv readable": ["available", "ok"]})
        failures = ge.check_capabilities(lambda *a, **k: done(0, out), Path("/v/python"), {}, self.tmp, ["tmux usable", "ps argv readable"])
        self.assertEqual(len(failures), 1)
        self.assertIn("tmux usable", failures[0]["detail"])
        self.assertTrue(ge.check_capabilities(lambda *a, **k: done(1, ""), Path("/v/python"), {}, self.tmp, ["x"]))

    def test_selection_rejects_traversal_flags_and_foreign_patterns(self):
        target = REAL_CONFIG["profiles"]["pentacle"]["targets"]["v2-pytest"]
        co = self.tmp / "co"
        (co / "services/chat-stream-v2/tests").mkdir(parents=True)
        (co / "services/chat-stream-v2/tests/test_a.py").write_text("")
        guards = ["tests/test_capabilities.py::" + name for name in (
            "test_changed_test_skip_calls_are_confined_to_requires",
            "test_sigkill_reaping_remains_tracked_without_skip",
            "test_fixture_manifest_is_explicitly_synthetic_and_hash_pinned",
            "test_scope_manifest_covers_all_new_portability_tests")]
        (co / "services/chat-stream-v2/tests/test_capabilities.py").write_text("")
        self.assertEqual(ge.validate_selection(target, ["tests/test_a.py::test_x"], co), ["tests/test_a.py::test_x", *guards])
        self.assertEqual(ge.validate_selection(target, ["tests/test_capabilities.py"], co), ["tests/test_capabilities.py"])
        self.assertEqual(ge.validate_selection(target, [guards[0]], co), guards)
        for bad in ("../x.py", "--co", "/etc/passwd", "tests/test_missing.py", "tests/test_a.py; rm -rf /", "tests/conftest.py"):
            with self.subTest(bad), self.assertRaises(ge.SetupFailure):
                ge.validate_selection(target, [bad], co)
        with self.assertRaises(ge.SetupFailure):
            ge.validate_selection(REAL_CONFIG["profiles"]["pentacle"]["targets"]["v2-unit"], ["tests/test_a.py"], co)


class PreparedCache(Tmp):
    def fakes(self):
        calls = []

        def run(cmd, **k):
            calls.append(list(cmd))
            if "venv" in cmd:
                (Path(cmd[-1]) / "bin").mkdir(parents=True)
                (Path(cmd[-1]) / "bin" / "python").write_text("")
            if "-c" in cmd and "importlib.metadata" in cmd[-1]:
                return done(0, json.dumps(self.frozen))
            return done(0)
        return run, calls

    def setUp(self):
        super().setUp()
        self.frozen = [["websockets", "17.0.1"]]
        self.co = self.tmp / "co"
        (self.co / "req").mkdir(parents=True)
        (self.co / "req/r.txt").write_text("websockets==17.0.1\n")
        self.profile = {"python_requirements": ["req/r.txt"], "python_editable": []}
        self.tool = {"python": {"path": "/p/python3.13", "version": "3.13.15", "sha256": "aa"}}

    def prepare(self, run, rebuild=False):
        return ge.ensure_python_env(run, REAL_CONFIG, self.profile, self.tool, self.co, self.tmp / "prep", {}, rebuild, lambda m: None)

    def test_warm_repeat_reuses_only_matching_inputs(self):
        run, calls = self.fakes()
        venv, info, failures = self.prepare(run)
        self.assertEqual((failures, info["reused"]), ([], False))
        installs = [c for c in calls if "install" in c]
        self.assertEqual(len(installs), 1)
        venv2, info2, failures2 = self.prepare(run)
        self.assertEqual((failures2, info2["reused"]), ([], True))
        self.assertEqual(len([c for c in calls if "install" in c]), 1)  # no second install

    def test_changed_dependency_or_profile_changes_the_cache_key(self):
        base = ge.prepared_key(REAL_CONFIG, "pentacle", self.profile, self.tool, self.co, False)
        (self.co / "req/r.txt").write_text("websockets==17.0.2\n")
        self.assertNotEqual(base, ge.prepared_key(REAL_CONFIG, "pentacle", self.profile, self.tool, self.co, False))
        self.assertNotEqual(base, ge.prepared_key(REAL_CONFIG, "pentacle", dict(self.profile, pythonpath=["x"]), self.tool, self.co, False))

    def test_drifted_prepared_env_is_refused_not_silently_reused(self):
        run, _ = self.fakes()
        self.prepare(run)
        self.frozen = [["websockets", "99.0"]]
        _, _, failures = self.prepare(run)
        self.assertEqual([f["code"] for f in failures], ["cache"])
        _, info, failures = self.prepare(run, rebuild=True)  # explicit rebuild removes only the owned dir
        self.assertEqual((failures, info["reused"]), ([], False))


class Classification(Tmp):
    def test_web_scenario_verdict_read(self):
        self.assertEqual(gw.read_scenario_results(None), {})
        verdict = self.tmp / 'run/web_gate/verdict.json'
        verdict.parent.mkdir(parents=True)
        verdict.write_text('{')
        self.assertEqual(gw.read_scenario_results(self.tmp), {})
        verdict.write_text('[]')
        self.assertEqual(gw.read_scenario_results(self.tmp), {})
        verdict.unlink()
        self.assertEqual(gw.read_scenario_results(self.tmp), {})
        results = {'scenarios_passed': 3, 'scenarios_failed': 1, 'failed_scenarios': ['first']}
        verdict.write_text(json.dumps(dict(results, status='FAIL')))
        self.assertEqual(gw.read_scenario_results(self.tmp), results)

    def test_web_scenario_outcomes(self):
        summary = self.tmp / 'web.json'
        results = {'scenarios_passed': 3, 'scenarios_failed': 2, 'failed_scenarios': ['first', 'second']}
        summary.write_text(json.dumps({'phases': [dict(name='browser', returncode=1, **results)]}))
        outcome, failure, secondary = ge.classify_web(summary, 1, False)
        self.assertEqual((outcome, failure), ('product_failure', {'stage': 'subject', 'code': 'test_failures'}))
        for key, value in results.items():
            self.assertEqual(secondary[key], value)
        for extra in ({}, {'scenarios_passed': 1, 'scenarios_failed': 0, 'failed_scenarios': []}):
            summary.write_text(json.dumps({'phases': [dict(name='browser', returncode=1, **extra)]}))
            self.assertEqual(ge.classify_web(summary, 1, False)[:2],
                             ('harness_failure', {'stage': 'subject', 'code': 'web_gate_failed'}))
        summary.write_text(json.dumps({'phases': [{'name': 'browser', 'returncode': 0},
                                                   {'name': 'interrupt', 'returncode': 0}]}))
        self.assertEqual(ge.classify_web(summary, 0, False), ('pass', None, {'phases': 2}))

    def evidence(self, tier):
        path = self.tmp / "e.json"
        path.write_text(json.dumps({"tiers": [tier]}))
        return path

    def test_run_gate_outcomes(self):
        cases = [
            ({"tier": "unit", "passed": True}, 0, "pass"),
            ({"tier": "unit", "passed": False, "reason": "ambient_tmux"}, 1, "setup_failure"),
            ({"tier": "unit", "passed": False, "reason": "test_failures", "counts": {"failures": 2, "errors": 0}}, 1, "product_failure"),
            ({"tier": "unit", "passed": False, "reason": "test_failures", "counts": {"failures": 0, "errors": 3}}, 1, "product_failure"),
            ({"tier": "unit", "passed": False, "reason": "test_failures", "counts": {"failures": 0, "errors": 0}}, 1, "unknown"),
            ({"tier": "unit", "passed": False, "reason": "timeout"}, 124, "timeout_unclassified"),
            ({"tier": "unit", "passed": False, "reason": "missing_junit"}, 1, "harness_failure"),
        ]
        for tier, rc, expected in cases:
            with self.subTest(expected, reason=tier.get("reason")):
                self.assertEqual(ge.classify_run_gate(self.evidence(tier), rc, False, False)[0], expected)
        # a setup ERROR alone is still a failed unit tier, under the runner's own code
        setup_error = {"tier": "unit", "passed": False, "primary_outcome": "test_failures", "counts": {"failures": 0, "errors": 1}}
        self.assertEqual(ge.classify_run_gate(self.evidence(setup_error), 1, False, False)[:2],
                         ("product_failure", {"stage": "unit", "code": "test_failures"}))
        self.assertEqual(ge.classify_run_gate(self.tmp / "none.json", 1, False, False)[0], "harness_failure")
        self.assertEqual(ge.classify_run_gate(self.tmp / "none.json", 1, True, False)[0], "timeout_unclassified")

    def test_run_gate_deadline_runner_fields_are_read(self):
        def tier(**kw):
            return dict({"tier": "unit", "passed": False, "reason": "x", "primary_outcome": "x"}, **kw)

        def fold(data, rc=1):
            path = self.tmp / "e.json"
            path.write_text(json.dumps(data))
            return ge.classify_run_gate(path, rc, False, False)
        out, ff, sec = fold({"finished": True, "tiers": [tier(primary_outcome="deadline_envelope_exceeded", reason="deadline_envelope_exceeded")]})
        self.assertEqual((out, ff["code"]), ("setup_failure", "deadline_envelope_exceeded"))
        self.assertEqual(fold({"finished": False, "tiers": []})[0], "incomplete")
        self.assertEqual(fold({"finished": True, "tiers": [tier(primary_outcome="evidence_incomplete", secondary_outcomes=["journal_incomplete"])]})[::2],
                         ("harness_failure", {"reporting": ["journal_incomplete"]}))
        self.assertEqual(fold({"finished": True, "tiers": [tier(primary_outcome="pytest_failed", termination={"kind": "external_signal"})]})[0], "cancelled")
        self.assertEqual(fold({"finished": True, "tiers": [tier(primary_outcome="pytest_failed", termination={"kind": "subject_signal", "signal": "SIGKILL"})]})[0], "harness_failure")
        # primary_outcome wins over the legacy reason; failures still split product from unknown
        self.assertEqual(fold({"finished": True, "tiers": [tier(reason="old", primary_outcome="test_failures", counts={"failures": 1})]})[0], "product_failure")
        # a green primary keeps reporting facts as secondaries and is still a pass
        self.assertEqual(fold({"finished": True, "tiers": [{"tier": "unit", "passed": True, "primary_outcome": None, "secondary_outcomes": ["output_truncated"]}]}, rc=0)[::2],
                         ("pass", {"reporting": ["output_truncated"], "tiers": ["unit"]}))

    def test_advisory_timeout_uses_verified_blocking_witness(self):
        junit, final = self.tmp / 'j.xml', self.tmp / 'j.final'
        junit.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0"/>')
        source = {'sha': 'abc', 'dirty': False}
        witness = {'complete': True, 'repo_root': str(self.tmp), 'source_before': source,
                   'source_after': source, 'blocking_returncode': 0, 'junit': str(junit.resolve()),
                   'junit_sha256': hashlib.sha256(junit.read_bytes()).hexdigest()}
        final.write_text(json.dumps(witness))
        with mock.patch.object(ge.subprocess, 'check_output', side_effect=['abc\n', ''] * 3):
            outcome, _, facts = ge.classify_quarantine_pytest(junit, final, 124, True, False)
            self.assertEqual((outcome, facts['advisory']), ('pass', 'timed_out'))
            junit.write_text('<testsuite tests="1" failures="1"/>')
            self.assertEqual(ge.classify_quarantine_pytest(junit, final, 124, True, False)[0], 'timeout_unclassified')
            self.assertEqual(ge.classify_quarantine_pytest(junit, final, 0, False, False)[0], 'product_failure')

    def test_native_worker_completion_failure_has_no_product_assertion(self):
        summary = self.tmp / 's.json'
        incomplete = {'file': 'worker', 'status': 'fail', 'reason': 'node_completion_incomplete',
                      'cleanup': {'status': 'clean'}, 'execution': {'exitCode': 0}}
        assertion = {'file': 'sibling', 'status': 'fail', 'cleanup': {'status': 'clean'}, 'execution': {'exitCode': 1}}
        for rows, expected in (([incomplete], 'harness_failure'), ([assertion, incomplete], 'product_failure')):
            summary.write_text(json.dumps({'exit_code': 1, 'files': rows}))
            outcome, _, secondary = ge.classify_npm(summary, 1, False, False)
            self.assertEqual(outcome, expected)
            self.assertEqual(secondary['incomplete_files'], ['worker'])
        incomplete['failures'] = [{'test': 'worker::early assertion', 'assertion_digest': '1' * 64}]
        summary.write_text(json.dumps({'exit_code': 1, 'files': [incomplete]}))
        outcome, _, secondary = ge.classify_npm(summary, 1, False, False)
        self.assertEqual(outcome, 'harness_failure')
        self.assertEqual(secondary['observed_assertions'], incomplete['failures'])

    def test_pytest_and_npm_outcomes(self):
        junit = self.tmp / "j.xml"
        junit.write_text('<testsuite tests="3" failures="1" errors="0" skipped="0"/>')
        self.assertEqual(ge.classify_pytest(junit, 1, False, False)[0], "product_failure")
        junit.write_text('<testsuite tests="3" failures="0" errors="0" skipped="0"/>')
        self.assertEqual(ge.classify_pytest(junit, 0, False, False)[0], "pass")
        junit.write_text('<testsuite tests="0" failures="0" errors="0" skipped="0"/>')
        self.assertEqual(ge.classify_pytest(junit, 5, False, False)[0], "harness_failure")
        summary = self.tmp / "s.json"
        summary.write_text(json.dumps({"exit_code": 0, "files": [{"file": "a", "status": "pass", "cleanup": {"status": "clean"}}]}))
        self.assertEqual(ge.classify_npm(summary, 0, False, False)[0], "pass")
        summary.write_text(json.dumps({"exit_code": 1, "files": [{"file": "a", "status": "fail", "cleanup": {"status": "clean"}, "execution": {"exitCode": 1}}]}))
        self.assertEqual(ge.classify_npm(summary, 1, False, False)[0], "product_failure")
        summary.write_text(json.dumps({"exit_code": 1, "files": [{"file": "a", "status": "timeout", "cleanup": {"status": "clean"}}]}))
        self.assertEqual(ge.classify_npm(summary, 1, False, False)[0], "timeout_unclassified")


class DeadlineEnvelope(Tmp):
    """gate_env hands run_gate a finite --deadline-seconds only when that runner supports it."""

    def command(self, gate, runner_text):
        service = self.tmp / "svc"
        (service / "tools").mkdir(parents=True, exist_ok=True)
        (service / "tools" / "run_gate.py").write_text(runner_text)
        target = dict(REAL_CONFIG["profiles"]["pentacle"]["targets"]["v2-" + gate], timeout_s=900 if gate != "merge" else 1800)
        target.pop("unit_workers", None)  # existing serial/deadline and legacy controls
        target.pop("tier_timeouts", None)  # exercise the legacy equal-tier path
        command, results = ge.build_command(REAL_CONFIG, target, self.tmp / "venv", self.tmp, service, self.tmp / "ev", self.tmp / "t" / "b", [], target["timeout_s"], {})
        return command, results

    def test_deadline_covers_tiers_preflight_and_reserve(self):
        command, results = self.command("merge", "parser.add_argument('--deadline-seconds')")
        self.assertEqual(command[command.index("--timeout-seconds") + 1], "600")
        check_s = sum(REAL_CONFIG["deadline"]["merge_check_bounds_s"].values())
        self.assertEqual(command[command.index("--deadline-seconds") + 1], str(600 * 3 + 45 + 60 + 30 + check_s))
        self.assertEqual(results["wall_s"], 600 * 3 + 45 + 60 + 30 + 30 + check_s)
        unit, results = self.command("unit", "--deadline-seconds")
        self.assertEqual(unit[unit.index("--deadline-seconds") + 1], str(900 + 45 + 60 + 30))
        service = self.tmp / "svc"
        for gate in ("unit", "merge"):
            target = dict(REAL_CONFIG["profiles"]["pentacle"]["targets"]["v2-" + gate], unit_workers=2)
            command, _ = ge.build_command(REAL_CONFIG, target, self.tmp / "venv", self.tmp, service,
                                           self.tmp / "ev", self.tmp / "t/b", [], target["timeout_s"], {})
            self.assertEqual(command[command.index("--unit-workers") + 1], "2")
        target = dict(REAL_CONFIG['profiles']['pentacle']['targets']['v2-unit-ci-shard'])
        unsharded, _ = ge.build_command(REAL_CONFIG, target, self.tmp / 'venv', self.tmp, service,
                                        self.tmp / 'ev', self.tmp / 't/b', [], target['timeout_s'], {})
        self.assertNotIn('--shard-index', unsharded)
        sharded, result = ge.build_command(REAL_CONFIG, target, self.tmp / 'venv', self.tmp, service,
                                           self.tmp / 'ev', self.tmp / 't/b', [], target['timeout_s'], {},
                                           shard_index=0, shard_count=6)
        self.assertEqual(sharded[-4:], ['--shard-index', '0', '--shard-count', '6'])
        self.assertEqual(sharded[:-4], unsharded)
        self.assertEqual(sharded[sharded.index('--deadline-seconds') + 1], str(target['timeout_s'] + 135))

    def test_older_runner_without_the_flag_keeps_the_wall_bound(self):
        command, results = self.command("unit", "parser.add_argument('--timeout-seconds')")
        self.assertNotIn("--deadline-seconds", command)
        self.assertNotIn("--unit-workers", command)
        self.assertEqual(results["wall_s"], 900 + REAL_CONFIG["reserve_s"])


class ProcessStartIdentity(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "macOS ps start-time identity")
    def test_real_pid_identity_is_independent_of_timezone_and_locale(self):
        path = HERE.parent / "services" / "chat-stream-v2" / "tools" / "gate_owner_manifest.py"
        spec = importlib.util.spec_from_file_location("owner_identity_test", path)
        owner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(owner)
        expected = subprocess.run(
            ["/bin/ps", "-p", str(os.getpid()), "-o", "lstart="],
            env=dict(os.environ, TZ="UTC0", LC_ALL="C"),
            capture_output=True, text=True, check=True, timeout=2,
        ).stdout.strip()
        self.assertTrue(expected)
        for tz in ("", None, "UTC0", "CST6CDT", "JST-9"):
            with self.subTest(TZ=tz), mock.patch.dict(os.environ, LC_ALL="en_US.UTF-8"):
                if tz is None:
                    os.environ.pop("TZ", None)
                else:
                    os.environ["TZ"] = tz
                before = dict(os.environ)
                self.assertEqual(owner.process_start_identity(os.getpid()), expected)
                self.assertEqual(dict(os.environ), before)


class EntrypointReceipts(Tmp):
    def test_advisory_files_follow_effective_inventory(self):
        target = REAL_CONFIG["profiles"]["pentacle"]["targets"]["v2-quarantined"]
        inventory = self.tmp / "scripts/quarantine-v2.json"
        inventory.parent.mkdir()
        test_dir = self.tmp / "services/chat-stream-v2/tests"
        test_dir.mkdir(parents=True)
        (test_dir / "test_new.py").write_text("")
        inventory.write_text(json.dumps({"version": 2, "nonblocking_tests": [
            {"id": "daemon::tests/test_new.py::test_case", "owner": "fixture", "reason": "fixture", "expires": "2099-01-01"}]}))
        def git(*args):
            subprocess.run(['git', '-C', str(self.tmp), *args], check=True, capture_output=True)
        git('init', '-q')
        git('config', 'user.name', 'fixture')
        git('config', 'user.email', 'fixture@example.test')
        git('add', '.')
        git('commit', '-qm', 'accepted base')
        git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.assertEqual(ge.validate_selection(target, [], self.tmp), ["tests/test_new.py"])
        inventory.write_text("invalid")
        with self.assertRaises(ge.SetupFailure):
            ge.validate_selection(target, [], self.tmp)

    """End-to-end through main(): the started receipt precedes everything."""

    def setUp(self):
        self._t = tempfile.TemporaryDirectory(prefix="ge-t-", dir="/tmp")
        self.tmp = Path(os.path.realpath(self._t.name))
        self.addCleanup(self._t.cleanup)

    def run_main(self, *extra, patch_load=None):
        argv = ["run", "--profile", "pentacle", "--workspace", str(self.tmp / "ws"), "--evidence-dir", str(self.tmp / "ev"), "--checkout", str(self.tmp / "co"),
                "--tmp-root", str(self.tmp / "tr"), *extra]
        (self.tmp / "co").mkdir(exist_ok=True)
        with mock.patch.object(ge, "source_identity", return_value={"sha": "x", "dirty": False}):
            if patch_load:
                with mock.patch.object(ge, "load_config", side_effect=patch_load):
                    return ge.main(argv)
            return ge.main(argv)

    def attempts(self):
        return ga.build_index(self.tmp / "ev")["attempts"]

    def npm_python_case(self, version, *, undeclared=False):
        cfg = json.loads(json.dumps(REAL_CONFIG))
        cfg['search_path'] = {'darwin': [], 'linux': []}
        cfg['system_path'] = []
        target = cfg['profiles']['pentacle']['targets']['npm-test']
        if undeclared:
            target['needs'] = [n for n in target['needs'] if n != 'python']
        tools = self.tmp / 'tools'
        tools.mkdir()
        fake_exe(tools, 'node', 'v22.4.1')
        fake_exe(tools, 'npm', '10.9.0')
        if version:
            fake_exe(tools, 'python3', 'Python ' + version)
        # Real resolver rejects missing/wrong versions before any subject launch.
        resolved = ge.resolve_toolchain(cfg, target['needs'], ambient_path=str(tools), system='linux')
        observed = []
        venv = self.tmp / 'venv'
        def subject(command, **kw):
            env = kw['env']
            interpreter = env.get('PENTACLE_PYTHON', 'python3')
            observed.append((interpreter, env.get('V2_PYTHON_BIN')))
            # Deterministic model of the Python-3.9 probe: a bare fallback fails.
            rc = 0 if interpreter == str(venv / 'bin/python') else 1
            return SimpleNamespace(pid=123456789, returncode=rc, wait=lambda **k: rc, poll=lambda: rc)
        with mock.patch.multiple(ge, load_config=lambda *a: cfg,
                resolve_toolchain=lambda *a: resolved, pick_locale=lambda *a: ('C.UTF-8', None),
                check_layout=lambda *a: [], prepared_key=lambda *a: 'fixture', ensure_python_env=lambda *a: (venv, {'reused': True}, []),
                ensure_npm_env=lambda *a: ({'reused': True}, []), check_scratch=lambda *a: [],
                check_node_npm=lambda *a: [], check_dependencies=lambda *a: [],
                check_process_listing=lambda *a: [], group_alive=lambda *a: False,
                discover_npm_files=lambda *a: set(),
                build_command=lambda *a: (['npm', 'test'], {'cwd': self.tmp, 'classify':
                    lambda rc, to: ('pass' if rc == 0 else 'product_failure', None, {})})), \
                mock.patch.object(ge.subprocess, 'run', return_value=done()), \
                mock.patch.object(ge.subprocess, 'Popen', side_effect=subject):
            code = self.run_main('--target', 'npm-test', '--spec', 's', '--series', 'npm-python', '--purpose', 'negative_control')
        events = [json.loads(p.read_text()) for p in sorted((self.tmp / 'ev/attempts').glob('*/*.json'))]
        return code, observed, events, venv

    def test_npm_declared_python_missing_stops_before_subject(self):
        code, observed, events, _ = self.npm_python_case(None)
        self.assertEqual(code, 3)
        self.assertEqual(observed, [])
        self.assertEqual([e['state'] for e in events], ['started', 'terminal'])
        self.assertEqual(events[-1]['outcome'], 'setup_failure')
        self.assertIn('python 3.13', events[-1]['detail']['failures'][0]['detail'])

    def test_npm_declared_python_wrong_version_stops_before_subject(self):
        code, observed, events, _ = self.npm_python_case('3.9.0')
        self.assertEqual(code, 3)
        self.assertEqual(observed, [])
        self.assertIn('3.9.0', events[-1]['detail']['failures'][0]['detail'])

    def test_npm_undeclared_python_reaches_wrong_interpreter_control(self):
        code, observed, events, _ = self.npm_python_case('3.9.0', undeclared=True)
        self.assertEqual(code, 1)
        self.assertEqual(observed, [('python3', None)])
        self.assertIn('subject_started', [e['state'] for e in events])
        self.assertEqual(events[-1]['outcome'], 'product_failure')

    def test_npm_declared_python_is_provisioned_injected_and_recorded(self):
        code, observed, events, venv = self.npm_python_case('3.13.1')
        self.assertEqual(code, 0)
        self.assertEqual(observed, [(str(venv / 'bin/python'), str(venv / 'bin/python'))])
        prepared = next(e for e in events if e['state'] == 'prepared')
        self.assertEqual(prepared['toolchain']['python']['version'], '3.13.1')
        self.assertIn('PENTACLE_PYTHON', prepared['env_names'])

    def test_unknown_target_is_a_retained_setup_failure_and_missing_identity_is_unknown_history(self):
        code = self.run_main("--target", "does-not-exist")
        self.assertEqual(code, 3)
        (a,) = self.attempts()
        self.assertEqual((a["primary_outcome"], a["status"], a["history"], a["spec_id"]), ("setup_failure", "complete", "unknown", "unknown"))
        self.assertTrue((self.tmp / "ev" / "test-attempts.v1.json").is_file())

    def test_malformed_config_fails_closed_with_a_receipt(self):
        code = self.run_main("--target", "v2-unit", "--spec", "s", "--series", "x", "--purpose", "acceptance",
                             patch_load=ge.SetupFailure([ge.fail("config", "malformed")]))
        self.assertEqual(code, 3)
        (a,) = self.attempts()
        self.assertEqual((a["primary_outcome"], a["history"], a["purpose"]), ("setup_failure", "first_observed", "acceptance"))

    def test_resolved_default_scope_survives_setup_failure_without_prepared(self):
        default_needs = []
        def default_tools(config, needs):
            default_needs.append(needs)
            return {}, [ge.fail("toolchain", "fixture setup failure")]
        with mock.patch.multiple(ge, resolve_toolchain=default_tools,
                                 pick_locale=lambda *a, **k: ("en_US.UTF-8", None), check_layout=lambda *a, **k: []):
            code = self.run_main("--target", "npm-test", "--spec", "s", "--series", "x", "--purpose", "negative_control")
        self.assertEqual(code, 3)
        files = sorted((self.tmp / "ev" / "attempts").glob("*/*.json"))
        events = [json.loads(p.read_text()) for p in files]
        self.assertEqual([e["state"] for e in events], ["started", "terminal"])
        self.assertEqual(events[-1]["effective_selection"], REAL_CONFIG["profiles"]["pentacle"]["targets"]["npm-test"]["default_patterns"])
        self.assertEqual(default_needs, [["node"]])

    def test_web_gate_requires_browser_and_interrupt_dependencies(self):
        observed = []
        def toolchain(config, needs):
            observed.append(needs)
            return {}, [ge.fail("toolchain", "fixture setup failure")]
        with mock.patch.multiple(ge, resolve_toolchain=toolchain,
                                 pick_locale=lambda *a, **k: ("en_US.UTF-8", None), check_layout=lambda *a, **k: []):
            self.assertEqual(self.run_main("--target", "web-gate", "--spec", "s", "--series", "x",
                                           "--purpose", "negative_control"), 3)
        self.assertEqual(observed, [REAL_CONFIG["profiles"]["pentacle"]["targets"]["web-gate"]["needs"]])

    def test_unresolved_config_failure_never_fabricates_scope(self):
        self.run_main("--target", "npm-test", patch_load=ge.SetupFailure([ge.fail("config", "fixture malformed config")]))
        files = sorted((self.tmp / "ev" / "attempts").glob("*/*.json"))
        self.assertFalse(any("effective_selection" in json.loads(p.read_text()) for p in files))

    def test_run_without_target_is_refused_after_started_receipt(self):
        self.assertEqual(self.run_main(), 3)
        self.assertEqual(self.attempts()[0]["status"], "complete")

    def test_sigterm_during_setup_records_cancelled_and_cleans_owned_scratch(self):
        def kill_self(*a, **k):
            os.kill(os.getpid(), signal.SIGTERM)
            time_sleep()
        time_sleep = lambda: __import__("time").sleep(5)  # noqa: E731
        code = self.run_main("--target", "v2-unit", "--spec", "s", "--series", "x", "--purpose", "acceptance", patch_load=kill_self)
        self.assertEqual(code, 130)
        (a,) = self.attempts()
        self.assertEqual(a["primary_outcome"], "cancelled")
        self.assertFalse((self.tmp / "ws" / "runs").exists() and any((self.tmp / "ws" / "runs").iterdir()))

    def test_prepare_with_a_target_never_launches_a_subject(self):
        (self.tmp / "co" / "services" / "chat-stream-v2").mkdir(parents=True, exist_ok=True)
        (self.tmp / "co" / "services" / "chat-stream-v2" / "requirements.txt").write_text("websockets==17.0.1\n")
        tool = {"path": "/x/t", "realpath": "/x/t", "version": "3.13.1", "sha256": "aa"}
        short = tempfile.mkdtemp(prefix="gt", dir="/tmp")  # TMPDIR must stay under the socket-path bound
        self.addCleanup(lambda: __import__("shutil").rmtree(short, ignore_errors=True))

        def boom(*a, **k):
            raise AssertionError("prepare launched a subject")
        with mock.patch.multiple(ge, resolve_toolchain=lambda *a, **k: ({"python": tool, "tmux": tool}, []), pick_locale=lambda *a, **k: ("en_US.UTF-8", None),
                                 ensure_python_env=lambda *a, **k: (self.tmp / "venv", {"reused": True}, []), check_scratch=lambda *a, **k: [],
                                 check_host_tools=lambda *a, **k: ({}, []),
                                 check_node_npm=lambda *a, **k: [], check_dependencies=lambda *a, **k: [], check_capabilities=lambda *a, **k: [],
                                 build_command=boom, source_identity=lambda *a, **k: {"sha": "x", "dirty": False}), mock.patch.object(ge.subprocess, "Popen", boom):
            code = ge.main(["prepare", "--profile", "pentacle", "--workspace", str(self.tmp / "ws"), "--evidence-dir", str(self.tmp / "ev"), "--checkout", str(self.tmp / "co"),
                            "--tmp-root", short, "--target", "v2-pytest", "--spec", "s", "--series", "x", "--purpose", "diagnostic"])
        self.assertEqual(code, 0)
        (a,) = self.attempts()
        self.assertEqual((a["primary_outcome"], a["last_state"]), ("pass", "terminal"))
        states = sorted(p.name.split("-", 1)[1] for p in (self.tmp / "ev" / "attempts" / a["attempt_id"]).glob("0*"))
        self.assertEqual(states, ["prepared.json", "started.json", "terminal.json"])  # no subject_started

    def test_cancellation_reaps_the_recorded_subject_tree(self):
        """Regression: a cancelled pytest subject left its detached daemon behind (it is not in the subject's process group)."""
        pidfile = self.tmp / "orphan.pid"
        short = tempfile.mkdtemp(prefix="gt", dir="/tmp")
        self.addCleanup(lambda: __import__("shutil").rmtree(short, ignore_errors=True))
        (self.tmp / "co" / "services" / "chat-stream-v2").mkdir(parents=True, exist_ok=True)
        (self.tmp / "co" / "services" / "chat-stream-v2" / "requirements.txt").write_text("websockets==17.0.1\n")
        tools = self.tmp / "co" / "services" / "chat-stream-v2" / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        (self.tmp / "co" / "services" / "chat-stream-v2" / "tests").mkdir(exist_ok=True)
        (self.tmp / "co" / "services" / "chat-stream-v2" / "tests" / "test_x.py").write_text("")
        (self.tmp / "co" / "services" / "chat-stream-v2" / "tests" / "test_capabilities.py").write_text("")
        (tools / "gate_owner_manifest.py").write_bytes((HERE.parent / "services" / "chat-stream-v2" / "tools" / "gate_owner_manifest.py").read_bytes())
        tool = {"path": "/x/t", "realpath": "/x/t", "version": "3.13.1", "sha256": "aa"}
        # A subject that records a detached child into the owner manifest, like the daemon fixtures do, then waits.
        script = ("import os,subprocess,sys,time,importlib.util as u;"
                  "m=u.spec_from_file_location('g',sys.argv[1]);g=u.module_from_spec(m);m.loader.exec_module(g);"
                  "c=subprocess.Popen(['sleep','300'],start_new_session=True);"
                  "\ntry: g.record(os.environ['V2_GATE_OWNER_MANIFEST'],c.pid,None,c.pid)\n"
                  "except BaseException:\n c.kill();c.wait();raise\n"
                  "open(sys.argv[2],'w').write(str(c.pid));time.sleep(300)")
        argv = [sys.executable, "-c", script, str(tools / "gate_owner_manifest.py"), str(pidfile)]

        def fire():  # cancel once the subject has recorded its orphan-to-be
            deadline = __import__("time").time() + 20
            while not pidfile.exists() and __import__("time").time() < deadline:
                __import__("time").sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)
        import threading
        threading.Thread(target=fire, daemon=True).start()
        # The parent formerly recorded UTC for TZ="", while the hermetic child
        # (TZ unset) observed local time and rejected the same live owner.
        with mock.patch.dict(os.environ, {"TZ": ""}), mock.patch.multiple(ge, resolve_toolchain=lambda *a, **k: ({"python": tool, "tmux": tool}, []), pick_locale=lambda *a, **k: ("en_US.UTF-8", None),
                                 ensure_python_env=lambda *a, **k: (self.tmp / "venv", {"reused": True}, []), check_scratch=lambda *a, **k: [],
                                 check_host_tools=lambda *a, **k: ({}, []),
                                 check_node_npm=lambda *a, **k: [], check_dependencies=lambda *a, **k: [], check_capabilities=lambda *a, **k: [],
                                 build_command=lambda *a, **k: (argv, {"cwd": self.tmp, "wall_s": 120, "classify": lambda rc, to, cancelled=False: ("cancelled" if cancelled else "pass", None, {})}),
                                 source_identity=lambda *a, **k: {"sha": "x", "dirty": False}):
            code = ge.main(["run", "--profile", "pentacle", "--workspace", str(self.tmp / "ws"), "--evidence-dir", str(self.tmp / "ev"), "--checkout", str(self.tmp / "co"),
                            "--tmp-root", short, "--target", "v2-pytest", "--select", "tests/test_x.py", "--spec", "s", "--series", "x", "--purpose", "diagnostic"])
        self.assertEqual(code, 130)
        orphan = int(pidfile.read_text())
        deadline = __import__("time").time() + 10
        alive = True
        while alive and __import__("time").time() < deadline:
            try:
                os.kill(orphan, 0)
                __import__("time").sleep(0.1)
            except ProcessLookupError:
                alive = False
        if alive:
            os.kill(orphan, signal.SIGKILL)
        self.assertFalse(alive, "the detached orphan survived cancellation")
        (a,) = self.attempts()
        self.assertEqual(a["primary_outcome"], "cancelled")
        self.assertNotEqual(a.get("secondary", {}).get("cleanup"), "failed")

    def test_prepare_refuses_select_and_pytest_run_needs_one(self):
        # run with no --select on the focused pytest target: refused before any setup, never the full suite
        code = self.run_main("--target", "v2-pytest", "--spec", "s", "--series", "x", "--purpose", "diagnostic")
        self.assertEqual(code, 3)
        (a,) = self.attempts()
        self.assertEqual((a["primary_outcome"], a["first_failure"]["code"], a["last_state"]), ("setup_failure", "selection", "terminal"))
        argv = ["prepare", "--profile", "pentacle", "--workspace", str(self.tmp / "ws"), "--evidence-dir", str(self.tmp / "ev2"), "--checkout", str(self.tmp / "co"),
                "--target", "v2-pytest", "--select", "tests/test_x.py"]
        with mock.patch.object(ge, "source_identity", return_value={"sha": "x", "dirty": False}):
            self.assertEqual(ge.main(argv), 3)

    def test_validate_selection_requires_a_select_for_pytest_targets_only(self):
        pytest_target = REAL_CONFIG["profiles"]["pentacle"]["targets"]["v2-pytest"]
        with self.assertRaises(ge.SetupFailure):
            ge.validate_selection(pytest_target, [], self.tmp)
        npm = REAL_CONFIG["profiles"]["pentacle"]["targets"]["npm-test"]
        self.assertEqual(ge.validate_selection(npm, [], self.tmp), npm["default_patterns"])

    def test_retry_after_setup_failure_keeps_original_attempt(self):
        self.run_main("--target", "nope", "--spec", "s", "--series", "x", "--purpose", "acceptance")
        first = self.attempts()[0]["attempt_id"]
        self.run_main("--target", "nope", "--spec", "s", "--series", "x", "--purpose", "acceptance", "--prior-attempt", first)
        attempts = self.attempts()
        self.assertEqual(len(attempts), 2)
        self.assertEqual({a["history"] for a in attempts}, {"first_observed", "continues"})
        self.assertEqual({a["primary_outcome"] for a in attempts}, {"setup_failure"})



class EnvironmentContract(Tmp):
    run_main = EntrypointReceipts.run_main

    def setUp(self):
        EntrypointReceipts.setUp(self)
        (self.tmp / "web").mkdir()  # cwd of the standalone node-pty probe
        self.tools = self.tmp / "tools"
        self.tools.mkdir()
        self.config = ge.load_config()
        self.config["search_path"] = {"darwin": [], "linux": []}
        self.config["system_path"] = [str(self.tools)]
        self.system = "darwin" if sys.platform == "darwin" else "linux"
        self.version = self.config["tools"]["tmux"]["exact_major_minor"][self.system]
        fake_exe(self.tools, "python3.13", "Python 3.13.15")
        fake_exe(self.tools, "npm", "10.9.0")
        fake_exe(self.tools, "tmux", "tmux " + self.version + "c")
        fake_exe(self.tools, "zsh", "zsh 5.10 (test)")
        fake_exe(self.tools, "lsof", "")
        self.chrome = fake_exe(self.tools, "fixture-chrome", "Chromium 130.0.1.2")
        node = fake_exe(self.tools, "node", "")
        real_node = shutil.which("node")
        if not real_node:
            raise RuntimeError("Node is required for the npm discovery contract test")
        node.write_text("""#!/bin/sh
if [ "$1" = "--version" ]; then echo v22.4.1; exit 0; fi
case "$2" in
  *resolveChrome*) echo fixture-chrome; exit 0 ;;
  *discover*) exec %s "$@" ;;
esac
exit 0
""" % shlex.quote(real_node))
        node.chmod(0o755)
        self.setup_output = self.tmp / "setup-output"
        self.subject_output = self.tmp / "subject-output"
        self.subject_browser = self.tmp / "subject-browser"
        co = self.tmp / "co"
        (co / "services/chat-stream-v2").mkdir(parents=True)
        runner = co / "scripts/lib/test-runner.js"
        runner.parent.mkdir(parents=True)
        shutil.copyfile(HERE / "lib/test-runner.js", runner)
        (co / "services/chat-stream-v2/requirements.txt").touch()
        (co / "package-lock.json").write_text("{}")
        (co / "test/e2e").mkdir(parents=True)
        for name in ("console_capture", "viewport_live"):
            (co / "test/e2e" / (name + ".test.js")).touch()
        (co / "test/unit.test.js").touch()

    def run_policy(self, *args):
        self.subject_output.unlink(missing_ok=True)
        self.subject_browser.unlink(missing_ok=True)
        relocated_evidence = self.tmp / "relocated"
        attempt_id = ga.new_attempt_id()
        relocated_workspace = Path("/tmp/gw-%d-%s" % (os.getuid(), attempt_id[:8]))
        self.addCleanup(shutil.rmtree, relocated_workspace, ignore_errors=True)

        def prepare(run, *args):
            run([sys.executable, "-c", "from pathlib import Path; Path(%r).touch()" % str(self.setup_output)],
                check=True)
            return self.tmp / "venv", {}, []

        def subject(*args):
            snippet = ("import os; from pathlib import Path; Path(%r).touch(); "
                       "Path(%r).write_text(os.environ.get('PENTACLE_CHROME', ''))" %
                       (str(self.subject_output), str(self.subject_browser)))
            return [sys.executable, "-c", snippet], {"cwd": self.tmp, "classify": lambda rc, _: (
                "pass" if rc == 0 else "product_failure", None, {})}

        def subject_command(*args):
            self.last_command_selection = list(args[7])
            return subject(*args)

        with mock.patch.multiple(ge, load_config=lambda *a: self.config,
                                 ensure_python_env=prepare, ensure_npm_env=lambda *a: ({}, []),
                                 check_capabilities=lambda *a: [], check_dependencies=lambda *a: [],
                                 check_process_listing=lambda *a: [], run_preflight_script=lambda *a, **kw: [],
                                 web_checkout=lambda core, env: self.tmp / "web", build_command=subject_command), mock.patch.dict(os.environ, {"PATH": str(self.tools)}), \
                mock.patch.object(ga, "new_attempt_id", return_value=attempt_id), \
                mock.patch.object(ge.tempfile, "mkdtemp", return_value=str(relocated_evidence)):
            code = self.run_main("--spec", "s", "--series", "environment", "--purpose", "diagnostic", *args)
        events = sorted(self.tmp.glob("*/attempts/%s/*.json" % attempt_id))
        return code, [json.loads(p.read_text()) for p in events]

    def test_version_drift_and_missing_lsof_refuse_before_the_subject(self):
        fake_exe(self.tools, "tmux", "tmux 3.10a")
        fake_exe(self.tools, "zsh", "zsh 5.8.1 (test)")
        (self.tools / "lsof").unlink()
        code, events = self.run_policy("--target", "v2-unit")
        self.assertEqual(code, 3)
        self.assertEqual([e["state"] for e in events], ["started", "terminal"])
        failures = events[-1]["detail"]["failures"]
        self.assertEqual([f["code"] for f in failures], ["toolchain"] * 3)
        for failure, installed, required in zip(failures, ("3.10", "5.8.1", "missing"),
                                                (self.version, "5.9", "executable")):
            self.assertIn(installed, failure["detail"])
            self.assertIn(required, failure["detail"])
            self.assertTrue(failure["remediation"])
        self.assertFalse(self.subject_output.exists())

    def test_tmux_policy_rechecks_effective_path_after_provisioning(self):
        venv_bin = self.tmp / "venv/bin"
        venv_bin.mkdir(parents=True)
        fake_exe(venv_bin, "tmux", "tmux 3.99")
        code, events = self.run_policy("--target", "v2-unit")
        self.assertEqual(code, 3)
        self.assertEqual([e["state"] for e in events], ["started", "terminal"])
        self.assertIn("3.99", events[-1]["detail"]["failures"][0]["detail"])

    def test_child_umask_overrides_ambient_without_changing_parent(self):
        previous = os.umask(0o002)
        try:
            code, events = self.run_policy("--target", "v2-unit")
            parent = self.tmp / "parent"
            parent.touch()
        finally:
            os.umask(previous)
        self.assertEqual(code, 0)
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o664)
        self.assertEqual(stat.S_IMODE(self.setup_output.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(self.subject_output.stat().st_mode), 0o644)
        prepared = events[1]
        self.assertEqual(prepared["umask"], "022")
        self.assertEqual(prepared["toolchain"]["tmux"]["version"], self.version)
        self.assertEqual(prepared["toolchain"]["zsh"]["version"], "5.10")

    def test_browser_drift_is_limited_to_browser_targets_and_selections(self):
        fake_exe(self.tools, self.chrome.name, "Chromium 129.10.0.0")
        for args in (("--target", "web-gate"),
                     ("--target", "npm-test", "--select", "test/e2e/*.test.js"),
                     ("--target", "npm-test", "--select", "test/e2e/viewport_live.test.js"),
                     ("--target", "npm-test", "--select", "test/e2e/./viewport_live.test.js"),
                     ("--target", "npm-test", "--select", "test/e2e//viewport_live.test.js"),
                     ("--target", "npm-test", "--select", "test/e2e/viewport**.ts"),
                     ("--target", "npm-test", "--select", "test/e2e/console_capture.test.js")):
            with self.subTest(args=args):
                code, events = self.run_policy(*args)
                self.assertEqual(code, 3)
                self.assertEqual([e["state"] for e in events], ["started", "terminal"])
                failure = events[-1]["detail"]["failures"][0]
                self.assertEqual(failure["code"], "toolchain")
                self.assertIn("129.10.0.0", failure["detail"])
                self.assertIn("130", failure["detail"])
        self.assertFalse(self.subject_output.exists())
        for args in (("--target", "npm-test"),
                     ("--target", "npm-test", "--select", "test/unit.test.js")):
            code, events = self.run_policy(*args)
            self.assertEqual(code, 0)
            self.assertNotIn("chrome", events[1]["toolchain"])
            self.assertEqual(self.subject_browser.read_text(), "")

    def test_browser_uses_the_qualified_path(self):
        code, events = self.run_policy("--target", "web-gate")
        self.assertEqual(code, 0)
        self.assertEqual(events[1]["toolchain"]["chrome"]["version"], "130.0.1.2")
        self.assertEqual(self.subject_browser.read_text(), str(self.chrome))

    def test_explicit_browser_selections_keep_the_qualified_browser(self):
        for selector in ("test/e2e/viewport_live.test.js", "test/e2e/./viewport_live.test.js",
                         "test/e2e//viewport_live.test.js", "test/e2e/viewport**.ts",
                         "test/e2e/console_capture.test.js"):
            with self.subTest(selector=selector):
                code, events = self.run_policy("--target", "npm-test", "--select", selector)
                self.assertEqual(code, 0)
                self.assertEqual(events[1]["toolchain"]["chrome"]["version"], "130.0.1.2")
                self.assertEqual(self.subject_browser.read_text(), str(self.chrome))

    def test_mixed_aliases_keep_original_runner_selection(self):
        selectors = ["test/e2e/viewport_live.test.js", "test/e2e/./viewport_live.test.js",
                     "test/e2e//viewport_live.test.js"]
        args = [item for selector in selectors for item in ("--select", selector)]
        code, events = self.run_policy("--target", "npm-test", *args)
        self.assertEqual(code, 0)
        self.assertEqual(events[1]["toolchain"]["chrome"]["version"], "130.0.1.2")
        self.assertEqual(self.subject_browser.read_text(), str(self.chrome))
        self.assertEqual(self.last_command_selection, selectors)

        target = self.config["profiles"]["pentacle"]["targets"]["npm-test"]
        command, _ = ge.build_command(self.config, target, self.tmp / "venv", self.tmp,
                                       self.tmp / "co", self.tmp / "evidence", self.tmp / "basetemp",
                                       selectors, target["timeout_s"], {})
        self.assertEqual(command, ["node", "scripts/run-tests.js", *selectors])

    def test_long_tmp_and_timeout_record_requested_and_effective_values(self):
        requested = self.tmp / ("x" * 60)
        code, events = self.run_policy("--target", "v2-unit", "--tmp-root", str(requested),
                                       "--timeout-seconds", "99999")
        self.assertEqual(code, 0)
        warnings = {item["option"]: item for item in events[1]["warnings"]}
        self.assertEqual(events[-1]["warnings"], events[1]["warnings"])
        self.assertEqual(warnings["--tmp-root"]["requested"], str(requested))
        effective_tmp = warnings["--tmp-root"]["effective"]
        self.assertLessEqual(len(os.fsencode(effective_tmp)) + 9, self.config["max_tmpdir_bytes"])
        self.assertEqual(warnings["--timeout-seconds"], {
            "option": "--timeout-seconds", "requested": 99999, "effective": events[2]["timeout_s"]})
        self.assertEqual(events[2]["timeout_s"], self.config["profiles"]["pentacle"]["targets"]["v2-unit"]["max_timeout_s"])
        self.assertFalse(requested.exists())

    def test_incompatible_requests_relocate_and_leave_caller_paths_untouched(self):
        nested = self.tmp / "ws/runs"
        in_checkout = self.tmp / "co/evidence"
        for args, refused_path in (
            (("--tmp-root", str(nested)), nested),
            (("--evidence-dir", str(in_checkout), "--attempt-manifest", str(in_checkout / "attempt.json")), in_checkout),
        ):
            with self.subTest(args=args):
                code, events = self.run_policy("--target", "v2-unit", *args)
                self.assertEqual(code, 0)
                self.assertFalse(refused_path.exists())
                warnings = {item["option"]: item for item in events[-1]["warnings"]}
                self.assertIn("--workspace", warnings)
                self.assertEqual(warnings["--evidence-dir"]["effective"], str(self.tmp / "relocated"))
        self.assertTrue((self.tmp / "relocated/attempt-manifest.json").is_file())

    def test_invalid_effective_layout_refuses_without_removing_paths(self):
        protected = self.tmp / "protected"
        protected.mkdir()
        marker = protected / "existing"
        marker.touch()
        real_scratch_paths = ge.scratch_paths

        def scratch_paths(workspace, tmp_root, attempt_id):
            if workspace.name.startswith("gw-"):
                return protected / "b/home", protected, protected / "b"
            return real_scratch_paths(workspace, tmp_root, attempt_id)

        with mock.patch.object(ge, "scratch_paths", side_effect=scratch_paths):
            code, events = self.run_policy("--target", "v2-unit", "--evidence-dir", str(self.tmp / "co/evidence"))
        self.assertEqual(code, 3)
        self.assertEqual([e["state"] for e in events], ["started", "terminal"])
        self.assertEqual(events[-1]["first_failure"]["code"], "layout")
        self.assertTrue(marker.is_file())
        self.assertFalse((protected / "b").exists())
        self.assertFalse(self.subject_output.exists())


class WebTerminalPreflight(Tmp):
    run_main = EntrypointReceipts.run_main

    def case(self, target="web-gate", *, reused=False, probe_rc=1, timeout=False):
        checkout = self.tmp / "co"
        checkout.mkdir(exist_ok=True)
        (checkout / "package-lock.json").write_text("{}")
        installed = checkout / "node_modules/.package-lock.json"
        installed.parent.mkdir()
        installed.write_text("{}")
        self.web_target = target == "web-gate"
        selected = "test/unit.test.js"
        (checkout / selected).parent.mkdir(parents=True, exist_ok=True)
        (checkout / selected).touch()
        prepared = self.tmp / "ws/prepared/fixture"
        if reused:
            prepared.mkdir(parents=True)
            (prepared / "npm-ready.json").write_text(json.dumps({
                "lock": ge.file_digest(checkout / "package-lock.json"),
                "installed": ge.file_digest(installed)}))
        calls, subjects = [], []
        def runner(argv, **kw):
            calls.append((argv, kw))
            if argv == ["node", "-e", "require('node-pty')"]:
                if timeout:
                    raise subprocess.TimeoutExpired(argv, kw["timeout"], stderr="probe timed out")
                return done(probe_rc, err="old diagnostic\n" * 100 + "Cannot find module 'node-pty'")
            if argv == ["npm", "ci"]:
                return done(out="old npm line\n" * 100 + "optional native install failed")
            return done()
        def subject(*a, **kw):
            subjects.append(a)
            return SimpleNamespace(pid=123456789, returncode=0, wait=lambda **k: 0, poll=lambda: 0)
        with mock.patch.multiple(ge, resolve_toolchain=lambda *a: ({"node": {"path": "node", "version": "22.4.1",
                                                                               "sha256": "aa", "realpath": "node"}}, []),
                pick_locale=lambda *a: ("C.UTF-8", None), check_layout=lambda *a: [],
                check_host_tools=lambda *a, **k: ({}, []), check_chrome=lambda *a: (None, []),
                web_checkout=lambda core, env: self.tmp / "web",
                prepared_key=lambda *a: "fixture", ensure_python_env=lambda *a: (None, {}, []),
                build_env=lambda *a, **k: {}, check_scratch=lambda *a: [],
                check_node_npm=lambda *a: [], check_process_listing=lambda *a: [],
                run_preflight_script=lambda *a, **kw: [], group_alive=lambda *a: False,
                discover_npm_files=lambda *a: {selected},
                build_command=lambda *a: (["synthetic-subject"], {"cwd": checkout,
                    "classify": lambda rc, to: ("pass", None, {})})), \
                mock.patch.object(ge.subprocess, "run", side_effect=runner), \
                mock.patch.object(ge.subprocess, "Popen", side_effect=subject):
            extra = ["--select", selected] if target == "npm-test" else []
            code = self.run_main("--target", target, "--spec", "s", "--series", "terminal", *extra)
        events = [json.loads(p.read_text()) for p in sorted((self.tmp / "ev/attempts").glob("*/*.json"))]
        probes = [(argv, kw) for argv, kw in calls if argv == ["node", "-e", "require('node-pty')"]]
        return code, subjects, events, calls, probes

    def assert_missing(self, result, *, fresh):
        code, subjects, events, calls, probes = result
        self.assertEqual(code, 3)
        self.assertEqual(subjects, [])
        self.assertEqual([e["state"] for e in events], ["started", "terminal"])
        terminal = events[-1]
        self.assertEqual(terminal["outcome"], "setup_failure")
        self.assertEqual(terminal["first_failure"]["code"], "dependencies")
        failure = terminal["detail"]["failures"][0]["detail"]
        self.assertIn("node-pty", failure)
        self.assertIn("Cannot find module", failure)
        self.assertLess(len(failure), 600)
        self.assertEqual(len(probes), 1)
        self.assertEqual(probes[0][1]["cwd"], str(self.tmp / ("web" if self.web_target else "co")))
        self.assertLessEqual(probes[0][1]["timeout"], 30)
        if fresh:
            tail = terminal["detail"]["npm"]["ci_output_tail"]
            self.assertIn("optional native install failed", tail)
            self.assertLessEqual(len(tail), 400)
        else:
            self.assertNotIn("npm", terminal["detail"])
            self.assertFalse(any(argv == ["npm", "ci"] for argv, _ in calls))

    def test_fresh_web_missing_terminal_is_setup_before_subject(self):
        self.assert_missing(self.case(), fresh=True)

    def test_reused_web_missing_terminal_is_setup_before_subject(self):
        self.assert_missing(self.case(reused=True), fresh=False)

    def test_passing_terminal_probe_preserves_subject(self):
        code, subjects, events, _, probes = self.case(probe_rc=0)
        self.assertEqual(code, 0)
        self.assertEqual(len(subjects), 1)
        self.assertEqual(len(probes), 1)
        self.assertIn("subject_started", [e["state"] for e in events])

    def test_npm_non_web_does_not_probe_terminal(self):
        code, subjects, _, _, probes = self.case("npm-test")
        self.assertEqual(code, 0)
        self.assertEqual(len(subjects), 1)
        self.assertEqual(probes, [])

    def test_probe_timeout_is_setup_before_subject(self):
        code, subjects, events, _, probes = self.case(timeout=True)
        self.assertEqual(code, 3)
        self.assertEqual(subjects, [])
        self.assertEqual(events[-1]["first_failure"]["code"], "dependencies")
        self.assertIn("node-pty", events[-1]["detail"]["failures"][0]["detail"])
        self.assertEqual(len(probes), 1)


class WebCheckout(Tmp):
    def setUp(self):
        super().setUp()
        self.core = self.tmp / "core"
        self.pin = self.core / "releases/web.commit"
        self.pin.parent.mkdir(parents=True)
        self.web = self.tmp / "pentacle-web"
        self.web.mkdir()
        subprocess.run(["git", "init", "-q", str(self.web)], check=True)
        subprocess.run(["git", "-C", str(self.web), "-c", "user.name=Fixture", "-c",
                        "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "web"], check=True)
        self.sha = subprocess.check_output(["git", "-C", str(self.web), "rev-parse", "HEAD"], text=True).strip()
        self.pin.write_text(self.sha + "\n")

    def test_only_exact_clean_separate_build_is_accepted(self):
        for suffix in ("", "\r\n", "\n\n", " \n"):
            self.pin.write_text(self.sha + suffix)
            with self.assertRaisesRegex(ValueError, "invalid"):
                ge.web_checkout(self.core, {})
        self.pin.write_text("0" * 40 + "\n")
        with self.assertRaisesRegex(ValueError, "separate"):
            ge.web_checkout(self.core, {})
        self.pin.write_text(self.sha + "\n")
        with self.assertRaisesRegex(ValueError, "separate"):
            ge.web_checkout(self.core, {"PENTACLE_WEB_GATE_CONSUMER_ROOT": str(self.core)})
        (self.web / "untracked").touch()
        with self.assertRaisesRegex(ValueError, "clean"):
            ge.web_checkout(self.core, {})

    def test_checks_built_assets_and_design_roles_before_browser(self):
        actual = subprocess.run
        calls = []
        def run(argv, **kw):
            if argv[0] != "node":
                return actual(argv, **kw)
            self.assertTrue(kw["check"])
            calls.append((kw["cwd"], argv))
        with mock.patch.object(subprocess, "run", side_effect=run):
            self.assertEqual(ge.web_checkout(self.core, {}), self.web)
            moved = self.web.rename(self.tmp / "elsewhere")
            self.assertEqual(ge.web_checkout(self.core, {"PENTACLE_WEB_GATE_CONSUMER_ROOT": str(moved)}), moved)
        for repo in (self.web, moved):
            self.assertIn((repo, ["node", "scripts/verify-build.cjs", self.sha]), calls)
            self.assertIn((self.core, ["node", "scripts/design-web-styles.cjs", str(repo), self.sha, "--check"]), calls)


class WrapperInterruption(Tmp):
    def test_blocking_verdict_survives_outer_signal(self):
        checkout = self.tmp / "co"
        service = checkout / "services/chat-stream-v2"
        (service / "tests").mkdir(parents=True)
        (service / "tests/test_fixture.py").touch()
        (checkout / ".gitignore").write_text("__pycache__/\n")
        (service / "tools").mkdir()
        for name in ("run_gate.py", "gate_owner_manifest.py"):
            shutil.copyfile(HERE.parent / "services/chat-stream-v2/tools" / name, service / "tools" / name)
        for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Fixture", "-c",
                      "user.email=fixture@example.test", "commit", "-qm", "fixture")):
            subprocess.run(["git", *args], cwd=checkout, check=True, capture_output=True)

        # The child uses the real witness writers. Only the test body and advisory
        # wait are fixtures. Signal the outer wrapper, whose own handler stops the child.
        driver = """
import json, os, signal, subprocess, sys, time
from pathlib import Path
from types import SimpleNamespace
route, mode, root, evidence, basetemp, scripts, wrapper = sys.argv[1:]
root, evidence, basetemp = map(Path, (root, evidence, basetemp))
sys.path[:0] = [scripts, str(Path(scripts).parent / 'services/chat-stream-v2')]
def interrupt():
    assert os.getppid() == int(wrapper)
    os.kill(int(wrapper), signal.SIGTERM)
    time.sleep(30)
if mode in ('early', 'late'):
    interrupt()
red = mode in ('red', 'normal_red', 'red_cleanup')
if route == 'v2-unit':
    from tools import run_gate as runner
    runner.REPO_ROOT = root
    sha, status = runner._sha(), runner._git_status()
    row = runner._result('unit', code=int(red), passed=not red,
                         reason='test_failures' if red else 'passed',
                         counts={'tests': 1, 'failures': int(red)})
    runner._write_evidence('unit', evidence, None, sha, status, sha, status, [row], blocking_frozen=True)
else:
    import quarantine_pytest
    real_run = subprocess.run
    def run(command, **kwargs):
        if command[:3] != [sys.executable, '-m', 'pytest']:
            return real_run(command, **kwargs)
        if '--quarantine-manifest=' + str(evidence / 'quarantine.json') in command:
            (evidence / 'quarantine.json').write_text(json.dumps({'complete': True, 'quarantined': ['tests/test_fixture.py::test_tail']}))
            (evidence / 'pytest.junit.xml').write_text(f'<testsuite tests="1" failures="{int(red)}"/>')
            return SimpleNamespace(returncode=int(red))
        return SimpleNamespace(returncode=0)
    subprocess.run = run
    quarantine_pytest.main(['--root', str(root), '--suite', 'daemon', '--junit', str(evidence / 'pytest.junit.xml'),
                            '--basetemp', str(basetemp), '--manifest', str(evidence / 'quarantine.json'),
                            '--', 'tests/test_fixture.py'])
if mode == 'drift':
    (root / 'drift').touch()
if mode == 'tamper':
    (evidence / 'pytest.junit.xml').write_text('<testsuite tests="1" failures="1"/>')
if mode.endswith('cleanup'):
    (basetemp / ('unit-advisory' if route == 'v2-unit' else '.owned.json')).write_text('unresolved')
if not mode.startswith('normal_'):
    interrupt()
raise SystemExit(int(red))
"""
        tool = {"path": sys.executable, "realpath": sys.executable, "version": "3.13.1", "sha256": "fixture"}
        real_build = ge.build_command
        cfg = json.loads(json.dumps(REAL_CONFIG))
        cfg["profiles"]["pentacle"]["python_requirements"] = []
        cfg["profiles"]["pentacle"]["targets"]["v2-pytest"]["required_select"] = []

        def build(config, target, venv, root, service, evidence, basetemp, selection, timeout, env):
            _, results = real_build(config, target, venv, root, service, evidence, basetemp, selection, timeout, env)
            return [sys.executable, "-c", driver, route, mode, str(root), str(evidence / "gate"),
                    str(basetemp), str(HERE), str(os.getpid())], dict(results, wall_s=10)

        cases = {"early": "cancelled", "green": "pass", "red": "product_failure",
                 "normal_green": "pass", "normal_red": "product_failure", "drift": "cancelled",
                 "green_cleanup": "cleanup_failure", "red_cleanup": "product_failure"}
        scratch_dir = tempfile.TemporaryDirectory(prefix="gew-", dir="/tmp")
        self.addCleanup(scratch_dir.cleanup)
        scratch = Path(scratch_dir.name).resolve()
        with mock.patch.multiple(ge, load_config=lambda *a: cfg, build_command=build,
                resolve_toolchain=lambda *a: (dict.fromkeys(("python", "node", "tmux"), tool), []),
                pick_locale=lambda *a: ("C.UTF-8", None), check_host_tools=lambda *a, **k: ({}, []),
                ensure_python_env=lambda *a: (Path(sys.prefix), {"reused": True}, []),
                run_preflight_script=lambda *a, **k: [], check_scratch=lambda *a: [],
                check_node_npm=lambda *a: [], check_dependencies=lambda *a: [], check_capabilities=lambda *a: []):
            for route in ("v2-unit", "v2-pytest"):
                route_cases = cases | ({"tamper": "cancelled"} if route == "v2-pytest" else {})
                for mode, expected in route_cases.items():
                    with self.subTest(target=route, mode=mode):
                        ev = self.tmp / f"{route}-{mode}"
                        argv = ["run", "--profile", "pentacle", "--workspace", str(self.tmp / "ws"),
                                "--evidence-dir", str(ev), "--checkout", str(checkout), "--tmp-root", str(scratch),
                                "--target", route, "--spec", "fixture", "--series", "signal", "--purpose", "negative_control"]
                        if route == "v2-pytest":
                            argv += ["--select", "tests/test_fixture.py"]
                        code = ge.main(argv)
                        (checkout / "drift").unlink(missing_ok=True)
                        terminal_path, = ev.glob("attempts/*/*-terminal.json")
                        terminal = json.loads(terminal_path.read_text())
                        self.assertEqual((terminal["outcome"], code),
                                         (expected, ge.EXIT.get(expected, 1)), terminal)
                        if expected == "product_failure":
                            self.assertEqual(terminal["first_failure"]["code"], "test_failures")
                        if mode.endswith("cleanup"):
                            self.assertEqual(terminal["secondary"]["cleanup"], "failed")
                            self.assertTrue(terminal["secondary"]["retained_scratch"]["unresolved_paths"])
                        elif mode in ("green", "red"):
                            self.assertEqual(terminal["secondary"]["advisory"], "interrupted")
                            self.assertTrue(terminal["evidence"])


class LiveDaemonHost(Tmp):
    def test_daemon_gate_accepts_only_a_queue_window_through_the_closed_env(self):
        """Check the real wrapper-to-runner handoff with a disposable checkout and no test tiers."""
        account = self.tmp / "account"
        (account / ".config/pentacle-stream").mkdir(parents=True)
        (account / ".config/pentacle-stream/runtime-checkout").write_text("/runtime/checkout\n")
        checkout = self.tmp / "co"
        (checkout / "services/chat-stream-v2/tests").mkdir(parents=True)
        (checkout / "services/chat-stream-v2/tests/test_fixture.py").touch()
        (checkout / "services/chat-stream-v2/tools").mkdir()
        shutil.copyfile(HERE.parent / "services/chat-stream-v2/tools/run_gate.py", checkout / "services/chat-stream-v2/tools/run_gate.py")
        (checkout / "scripts").mkdir()
        shutil.copyfile(HERE / "gate-env.json", checkout / "scripts/gate-env.json")
        (checkout / "scripts/quarantine-v2.json").write_text('{"version": 2, "nonblocking_tests": []}')
        (checkout / ".gitignore").write_text("__pycache__/\n")
        for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Fixture", "-c",
                      "user.email=fixture@example.test", "commit", "-qm", "fixture")):
            subprocess.run(["git", *args], cwd=checkout, check=True, capture_output=True)
        driver = """
import os, sys
from pathlib import Path
account, service, root, home, window, base_pin = sys.argv[1:7]
assert os.environ['HOME'] == home and 'PENTACLE_TEST_ACCOUNT_HOME' not in os.environ
assert os.environ.get('PENTACLE_GATE_WINDOW', '') == window
if base_pin:
    assert sys.argv[sys.argv.index('--base-pin') + 1] == base_pin
os.environ['PENTACLE_TEST_ACCOUNT_HOME'] = account
sys.path[:0] = [service, str(Path(service).parents[1] / 'scripts')]
from tools import run_gate
run_gate.REPO_ROOT, run_gate.SERVICE_DIR = Path(root), Path(root) / 'services/chat-stream-v2'
run_gate._tier_command = lambda tier, junit, basetemp: [sys.executable, '-c', 'raise SystemExit(3)']
sys.argv = ['run_gate.py', *sys.argv[7:]]
raise SystemExit(run_gate.main())
"""
        tool = {"path": sys.executable, "realpath": sys.executable, "version": "3.13.1", "sha256": "fixture"}
        real_build = ge.build_command
        cfg = json.loads(json.dumps(REAL_CONFIG))
        cfg["profiles"]["pentacle"]["python_requirements"] = []

        def build(config, target, venv, root, service, evidence, basetemp, selection, timeout, env, **kw):
            command, results = real_build(config, target, venv, root, service, evidence, basetemp, selection, timeout, env, **kw)
            return [sys.executable, "-c", driver, str(account), str(HERE.parent / "services/chat-stream-v2"), str(root), env["HOME"],
                    expected_window, str(expected_pin or ""), *command[2:]], dict(results, wall_s=30)

        scratch_dir = tempfile.TemporaryDirectory(prefix="gel-", dir="/tmp")
        self.addCleanup(scratch_dir.cleanup)
        pin = self.tmp / "invalid-pin.json"
        pin.write_text("{}")
        hold = "hold-" + "b" * 32
        with mock.patch.multiple(ge, load_config=lambda *a: cfg, build_command=build,
                resolve_toolchain=lambda *a: (dict.fromkeys(("python", "node", "tmux"), tool), []),
                pick_locale=lambda *a: ("C.UTF-8", None), check_host_tools=lambda *a, **k: ({}, []),
                ensure_python_env=lambda *a: (Path(sys.prefix), {"reused": True}, []),
                run_preflight_script=lambda *a, **k: [], check_scratch=lambda *a: [],
                check_node_npm=lambda *a: [], check_dependencies=lambda *a: [], check_capabilities=lambda *a: []):
            cases = [
                ("v2-unit", "ambient", "", None, "live_daemon_host_needs_window"),
                ("v2-merge", "ambient", "", None, "live_daemon_host_needs_window"),
                ("v2-merge", hold, hold, None, "gate_base_mismatch"),
                ("v2-merge", hold, hold, pin, "gate_base_mismatch"),
            ]
            for index, (route, window, expected_window, expected_pin, failure) in enumerate(cases):
                with self.subTest(target=route, window=window, pin=expected_pin), mock.patch.dict(
                        os.environ, {"PENTACLE_GATE_WINDOW": window, "PENTACLE_TEST_ACCOUNT_HOME": str(account)}):
                    ev = self.tmp / f"attempt-{index}"
                    opts = ["--base-pin", str(expected_pin)] if expected_pin else []
                    code = ge.main(["run", "--profile", "pentacle", "--workspace", str(self.tmp / "ws"), "--evidence-dir", str(ev),
                                    "--checkout", str(checkout), "--tmp-root", str(Path(scratch_dir.name).resolve()),
                                    "--target", route, "--spec", "fixture", "--series", "live-daemon", "--purpose", "negative_control", *opts])
                    terminal_path, = ev.glob("attempts/*/*-terminal.json")
                    terminal = json.loads(terminal_path.read_text())
                    self.assertEqual((terminal["outcome"], terminal["first_failure"]["code"], code),
                                     ("setup_failure", failure, ge.EXIT["setup_failure"]), terminal)


class ScratchRetention(Tmp):
    """Drive the real main/finally with isolated process/preflight counterparts."""
    def run_case(self, mode, outcome="product_failure", target="v2-pytest", instruction=None):
        co = self.tmp / "co"
        service = co / "services/chat-stream-v2"
        (service / "tests").mkdir(parents=True)
        (service / "tests/test_x.py").write_text("")
        (service / "tests/test_capabilities.py").write_text("")
        (service / "requirements.txt").write_text("websockets==17.0.1\n")
        if target == "cli-pytest":
            (co / "services/agent-orch/tests").mkdir(parents=True)
        short = Path(tempfile.mkdtemp(prefix="gr-", dir="/tmp"))
        self.addCleanup(lambda: __import__("shutil").rmtree(short, ignore_errors=True))
        home, tmp = self.tmp / "r/home", short / "t"
        basetemp = tmp / "b"
        for path in [home, tmp, basetemp]: path.mkdir(parents=True)
        (home / "sentinel").write_text("owned home")
        (tmp / "sentinel").write_text("owned tmp")
        evidence = self.tmp / "evidence"
        tool = {"path": "/synthetic/tool", "realpath": "/synthetic/tool", "version": "3.13.15", "sha256": "aa"}
        env_name = ge.OwnedProcesses.ENV
        class Owner:
            ENV = env_name
            def __init__(self, service_dir, path):
                self.path = path
                path.write_text('{"synthetic":"owned unresolved entry"}')
            def stop(self):
                if mode in ("owner-failed", "cancelled"): return False
                self.path.unlink()
                return True
        class Process:
            pid = 42420
            returncode = 0 if outcome == "pass" else 1
            def wait(self, timeout):
                if mode == "cancelled": raise ge.Cancelled()
                return self.returncode
            def poll(self): return self.returncode
        def build(*args):
            if mode == "manifest": (basetemp / ".owned.json").write_text('{"synthetic":"runner unresolved"}')
            if mode == "tier":
                (basetemp / "unit").mkdir()
                (basetemp / "unit/sentinel").write_text("unresolved tier evidence")
            ff = {"stage": "subject", "code": "original_assertion"} if outcome != "pass" else None
            def classify(rc, timed_out, cancelled=False):
                if cancelled:
                    return "cancelled", {"stage": "subject", "code": "cancelled"}, {}
                return outcome, ff, {}
            return ["synthetic-subject"], {"cwd": service, "classify": classify}
        patches = dict(resolve_toolchain=lambda *a, **k: ({"python": tool, "tmux": tool}, []),
            pick_locale=lambda *a, **k: ("en_US.UTF-8", None),
            ensure_python_env=lambda *a, **k: (self.tmp / "venv", {"reused": True}, []),
            check_host_tools=lambda *a, **k: ({}, []),
            check_scratch=lambda *a, **k: [], check_node_npm=lambda *a, **k: [],
            check_dependencies=lambda *a, **k: [], check_capabilities=lambda *a, **k: [],
            run_preflight_script=lambda *a, **k: [],
            scratch_paths=lambda *a: (home, tmp, basetemp), build_command=build,
            OwnedProcesses=Owner, group_alive=lambda pid: mode == "survivor", stop_group=lambda process: None,
            source_identity=lambda *a: {"sha": "synthetic", "dirty": False})
        argv = ["run", "--profile", "pentacle", "--workspace", str(self.tmp / "workspace"),
                "--evidence-dir", str(evidence), "--checkout", str(co), "--tmp-root", str(self.tmp / "short"),
                "--target", target, "--spec", "synthetic", "--series", "retention", "--purpose", "negative_control"]
        if target == "v2-pytest": argv += ["--select", "tests/test_x.py"]
        if target == "cli-pytest": argv += ["--select", "tests"]
        if instruction is not None: argv += ["--pass-env", ge.ENV_NAME]
        with mock.patch.multiple(ge, **patches), mock.patch.object(ge.subprocess, "Popen", return_value=Process()):
            code = ge.main(argv)
        attempts = ga.build_index(evidence)["attempts"]
        self.assertEqual(len(attempts), 1)
        attempt = attempts[0]
        events = [json.loads(p.read_text()) for p in sorted((evidence / "attempts" / attempt["attempt_id"]).glob("*.json"))]
        self.assertEqual([e["state"] for e in events], ["started", "prepared", "subject_started", "terminal"], msg=json.dumps(events[-1], sort_keys=True))
        self.assertEqual(len([e for e in events if e["state"] == "terminal"]), 1)
        return code, attempt, events[-1], home.parent, tmp, basetemp

    def test_ordinary_cli_without_declared_input_retains_existing_entry(self):
        with mock.patch.object(ge, "instruction_snapshot", side_effect=AssertionError("undeclared input was inspected")):
            code, attempt, terminal, *_ = self.run_case("clean", outcome="pass", target="cli-pytest")
        self.assertEqual(code, 0)
        self.assertEqual(attempt["primary_outcome"], "pass")
        self.assertNotIn("passed_environment", terminal["secondary"])

    def test_supplied_cli_input_is_bound_before_and_after_subject(self):
        identity = {"root": "/synthetic/read-only", "manifest": {"path": "/synthetic/manifest", "sha256": "a" * 64}, "files": []}
        with mock.patch.dict(os.environ, {ge.ENV_NAME: identity["root"]}), mock.patch.object(ge, "instruction_snapshot", return_value=identity) as observe:
            code, _, terminal, *_ = self.run_case("clean", outcome="pass", target="cli-pytest", instruction=identity)
        self.assertEqual(code, 0)
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(terminal["secondary"]["passed_environment"], {ge.ENV_NAME: identity})
        prepared = next((self.tmp / "evidence").glob("attempts/*/*-prepared.json"))
        self.assertEqual(json.loads(prepared.read_text())["passed_environment"], {ge.ENV_NAME: identity})

    def test_cli_post_subject_input_drift_is_non_green(self):
        identity = {"root": "/synthetic/read-only", "manifest": {}, "files": []}
        with mock.patch.dict(os.environ, {ge.ENV_NAME: identity["root"]}), mock.patch.object(ge, "instruction_snapshot", side_effect=[identity, ValueError("content drift")]):
            code, attempt, terminal, *_ = self.run_case("clean", outcome="pass", target="cli-pytest", instruction=identity)
        self.assertNotEqual(code, 0)
        self.assertEqual(attempt["primary_outcome"], "harness_failure")
        self.assertEqual(terminal["first_failure"]["code"], "instruction_input_drift")

    def check_retained(self, result, primary, reason):
        code, attempt, terminal, run_dir, tmp, basetemp = result
        self.assertNotEqual(code, 0)
        self.assertEqual(attempt["primary_outcome"], primary)
        self.assertEqual((terminal.get("secondary") or {}).get("cleanup"), "failed")
        self.assertTrue((run_dir / "home/sentinel").is_file())
        self.assertTrue((tmp / "sentinel").is_file())
        retained = terminal["secondary"]["retained_scratch"]
        self.assertEqual(retained["paths"], [str(run_dir), str(tmp)])
        self.assertIn(reason, retained["reasons"])
        return terminal, basetemp

    def test_failed_owner_preserves_product_failure_and_both_scratch_roots(self):
        terminal, base = self.check_retained(self.run_case("owner-failed"), "product_failure", "owner_stop_failed")
        self.assertEqual(terminal["first_failure"], {"stage": "subject", "code": "original_assertion"})
        self.assertEqual(terminal["secondary"]["owned_processes"], "unreaped")
        self.assertTrue((base / ".owned.json").is_file())

    def test_failed_owner_turns_only_pass_into_cleanup_failure(self):
        terminal, _ = self.check_retained(self.run_case("owner-failed", "pass"), "cleanup_failure", "owner_stop_failed")
        self.assertIsNone(terminal["first_failure"])

    def test_failed_owner_keeps_cancellation_primary(self):
        terminal, _ = self.check_retained(self.run_case("cancelled"), "cancelled", "owner_stop_failed")
        self.assertEqual(terminal["first_failure"]["code"], "cancelled")

    def test_unresolved_runner_manifest_is_retained_without_outer_owner(self):
        terminal, base = self.check_retained(self.run_case("manifest", target="v2-unit"), "product_failure", "owner_manifest_unresolved")
        self.assertTrue((base / ".owned.json").is_file())
        self.assertEqual(terminal["first_failure"]["code"], "original_assertion")

    def test_unresolved_declared_runner_tier_is_retained(self):
        _, base = self.check_retained(self.run_case("tier", target="v2-unit"), "product_failure", "tier_root_unresolved:unit")
        self.assertEqual((base / "unit/sentinel").read_text(), "unresolved tier evidence")

    def test_live_subject_survivor_is_retained(self):
        self.check_retained(self.run_case("survivor"), "product_failure", "subject_cleanup_failed")

    def test_resolved_assertion_failure_still_deletes_normal_scratch(self):
        code, attempt, terminal, run_dir, tmp, _ = self.run_case("clean")
        self.assertNotEqual(code, 0)
        self.assertEqual(attempt["primary_outcome"], "product_failure")
        self.assertEqual(terminal["first_failure"]["code"], "original_assertion")
        self.assertNotEqual(terminal["secondary"].get("cleanup"), "failed")
        self.assertNotIn("retained_scratch", terminal["secondary"])
        self.assertFalse(run_dir.exists())
        self.assertFalse(tmp.exists())

    def test_resolved_success_still_deletes_normal_scratch(self):
        code, attempt, terminal, run_dir, tmp, _ = self.run_case("clean", "pass", "v2-unit")
        self.assertEqual(code, 0)
        self.assertEqual(attempt["primary_outcome"], "pass")
        self.assertNotIn("retained_scratch", terminal["secondary"])
        self.assertFalse(run_dir.exists())
        self.assertFalse(tmp.exists())


class MigratedTargets(Tmp):
    def test_merge_compatibility_names_share_the_canonical_target(self):
        cfg = ge.load_config()
        profile = cfg["profiles"]["pentacle"]
        target = profile["targets"]["v2-merge"]
        for alias in ("v2-merge-capacity", "v2-merge-ci"):
            self.assertEqual(profile["targets"][alias], target)
        env = ge.build_env(cfg, profile, target, checkout=HERE.parent, toolchain={}, venv=self.tmp / "v",
                           home=self.tmp / "h", tmp=self.tmp / "t", locale_name="C.UTF-8", evidence=self.tmp / "ev",
                           attempt_id="a", pass_env={}, ambient={"V2_UNIT_TIMEOUT_S": "1", "V2_SMOKE_TIMEOUT_S": "1"})
        for tier, limit in target["tier_timeouts"].items():
            self.assertEqual(env["V2_%s_TIMEOUT_S" % tier.upper()], str(limit))
        cmd, result = ge.build_command(cfg, target, self.tmp / "v", HERE.parent, HERE.parent / profile["service_dir"],
                                       self.tmp / "ev", self.tmp / "t/b", [], target["timeout_s"], env)
        self.assertNotIn("--timeout-seconds", cmd)
        self.assertEqual(cmd[cmd.index("--unit-workers") + 1], str(target["unit_workers"]))
        self.assertIn("merge", cmd)
        budget = cfg["deadline"]
        deadline = sum(target["tier_timeouts"].values()) + budget["preflight_s"] + budget["reserve_s"] + budget["slack_s"]
        deadline += sum(budget["merge_check_bounds_s"].values())
        self.assertEqual(float(cmd[cmd.index("--deadline-seconds") + 1]), deadline)
        self.assertEqual(result["wall_s"], deadline + budget["slack_s"])

    def test_cli_and_shared_targets_use_their_own_roots_without_foreign_plugin(self):
        cfg = ge.load_config(); profile = cfg["profiles"]["pentacle"]
        for name, folder in (("cli-pytest","services/agent-orch"),("shared-pytest","services/_shared")):
            target = profile["targets"][name]
            selected = ge.validate_selection(target,["tests"],HERE.parent)
            cmd, result = ge.build_command(cfg,target,self.tmp / "v",HERE.parent,HERE.parent / profile["service_dir"],
                                           self.tmp / name,self.tmp / "t/b",selected,900,{})
            self.assertEqual(result["cwd"],HERE.parent / folder)
            self.assertNotIn("--strict-capabilities",cmd)
            with self.assertRaises(ge.SetupFailure):ge.validate_selection(target,[],HERE.parent)


class FleetPlacement(Tmp):
    def setUp(self):
        super().setUp()
        self.targets = ge.load_config()["profiles"]["pentacle"]["targets"]
        self.config = {"issuer": ge.socket.gethostname(), "peer": "worker", "venv": "/peer/venv",
                       "expect_seconds": {"shared-pytest": 60}, "spec": "fixture",
                       "host_paths": ["native/", "services/_shared/tests/test_host.py"]}

    def test_every_target_has_one_home_and_local_dependencies_win(self):
        self.assertEqual(set(self.targets), ge.routing.PORTABLE | {"web-gate"})
        for name, target in self.targets.items():
            with self.subTest(target=name):
                reason = ge.routing.placement(self.config, target, [], [], [])
                self.assertEqual(bool(reason), name == "web-gate")
                self.assertTrue(ge.routing.placement(self.config, target, [], [], ["native/signing"]))
        for selection in (["tests"], ["tests/test_unit.py", "tests/test_host.py::test_x"]):
            self.assertIsNotNone(ge.routing.placement(self.config, self.targets["shared-pytest"], selection, [], []))
        npm = self.targets["npm-test"]
        self.assertIsNone(ge.routing.placement(self.config, npm, [], ["test/e2e/lib/verdict.test.js"], []))
        self.assertTrue(ge.routing.placement(self.config, npm, [], ["test/e2e/console_capture.test.js"], [], browser=True))

    def test_unreachable_or_ineligible_runner_never_defaults_local(self):
        for status in ({}, {"resource": "gate-runner:worker", "snapshot_available": True,
                            "host_load": {"source": "unavailable"}}):
            with mock.patch.object(subprocess, "check_output", return_value=json.dumps(status)):
                with self.assertRaises(ValueError):
                    ge.routing.check_peer("worker")

    def test_no_booking_or_subject_on_invalid_direct_requests(self):
        path = self.tmp / "routing.json"
        for case in ("seat", "spec", "budget", "config", "dirty"):
            cfg = dict(self.config)
            if case == "spec":
                del cfg["spec"]
            if case == "budget":
                cfg["expect_seconds"] = {}
            path.write_text("{}" if case == "config" else json.dumps(cfg))
            env = {"PENTACLE_GATE_ROUTING": str(path), "PENTACLE_GATE_WINDOW": "", "PENTACLE_GATE_HOST": "",
                   "AGENT_ORCH_STREAM_ID": "" if case == "seat" else "x:y"}
            with self.subTest(case=case), mock.patch.dict(os.environ, env), \
                    mock.patch.object(ge, "source_identity", return_value={"sha": "a"*40, "dirty": case == "dirty"}), \
                    mock.patch.object(ge, "ensure_python_env") as prepare, mock.patch.object(os, "execvp") as launch:
                rc = ge.main(["run", "--target", "shared-pytest", "--select", "tests", "--profile", "pentacle",
                              "--workspace", str(self.tmp / "ws")])
                self.assertEqual(rc, 3)
                launch.assert_not_called()
                prepare.assert_not_called()

    def test_no_nested_or_forged_handoffs(self):
        for host, hold, extra in (("worker", "", []), ("", "hold-" + "f"*32, []),
                                  ("", "", ["--queued-commit", "a"*40, "--queued-home-bytes", "40"])):
            with self.subTest(host=host, hold=hold), mock.patch.dict(os.environ, {
                    "PENTACLE_GATE_ROUTING": "fixture", "PENTACLE_GATE_HOST": host,
                    "PENTACLE_GATE_WINDOW": hold}), mock.patch.object(os, "execvp") as book:
                with self.assertRaises(SystemExit) as error:
                    ge.main(["run", "--profile", "pentacle", "--workspace", str(self.tmp),
                             "--target", "v2-unit", *extra])
                self.assertEqual(error.exception.code, 2)
                book.assert_not_called()

    def test_configured_pre_push_runs_all_suites_sequentially_and_stops_on_failure(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.tmp, text=True).strip()
        git("init", "-q")
        git("-c", "user.name=x", "-c", "user.email=x", "commit", "--allow-empty", "-qm", "base")
        base = git("rev-parse", "HEAD")
        file = self.tmp / "services/agent-orch/changed.py"
        file.parent.mkdir(parents=True)
        file.touch()
        git("add", ".")
        git("-c", "user.name=x", "-c", "user.email=x", "commit", "-qm", "change")
        head = git("rev-parse", "HEAD")
        (self.tmp / ".git/info/exclude").write_text(".venv/\n")
        python = self.tmp / "services/chat-stream-v2/.venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\necho "$@" >> .git/calls\ncase "$*" in *cli-pytest*) exit "$CLI_EXIT";; esac\n')
        python.chmod(0o755)
        hook = HERE.parent / "tools/git-hooks/pre-push"
        long_tmp = self.tmp / ".git" / ("x" * 60)
        long_tmp.mkdir()
        for rc in (0, 3):
            calls = self.tmp / ".git/calls"
            calls.write_text("")
            result = subprocess.run(["bash", str(hook), "origin"], cwd=self.tmp, capture_output=True,
                input=f"refs/heads/local {head} refs/heads/main {base}\n", text=True,
                env=dict(PATH=os.environ["PATH"], TMPDIR=str(long_tmp), CLI_EXIT=str(rc), PENTACLE_GATE_ROUTING="fixture",
                         PENTACLE_SKIP_PREPUSH=""))
            self.assertEqual(result.returncode, rc, result.stderr)
            commands = [line.split() for line in calls.read_text().splitlines()]
            self.assertEqual([line[line.index("--target")+1] for line in commands],
                             ["v2-merge", "cli-pytest"] + ([] if rc else ["shared-pytest"]))
            workspace = Path(commands[0][commands[0].index("--workspace")+1]).resolve()
            self.addCleanup(workspace.parent.rmdir)  # fake interpreter writes no evidence
            socket_path = workspace / "runs/12345678/home/.ssh/cm/cm-0123456789abcdef.sock"
            self.assertLessEqual(len(os.fsencode(socket_path)), 100)
            for line in commands[1:]:
                self.assertEqual(line[-3:], ["--select", "tests", "--hook-suite"])


class QueuedAdmission(Tmp):
    def setUp(self):
        super().setUp()
        self.addCleanup(sys.path.__setitem__, slice(None), sys.path[:])
        sys.path.insert(0, str(HERE))

    def quarantine(self, expiry="2026-12-10", owner="fixture:v2-owner"):
        row = {"id": "daemon::tests/test_fixture.py::test_case", "owner": owner,
               "reason": "fixture", "expires": expiry}
        folder = self.tmp / "scripts"
        folder.mkdir(exist_ok=True)
        data = json.dumps({"version": 2, "nonblocking_tests": [row]})
        (folder / "quarantine-v2.json").write_text(data)
        return data

    def test_utc_expiry_in_both_snapshots_and_a_candidate_repair(self):
        import gate_prelease as prelease

        main_data = self.quarantine()
        before = datetime(2026, 12, 9, 23, 55, tzinfo=timezone.utc)
        after = datetime(2026, 12, 10, tzinfo=timezone.utc)
        with mock.patch.object(prelease.subprocess, "run", return_value=done(out=main_data)):
            eligible = prelease.quarantine_checks(self.tmp, "main", 900, now=before)
            self.assertEqual(eligible["errors"], {})
            self.assertEqual(eligible["planned_finish_utc"], "2026-12-10T00:10:00+00:00")
            [warning] = eligible["warnings"]
            self.assertEqual(warning["sources"], ["candidate", "main"])
            self.assertEqual(warning["expires_utc"], "2026-12-10T00:00:00+00:00")
            expired = prelease.quarantine_checks(self.tmp, "main", 900, now=after)
            self.assertEqual(set(expired["errors"]), {"candidate", "main"})
            self.assertEqual(expired["warnings"], [])
            self.quarantine("2026-12-16")
            repair = prelease.quarantine_checks(self.tmp, "main", 900, now=after)
            self.assertEqual(set(repair["errors"]), {"main"})

    def test_warning_targets_stream_and_routes_prose_to_assistant(self):
        import gate_prelease as prelease

        row = {"id": "daemon::tests/test_fixture.py::test_case", "expires_utc": "2026-12-10T00:00:00+00:00", "sources": ["main"]}
        warnings = [dict(row, owner=owner) for owner in ("fixture:v2-owner", "front desk")]
        response = done(out=json.dumps({"type": "tell.ok", "delivery_status": "delivered", "tell_id": "fixture"}))
        with mock.patch.dict(os.environ, {"PENTACLE_ASSISTANT_PRIMARY_NAME": "fixture-assistant"}), \
                mock.patch.object(prelease.subprocess, "run", return_value=response) as tell:
            deliveries = prelease.notify_owners(warnings)
        self.assertEqual([entry["recipient"] for entry in deliveries], ["fixture:v2-owner", "fixture-assistant"])
        self.assertEqual([entry["status"] for entry in deliveries], ["delivered", "delivered"])
        self.assertIn("front desk", tell.call_args.args[0][-1])

    def test_merge_admission_records_residue_before_any_booking_or_runner_probe(self):
        import gate_prelease as prelease

        sys.path.insert(0, str(HERE.parent / "services/chat-stream-v2/tools"))
        import gate_base

        self.quarantine("2999-01-01")
        checkout = self.tmp / "source"
        checkout.mkdir()
        shutil.move(self.tmp / "scripts", checkout / "scripts")
        sha = "a" * 40
        pin = {"target_tip": "b" * 40, "merge_base": "c" * 40, "candidate_sha": sha}
        tool = {"path": sys.executable, "realpath": sys.executable, "version": "3.13.15", "sha256": "fixture"}

        def ssh_check(_python, _service_dir, _env, log_dir):
            log = log_dir / "ssh-path.log"
            log.write_text("82\n")
            return {"check": "ssh-path", "passed": True, "log": str(log), "bytes": 82}

        def residue_check(_python, _checkout, _env, log_dir, base_pin):
            self.assertIs(base_pin, pin)
            checks = []
            for label, rule in (("public_residue", "private_home_path"), ("fleet_residue", "fleet_host")):
                log = log_dir / f"{label}.log"
                log.write_text(rule)
                checks.append({"check": label, "passed": label != rejected, "log": str(log), "detail": rule})
            return checks

        for rejected in (None, "public_residue", "fleet_residue"):
            with self.subTest(rejected=rejected):
                evidence = self.tmp / str(rejected)
                argv = ["queue", "--profile", "pentacle", "--target", "v2-merge-capacity", "--checkout", str(checkout),
                        "--workspace", str(self.tmp / "ws"), "--evidence-dir", str(evidence),
                        "--spec", "fixture", "--expect-seconds", "90"]
                with mock.patch.multiple(ge, REPO_ROOT=checkout, source_identity=lambda *_: {"sha": sha, "dirty": False},
                                         resolve_toolchain=lambda *a: ({"python": tool}, []), pick_locale=lambda *a: ("C", None),
                                         prepared_key=lambda *a: "fixture", ensure_python_env=lambda *a: (self.tmp / "venv", {}, []),
                                         check_dependencies=lambda *a: [], check_scratch=lambda *a: []), \
                        mock.patch.object(gate_base, "fetch_pin", return_value=pin), \
                        mock.patch.multiple(prelease, check_ssh_path=ssh_check, check_selectors=lambda *a: [],
                                            check_residue=residue_check,
                                            quarantine_checks=lambda *a: {"errors": {}, "warnings": []}), \
                        mock.patch.object(ge, "run_preflight_script", return_value=[]) as runner_preflight, \
                        mock.patch.object(ge.os, "chdir"), mock.patch.object(ge.os, "execvp") as book:
                    self.assertEqual(ge.main(argv), 3 if rejected else 0)
                self.assertEqual(book.call_count, 0 if rejected else 1)
                runner_preflight.assert_not_called()
                [terminal] = (evidence / "attempts").glob("*/*terminal.json")
                receipt = json.loads(terminal.read_text())
                names = {Path(ref["path"]).name for ref in receipt["evidence"]}
                expected = {"ssh-path.log", "public_residue.log", "fleet_residue.log"}
                if rejected:
                    self.assertEqual(receipt["first_failure"]["code"], "prelease_" + rejected)
                else:
                    expected.add("base-pin.json")
                self.assertEqual(names, expected)

    def test_fleet_default_books_peer_and_preserves_prelease(self):
        import gate_prelease as prelease
        sys.path.insert(0, str(HERE.parent / "services/chat-stream-v2/tools"))
        import gate_base

        checkout = self.tmp / "source"
        checkout.mkdir()
        self.quarantine("2999-01-01")
        shutil.move(self.tmp / "scripts", checkout / "scripts")
        def git(*args):
            return subprocess.check_output(["git", "-C", str(checkout), *args], text=True).strip()

        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=x", "-c", "user.email=x", "commit", "-qm", "fixture")
        sha = git("rev-parse", "HEAD")
        ref = "refs/pentacle/gate-targets/" + "a" * 32
        git("update-ref", ref, sha)
        pin = dict(candidate_sha=sha, target_tip=sha, merge_base=sha, fetched_ref=ref)
        tool = {"path": sys.executable, "realpath": sys.executable, "version": "3.13.15", "sha256": "fixture"}
        settings = self.tmp / "routing.json"
        settings.write_text(json.dumps({"issuer": ge.socket.gethostname(), "peer": "worker",
            "venv": "/test/venv", "expect_seconds": {"v2-merge-capacity": 90}, "spec": "fixture",
            "host_paths": ["native/"]}))
        fake_exe(self.tmp, "agent-orch", '{"resource":"gate-runner:worker","host_load":{"source":"peer"}, "snapshot_available":true}')
        env = {"PENTACLE_GATE_ROUTING": str(settings), "PENTACLE_GATE_WINDOW": "", "PENTACLE_GATE_HOST": "",
               "AGENT_ORCH_STREAM_ID": "issuer:v2-fixture",
               "PATH": str(self.tmp) + os.pathsep + os.environ["PATH"]}
        for mode in ("queue", "run"):
            evidence = self.tmp / mode
            argv = [mode, "--profile", "pentacle", "--target", "v2-merge-capacity", "--checkout", str(checkout),
                    "--workspace", str(self.tmp / "ws"), "--evidence-dir", str(evidence)]
            if mode == "queue":
                argv += ["--spec", "fixture", "--expect-seconds", "90"]
            with mock.patch.dict(os.environ, env), mock.patch.multiple(
                    ge, REPO_ROOT=checkout, resolve_toolchain=lambda *a: ({"python": tool}, []),
                    pick_locale=lambda *a: ("C", None), prepared_key=lambda *a: "fixture",
                    ensure_python_env=lambda *a: (self.tmp / "venv", {}, []),
                    check_dependencies=lambda *a: [], check_scratch=lambda *a: []), \
                    mock.patch.object(gate_base, "fetch_pin", return_value=pin), \
                    mock.patch.multiple(prelease, check_ssh_path=lambda *a: {"passed": True},
                                        check_selectors=lambda *a: [], check_residue=lambda *a: [],
                                        quarantine_checks=lambda *a: {"errors": {}, "warnings": []}), \
                    mock.patch.object(ge.os, "chdir"), mock.patch.object(ge.os, "execvp") as book:
                self.assertEqual(ge.main(argv), 0)
            cmd = book.call_args.args[1]
            self.assertIn("--host", cmd)
            self.assertEqual(cmd[cmd.index("--host")+1], "worker")
            self.assertEqual(cmd[cmd.index("--profile")+1], "v2-merge-capacity")
            self.assertIn("--bundle-sha256", cmd)
            self.assertIn("--base-pin", cmd)

    def test_queued_child_rechecks_source_and_date_before_preflight(self):
        self.quarantine("2000-01-01")
        sha = "a" * 40
        checkout = self.tmp / "source"
        checkout.mkdir()
        shutil.move(self.tmp / "scripts", checkout / "scripts")
        workspace = self.tmp / "ws"
        home, _, _ = ge.scratch_paths(workspace, self.tmp / "t", "f" * 32)
        argv = ["run", "--profile", "pentacle", "--target", "v2-unit", "--checkout", str(checkout),
                "--workspace", str(workspace),
                "--evidence-dir", str(self.tmp / "ev"), "--queued-commit", sha,
                "--queued-home-bytes", str(len(os.fsencode(home)))]
        for found, reason in (("b" * 40, "prelease_source"), (sha, "quarantine_invalid")):
            with self.subTest(reason=reason), mock.patch.object(ge, "REPO_ROOT", checkout), \
                    mock.patch.object(ge, "source_identity", return_value={"sha": found, "dirty": False}), \
                    mock.patch.object(ge, "resolve_toolchain") as toolchain:
                self.assertEqual(ge.main(argv), 3)
                toolchain.assert_not_called()
        failures = [json.loads(p.read_text())["first_failure"]["code"] for p in
                    (self.tmp / "ev" / "attempts").glob("*/0002-terminal.json")]
        self.assertCountEqual(failures, ["prelease_source", "quarantine_invalid"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
