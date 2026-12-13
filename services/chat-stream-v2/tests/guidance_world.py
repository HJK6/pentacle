"""A synthetic memory repository and its private deployment config, for the guidance fleet check."""
import json

from test_guidance_selector import Repo, doc

SCOPES = ["AGENTS.md", "work/README.md", "agents/", "docs/agents/", "docs/config/", "docs/reference/"]
ENV = "PENTACLE_GUIDANCE_CHECK_CONFIG"


def guidance_world(tmp_path, monkeypatch, *, quiet=False, **fields):
    """A repo with a base commit and one rule change in scope (already read when quiet), and the config file the daemon would be given."""
    repo = Repo(tmp_path / "memory")
    base = repo.commit({"AGENTS.md": doc(("Rule A", "keep a"), ("Rule B", "keep b")), "docs/reference/x.md": "x\n"}, "base")
    repo.change = repo.commit({"AGENTS.md": doc(("Rule A", "changed a"), ("Rule B", "keep b"))},
                              "Fix rule A\n\nOperator instruction 5")
    packets = tmp_path / "packets"
    path = tmp_path / "guidance.json"
    path.write_text(json.dumps({"repo": str(repo.path), "packet_dir": str(packets), "scopes": SCOPES,
                                "initial_from": repo.change if quiet else base} | fields))
    monkeypatch.setenv(ENV, str(path))
    repo.base, repo.packets, repo.config = base, packets, path
    return repo


async def guidance_tables(h):
    """The retro/guidance feature as the daemon boots it: tables created through its writer."""
    from types import SimpleNamespace

    from retro_guidance_rpc import RetroGuidance

    feature = RetroGuidance(SimpleNamespace(store=h.store))
    await feature.initialize()
    return feature
