# Autorouter

The autorouter is a **hook** of this gateway (`config/hooks.yaml`, entry `autorouter`). Apps send
`"model": "smart-router/auto"`, and the hook sends each request to the cheapest of the team's
models that can answer it well. Usage and savings are visible to the **admin only**.

It merges the Smart Router project (`vLLMSemanticRouter`) into this stack: its Router service, its
routing policy and its LiteLLM decision client. Observability stays the core of the stack, and
the autorouter is one hook in its pipeline. It exists only while the hook is enabled: at build
time it adds its model, its Router container, its code in the LiteLLM image and its admin
dashboard.

```
App ── model: smart-router/auto, team key ──► LiteLLM (gateway image)
                                               │ hook pipeline: observability ► autorouter ► cache-isolation
                                               │   autorouter ──POST /api/v1/routing/preview──► router (vLLM SR, local)
                                               │              ◄── lane: fast | balanced | reasoning ──┘
                                               │   lane → the TEAM's model (teams.yaml), data["model"] = it
                                               ├─► provider (Groq / Gemini / OpenRouter)
                                               └─► log: cost, tokens ──► autorouter.decisions (Postgres)
                                                                          └─► Grafana main org, "Admin only / Autorouter"
```

## What happens per request

| Step | What |
|---|---|
| auth | LiteLLM checks the key: the team must be allowed `smart-router/auto` (granted by the hook to every team with the autorouter on). |
| decide | The hook sends the Router an excerpt of the messages. The Router classifies them with its CPU decision model and returns a route (`simple`, `code`, `deep-reasoning`, ...) and a lane. |
| block | Prompt-injection attempts (`block-prompt-attack`) get **HTTP 400** and no model is called. |
| map | The lane becomes the calling team's model for that lane, e.g. `search`: fast = `gpt-oss-20b`, balanced = `gemini-3.6-flash`, reasoning = `gpt-oss-120b`. It is always one of the team's allowed models. |
| call | LiteLLM calls that model as usual (retries, cache, budget, rate limits), billed to the team's key. **Lane fallbacks** as in the upstream bundled LiteLLM: if the lane's model fails (after its own provider fallback, e.g. Groq → OpenRouter), the request steps one lane down within the team (reasoning → balanced → fast); a request too long for the fast lane goes up to balanced. Recorded as `lane_fallback`, with the model that answered. |
| record | After the call, the hook writes one row to `autorouter.decisions`: decision, lane, model, tokens, real cost, baseline cost and the saving. A failed attempt that LiteLLM retries or falls back from is not a failure; the row records the final outcome. |

Requests for any other model pass through untouched.

## Savings

```
saved_usd = baseline_cost_usd - cost_usd
baseline_cost_usd = the SAME prompt + completion tokens priced on the baseline model
```

`settings.savings_baseline` picks the baseline:

| Value | Baseline |
|---|---|
| `costliest_lane` (default) | the most expensive of the team's lane models for this request's tokens: what the team would pay if it sent everything to its priciest model |
| `strongest_lane` | the team's `reasoning` lane model (can give a negative saving when the balanced lane costs more) |
| a model name | one fixed model for everyone |

Prices come from LiteLLM's bundled price list (`litellm.cost_per_token` on the model's route), or
from the `input_cost_per_token` / `output_cost_per_token` overrides in `config/models.yaml`.

No saving is claimed for cache hits (that saving belongs to the cache), for failed calls, for
blocked requests, or when a price is unknown. A stronger model usually writes longer answers and
uses more reasoning tokens, so the real saving is likely somewhat **larger** than shown.

## How it matches the vLLMSemanticRouter project

