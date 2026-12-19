-- PostgreSQL 16+ defense-in-depth Row-Level Security (RLS) policy script for AeroGrid AI.
-- Execute transactions using transaction-local settings (is_local = true) so pooled
-- connections never leak caller context across requests:
--   SELECT set_config('app.ctx_sub', :sub, true),
--          set_config('app.ctx_department', :dept, true),
--          set_config('app.ctx_roles', :roles, true);
--
-- Every predicate wraps current_setting() inside an InitPlan subselect `(SELECT ...)`
-- so PostgreSQL evaluates it once per statement rather than per row, and fails closed
-- to zero rows when unset or empty via NULLIF(..., '').

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aerogrid_app_ro') THEN
        CREATE ROLE aerogrid_app_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO aerogrid_app_ro;
GRANT SELECT ON employee_directory, departments, employees, leave_balances, it_tickets, engineering_services, budget_approvals TO aerogrid_app_ro;

ALTER TABLE leave_balances ENABLE ROW LEVEL SECURITY;
ALTER TABLE leave_balances FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS leave_self_or_hr_admin ON leave_balances;
CREATE POLICY leave_self_or_hr_admin ON leave_balances
    FOR SELECT TO aerogrid_app_ro
    USING (
        employee_sub = (SELECT NULLIF(current_setting('app.ctx_sub', true), ''))
        OR (SELECT string_to_array(COALESCE(NULLIF(current_setting('app.ctx_roles', true), ''), ''), ',')) && ARRAY['hr', 'admin']
    );

ALTER TABLE it_tickets ENABLE ROW LEVEL SECURITY;
ALTER TABLE it_tickets FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tickets_self_dept_or_admin ON it_tickets;
CREATE POLICY tickets_self_dept_or_admin ON it_tickets
    FOR SELECT TO aerogrid_app_ro
    USING (
        requester_sub = (SELECT NULLIF(current_setting('app.ctx_sub', true), ''))
        OR department_code = (SELECT NULLIF(current_setting('app.ctx_department', true), ''))
        OR (SELECT string_to_array(COALESCE(NULLIF(current_setting('app.ctx_roles', true), ''), ''), ',')) && ARRAY['admin']
    );

ALTER TABLE budget_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE budget_approvals FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS budgets_analyst_or_admin ON budget_approvals;
CREATE POLICY budgets_analyst_or_admin ON budget_approvals
    FOR SELECT TO aerogrid_app_ro
    USING (
        (SELECT string_to_array(COALESCE(NULLIF(current_setting('app.ctx_roles', true), ''), ''), ',')) && ARRAY['analyst', 'admin']
    );

-- NOTE: Before enabling FORCE ROW LEVEL SECURITY on `documents` / `document_chunks`,
-- verify EXPLAIN (ANALYZE, BUFFERS) as `aerogrid_app_ro` (never as table owner or postgres)
-- because non-LEAKPROOF `@@` operators can suppress GIN tsvector index pushdown in PG16.
