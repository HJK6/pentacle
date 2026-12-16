"""The feature check: writer callers, reaction tokens and chat-core imports against one pin.

Every pin may only shrink; see FEATURE-RULES.md. After a reviewed change,
`python tests/test_feature_rules.py --regenerate` rewrites the pin from the tree,
keeping each pinned label and the token patterns.
"""
import ast
import json
from pathlib import Path
import re
import sys

import pytest

import module_paths
from store_call_diag import CORE_MODULES

PIN = Path(__file__).parent / "fixtures" / "feature_rules.json"
DOC = "FEATURE-RULES.md"
LABELS = {"core", "feature_write", "feature_read_pending"}


def daemon_files():
    return {path.stem: path for name in module_paths.DIRECTORIES
            for path in sorted((module_paths.ROOT / name).glob("*.py"))}


def load_pin():
    return json.loads(PIN.read_text())


def import_targets(node):
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    elif node.level == 0 and node.module == "_shared":
        names = [f"_shared.{alias.name}" for alias in node.names]
    elif node.level == 0:
        names = [node.module]
    else:
        return []
    return [".".join(name.split(".")[:2]) if name.startswith("_shared.") else name.split(".")[0] for name in names]


class _Scan(ast.NodeVisitor):
    """Each function calling `.submit(` as `module:qualname`, the name the hourly line prints."""

    def __init__(self, module, where):
        self.module, self.where, self.scope, self.callers = module, where, [], {}

    def _enter(self, node, name, function):
        self.scope.append((name, function))
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node):
        self._enter(node, node.name, False)

    def visit_FunctionDef(self, node):
        self._enter(node, node.name, True)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        self._enter(node, "lambda", True)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "submit":
            parts = []
            for index, (name, function) in enumerate(self.scope):
                parts += [name, "locals"] if function and index < len(self.scope) - 1 else [name]
            self.callers.setdefault(f"{self.module}:{'.'.join(parts) or 'module'}", f"{self.where}:{node.lineno}")
        self.generic_visit(node)


def scan(files, patterns):
    """(writer callers, core imports, token hits per core file), each name to its first file:line."""
    callers, imports, tokens = {}, {}, {}
    for module, path in files.items():
        source = path.read_text()
        tree = ast.parse(source, str(path))
        visitor = _Scan(module, path.name)
        visitor.visit(tree)
        callers |= visitor.callers
        if module not in CORE_MODULES:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in import_targets(node):
                    if target not in CORE_MODULES and (target in files or target.startswith("_shared.")):
                        imports.setdefault(f"{module} -> {target}", f"{path.name}:{node.lineno}")
        rules = [re.compile(p["pattern"]) for p in patterns if path.name in p.get("files", [path.name])]
        tokens[path.name] = [(f"{path.name}:{number}", match.group(0)) for number, line in
                             enumerate(source.splitlines(), 1) if (match := next(filter(None, (r.search(line) for r in rules)), None))]
    return callers, imports, tokens


def new_entries(files, pin):
    """Failures for anything the pin does not already hold."""
    callers, imports, tokens = scan(files, pin["reaction_tokens"]["patterns"])
    residuals = pin["reaction_tokens"]["residuals"]
    failures = [f"{where} · {name} · new writer caller · {DOC}#reads"
                for name, where in callers.items() if name not in pin["writer_callers"]]
    failures += [f"{where} · {pair} · chat core may not import feature {pair.split(' -> ')[1]} · {DOC}#chat-core-and-features"
                 for pair, where in imports.items() if pair not in pin["core_imports"]]
    for file, hits in tokens.items():
        if len(hits) > residuals.get(file, 0):
            failures += [f"{where} · {token} · reaction token above residual {residuals.get(file, 0)} · "
                         f"{DOC}#chat-core-and-features" for where, token in hits]
    return failures


def regenerate(pin):
    callers, imports, tokens = scan(daemon_files(), pin["reaction_tokens"]["patterns"])
    labels = pin["writer_callers"]
    return {
        "writer_callers": {name: labels.get(name, "core" if name.partition(":")[0] in CORE_MODULES else "feature_write")
                           for name in sorted(callers)},
        "core_imports": sorted(imports),
        "reaction_tokens": {"patterns": pin["reaction_tokens"]["patterns"],
                            "residuals": {file: len(hits) for file, hits in sorted(tokens.items()) if hits}},
    }


