-- Team reporting: what a team's OWN Grafana org may read. Idempotent; applied by db-setup on every `up`.
--
-- Each team gets a login role gf_team_<id> (generated per team: .build/db/50-team-roles.sql) that
-- may read ONLY the views below. Every view keeps the rows of the role's own team
-- (team_reporting.members: role -> team, filled by that generated file), so a team sees its own
-- spend, budget, keys and models - and nothing of other teams, and nothing of the autorouter
-- (no decisions, lanes, baseline or savings: those are in reporting.autorouter_*, admin only).
-- No tags (they may carry other hooks' details), no prompt text, no key hashes.

CREATE SCHEMA IF NOT EXISTS team_reporting;
REVOKE ALL ON SCHEMA team_reporting FROM PUBLIC;

CREATE TABLE IF NOT EXISTS team_reporting.members (
    role name PRIMARY KEY,
    team text NOT NULL
);
REVOKE ALL ON team_reporting.members FROM PUBLIC;

CREATE OR REPLACE VIEW team_reporting.teams WITH (security_barrier) AS
SELECT t.team, t.org, t.max_budget, t.budget_duration, t.budget_reset_at, t.spend_this_period
FROM reporting.teams t
WHERE t.team IN (SELECT m.team FROM team_reporting.members m WHERE m.role = current_user);

CREATE OR REPLACE VIEW team_reporting.requests WITH (security_barrier) AS
SELECT r.request_id, r.start_time, r.team, r.key_alias, r.model, r.status, r.error_class, r.spend,
       r.prompt_tokens, r.completion_tokens, r.total_tokens, r.duration_ms, r.session_id
FROM reporting.requests r
WHERE r.team IN (SELECT m.team FROM team_reporting.members m WHERE m.role = current_user);

CREATE OR REPLACE VIEW team_reporting.daily_spend WITH (security_barrier) AS
SELECT d.day, d.team, d.key_alias, d.model, d.spend, d.prompt_tokens, d.completion_tokens,
       d.requests, d.successful_requests, d.failed_requests
FROM reporting.daily_team_spend d
WHERE d.team IN (SELECT m.team FROM team_reporting.members m WHERE m.role = current_user);
