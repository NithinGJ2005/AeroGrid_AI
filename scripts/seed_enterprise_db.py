#!/usr/bin/env python3
"""Deterministic seeder populating the 6-table enterprise schema (1,233 rows) in PostgreSQL."""
from __future__ import annotations

import argparse
import os
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import Engine, text

from app.db.pool import create_postgres_sync_engine

DEPARTMENTS = [
    (1, "ENG", "Engineering", "CC-100", 4_200_000, "bob.engineer"),
    (2, "SEC", "Security", "CC-150", 1_650_000, "admin.root"),
    (3, "IT", "Information Technology", "CC-200", 1_900_000, "admin.root"),
    (4, "HR", "Human Resources", "CC-300", 1_100_000, "carol.hr"),
    (5, "FIN", "Finance", "CC-400", 1_400_000, "dave.analyst"),
    (6, "OPS", "Operations", "CC-500", 2_100_000, "alice.employee"),
    (7, "LEG", "Legal & Compliance", "CC-550", 950_000, "dave.analyst"),
    (8, "PRD", "Product", "CC-600", 1_800_000, "bob.engineer"),
]

CANONICAL_EMPLOYEES = [
    ("alice.employee", "Alice Rivera", "alice.rivera@aerogrid.internal", "OPS", "employee", "Operations Coordinator", "Bengaluru"),
    ("bob.engineer", "Bob Chen", "bob.chen@aerogrid.internal", "ENG", "engineer", "Staff Platform Engineer", "Seattle"),
    ("carol.hr", "Carol Patel", "carol.patel@aerogrid.internal", "HR", "hr", "HR Business Partner", "London"),
    ("dave.analyst", "Dave Kim", "dave.kim@aerogrid.internal", "FIN", "analyst", "Senior Financial Analyst", "New York"),
    ("admin.root", "Morgan Vance", "morgan.vance@aerogrid.internal", "SEC", "admin", "Security Administrator", "Austin"),
]

FIRST_NAMES = ["Aarav", "Maya", "Liam", "Priya", "Noah", "Sofia", "Ethan", "Nadia", "Lucas", "Zara", "Owen", "Elena"]
LAST_NAMES = ["Sharma", "Walker", "Nair", "Brooks", "Iyer", "Bennett", "Desai", "Foster", "Reddy", "Hayes", "Singh", "Cole"]
LOCATIONS = ["Bengaluru", "Seattle", "London", "New York", "Austin", "Berlin", "Singapore"]
TITLES_BY_ROLE = {
    "employee": ["Operations Specialist", "Program Coordinator", "Support Associate"],
    "engineer": ["Software Engineer", "SRE Engineer", "Platform Engineer"],
    "hr": ["People Partner", "Talent Specialist", "HR Analyst"],
    "analyst": ["Finance Analyst", "FP&A Associate", "Procurement Analyst"],
    "admin": ["Security Engineer", "IAM Administrator"],
}
TICKET_CATEGORIES = ["access", "hardware", "network", "security", "software"]
TICKET_PRIORITIES = ["P1", "P2", "P3", "P4"]
TICKET_STATUSES = ["open", "in_progress", "blocked", "resolved", "closed"]
BUDGET_CATEGORIES = ["cloud_infra", "software_license", "hardware", "vendor_service", "training"]
BUDGET_STATUSES = ["pending", "approved", "rejected"]
QUARTERS = ["2026-Q1", "2026-Q2", "2026-Q3", "2026-Q4"]


def _dt_days_ago(base: datetime, days: int) -> datetime:
    return base - timedelta(days=days)


