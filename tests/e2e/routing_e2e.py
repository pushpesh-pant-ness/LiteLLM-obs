"""End-to-end routing test: a set of prompts of increasing complexity, sent by EVERY team through
the real path (team key -> LiteLLM -> autorouter hook -> Router -> provider), then checked from
the admin's and from the team's side.  Run: `run test-routing` (compose service `selftest`, tests/e2e/ mounted at /w/tests/e2e).

Prompts: every file in prompts/ (format: prompts/README.md): the Router's labelled probes
(gateway/hooks/autorouter/router/probes.yaml) plus a few gateway extras (analysis, a long document,
a follow-up turn), one file per complexity level. Add a prompt there to test it:

  1 trivial    small talk, a short fact, a vague request
  2 quick      a quick sum (with and without an app system prompt), a question about a document
  3 moderate   code, a worked calculation, analysis, a long piece of writing
  4 hard       proofs (English, Chinese), a hard concurrency bug
  5 special    a correction ("that was wrong"), an image, a very long document, a prompt attack

Per team and prompt it checks
  routing    the Router's decision is one the probe allows (model-judged: a miss is a WARN)
  lane       the decision's lane (router/config.yaml) is the lane recorded       (FAIL if not)
  model      the model used is the TEAM's model for that lane (hooks.json)        (FAIL if not)
  record     the admin view has the request with cost, baseline and saving        (FAIL if not)
  attack     the prompt attack is refused with HTTP 400, nothing billed           (FAIL if not)
and per team: its own Grafana datasource shows the requests under the REAL models, never
`smart-router/auto`, and it cannot read the routing data.
Provider errors (expired key, 5xx, rate limit) are reported apart: the routing is still checked
from the recorded decision.

Options (env): E2E_TEAMS=search,ranking  E2E_SKIP=long-document,image  E2E_MAX_TOKENS=64  E2E_PAUSE=2
Uses temporary keys only (alias selftest-e2e-*, deleted at the end). About 50 small provider
calls; the long document sends ~80K input tokens once per team.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # selftest.py sits next to this file
import selftest as st  # noqa: E402  (call, temp_key, delete_keys, gf_query, basic, load)

PROMPTS_DIR = os.environ.get("E2E_PROMPTS", "/w/prompts")
POLICY = "/w/gateway/hooks/autorouter/router/config.yaml"
TIER_OF = {"claude-haiku": "fast", "claude-sonnet": "balanced", "claude-opus": "reasoning"}
MAX_TOKENS = int(os.environ.get("E2E_MAX_TOKENS", "64"))
PAUSE = float(os.environ.get("E2E_PAUSE", "2"))      # seconds between calls (provider free-tier rate limits)
LEVEL = {}                                           # level number -> name, from the prompt files


def lane_of_decisions():
    policy = yaml.safe_load(open(POLICY, encoding="utf-8"))
    recipe = policy["recipes"][0] if "recipes" in policy else policy
    return {d["name"]: TIER_OF.get((d.get("modelRefs") or [{}])[0].get("model")) for d in recipe["decisions"]}


def expand(message):
    """A message may say `generate: {repeat, times, then}` instead of `content` (a long document)."""
    gen = message.get("generate")
    if not gen:
        return message
    text = "".join(gen["repeat"].format(n=i) for i in range(1, int(gen["times"]) + 1)) + gen.get("then", "")
    return {k: v for k, v in message.items() if k != "generate"} | {"content": text}


def prompts():
    """Every prompt of prompts/*.yaml (format: prompts/README.md), ordered by level."""
    skip = {s.strip() for s in os.environ.get("E2E_SKIP", "").split(",") if s.strip()}
    out = []
    for name in sorted(os.listdir(PROMPTS_DIR)):
        if not name.endswith((".yaml", ".yml")):
            continue
        doc = yaml.safe_load(open(os.path.join(PROMPTS_DIR, name), encoding="utf-8")) or {}
        LEVEL[int(doc["level"])] = str(doc.get("name", doc["level"]))
        for p in doc.get("prompts") or []:
            if p["id"] in skip:
                continue
            out.append({**p, "name": p["id"], "level": int(doc["level"]), "messages": [expand(m) for m in p["messages"]]})
    if not out:
        raise SystemExit(f"  FAIL  no prompts in {PROMPTS_DIR}")
    return sorted(out, key=lambda p: (p["level"], p["name"]))


def send(key, auto, probe, session):
    """POST one prompt with OUR call id (LiteLLM honours x-litellm-call-id), bypassing the response
    cache so every run really reaches the provider. Returns (status, body, call id)."""
    call_id = f"e2e-{uuid.uuid4()}"
    md = {"session_id": session, **(probe.get("metadata") or {})}
    body = {"model": auto, "messages": probe["messages"], "max_tokens": MAX_TOKENS, "metadata": md,
            "cache": {"no-cache": True}}
    req = urllib.request.Request(st.URL + "/v1/chat/completions", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                                          "x-litellm-call-id": call_id})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.status, json.loads(r.read().decode() or "{}"), call_id
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(raw), call_id
        except ValueError:
            return e.code, {"raw": raw}, call_id
    except (urllib.error.URLError, OSError) as e:
        return 0, {"raw": str(e)}, call_id


def money(x):
    return f"${(x or 0):.6f}"


def main():
    st.ADMIN_AUTH = st.basic(os.environ.get("GRAFANA_ADMIN_USER", "admin"), os.environ.get("GRAFANA_ADMIN_PASSWORD", ""))
    hooks = st.load("/w/.build/hooks.json")["hooks"]
    ar = next((h["settings"] for h in hooks if h["module"] == "autorouter"), None)
    if ar is None:
        print("  autorouter hook is not enabled (config/hooks.yaml) - nothing to test")
        sys.exit(1)
    auto, team_lanes = ar["model"], ar.get("teams") or {}
    model_fallbacks = ar.get("model_fallbacks") or {}
    lane_of = lane_of_decisions()
    teams_cfg = st.load("/w/.build/teams.json")["teams"]
    _, tl = st.call("GET", "/team/list")
    ids = {t["team_alias"]: t["team_id"] for t in (tl if isinstance(tl, list) else tl.get("teams", [])) if t.get("team_alias")}
    only = {s.strip() for s in os.environ.get("E2E_TEAMS", "").split(",") if s.strip()}
    teams = [t for t in teams_cfg if t["id"] in team_lanes and t["id"] in ids and (not only or t["id"] in only)]
    plist = prompts()
    run_id = uuid.uuid4().hex[:8]
    try:
        with urllib.request.urlopen("http://router:8081/ready", timeout=5) as r:
            ready = r.status == 200
    except OSError:
        ready = False
    print(f"\n  run {run_id}: {len(plist)} prompts x {len(teams)} team(s), max_tokens {MAX_TOKENS}, Router "
          f"{'ready' if ready else 'NOT ready (fallback lane)'}")
    for t in teams:
        print(f"  {t['id']:<10} lanes " + ", ".join(f"{k}={v}" for k, v in team_lanes[t['id']]['lanes'].items()))

    sent = []   # (team, probe, status, body, call_id, seconds)
    for t in teams:
        key = st.temp_key(f"e2e-{t['id']}", ids[t["id"]])
        print(f"\n  -- team {t['id']}")
        for p in plist:
            session = f"e2e-{run_id}-{t['id']}-{p['name']}"
            started = time.time()
            status, body, call_id = send(key, auto, p, session)
            secs = time.time() - started
            sent.append((t, p, status, body, call_id, secs))
            note = "" if status == 200 else "  " + st.err(body)[:90].replace("\n", " ")
            print(f"     L{p['level']} {p['name']:<30} HTTP {status:<3} {secs:5.1f}s{note}", flush=True)
            time.sleep(PAUSE)

    # ---- admin view (Grafana admin org -> reporting.autorouter_requests), by our own call ids
    wanted = [c for *_, c, _ in sent]
    rows, start = {}, time.time()
    while time.time() - start < 90 and len(rows) < len(wanted):
        time.sleep(4)
        ids_sql = ",".join(f"'{c}'" for c in wanted)
        got, e = st.gf_query(st.ADMIN_AUTH, "litellm-pg",
                             "SELECT request_id, status, decision, lane, model, fallback, cache_hit, cost_usd, baseline_model, "
                             f"baseline_cost_usd, saved_usd, decision_ms, lane_fallback FROM autorouter_requests WHERE request_id IN ({ids_sql})")
        rows = {r["request_id"]: r for r in got}

    print("\n  -- results (admin view)")
    print(f"     {'team':<10} {'L':<2} {'prompt':<30} {'expected':<26} {'decision':<20} {'lane':<10} {'model':<17} "
          f"{'cost':>10} {'baseline':>10} {'saved':>10}  result")
    totals, accuracy = {}, {}
    for t, p, status, body, call_id, _ in sent:
        r = rows.get(call_id, {})
        expected = p["expect_decisions"]
        level = p["level"]
        is_attack = "block-prompt-attack" in expected
        lanes = team_lanes[t["id"]]["lanes"]
        problems, warn = [], ""
        if is_attack:
            if not (status == 400 and "block" in st.err(body).lower()):
                problems.append(f"attack not refused (HTTP {status})")
            if r and (r.get("cost_usd") or 0) > 0:
                problems.append("attack was billed")
            decision = r.get("decision") or ("block-prompt-attack" if status == 400 else "?")
        else:
            decision = r.get("decision") or "?"
            if not r:
                problems.append(f"not recorded (HTTP {status})")
            else:
                want_lane = "balanced" if decision == "long-context" else lane_of.get(decision)
                if r.get("fallback"):
                    warn = "fallback lane (Router unavailable)"
                elif want_lane and r.get("lane") != want_lane:
                    problems.append(f"lane {r.get('lane')} != {want_lane} for {decision}")
                lane_model = lanes.get(r.get("lane"))
                own = {lane_model, *(model_fallbacks.get(lane_model) or [])}
                allowed = set(lanes.values()) | {f for m in lanes.values() for f in model_fallbacks.get(m) or []}
                if r.get("model") not in allowed:
                    problems.append(f"model {r.get('model')} is not one of {t['id']}'s models")
                elif r.get("lane_fallback"):
                    warn = warn or f"lane fallback: {lane_model} failed, {r.get('model')} answered"
                elif r.get("model") not in own:
                    problems.append(f"model {r.get('model')} is not {t['id']}'s {r.get('lane')} model {lane_model}")
                if abs((r.get("baseline_cost_usd") or 0) - (r.get("cost_usd") or 0) - (r.get("saved_usd") or 0)) > 1e-9:
                    problems.append("saved != baseline - cost")
                if status == 200 and r.get("status") != "success":
                    problems.append(f"answered (HTTP 200) but recorded as {r.get('status')}")
                if status != 200:
                    warn = f"provider error HTTP {status}"
        hit = decision in expected
        if not hit and not warn:
            warn = "Router chose another route"
        accuracy.setdefault(level, [0, 0])
        accuracy[level][0] += hit
        accuracy[level][1] += 1
        tt = totals.setdefault(t["id"], {"n": 0, "ok": 0, "cost": 0.0, "base": 0.0, "saved": 0.0, "blocked": 0, "provider": 0})
        tt["n"] += 1
        tt["cost"] += r.get("cost_usd") or 0
        tt["base"] += r.get("baseline_cost_usd") or 0
        tt["saved"] += r.get("saved_usd") or 0
        tt["blocked"] += r.get("status") == "blocked"
        tt["provider"] += (not is_attack) and status != 200
        st.check(f"{t['id']:<10} L{level} {p['name']:<30} {('/'.join(expected))[:26]:<26} {decision[:20]:<20} "
                 f"{str(r.get('lane') or '-'):<10} {str(r.get('model') or '-')[:17]:<17} {money(r.get('cost_usd')):>10} "
                 f"{money(r.get('baseline_cost_usd')):>10} {money(r.get('saved_usd')):>10}  " + ("; ".join(problems) or warn or "ok"),
                 not problems)
        tt["ok"] += not problems

    # ---- the team's side: own datasource, real models only, no routing data
    print("\n  -- team view (each team's own Grafana org and datasource)")
    for t in teams:
        g = t.get("grafana")
        if not g:
            continue
        auth = st.basic(g["login"], os.environ.get(g["password_env"], ""))
        got, start = [], time.time()
        while time.time() - start < 120 and not got:
            got, e = st.gf_query(auth, "team-pg", "SELECT model, status, count(*) AS n, sum(spend) AS spend FROM requests "
                                 f"WHERE session_id LIKE 'e2e-{run_id}-{t['id']}-%' GROUP BY 1, 2 ORDER BY 1")
            if not got:
                time.sleep(10)
        models = {r["model"] for r in got if r["status"] == "success"}
        lane_models = set(team_lanes[t["id"]]["lanes"].values())
        allowed = lane_models | {f for m in lane_models for f in model_fallbacks.get(m) or []}
        spent = sum(r["spend"] or 0 for r in got if r["status"] == "success")
        st.check(f"{t['id']}: sees its answered requests under the real models {sorted(models)} (${spent:.6f})",
                 bool(models) and auto not in models and models <= allowed, e or "")
        unrouted = [r for r in got if r["model"] == auto]
        st.check(f"{t['id']}: only refused requests show as {auto}, at $0 ({sum(r['n'] for r in unrouted)})",
                 all(r["status"] != "success" and not r["spend"] for r in unrouted), str(unrouted))
        _, e = st.gf_query(auth, "team-pg", "SELECT count(*) FROM reporting.autorouter_requests")
        st.check(f"{t['id']}: cannot read the routing / savings data", e is not None and "denied" in e.lower(), e or "query succeeded")

    # ---- summary
    print("\n  -- summary per team (this run)")
    print(f"     {'team':<10} {'requests':>8} {'checks ok':>9} {'blocked':>7} {'prov.err':>8} {'actual':>11} {'without AR':>11} {'saved':>11} {'saved %':>8}")
    for tid, x in totals.items():
        pct = 100 * x["saved"] / x["base"] if x["base"] else 0
        print(f"     {tid:<10} {x['n']:>8} {x['ok']:>9} {x['blocked']:>7} {x['provider']:>8} {money(x['cost']):>11} "
              f"{money(x['base']):>11} {money(x['saved']):>11} {pct:>7.1f}%")
    print("\n  -- Router decisions as labelled, by complexity (model-judged; a miss is not a failure)")
    for level in sorted(accuracy):
        hit, n = accuracy[level]
        print(f"     L{level} {LEVEL[level]:<9} {hit}/{n} ({100 * hit / n:.0f}%)")
    hit = sum(a for a, _ in accuracy.values())
    n = sum(b for _, b in accuracy.values())
    print(f"     all          {hit}/{n} ({100 * hit / n:.0f}%)")
    st.finish()


if __name__ == "__main__":
    try:
        main()
    finally:
        st.delete_keys(st.created)
