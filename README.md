# LLM Gateway (LiteLLM + observability + autorouter)

A self-contained Docker Compose LLM gateway for one organisation: one OpenAI-compatible endpoint
in front of Groq, Gemini and OpenRouter, with fixed teams, per-team budgets and keys, a response
cache, and full observability (Langfuse traces per team, Prometheus metrics, Grafana dashboards).

Requests run through a **hook pipeline**: observability is the core, and the **autorouter** (the
vLLM Semantic Router, merged from the Smart Router project) is a hook that sends each request to
the cheapest of the team's models that can answer it well. Only enabled hooks are baked into the
gateway's LiteLLM image.

**Who sees what:** the admin sees every team's spend and the autorouter's usage and savings. Each
team gets its own Grafana login showing only its own spend, never routing or savings data.

How it fits together, and what happens to one request: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
All data stays on local Docker volumes.

## Requirements

| What | Needed | Notes |
|---|---|---|
| Docker | Docker Desktop or Docker Engine with **Compose v2** | Must be running before you start. |
| Memory for Docker | **8 GB**, **20 GB with the autorouter** | The Router's decision model needs about 7 GB (limit 12 GB). Docker Desktop: *Settings > Resources*. On a small machine, set `enabled: false` for `autorouter` in `config/hooks.yaml`. |
| Disk | about **12 GB**, **+15 GB with the autorouter** | Images about 10 GB; the Router image and its 6.6 GB decision model (downloaded once). |
| Shell | PowerShell 5.1+ / 7, **or** bash (Git Bash, Linux, macOS) | `run.ps1` and `run.sh` do the same thing. |
| Free ports | 4000, 4001, 3000, 3001, 9090, 8080 | Change them in `config/ports.yaml` / `config/hooks.yaml`. |
| Network | `ghcr.io`, Docker Hub, Hugging Face (first Router start), the provider APIs | Behind TLS inspection (Netskope): [certs/README.md](certs/README.md). |
| Provider keys | At least one of Groq, Gemini, OpenRouter | Without any key only the free `selftest-mock` model works. |
| Python | **Not needed** | Every tool and test runs in containers. |

## Quick start

1. **Open the folder.** Every command runs from here.

   ```powershell
   cd "<path>\llm-gateway"
   ```

2. **Corporate network only:** put the corporate root CA at `certs/corp-root-ca.pem` and the
   intermediate at `certs/corp-intermediate-ca.pem` ([certs/README.md](certs/README.md)).

