#!/usr/bin/env python3
"""Offline AST + pattern auditor for hardcoded secrets & fallback defaults in AeroGrid AI."""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

SENSITIVE_NAME_RE = re.compile(
    r"(pass(word|wd)?|secret|token|api[_-]?key|signing[_-]?key|private[_-]?key|jwt|csrf|demo_account|credential)",
    re.IGNORECASE,
)
COMPOSE_FALLBACK_RE = re.compile(
    r"\$\{([A-Z0-9_]*(?:SECRET|PASSWORD|TOKEN|KEY|CREDENTIAL)[A-Z0-9_]*):-[^}]+\}"
)
JWT_OR_KEY_RE = re.compile(
    r"(eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)
SCAN_ROOTS = ("app", "deploy", "scripts", ".env.example")
SKIP_PARTS = {"vendor", "__pycache__", ".venv", "node_modules"}
NON_SECRET_ENV_VARS = {"PASSWORD_HASH_ITERATIONS"}
PLACEHOLDER_PREFIXES = ("change_me", "replace_with", "replace-with")


def _is_placeholder(value: str) -> bool:
    low = value.strip().lower()
    return any(low.startswith(p) for p in PLACEHOLDER_PREFIXES)


def audit_python_file(path: Path, repo_root: Path) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    rel = path.relative_to(repo_root).as_posix()
    source = path.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(source, filename=rel)
    except SyntaxError:
        return findings

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            val = node.value
            if val is None:
                continue
            for tgt in targets:
                name = getattr(tgt, "id", getattr(tgt, "attr", ""))
                if not name or not SENSITIVE_NAME_RE.search(name):
                    continue
                if isinstance(val, ast.Constant) and isinstance(val.value, str) and val.value.strip():
                    if not _is_placeholder(val.value):
                        findings.append({
                            "file": rel,
                            "line": node.lineno,
                            "kind": "hardcoded_literal_default",
                            "symbol": name,
                            "preview": val.value[:4] + "***",
                        })
                elif isinstance(val, ast.Call) and getattr(val.func, "id", "") == "Field":
                    for kw in val.keywords:
                        if kw.arg == "default" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str) and kw.value.value.strip():
                            if not _is_placeholder(kw.value.value):
                                findings.append({
                                    "file": rel,
                                    "line": node.lineno,
                                    "kind": "pydantic_field_default",
                                    "symbol": name,
                                    "preview": kw.value.value[:4] + "***",
                                })
                        if kw.arg == "default_factory" and name.lower().startswith("dev_demo"):
                            findings.append({
                                "file": rel,
                                "line": node.lineno,
                                "kind": "demo_account_factory_in_config",
                                "symbol": name,
                                "preview": "default_factory",
                            })
        if isinstance(node, ast.Call):
            fn = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if fn in {"getenv", "get"} and len(node.args) >= 2:
                k_arg, d_arg = node.args[0], node.args[1]
                if (
                    isinstance(k_arg, ast.Constant)
                    and isinstance(k_arg.value, str)
                    and SENSITIVE_NAME_RE.search(k_arg.value)
                    and isinstance(d_arg, ast.Constant)
                    and isinstance(d_arg.value, str)
                    and d_arg.value.strip()
                    and not _is_placeholder(d_arg.value)
                ):
                    findings.append({
                        "file": rel,
                        "line": node.lineno,
                        "kind": "env_fallback_default",
                        "symbol": k_arg.value,
                        "preview": d_arg.value[:4] + "***",
                    })
    return findings


def main() -> int:
    repo = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(".").resolve()
    all_findings: list[dict[str, object]] = []
    for root_name in SCAN_ROOTS:
        p = repo / root_name
        if not p.exists():
            continue
        files = [p] if p.is_file() else [f for f in sorted(p.rglob("*")) if f.is_file()]
        for f in files:
            if any(part in SKIP_PARTS for part in f.parts):
                continue
            rel = f.relative_to(repo).as_posix()
            if f.suffix == ".py":
                all_findings.extend(audit_python_file(f, repo))
            if f.suffix in {".py", ".yml", ".yaml", ".sh", ".ps1", ".conf", ".json", ".js", ".ts"} or f.name == ".env.example":
                text_body = f.read_text(encoding="utf-8", errors="ignore")
                for idx, line in enumerate(text_body.splitlines(), start=1):
                    if f.suffix in {".yml", ".yaml", ".sh", ".ps1"}:
                        for m in COMPOSE_FALLBACK_RE.finditer(line):
                            if m.group(1) in NON_SECRET_ENV_VARS:
                                continue
                            all_findings.append({
                                "file": rel,
                                "line": idx,
                                "kind": "shell_env_fallback",
                                "symbol": m.group(1),
                                "preview": "***",
                            })
                    if JWT_OR_KEY_RE.search(line):
                        all_findings.append({
                            "file": rel,
                            "line": idx,
                            "kind": "embedded_jwt_or_private_key",
                            "symbol": "token_or_key",
                            "preview": "***",
                        })

    print(json.dumps({"total_findings": len(all_findings), "findings": all_findings}, indent=2))
    return 1 if all_findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
