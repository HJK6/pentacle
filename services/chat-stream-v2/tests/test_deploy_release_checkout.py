from __future__ import annotations

from pathlib import Path


def test_deploy_plist_templates_have_no_stale_release_checkout_literal() -> None:
    repo = Path(__file__).resolve().parents[3]
    stale = b"/Users/example/deploy/pentacle"
    offenders = [
        path.relative_to(repo)
        for path in repo.glob("services/*/deploy/*.plist")
        if stale in path.read_bytes()
    ]

    assert offenders == []
