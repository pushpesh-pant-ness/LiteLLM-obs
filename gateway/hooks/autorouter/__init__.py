"""Autorouter hook: picks the model per request with the bundled Smart Router.

A package hook (gateway/hooks/<module>/__init__.py sets HOOK), so it can ship its own files:

    hook.py          runtime: routes `smart-router/auto` per team, records cost + savings
    smart_router.py  the Smart Router decision client (vendored from vLLMSemanticRouter)
    store.py         writes one row per routed request to Postgres (autorouter.decisions)
    build.py         build time (tools/render.py): backstop model, per-team lanes, prices,
                     Router service, admin dashboard, SQL. Only runs when the hook is enabled.
    sql/, grafana/   SQL and admin-only Grafana dashboard that build.py adds to .build/

Enable / configure in config/hooks.yaml (entry `autorouter`); per team in config/teams.yaml
(`autorouter:`). Guide: docs/AUTOROUTER.md.
"""

from .hook import Autorouter

HOOK = Autorouter

__all__ = ["Autorouter", "HOOK"]
