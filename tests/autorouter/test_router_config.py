"""router/config.yaml: schema validity and routing-policy invariants."""

from __future__ import annotations

import jsonschema
import pytest
from conftest import ROUTER_CONFIG

# Condition type in a decision rule -> key under recipes[].signals.
CONDITION_SIGNAL_KEYS = {
    "jailbreak": "jailbreak",
    "context": "context",
    "input_modality": "input_modality",
    "conversation": "conversation",
    "complexity": "complexity",
    "systemone": "systemone",
    "keyword": "keywords",
    "domain": "domains",
    "language": "language",
    "pii": "pii",
    "safety": "safety",
    "modality": "modality",
    "metadata": "metadata",
}

def iter_leaves(node: dict):
    if node.get("conditions") is not None and "type" not in node:
        for child in node["conditions"]:
            yield from iter_leaves(child)
    elif "type" in node:
        yield node


def test_matches_upstream_schema(router_config, router_schema):
    validator = jsonschema.Draft202012Validator(router_schema)
    errors = sorted(validator.iter_errors(router_config), key=lambda e: list(e.absolute_path))
    messages = [f"{list(e.absolute_path)}: {e.message}" for e in errors]
    assert not messages, "\n".join(messages)


def test_version_and_no_listener(router_config):
    assert router_config["version"] == "v0.5"
    # The Router only decides: no OpenAI-compatible listener, nothing it calls.
    assert "listeners" not in router_config
    for model in router_config["providers"]["models"]:
        assert "backend_refs" not in model, f"{model['name']}: the Router never calls a model"


def test_decision_api_needs_its_token_and_nothing_more(router_config):
    api = router_config["global"]["services"]["management_api"]
    assert api["auth"]["mode"] == "bearer"
    assert api["auth"]["tokens"] == [{"env": "ROUTER_PREVIEW_TOKEN", "role": "decision"}]
    # Previews routes and reads health; never reads or changes the config.
    assert set(api["auth"]["roles"]["decision"]) == {"health.read", "ready.read", "classify.invoke"}


def test_runs_in_extproc_gateway_mode(router_config):
    # "standalone" needs a listener; "extproc" serves the decision API without one,
    # and refuses settings that only standalone listeners honour.
    dockerfile = (ROUTER_CONFIG.parent / "Dockerfile").read_text(encoding="utf-8")
    assert 'CMD ["-gateway=extproc"]' in dockerfile
    assert "drain_timeout_seconds" not in router_config["global"].get("router", {})


def test_no_literal_credentials(router_config):
    text = ROUTER_CONFIG.read_text(encoding="utf-8")
    assert "api_key" not in text, "the Router holds no LiteLLM or provider keys"


def test_default_model_is_declared(router_config):
    names = {m["name"] for m in router_config["providers"]["models"]}
    assert router_config["providers"]["defaults"]["model"] in names


def test_decision_models_are_declared(router_config, router_recipe):
    names = {m["name"] for m in router_config["providers"]["models"]}
    for decision in router_recipe["decisions"]:
        assert decision.get("modelRefs"), f"{decision['name']} has no modelRefs"
        for ref in decision["modelRefs"]:
            assert ref["model"] in names, f"{decision['name']} references unknown model {ref['model']}"


def test_decision_names_unique(router_recipe):
    names = [d["name"] for d in router_recipe["decisions"]]
    assert len(names) == len(set(names))


def test_every_decision_has_a_tier(router_recipe):
    # With tiered selection, a decision without a tier (tier 0) would outrank all others.
    for decision in router_recipe["decisions"]:
        assert decision.get("tier", 0) > 0, f"{decision['name']} needs an explicit tier"


def test_single_catch_all_in_last_tier(router_recipe):
    decisions = router_recipe["decisions"]
    catch_alls = [d for d in decisions if not d["rules"].get("conditions") and "type" not in d["rules"]]
    assert len(catch_alls) == 1, "exactly one catch-all decision is expected"
    max_tier = max(d["tier"] for d in decisions)
    assert catch_alls[0]["tier"] == max_tier, "the catch-all must be in the last tier"
    others = [d for d in decisions if d is not catch_alls[0]]
    assert all(d["tier"] < max_tier for d in others), "only the catch-all may sit in the last tier"


