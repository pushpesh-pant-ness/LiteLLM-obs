# Operations

Watching the gateway, testing it, and keeping it safe.

## Observability

| Where | Who | What |
|---|---|---|
| Langfuse, one project per team | admin; each team its project | Every request: model, prompt and answer (masked for `redact_content` teams), tokens, cost, latency, errors. Tags `team:<id>`, `org:<id>` and the key's tags; `metadata.session_id` groups a conversation. |
| Grafana *LiteLLM - Live* | admin | Prometheus: requests, errors, latency, tokens, per model / team / replica. |
| Grafana *LiteLLM - Cost* | admin | Spend by org, team, key, model, `cc:` / `proj:` tag, monthly finance export, drill-down to the Langfuse session. |
| Grafana *Admin only / Autorouter* | admin | Per request for `smart-router/auto`: decision, lane, model, cost, baseline, saving, lane fallback; per team: total spend, autorouter spend, saved, saved %, budget; lane / decision mix, blocked attacks, Router fallbacks, decision latency. |
| Grafana *Team spend* (org per team) | that team | Its spend this budget period vs budget, daily spend by model, requests by key, recent requests. |
| `.\run.ps1 logs litellm` | admin | One `gateway.request {...}` JSON line per request (team, key, model, tokens, cost, latency, cache hit, status; never prompt text). |
| `.\run.ps1 logs router`, Router metrics on `:9190` (inside the container) | admin | Router start-up, model download, decision counts per route. |

Prompt text is never stored in Postgres (`store_prompts_in_spend_logs: false`). Grafana reads only
the `reporting` views (admin) or `team_reporting` views (teams), never LiteLLM's tables or keys.
Prometheus scrapes with a key that may call only `/metrics`.

## Testing

| Suite | Command | Needs | Checks |
|---|---|---|---|
| Offline | `.\run.ps1 test-unit` | Docker only | `tests/gateway` (hooks, build step, prompt files, wiring) and `tests/autorouter` (the Smart Router client, Router config schema, readiness, attack-check switch) |
| Self-test | `.\run.ps1 test` | running stack | gateway, hooks, team keys and models, cache isolation, limits, budgets, Langfuse per team, Prometheus, spend, autorouter recording, Grafana team isolation |
| Routing | `.\run.ps1 test-routing` | running stack | every prompt of `prompts/` sent by every team: decision, lane, team model, cost / baseline / saving, what each team sees |

`run test` checks, in order:

- every replica ready, every enabled model served, the hook pipeline active
- each fixed team key sees exactly its team's models; allowed models answer, others are refused
- a repeated request is a cache hit, while the same request from another team is not
- the rpm limit holds across replicas; a spent budget blocks
- each team's trace lands in its own Langfuse project, redacted for `contracts`
- `smart-router/auto` answers with one of the team's lane models, recorded with cost, baseline and
  saving; prompt attacks are refused; no routing tags in the team's trace
- each team login is a Viewer in its own Grafana org only, cannot find or open the autorouter
  dashboard, and its datasource sees only its team and is refused on `reporting.*` / `autorouter.*`
- Prometheus scrapes every replica; spend is booked per team

`run test-routing` options (set as environment variables first): `E2E_TEAMS` (e.g. `search`),
`E2E_SKIP` (prompt ids), `E2E_MAX_TOKENS` (default 64), `E2E_PAUSE` (seconds between calls,
default 2). Each request bypasses the response cache and carries its own `x-litellm-call-id`.
Prompt format: [prompts/README.md](../prompts/README.md).

Provider problems are reported apart from gateway problems: an expired key, a quota or a rate
limit (HTTP 429) is the provider's, and the routing is still checked from the recorded decision.

**Last run (2026-11-30, LiteLLM 1.111.0):** `test-unit` 394 passed; `test` 77 passed, 4 failed,
all provider-side (the OpenRouter key has expired; Gemini's free tier allows 20 requests a day);
`test-routing` 66 passed, 0 failed, Router decisions as labelled 54 of 57.

## Security notes

- Published ports bind to `127.0.0.1`. For `bind: 0.0.0.0`, put TLS in front and set `public_host`.
- Databases and queues sit on an `internal` Docker network: no host port, no internet.
- The Router's decision API needs `ROUTER_PREVIEW_TOKEN`; it holds no provider or LiteLLM keys and
  never calls a model.
- `.env`, `.build/` and `.state/` hold secrets and are git-ignored. Never commit them.
- Corporate TLS inspection (Netskope): put the root CA in `certs/`; the runner builds
  `certs/ca-bundle.pem` for LiteLLM and the Router. See [certs/README.md](../certs/README.md).
- Image tags: `config/stack.yaml`. `images.pull: always` pulls the latest patch of each release
  line; `images.lock` records the digests in use (send it for clearance, then pin the tags and
  switch to `missing` or `never`). The Router base image is pinned by tag and digest.

## History

Earlier versions of this repository held an "attach mode" stack for a production LiteLLM
Enterprise (per-team Grafana orgs, Postgres replica, Alertmanager, backups) and later a
`standalone/` folder. Both are in git history (`c892f04` and earlier). The autorouter was merged
from the Smart Router project (vLLMSemanticRouter); the original project, including its AWS
deployment and evaluation suite, is archived next to this folder as `vLLMSemanticRouter-main.zip`.
