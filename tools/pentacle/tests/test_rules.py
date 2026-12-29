"""Public rules live in a selected Git revision. All writable paths here are disposable."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "services/agent-orch"))
from pentacle.cli import main
from pentacle import rules
from pentacle.stores import Refused


class Rules(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="rules test ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.memory, self.repo = self.home / "private", self.home / "install"
        self.repo.mkdir()
        self.env = {"HOME": str(self.home), "AGENT_ORCH_MEMORY_REPO": str(self.memory), "PATH": os.environ["PATH"]}
        override = patch.dict(os.environ, self.env, clear=True)
        override.start()
        self.addCleanup(override.stop)
        self.git("init", "-q")
        self.git("config", "user.name", "Example")
        self.git("config", "user.email", "example@example.invalid")
        self.first = self.version("first")

    def git(self, *argv):
        return subprocess.check_output(["git", "-C", self.repo, *argv], text=True).strip()

    def version(self, label):
        for name in (*rules.SHARED, *rules.PRIVATE):
            path = self.repo / "process" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("---\nid: fixture\n---\n\n" + (label + " " + name + "\n" if name in rules.SHARED else ""))
        self.git("add", "process")
        self.git("commit", "-qm", label)
        return self.git("rev-parse", "HEAD")

    def command(self, *flags):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["update", "--install", str(self.repo), *map(str, flags)])
        return code, out.getvalue() + err.getvalue()

    def test_setup_repeat_and_private_planner(self):
        path = self.memory / rules.PRIVATE[2]
        path.parent.mkdir(parents=True)
        path.write_text("---\nid: my-note\n---\n\nmy preference\n")
        private = path.read_bytes(), path.stat().st_ino
        for _ in range(2):
            self.assertEqual(self.command("--install-rules")[0], 0)
            self.assertEqual(private, (path.read_bytes(), path.stat().st_ino))
            planner = (self.memory / rules.SHARED[2]).read_text()
            self.assertTrue(planner.endswith("planner_baseline.md\nmy preference\n"))
            self.assertNotIn("my-note", planner)
        for name in (*rules.SHARED, *rules.PRIVATE):
            self.assertTrue((self.memory / name).is_file())
        path.write_text("new preference\n")
        self.assertEqual(self.command("--install-rules")[0], 0)
        self.assertTrue((self.memory / rules.SHARED[2]).read_text().endswith("new preference\n"))

    def test_conflict_keeps_every_file_and_stage_isolated(self):
        self.assertEqual(self.command("--install-rules")[0], 0)
        edited = self.memory / rules.SHARED[-1]
        edited.write_text("LOCAL ONLY\n")
        second = self.version("second")
        code, text = self.command("--install-rules")
        self.assertEqual(code, 2)
        self.assertIn("private", text)
        self.assertNotIn("LOCAL ONLY", text)
        self.assertEqual(edited.read_text(), "LOCAL ONLY\n")
        self.assertIn("first", (self.memory / rules.SHARED[0]).read_text())
        stage = self.home / "stage"
        self.assertEqual(self.command("--install-rules", "--stage-rules", stage)[0], 0)
        self.assertIn("second", (stage / rules.SHARED[-1]).read_text())
        self.assertEqual(json.loads((stage / "rules.json").read_text())["commit"], second)
        self.assertEqual(edited.read_text(), "LOCAL ONLY\n")
        for path in rules.PRIVATE:
            self.assertFalse((stage / path).exists())

    def test_readback_needs_real_delivery_and_matching_text(self):
        self.assertEqual(self.command("--install-rules")[0], 0)
        (self.memory / rules.PRIVATE[0]).write_text("---\nid: private\n---\n\nnew\n")
        identity = hashlib.sha256(("first " + rules.SHARED[0] + "\nnew\n").encode()).hexdigest()
        proof = dict(seat="front_desk", identity=identity, matches_current=True, delivery_status="delivered")
        env = {**rules.delivery_environment(self.memory, {}), "PENTACLE_ASSISTANT_GUIDELINES_ENABLED": "1"}
        with patch.object(rules, "inspect_delivery", return_value=proof), patch.object(
                rules.d, "listener", return_value=SimpleNamespace(env=env)):
            self.assertEqual(self.command("--verify-rules")[0], 0)
            for field, value in (("identity", "a"*64), ("delivery_status", "pasted_unsubmitted"),
                                 ("matches_current", False), ("seat", "advisor")):
                with patch.dict(proof, {field: value}):
                    self.assertEqual(self.command("--verify-rules")[0], 2)
            self.version("second")
            self.assertEqual(self.command("--verify-rules")[0], 2)

    def test_roll_back_across_releases_and_keep_new_private_changes(self):
        self.assertEqual(self.command("--install-rules")[0], 0)
        directory = self.home / "plan"
        directory.mkdir()
        second = self.version("second")
        rules.install(self.repo, previous=self.first, plan_dir=directory)
        planner = self.memory / rules.PRIVATE[2]
        planner.write_text("added later\n")
        rules.restore(self.repo, directory)
        self.assertEqual(planner.read_text(), "added later\n")
        expected = "first " + rules.SHARED[2] + "\nadded later\n"
        self.assertTrue((self.memory / rules.SHARED[2]).read_text().endswith(expected))
        self.assertNotEqual(self.first, second)

    def test_restore_to_unmanaged_and_refuse_after_user_edit(self):
        directory = self.home / "plan"
        directory.mkdir()
        rules.install(self.repo, previous=self.first, plan_dir=directory)
        self.assertFalse(any((self.memory / key).exists() for key in rules.PRIVATE))
        path = self.memory / rules.SHARED[1]
        original = path.read_bytes()
        path.write_text("keep local\n")
        with self.assertRaises(Refused):
            rules.restore(self.repo, directory)
        self.assertEqual(path.read_text(), "keep local\n")
        path.write_bytes(original)
        rules.restore(self.repo, directory)
        self.assertFalse(any((self.memory / key).exists() for key in rules.SHARED))

    def test_publisher_staging_has_no_private_files_or_live_writes(self):
        marker = self.memory / "scripts/memory_client.py"
        marker.parent.mkdir(parents=True)
        marker.touch()
        path = self.memory / rules.PRIVATE[2]
        path.parent.mkdir(parents=True)
        path.write_text("private tail\n")
        stage = self.home / "stage"
        self.assertEqual(self.command("--install-rules")[0], 2)
        self.assertEqual(self.command("--install-rules", "--stage-rules", stage)[0], 0)
        self.assertTrue((stage / rules.SHARED[2]).read_text().endswith("private tail\n"))
        self.assertFalse(any((self.memory / name).exists() for name in rules.SHARED))
        self.assertFalse((self.repo / ".pentacle-deploy").exists())

    def test_uses_committed_source_and_rejects_symlink(self):
        (self.repo / "process" / rules.SHARED[0]).write_text("uncommitted content")
        outside = self.home / "outside"
        outside.mkdir()
        self.memory.mkdir()
        (self.memory / "agents").symlink_to(outside)
        self.assertEqual(self.command("--install-rules")[0], 2)
        self.assertEqual(list(outside.iterdir()), [])
        (self.memory / "agents").unlink()
        self.assertEqual(self.command("--install-rules")[0], 0)
        self.assertIn("first", (self.memory / rules.SHARED[0]).read_text())

    def test_readback_uses_current_binding_and_preserves_extra_private_files(self):
        self.assertEqual(self.command("--install-rules")[0], 0)
        extra = "agents/private/notes.md"
        (self.memory / extra).write_text("last\n")
        env = rules.delivery_environment(self.memory, {rules.FRONT: rules.SHARED[0] + ":" + extra})
        self.assertEqual(env[rules.FRONT].split(":"), [rules.SHARED[0], rules.PRIVATE[0], extra])
        self.assertEqual(env[rules.ADVISOR].split(":"), [rules.SHARED[1], rules.PRIVATE[1]])
        with patch.object(rules.d, "listener", return_value=SimpleNamespace(env=env)):
            self.assertIn("disabled", self.command("--verify-rules")[1])
            env["PENTACLE_ASSISTANT_GUIDELINES_ENABLED"] = "1"
            identity = hashlib.sha256(("first " + rules.SHARED[0] + "\nlast\n").encode()).hexdigest()
            binding = {"type": "assistant.binding.ok", "stream_id": "local:desk", "generation": "g2"}
            inspection = {"type": "inspect_stream.ok", "stream_id": "local:desk", "session": {"session_generation": "g2"},
                          "assistant_guidelines": {"seat": "front_desk", "identity": identity,
                             "delivery_status": "delivered", "matches_current": True}}
            def rpc(msg):
                if msg["type"] == "assistant.binding":
                    return binding
                self.assertEqual(msg["stream_id"], "local:desk")
                return inspection
            operator = SimpleNamespace(rpc=rpc)
            with patch.object(rules, "inspect_delivery", side_effect=lambda *_: rules.delivery_proof(operator)):
                self.assertEqual(self.command("--verify-rules")[0], 0)
                binding["generation"] = "g3"
                self.assertEqual(self.command("--verify-rules")[0], 2)
                binding["type"] = "assistant.binding.error"
                self.assertEqual(self.command("--verify-rules")[0], 2)

    def test_automatic_delivery_still_requires_a_receipt(self):
        self.assertEqual(self.command("--install-rules")[0], 0)
        env = rules.delivery_environment(self.memory, {})
        env["PENTACLE_ASSISTANT_COMPOSITE_ENABLED"] = "1"
        env["PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID"] = "local:desk"
        env["PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION"] = "g1"
        with patch.object(rules.d, "listener", return_value=SimpleNamespace(env=env)), patch.object(
                rules, "inspect_delivery", return_value={}) as inspect:
            self.assertEqual(self.command("--verify-rules")[0], 2)
            inspect.assert_called_once()
            env["PENTACLE_ASSISTANT_GUIDELINES_ENABLED"] = "0"
            self.assertIn("disabled", self.command("--verify-rules")[1])
            inspect.assert_called_once()

    def test_automatic_delivery_after_durable_rebind(self):
        import sqlite3
        service = Path(__file__).resolve().parents[3] / "services/chat-stream-v2"
        with patch.object(sys, "path", [str(service), *sys.path]):
            from store_assistant_binding import ASSISTANT_BINDING_DDL, _binding_conn

        self.assertEqual(self.command("--install-rules")[0], 0)
        env = rules.delivery_environment(self.memory, {})
        env.update(PENTACLE_ASSISTANT_COMPOSITE_ENABLED="1", PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID="local:assistant",
                   PENTACLE_ASSISTANT_ROUTER_ENDPOINT="ssh://fixture/route", PENTACLE_ASSISTANT_ROUTER_ACTION_PATH="/route",
                   PENTACLE_ASSISTANT_ASTRA_STREAM_ID="local:first", PENTACLE_ASSISTANT_LUNA_STREAM_ID="local:second")
        db = self.home / "binding.db"
        with contextlib.closing(sqlite3.connect(db)) as writer:
            writer.execute(ASSISTANT_BINDING_DDL)
            writer.execute("INSERT INTO v2_assistant_direct_binding VALUES ('assistant','local:desk','g2',1,'now')")
            writer.commit()
        with contextlib.closing(sqlite3.connect(db)) as reader:
            reader.row_factory = sqlite3.Row
            binding = _binding_conn(reader, {}, include_target=False)
        self.assertEqual(binding["source"], "durable")
        reply = dict(binding, type="assistant.binding.ok")
        view = dict(type="inspect_stream.ok", stream_id="local:desk", session={"session_generation": "g2"})

        def rpc(msg):
            if msg["type"] == "assistant.binding":
                return reply
            self.assertEqual(msg, {"type": "inspect_stream", "stream_id": "local:desk", "event_tail": 0})
            return view

        operator = SimpleNamespace(rpc=rpc)
        with patch.object(rules.d, "listener", return_value=SimpleNamespace(env=env)), patch.object(
                rules, "inspect_delivery", side_effect=lambda *_: rules.delivery_proof(operator)):
            self.assertEqual(self.command("--verify-rules")[0], 2)
            identity = hashlib.sha256(("first " + rules.SHARED[0] + "\n").encode()).hexdigest()
            proof = dict(seat="front_desk", identity=identity, matches_current=False, delivery_status="delivered")
            view["assistant_guidelines"] = proof
            self.assertEqual(self.command("--verify-rules")[0], 2)
            proof["matches_current"] = True
            code, text = self.command("--verify-rules")
            self.assertEqual(code, 0)
            self.assertIn("Delivered identity", text)
            for reply in ({"type": "assistant.binding.error"}, {"type": "assistant.binding.ok"},
                          dict(reply, generation="")):
                code, text = self.command("--verify-rules")
                self.assertEqual(code, 2)
                self.assertIn("Cannot verify", text)
            reply = dict(type="assistant.binding.ok", source="unconfigured", stream_id="", generation="")
            code, text = self.command("--verify-rules")
            self.assertEqual(code, 0)
            self.assertIn("without a bound desk", text)