3. **Credentials.** Copy the template (or let the first run do it), then set at least one
   provider key: `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`. Leave everything marked
   *(auto)* empty: it is generated. Details: [docs/CONFIGURATION.md](docs/CONFIGURATION.md#env-all-credentials-in-one-place).

   ```powershell
   Copy-Item .env.example .env
   ```

4. **Build and run.** Safe to re-run any time; re-running applies every change. The first run
   takes 5–10 minutes (images) plus the Router's one-time model download.

   ```powershell
   .\run.ps1
   ```

5. **Check it.**

   ```powershell
   .\run.ps1 test
   ```

6. **Open the UIs and hand out team keys** (logins are in `.env`):

   | URL | What | Login |
   |---|---|---|
   | http://localhost:4000 | OpenAI-compatible API (replica 2: `:4001`) | `Bearer <KEY_TEAM_KEY>` (apps), `LITELLM_MASTER_KEY` (admin) |
   | http://localhost:4000/ui | LiteLLM admin UI | `LITELLM_UI_USERNAME` / `LITELLM_UI_PASSWORD` |
   | http://localhost:3001 | Grafana admin: *Live*, *Cost*, *Admin only / Autorouter* | `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` |
   | http://localhost:3001 | Grafana per team: *Team spend* | `team-<id>` / `GRAFANA_TEAM_<ID>_PASSWORD` |
   | http://localhost:3000 | Langfuse: one project per team | `LANGFUSE_ADMIN_EMAIL` / `LANGFUSE_ADMIN_PASSWORD` |
   | http://localhost:9090 | Prometheus | – |

   Each app gets its team's key, e.g. `KEY_SEARCH_CHATBOT_PROD`. Never hand out `LITELLM_MASTER_KEY`.

7. **Call it** from any OpenAI SDK: base URL `http://localhost:4000`, a team key, and either a
   model name (`gpt-oss-20b`, …) or `smart-router/auto` to let the autorouter choose.

   ```python
   from openai import OpenAI

   client = OpenAI(base_url="http://localhost:4000", api_key="<KEY_SEARCH_CHATBOT_PROD from .env>")
   chat = client.chat.completions.create(
       model="smart-router/auto",                     # or e.g. "gpt-oss-20b"
       messages=[{"role": "user", "content": "Prove that the square root of 2 is irrational."}],
       extra_body={"metadata": {"session_id": "my-conversation-1"}},   # groups the trace in Langfuse
   )
   print(chat.choices[0].message.content)
   ```

## Pipeline

```
Configure ─► Render ─► Build images ─► Start ─► Health ─► Provision ─► Verify ─► Observe
```

`.\run.ps1` runs Render to Provision; Verify is the three test commands. What each stage does:
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#build-and-run-pipeline).

## Commands

| Command | What |
|---|---|
| `.\run.ps1` | Build and run end to end (idempotent). |
| `.\run.ps1 test-unit` | Offline tests (`tests/gateway`, `tests/autorouter`); no stack needed. |
| `.\run.ps1 test` | Self-test of the running stack with temporary keys (one small real call per model). |
| `.\run.ps1 test-routing` | Autorouter end to end: every prompt in `prompts/` sent by every team ([prompts/README.md](prompts/README.md)). |
| `.\run.ps1 provision` | Re-apply `teams.yaml` and hook setup without restarting. |
| `.\run.ps1 render` | Validate `config/` and regenerate `.build/` only. |
| `.\run.ps1 status` / `logs [service]` | Container states / follow logs. |
| `.\run.ps1 compose <args>` | Any `docker compose` command with the generated env. |
| `.\run.ps1 pull` | Pull the images of `stack.yaml` (writes `images.lock`). |
| `.\run.ps1 down` | Stop and keep data. Delete everything: `.\run.ps1 compose down -v` (cannot be undone). |

Same commands with `./run.sh`. If PowerShell blocks scripts: `powershell -ExecutionPolicy Bypass -File .\run.ps1`.

## Making changes

Edit, then run `.\run.ps1` again.

| You want to... | Edit |
|---|---|
| add or replace a provider key, rotate a team key | `.env` |
| add a team or key, change budgets / limits / models | `config/teams.yaml` (new keys appear in `.env`) |
| add a model | `config/models.yaml`, then list it in a team |
| turn the autorouter on / off, change lanes or savings baseline | `config/hooks.yaml` (`autorouter`), per team `config/teams.yaml` (`autorouter:`) |
| change the routing policy | `gateway/hooks/autorouter/router/config.yaml` ([routing policy](docs/autorouter/routing-policy.md)) |
| add a routing test prompt | `prompts/L<n>-*.yaml`, then `.\run.ps1 test-routing` |
| add a hook | `gateway/hooks/<module>.py` + `config/hooks.yaml` ([docs/HOOKS.md](docs/HOOKS.md)) |
| change a port | `config/ports.yaml` |

## Project layout

```
llm-gateway/
├── run.ps1 / run.sh        the runner: build + run, tests, provision, logs, down
├── compose.yaml            core services, networks, volumes (hooks add their own compose files)
├── .env.example            template of .env (all credentials; .env itself is git-ignored)
├── config/                 what you edit: stack, ports, models, teams, hooks
├── gateway/                what runs inside LiteLLM (baked into llm-gateway-litellm:local)
│   ├── Dockerfile, entrypoint.py, litellm.base.yaml
│   └── hooks/              base.py, pipeline.py, observability.py, cache_isolation.py, _template.py
│       └── autorouter/     hook, Router client, writer, build step, Router service (router/,
│                           compose*.yaml), SQL, admin dashboard
├── services/               postgres (init, reporting + team views), grafana, prometheus, local-s3
├── prompts/                routing test prompts, one YAML file per complexity level
├── tools/                  run by the runner in containers: render, provision, langfuse_admin, certs helpers
├── tests/
│   ├── gateway/            offline: hooks, build step, prompt files, wiring
│   ├── autorouter/         offline: Smart Router client, Router config / readiness / attack switch
│   └── e2e/                live: selftest.py (`run test`), routing_e2e.py (`run test-routing`)
├── docs/                   ARCHITECTURE, CONFIGURATION, AUTOROUTER, HOOKS, OPERATIONS; autorouter/ = routing policy
├── certs/                  corporate CA (git-ignored *.pem)
└── images.lock             image digests in use (written by every run, for the security review)

Generated, git-ignored:  .env   .build/ (rendered config, secrets)   .state/ (Langfuse team keys)
```

## Documentation

| Doc | Read it for |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | components, the flow of one request, who sees what, the build pipeline |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | every config file and `.env` variable, models, teams, ports |
| [docs/AUTOROUTER.md](docs/AUTOROUTER.md) | routing, lanes, savings, admin-only visibility, how it matches the Smart Router project |
| [docs/HOOKS.md](docs/HOOKS.md) | writing a hook, build-time contributions |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | dashboards, the three test suites, security notes |
| [docs/autorouter/](docs/autorouter/routing-policy.md) | the routing policy in depth, known issues, glossary |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `configuration problems - nothing started` | The message names the file and field; fix it and re-run. |
| `models skipped: ... (set GROQ_API_KEY in .env)` | Add the key to `.env`, re-run. |
| Provider calls fail with `certificate verify failed` | TLS inspection: [certs/README.md](certs/README.md). |
| A test line says `API key expired` or HTTP 429 | The provider's key or quota, not the gateway: replace the key or wait for the quota. |
| `note router not ready after 5 min` | First start: the Router is downloading its model (`.\run.ps1 logs router`). Until then `smart-router/auto` uses the fallback lane. |
| Router exits, or is killed for memory | Give Docker about 20 GB, or disable the `autorouter` hook. |
| Langfuse step fails with "admin login failed" | The password was changed in the Langfuse UI; put the new one in `.env` (`LANGFUSE_ADMIN_PASSWORD`). |
| Langfuse step fails after a Langfuse upgrade | Create the team's project and an API key in the UI, add them to `.state/state.json` under `langfuse_projects.<team>`, re-run. |
| Team login sees an empty dashboard | No traffic for that team in the time range yet, or run `.\run.ps1 provision`. |
| Port already in use | Change it in `config/ports.yaml`, re-run. |
