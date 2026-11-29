"""Runtime palette assets must travel together through selective inventories."""
import ast
from pathlib import Path

import pytest

ICONS, HUES = 'pentacle-chat-core/lane_icons.json', 'pentacle-chat-core/lane_hues.json'


def _checked_inventories(root):
    checked = []
    # Scan all tracked-source deployment/install/packaging inventories, including
    # future ones; ignore import loaders and prose references outside inventories.
    for path in root.rglob('*.py'):
        if any(part in {'.git', 'node_modules', '.venv', 'venv', '__pycache__'} for part in path.parts):
            continue
        if not any(word in str(path.relative_to(root)).lower() for word in ('deploy', 'install', 'packag', 'manifest')):
            continue
        text = path.read_text()
        if ICONS not in text and HUES not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
                continue
            children = [child.value for child in ast.iter_child_nodes(node) if isinstance(child, ast.Constant)]
            if ICONS in children or HUES in children:
                assert ICONS in children and HUES in children, str(path.relative_to(root))
                checked.append(str(path.relative_to(root)))
    return checked


def test_runtime_asset_inventories_keep_lane_palettes_together():
    _checked_inventories(Path(__file__).resolve().parents[3])


def test_scan_finds_a_paired_inventory_and_refuses_a_split_one(tmp_path):
    inventory = tmp_path / 'deploy' / 'fixture_inventory.py'
    inventory.parent.mkdir()
    inventory.write_text(f'FILES = ({ICONS!r}, {HUES!r}, "other.json")\n')
    assert _checked_inventories(tmp_path) == ['deploy/fixture_inventory.py']
    inventory.write_text(f'FILES = ({ICONS!r}, "other.json")\n')
    with pytest.raises(AssertionError, match='fixture_inventory'):
        _checked_inventories(tmp_path)
