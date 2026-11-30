"""prompts/*.yaml: the routing test's prompt set is well formed and matches the Router policy."""

from __future__ import annotations

import pytest

from conftest import REPO_ROOT, load_yaml

PROMPTS = sorted((REPO_ROOT / "prompts").glob("*.yaml"))
TIERS = {"claude-haiku": "fast", "claude-sonnet": "balanced", "claude-opus": "reasoning"}


def all_prompts():
    return [(path.name, doc, p) for path in PROMPTS for doc in [load_yaml(path)] for p in doc["prompts"]]


def test_there_are_prompt_files_for_every_level():
    levels = sorted(load_yaml(path)["level"] for path in PROMPTS)
    assert levels == [1, 2, 3, 4, 5]


def test_ids_are_unique():
    ids = [p["id"] for _, _, p in all_prompts()]
    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)


@pytest.mark.parametrize("name, doc, prompt", all_prompts(), ids=lambda v: v["id"] if isinstance(v, dict) and "id" in v else None)
def test_prompt_is_well_formed(name, doc, prompt, router_recipe):
    assert name.startswith(f"L{doc['level']}-")
    assert {"id", "description", "expect_decisions", "messages"} <= set(prompt)
    decisions = {d["name"]: d for d in router_recipe["decisions"]}
    for decision in prompt["expect_decisions"]:
        assert decision in decisions, f"{prompt['id']}: {decision!r} is not a decision of the Router policy"
    lanes = {TIERS[(decisions[d].get("modelRefs") or [{}])[0]["model"]] if d != "block-prompt-attack" else "refused"
             for d in prompt["expect_decisions"]}
    expect = prompt.get("expect_lane")
    if expect is not None:
        assert set(expect if isinstance(expect, list) else [expect]) == lanes
    for message in prompt["messages"]:
        assert message["role"] in ("system", "user", "assistant")
        assert ("content" in message) != ("generate" in message)
        if "generate" in message:
            assert {"repeat", "times"} <= set(message["generate"])


def test_the_router_probes_are_all_included(probes):
    included = {p["id"]: p for _, _, p in all_prompts()}
    for probe in probes:
        assert probe["name"] in included, f"router probe {probe['name']} is missing from prompts/"
        assert included[probe["name"]]["messages"] == probe["messages"]
        assert included[probe["name"]]["expect_decisions"] == probe["expect_decisions"]
