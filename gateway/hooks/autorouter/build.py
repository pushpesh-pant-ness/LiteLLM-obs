"""Autorouter hook, build time: what the hook adds to the stack while it is enabled.

tools/render.py calls build(ctx) for every ENABLED hook that has a build.py (see docs/HOOKS.md,
"Build-time contributions"). Disable the hook and none of this exists: no auto model, no Router
container, no autorouter code in the LiteLLM image, no admin dashboard.

  model      `smart-router/auto` (settings.model): a $0 mock backstop deployment. The hook rewrites
             every request for it, so the backstop answers only if the hook were not loaded.
  teams      per team (config/teams.yaml `autorouter:`): allowed the auto model, and its lanes
             resolved to models the team may call -> hooks.json settings.teams
  prices     price source of every lane model (route + overrides) -> settings.prices (savings)
  router     the Router service (compose.yaml), its image (stack.yaml images.router), .build/router.env
  litellm    ROUTER_PREVIEW_TOKEN in the LiteLLM containers' environment
  admin      SQL (autorouter.decisions + reporting.autorouter_* views) and the admin-only
             Grafana dashboard "Autorouter"

No LiteLLM import here: render.py must stay fast.
"""

import os

HERE = os.path.dirname(os.path.abspath(__file__))
TIERS = ("fast", "balanced", "reasoning")
# Which lane to try when a team may not call the default model of a lane.
PREFERENCE = {"fast": ("fast", "balanced", "reasoning"),
              "balanced": ("balanced", "reasoning", "fast"),
              "reasoning": ("reasoning", "balanced", "fast")}
BASELINES = ("costliest_lane", "strongest_lane")
DECISION_URL = "http://router:8080/api/v1/routing/preview"
NOT_ROUTED = "smart-router/auto was not routed: the gateway's autorouter hook is not loaded."


