-- Autorouter: one row per request for the auto model, written by the hook (store.py), and the
-- ADMIN-ONLY reporting views over it. Applied by db-setup on every `up` (copied to .build/db/ by
-- gateway/hooks/autorouter/build.py, only while the hook is enabled). Idempotent.
--
-- Who can read it:
--   litellm      INSERT only (the hook); cannot read rows back
--   grafana_ro   the reporting.autorouter_* views (admin Grafana org only)
--   gf_team_*    nothing: the per-team roles read team_reporting.* only, which has no autorouter data
-- No prompt / response text is stored here, only names, numbers and the decision.

CREATE SCHEMA IF NOT EXISTS autorouter;
REVOKE ALL ON SCHEMA autorouter FROM PUBLIC;

CREATE TABLE IF NOT EXISTS autorouter.decisions (
    request_id         text NOT NULL,                    -- litellm_call_id (x-litellm-call-id header)
    spend_log_id       text,                             -- "LiteLLM_SpendLogs".request_id
    created_at         timestamptz NOT NULL DEFAULT now(),
    team_id            text,
    team               text,
    key_alias          text,
    status             text NOT NULL,                    -- success | failure | blocked | refused
    decision           text,                             -- the Router's route, e.g. simple, code, deep-reasoning
    lane               text,                             -- fast | balanced | reasoning
    model              text,                             -- public model name that answered
    route              text,                             -- provider route that answered (after fallbacks)
    fallback           boolean NOT NULL DEFAULT false,   -- Router unavailable: fallback lane used
    cache_hit          boolean NOT NULL DEFAULT false,
    prompt_tokens      integer NOT NULL DEFAULT 0,
    completion_tokens  integer NOT NULL DEFAULT 0,
    cost_usd           double precision NOT NULL DEFAULT 0,  -- what LiteLLM booked
    baseline_model     text,                                 -- what it is compared with
    baseline_cost_usd  double precision NOT NULL DEFAULT 0,  -- same tokens on the baseline model
    saved_usd          double precision NOT NULL DEFAULT 0,  -- baseline_cost_usd - cost_usd
    decision_ms        double precision,
    policy             text,                                 -- Router policy version (config hash)
    excerpted          boolean NOT NULL DEFAULT false
);
-- request_id is NOT the key: clients may set x-litellm-call-id themselves, so a reused id must never
-- drop or merge rows. Key = a server-generated identity (migrates tables created before).
ALTER TABLE autorouter.decisions ADD COLUMN IF NOT EXISTS id bigint GENERATED ALWAYS AS IDENTITY;
ALTER TABLE autorouter.decisions DROP CONSTRAINT IF EXISTS decisions_pkey;
ALTER TABLE autorouter.decisions ADD CONSTRAINT decisions_pkey PRIMARY KEY (id);
CREATE INDEX IF NOT EXISTS decisions_request_id ON autorouter.decisions (request_id);
-- true = the lane's model failed and a lower lane's model answered (upstream lane fallbacks)
ALTER TABLE autorouter.decisions ADD COLUMN IF NOT EXISTS lane_fallback boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS decisions_created_at ON autorouter.decisions (created_at);
CREATE INDEX IF NOT EXISTS decisions_team_time  ON autorouter.decisions (team, created_at);

GRANT USAGE ON SCHEMA autorouter TO litellm;
REVOKE ALL ON autorouter.decisions FROM litellm;
GRANT INSERT ON autorouter.decisions TO litellm;

-- 13 months, like the finance export of the Cost dashboard.
DELETE FROM autorouter.decisions WHERE created_at < now() - interval '400 days';

CREATE OR REPLACE VIEW reporting.autorouter_requests AS
SELECT d.request_id,
       d.created_at                                          AS start_time,
       d.team_id,
       COALESCE(t.team, d.team, '(no team: admin/UI)')       AS team,
       COALESCE(t.org, '(none)')                             AS org,
       COALESCE(d.key_alias, '(admin/UI)')                   AS key_alias,
       d.status,
       d.decision,
       d.lane,
       d.model,
       d.route,
       d.fallback,
       d.cache_hit,
       d.prompt_tokens,
       d.completion_tokens,
       d.cost_usd,
       d.baseline_model,
       d.baseline_cost_usd,
       d.saved_usd,
       d.decision_ms,
       d.policy,
       d.excerpted,
       d.spend_log_id,
       d.lane_fallback
FROM autorouter.decisions d
LEFT JOIN reporting.teams t ON t.team_id = d.team_id;

CREATE OR REPLACE VIEW reporting.autorouter_daily AS
SELECT (start_time AT TIME ZONE 'UTC')::date AS day,
       team, org, decision, lane, model, status,
       count(*)                AS requests,
       sum(cost_usd)           AS cost_usd,
       sum(baseline_cost_usd)  AS baseline_cost_usd,
       sum(saved_usd)          AS saved_usd,
       sum(prompt_tokens)      AS prompt_tokens,
       sum(completion_tokens)  AS completion_tokens
FROM reporting.autorouter_requests
GROUP BY 1, 2, 3, 4, 5, 6, 7;

GRANT SELECT ON reporting.autorouter_requests, reporting.autorouter_daily TO grafana_ro;
