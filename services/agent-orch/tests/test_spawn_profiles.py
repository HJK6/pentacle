import json

import pytest

from _shared import spawn_profiles
from _shared.spawn_profiles import SpawnProfileError, catalog, resolve_handoff, resolve_spawn, validate_v2


def test_sonnet5_and_opus_generations_are_spawnable_across_all_efforts() -> None:
    for alias, canonical in (
        ("sonnet", "claude-sonnet-5-6"), ("sonnet-5.6", "claude-sonnet-5-6"),
        ("claude-sonnet-5-6", "claude-sonnet-5-6"), ("sonnet-5.5", "claude-sonnet-5-5"),
        ("claude-sonnet-5-5", "claude-sonnet-5-5"), ("claude-sonnet-5", "claude-sonnet-5"),
        ("opus-5", "claude-opus-5-6"), ("opus-5.6", "claude-opus-5-6"),
        ("claude-opus-5-6", "claude-opus-5-6"), ("opus-5.5", "claude-opus-5-5"),
        ("claude-opus-5-5", "claude-opus-5-5"), ("claude-opus-5", "claude-opus-5"),
        ("opus", "claude-opus-5-6"), ("claude-opus-4-8", "claude-opus-4-8"),
    ):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            resolved = resolve_spawn(provider="claude", model=alias, effort=effort)
            assert (resolved["model"], resolved["effort"]) == (canonical, effort)
            # daemon-side re-validation accepts the same canonical tuple
            revalidated = validate_v2(
                provider="claude", spawn_profile="agent_orch", schema="SpawnRequestV2",
                model=canonical, effort=effort, catalog_version="spawn-catalog-v2",
                resolution_source="explicit_override",
            )
            assert revalidated["model"] == canonical
    # bare "opus" and no-model both select the Claude default
    for model in ("opus", None):
        resolved = resolve_spawn(provider="claude", model=model)
        assert (resolved["model"], resolved["effort"]) == ("claude-opus-5-6", "high")


@pytest.mark.parametrize(
    ("alias", "canonical"),
    [
        pytest.param("sonnet", "claude-sonnet-5-6", id="sonnet"),
        pytest.param("opus-5", "claude-opus-5-6", id="opus-5"),
        pytest.param("sonnet-5.5", "claude-sonnet-5-5", id="sonnet-5.5"),
        pytest.param("opus-5.5", "claude-opus-5-5", id="opus-5.5"),
        pytest.param("claude-sonnet-5-5", "claude-sonnet-5-5", id="claude-sonnet-5-5"),
        pytest.param("claude-opus-5-5", "claude-opus-5-5", id="claude-opus-5-5"),
    ],
)
def test_shipped_model_alias_resolves(alias: str, canonical: str) -> None:
    assert resolve_spawn(provider="claude", model=alias)["model"] == canonical


def test_shipped_catalog_lists_claude_56() -> None:
    expected = {"claude-opus-5-6", "claude-sonnet-5-6"}
    result = catalog()
    assert expected <= result["models"]["claude"].keys()
    assert expected <= result["available_models"]["claude"].keys()


def test_validate_v2_accepts_alias_and_returns_canonical() -> None:
    resolved = validate_v2(
        provider="claude",
        spawn_profile="agent_orch",
        schema="SpawnRequestV2",
        model="claude-fable-5",
        effort="high",
        catalog_version="spawn-catalog-v2",
        resolution_source="explicit_override",
    )
    assert resolved["model"] == "claude-fable-5-2"
    try:
        validate_v2(
            provider="claude",
            spawn_profile="agent_orch",
            schema="SpawnRequestV2",
            model="claude-fable-6",
            effort="high",
            catalog_version="spawn-catalog-v2",
            resolution_source="explicit_override",
        )
    except SpawnProfileError as exc:
        assert exc.code == "spawn_model_unsupported"
    else:
        raise AssertionError("unknown model was accepted")


def test_luna_is_spawnable_across_all_supported_efforts() -> None:
    for alias in ("luna", "gpt-6-luna"):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            resolved = resolve_spawn(provider="codex", model=alias, effort=effort)
            assert (resolved["model"], resolved["effort"]) == ("gpt-6-luna", effort)
            revalidated = validate_v2(
                provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
                model="gpt-6-luna", effort=effort, catalog_version="spawn-catalog-v2",
                resolution_source="explicit_override",
            )
            assert revalidated["model"] == "gpt-6-luna"


def test_sol61_catalog_aliases_and_explicit_sol60_policy() -> None:
    assert spawn_profiles.CATALOG_VERSION == "spawn-catalog-v2"
    assert spawn_profiles.models()["codex"]["gpt-6.1-sol"] == {
        "spawnable": False,
        "aliases": ("gpt-6.1-sol", "sol-6.1"),
        "efforts": ("low", "medium", "high", "xhigh", "max"),
    }
    for alias in ("gpt-6.1-sol", "sol-6.1"):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            request = resolve_spawn(provider="codex", model=alias, effort=effort)
            assert (request["model"], request["effort"]) == ("gpt-6.1-sol", effort)
            validated = validate_v2(
                provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
                model="gpt-6.1-sol", effort=effort, catalog_version="spawn-catalog-v2",
                resolution_source="explicit_override",
            )
            assert validated["model"] == "gpt-6.1-sol"
    assert resolve_spawn(provider="codex", model="sol")["model"] == "gpt-6.2-sol"
    assert spawn_profiles.models()["codex"]["gpt-6-sol"]["aliases"] == ("gpt-6-sol",)
    assert resolve_spawn(provider="codex", model="gpt-6-sol")["model"] == "gpt-6-sol"
    assert spawn_profiles.INTENTIONALLY_UNSPAWNABLE["codex"] == frozenset({"gpt-5.4", "gpt-5.5"})


