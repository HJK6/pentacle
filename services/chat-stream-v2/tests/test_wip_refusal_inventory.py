"""Pin the single WIP route and its fail-closed alternative across the daemon."""
import ast
from collections import Counter

import pytest

import module_paths


ROOT = module_paths.ROOT
RELAY = ROOT / "spawnctl.py"
CAP = "wip_cap_exceeded"
GUARD = 'decision["error_code"] == "wip_cap_exceeded" and override and idempotency_key'


def inventory(replacements):
    # Include factory returns, prefixed messages, the dynamic relay, and the
    # lifecycle writer. A route moved to a second file must be reviewed.
    sites = Counter()
    for folder in (*module_paths.DIRECTORIES, "../_shared"):
        for path in (ROOT / folder).glob("*.py"):
            source = replacements.get(path) or path.read_text()
            if not any(s in source for s in (CAP, "check_lead_spawn", "record_wip_claim")):
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and (
                        node.value == CAP or node.value.startswith(CAP + ": ")):
                    sites[path.name, CAP] += 1
                if isinstance(node, (ast.Name, ast.Attribute)):
                    name = node.id if isinstance(node, ast.Name) else node.attr
                    if name in ("check_lead_spawn", "record_wip_claim"):
                        sites[path.name, name] += 1
    return sites


def check_relay(source):
    tree = ast.parse(source)
    guard = ast.dump(ast.parse(GUARD, mode="eval").body)
    branches = [n for n in ast.walk(tree) if isinstance(n, ast.If) and ast.dump(n.test) == guard]
    assert len(branches) == 1, "wrong WIP operand, comparison or authorization"
    branch, = branches
    assert len(branch.orelse) == 1 and isinstance(branch.orelse[0], ast.Raise)
    refusal = branch.orelse[0].exc
    assert isinstance(refusal, ast.Call) and ast.unparse(refusal.func) == "VerbError"
    assert ast.dump(refusal.args[0]) == ast.dump(branch.test.values[0].left)
    assert any(isinstance(n, ast.Attribute) and n.attr == "record_wip_claim"
               for stmt in branch.body for n in ast.walk(stmt))
    assert any(isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "commissioner_options['on_claim']"
               for n in branch.body)


def test_only_wip_cap_routes_to_a_claim():
    assert inventory({}) == {
        ("wip_cap.py", CAP): 2, ("spawnctl.py", CAP): 1,
        ("assistant_lane_rulings.py", CAP): 1, ("commissioner_capacity.py", CAP): 1,
        ("store_lifecycle_authority.py", CAP): 1,
        ("spawnctl.py", "check_lead_spawn"): 1, ("spawnctl.py", "record_wip_claim"): 1,
    }
    check_relay(RELAY.read_text())
    tree = ast.parse((ROOT.parent / "_shared/wip_cap.py").read_bytes())
    assert {k.value.value for k in ast.walk(tree) if isinstance(k, ast.keyword) and k.arg == "error_code"} == {
        CAP, "wip_spec_unreadable", "wip_policy_malformed", "wip_override_malformed"}


@pytest.mark.parametrize("mutation", [GUARD.replace("==", "!="), GUARD.replace("error_code", "message"),
                                      GUARD.replace("and override", "or override")])
def test_inverted_wrong_field_or_disjoined_guard_fails(mutation):
    source = RELAY.read_text()
    assert source.count(GUARD) == 1
    with pytest.raises(AssertionError, match="wrong WIP operand"):
        check_relay(source.replace(GUARD, mutation))


def test_an_extra_returned_refusal_changes_the_inventory():
    extra = '\ndef other():\n    return VerbError("wip_cap_exceeded", "outside")\n'
    assert inventory({RELAY: RELAY.read_text() + extra})[RELAY.name, CAP] == 2
