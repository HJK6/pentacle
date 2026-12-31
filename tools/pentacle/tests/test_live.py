"""The functional probe closes only its created session through v2 proof."""
import contextlib
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from pentacle.live import _main


class LiveTest(unittest.TestCase):
    def test_folder_trust_close_reaches_live_check(self):
        from pentacle.doctor import CHECKS, evaluate
        from pentacle.live import probe
        config = types.ModuleType("agent_orch.config")
        config.load_config = lambda: types.SimpleNamespace(host_id="example")
        client = types.ModuleType("agent_orch.wsclient")
        async def catalog(*args, **kwargs):
            return {"profiles": {"test_prompt": {"claude": ["test-model", "low"]}}}
        async def spawn(*args, **kwargs):
            return {"type": "spawn.ok", "stream_id": "example:probe"}
        inspections = iter([{"session": {"status": "closed"}, "recent_events": [],
                             "close_audit": {"reason": "claude_folder_trust_required: Claude requires folder trust for this workspace before it can start"}},
                            {"recent_events": [{"kind": "ASSIST_TEXT", "text": "PENTACLE_DOCTOR_OK"}]}])
        async def inspect(*args, **kwargs):
            return next(inspections)
        async def close(*args, **kwargs):
            return {"type": "close.ok"}
        client.spawn_catalog_get_once, client.spawn_once = catalog, spawn
        client.inspect_stream_once, client._operator_envelope_rpc = inspect, close
        modules = {"agent_orch": types.ModuleType("agent_orch"), "agent_orch.config": config, "agent_orch.wsclient": client}
        with patch.dict(sys.modules, modules), patch("pentacle.live.time.sleep"), contextlib.redirect_stdout(io.StringIO()) as output:
            _main("claude")
        snapshot = types.SimpleNamespace(daemon_process=types.SimpleNamespace(option=lambda name: name == "--claude-bin"),
                                         python="python", root=Path("."), cli_environment=lambda: {})
        result = types.SimpleNamespace(returncode=1, stdout=output.getvalue())
        with patch("pentacle.discovery.run", return_value=result):
            fact = probe(snapshot)
        facts = {key: "ok" for key, *_ in CHECKS}
        facts["live.reply"] = ("ok" if fact else "fail") if isinstance(fact, bool) else fact
        check = evaluate(facts, live=True)[-1]
        self.assertEqual(check["status"], "fail")
        self.assertIn("folder trust", check["finding"])
        self.assertEqual(check["fix"], "Run claude --dangerously-skip-permissions once in your workspace folder and accept both questions, before the first chat.")

    def test_spawn_trust_error_and_other_failures_are_fixed_outcomes(self):
        for code in ("claude_folder_trust_required", "claude_permission_mode_required"):
            with self.subTest(code):
                self.question_is_a_fixed_outcome(code)

    def question_is_a_fixed_outcome(self, code):
        from pentacle.doctor import CHECKS, evaluate
        from pentacle.live import probe
        config = types.ModuleType("agent_orch.config")
        config.load_config = lambda: types.SimpleNamespace(host_id="example")
        client = types.ModuleType("agent_orch.wsclient")
        async def catalog(*args, **kwargs):
            return {"profiles": {"test_prompt": {"claude": ["test-model", "low"]}}}
        async def spawn(*args, **kwargs):
            return {"type": "spawn.error", "error_code": code, "error": "SECRET_SEED"}
        async def unused(*args, **kwargs):
            self.fail("No session was admitted")
        client.spawn_catalog_get_once, client.spawn_once = catalog, spawn
        client.inspect_stream_once, client._operator_envelope_rpc = unused, unused
        modules = {"agent_orch": types.ModuleType("agent_orch"), "agent_orch.config": config, "agent_orch.wsclient": client}
        with patch.dict(sys.modules, modules), contextlib.redirect_stdout(io.StringIO()) as output:
            _main("claude")
        self.assertNotIn("SECRET_SEED", output.getvalue())
        snapshot = types.SimpleNamespace(daemon_process=types.SimpleNamespace(option=lambda name: name == "--claude-bin"),
                                         python="python", root=Path("."), cli_environment=lambda: {})
        for payload, expected in ((output.getvalue(), code),
                                  ('{"reason":"SECRET_SEED"}', "fail")):
            with patch("pentacle.discovery.run", return_value=types.SimpleNamespace(returncode=1, stdout=payload)):
                fact = probe(snapshot)
            self.assertEqual(fact, expected)
            facts = {key: "ok" for key, *_ in CHECKS}
            check = evaluate({**facts, "live.reply": fact}, live=True)[-1]
            if expected == "fail":
                self.assertEqual(check["finding"], "The functional reply or session cleanup failed.")
                self.assertEqual(check["fix"], "Check provider authentication and run pentacle doctor --live again.")

    def test_reply_cleanup_uses_connection_bound_operator_transport(self):
        self.run_probe({"profiles": {
            "agent_orch": {"claude": ["ordinary-model", "high"]},
            "test_prompt": {"claude": ["test-model", "low"]}}}, True)

    def test_missing_or_disabled_test_profile_never_launches_ordinary_work(self):
        for profile in (None, [], ["test-model"], ["test-model", "high"], [None, "low"]):
            with self.subTest(profile=profile):
                self.run_probe({"profiles": {
                    "agent_orch": {"claude": ["ordinary-model", "high"]},
                    "test_prompt": {"claude": profile}}}, False)

    def run_probe(self, catalog_value, enabled):
        calls = []
        config = types.ModuleType("agent_orch.config")
        config.load_config = lambda: types.SimpleNamespace(host_id="example")
        client = types.ModuleType("agent_orch.wsclient")
        async def catalog(*args, **kwargs):
            return catalog_value
        async def spawn(configuration, payload, **kwargs):
            calls.append(("spawn", payload))
            return {"type": "spawn.ok", "stream_id": "example:probe"}
        async def inspect(*args, **kwargs):
            return {"recent_events": [{"kind": "ASSIST_TEXT", "text": "PENTACLE_DOCTOR_OK"}]}
        async def close(configuration, payload, **kwargs):
            calls.append(("close", payload, kwargs))
            return {"type": "close.ok"}
        client.spawn_catalog_get_once, client.spawn_once = catalog, spawn
        client.inspect_stream_once, client._operator_envelope_rpc = inspect, close
        modules = {"agent_orch": types.ModuleType("agent_orch"), "agent_orch.config": config, "agent_orch.wsclient": client}
        with patch.dict(sys.modules, modules), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(_main("claude"), (enabled, enabled))
        self.assertEqual(json.loads(output.getvalue()), {"replied": enabled, "closed": enabled})
        if not enabled:
            self.assertEqual(calls, [])
            return
        self.assertEqual(calls[0][1]["model"], "test-model")
        self.assertEqual(calls[0][1]["effort"], "low")
        self.assertEqual(calls[-1][1]["host"], "example")
        self.assertEqual(calls[-1][1]["session_name"], "probe")
        self.assertEqual(calls[-1][2]["caller"], None)
        self.assertEqual(calls[-1][2]["prefix"], "close")
        self.assertNotIn("token", calls[-1][1])
        self.assertNotIn("stream_token", calls[-1][1])


if __name__ == "__main__":
    unittest.main()
