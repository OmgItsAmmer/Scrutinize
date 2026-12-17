-- Migration: 024_project_tool_required_permission.sql
-- L-03: let the calling application's RBAC reach the tool selector.
--
-- Adds the permission a tool requires so that get_active_tools can intersect it
-- against the permissions carried on the request's tenant_context.
--
-- NULL is the safe default for existing rows: a tool with no declared
-- permission stays available to everyone in the project, which preserves
-- current behaviour for every tool registered before this migration.
--
-- This column is a *selection* filter — it stops us paying for a turn the
-- caller will reject and stops the agent promising what the user cannot do.
-- It is not an authorization boundary; that stays in the calling application.

ALTER TABLE project_tools
    ADD COLUMN IF NOT EXISTS required_permission VARCHAR(128) NULL;
