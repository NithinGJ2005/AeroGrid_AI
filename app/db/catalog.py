"""Static approved-query catalogs. No model-generated SQL is accepted."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Type

from pydantic import BaseModel, Field, field_validator


class DepartmentDirectoryParameters(BaseModel):
    department: str = Field(min_length=1, max_length=100)


class EmptyParameters(BaseModel):
    pass


class FiscalYearParameters(BaseModel):
    fiscal_year: int = Field(default=2026, ge=2020, le=2035)


class LimitParameters(BaseModel):
    limit: int = Field(default=20, ge=1, le=50)


class EmployeeDirectorySearchParameters(BaseModel):
    search_pattern: str = Field(min_length=1, max_length=64)
    limit: int = Field(default=10, ge=1, le=25)

    @field_validator("search_pattern")
    @classmethod
    def escape_like(cls, value: str) -> str:
        cleaned = value.replace("\x00", "").strip()
        if not cleaned:
            raise ValueError("search_pattern cannot be empty")
        escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"


class ServiceCatalogParameters(BaseModel):
    tier: Literal["tier0", "tier1", "tier2", "tier3"] | None = None
    environment: Literal["prod", "staging", "internal"] | None = None
    limit: int = Field(default=20, ge=1, le=50)


class DepartmentLeaveSummaryParameters(BaseModel):
    fiscal_year: int = Field(default=2026, ge=2020, le=2035)
    department_code: Literal["ENG", "SEC", "IT", "HR", "FIN", "OPS", "LEG", "PRD"] | None = None


class BudgetApprovalsParameters(BaseModel):
    fiscal_quarter: Literal["2026-Q1", "2026-Q2", "2026-Q3", "2026-Q4"]
    status: Literal["pending", "approved", "rejected"] | None = None
    limit: int = Field(default=20, ge=1, le=50)


@dataclass(frozen=True)
class QueryDefinition:
    identifier: str
    statement: str
    parameter_model: Type[BaseModel]
    required_permission: str = "database:read"
    context_parameters: frozenset[str] = frozenset()
    cacheable: bool = False

    def __post_init__(self) -> None:
        # Catalog entries are code-reviewed, static, and strictly read-only.
        if not self.statement.lstrip().lower().startswith("select"):
            raise ValueError(f"Query {self.identifier} is not a SELECT statement")
        if self.cacheable and self.identifier.startswith("my."):
            raise ValueError(f"Personal query {self.identifier!r} must never be marked cacheable")


# Synthetic example only (PostgreSQL table employee_directory).
SAMPLE_QUERY_CATALOG: dict[str, QueryDefinition] = {
    "directory.by_department": QueryDefinition(
        identifier="directory.by_department",
        statement="""
            SELECT employee_id, display_name, department
            FROM employee_directory
            WHERE department = :department
            ORDER BY display_name
            LIMIT 100
        """,
        parameter_model=DepartmentDirectoryParameters,
        required_permission="database:read",
    ),
    "hr.employee_records": QueryDefinition(
        identifier="hr.employee_records",
        statement="""
            SELECT employee_id, display_name, department
            FROM employee_directory
            WHERE department = 'Human Resources'
            ORDER BY display_name
            LIMIT 100
        """,
        parameter_model=EmptyParameters,
        required_permission="hr:read",
    ),
    "engineering.system_inventory": QueryDefinition(
        identifier="engineering.system_inventory",
        statement="""
            SELECT employee_id, display_name, department
            FROM employee_directory
            WHERE department = 'Engineering'
            ORDER BY display_name
            LIMIT 100
        """,
        parameter_model=EmptyParameters,
        required_permission="engineering:read",
    ),
}


# Reviewed 8-query enterprise catalog backed by the 6-table, 1,233-row relational schema.
ENTERPRISE_QUERY_CATALOG: dict[str, QueryDefinition] = {
    "my.leave_balance": QueryDefinition(
        identifier="my.leave_balance",
        statement="""
            SELECT leave_type, fiscal_year, accrued_days, used_days, remaining_days, updated_at
            FROM leave_balances
            WHERE employee_sub = :ctx_sub
              AND fiscal_year = :fiscal_year
            ORDER BY leave_type ASC
            LIMIT 10
        """,
        parameter_model=FiscalYearParameters,
        required_permission="database:read",
        context_parameters=frozenset({"ctx_sub"}),
    ),
    "my.open_tickets": QueryDefinition(
        identifier="my.open_tickets",
        statement="""
            SELECT ticket_key, category, priority, status, summary, created_at
            FROM it_tickets
            WHERE requester_sub = :ctx_sub
              AND status IN ('open', 'in_progress', 'blocked')
            ORDER BY priority ASC, created_at DESC
            LIMIT :limit
        """,
        parameter_model=LimitParameters,
        required_permission="database:read",
        context_parameters=frozenset({"ctx_sub"}),
    ),
    "my.department_open_tickets": QueryDefinition(
        identifier="my.department_open_tickets",
        statement="""
            SELECT t.ticket_key, t.priority, t.status, t.category, t.summary, e.full_name AS requester
            FROM it_tickets t
            JOIN employees e ON e.sub = t.requester_sub
            WHERE t.department_code = :ctx_department
              AND t.status IN ('open', 'in_progress', 'blocked')
            ORDER BY t.priority ASC, t.created_at DESC
            LIMIT :limit
        """,
        parameter_model=LimitParameters,
        required_permission="database:read",
        context_parameters=frozenset({"ctx_department"}),
    ),
    "enterprise.employee_directory_search": QueryDefinition(
        identifier="enterprise.employee_directory_search",
        statement="""
            SELECT e.sub, e.full_name, e.email, d.name AS department_name, e.title, e.location, e.status
            FROM employees e
            JOIN departments d ON d.code = e.department_code
            WHERE e.status = 'active'
              AND (
                  LOWER(e.full_name) LIKE LOWER(:search_pattern) ESCAPE '\\'
                  OR LOWER(e.title) LIKE LOWER(:search_pattern) ESCAPE '\\'
              )
            ORDER BY e.full_name ASC
            LIMIT :limit
        """,
        parameter_model=EmployeeDirectorySearchParameters,
        required_permission="database:read",
    ),
    "engineering.service_catalog": QueryDefinition(
        identifier="engineering.service_catalog",
        statement="""
            SELECT s.service_slug, s.service_name, s.tier, s.environment,
                   s.slo_target_pct, e.full_name AS oncall_name, s.runbook_doc_id
            FROM engineering_services s
            JOIN employees e ON e.sub = s.oncall_sub
            WHERE (CAST(:tier AS text) IS NULL OR s.tier = CAST(:tier AS text))
              AND (CAST(:environment AS text) IS NULL OR s.environment = CAST(:environment AS text))
            ORDER BY s.tier ASC, s.service_slug ASC
            LIMIT :limit
        """,
        parameter_model=ServiceCatalogParameters,
        required_permission="engineering:read",
        cacheable=True,
    ),
    "hr.department_leave_summary": QueryDefinition(
        identifier="hr.department_leave_summary",
        statement="""
            SELECT e.department_code, lb.leave_type, COUNT(*) AS employee_count,
                   ROUND(AVG(lb.remaining_days)::numeric, 2) AS avg_remaining_days,
                   ROUND(SUM(lb.used_days)::numeric, 2) AS total_used_days
            FROM leave_balances lb
            JOIN employees e ON e.sub = lb.employee_sub
            WHERE lb.fiscal_year = :fiscal_year
              AND (CAST(:department_code AS text) IS NULL OR e.department_code = CAST(:department_code AS text))
            GROUP BY e.department_code, lb.leave_type
            ORDER BY e.department_code ASC, lb.leave_type ASC
            LIMIT 40
        """,
        parameter_model=DepartmentLeaveSummaryParameters,
        required_permission="hr:read",
        cacheable=True,
    ),
    "finance.budget_approvals": QueryDefinition(
        identifier="finance.budget_approvals",
        statement="""
            SELECT b.request_key, b.department_code, d.cost_center, b.fiscal_quarter,
                   b.category, b.amount_usd, b.status
            FROM budget_approvals b
            JOIN departments d ON d.code = b.department_code
            WHERE b.fiscal_quarter = :fiscal_quarter
              AND (CAST(:status AS text) IS NULL OR b.status = CAST(:status AS text))
            ORDER BY b.amount_usd DESC
            LIMIT :limit
        """,
        parameter_model=BudgetApprovalsParameters,
        required_permission="admin:diagnostics",
        cacheable=True,
    ),
    "finance.department_budget_utilization": QueryDefinition(
        identifier="finance.department_budget_utilization",
        statement="""
            SELECT d.code, d.name, d.annual_budget_usd,
                   COALESCE(SUM(CASE WHEN b.status = 'approved' THEN b.amount_usd ELSE 0 END), 0) AS approved_usd,
                   COALESCE(SUM(CASE WHEN b.status = 'pending' THEN b.amount_usd ELSE 0 END), 0) AS pending_usd
            FROM departments d
            LEFT JOIN budget_approvals b ON b.department_code = d.code
            GROUP BY d.code, d.name, d.annual_budget_usd
            ORDER BY approved_usd DESC
            LIMIT 20
        """,
        parameter_model=EmptyParameters,
        required_permission="admin:diagnostics",
        cacheable=True,
    ),
}