| Upstream | Here |
|---|---|
| `router/` (Dockerfile, `config.yaml`, entrypoint, readiness, probes) | `gateway/hooks/autorouter/router/`, files identical; the same pinned `vllm-sr` image (`images.router`) |
| `make validate-router` (the pinned binary checks `config.yaml`) | runs **in the Router image build**: an invalid policy fails `.\run.ps1` |
| Router container: non-root, read-only, no capabilities, `-gateway=extproc`, health `:8081/healthy`, model volume | the same (`gateway/hooks/autorouter/compose.yaml`) |
| Decision API on `127.0.0.1:8080`, name `router.smart-router.internal` | the same (`decision_api_port`, network alias), so upstream's demo / eval / smoke tools work against this Router |
| `integrations/litellm/smart_router_hook.py` | `smart_router.py`, unchanged except the module-level instance; runs inside the gateway hook pipeline |
| Hook env of the bundled LiteLLM (`SMART_ROUTER_TIMEOUT_S=60`, `KEEPALIVE=false`, `FAIL_MODE=open`, `ALLOW_HTTP`) | the same, from `config/hooks.yaml` settings |
| Bundled LiteLLM lane fallbacks (opus → sonnet → haiku, context haiku → sonnet) | per request, within each team's lane models (`lane_fallbacks`) |
| One model per lane (Bedrock Claude), one client key | per team lanes from `config/teams.yaml` (Groq / Gemini here), every team key; savings recorded for the admin |
| Router tests (`test_router_config`, `test_readiness`, `test_attack_check_switch`, hook tests) | `tests/autorouter/`, pointed at the merged paths, plus `tests/gateway/test_autorouter_wiring.py` for this stack's wiring |
| AWS (Terraform, ECS, ALB, WAF), `eval/`, `demo/` | not part of this local stack; archived next to this project as `vLLMSemanticRouter-main.zip` |

## Who sees what

| | Admin (Grafana main org, `GRAFANA_ADMIN_USER`) | A team (`team-<id>` login, its own Grafana org) | The calling app |
|---|---|---|---|
| Team spend, budget, keys, models | all teams (*LiteLLM - Cost*, *Autorouter*) | **its own team only** (*Team spend*) | – |
| Routing decisions, lanes, savings | yes: *Admin only / Autorouter - usage and savings* | **no** | no (unless `response_headers: true`) |
| Langfuse traces | all projects | its project: the answering model, no routing tags | – |

How it is enforced:

- `autorouter.decisions` is in its own schema. LiteLLM's DB user may only `INSERT` into it. Only
  `grafana_ro` (the admin org's datasource) reads it, through `reporting.autorouter_*`.
- Each team's Grafana datasource uses its own DB role `gf_team_<id>`. That role may read only
  `team_reporting.*`: views filtered to the role's own team, without tags and without autorouter
  data. `run test` checks that a team login is refused on `reporting.*` and `autorouter.*`.
- The team viewer logins are members of their own org only (removed from every other org on each
  provision), with the Viewer role. The main org is admin-only.
- The decision client's `smart-router*` tags and metadata are removed before the request goes on,
  so neither LiteLLM's spend logs nor the team's Langfuse project carry routing details.

## Configure

`config/hooks.yaml`:

```yaml
- name: autorouter
  module: autorouter
  enabled: true                 # false = no auto model, no Router, no autorouter code in the image
  fail_open: false
  settings:
    model: smart-router/auto
    lanes: { fast: gpt-oss-20b, balanced: gemini-3.6-flash, reasoning: gpt-oss-120b }
    teams_default: true         # teams without `autorouter:` get it
    fail_mode: open             # Router unavailable: open = fallback lane (no prompt-attack check) | closed = 503
    fallback_lane: balanced
    timeout_seconds: 60
    savings_baseline: costliest_lane
    response_headers: false
```

Further optional settings: `block_decisions`, `excerpt_tokens`, `long_context_tokens`,
`long_context_lane`, `max_prompt_bytes`, `attack_check_unavailable` (`allow` | `refuse`),
`router_ready_timeout`, `wait_minutes`. Their meaning is in the header of
`gateway/hooks/autorouter/smart_router.py`.

`config/teams.yaml`, per team:

```yaml
autorouter:
  enabled: true                               # false = this team cannot call smart-router/auto
  lanes: { balanced: qwen3.8-27b }            # only the team's own chat models
```

A lane that is not listed uses the hook's default model when the team may call it. Otherwise it
uses the closest lane the team has: fast tries fast, then balanced, then reasoning, and the other
lanes in the order that fits them. The runner prints the resolved lanes of every team (`note
autorouter: ...`).

Routing policy (which prompt goes to which lane): `gateway/hooks/autorouter/router/config.yaml`,
explained in [autorouter/routing-policy.md](autorouter/routing-policy.md) and
[autorouter/how-routing-decides.md](autorouter/how-routing-decides.md). Known limits:
[autorouter/known-issues.md](autorouter/known-issues.md).

Apply any change with `.\run.ps1`. It rebuilds the gateway image and the Router image, and
restarts what changed.

## Testing routing end to end

```powershell
.\run.ps1 test-routing
```

It sends every prompt in [`prompts/`](../prompts/README.md) (the Router's labelled probes plus gateway extras),
grouped by complexity (L1 trivial … L4 hard, L5 special: correction, image, long document, prompt
attack), with a temporary key of **each** team. For each request it reads the admin view and checks
four things:

- the lane matches the Router's decision (`router/config.yaml`)
- the model is the team's model for that lane
- the request is recorded with cost, baseline and saving (an answered request as `success`)
- prompt attacks are refused at $0

From each team's own Grafana login it checks that the team sees its answered requests under the
real models and cannot read the routing data. Decisions that differ from the probe's label are
reported as WARN with a per-complexity accuracy, because they are model-judged. Provider errors
(rate limits, expired keys) are reported apart from routing. To narrow a run, set these
environment variables first:

```powershell
$env:E2E_TEAMS = 'search'
$env:E2E_SKIP = 'long-document,image'
$env:E2E_MAX_TOKENS = '32'
```

## Resources and first start

| | |
|---|---|
| Memory | Router: about 7 GB for the decision model, limit 12 GB. Give Docker Desktop about **20 GB** with the autorouter on. |
| Disk | Router image plus the decision model (about 6.6 GB, volume `router-models`, downloaded once). |
| First start | The Router downloads its model from Hugging Face (TLS inspection: the same `certs/` bundle is used). The runner waits up to `wait_minutes`, then carries on. Until the model is loaded, `smart-router/auto` uses the fallback lane (`fail_mode: open`) or answers 503 (`closed`). |
| Latency | The CPU decision model takes about 1–12 s per request; the excerpt limits what it reads (`excerpt_tokens`, default 500). |

`.\run.ps1 logs router` shows the download and readiness. The decision API is published, as
upstream, on `127.0.0.1:8080`, and needs the bearer token `ROUTER_PREVIEW_TOKEN` from `.env`. Set
`decision_api_port: null` to keep it on the stack's Docker networks only.

## Files

```
gateway/hooks/autorouter/
├── __init__.py        HOOK = Autorouter
├── hook.py            runtime: decision -> team model, recording, savings, provision() (Router readiness)
├── smart_router.py    Smart Router decision client (vendored, unchanged except: no module-level instance)
├── store.py           batched, non-blocking Postgres writer (psycopg, LiteLLM's DATABASE_URL)
├── build.py           build time: auto model, team lanes, prices, Router service, SQL, admin dashboard
├── compose.yaml       the Router service (added to `docker compose` only while enabled)
├── compose.port.yaml  publishes the decision API on 127.0.0.1:8080 (settings.decision_api_port)
├── router/            Router image: Dockerfile, routing policy config.yaml, entrypoint, readiness, probes
├── sql/               autorouter.decisions + reporting.autorouter_* (admin views)
└── grafana/           "Autorouter - usage and savings (admin only)"
tests/autorouter/            offline: Smart Router client + Router config, readiness, attack switch
tests/gateway/               offline: the hook, build step, prompt files, wiring
tests/e2e/routing_e2e.py     live: prompts/ x every team (`run test-routing`)
```

The AWS deployment (Terraform), the evaluation suite and the demo page of the Smart Router
project are not part of this local stack. The original project is archived next to this folder as
`vLLMSemanticRouter-main.zip`.