def test_tree_matches_the_pin():
    pin = load_pin()
    assert new_entries(daemon_files(), pin) == []
    current = regenerate(pin)
    shrunk = [f"{name} · no longer in the tree: delete it from the pin · {DOC}#changing-the-pin"
              for section in ("writer_callers", "core_imports") for name in pin[section] if name not in current[section]]
    shrunk += [f"{file} · residual {count} now {current['reaction_tokens']['residuals'].get(file, 0)}: lower it · "
               f"{DOC}#changing-the-pin" for file, count in pin["reaction_tokens"]["residuals"].items()
               if current["reaction_tokens"]["residuals"].get(file, 0) < count]
    shrunk += [f"{name} · label {label} · {DOC}#changing-the-pin" for name, label in pin["writer_callers"].items()
               if label not in LABELS or label == "core" and name.partition(":")[0] not in CORE_MODULES]
    assert shrunk == []


def test_refused_publication_keeps_an_attempt_receipt(tmp_path):
    from test_thread_publish_tags import ASSISTANT, ROOT, note, require_tags, run

    async def exercise(harness):
        await require_tags(harness)
        await harness.route("input")
        request = note(harness, "publisher-attempt", ref="message:input")

        for _ in range(2):
            with pytest.raises(ValueError, match="^assistant_publish_tags_required:"):
                await harness.composite.publish(request, actor_stream_id=ROOT)

        def read_refusals(conn):
            return [tuple(row) for row in conn.execute(
                "SELECT request_id, stream_id, actor_stream_id, reason, dispatch_id "
                "FROM v2_thread_publication_refusals ORDER BY id"
            )]

        recorded = [("publisher-attempt", ASSISTANT, ROOT, "assistant_publish_tags_required", None)] * 2
        assert await harness.store.read_feature(read_refusals) == recorded
        assert await harness.publications("") == []

        with pytest.raises(ValueError, match="^assistant_publish_tags_invalid$"):
            await harness.composite.publish({**request, "tags": []}, actor_stream_id=ROOT)
        result = await harness.composite.publish({**request, "tags": ["none"], "none_reason": "No work target in fixture"}, actor_stream_id=ROOT)
        assert result["publication_key"] == "publisher-attempt"
        assert (await harness.composite.publish(request, actor_stream_id=ROOT))["duplicate"]
        assert await harness.store.read_feature(read_refusals) == recorded

    run(tmp_path, exercise)


def test_comms_guidelines_token_import_stays_at_the_target_fence():
    tree = ast.parse(daemon_files()["comms"].read_text())
    fence = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                 and node.name == "_validate_assistant_request_target")
    imports = sorted(node.lineno for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                     and node.module == "assistant_guidelines" and any(alias.name == "DELIVERY_TOKEN" for alias in node.names))
    [line] = imports
    assert fence.lineno < line <= fence.end_lineno


@pytest.mark.parametrize("module, source, section", [
    ("synthetic_feature", "async def tick(store):\n    await store.submit(lambda conn: None)\n", "#reads"),
    ("session_names", "def late():\n    import synthetic_feature\n", "#chat-core-and-features"),
    ("session_names", "def late():\n    refresh_after_broadcast()\n", "#chat-core-and-features"),
], ids=["writer-caller", "core-import", "reaction-token"])
def test_new_entry_fails_with_the_rule_pointer(tmp_path, module, source, section):
    feature = tmp_path / "synthetic_feature.py"
    feature.write_text("")
    files = daemon_files() | {"synthetic_feature": feature}
    path = tmp_path / f"{module}.py"
    text = files[module].read_text() if module != "synthetic_feature" else ""
    path.write_text(text + "\n" + source)
    files[module] = path
    line = len((text + "\n" + source).splitlines())
    [failure] = [f for f in new_entries(files, load_pin()) if f"{path.name}:{line} " in f]
    assert failure.endswith(f"{DOC}{section}")


if __name__ == "__main__" and sys.argv[1:] == ["--regenerate"]:
    PIN.write_text(json.dumps(regenerate(load_pin()), indent=1) + "\n")
