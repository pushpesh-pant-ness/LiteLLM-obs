# Configuration

Everything you edit is in `config/` and `.env`. Apply any change with `.\run.ps1`: it validates
first and changes nothing when something is wrong.

| File | Change it when you want to... |
|---|---|
| `.env` | set provider keys, admin logins, rotate a team key |
| `config/teams.yaml` | rename the org, add / remove teams, change a team's models, budgets, rate limits, keys, autorouter lanes |
| `config/models.yaml` | add a model or provider route, change fallbacks or prices |
| `config/ports.yaml` | move a service to another port |
| `config/stack.yaml` | expose on the network (`bind: 0.0.0.0`), replicas, cache TTL, image tags / pull policy, team Grafana logins |
| `config/hooks.yaml` | turn hooks on / off, their order and settings (autorouter: [AUTOROUTER.md](AUTOROUTER.md#configure)) |

## `.env`: all credentials in one place

| Group | Variables | Notes |
|---|---|---|
| Providers | `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY` | A provider's models are added only when its key is set. |
| Admin logins | `LITELLM_UI_*`, `LITELLM_MASTER_KEY`, `GRAFANA_ADMIN_*`, `LANGFUSE_ADMIN_*` | Generated if empty. |
| Service secrets | Postgres, Redis, ClickHouse, Langfuse, local-s3, `ROUTER_PREVIEW_TOKEN` | Generated; *(fixed)* ones must not change after the first start. |
| Team keys | `KEY_<TEAM>_<KEY>` | One per key in `teams.yaml`, generated, **fixed**: the same value is loaded into LiteLLM on every run. Change it and re-run to rotate. |
| Team Grafana | `GRAFANA_TEAM_<TEAM>_PASSWORD`, `GRAFANA_TEAM_<TEAM>_DB_PASSWORD` | One pair per team: its viewer login and its read-only DB role. Generated. |

Rules: one `NAME=value` per line, no quotes, no spaces around `=`, comments on their own line,
no `'` or `$` in values. Never commit `.env` (git-ignored). Only provider keys and what enabled
hooks need reach the LiteLLM containers (`.build/litellm.env`).

## `config/models.yaml`: models

| Public name | Provider route | Mode | Fallback |
|---|---|---|---|
| `gemini-3.6-flash` | `gemini/gemini-3.6-flash` | chat | – |
| `gemini-embedding-001` | `gemini/gemini-embedding-001` | embedding | – |
| `gpt-oss-120b` | `groq/openai/gpt-oss-120b` | chat | `gpt-oss-120b-openrouter` |
| `gpt-oss-20b` | `groq/openai/gpt-oss-20b` | chat | `gpt-oss-20b-openrouter` |
| `qwen3.8-27b` | `groq/qwen/qwen3.8-27b` | chat | – |
| `gpt-oss-*-openrouter` | `openrouter/openai/gpt-oss-*` | chat (hidden, fallback only) | – |
| `selftest-mock` | mock (canned answer, no provider) | chat (internal, used by `run test`) | – |
| `smart-router/auto` | added by the autorouter hook ($0 backstop; the hook picks the real model) | chat | per request: lane fallbacks |

OpenRouter routes are not in LiteLLM's bundled price list, so `models.yaml` sets their price;
otherwise budgets would count them as $0. To add a model: add an entry, list it in a team, re-run.

## `config/teams.yaml`: the org and its fixed teams

| Team | Models | Budget | Team limits | Keys (budget / rpm / tpm) | Traces | Autorouter lanes (fast / balanced / reasoning) |
|---|---|---|---|---|---|---|
| `search` | gemini-3.6-flash, gemini-embedding-001, gpt-oss-120b, gpt-oss-20b | $500 / month | 600 rpm, 2M tpm | `search-chatbot-prod` ($400 / 120 / 200k), `search-chatbot-dev` ($25 / 20 / 20k) | full | gpt-oss-20b / gemini-3.6-flash / gpt-oss-120b |
| `ranking` | gemini-embedding-001, gpt-oss-20b, qwen3.8-27b | $200 / month | 300 rpm, 1M tpm | `ranking-reranker-prod` ($200 / 120 / 200k) | full | gpt-oss-20b / qwen3.8-27b / qwen3.8-27b |
| `contracts` | gemini-3.6-flash, qwen3.8-27b, gpt-oss-120b | $300 / month | 120 rpm, 500k tpm | `contracts-reviewer-prod` ($300 / 60 / 100k) | **redacted** | qwen3.8-27b / gemini-3.6-flash / gpt-oss-120b |

What each run does with this file:

- **LiteLLM**: one team per entry with its allowed models (plus their fallbacks, `selftest-mock`
  and `smart-router/auto`), budget, rpm/tpm and metadata. One key per entry, with the fixed secret
  from `.env`. A key can call only its team's models.
- **Langfuse**: one project per team, and the team's traces go there. Calls without a team go to
  the `gateway-default` project.
- **Grafana**: one org per team with a viewer login `team-<id>` and the *Team spend* dashboard,
  reading through a DB role that sees only that team (`stack.yaml > grafana.team_logins`).

Budgets reset on the 1st of the month (UTC). Rate limits count across all replicas. Removing an
entry deletes nothing; leftovers are reported.

## `config/ports.yaml`: port map

| Service | Port | Reachable from |
|---|---|---|
| litellm | 4000 (replica N: 4000+N-1) | host + Docker network |
| langfuse | 3000 | host + Docker network |
| grafana | 3001 | host + Docker network |
| prometheus | 9090 | host + Docker network |
| router (autorouter) | 8080 (`hooks.yaml > autorouter.settings.decision_api_port`) | host (token required) + Docker network |
| postgres | 5432 | internal network only |
| redis_state / redis_cache | 6379 / 6380 | internal network only |
| langfuse_db / langfuse_redis / langfuse_worker | 5433 / 6381 / 3030 | internal network only |
| local_s3 | 9100 | internal network only |
| clickhouse_http / _native | 8123 / 9000 | internal network only (fixed by the image) |

Each service listens on the same port inside Docker and, for the published ones, on the host,
bound to `server.bind` of `stack.yaml` (`127.0.0.1` by default). The runner rejects duplicate or
overlapping ports.

## Redis: state vs cache

| | `redis-state` | `redis-cache` |
|---|---|---|
| Holds | rpm/tpm counters, budgets between DB writes, cooldowns, spend-update buffer | cached responses (chat, embeddings, text completion) |
| Persistence | AOF (survives restarts) | none (starts cold) |
| Eviction | `volatile-lru`: the spend buffer is never dropped | `allkeys-lru`, `cache.max_memory` |

The cache is on by default (TTL 1 h). The cache-isolation hook gives every team its own namespace.
A client can skip the cache per request with `"cache": {"no-cache": true}`.

## `config/hooks.yaml`: the hook pipeline

| Hook | Default | Does |
|---|---|---|
| `observability` | on | tags, Langfuse trace routing per team, redaction, request log; Langfuse projects at provisioning |
| `autorouter` | on | routes `smart-router/auto` with the Router; admin-only usage and savings ([AUTOROUTER.md](AUTOROUTER.md)) |
| `cache-isolation` | on | per-team response-cache namespace |

Every response carries `x-gateway-hooks` with the hooks that ran. Writing a hook: [HOOKS.md](HOOKS.md).
