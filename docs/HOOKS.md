# Hooks

Hooks are small Python classes that see, and may change, every request the gateway handles.
Observability is the first hook. Routing, prompt compression, guardrails or custom logging are
added the same way, without touching LiteLLM's config or `compose.yaml`.

## How it fits together

```
config/hooks.yaml ──(run.ps1: tools/render.py)──► .build/hooks.json
                                              ├─► .build/litellm-image/  entrypoint + framework + ENABLED hooks
                                              │     └─(run.ps1: compose build)──► llm-gateway-litellm:local
                                              │                                   /etc/litellm/gateway/, /etc/litellm/hooks.json
                                              ├─► build.py of each enabled package hook (models, services, SQL, dashboards)
                                              └─► .build/litellm.yaml: callbacks: [..., gateway.entrypoint.pipeline]

request ─► LiteLLM auth (key, team, model access, budget, rpm)
        ─► pipeline.pre_call      hook 1 ► hook 2 ► ...   (may change model, messages, metadata)
        ─► cache lookup / provider call (router: retries, fallbacks)
        ─► pipeline.post_call     hook 1 ► hook 2 ► ...   (may replace the response)
        ─► response headers       x-gateway-hooks + headers hooks add
        ─► logging                log_success / log_failure (cost, tokens, cache hit known)
```

`gateway/entrypoint.py` is the only thing LiteLLM loads. It builds a `HookPipeline`
(`gateway/hooks/pipeline.py`), a LiteLLM `CustomLogger`, from the rendered hook list, and the
pipeline calls each enabled hook in the order of `config/hooks.yaml`.

**Hooks are baked into the image at build time.** The LiteLLM containers run
`llm-gateway-litellm:local`, which the runner builds on every run from `images.litellm` and
`gateway/Dockerfile`. Its build context holds the entrypoint, the hook framework (`__init__.py`,
`base.py`, `pipeline.py`) and **only the enabled hooks**, so a disabled hook's code is not in the
image at all. Hook code is not mounted: change a hook, then re-run `.\run.ps1`. The image label
`gateway.hooks` names the hooks it contains:
`docker image inspect llm-gateway-litellm:local --format '{{index .Config.Labels "gateway.hooks"}}'`.

## Writing a hook

1. Copy `gateway/hooks/_template.py` to `gateway/hooks/<module>.py`.
2. Subclass `Hook`, override what you need, and end the file with `HOOK = YourClass`.
3. Add it to `config/hooks.yaml`:

   ```yaml
   - name: prompt-compression
     module: prompt_compression
     enabled: true
     fail_open: true
     settings: { min_chars: 16000, keep_last_messages: 4 }
   ```

4. Re-run `.\run.ps1`. It validates the entry (the module must exist), regenerates the config and
   restarts LiteLLM. The `x-gateway-hooks` response header now includes the new hook.

### Methods

| Method | When | Return |
|---|---|---|
| `async pre_call(ctx, data)` | after auth, before cache / provider | `None` (changed `data` in place) or a new dict; raise `fastapi.HTTPException` to refuse |
| `async post_call(ctx, data, response)` | after a successful call | `None` or a replacement response |
| `async on_error(ctx, data, exception)` | after a failed call | – |
| `async response_headers(ctx, data, response)` | before the response is sent | dict of extra headers or `None` |
| `async log_success(log, kwargs)` / `log_failure(...)` | after logging (cost, tokens, cache hit) | – |
| `classmethod provision(ctx, settings)` | on `run provision` / every run, in the provision tool | – |

`ctx` (`RequestContext`) has `team_id`, `team_alias`, `team_metadata` (org, observability, ... set
from `teams.yaml`), `org`, `key_alias`, `key_hash`, `key_metadata`, `user_id`, `call_type`,
`model`, `auth` (the raw LiteLLM `UserAPIKeyAuth`) and `metadata(data)`. That last one returns the
request's metadata dict, where tags, trace fields and the cache namespace go.

`log` is LiteLLM's `StandardLoggingPayload`: `model_group`, `response_cost`, `prompt_tokens`,
`completion_tokens`, `cache_hit`, `metadata.user_api_key_team_alias`, and so on.

Provisioning `ctx` (`tools/provision.py: ProvisionContext`) has `teams` (resolved, with LiteLLM
`team_id`), `org`, `litellm(method, path, body, ok=...)`, `langfuse_admin()`,
`update_team_metadata(team_id, patch)`, `state` + `save_state()` (persisted in `.state/state.json`)
and `say(msg)`.

