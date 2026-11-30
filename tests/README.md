# Tests

| Folder | Kind | Run with | Needs |
|---|---|---|---|
| `gateway/` | offline (pytest) | `.\run.ps1 test-unit` | Docker only |
| `autorouter/` | offline (pytest) | `.\run.ps1 test-unit` | Docker only |
| `e2e/` | live | `.\run.ps1 test`, `.\run.ps1 test-routing` | the running stack |

`test-unit` runs pytest inside the LiteLLM image, so the hooks are tested against the same FastAPI
and LiteLLM versions the gateway runs. pytest is installed once into the Docker volume
`llm-gateway-pytest`, using `certs/ca-bundle.pem` when it exists. Extra arguments go to pytest,
for example `.\run.ps1 test-unit -k autorouter -x`.

## Offline

| File | Covers |
|---|---|
| `gateway/test_autorouter_hook.py` | the autorouter hook: lane → team model, lane fallbacks, nothing routing-related in team-visible metadata, cost / baseline / saving rows, retries, reused call ids, prompt attacks, fail open / closed |
| `gateway/test_build.py` | `tools/render.py` build step + `autorouter/build.py`: per-team lanes, opt-out, errors, decision API port, team DB roles |
| `gateway/test_prompts.py` | `prompts/*.yaml`: format, unique ids, decisions exist in the Router policy, all Router probes included |
| `gateway/test_autorouter_wiring.py` | lanes, decision URL, network alias, lane-fallback chain and build-time validation match the Smart Router project |
| `autorouter/test_autorouter_core*.py` | the Smart Router decision client (`gateway/hooks/autorouter/smart_router.py`): settings, refusals, fail modes, excerpt, hints |
| `autorouter/test_router_config.py` | the Router policy against the upstream v0.5 schema (`autorouter/schemas/`) and its rules |
| `autorouter/test_readiness.py` | the Router's readiness endpoint |
| `autorouter/test_attack_check_switch.py` | the allow / refuse switch for requests the prompt-attack check could not see |

The `autorouter/` tests come from the Smart Router project (vLLMSemanticRouter/tests), pointed
at this repository's paths. `conftest.py` holds the shared paths and fixtures.

## Live

| File | Covers |
|---|---|
| `e2e/selftest.py` | gateway, hooks, team keys and models, cache isolation, limits, budgets, Langfuse per team, Prometheus, spend, autorouter recording, Grafana team isolation |
| `e2e/routing_e2e.py` | every prompt of `prompts/` sent by every team: decision, lane, team model, cost / baseline / saving, the team's own view |

Both run in the compose service `selftest` (LiteLLM image) with temporary keys only. Details:
[docs/OPERATIONS.md](../docs/OPERATIONS.md#testing).