def test_all_codex_models_are_spawnable_at_max_effort() -> None:
    for model in spawn_profiles.MODELS["codex"]:
        resolved = resolve_spawn(provider="codex", model=model, effort="max")
        assert (resolved["model"], resolved["effort"]) == (model, "max")
        revalidated = validate_v2(
            provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
            model=model, effort="max", catalog_version="spawn-catalog-v2",
            resolution_source="explicit_override",
        )
        assert (revalidated["model"], revalidated["effort"]) == (model, "max")


def test_astra_is_cataloged_with_effort_ladder_and_policy_defaults() -> None:
    astra = spawn_profiles.models()["codex"]["gpt-6-astra"]
    assert astra == {
        "spawnable": False,
        "aliases": ("gpt-6-astra", "astra-6"),
        "efforts": ("low", "medium", "high", "xhigh", "max"),
    }
    for profile in ("agent_orch", "desktop_manual"):
        request = resolve_spawn(provider="codex", spawn_profile=profile)
        assert (request["model"], request["effort"]) == ("gpt-6-luna", "max")


def test_astra_alias_resolves_to_canonical_model() -> None:
    request = resolve_spawn(provider="codex", model="astra", effort="high")
    assert request["model"] == "gpt-6.3-astra"
    assert request["effort"] == "high"


def test_bogus_claude_model_still_rejected() -> None:
    try:
        resolve_spawn(provider="claude", model="claude-opus-6")
    except SpawnProfileError as exc:
        assert exc.code == "spawn_model_unsupported"
    else:
        raise AssertionError("bogus model was accepted")


def test_profiles_derive_same_provider_default_and_legacy_fallback() -> None:
    for profile in ("agent_orch", "desktop_manual"):
        request = resolve_spawn(provider="codex", spawn_profile=profile)
        assert (request["model"], request["effort"], request["resolution_source"]) == (
            "gpt-6-luna", "max", "profile_default",
        )
    legacy = resolve_spawn(provider="codex", legacy=True)
    assert (legacy["model"], legacy["effort"], legacy["resolution_source"]) == (
        "gpt-6-luna", "max", "legacy_server_fallback",
    )
    for profile in ("agent_orch", "desktop_manual"):
        request = resolve_spawn(provider="claude", spawn_profile=profile)
        assert (request["model"], request["effort"]) == ("claude-opus-5-6", "high")


def test_codex_partial_explicit_overrides_are_pinned_for_both_profiles() -> None:
    cases = (
        (None, None, "gpt-6-luna", "max", "profile_default"),
        ("sol", None, "gpt-6.2-sol", "max", "explicit_override"),
        (None, "high", "gpt-6-luna", "high", "explicit_override"),
        ("sol", "high", "gpt-6.2-sol", "high", "explicit_override"),
    )
    for profile in ("agent_orch", "desktop_manual"):
        for model, effort, expected_model, expected_effort, source in cases:
            request = resolve_spawn(
                provider="codex", spawn_profile=profile, model=model, effort=effort,
            )
            assert (request["model"], request["effort"], request["resolution_source"]) == (
                expected_model, expected_effort, source,
            )


