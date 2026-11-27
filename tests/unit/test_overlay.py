import pytest
import yaml

from platform_api.services.overlay import (
    Entitlement,
    PluginEntitlement,
    RouteRef,
    SkillRef,
    config_hash,
    render_overlay,
)

ROW_MAP = {
    "skill-filesystem": "row-skill",
    "llm-deepseek": "row-anthropic",
    "llm-pi-ai": "row-openai",
    "approval-policy": "row-approval",
}


def _entitlement(**overrides) -> Entitlement:
    base = Entitlement(
        project_key="contract-review",
        project_name="Contract Review",
        skills=[SkillRef(id="s1", version="1.0.0", path="/data/skills/s1/1.0.0")],
        plugins=[
            PluginEntitlement(
                row_ids=["row-plugin-a", "row-plugin-b"],
                enabled=True,
                config={"row-plugin-a": {"mode": "strict"}},
                defaults={"row-plugin-a": {"mode": "lenient", "extra": 1}},
            )
        ],
        anthropic_routes=[
            RouteRef(key="deepseek-v4", context_window=128000, max_output_tokens=8192)
        ],
        openai_routes=[],
        approval_policy={"mode": "ask"},
        tool_policy={"mode": "allowlist", "allowed": ["bash"]},
        protected_rows=set(),
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def _by_id(document: list[dict]) -> dict[str, dict]:
    return {row["id"]: row for row in document if "id" in row}


def test_skills_and_anthropic_route_are_rendered():
    by_id = _by_id(yaml.safe_load(render_overlay(_entitlement(), ROW_MAP)))
    assert by_id["row-skill"]["config"]["includeDefaultRoots"] is False
    # The bundle path (/data/skills/s1/1.0.0) holds SKILL.md itself; dsh scans
    # a root and looks for <root>/<child>/SKILL.md, so the root must be the
    # skill-id directory.
    assert by_id["row-skill"]["config"]["customSkillDirs"] == ["/data/skills/s1"]
    assert by_id["row-anthropic"]["config"]["baseURL"] == "http://llm-gateway:8000/gw/anthropic"
    assert by_id["row-anthropic"]["config"]["apiKeyEnv"] == "DSH_PLATFORM_LLM_KEY"
    assert by_id["row-anthropic"]["config"]["models"][0]["id"] == "deepseek-v4"
    assert by_id["row-openai"]["disabled"] is True


def test_plugin_defaults_are_merged_under_project_overrides():
    by_id = _by_id(yaml.safe_load(render_overlay(_entitlement(), ROW_MAP)))
    assert by_id["row-plugin-a"]["config"] == {"mode": "strict", "extra": 1}
    assert by_id["row-plugin-b"]["config"] == {}


def test_openai_routes_render_under_the_gateway_base_url():
    entitlement = _entitlement(
        anthropic_routes=[],
        openai_routes=[RouteRef(key="qwen", context_window=4096, max_output_tokens=512)],
    )
    by_id = _by_id(yaml.safe_load(render_overlay(entitlement, ROW_MAP)))
    provider = by_id["row-openai"]["config"]["providers"]["platform-openai"]
    assert provider["baseURL"] == "http://llm-gateway:8000/gw/openai/v1"
    assert provider["models"][0]["id"] == "qwen"
    assert by_id["row-anthropic"]["disabled"] is True


def test_disabled_plugin_rows_are_marked_disabled():
    entitlement = _entitlement(
        plugins=[PluginEntitlement(row_ids=["row-plugin-a"], enabled=False, config={})]
    )
    document = yaml.safe_load(render_overlay(entitlement, ROW_MAP))
    assert {"id": "row-plugin-a", "disabled": True} in document


def test_protected_row_cannot_be_disabled():
    entitlement = _entitlement(openai_routes=[], protected_rows={"row-openai"})
    with pytest.raises(ValueError, match="protected"):
        render_overlay(entitlement, ROW_MAP)


def test_a_plugin_cannot_claim_a_system_row_id():
    # The entitlement names the gateway row; a later patch would silently
    # replace the platform's gateway configuration.
    entitlement = _entitlement(
        plugins=[PluginEntitlement(row_ids=["row-anthropic"], enabled=True, config={})]
    )
    with pytest.raises(ValueError, match="unique ids"):
        render_overlay(entitlement, ROW_MAP)


def test_missing_row_map_entry_is_an_error():
    with pytest.raises(ValueError, match="row map"):
        render_overlay(_entitlement(), {"skill-filesystem": "s"})


def test_overlay_contains_no_secret_values():
    rendered = render_overlay(_entitlement(), ROW_MAP)
    assert "sk-" not in rendered
    assert "token=" not in rendered
    assert "dshp_" not in rendered


def test_plugin_config_may_not_carry_a_secret():
    entitlement = _entitlement(
        plugins=[
            PluginEntitlement(
                row_ids=["row-plugin-a"],
                enabled=True,
                config={"row-plugin-a": {"apiKey": "opaque-value"}},
            )
        ]
    )
    with pytest.raises(ValueError, match="secret field"):
        render_overlay(entitlement, ROW_MAP)


def test_approval_policy_may_not_carry_a_secret():
    entitlement = _entitlement(approval_policy={"mode": "ask", "webhook_token": "x"})
    with pytest.raises(ValueError, match="secret field"):
        render_overlay(entitlement, ROW_MAP)


def test_a_secret_value_is_rejected_whatever_its_field_is_called():
    entitlement = _entitlement(
        tool_policy={"mode": "allowlist", "allowed": ["bash"], "note": "sk-ant-api03-xyz"}
    )
    with pytest.raises(ValueError, match="looks like a credential"):
        render_overlay(entitlement, ROW_MAP)


def test_ordinary_numeric_settings_are_not_mistaken_for_secrets():
    entitlement = _entitlement(
        plugins=[
            PluginEntitlement(
                row_ids=["row-plugin-a"],
                enabled=True,
                config={"row-plugin-a": {"sortKey": 3, "token": 5000, "hotkey": "ctrl-k"}},
            )
        ],
        approval_policy={"mode": "ask", "requirePassword": True},
    )
    by_id = _by_id(yaml.safe_load(render_overlay(entitlement, ROW_MAP)))
    assert by_id["row-plugin-a"]["config"]["token"] == 5000


def test_model_routes_render_in_display_order():
    entitlement = _entitlement(
        anthropic_routes=[
            RouteRef(key="b", context_window=1, max_output_tokens=1, display_order=2),
            RouteRef(key="a", context_window=1, max_output_tokens=1, display_order=1),
        ]
    )
    by_id = _by_id(yaml.safe_load(render_overlay(entitlement, ROW_MAP)))
    assert [model["id"] for model in by_id["row-anthropic"]["config"]["models"]] == ["a", "b"]


def test_skill_roots_are_rendered_in_id_order():
    entitlement = _entitlement(
        skills=[
            SkillRef(id="s2", version="1.0.0", path="/data/skills/s2/1.0.0"),
            SkillRef(id="s1", version="1.0.0", path="/data/skills/s1/1.0.0"),
        ]
    )
    by_id = _by_id(yaml.safe_load(render_overlay(entitlement, ROW_MAP)))
    assert by_id["row-skill"]["config"]["customSkillDirs"] == [
        "/data/skills/s1",
        "/data/skills/s2",
    ]


def test_two_versions_of_one_skill_yield_a_single_root():
    entitlement = _entitlement(
        skills=[
            SkillRef(id="s1", version="2.0.0", path="/data/skills/s1/2.0.0"),
            SkillRef(id="s1", version="1.0.0", path="/data/skills/s1/1.0.0"),
        ]
    )
    by_id = _by_id(yaml.safe_load(render_overlay(entitlement, ROW_MAP)))
    assert by_id["row-skill"]["config"]["customSkillDirs"] == ["/data/skills/s1"]


def test_config_hash_changes_with_group_weight_and_cap():
    entitlement = _entitlement()
    first = config_hash(entitlement, group_id="g1", weight=1, max_active_turns=3)
    second = config_hash(entitlement, group_id="g1", weight=3, max_active_turns=3)
    third = config_hash(entitlement, group_id="g1", weight=1, max_active_turns=4)
    assert len({first, second, third}) == 3


def test_config_hash_covers_plugin_defaults_and_routes():
    entitlement = _entitlement()
    baseline = config_hash(entitlement, group_id="g1", weight=1, max_active_turns=3)
    entitlement.plugins[0].defaults["row-plugin-a"]["extra"] = 2
    after_defaults = config_hash(entitlement, group_id="g1", weight=1, max_active_turns=3)
    assert after_defaults != baseline
    entitlement.anthropic_routes = [
        RouteRef(key="deepseek-v4", context_window=64000, max_output_tokens=8192)
    ]
    assert config_hash(entitlement, group_id="g1", weight=1, max_active_turns=3) != after_defaults


def test_config_hash_covers_rendered_name_protection_and_row_map():
    entitlement = _entitlement()
    kwargs = {"group_id": "g1", "weight": 1, "max_active_turns": 3}
    baseline = config_hash(entitlement, **kwargs)

    entitlement.project_name = "Renamed"
    renamed = config_hash(entitlement, **kwargs)
    assert renamed != baseline

    entitlement.project_name = "Contract Review"
    entitlement.protected_rows = {"row-openai"}
    assert config_hash(entitlement, **kwargs) != baseline

    entitlement.protected_rows = set()
    assert config_hash(entitlement, row_map=ROW_MAP, **kwargs) != baseline


def test_config_hash_follows_route_display_order():
    entitlement = _entitlement(
        anthropic_routes=[
            RouteRef(key="a", context_window=1, max_output_tokens=1, display_order=1),
            RouteRef(key="b", context_window=1, max_output_tokens=1, display_order=2),
        ]
    )
    first = config_hash(entitlement, group_id="g1", weight=1, max_active_turns=3)
    entitlement.anthropic_routes.reverse()
    # List order is irrelevant; the display order field decides.
    assert config_hash(entitlement, group_id="g1", weight=1, max_active_turns=3) == first
    entitlement.anthropic_routes = [
        RouteRef(key="a", context_window=1, max_output_tokens=1, display_order=2),
        RouteRef(key="b", context_window=1, max_output_tokens=1, display_order=1),
    ]
    assert config_hash(entitlement, group_id="g1", weight=1, max_active_turns=3) != first


def test_config_hash_covers_python_requirements():
    entitlement = _entitlement()
    kwargs = {"group_id": "g1", "weight": 1, "max_active_turns": 3}
    baseline = config_hash(entitlement, **kwargs)
    pinned = config_hash(entitlement, python_requirements="six==1.17.0", **kwargs)
    assert pinned != baseline
    # The exact effective text is hashed: stable for identical input, and a
    # pin change rolls the instance even with an unchanged overlay document.
    assert config_hash(entitlement, python_requirements="six==1.17.0", **kwargs) == pinned
    assert config_hash(entitlement, python_requirements="six==1.16.0", **kwargs) != pinned


def test_config_hash_is_stable_for_the_same_inputs():
    entitlement = _entitlement()
    arguments = {"group_id": "g1", "weight": 2, "max_active_turns": 3, "dsh_image": "img"}
    assert config_hash(entitlement, **arguments) == config_hash(entitlement, **arguments)


def test_hardened_rows_are_disabled():
    from platform_api.services.overlay import HARDENED_ROWS

    rows = yaml.safe_load(render_overlay(_entitlement(), ROW_MAP))
    by_id = _by_id(rows)
    for row_id in HARDENED_ROWS:
        assert by_id[row_id] == {"id": row_id, "disabled": True}, row_id


# --- M6-B B4: acquired bundles insert once, auto-registered ids stay patches --


def _bundle_plugin(**overrides) -> PluginEntitlement:
    values = {
        "row_ids": ["plugin-abc", "row-auto"],
        "enabled": True,
        "config": {"plugin-abc": {"mode": "strict"}, "row-auto": {"extra": 2}},
        "package_name": "@acme/demo",
        "version": "1.0.0",
        "storage_path": "/opt/dsh-plugins/@acme/demo/1.0.0",
        "bundle_entry": "lib/index.js",
        "checksum": "c" * 64,
        "insert_id": "plugin-abc",
    }
    values.update(overrides)
    return PluginEntitlement(**values)


def _plugin_inserts(document: list[dict]) -> list[dict]:
    """Catalog plugin inserts only: the platform-agent insert is always present."""
    return [
        item
        for row in document
        for item in row.get("insert", [])
        if item.get("id") != "platform-agent"
    ]


def test_enabled_bundle_renders_exactly_one_insert():
    entitlement = _entitlement(plugins=[_bundle_plugin()])
    document = yaml.safe_load(render_overlay(entitlement, ROW_MAP))
    inserts = _plugin_inserts(document)
    assert inserts == [
        {
            "id": "plugin-abc",
            "name": "/opt/dsh-plugins/@acme/demo/1.0.0/lib/index.js",
            "config": {"mode": "strict"},
        }
    ]
    # The insert id is never ALSO patched as a row: one insert, no duplicates.
    assert "plugin-abc" not in _by_id(document)


def test_bundle_insert_coexists_with_config_only_auto_rows():
    entitlement = _entitlement(plugins=[_bundle_plugin()])
    by_id = _by_id(yaml.safe_load(render_overlay(entitlement, ROW_MAP)))
    # ``row-auto`` is discovered by the probe but auto-registered by dsh, so it
    # is a config-only patch, not a second insert (§5.4).
    assert by_id["row-auto"] == {"id": "row-auto", "config": {"extra": 2}}
    assert len(_plugin_inserts(yaml.safe_load(render_overlay(entitlement, ROW_MAP)))) == 1


def test_disabled_bundle_plugin_inserts_nothing_and_disables_rows():
    entitlement = _entitlement(plugins=[_bundle_plugin(enabled=False)])
    document = yaml.safe_load(render_overlay(entitlement, ROW_MAP))
    assert _plugin_inserts(document) == []
    assert {
        "id": "plugin-abc",
        "disabled": True,
    } in document
    assert {"id": "row-auto", "disabled": True} in document


def test_builtin_plugin_renders_exactly_as_before():
    # No storage_path/bundle_entry/insert_id: the pre-M6 config-only path.
    entitlement = _entitlement(
        plugins=[PluginEntitlement(row_ids=["row-builtin"], enabled=True, config={})]
    )
    document = yaml.safe_load(render_overlay(entitlement, ROW_MAP))
    assert _plugin_inserts(document) == []
    assert {"id": "row-builtin", "config": {}} in document


def test_bundle_insert_config_may_not_carry_a_secret():
    entitlement = _entitlement(
        plugins=[_bundle_plugin(config={"plugin-abc": {"apiKey": "opaque-value"}})]
    )
    with pytest.raises(ValueError, match="secret field"):
        render_overlay(entitlement, ROW_MAP)


def test_bundle_insert_id_must_not_collide_with_a_system_row():
    entitlement = _entitlement(plugins=[_bundle_plugin(insert_id="row-anthropic")])
    with pytest.raises(ValueError, match="unique ids"):
        render_overlay(entitlement, ROW_MAP)


def _bundle_hash(plugin: PluginEntitlement) -> str:
    entitlement = _entitlement(plugins=[plugin])
    return config_hash(entitlement, group_id="g1", weight=1, max_active_turns=3)


def test_config_hash_covers_every_bundle_field():
    baseline = _bundle_hash(_bundle_plugin())
    mutations = [
        _bundle_plugin(checksum="d" * 64),
        _bundle_plugin(version="2.0.0"),
        _bundle_plugin(storage_path="/opt/dsh-plugins/@acme/demo/2.0.0"),
        _bundle_plugin(bundle_entry="lib/other.js"),
        _bundle_plugin(insert_id="plugin-def"),
        _bundle_plugin(row_ids=["plugin-abc"]),
        _bundle_plugin(package_name="@acme/renamed"),
    ]
    hashes = {_bundle_hash(plugin) for plugin in mutations}
    assert baseline not in hashes
    assert len(hashes) == len(mutations)
    # Stable for identical input.
    assert _bundle_hash(_bundle_plugin()) == baseline


def test_row_map_build_checks_the_same_hardened_ids():
    from platform_api.services.overlay import HARDENED_ROWS
    from scripts.row_map import HARDENED_IDS

    assert tuple(HARDENED_IDS) == tuple(HARDENED_ROWS)


def test_plugin_ordering_is_a_strict_total_order():
    # Two builtin plugins can discover the same (here: no) rows. Before the
    # package_name/config tie-breakers the stable sort preserved resolver
    # order, so the hash depended on which order the DB returned them.
    first = PluginEntitlement(
        row_ids=[], enabled=True, config={"row-x": {"v": 1}}, package_name="@acme/a"
    )
    second = PluginEntitlement(
        row_ids=[], enabled=True, config={"row-x": {"v": 2}}, package_name="@acme/b"
    )
    forward = _entitlement(plugins=[first, second])
    reverse = _entitlement(plugins=[second, first])
    kwargs = {"group_id": "g1", "weight": 1, "max_active_turns": 3}
    assert config_hash(forward, **kwargs) == config_hash(reverse, **kwargs)
    assert render_overlay(forward, ROW_MAP) == render_overlay(reverse, ROW_MAP)


def test_skill_provider_row_is_enabled_with_custom_roots():
    """The base profile ships ``skill-filesystem`` disabled.

    A patch that only sets ``config`` leaves the provider off, so custom roots
    are never scanned and only the bundled skills appear. The rendered row must
    therefore re-enable it.
    """
    rows = yaml.safe_load(render_overlay(_entitlement(), ROW_MAP))
    row = next(item for item in rows if item.get("id") == "row-skill")
    assert row["disabled"] is False
    assert row["config"]["customSkillDirs"] == ["/data/skills/s1"]
