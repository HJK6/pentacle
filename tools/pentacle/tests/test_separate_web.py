"""The guided Web checkout is versioned separately from the daemon."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from pentacle import discovery as d
from pentacle.doctor import Snapshot, evaluate


class SeparateWebTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="separate web ")
        self.addCleanup(temp.cleanup)
        parent = Path(temp.name).resolve()
        self.core, self.web = parent / "pentacle", parent / "pentacle-web"
        self.pin = self.core / "releases/web.commit"
        self.pin.parent.mkdir(parents=True)
        self.stamp = self.web / "renderer/dist/web/build-commit.json"
        self.stamp.parent.mkdir(parents=True)
        self.head, self.client = "a" * 40, "b" * 40
        self.pin.write_text(self.client + "\n")
        self.stamp.write_text(json.dumps({"schema_version": 1, "build_commit": self.client}))
        self.assets = [self.stamp.parent / "next" / name for name in ("index.html", "bundle.js")]
        self.assets[0].parent.mkdir()
        for asset in self.assets:
            asset.write_text("fixture")
        self.calls = []

    def checks(self, served, checkout=None):
        def run(argv, **options):
            self.calls.append((argv, options))
            out = ""
            if argv[:2] == ["node", "--version"]:
                out = "v22.18.0"
            if argv[0] == "git" and "rev-parse" in argv:
                out = (checkout or self.client) if Path(argv[2]) == self.web else self.head
            return subprocess.CompletedProcess(argv, 0, out, "")

        snap = object.__new__(Snapshot)
        snap.root, snap.python = self.core, sys.executable
        snap.identity = {"install": {"commit": self.head, "version": None}, "latest": {"commit": None},
                         "daemon": {"commit": self.head}, "web": {"build_commit": served}}
        snap.manifest = {"source": "none"}
        snap.daemon = {"runtime_sha": self.head}
        snap.web = snap.daemon_process = snap.daemon_unit = snap.config = None
        snap.web_state = "ok" if served else "challenge"
        snap.daemon_url = "ws://127.0.0.1:1"
        snap.config_path = self.core.parent / "host.json"
        with patch.object(d, "run", side_effect=run), patch("pentacle.install.run", side_effect=run), patch("shutil.which", return_value="/usr/bin/tool"), \
                patch.dict(os.environ, {"HOME": str(self.core.parent)}):
            return {c["id"]: c for c in evaluate(snap.facts())}

    def test_separate_build_and_running_web_are_independent(self):
        good = self.checks(self.client)
        self.assertEqual(good["web.commit"]["status"], "ok")
        self.assertEqual(good["daemon.commit"]["status"], "ok")
        self.assertEqual(good["web.build"]["status"], "ok")
        self.assertEqual([opts["cwd"] for args, opts in self.calls if args[:2] == ["npm", "ls"]], [self.web])
        self.assertEqual(self.checks(self.head)["web.commit"]["status"], "fail")
        self.assertEqual(self.checks(self.client, self.head)["web.build"]["status"], "fail")
        self.assertEqual(self.checks(self.client)["web.build"]["status"], "ok")

    def test_stamp_alone_cannot_prove_a_local_build(self):
        for asset in self.assets:
            with self.subTest(asset=asset.name):
                asset.unlink()
                self.assertEqual(self.checks(None)["web.build"]["status"], "fail")
                asset.touch()
                self.assertEqual(self.checks(None)["web.build"]["status"], "fail")
                asset.write_text("restored")
                self.assertEqual(self.checks(None)["web.build"]["status"], "ok")

    def test_login_does_not_hide_a_missing_or_stale_build(self):
        self.stamp.unlink()
        checks = self.checks(None)
        self.assertEqual(checks["web.reachable"]["status"], "warn")
        self.assertEqual(checks["web.commit"]["status"], "skip")
        self.assertIn("web.build", checks)
        self.assertEqual(checks["web.build"]["status"], "fail")
        self.stamp.write_text(json.dumps({"schema_version": 1, "build_commit": self.head}))
        self.assertEqual(self.checks(None)["web.build"]["status"], "fail")
        self.pin.write_text("invalid")
        self.assertEqual(self.checks(self.head)["web.commit"]["status"], "fail")

    def test_bundled_release_still_uses_daemon_commit(self):
        self.pin.unlink()
        (self.core / "server").mkdir()
        (self.core / "server/index.js").touch()
        self.assertEqual(self.checks(self.head)["web.commit"]["status"], "ok")
        self.assertEqual(self.checks(self.client)["web.commit"]["status"], "fail")

    def test_web_profile_is_data_and_must_select_the_same_credential(self):
        base = self.core.parent
        host, profile, token = base / "host.json", base / "profile.js", base / "daemon.token"
        host.write_text(json.dumps({"profile": str(profile), "credential": str(token)}))
        stream = {"url": "ws://127.0.0.1:7791", "tokenPath": str(token)}
        literal = "module.exports = " + json.dumps({"chatStream": stream}, indent=2) + ";\n"
        profile.write_text(literal)
        with patch.object(d, "run", side_effect=AssertionError("executable profile")):
            config = d.config(self.core, host)
            self.assertEqual(config["daemon_url"], stream["url"])
            self.assertEqual(config["token_path"], str(token))
            for bad in (literal + "throw Error();", literal.replace("daemon.token", "other"), "[]", ""):
                profile.write_text(bad)
                self.assertIsNone(d.config(self.core, host))

    def test_missing_pin_after_removal_cannot_accept_daemon_as_web(self):
        self.pin.with_name("manifest.json").write_text("{}")
        self.pin.unlink()
        checks = self.checks(self.head)
        self.assertEqual(checks["web.build"]["status"], "fail")
        self.assertEqual(checks["web.commit"]["status"], "fail")