def test_local_spawn_defaults_overlay_supplies_host_overrides(monkeypatch, tmp_path) -> None:
    """Deployment-owned per-host limits come from spawn_defaults.local.json beside the shipped file."""
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    config["host_overrides"] = {}
    config_path = tmp_path / "spawn_defaults.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "spawn_defaults.local.json").write_text(
        json.dumps({"schema_version": 1, "host_overrides": {"hostc": {"max_concurrent_boots": 5}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", config_path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        assert spawn_profiles.boot_limits("hostc")[0] == 5
        assert spawn_profiles.boot_limits("hosta")[0] == config["max_concurrent_boots"]
        assert catalog()["spawn_defaults"]["host_overrides"] == {"hostc": {"max_concurrent_boots": 5}}
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_host_override_and_policy_readback_share_one_config(monkeypatch, tmp_path) -> None:
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    config["host_overrides"] = {"hostc": {"codex": {"model": "gpt-5.6-terra"}}}
    config_path = tmp_path / "spawn_defaults.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", config_path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        assert (resolve_spawn(provider="codex", host="hostc")["model"], resolve_spawn(provider="codex", host="hostc")["effort"]) == ("gpt-5.6-terra", "max")
        assert resolve_spawn(provider="codex", host="hosta")["model"] == "gpt-6-luna"
        assert validate_v2(
            provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
            model="gpt-5.6-terra", effort="max", catalog_version="spawn-catalog-v2",
            resolution_source="profile_default", host="hostc",
        )["model"] == "gpt-5.6-terra"
        try:
            validate_v2(
                provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
                model="gpt-5.6-sol", effort="max", catalog_version="spawn-catalog-v2",
                resolution_source="profile_default", host="hostc",
            )
        except SpawnProfileError as exc:
            assert exc.code == "spawn_request_invalid"
        else:
            raise AssertionError("daemon accepted an unconfigured host default")
        assert catalog()["spawn_defaults"]["host_overrides"]["hostc"]["codex"]["model"] == "gpt-5.6-terra"
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_explicit_claude_and_codex_efforts_are_canonical() -> None:
    assert resolve_spawn(provider="claude", model="opus", effort="max")["resolution_source"] == "explicit_override"
    assert resolve_spawn(provider="codex", model="sol", effort="xhigh")["model"] == "gpt-6.2-sol"
    terra = resolve_spawn(provider="codex", model="terra", effort="high")
    assert (terra["model"], terra["effort"], terra["resolution_source"]) == (
        "gpt-6.1-terra", "high", "explicit_override",
    )


def test_unknown_tuple_is_rejected_without_fallback() -> None:
    try:
        resolve_spawn(provider="codex", model="gpt-5.6-terra", effort="banana")
    except SpawnProfileError as exc:
        assert exc.code == "spawn_effort_unsupported"
    else:
        raise AssertionError("unsupported effort was accepted")


def test_v2_rejects_forged_default_source_and_unknown_schema() -> None:
    for values, code in (
        ({"schema": "SpawnRequestV2", "model": "gpt-5.6-terra", "effort": "high", "catalog_version": "spawn-catalog-v2", "resolution_source": "profile_default"}, "spawn_request_invalid"),
        ({"schema": "SpawnRequestV3", "model": "gpt-5.6-sol", "effort": "high", "catalog_version": "spawn-catalog-v2", "resolution_source": "profile_default"}, "spawn_schema_unsupported"),
        ({"schema": "SpawnRequestV2", "model": "gpt-5.6-sol", "effort": "high", "catalog_version": "spawn-catalog-v1", "resolution_source": "profile_default"}, "spawn_catalog_version_conflict"),
    ):
        try:
            validate_v2(provider="codex", spawn_profile="agent_orch", **values)
        except SpawnProfileError as exc:
            assert exc.code == code
        else:
            raise AssertionError("forged V2 request was accepted")


def test_handoff_inherits_source_effective_tuple_not_host_defaults(monkeypatch, tmp_path) -> None:
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    config["host_overrides"] = {"hostc": {"codex": {"model": "gpt-5.6-sol", "effort": "high"}}}
    config_path = tmp_path / "spawn_defaults.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", config_path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        resolution = resolve_handoff(
            source_provider="codex",
            source_model="gpt-5.6-terra",
            source_effort="low",
            source_role="qa",
            host="hostc",
        )
        assert resolution.spawn["model"] == "gpt-5.6-terra"
        assert resolution.spawn["effort"] == "low"
        assert resolution.source["role"] == "qa"
        assert resolution.spawn["role"] == "qa"
        assert resolution.spawn["resolution_source"] == "handoff_inherited"
        assert resolution.changed_fields == ()
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_fable_5_2_is_the_fable_default_and_5_1_stays_by_full_id() -> None:
    claude = spawn_profiles.MODELS["claude"]
    assert claude["claude-fable-5-2"] == {
        "aliases": ("fable", "claude-fable-5-2", "claude-fable-5"),
        "efforts": ("low", "medium", "high", "xhigh", "max"),
    }
    assert claude["claude-fable-5-1"]["aliases"] == ("claude-fable-5-1",)
    for alias, canonical in (
        ("fable", "claude-fable-5-2"), ("claude-fable-5", "claude-fable-5-2"),
        ("claude-fable-5-2", "claude-fable-5-2"), ("claude-fable-5-1", "claude-fable-5-1"),
    ):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            resolved = resolve_spawn(provider="claude", model=alias, effort=effort)
            assert (resolved["model"], resolved["effort"]) == (canonical, effort)
            revalidated = validate_v2(
                provider="claude", spawn_profile="agent_orch", schema="SpawnRequestV2",
                model=canonical, effort=effort, catalog_version="spawn-catalog-v2",
                resolution_source="explicit_override",
            )
            assert revalidated["model"] == canonical
    # the Claude profile default and the intentionally-unspawnable set are untouched
    assert resolve_spawn(provider="claude")["model"] == "claude-opus-5-6"
    assert "claude-fable-5" in spawn_profiles.INTENTIONALLY_UNSPAWNABLE["claude"]
    assert "claude-fable-5-2" not in spawn_profiles.INTENTIONALLY_UNSPAWNABLE["claude"]


def test_handoff_from_fable_5_2_source_inherits_5_2() -> None:
    resolution = resolve_handoff(
        source_provider="claude", source_model="claude-fable-5-2", source_effort="high",
        provider="claude", model="fable", effort="high",
    )
    assert resolution.changed is False
    assert resolution.source["model"] == "claude-fable-5-2"
    assert resolution.spawn["model"] == "claude-fable-5-2"


def test_handoff_canonicalizes_alias_and_identifies_exact_changes() -> None:
    same = resolve_handoff(
        source_provider="claude",
        source_model="claude-fable-5",
        source_effort="xhigh",
        provider="claude",
        model="fable",
        effort="xhigh",
    )
    assert same.changed is False
    changed = resolve_handoff(
        source_provider="codex",
        source_model="gpt-5.6-sol",
        source_effort="high",
        effort="xhigh",
    )
    assert changed.changed_fields == ("effort",)
    assert changed.spawn["resolution_source"] == "handoff_warn_and_proceed"


def test_handoff_role_only_change_warns_and_proceeds() -> None:
    resolution = resolve_handoff(
        source_provider="codex",
        source_model="gpt-5.6-sol",
        source_effort="high",
        source_role="qa",
        role="nexus",
    )
    assert resolution.changed_fields == ("role",)
    assert resolution.source["role"] == "qa"
    assert resolution.spawn["role"] == "nexus"
    assert resolution.spawn["resolution_source"] == "handoff_warn_and_proceed"


def test_handoff_missing_effective_value_is_rejected() -> None:
    try:
        resolve_handoff(
            source_provider="codex",
            source_model=None,
            source_effort="high",
        )
    except SpawnProfileError as exc:
        assert exc.code == "handoff_effective_tuple_missing"
    else:
        raise AssertionError("missing source effective model was accepted")


def test_handoff_policy_unknown_or_missing_value_is_rejected(monkeypatch, tmp_path) -> None:
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    del config["profiles"]["agent_orch"]["handoff"]["confirmation_flag"]
    config["profiles"]["agent_orch"]["handoff"]["unknown"] = True
    config_path = tmp_path / "spawn_defaults.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", config_path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        try:
            resolve_handoff(
                source_provider="codex",
                source_model="gpt-5.6-sol",
                source_effort="high",
            )
        except SpawnProfileError as exc:
            assert exc.code == "spawn_config_invalid"
        else:
            raise AssertionError("invalid handoff policy was accepted")
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_v2_accepts_handoff_resolution_sources() -> None:
    for source in ("handoff_inherited", "handoff_warn_and_proceed"):
        resolved = validate_v2(
            provider="codex",
            spawn_profile="agent_orch",
            schema="SpawnRequestV2",
            model="gpt-5.6-sol",
            effort="high",
            catalog_version="spawn-catalog-v2",
            resolution_source=source,
        )
        assert resolved["resolution_source"] == source


def test_supported_handoff_source_is_preserved() -> None:
    """Regression guard for handoffs between supported provider profiles."""
    assert "claude-fable-5-1" in spawn_profiles.MODELS.get("claude", {})
    resolution = resolve_handoff(
        source_provider="claude", source_model="claude-fable-5-1", source_effort="high",
        provider="claude", model="claude-opus-5", effort="high",
    )
    assert resolution.source["model"] == "claude-fable-5-1"
    assert resolution.spawn["model"] == "claude-opus-5"
    assert resolution.spawn["resolution_source"] == "handoff_warn_and_proceed"


def test_terra61_catalog_aliases_and_retained_56_terra() -> None:
    # Operator request 2026-10-26: gpt-6.1-terra is spawnable at the efforts the
    # catalog offers every Codex model; the bare "terra" alias follows the newest
    # Terra (the "sol" precedent) while gpt-5.6-terra stays launchable by full id.
    assert catalog()["models"]["codex"]["gpt-6.1-terra"] == {
        "aliases": ("gpt-6.1-terra", "terra-6.1", "terra"),
        "efforts": ("low", "medium", "high", "xhigh", "max"),
    }
    for alias in ("gpt-6.1-terra", "terra-6.1", "terra"):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            request = resolve_spawn(provider="codex", model=alias, effort=effort)
            assert (request["model"], request["effort"]) == ("gpt-6.1-terra", effort)
            assert validate_v2(
                provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
                model="gpt-6.1-terra", effort=effort, catalog_version="spawn-catalog-v2",
                resolution_source="explicit_override",
            )["model"] == "gpt-6.1-terra"
    for bad in ("ultra", "banana"):
        for attempt in (
            lambda: resolve_spawn(provider="codex", model="gpt-6.1-terra", effort=bad),
            lambda: validate_v2(provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
                                model="gpt-6.1-terra", effort=bad, catalog_version="spawn-catalog-v2",
                                resolution_source="explicit_override"),
        ):
            try:
                attempt()
            except SpawnProfileError as exc:
                assert exc.code == "spawn_effort_unsupported"
            else:
                raise AssertionError(f"unsupported effort {bad} was accepted")
    assert catalog()["models"]["codex"]["gpt-5.6-terra"]["aliases"] == ("gpt-5.6-terra",)
    assert resolve_spawn(provider="codex", model="gpt-5.6-terra")["model"] == "gpt-5.6-terra"
    # No 6.1 Luna exists for our accounts (FD probe: model_not_found), so 6 Luna stays.
    assert "gpt-6.1-luna" not in spawn_profiles.MODELS["codex"]
    assert resolve_spawn(provider="codex", model="luna")["model"] == "gpt-6-luna"


def test_gpt6_aliases_and_retained_56_models_across_efforts() -> None:
    aliases = {
        "sol": "gpt-6.2-sol", "luna": "gpt-6-luna",
        "gpt-6-sol": "gpt-6-sol", "gpt-6-luna": "gpt-6-luna",
        "gpt-5.6-sol": "gpt-5.6-sol", "gpt-5.6-luna": "gpt-5.6-luna",
        "gpt-5.6-terra": "gpt-5.6-terra", "terra": "gpt-6.1-terra",
    }
    for alias, model in aliases.items():
        for effort in ("low", "medium", "high", "xhigh", "max"):
            assert resolve_spawn(provider="codex", model=alias, effort=effort)["model"] == model
            assert validate_v2(provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
                               model=model, effort=effort, catalog_version="spawn-catalog-v2",
                               resolution_source="explicit_override")["model"] == model
    assert spawn_profiles.INTENTIONALLY_UNSPAWNABLE["codex"] == frozenset({"gpt-5.4", "gpt-5.5"})


def test_codex_missing_policy_has_no_fallback(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", tmp_path / "absent.json")
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        with pytest.raises(SpawnProfileError) as exc:
            resolve_spawn(provider="codex")
        assert exc.value.code == "spawn_config_invalid"
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_opus5_handoff_preserves_full_id_after_alias_moves() -> None:
    inherited = resolve_handoff(
        source_provider="claude", source_model="claude-opus-5",
        source_effort="high", source_role="worker",
    )
    assert inherited.spawn["model"] == "claude-opus-5"
    assert inherited.changed_fields == ()
    overridden = resolve_handoff(
        source_provider="claude", source_model="claude-opus-5",
        source_effort="high", source_role="worker", model="opus-5",
    )
    assert overridden.spawn["model"] == "claude-opus-5-6"
    assert "model" in overridden.changed_fields
    assert "claude-opus-5" not in spawn_profiles.INTENTIONALLY_UNSPAWNABLE["claude"]
    for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
        inherited = resolve_handoff(source_provider="claude", source_model=model,
                                    source_effort="high", source_role="worker")
        assert inherited.spawn["model"] == model
        assert inherited.changed_fields == ()


def test_available_models_defaults_to_the_full_public_catalog() -> None:
    # The shipped public default narrows nothing: the interactive picker is
    # offered the full MODELS catalog. Account-specific narrowing is opt-in
    # installation config, not a shipped constant.
    result = catalog()
    available = result["available_models"]
    assert available == result["models"]
    assert set(available["claude"]) == set(spawn_profiles.MODELS["claude"])
    assert set(available["codex"]) == {m for m, entry in spawn_profiles.MODELS["codex"].items() if entry.get("spawnable") is not False}


def test_available_models_installation_config_narrows_the_picker_only(monkeypatch, tmp_path) -> None:
    # An installation whose accounts expose a subset sets `available_models`;
    # the picker narrows, but the full MODELS map stays accepted for aliases,
    # explicit launches and handoffs.
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    config["available_models"] = {
        "claude": ["claude-opus-4-8"],
        "codex": ["gpt-5.6-terra", "gpt-5.6-sol", "gpt-5.6-luna"],
    }
    config_path = tmp_path / "spawn_defaults.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", config_path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        available = catalog()["available_models"]
        assert tuple(available["claude"]) == ("claude-opus-4-8",)
        assert tuple(available["codex"]) == ("gpt-5.6-terra", "gpt-5.6-sol", "gpt-5.6-luna")
        assert "claude-fable-5-1" not in available["claude"]
        assert "gpt-6-luna" not in available["codex"]
        # Narrowing is picker-only: a model absent from available_models still
        # resolves (compatibility / explicit / handoff launches).
        assert resolve_spawn(provider="codex", model="gpt-6-luna", effort="max")["model"] == "gpt-6-luna"
        assert resolve_spawn(provider="claude", model="fable", effort="high")["model"] == "claude-fable-5-2"
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_available_models_preserves_config_list_order(monkeypatch, tmp_path) -> None:
    # Operator requirement (dispatch 7c2717e4): the config list order drives the
    # picker display order for every provider. The daemon must emit
    # available_models in the config's list order, NOT the MODELS declaration
    # order. The fleet order below differs from MODELS on purpose:
    # The requested order differs from declaration order on purpose.
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    config["available_models"] = {
        "codex": ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.2-astra"],
        "claude": ["claude-opus-4-8", "claude-opus-5-5", "claude-fable-5-1"],
    }
    config_path = tmp_path / "spawn_defaults.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", config_path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        available = catalog()["available_models"]
        # list() captures insertion/key order, which is what the web picker
        # (Object.keys) and the mobile picker (Object.entries) render in.
        assert list(available["codex"]) == ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.2-astra"]
        assert list(available["claude"]) == ["claude-opus-4-8", "claude-opus-5-5", "claude-fable-5-1"]
        # Discriminating guard: this is the config order, not the MODELS order.
        assert list(available["codex"]) != [m for m in spawn_profiles.MODELS["codex"] if m in available["codex"]]
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_available_models_fleet_list_with_terra61_keeps_6_luna(monkeypatch, tmp_path) -> None:
    # The deployment-local available_models list is the 6.0-vs-6.1 rule: a 6.1
    # model is listed (and its 6.0 twin dropped) only once it is launchable.
    fleet = ["gpt-6-luna", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.2-astra"]
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    config["available_models"] = {"codex": fleet}
    config_path = tmp_path / "spawn_defaults.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", config_path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        available = catalog()["available_models"]
        assert list(available["codex"]) == fleet
        assert available["codex"]["gpt-6.1-terra"]["efforts"] == ("low", "medium", "high", "xhigh", "max")
        assert "gpt-6-sol" not in available["codex"]
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


def test_available_models_config_rejects_unknown_model(monkeypatch, tmp_path) -> None:
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    config["available_models"] = {"codex": ["gpt-9-nope"]}
    config_path = tmp_path / "spawn_defaults.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", config_path)
    spawn_profiles.load_spawn_config.cache_clear()
    try:
        try:
            catalog()
        except SpawnProfileError as exc:
            assert exc.code == "spawn_config_invalid"
        else:
            raise AssertionError("invalid available_models was accepted")
    finally:
        spawn_profiles.load_spawn_config.cache_clear()


@pytest.fixture
def installation_config(monkeypatch, tmp_path):
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "spawn_defaults.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", path)
    spawn_profiles.load_spawn_config.cache_clear()

    def configure(available, *, providers=None):
        if providers is not None:
            config["providers"] = {p: config["providers"][p] for p in providers}
            path.write_text(json.dumps(config), encoding="utf-8")
        path.with_name("spawn_defaults.local.json").write_text(
            json.dumps({"schema_version": 1, "available_models": available}), encoding="utf-8"
        )
        spawn_profiles.load_spawn_config.cache_clear()
        return catalog()

    yield configure
    spawn_profiles.load_spawn_config.cache_clear()


@pytest.mark.parametrize("hidden", ["codex", "gemini"])
def test_local_empty_list_hides_provider_only_from_advertised_models(installation_config, hidden):
    result = installation_config({hidden: []})
    assert set(result["available_models"]) == set(spawn_profiles.MODELS) - {hidden}
    assert result["models"] == {p: {m: e for m, e in rows.items() if e.get("spawnable") is not False} for p, rows in spawn_profiles.MODELS.items()}
    assert hidden in result["profiles"]["desktop_manual"]
    assert hidden in result["spawn_defaults"]["providers"]
    for provider, models in result["available_models"].items():
        assert models == result["models"][provider]  # missing key means all active models
    model, definition = next(iter(spawn_profiles.MODELS[hidden].items()))
    effort = definition["efforts"][0]
    assert resolve_spawn(provider=hidden, model=model, effort=effort)["model"] == model
    assert validate_v2(
        provider=hidden, spawn_profile="desktop_manual", schema="SpawnRequestV2",
        model=model, effort=effort, catalog_version=result["catalog_version"],
        resolution_source="explicit_override",
    )["model"] == model
    assert resolve_handoff(
        source_provider=hidden, source_model=model, source_effort=effort, source_role="worker",
    ).spawn["model"] == model
    if hidden == "codex":
        assert resolve_spawn(provider=hidden, model="sol", effort="high")["model"] == "gpt-6.2-sol"


def test_only_gemini_can_be_advertised(installation_config):
    result = installation_config({"claude": [], "codex": [], "cursor": []})
    assert result["available_models"] == {"gemini": spawn_profiles.MODELS["gemini"]}


@pytest.mark.parametrize("providers", [("claude", "codex", "gemini"), ("claude", "codex")])
def test_all_configured_providers_hidden_is_rejected(installation_config, providers):
    with pytest.raises(SpawnProfileError, match="at least one provider") as exc:
        installation_config({p: [] for p in providers}, providers=providers)
    assert exc.value.code == "spawn_config_invalid"


@pytest.mark.parametrize("available", [
    {"unknown": []}, {"codex": ["unknown"]}, {"codex": None}, {"codex": "gpt-6.1-sol"},
    {"codex": {}}, {"codex": [[]]}, [], "invalid",
])
def test_invalid_local_availability_is_rejected(installation_config, available):
    with pytest.raises(SpawnProfileError) as exc:
        installation_config(available)
    assert exc.value.code == "spawn_config_invalid"


@pytest.mark.parametrize("available", [None, {}])
def test_null_or_empty_policy_keeps_full_catalog(installation_config, available):
    result = installation_config(available)
    assert result["available_models"] == result["models"]


@pytest.fixture
def test_policy_file(tmp_path, monkeypatch):
    raw = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text())
    path = tmp_path / "spawn_defaults.json"
    path.write_text(json.dumps(raw))
    monkeypatch.setattr(spawn_profiles, "SPAWN_DEFAULTS_PATH", path)
    spawn_profiles.load_spawn_config.cache_clear()
    yield path, raw
    spawn_profiles.load_spawn_config.cache_clear()


def test_test_profile_refreshes_without_changing_cached_work_defaults(test_policy_file):
    path, raw = test_policy_file
    ordinary = resolve_spawn(provider="codex")
    first = spawn_profiles.resolve_test_profile()
    assert spawn_profiles.test_prompt_tuple("codex", first) == ("gpt-6-luna", "low")
    raw["profiles"]["test_prompt"]["codex"] = {"model": "gpt-5.6-luna", "effort": "low"}
    path.write_text(json.dumps(raw))
    second = spawn_profiles.resolve_test_profile()
    assert spawn_profiles.test_prompt_tuple("codex", second) == ("gpt-5.6-luna", "low")
    assert first["profile_sha256"] != second["profile_sha256"]
    assert first["settings_sha256"] != second["settings_sha256"]
    assert catalog()["profiles"]["test_prompt"]["codex"] == ("gpt-5.6-luna", "low")
    assert resolve_spawn(provider="codex") == ordinary
    # Frozen runs retain their exact tuple after current settings change.
    assert spawn_profiles.test_prompt_tuple("codex", first) == ("gpt-6-luna", "low")


def test_test_profile_overlay_replaces_complete_pair_and_ignores_picker(test_policy_file):
    path, raw = test_policy_file
    local = path.with_name("spawn_defaults.local.json")
    local.write_text(json.dumps({"schema_version": 1, "available_models": {"claude": ["claude-opus-4-8"]},
        "profiles": {"test_prompt": {"claude": {"model": "claude-haiku-5-5", "effort": "low"}}}}))
    profile = spawn_profiles.resolve_test_profile()
    assert spawn_profiles.test_prompt_tuple("claude", profile) == ("claude-haiku-5-5", "low")
    assert "claude-haiku-5-5" not in catalog()["available_models"]["claude"]
    local.write_text(json.dumps({"schema_version": 1, "profiles": {"test_prompt": {"claude": {"effort": "low"}}}}))
    with pytest.raises(SpawnProfileError): spawn_profiles.resolve_test_profile()


@pytest.mark.parametrize("bad", [None, {}, {"codex": {"model": "gpt-6-luna"}},
    {"codex": {"model": "gpt-6-luna", "effort": "invalid"}}])
def test_test_profile_never_falls_back_to_work_defaults(test_policy_file, bad):
    path, raw = test_policy_file
    resolve_spawn(provider="codex")  # warm valid work policy before an invalid edit
    raw["profiles"]["test_prompt"] = bad
    path.write_text(json.dumps(raw))
    with pytest.raises(SpawnProfileError): spawn_profiles.resolve_test_profile()
    assert resolve_spawn(provider="codex")["effort"] == "max"


def test_test_profile_missing_file_and_disabled_provider_refuse(test_policy_file):
    path, _ = test_policy_file
    with pytest.raises(SpawnProfileError, match="disabled"):
        spawn_profiles.test_prompt_tuple("cursor")
    path.unlink()
    with pytest.raises(SpawnProfileError, match="missing"):
        spawn_profiles.resolve_test_profile()


def test_haiku_all_installed_efforts_validate_at_shared_boundary():
    for effort in ("low", "medium", "high", "xhigh", "max"):
        assert resolve_spawn(provider="claude", model="claude-haiku-5-5", effort=effort)["effort"] == effort


@pytest.mark.parametrize("case", ["missing", "partial", "unsupported"])
def test_catalog_preserves_work_profiles_when_test_policy_cannot_launch(test_policy_file, case):
    path, raw = test_policy_file
    resolve_spawn(provider="codex")  # last-good serves work; test consumers stay strict
    if case == "missing":
        raw["profiles"].pop("test_prompt")
    elif case == "partial":
        raw["profiles"]["test_prompt"] = {"codex": {"effort": "low"}}
    else:
        raw["profiles"]["test_prompt"]["codex"]["model"] = "unsupported-model"
    path.write_text(json.dumps(raw))
    result = catalog()
    assert "test_prompt" not in result["profiles"]
    assert "test_prompt_profile" not in result
    assert result["test_prompt_error"]["code"]
    assert result["profiles"]["desktop_manual"]["codex"] == ("gpt-6-luna", "max")
    assert result["spawn_defaults"]["profiles"]["agent_orch"] == raw["profiles"]["agent_orch"]
    assert resolve_spawn(provider="codex")["effort"] == "max"
    with pytest.raises(SpawnProfileError):
        spawn_profiles.test_prompt_tuple("codex")


@pytest.fixture
def reload_config(monkeypatch, tmp_path):
    import os
    config = json.loads(spawn_profiles.SPAWN_DEFAULTS_PATH.read_text())
    path = tmp_path / 'spawn_defaults.json'
    path.write_text(json.dumps(config))
    monkeypatch.setattr(spawn_profiles, 'SPAWN_DEFAULTS_PATH', path)
    spawn_profiles.load_spawn_config.cache_clear()
    def write(value, target=path):
        before = target.stat().st_mtime_ns if target.exists() else path.stat().st_mtime_ns
        target.write_text(value if isinstance(value, str) else json.dumps(value))
        os.utime(target, ns=(before + 1_000_000, before + 1_000_000))
    yield config, path, write
    spawn_profiles.load_spawn_config.cache_clear()


def test_sol_alias_points_at_6_2_and_astra_at_6_3():
    for alias in ('sol', 'sol-6.2', 'gpt-6.2-sol'):
        assert resolve_spawn(provider='codex', model=alias)['model'] == 'gpt-6.2-sol'
    for alias in ('astra', 'astra-6.3', 'gpt-6.3-astra'):
        assert resolve_spawn(provider='codex', model=alias)['model'] == 'gpt-6.3-astra'
    for alias in ('astra-6.2', 'gpt-6.2-astra'):
        assert resolve_spawn(provider='codex', model=alias)['model'] == 'gpt-6.2-astra'
    for alias, canonical in (('gpt-6.1-sol','gpt-6.1-sol'),('sol-6.1','gpt-6.1-sol'),('gpt-6-astra','gpt-6-astra'),('astra-6','gpt-6-astra')):
        assert resolve_spawn(provider='codex',model=alias)['model'] == canonical
    assert catalog()['models']['claude'] == spawn_profiles.models()['claude']
    assert 'gpt-6.1-sol' not in catalog()['models']['codex']
    assert isinstance(spawn_profiles.models()['codex']['gpt-6.2-sol']['aliases'], tuple)


def test_catalog_hot_reloads_on_file_change(reload_config):
    config, path, write = reload_config
    resolve_spawn(provider='codex')
    config['models']['codex']['test-model'] = dict(aliases=['test-model'],efforts=['low','max'])
    write(config)
    assert resolve_spawn(provider='codex',model='test-model')['model'] == 'test-model'
    assert 'test-model' in catalog()['models']['codex']


@pytest.mark.parametrize('case',['malformed','duplicate_alias','removed_default','unknown_provider'])
def test_invalid_reload_keeps_last_good(reload_config, caplog, case):
    import copy
    config, path, write = reload_config
    before = resolve_spawn(provider='codex',model='sol')
    bad = copy.deepcopy(config)
    if case=='duplicate_alias': bad['models']['codex']['gpt-6-luna']['aliases'].append('sol')
    elif case=='removed_default': del bad['models']['codex']['gpt-6-luna']
    elif case=='unknown_provider': bad['models']['unknown'] = bad['models']['codex']
    write('{' if case=='malformed' else bad)
    assert resolve_spawn(provider='codex',model='sol') == before
    assert resolve_spawn(provider='codex',model='sol') == before
    assert sum('spawn_config_reload_rejected' in r.message for r in caplog.records) == 1
    config['models']['codex']['test-repaired'] = dict(aliases=['test-repaired'],efforts=['max'])
    write(config)
    assert resolve_spawn(provider='codex',model='test-repaired')['model'] == 'test-repaired'


def test_local_models_replace_provider_catalog(reload_config):
    config,path,write = reload_config
    old = spawn_profiles.models()
    write(dict(schema_version=1, models={'codex':{'gpt-6.2-sol':dict(aliases=['gpt-6.2-sol','local-sol'],efforts=['low','max']), 'gpt-6-luna':dict(aliases=['gpt-6-luna'],efforts=['low','max'])}}),path.with_name('spawn_defaults.local.json'))
    current = spawn_profiles.models()
    assert {m for m, entry in current['codex'].items() if entry.get('spawnable') is not False} == {'gpt-6.2-sol', 'gpt-6-luna'}
    assert current['claude'] == old['claude']
    assert resolve_spawn(provider='codex',model='local-sol')['model'] == 'gpt-6.2-sol'
    with pytest.raises(SpawnProfileError): resolve_spawn(provider='codex',model='sol')


def test_missing_spawn_defaults_fails_closed(reload_config):
    _,path,_=reload_config
    path.unlink()
    with pytest.raises(SpawnProfileError) as exc: spawn_profiles.load_spawn_config()
    assert exc.value.code == 'spawn_config_invalid'


def test_local_catalog_removal_and_cache_clear(reload_config, caplog):
    config,path,write = reload_config
    baseline = spawn_profiles.models()
    local = path.with_name('spawn_defaults.local.json')
    write(dict(schema_version=1,intentionally_unspawnable={'codex':['extra-omission']}),local)
    assert spawn_profiles.INTENTIONALLY_UNSPAWNABLE['codex'] == frozenset({'extra-omission'})
    local.unlink()
    assert spawn_profiles.INTENTIONALLY_UNSPAWNABLE['codex'] == frozenset({'gpt-5.4','gpt-5.5'})
    write('{')
    assert spawn_profiles.models() == baseline
    spawn_profiles.load_spawn_config.cache_clear()
    with pytest.raises(SpawnProfileError):spawn_profiles.models()


def test_atomic_replacement_same_mtime_and_size_reloads(reload_config):
    import os
    config,path,write = reload_config
    resolve_spawn(provider='codex',model='sol')
    original = path.stat()
    replacement = path.with_name('replacement.json')
    # Both names have the same byte length: only inode changes in the signature.
    replacement.write_text(path.read_text().replace('sol-6.2','new-6.2'))
    os.utime(replacement,ns=(original.st_atime_ns,original.st_mtime_ns))
    replacement.replace(path)
    assert path.stat().st_size == original.st_size
    assert resolve_spawn(provider='codex',model='new-6.2')['model'] == 'gpt-6.2-sol'


@pytest.mark.parametrize('kind',['effort','canonical_alias','overlap','bad_model_type','bad_local_shape'])
def test_invalid_catalog_shapes_fail_closed(reload_config,kind):
    config,path,write = reload_config
    if kind=='effort':config['models']['codex']['gpt-6-luna']['efforts']=['ultra']
    elif kind=='canonical_alias':config['models']['codex']['gpt-6-luna']['aliases']=['luna']
    elif kind=='overlap':config['intentionally_unspawnable']['codex'].append('gpt-6-luna')
    elif kind=='bad_model_type':config['models']['codex']=[]
    else:write(dict(schema_version=1,models=[]),path.with_name('spawn_defaults.local.json'))
    write(config)
    with pytest.raises(SpawnProfileError) as exc:spawn_profiles.models()
    assert exc.value.code=='spawn_config_invalid'


def test_reload_lock_validates_bad_signature_once(reload_config,monkeypatch,caplog):
    from concurrent.futures import ThreadPoolExecutor
    _,path,write=reload_config
    good=spawn_profiles.models()
    calls=[]
    original=spawn_profiles._load_spawn_config
    def counted():
        calls.append(1)
        return original()
    monkeypatch.setattr(spawn_profiles,'_load_spawn_config',counted)
    write('{')
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:spawn_profiles.models(),range(24)))
    assert all(result==good for result in results)
    assert len(calls)==1
    assert sum('spawn_config_reload_rejected' in r.message for r in caplog.records)==1