def test_conditions_reference_defined_signals(router_recipe):
    signals = router_recipe["signals"]
    for decision in router_recipe["decisions"]:
        for leaf in iter_leaves(decision["rules"]):
            key = CONDITION_SIGNAL_KEYS[leaf["type"]]
            defined = {rule["name"]: rule for rule in signals.get(key, [])}
            assert leaf["name"] in defined, f"{decision['name']}: unknown {leaf['type']} signal {leaf['name']}"
            if "label" in leaf and leaf["type"] == "systemone":
                choices = {c["key"] for c in defined[leaf["name"]]["question"].get("choices", [])}
                assert leaf["label"] in choices, f"{decision['name']}: {leaf['name']} has no choice {leaf['label']}"


def test_every_signal_is_used(router_recipe):
    used = {
        (leaf["type"], leaf["name"])
        for decision in router_recipe["decisions"]
        for leaf in iter_leaves(decision["rules"])
    }
    reverse = {v: k for k, v in CONDITION_SIGNAL_KEYS.items()}
    for key, rules in router_recipe["signals"].items():
        for rule in rules:
            assert (reverse[key], rule["name"]) in used, f"signal {key}/{rule['name']} is defined but never used"


def test_systemone_question_shapes(router_recipe):
    # The schema accepts `choices` on any question, but the decision model
    # rejects a yes/no ("noul") question that has them
    # (systemone_invalid_question at runtime), so the rule never matches.
    for rule in router_recipe["signals"].get("systemone", []):
        question = rule["question"]
        if question["type"] == "noul":
            assert "choices" not in question, f"{rule['name']}: a noul question takes instructions only"
        if question["type"] == "choice":
            assert 2 <= len(question["choices"]) <= 255, f"{rule['name']}: choice needs 2-255 choices"
        assert question.get("instructions"), f"{rule['name']}: question needs instructions"


def test_model_judged_conditions_declare_unknown_policy(router_recipe):
    model_judged = {"systemone", "jailbreak", "complexity"}
    for decision in router_recipe["decisions"]:
        leaves = list(iter_leaves(decision["rules"]))
        if any(leaf["type"] in model_judged for leaf in leaves):
            assert decision["rules"].get("on_unknown"), (
                f"{decision['name']} reads a model-judged signal; set rules.on_unknown explicitly"
            )


def test_jailbreak_route_blocks(router_recipe):
    blocking = [
        d
        for d in router_recipe["decisions"]
        if any(leaf["type"] == "jailbreak" for leaf in iter_leaves(d["rules"]))
    ]
    assert blocking, "a jailbreak decision is expected"
    for decision in blocking:
        assert decision["tier"] == 1, "safety decisions must be in tier 1"
        plugins = {p["type"]: p["configuration"] for p in decision.get("plugins", [])}
        assert plugins.get("fast_response", {}).get("block") is True


def test_decision_api_is_least_privilege(router_config):
    api = router_config["global"]["services"]["management_api"]
    assert api["auth"]["mode"] == "bearer", "the decision API must require a bearer token"
    roles = api["auth"]["roles"]
    # Preview routes and read health; never read or change config or stored data.
    for name, permissions in roles.items():
        assert set(permissions) <= {"health.read", "ready.read", "classify.invoke"}, f"role {name} grants {permissions}"
    for token in api["auth"]["tokens"]:
        assert set(token) == {"env", "role"}, "tokens come from the environment, never literals"
        assert token["role"] in roles


def test_debug_trace_not_exposed(router_config):
    assert router_config["global"]["router"]["headers"]["debug"] == "none"


def test_tracing_is_an_explicit_choice(router_config):
    """Unset, the Router exports traces to a collector neither stack runs (log noise every few seconds)."""
    tracing = router_config["global"]["services"]["observability"]["tracing"]
    assert tracing["enabled"] is False or tracing.get("exporter", {}).get("endpoint")


def test_decision_model_runs_on_cpu(router_config):
    catalog = router_config["global"]["model_catalog"]
    deployment = catalog["system"]["decision_model"]["deployment"]
    assert catalog["deployments"][deployment]["device"] == "cpu"


@pytest.mark.parametrize("field", ["context_window_size", "max_output_tokens", "pricing", "capabilities"])
def test_models_declare_routing_metadata(router_config, field):
    for model in router_config["providers"]["models"]:
        assert field in model, f"{model['name']} should declare {field}"