### Error policy (`fail_open`)

| Raised in a hook | `fail_open: true` | `fail_open: false` |
|---|---|---|
| `fastapi.HTTPException` | request refused with that status (deliberate) | same |
| any other exception | logged, request continues without the hook | request fails (HTTP 500) |

Use `fail_open: false` for anything that protects data or policy: guardrails, cache isolation,
redaction. Errors in logging stages are always logged and ignored.

### Rules of thumb

- **Model access is checked before hooks run.** A hook that changes `data["model"]`, such as an
  autorouter, must itself pick only from the caller's allowed models:
  `ctx.auth.team_models` (empty = all). The template shows this.
- Keep `pre_call` fast: it adds latency to every request. Do network calls in `log_*`.
- Put per-team switches in `teams.yaml` team metadata (as `observability.redact_content` does)
  and read them from `ctx.team_metadata`, so no restart is needed when only a team changes.
- Never log prompt text from a hook; Langfuse already holds it, and masks it for redacted teams.
- Order matters between hooks that change the same field. The cache key is computed after ALL
  `pre_call` hooks, so it always reflects the final (e.g. compressed or rerouted) request.

## Built-in hooks

| Hook | Runtime | Provisioning |
|---|---|---|
| `observability` | Tags `team:<id>` / `org:<id>`, trace name and user, `mask_input` / `mask_output` for `redact_content` teams, one `gateway.request` JSON log line per request. Enables LiteLLM's `prometheus` + `langfuse` integrations through its `litellm:` block. | Langfuse project + API key per team, LiteLLM team callback so the team's traces go to its project (`per_team_projects`). |
| `autorouter` | Package hook (`gateway/hooks/autorouter/`). Routes `smart-router/auto` with the bundled Smart Router to the calling team's model for the chosen lane, refuses prompt attacks, and records cost, baseline and saving per request (admin only). See [AUTOROUTER.md](AUTOROUTER.md). | Reports whether the Router has loaded its model. Build time: auto model, team lanes, Router service, SQL, admin dashboard. |
| `cache-isolation` | Sets the cache namespace `gw:team:<team id>` (or `key:` / `global`), overriding anything the client sends. | – |

## Package hooks and build-time contributions

A hook can be a package, `gateway/hooks/<module>/__init__.py` setting `HOOK`, instead of a single
file. Its top-level `.py` files go into the image. Everything else stays in the repository: a
`build.py`, sub-folders (a service's Dockerfile, SQL, dashboards) and tests.

`build.py` defines `build(ctx)`. `tools/render.py` runs it at build time, **only while the hook is
enabled**, so whatever it adds disappears when the hook is turned off. It must not import LiteLLM
(render stays fast). `ctx` is `BuildContext` in `tools/render.py`:

| Call | Effect |
|---|---|
| `ctx.settings` | the hook's settings; changes are written to `hooks.json` (e.g. resolved per-team values) |
| `ctx.models`, `ctx.teams`, `ctx.team_config(id)`, `ctx.env`, `ctx.ca_bundle` | the resolved catalog and teams, the raw `teams.yaml` entry, `.env`, corporate CA in use |
| `ctx.add_model(name, mode, deployments)`, `ctx.grant(team_id, model)` | add a LiteLLM model; allow a team a model |
| `ctx.compose_file(path)` | an extra compose file with the services the hook needs (paths relative to the project folder) |
| `ctx.image(key)` | pull `images.<key>` of `config/stack.yaml` |
| `ctx.wait_for(service, minutes, note)` | the runner waits for the service to be healthy (a note, not a failure, if it is not) |
| `ctx.litellm_env[name] = value`, `ctx.write_build_file(name, text)` | LiteLLM container environment; a file in `.build/` (e.g. a service's `env_file`) |
| `ctx.sql(path)` | SQL run by db-setup as `postgres`, after the core SQL |
| `ctx.admin_dashboard(path)` | a Grafana dashboard in the admin org only (folder *Admin only*) |
| `ctx.error(msg)`, `ctx.note(msg)` | a configuration problem (nothing starts) / a line in the run summary |

The autorouter (`gateway/hooks/autorouter/build.py`) uses all of them.

## Ideas for later hooks

| Hook | `pre_call` does |
|---|---|
| prompt-compression | summarise or trim old messages above a size threshold |
| pii-guard | detect / mask PII in `data["messages"]`; `fail_open: false` |
| request-quota | per-user quotas from `data["user"]` on top of key limits |
