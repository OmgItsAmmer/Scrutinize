-- Migration: 025_project_tool_risk_policy.sql
-- L-04: give the policy evaluator something to read for custom tools.
--
-- Until now a read (list_products) and a destructive call (delete_product) were
-- indistinguishable to the engine, so no safety decision could be made about a
-- custom tool at all.
--
-- Vocabulary is read/write/destructive, describing what the tool does to the
-- world. The built-in tool map in app/tools/policy.py still uses low/medium/high
-- and is mapped onto this scale at evaluation time.
--
-- Defaults are chosen to be safe on existing rows: every tool registered before
-- this migration keeps behaving exactly as it did ('read', no approval).

ALTER TABLE project_tools
    ADD COLUMN IF NOT EXISTS risk_level VARCHAR(16) NOT NULL DEFAULT 'read',
    ADD COLUMN IF NOT EXISTS requires_approval BOOLEAN NOT NULL DEFAULT FALSE;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'project_tools_risk_level_check'
    ) THEN
        ALTER TABLE project_tools
            ADD CONSTRAINT project_tools_risk_level_check
            CHECK (risk_level IN ('read', 'write', 'destructive'));
    END IF;
END $$;

-- A destructive tool that does not require approval is a configuration mistake,
-- not a valid state. Enforced here as well as at write time so the two cannot
-- drift apart.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'project_tools_destructive_needs_approval'
    ) THEN
        ALTER TABLE project_tools
            ADD CONSTRAINT project_tools_destructive_needs_approval
            CHECK (risk_level <> 'destructive' OR requires_approval = TRUE);
    END IF;
END $$;