def seed_enterprise_database(engine: Engine, seed: int = 42) -> dict[str, int]:
    """Deterministically reset and populate the 6 enterprise catalog tables in PostgreSQL.

    Assumes Alembic migrations (`alembic upgrade head`) have already created the schema.
    """
    rng = random.Random(seed)
    base_dt = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE budget_approvals, engineering_services, it_tickets, "
                "leave_balances, employees, departments RESTART IDENTITY CASCADE"
            )
        )

        # 1. departments (8 rows)
        conn.execute(
            text(
                """
                INSERT INTO departments (department_id, code, name, cost_center, annual_budget_usd, head_employee_sub)
                VALUES (:id, :code, :name, :cc, :budget, :head)
                """
            ),
            [
                {"id": d[0], "code": d[1], "name": d[2], "cc": d[3], "budget": d[4], "head": d[5]}
                for d in DEPARTMENTS
            ],
        )

        # 2. employees (150 rows)
        employees: list[dict] = []
        emp_subs: list[str] = []
        emp_dept: dict[str, str] = {}
        emp_by_role: dict[str, list[str]] = {r: [] for r in TITLES_BY_ROLE}

        for idx, (sub, full_name, email, dept, role, title, loc) in enumerate(CANONICAL_EMPLOYEES, start=1):
            employees.append(
                {
                    "id": idx,
                    "sub": sub,
                    "full_name": full_name,
                    "email": email,
                    "dept": dept,
                    "role": role,
                    "title": title,
                    "mgr": None,
                    "loc": loc,
                    "hire_date": "2022-03-15",
                    "status": "active",
                }
            )
            emp_subs.append(sub)
            emp_dept[sub] = dept
            emp_by_role[role].append(sub)

        dept_codes = [d[1] for d in DEPARTMENTS]
        for idx in range(6, 151):
            first = FIRST_NAMES[idx % len(FIRST_NAMES)]
            last = LAST_NAMES[(idx * 7) % len(LAST_NAMES)]
            sub = f"emp.{idx:03d}"
            full_name = f"{first} {last}"
            email = f"{first.lower()}.{last.lower()}.{idx}@aerogrid.internal"
            dept = dept_codes[rng.randrange(len(dept_codes))]
            if dept in ("ENG", "PRD"):
                role = "engineer"
            elif dept == "HR":
                role = "hr"
            elif dept in ("FIN", "LEG"):
                role = "analyst"
            elif dept == "SEC":
                role = "admin" if idx % 5 == 0 else "engineer"
            else:
                role = "employee"
            title = rng.choice(TITLES_BY_ROLE[role])
            loc = rng.choice(LOCATIONS)
            status = "active" if idx % 17 != 0 else ("on_leave" if idx % 34 == 0 else "terminated")
            hire_date = (base_dt - timedelta(days=rng.randint(120, 1800))).date()
            manager_sub = next(d[5] for d in DEPARTMENTS if d[1] == dept)
            employees.append(
                {
                    "id": idx,
                    "sub": sub,
                    "full_name": full_name,
                    "email": email,
                    "dept": dept,
                    "role": role,
                    "title": title,
                    "mgr": manager_sub,
                    "loc": loc,
                    "hire_date": hire_date,
                    "status": status,
                }
            )
            emp_subs.append(sub)
            emp_dept[sub] = dept
            emp_by_role[role].append(sub)

        conn.execute(
            text(
                """
                INSERT INTO employees (
                    employee_id, sub, full_name, email, department_code, role, title,
                    manager_sub, location, hire_date, status
                )
                VALUES (
                    :id, :sub, :full_name, :email, :dept, :role, :title,
                    :mgr, :loc, :hire_date, :status
                )
                """
            ),
            employees,
        )

        # 3. leave_balances (450 rows)
        leaves: list[dict] = []
        bal_id = 1
        accrual_defaults = {"pto": 25.0, "sick": 10.0, "parental": 30.0}
        for sub in emp_subs:
            for ltype, accrued in accrual_defaults.items():
                used = round(rng.uniform(0.0, accrued * 0.65), 1)
                remaining = round(accrued - used, 1)
                leaves.append(
                    {
                        "id": bal_id,
                        "sub": sub,
                        "fy": 2026,
                        "ltype": ltype,
                        "acc": accrued,
                        "used": used,
                        "rem": remaining,
                        "upd": _dt_days_ago(base_dt, rng.randint(1, 20)),
                    }
                )
                bal_id += 1
        conn.execute(
            text(
                """
                INSERT INTO leave_balances (
                    balance_id, employee_sub, fiscal_year, leave_type,
                    accrued_days, used_days, remaining_days, updated_at
                )
                VALUES (:id, :sub, :fy, :ltype, :acc, :used, :rem, :upd)
                """
            ),
            leaves,
        )

        # 4. it_tickets (400 rows)
        tickets: list[dict] = []
        for tid in range(1, 401):
            requester = emp_subs[0] if tid <= 4 else (emp_subs[1] if tid <= 8 else rng.choice(emp_subs))
            assignee = rng.choice(emp_by_role["admin"] + emp_by_role["engineer"]) if tid % 6 != 0 else None
            dept = emp_dept[requester]
            category = rng.choice(TICKET_CATEGORIES)
            priority = rng.choices(TICKET_PRIORITIES, weights=[10, 25, 45, 20])[0]
            status = "open" if tid <= 8 else rng.choice(TICKET_STATUSES)
            created_days = rng.randint(2, 180)
            updated_days = max(0, created_days - rng.randint(0, 5))
            tickets.append(
                {
                    "id": tid,
                    "key": f"IT-{1000 + tid}",
                    "req": requester,
                    "ass": assignee,
                    "dept": dept,
                    "cat": category,
                    "prio": priority,
                    "stat": status,
                    "sum": f"{category.capitalize()} request #{tid} for {dept}",
                    "cat_dt": _dt_days_ago(base_dt, created_days),
                    "upd_dt": _dt_days_ago(base_dt, updated_days),
                }
            )
        conn.execute(
            text(
                """
                INSERT INTO it_tickets (
                    ticket_id, ticket_key, requester_sub, assignee_sub, department_code,
                    category, priority, status, summary, created_at, updated_at
                )
                VALUES (:id, :key, :req, :ass, :dept, :cat, :prio, :stat, :sum, :cat_dt, :upd_dt)
                """
            ),
            tickets,
        )

        # 5. engineering_services (45 rows)
        services: list[dict] = []
        tiers = ["tier0", "tier1", "tier2", "tier3"]
        envs = ["prod", "staging", "internal"]
        eng_pool = emp_by_role["engineer"]
        for sid in range(1, 46):
            slug = f"svc-core-{sid:02d}"
            tier = tiers[0] if sid <= 5 else rng.choice(tiers)
            env = "prod" if sid <= 10 else rng.choice(envs)
            slo = 99.99 if tier == "tier0" else (99.9 if tier == "tier1" else 99.5)
            last_inc = _dt_days_ago(base_dt, rng.randint(3, 120)) if sid % 3 == 0 else None
            services.append(
                {
                    "id": sid,
                    "slug": slug,
                    "name": f"Core Platform Service {sid:02d}",
                    "dept": "ENG" if sid % 5 != 0 else "SEC",
                    "oncall": rng.choice(eng_pool),
                    "tier": tier,
                    "env": env,
                    "slo": slo,
                    "inc": last_inc,
                    "doc": f"runbooks/{slug}.md",
                }
            )
        conn.execute(
            text(
                """
                INSERT INTO engineering_services (
                    service_id, service_slug, service_name, owner_dept_code, oncall_sub,
                    tier, environment, slo_target_pct, last_incident_at, runbook_doc_id
                )
                VALUES (:id, :slug, :name, :dept, :oncall, :tier, :env, :slo, :inc, :doc)
                """
            ),
            services,
        )

        # 6. budget_approvals (180 rows)
        budgets: list[dict] = []
        for bid in range(1, 181):
            dept = dept_codes[bid % len(dept_codes)]
            requester = next(d[5] for d in DEPARTMENTS if d[1] == dept)
            status = rng.choice(BUDGET_STATUSES)
            approver = "dave.analyst" if status != "pending" else None
            sub_days = rng.randint(5, 240)
            decided = _dt_days_ago(base_dt, max(0, sub_days - 4)) if status != "pending" else None
            cat = rng.choice(BUDGET_CATEGORIES)
            budgets.append(
                {
                    "id": bid,
                    "key": f"BUD-2026-{bid:03d}",
                    "dept": dept,
                    "req": requester,
                    "app": approver,
                    "qtr": rng.choice(QUARTERS),
                    "cat": cat,
                    "amt": rng.randint(5_000, 185_000),
                    "stat": status,
                    "just": f"FY2026 {cat.replace('_', ' ')} allocation for {dept}",
                    "sub_dt": _dt_days_ago(base_dt, sub_days),
                    "dec_dt": decided,
                }
            )
        conn.execute(
            text(
                """
                INSERT INTO budget_approvals (
                    approval_id, request_key, department_code, requester_sub, approver_sub,
                    fiscal_quarter, category, amount_usd, status, justification, submitted_at, decided_at
                )
                VALUES (:id, :key, :dept, :req, :app, :qtr, :cat, :amt, :stat, :just, :sub_dt, :dec_dt)
                """
            ),
            budgets,
        )

        rows = conn.execute(
            text(
                """
                SELECT 'departments' AS tbl, COUNT(*) AS cnt FROM departments
                UNION ALL SELECT 'employees', COUNT(*) FROM employees
                UNION ALL SELECT 'leave_balances', COUNT(*) FROM leave_balances
                UNION ALL SELECT 'it_tickets', COUNT(*) FROM it_tickets
                UNION ALL SELECT 'engineering_services', COUNT(*) FROM engineering_services
                UNION ALL SELECT 'budget_approvals', COUNT(*) FROM budget_approvals
                """
            )
        ).fetchall()
        counts = {str(r[0]): int(r[1]) for r in rows}
        return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed deterministic 1,233-row enterprise PostgreSQL database.")
    parser.add_argument("--database-url", type=str, default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if not args.database_url:
        raise SystemExit("DATABASE_URL (or --database-url) must be provided.")
    engine = create_postgres_sync_engine(args.database_url, pool_size=2, max_overflow=0)
    try:
        counts = seed_enterprise_database(engine, seed=args.seed)
    finally:
        engine.dispose()
    total = sum(counts.values())
    print(f"Seeded PostgreSQL ({total} total rows): {counts}")


if __name__ == "__main__":
    main()
