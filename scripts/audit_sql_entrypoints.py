#!/usr/bin/env python3
"""AST SQL entry-point auditor for AeroGrid AI's PostgreSQL persistence modules."""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

TARGET_FILES = (
    "app/db/pool.py",
    "app/db/service.py",
    "app/db/catalog.py",
    "app/documents/hybrid.py",
    "app/documents/service.py",
    "app/auth/accounts.py",
    "app/orchestration/memory.py",
    "app/llm/admission.py",
)
SQL_CALLS = {"execute", "executemany", "executescript", "text"}


def _is_dynamic_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return True
    return False


def main() -> int:
    repo = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(".").resolve()
    entries: list[dict[str, object]] = []
    for rel in TARGET_FILES:
        path = repo / rel
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if fn in SQL_CALLS and node.args:
                    first = node.args[0]
                    entries.append({
                        "file": rel,
                        "line": node.lineno,
                        "call": fn,
                        "dynamic_sql_risk": _is_dynamic_expr(first),
                        "snippet": ast.unparse(first)[:120],
                    })
    risky = [e for e in entries if e["dynamic_sql_risk"]]
    print(json.dumps({"total_sql_sites": len(entries), "dynamic_risk_sites": len(risky), "risky": risky, "entries": entries}, indent=2))
    return 1 if risky else 0


if __name__ == "__main__":
    raise SystemExit(main())
