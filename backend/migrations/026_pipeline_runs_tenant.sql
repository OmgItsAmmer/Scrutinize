-- Migration: 026_pipeline_runs_tenant.sql
-- Per-tenant cost attribution for the agent path (limitation L-33).
--
-- project_id is the finest granularity the run table had. A calling application
-- that serves many tenants through one project therefore had no way to attribute
-- a dollar to a tenant, which makes per-tenant metering impossible. These columns
-- are caller-asserted (as trustworthy as the project key that accompanied them)
-- and exist for accounting, never for authorization.

ALTER TABLE pipeline_runs
    ADD COLUMN IF NOT EXISTS tenant_id TEXT NULL,
    ADD COLUMN IF NOT EXISTS external_user_id TEXT NULL;

CREATE INDEX IF NOT EXISTS idx_pipeline_runs_tenant
    ON pipeline_runs (tenant_id, created_at DESC);

-- 022 dropped the legacy step_type CHECK constraint, so the agent step types
-- ('agent_turn', 'tool_execution', 'tool_selection') insert without further
-- change. Re-adding a constraint here would reintroduce the coupling that
-- migration removed.
