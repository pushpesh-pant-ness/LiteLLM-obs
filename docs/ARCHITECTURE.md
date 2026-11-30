# Architecture

How the gateway is put together, what happens to one request, and what `.\run.ps1` builds.
Details per part: [CONFIGURATION.md](CONFIGURATION.md), [AUTOROUTER.md](AUTOROUTER.md),
[HOOKS.md](HOOKS.md), [OPERATIONS.md](OPERATIONS.md).

## Components

```
Apps ──► LiteLLM ×2 (:4000, :4001) ──────────────────────────────────────► Groq · Gemini · OpenRouter
          │  hook pipeline: observability ► autorouter ► cache-isolation ► (your hooks)
          │                                  └─► router   vLLM Semantic Router: which lane? (local, CPU, :8080)
          ├─ postgres      keys, teams, budgets, spend logs ───────────► Grafana "Cost" (admin)
          │                autorouter.decisions (cost, baseline, saved) ─► Grafana "Autorouter" (admin only)
          │                team_reporting (per-team roles) ────────────► Grafana org per team ("Team spend")
          ├─ redis-state   rate limits, budgets, cooldowns, spend buffer (shared by replicas)
          ├─ redis-cache   response cache, one namespace per team
          ├─ prometheus    metrics ──────────────────────────────────────► Grafana "Live" (admin)
          └─ langfuse      traces, one project per team (+ worker, langfuse-db, clickhouse,
                           langfuse-redis, local-s3)
```

| Part | Where it lives | Role |
|---|---|---|
| LiteLLM (gateway image) | `gateway/` | One OpenAI-compatible endpoint; keys, budgets, retries, fallbacks, spend. Runs the hook pipeline. |
| Hook pipeline | `gateway/hooks/` | Small classes that see every request, in the order of `config/hooks.yaml`. Only enabled hooks are baked into the image. |
| observability hook | `gateway/hooks/observability.py` | Team / org tags, Langfuse trace routing (one project per team), redaction, one log line per request. |
| autorouter hook | `gateway/hooks/autorouter/` | Routes `smart-router/auto` with the Router to the team's model for the chosen lane; records cost and saving for the admin. |
| cache-isolation hook | `gateway/hooks/cache_isolation.py` | One response-cache namespace per team. |
| Router | `gateway/hooks/autorouter/router/` | The vLLM Semantic Router with the Smart Router policy. Only decides; never calls a model. |
| Postgres, Redis ×2, Prometheus, Grafana, Langfuse | `services/`, `compose.yaml` | Storage, state, cache, metrics, dashboards, traces. |

## One request, step by step

Example: the search team sends `"model": "smart-router/auto"` with "Prove that there are
infinitely many prime numbers".

| # | Step | What happens |
|---|---|---|
| 1 | App → LiteLLM | `POST /v1/chat/completions`, team key, `model: smart-router/auto`. |
| 2 | Auth | LiteLLM checks the key, the team's access to `smart-router/auto`, budget and rate limit. A failure stops here. |
| 3 | observability hook | Adds `team:search`, `org:aixoffice`, the trace name and user; masks prompts in Langfuse for redacted teams. |
| 4 | autorouter hook | Checks the request can be routed (chat, ≤ 8 MiB, no client fallbacks), sends the Router an excerpt (~500 tokens) of the messages with its token. |
| 5 | Router (~2 s on CPU) | The decision model scores task, difficulty, prompt attack, correction, image, length; the policy picks the highest-priority route: here `deep-reasoning` → lane reasoning. A prompt attack ends here with HTTP 400. |
| 6 | Lane → team model | Reasoning for search = `gpt-oss-120b`. The hook sets the model, adds the lane fallbacks (provider fallback first, then one lane down; a too-long fast request goes up to balanced) and removes its routing notes from the request. |
| 7 | cache-isolation hook | Cache namespace `gw:team:<team id>`. |
| 8 | Cache / provider | A cached answer (same team, same request, < 1 h) costs nothing; otherwise LiteLLM calls Groq, with retries and the fallbacks. |
| 9 | Answer | Back to the app (`model` field stays `smart-router/auto`). |
| 10 | Logging | Spend log + team budget (model `gpt-oss-120b`), Langfuse trace in the team's project (no routing tags), Prometheus metrics, and the autorouter's admin row: decision, lane, model, cost, baseline cost on the team's costliest lane model, saving. |

| Case | Result |
|---|---|
| Prompt attack | HTTP 400 at step 5, no model called, recorded as blocked |
| Router down | Fallback lane, unchecked (`fail_mode: open`) or HTTP 503 (`closed`) |
| Lane model fails | Next lane down answers; recorded as a lane fallback |
| Any other model name | The autorouter does nothing |
| Cache hit | $0, no saving claimed |

## Who sees what

| Who | Where | Sees |
|---|---|---|
| Admin | Grafana main org, LiteLLM UI, Langfuse (all projects), Prometheus | Everything, including *Admin only / Autorouter*: decisions, lanes, cost, baseline, saving per team |
| A team | Grafana login `team-<id>` (own org), its Langfuse project | Its own spend, budget, keys and requests per real model; nothing of other teams, no routing or savings |
| An app | API responses | The answer; no routing details (`response_headers: false`) |

Enforced in the database (per-team role `gf_team_<id>` reads only `team_reporting.*`, filtered to its
team; `autorouter.decisions` is readable only by the admin datasource) and in Grafana (team logins
are Viewers in their own org only). `.\run.ps1 test` checks both.

## Build and run pipeline

```
Configure ─► Render ─► Build images ─► Start ─► Health ─► Provision ─► Verify ─► Observe
config/,     .build/   gateway image   compose  services  teams, keys, test-unit, Grafana,
.env                   + Router image  up       ready     Langfuse,    test,      Langfuse
                                                          Grafana orgs test-routing
```

| Stage | Command / file | What it does |
|---|---|---|
| Configure | `config/*.yaml`, `.env` | Everything you edit. |
| Render | `tools/render.py` (step 1 of `.\run.ps1`) | Validates config and `.env`, fills generated secrets, runs the build step of every enabled hook (`gateway/hooks/<module>/build.py`), writes `.build/`. |
| Build images | step 2 | Pulls base images; builds `llm-gateway-litellm:local` with ONLY the enabled hooks; builds the Router image and validates its policy with the Router binary. |
| Start | step 3 | `docker compose up` with `compose.yaml` + the compose files of enabled hooks. |
| Health | step 4 | Waits for each LiteLLM replica, Langfuse, Grafana, Prometheus, db-setup; up to 5 min for the Router. |
| Provision | step 5, `tools/provision.py` | LiteLLM teams and keys, Langfuse project per team, Grafana org + viewer per team, metrics key, each hook's `provision()`. |
| Verify | `.\run.ps1 test-unit`, `test`, `test-routing` | Offline tests; live self-test; routing of `prompts/` by every team. |
| Observe | Grafana, Langfuse, Prometheus | [OPERATIONS.md](OPERATIONS.md#observability). |

A hook takes part in the build only while it is enabled: the autorouter adds its model, team
grants, Router service, image, SQL and admin dashboard through its `build.py`. Turn it off and
re-run, and none of these exist.
