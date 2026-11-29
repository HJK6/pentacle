"""Spawn control names no feature to tell it about a recorded fact (D5 reactions
P3); `main.attach_spawnctl_reactions` attaches the reactions."""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

from spawnctl import SpawnCtl

ROOT = Path(__file__).resolve().parents[1]

#: Per chat-core file, the reaction calls that moved to assembly.
MOVED = {
    "spawnctl.py": (r"refusal_eligible", r"pool_override_requested", r"signal_refusal",
                    r'arm_ingress\("spawn"', r"record_issuance\(", r"enqueue_outbound_notice\(",
                    r"notify\.notification\("),
}


def test_spawn_core_names_no_moved_reaction():
    found = [f"{name}:{number}: {line.strip()}"
             for name, patterns in MOVED.items()
             for number, line in enumerate((ROOT / name).read_text().splitlines(), 1)
             if any(re.search(pattern, line) for pattern in patterns)]
    assert found == []


class _Runtime:
    def __init__(self, eligible):
        self.eligible, self.calls = eligible, []

    def refusal_eligible(self, exc):
        self.calls.append("eligible")
        return self.eligible

    def arm_ingress(self, verb, target):
        self.calls.append(("arm", verb, target))

    def signal_refusal(self, exc, verb, target):
        self.calls.append(("signal", verb, target))


def _refuse(*, eligible=True, retained=None, role="worker", **msg):
    from main import attach_spawnctl_reactions

    async def run():
        reads = []

        async def spawn_record_for_key(host, key):
            reads.append(("record", key))
            return retained

        async def resolve_spec_binding(*_args):
            reads.append("binding")
            return None

        ctl = SpawnCtl(store=None, sessions=None, tmux=SimpleNamespace())
        ctl.store = SimpleNamespace(spawn_record_for_key=spawn_record_for_key)
        ctl._resolve_spec_binding = resolve_spec_binding
        ctl.account_runtime = runtime = _Runtime(eligible)
        attach_spawnctl_reactions(ctl)
        await ctl.hooks.on_spawn_refused(RuntimeError("account_unavailable"),
                                         {"request_id": "spawn-1", **msg}, "fixture", "seat", role)
        return runtime.calls, reads

    return asyncio.run(run())


def test_fresh_spawn_refusal_arms_then_signals_once():
    assert _refuse() == (["eligible", ("arm", "spawn", "fixture:seat"), ("signal", "spawn", "fixture:seat")],
                         [("record", "spawn-1")])


def test_ineligible_or_replayed_refusal_reads_nothing_and_signals_nothing():
    assert _refuse(eligible=False) == (["eligible"], [])
    assert _refuse(_account_admitted_replay=True) == (["eligible"], [])
    assert _refuse(handoff=True) == (["eligible"], [])
    assert _refuse(retained={"key": "spawn-1"}) == (["eligible"], [("record", "spawn-1")])


def test_provisioning_form_lead_refusal_reads_its_binding_only_when_eligible():
    """A promptless, commandless lead is the provisioning form: its spec binding
    is resolved before the replay check, and only after eligibility passes."""
    assert _refuse(eligible=False, role="lead") == (["eligible"], [])
    assert _refuse(role="lead") == (
        ["eligible", ("arm", "spawn", "fixture:seat"), ("signal", "spawn", "fixture:seat")],
        ["binding", ("record", "spawn-1")])


def test_provision_only_and_qa_refusals_read_nothing_and_signal_nothing():
    assert _refuse(role="lead", provision_only=True) == (["eligible"], [])
    assert _refuse(role="qa") == (["eligible"], [])
