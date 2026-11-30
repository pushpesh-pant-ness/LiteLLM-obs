"""tools/render.py build-time hooks + gateway/hooks/autorouter/build.py."""

from __future__ import annotations

import copy

import pytest

import render

MODELS = {
    name: {"name": name, "mode": mode, "hidden": hidden, "internal": internal, "fallbacks": [],
           "deployments": [{"provider": "groq", "model": f"groq/{name}", "_credential": "GROQ_API_KEY"}]}
    for name, mode, hidden, internal in [
        ("gpt-oss-20b", "chat", False, False), ("gpt-oss-120b", "chat", False, False),
        ("gemini-3.6-flash", "chat", False, False), ("qwen3.8-27b", "chat", False, False),
        ("gemini-embedding-001", "embedding", False, False), ("selftest-mock", "chat", False, True),
    ]
}
HOOK = {"name": "autorouter", "module": "autorouter", "settings": {
    "lanes": {"fast": "gpt-oss-20b", "balanced": "gemini-3.6-flash", "reasoning": "gpt-oss-120b"}}}


def team(tid, models):
    return {"id": tid, "models": list(models)}


@pytest.fixture(autouse=True)
def clean_messages():
    render.errors.clear()
    render.warnings.clear()
    yield
    render.errors.clear()
    render.warnings.clear()


def build(teams, raw=None, settings=None, models=None):
    hook = copy.deepcopy(HOOK)
    hook["settings"].update(settings or {})
    models = copy.deepcopy(models or MODELS)
    out = render.run_builds([hook], models, set(models), teams, raw or {}, {"ROUTER_PREVIEW_TOKEN": "t"}, False)
    return hook["settings"], models, out


def test_disabled_hook_contributes_nothing():
    assert render.hook_build_file("observability") is None


def test_lanes_resolve_inside_each_teams_models():
    teams = [team("search", ["gpt-oss-20b", "gpt-oss-120b", "gemini-3.6-flash"]),
             team("ranking", ["gpt-oss-20b", "qwen3.8-27b", "gemini-embedding-001"])]
    s, models, out = build(teams)
    assert not render.errors
    assert s["teams"]["search"]["lanes"] == {"fast": "gpt-oss-20b", "balanced": "gemini-3.6-flash", "reasoning": "gpt-oss-120b"}
    # no gemini / 120b: every lane falls back to the closest lane the team has
    assert s["teams"]["ranking"]["lanes"] == {"fast": "gpt-oss-20b", "balanced": "gpt-oss-20b", "reasoning": "gpt-oss-20b"}
    assert all("smart-router/auto" in t["models"] for t in teams)
    assert models["smart-router/auto"]["deployments"][0]["output_cost_per_token"] == 0.0
    assert out["compose_files"] == ["gateway/hooks/autorouter/compose.yaml", "gateway/hooks/autorouter/compose.port.yaml"]
    assert out["compose_env"] == {"ROUTER_DECISION_PORT": "8080"}
    assert out["images"] == ["router"] and out["litellm_env"] == {"ROUTER_PREVIEW_TOKEN": "t"}
    assert set(s["prices"]) == {"gpt-oss-20b", "gpt-oss-120b", "gemini-3.6-flash"}


def test_team_overrides_and_opt_out():
    teams = [team("ranking", ["gpt-oss-20b", "qwen3.8-27b"]), team("legal", ["gpt-oss-20b"])]
    raw = {"ranking": {"autorouter": {"lanes": {"reasoning": "qwen3.8-27b"}}}, "legal": {"autorouter": {"enabled": False}}}
    s, _, _ = build(teams, raw)
    assert s["teams"]["ranking"]["lanes"]["reasoning"] == "qwen3.8-27b"
    assert "legal" not in s["teams"]
    assert "smart-router/auto" not in teams[1]["models"]


def test_override_outside_team_models_is_an_error():
    build([team("ranking", ["gpt-oss-20b"])], {"ranking": {"autorouter": {"lanes": {"fast": "gpt-oss-120b"}}}})
    assert any("autorouter.lanes.fast" in e for e in render.errors)


def test_decision_api_port_can_be_turned_off_and_must_not_clash():
    _, _, out = build([team("a", ["gpt-oss-20b"])], settings={"decision_api_port": None})
    assert out["compose_files"] == ["gateway/hooks/autorouter/compose.yaml"] and not out["compose_env"]
    hook = copy.deepcopy(HOOK)
    hook["settings"]["decision_api_port"] = 3000
    render.run_builds([hook], copy.deepcopy(MODELS), set(MODELS), [team("a", ["gpt-oss-20b"])], {},
                      {"ROUTER_PREVIEW_TOKEN": "t"}, False, {"langfuse": 3000})
    assert any("already used" in e for e in render.errors)


def test_bad_settings_are_errors():
    build([team("a", ["gpt-oss-20b"])], settings={"fail_mode": "maybe", "savings_baseline": "nope"})
    assert any("fail_mode" in e for e in render.errors)
    assert any("savings_baseline" in e for e in render.errors)


def test_team_roles_sql_only_grants_team_reporting():
    teams = [{"id": "search", "grafana": {"db_role": "gf_team_search", "db_password_env": "P"}}]
    sql = render.team_roles_sql(teams, {"P": "abc123"})
    assert "GRANT SELECT ON team_reporting.teams, team_reporting.requests, team_reporting.daily_spend TO gf_team_search" in sql
    assert "reporting." not in sql.replace("team_reporting.", "")
    assert "autorouter" not in sql
