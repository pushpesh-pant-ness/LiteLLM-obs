"""The merged stack's wiring matches the upstream Smart Router (what test_cross_config checks there)."""

from __future__ import annotations

from conftest import ROUTER_DIR, load_yaml
from hooks.autorouter import hook as ar


def test_every_router_lane_has_a_tier(router_config, router_recipe):
    lanes = {m["name"] for m in router_config["providers"]["models"]}
    assert lanes == set(ar.TIERS.values())
    for decision in router_recipe["decisions"]:
        for ref in decision.get("modelRefs") or []:
            assert ref["model"] in ar.TIER_OF, f"{decision['name']} uses unknown lane {ref['model']}"


def test_decision_url_matches_the_router_api(router_config):
    import importlib.util

    spec = importlib.util.spec_from_file_location("ar_build", ROUTER_DIR.parent / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    api = router_config["global"]["services"]["management_api"]
    assert build.DECISION_URL == f"http://router:{api['port']}/api/v1/routing/preview"
    compose = load_yaml(ROUTER_DIR.parent / "compose.yaml")
    assert "router.smart-router.internal" in compose["services"]["router"]["networks"]["internal"]["aliases"]


def test_upstream_lane_fallbacks_are_the_same_chain():
    # upstream litellm/config.template.yaml: opus -> sonnet, sonnet -> haiku; context haiku -> sonnet
    assert ar.LANE_DOWN == {"reasoning": "balanced", "balanced": "fast"}
    assert ar.CONTEXT_UP == {"fast": "balanced"}


def test_router_image_validates_the_policy_at_build():
    dockerfile = (ROUTER_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "-validate-config" in dockerfile and "--config=/app/config/config.yaml" in dockerfile
