#!/usr/bin/env python3
"""Opt-in local development account seeder (refuses to run in production/staging)."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from app.auth.accounts import AccountStore, get_default_dev_demo_accounts


def main() -> int:
    app_env = os.environ.get("APP_ENV", "development").strip().lower()
    if app_env in {"production", "staging"}:
        print("Refusing to seed dev demo accounts in production/staging.", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(description="Seed local dev demo accounts from environment variables.")
    parser.add_argument("--db", type=Path, default=Path("auth.sqlite3"))
    parser.add_argument("--iterations", type=int, default=600_000)
    args = parser.parse_args()

    accounts = get_default_dev_demo_accounts()
    if not accounts:
        print(
            "No DEV_DEMO_PASSWORD_* environment variables set; nothing seeded.",
            file=sys.stderr,
        )
        return 1

    store = AccountStore(db_path=args.db, is_production=False, iterations=args.iterations, demo_accounts=accounts)
    print(f"Seeded {len(accounts)} dev account(s) into {args.db}: {[u['username'] for u in store.list_users()]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
