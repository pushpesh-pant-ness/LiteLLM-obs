"""Offline tests of the gateway's hooks and build step. No running stack needed. See tests/README.md.

The Router tests (test_router_config, test_readiness, test_attack_check_switch) and the decision
client tests (test_autorouter_core*) come from vLLMSemanticRouter/tests, pointed at the merged
layout: router/ -> gateway/hooks/autorouter/router/, integrations/litellm/smart_router_hook.py ->
gateway/hooks/autorouter/smart_router.py. AWS / Terraform / bundled-LiteLLM checks are not part of
this stack and were left out.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
ROUTER_DIR = REPO_ROOT / "gateway" / "hooks" / "autorouter" / "router"
ROUTER_CONFIG = ROUTER_DIR / "config.yaml"
ROUTER_PROBES = ROUTER_DIR / "probes.yaml"
SCHEMA_FILE = REPO_ROOT / "tests" / "autorouter" / "schemas" / "router-config-v0.5.schema.json"

# `hooks` package (gateway/hooks) importable as in the proxy, where gateway/ is on sys.path.
sys.path.insert(0, str(REPO_ROOT / "gateway"))
sys.path.insert(0, str(REPO_ROOT / "tools"))


def load_yaml(path: Path):
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


@pytest.fixture(scope="session")
def router_config() -> dict:
    return load_yaml(ROUTER_CONFIG)


@pytest.fixture(scope="session")
def router_schema() -> dict:
    return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def router_recipe(router_config) -> dict:
    recipes = router_config["recipes"]
    assert len(recipes) == 1, "tests assume a single recipe"
    return recipes[0]


@pytest.fixture(scope="session")
def probes() -> list[dict]:
    return load_yaml(ROUTER_PROBES)["probes"]
