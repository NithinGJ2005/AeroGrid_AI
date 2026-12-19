-- Optional PostgreSQL 16+ defense-in-depth Row-Level Security migration for AeroGrid AI.
-- Execute transactions using:
--   SELECT set_config('app.ctx_sub', :sub, true),
--          set_config('app.ctx_department', :dept, true),
--          set_config('app.ctx_roles', :roles, true);

CREATE ROLE aerogrid_app_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
GRANT USAGE ON SCHEMA public TO aerogrid_app_ro;
GRANT SELECT ON employee_directory, departments, employees, leave_balances, it_tickets, engineering_services, budget_approvals TO aerogrid_app_ro;

ALTER TABLE leave_balances ENABLE ROW LEVEL SECURITY;
ALTER TABLE leave_balances FORCE ROW LEVEL SECURITY;
CREATE POLICY leave_self_or_hr_admin ON leave_balances
    FOR SELECT TO aerogrid_app_ro
    USING (
        employee_sub = NULLIF(current_setting('app.ctx_sub', true), '')
        OR string_to_array(COALESCE(current_setting('app.ctx_roles', true), ''), ',') && ARRAY['hr', 'admin']
    );

ALTER TABLE it_tickets ENABLE ROW LEVEL SECURITY;
ALTER TABLE it_tickets FORCE ROW LEVEL SECURITY;
CREATE POLICY tickets_self_dept_or_admin ON it_tickets
    FOR SELECT TO aerogrid_app_ro
    USING (
        requester_sub = NULLIF(current_setting('app.ctx_sub', true), '')
        OR department_code = NULLIF(current_setting('app.ctx_department', true), '')
        OR string_to_array(COALESCE(current_setting('app.ctx_roles', true), ''), ',') && ARRAY['admin']
    );

ALTER TABLE budget_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE budget_approvals FORCE ROW LEVEL SECURITY;
CREATE POLICY budgets_analyst_or_admin ON budget_approvals
    FOR SELECT TO aerogrid_app_ro
    USING (
        string_to_array(COALESCE(current_setting('app.ctx_roles', true), ''), ',') && ARRAY['analyst', 'admin']
    );
