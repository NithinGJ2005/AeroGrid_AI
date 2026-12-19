#!/usr/bin/env python3
"""Opt-in local development account seeder (PostgreSQL; refuses production/staging)."""
from __future__ import annotations

import argparse
import os
import sys

from app.auth.accounts import AccountStore, get_default_dev_demo_accounts


def main() -> int:
    app_env = os.environ.get("APP_ENV", "development").strip().lower()
    if app_env in {"production", "staging"}:
        print("Refusing to seed dev demo accounts in production/staging.", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(description="Seed local dev demo accounts into PostgreSQL from env vars.")
    parser.add_argument("--database-url", type=str, default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--iterations", type=int, default=600_000)
    args = parser.parse_args()

    if not args.database_url:
        print("DATABASE_URL (or --database-url) must be provided.", file=sys.stderr)
        return 1

    accounts = get_default_dev_demo_accounts()
    if not accounts:
        print(
            "No DEV_DEMO_PASSWORD_* environment variables set; nothing seeded.",
            file=sys.stderr,
        )
        return 1

    store = AccountStore(
        database_url=args.database_url,
        is_production=False,
        iterations=args.iterations,
        demo_accounts=accounts,
    )
    try:
        seeded = store.seed_default_accounts()
        print(
            f"Seeded {seeded} new dev account(s) into PostgreSQL: "
            f"{[u['username'] for u in store.list_users()]}"
        )
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