def test_returned_catalog_cannot_mutate_last_good(reload_config):
    first=spawn_profiles.models()
    first['codex'].clear()
    assert resolve_spawn(provider='codex',model='sol')['model']=='gpt-6.2-sol'


def test_catalog_does_not_mix_test_profile_revisions(reload_config,monkeypatch):
    config,path,write=reload_config
    resolve_spawn(provider='codex')
    original=spawn_profiles.resolve_test_profile
    def changed():
        config['models']['codex']['test-next']=dict(aliases=['test-next'],efforts=['low','max'])
        config['profiles']['test_prompt']['codex']=dict(model='test-next',effort='low')
        write(config)
        return original()
    monkeypatch.setattr(spawn_profiles,'resolve_test_profile',changed)
    result=catalog()
    assert 'test_prompt_error' in result
    assert 'test-next' not in result['models']['codex']
    monkeypatch.setattr(spawn_profiles,'resolve_test_profile',original)
    next_result=catalog()
    assert next_result['profiles']['test_prompt']['codex']==('test-next','low')
    assert 'test-next' in next_result['models']['codex']


def test_astra_alias_moves_to_6_3_and_6_2_stays_known():
    entry = spawn_profiles.models()["codex"]["gpt-6.3-astra"]
    assert entry == {"aliases": ("gpt-6.3-astra", "astra-6.3", "astra"), "efforts": ("low", "medium", "high", "xhigh", "max")}
    for alias in ("gpt-6.3-astra", "astra-6.3", "astra"):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            resolved = resolve_spawn(provider="codex", model=alias, effort=effort)
            assert (resolved["model"], resolved["effort"]) == ("gpt-6.3-astra", effort)
            revalidated = validate_v2(
                provider="codex", spawn_profile="agent_orch", schema="SpawnRequestV2",
                model="gpt-6.3-astra", effort=effort, catalog_version="spawn-catalog-v2",
                resolution_source="explicit_override",
            )
            assert (revalidated["model"], revalidated["effort"]) == ("gpt-6.3-astra", effort)
    # 6.2 stays a known, spawnable identity for running seats and handoffs; defaults and siblings stay put
    for alias in ("astra-6.2", "gpt-6.2-astra"):
        assert resolve_spawn(provider="codex", model=alias)["model"] == "gpt-6.2-astra"
    assert spawn_profiles.models()["codex"]["gpt-6.2-astra"]["aliases"] == ("gpt-6.2-astra", "astra-6.2")
    assert resolve_spawn(provider="codex", model="sol")["model"] == "gpt-6.2-sol"
    assert resolve_spawn(provider="codex", model="terra")["model"] == "gpt-6.1-terra"
    assert resolve_spawn(provider="codex", model="luna")["model"] == "gpt-6-luna"
    assert resolve_spawn(provider="codex", spawn_profile="agent_orch")["model"] == "gpt-6-luna"
    assert "gpt-6.3-astra" in catalog()["models"]["codex"]
    assert "gpt-6.3-astra" in catalog()["available_models"]["codex"]
