"""Autorouter runtime: route `smart-router/auto` with the Smart Router, per team, and record savings.

Per request for the auto model (default `smart-router/auto`):

  pre_call     the Smart Router decision client (smart_router.py) asks the bundled Router which
               lane fits (fast | balanced | reasoning) and refuses prompt attacks (HTTP 400).
               The lane is then mapped to the CALLING TEAM's model (lanes resolved at build time
               from config/teams.yaml, always within the team's allowed models), and
               data["model"] is set to it. Requests for any other model pass through untouched.
  log_success  the real cost (LiteLLM's response_cost) is compared with what the same tokens
               would have cost on the team's baseline model (settings.savings_baseline); one row
               per request goes to Postgres, autorouter.decisions (store.py).
  log_failure  a failed ATTEMPT (LiteLLM may still retry or fall back and succeed): only noted.
  on_error     the request failed for good: a failure row ($0, no saving).

Admin-only by design. Nothing about the routing reaches the team: the decision client's
`smart-router*` tags and its metadata entry are removed again before the request goes on, so
Langfuse (team projects) and LiteLLM's spend logs only show the model that answered. The
`x-smart-router-*` response headers are off unless settings.response_headers is true. Decisions,
costs and savings live only in autorouter.decisions, which only the admin Grafana org reads
(reporting.autorouter_* views, "Autorouter (admin)" dashboard).
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any

from fastapi import HTTPException

from ..base import Hook, RequestContext
from . import smart_router as sr
from .store import DecisionStore

# Lane names of this stack -> the Router's lane names (gateway/hooks/autorouter/router/config.yaml).
TIERS = {"fast": "claude-haiku", "balanced": "claude-sonnet", "reasoning": "claude-opus"}
TIER_OF = {v: k for k, v in TIERS.items()}
# Lane fallbacks of the upstream bundled LiteLLM (vLLMSemanticRouter litellm/config.template.yaml):
#   fallbacks:                claude-opus -> claude-sonnet, claude-sonnet -> claude-haiku
#   context_window_fallbacks: claude-haiku -> claude-sonnet
# Upstream names one model per lane for everyone, so a router-level setting does it there. Here each
# team has its own lane models, so the hook sets them per request, within the team's models.
LANE_DOWN = {"reasoning": "balanced", "balanced": "fast"}
CONTEXT_UP = {"fast": "balanced"}
PENDING_TTL_S = 900          # forget a routed request that never got logged after 15 min
PENDING_MAX = 20_000


def _now() -> float:
    return time.monotonic()


class Autorouter(Hook):
    def __init__(self, name: str, settings: dict | None = None):
        super().__init__(name, settings)
        s = self.settings
        self.auto_model = str(s.get("model") or sr.DEFAULT_AUTO_MODEL)
        self.default_lanes = {t: str(m) for t, m in (s.get("lanes") or {}).items()}
        self.teams = dict(s.get("teams") or {})          # team alias -> {"lanes": {...}}
        self.prices = dict(s.get("prices") or {})        # model -> {"route", input/output_cost_per_token}
        self.baseline = str(s.get("savings_baseline") or "costliest_lane")
        self.expose_headers = bool(s.get("response_headers", False))
        self.lane_fallbacks = bool(s.get("lane_fallbacks", True))
        self.model_fallbacks = dict(s.get("model_fallbacks") or {})   # model -> its fallbacks (models.yaml)
        self.core = sr.SmartRouterHook(self._core_env(s))
        self.store = DecisionStore(os.environ.get("DATABASE_URL", ""), self.log)
        self._pending: dict[str, tuple[float, dict]] = {}
        self._headers: dict[str, tuple[float, dict]] = {}
        state = "ready" if self.core.settings else self.core.config_problem
        self.log.info("autorouter: %s, model %s, lanes %s, %d team(s)", state, self.auto_model, self.default_lanes, len(self.teams))

    # ---------------------------------------------------------------- configuration
    def _core_env(self, s: dict) -> dict:
        """The decision client's settings, from config/hooks.yaml (it reads SMART_ROUTER_* names)."""
        url = str(s.get("decision_url") or os.environ.get("AUTOROUTER_DECISION_URL", ""))
        env = {
            "SMART_ROUTER_DECISION_URL": url,
            "SMART_ROUTER_DECISION_TOKEN": os.environ.get(str(s.get("token_env") or "ROUTER_PREVIEW_TOKEN"), ""),
            "SMART_ROUTER_LANES": ",".join(f"{TIERS[t]}={m}" for t, m in self.default_lanes.items() if t in TIERS),
            "SMART_ROUTER_AUTO_MODEL": self.auto_model,
            "SMART_ROUTER_FALLBACK_LANE": TIERS.get(str(s.get("fallback_lane", "balanced")), ""),
            "SMART_ROUTER_LONG_CONTEXT_LANE": TIERS.get(str(s.get("long_context_lane", "balanced")), ""),
            "SMART_ROUTER_FAIL_MODE": str(s.get("fail_mode", "open")),
            "SMART_ROUTER_TIMEOUT_S": str(s.get("timeout_seconds", 60)),
            # The Router sits on the stack's internal Docker network: plain HTTP never leaves it.
            "SMART_ROUTER_ALLOW_HTTP": "true" if url.startswith("http://") else "",
            # As the upstream bundled stack: resolve the Router's name for every decision, so a
            # restarted Router (new address) is picked up at once.
            "SMART_ROUTER_KEEPALIVE": "true" if s.get("keepalive") else "false",
        }
        optional = {
            "block_decisions": "SMART_ROUTER_BLOCK_DECISIONS",
            "excerpt_tokens": "SMART_ROUTER_EXCERPT_TOKENS",
            "long_context_tokens": "SMART_ROUTER_LONG_CONTEXT_TOKENS",
            "max_prompt_bytes": "SMART_ROUTER_MAX_PROMPT_BYTES",
        }
        for key, name in optional.items():
            if s.get(key) is not None:
                value = s[key]
                env[name] = ",".join(value) if isinstance(value, list) else str(value)
        return env

    def _team_lanes(self, ctx: RequestContext) -> dict:
        team = self.teams.get(ctx.team_alias or "") or {}
        return dict(team.get("lanes") or self.default_lanes)

    def fallbacks_for(self, tier: str, lanes: dict) -> tuple[list, list]:
        """Per-request (fallbacks, context_window_fallbacks) in LiteLLM's mapping form.

        Each model keeps its own provider fallbacks from config/models.yaml first (e.g. Groq ->
        OpenRouter), then steps one lane down, like the upstream bundled LiteLLM: reasoning ->
        balanced -> fast. A request on the fast lane that is too long for it goes up to balanced.
        All targets are the team's own models."""
        fallbacks, seen, t = [], set(), tier
        while t:
            cur, down = lanes.get(t), LANE_DOWN.get(t)
            nxt = lanes.get(down) if down else None
            targets = list(self.model_fallbacks.get(cur) or [])
            if nxt and nxt != cur and nxt not in targets:
                targets.append(nxt)
            if cur and cur not in seen and targets:
                fallbacks.append({cur: targets})
                seen.add(cur)
            t = down
        context = []
        up = CONTEXT_UP.get(tier)
        if up and lanes.get(up) and lanes.get(up) != lanes.get(tier):
            context.append({lanes[tier]: [lanes[up]]})
        return fallbacks, context

    # ---------------------------------------------------------------- runtime
    async def pre_call(self, ctx: RequestContext, data: dict) -> dict | None:
        requested = data.get("model")
        is_auto = self.auto_model in sr._model_names(requested)
        call_id = str(data.get("litellm_call_id") or uuid.uuid4())
        try:
            out = await self.core.async_pre_call_hook(ctx.auth, None, data, ctx.call_type)
        except HTTPException as error:
            if is_auto:
                self._record_refusal(ctx, call_id, error)
            raise
        data = out if isinstance(out, dict) else data
        md = ctx.metadata(data)
        info = md.pop(sr._INFO_KEY, None)
        if not isinstance(info, dict):
            return data                                    # not an autorouter request
        # Keep routing out of what teams can see (Langfuse traces, spend-log tags).
        tags = md.get("tags")
        if isinstance(tags, list):
            md["tags"] = [t for t in tags if not (isinstance(t, str) and t.startswith("smart-router"))]

        tier = TIER_OF.get(str(info.get("lane")), "balanced")
        lanes = self._team_lanes(ctx)
        model = lanes.get(tier) or str(info.get("model"))
        data["model"] = model
        if self.lane_fallbacks:
            fallbacks, context = self.fallbacks_for(tier, lanes)
            if fallbacks:
                data["fallbacks"] = fallbacks
            if context:
                data["context_window_fallbacks"] = context
        record = {
            "call_id": call_id,
            "team_id": ctx.team_id, "team": ctx.team_alias, "key_alias": ctx.key_alias,
            "decision": info.get("decision"), "lane": tier, "model": model,
            "fallback": bool(info.get("problem")), "excerpted": bool(info.get("excerpt_omitted_chars")),
            "decision_ms": info.get("decision_ms"), "policy": info.get("policy"),
            "lanes": lanes,
        }
        self._remember(self._pending, call_id, record)
        if self.expose_headers:
            self._remember(self._headers, call_id, {"decision": record["decision"], "lane": tier, "model": model,
                                                     "decision_ms": record["decision_ms"]})
        return data

    async def response_headers(self, ctx: RequestContext, data: dict, response: Any) -> dict | None:
        if not self.expose_headers:
            return None
        info = self._take(self._headers, str(data.get("litellm_call_id") or ""))
        if not info:
            return None
        return {"x-smart-router-decision": info["decision"], "x-smart-router-lane": info["lane"],
                "x-smart-router-model": info["model"], "x-smart-router-decision-ms": info["decision_ms"]}

    async def log_success(self, log: dict, kwargs: dict) -> None:
        rec = self._take(self._pending, str(kwargs.get("litellm_call_id") or ""))
        if rec is not None:
            self._write(rec, log, "success")

    async def log_failure(self, log: dict, kwargs: dict) -> None:
        # Fired for EVERY failed attempt, also when LiteLLM's retries or fallbacks then succeed:
        # only note it. The row is written on success, or by on_error once the request has failed.
        rec = self._peek(self._pending, str(kwargs.get("litellm_call_id") or ""))
        if rec is not None:
            rec["failed_attempts"] = rec.get("failed_attempts", 0) + 1
            rec["last_route"] = log.get("model")

    async def on_error(self, ctx: RequestContext, data: dict, exception: Exception) -> None:
        # The proxy gave up on the request (after retries and fallbacks): record it as failed.
        rec = self._take(self._pending, str(data.get("litellm_call_id") or ""))
        if rec is not None:
            self._write(rec, {"model": rec.get("last_route"), "status": "failure"}, "failure")

    # ---------------------------------------------------------------- recording
    def _write(self, rec: dict, log: dict, status: str) -> None:
        call_id = rec["call_id"]
        prompt = int(log.get("prompt_tokens") or 0)
        completion = int(log.get("completion_tokens") or 0)
        cost = float(log.get("response_cost") or 0.0) if status == "success" else 0.0
        cache_hit = bool(log.get("cache_hit"))
        baseline_model, baseline_cost = self._baseline(rec, prompt, completion)
        if status != "success" or cache_hit or baseline_cost is None:
            # No saving claimed for failures, cache hits (that saving is the cache's), unknown prices.
            baseline_cost = cost
        # The model that answered: the lane's model, its own provider fallback, or (lane fallback)
        # a lower lane's model when the lane's model failed.
        answered = str(log.get("model_group") or "") if status == "success" else ""
        answered = answered or rec["model"]
        own = {rec["model"], *(self.model_fallbacks.get(rec["model"]) or [])}
        self.store.put({
            "request_id": call_id,
            "spend_log_id": str(log.get("id") or "") or None,
            "team_id": rec["team_id"], "team": rec["team"], "key_alias": rec["key_alias"],
            "status": str(log.get("status") or status),
            "decision": rec["decision"], "lane": rec["lane"], "model": answered,
            "lane_fallback": answered not in own,
            "route": log.get("model"), "fallback": rec["fallback"], "cache_hit": cache_hit,
            "prompt_tokens": prompt, "completion_tokens": completion,
            "cost_usd": cost, "baseline_model": baseline_model, "baseline_cost_usd": baseline_cost,
            "saved_usd": baseline_cost - cost,
            "decision_ms": rec["decision_ms"], "policy": rec["policy"], "excerpted": rec["excerpted"],
        })

    def _record_refusal(self, ctx: RequestContext, call_id: str, error: HTTPException) -> None:
        detail = error.detail if isinstance(error.detail, dict) else {}
        reason = str(detail.get("error") or f"http_{error.status_code}")
        blocked = reason == "request_blocked"
        self.store.put({
            "request_id": call_id, "spend_log_id": None,
            "team_id": ctx.team_id, "team": ctx.team_alias, "key_alias": ctx.key_alias,
            "status": "blocked" if blocked else "refused",
            "decision": "block-prompt-attack" if blocked else reason, "lane": None, "model": None, "route": None,
            "fallback": False, "cache_hit": False, "prompt_tokens": 0, "completion_tokens": 0,
            "cost_usd": 0.0, "baseline_model": None, "baseline_cost_usd": 0.0, "saved_usd": 0.0,
            "decision_ms": None, "policy": None, "excerpted": False, "lane_fallback": False,
        })

    def _baseline(self, rec: dict, prompt: int, completion: int) -> tuple[str | None, float | None]:
        """(baseline model, what this request's tokens would have cost on it)."""
        lanes = rec.get("lanes") or {}
        if self.baseline == "strongest_lane":
            candidates = [lanes.get("reasoning")]
        elif self.baseline == "costliest_lane":
            candidates = list(dict.fromkeys(lanes.values()))
        else:
            candidates = [self.baseline]
        best: tuple[str | None, float | None] = (None, None)
        for model in filter(None, candidates):
            price = self.cost(model, prompt, completion)
            if price is not None and (best[1] is None or price > best[1]):
                best = (model, price)
        return best

    def cost(self, model: str, prompt: int, completion: int) -> float | None:
        """Price of `prompt` + `completion` tokens on `model` (a public model name), or None."""
        p = self.prices.get(model) or {}
        cin, cout = p.get("input_cost_per_token"), p.get("output_cost_per_token")
        if cin is not None and cout is not None:
            return prompt * float(cin) + completion * float(cout)
        route = p.get("route")
        if not route:
            return None
        try:
            import litellm

            a, b = litellm.cost_per_token(model=route, prompt_tokens=prompt, completion_tokens=completion)
            return float(a) + float(b)
        except Exception:  # noqa: BLE001 - unknown price: no saving claimed
            return None

    # ---------------------------------------------------------------- provisioning
    @classmethod
    def provision(cls, ctx, settings: dict) -> None:
        """Reports whether the Router has loaded its decision model (nothing to create)."""
        import urllib.error
        import urllib.request

        teams = settings.get("teams") or {}
        try:
            with urllib.request.urlopen("http://router:8081/ready", timeout=5) as r:
                state = "ready" if r.status == 200 else f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            state = f"not ready yet (HTTP {e.code}: still loading the decision model?)"
        except (urllib.error.URLError, OSError):
            state = "not reachable yet (first start downloads ~6.6 GB: `run logs router`)"
        ctx.say(f"autorouter: Router {state}; {settings.get('model')} for {len(teams)} team(s): {', '.join(teams) or '-'}")

    # In-flight requests by call id. A client may set x-litellm-call-id itself, so one id can
    # be in flight more than once: each id keeps a FIFO list, and a reused id never overwrites or
    # drops another request's record.
    @staticmethod
    def _remember(store: dict, call_id: str, value: dict) -> None:
        now = _now()
        if len(store) >= PENDING_MAX or (store and next(iter(store.values()))[0] < now - PENDING_TTL_S):
            for k in [k for k, (t, _) in store.items() if t < now - PENDING_TTL_S][:5000] or list(store)[:1000]:
                store.pop(k, None)
        store.setdefault(call_id, (now, []))[1].append(value)

    @staticmethod
    def _peek(store: dict, call_id: str) -> dict | None:
        entry = store.get(call_id)
        return entry[1][0] if entry and entry[1] else None

    @staticmethod
    def _take(store: dict, call_id: str) -> dict | None:
        entry = store.get(call_id)
        if not entry or not entry[1]:
            store.pop(call_id, None)
            return None
        value = entry[1].pop(0)
        if not entry[1]:
            store.pop(call_id, None)
        return value