def build(ctx):
    s = ctx.settings
    auto = str(s.setdefault("model", "smart-router/auto"))
    s.setdefault("decision_url", DECISION_URL)
    s.setdefault("fail_mode", "open")
    s.setdefault("fallback_lane", "balanced")
    s.setdefault("timeout_seconds", 60)
    s.setdefault("savings_baseline", "costliest_lane")
    s.setdefault("response_headers", False)

    if s["fail_mode"] not in ("open", "closed"):
        ctx.error(f"settings.fail_mode must be open | closed, got {s['fail_mode']!r}")
    if s["fallback_lane"] not in TIERS:
        ctx.error(f"settings.fallback_lane must be one of {', '.join(TIERS)}")
    if not isinstance(s["timeout_seconds"], (int, float)) or not 0 < s["timeout_seconds"] <= 60:
        ctx.error("settings.timeout_seconds must be a number 1..60")
    if auto in ctx.models:
        ctx.error(f"settings.model {auto!r} is also defined in config/models.yaml - pick another name")

    chat = {n for n, m in ctx.models.items() if m["mode"] == "chat" and not m["hidden"] and not m["internal"]}
    lanes = dict(s.get("lanes") or {})
    for tier in TIERS:
        if tier not in lanes:
            ctx.error(f"settings.lanes.{tier} is missing (a model of config/models.yaml)")
    for tier, model in lanes.items():
        if tier not in TIERS:
            ctx.error(f"settings.lanes: unknown lane {tier!r} (lanes: {', '.join(TIERS)})")
        elif model not in ctx.all_models:
            ctx.error(f"settings.lanes.{tier}: {model!r} is not a model of config/models.yaml")
        elif model not in chat:
            ctx.note(f"lane {tier}: {model} is not usable (no provider key, or not a chat model); teams use another lane's model")
    baseline = s["savings_baseline"]
    if baseline not in BASELINES and baseline not in chat:
        ctx.error(f"settings.savings_baseline must be {' | '.join(BASELINES)} or an enabled chat model, got {baseline!r}")

    # ---- per team
    default_on = bool(s.get("teams_default", True))
    team_settings, used = {}, set()
    for team in ctx.teams:
        cfg = ctx.team_config(team["id"]).get("autorouter")
        cfg = {"enabled": cfg} if isinstance(cfg, bool) else dict(cfg or {})
        if not cfg.get("enabled", default_on):
            continue
        allowed = [m for m in team["models"] if m in chat]
        if not allowed:
            ctx.note(f"team {team['id']}: autorouter off (no chat model)")
            continue
        overrides = dict(cfg.get("lanes") or {})
        resolved = {}
        for tier in TIERS:
            if tier in overrides:
                model = overrides[tier]
                if model not in allowed:
                    ctx.error(f"config/teams.yaml: team {team['id']}: autorouter.lanes.{tier} {model!r} "
                              f"is not one of the team's chat models ({', '.join(allowed)})")
                resolved[tier] = model
                continue
            pick = next((lanes.get(t) for t in PREFERENCE[tier] if lanes.get(t) in allowed), None)
            resolved[tier] = pick or allowed[0]
        for tier in overrides:
            if tier not in TIERS:
                ctx.error(f"config/teams.yaml: team {team['id']}: autorouter.lanes: unknown lane {tier!r}")
        team_settings[team["id"]] = {"lanes": resolved}
        used.update(resolved.values())
        ctx.grant(team["id"], auto)
        ctx.note(f"team {team['id']} lanes " + ", ".join(f"{t}={resolved[t]}" for t in TIERS))
    s["teams"] = team_settings
    # Calls without a team (admin / UI) use the default lanes, where usable.
    s["lanes"] = {t: (m if m in chat else next((lanes[x] for x in PREFERENCE[t] if lanes.get(x) in chat), m))
                  for t, m in lanes.items()}
    used.update(s["lanes"].values())
    if baseline not in BASELINES:
        used.add(baseline)

    # ---- prices of every model a request can go to (savings = baseline price - real price)
    prices = {}
    for model in sorted(m for m in used if m in ctx.models):
        dep = ctx.models[model]["deployments"][0]
        prices[model] = {"route": dep["model"], **{k: dep[k] for k in ("input_cost_per_token", "output_cost_per_token") if k in dep}}
    s["prices"] = prices
    # Each lane model's own provider fallbacks (models.yaml), kept ahead of the lane fallbacks the
    # hook sets per request (a per-request list replaces LiteLLM's router-level one).
    s.setdefault("lane_fallbacks", True)
    s["model_fallbacks"] = {m: list(ctx.models[m]["fallbacks"]) for m in sorted(used)
                            if m in ctx.models and ctx.models[m]["fallbacks"]}

    # ---- the auto model: a free backstop; real requests are rewritten by the hook
    ctx.add_model(auto, mode="chat", deployments=[{
        "provider": "mock", "model": "openai/gpt-4o-mini", "api_key": "not-used", "mock_response": NOT_ROUTED,
        "input_cost_per_token": 0.0, "output_cost_per_token": 0.0}])

    # ---- the Router service
    ctx.compose_file(os.path.join(HERE, "compose.yaml"))
    ctx.image("router")
    # Decision API on the host, like upstream (localhost:8080), for its demo / eval / smoke tools.
    # Bearer token required; bound to server.bind (127.0.0.1 by default). null = not published.
    port = s.get("decision_api_port", 8080)
    if port is not None and (not isinstance(port, int) or not 1 <= port <= 65535):
        ctx.error("settings.decision_api_port must be a port number or null")
    elif port is not None and port in ctx.ports.values():
        ctx.error(f"settings.decision_api_port {port} is already used in config/ports.yaml")
    elif port is not None:
        ctx.compose_file(os.path.join(HERE, "compose.port.yaml"))
        ctx.compose_env["ROUTER_DECISION_PORT"] = str(port)
    ctx.wait_for("router", minutes=int(s.get("wait_minutes", 5)),
                 note="first start downloads the decision model (~6.6 GB); until it is ready, "
                      "smart-router/auto uses the fallback lane" if s["fail_mode"] == "open" else
                      "first start downloads the decision model (~6.6 GB); until it is ready, smart-router/auto answers 503")
    token = ctx.env.get("ROUTER_PREVIEW_TOKEN", "")
    attack = str(s.get("attack_check_unavailable") or ("refuse" if s["fail_mode"] == "closed" else "allow"))
    if attack not in ("allow", "refuse"):
        ctx.error("settings.attack_check_unavailable must be allow | refuse")
    router_env = {"ROUTER_PREVIEW_TOKEN": token, "ROUTER_ATTACK_CHECK_UNAVAILABLE": attack,
                  "VLLM_SRUN_READY_TIMEOUT": str(s.get("router_ready_timeout", "30m"))}
    if ctx.env.get("HF_TOKEN"):
        router_env["HF_TOKEN"] = ctx.env["HF_TOKEN"]
    if ctx.ca_bundle:
        for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
            router_env[name] = "/certs/ca-bundle.pem"
    ctx.write_build_file("router.env", "# GENERATED by gateway/hooks/autorouter/build.py - contains secrets.\n"
                         + "".join(f"{k}={v}\n" for k, v in router_env.items()))
    ctx.litellm_env["ROUTER_PREVIEW_TOKEN"] = token

    # ---- admin-only reporting
    ctx.sql(os.path.join(HERE, "sql", "10-autorouter.sql"))
    ctx.admin_dashboard(os.path.join(HERE, "grafana", "autorouter.json"))
