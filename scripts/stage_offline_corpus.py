#!/usr/bin/env python3
"""Offline corpus stager for AeroGrid AI (run ONLY on internet-connected build host).

Produces a 600-1,000+ document corpus from permissively licensed GitHub repositories:
  - kubernetes/website (CC-BY-4.0)
  - docker/docs (Apache-2.0)
Plus 45 linked engineering service runbooks (runbooks/svc-core-01..45.md) matching
enterprise.sqlite3 engineering_services.runbook_doc_id, partitioned across all 5 roles
with directory _acl_policy.json manifests, .acl.json sidecars, and SHA-256 manifest.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

SHORTCODE_RE = re.compile(r"\{\{[<\%].*?[\%>]\}\}", re.DOTALL)
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)

ROLE_PARTITIONS: dict[str, list[str]] = {
    "01_general_employee": ["employee", "engineer", "hr", "analyst", "admin"],
    "02_engineering": ["engineer", "admin"],
    "03_hr_people": ["hr", "admin"],
    "04_analyst_legal": ["analyst", "admin"],
    "05_security_admin": ["admin"],
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_markdown(raw: str) -> tuple[str, str]:
    title = ""
    fm_match = FRONTMATTER_RE.match(raw)
    body = raw
    if fm_match:
        for line in fm_match.group(1).splitlines():
            if line.lower().startswith("title:"):
                title = line.split(":", 1)[1].strip().strip("\"'")
                break
        body = raw[fm_match.end():]
    body = SHORTCODE_RE.sub("", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return title, body


def write_acl_sidecar(doc_path: Path, roles: list[str], source: str, license_id: str) -> None:
    sidecar = doc_path.with_name(f"{doc_path.name}.acl.json")
    payload = {
        "allowed_roles": sorted(set(roles)),
        "provenance": {"source": source, "license": license_id},
    }
    sidecar.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def stage_git_markdown(
    repo_url: str,
    subpath: str,
    staging_tmp: Path,
    out_dir: Path,
    license_id: str,
    source_name: str,
    classifier_fn: Any,
    caps: dict[str, int],
    counts: dict[str, int],
    manifest_entries: list[dict[str, Any]],
    max_per_source: int,
) -> None:
    repo_dir = staging_tmp / source_name
    if not repo_dir.exists():
        subprocess.run(
            ["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse", repo_url, str(repo_dir)],
            check=True,
        )
        subprocess.run(["git", "-C", str(repo_dir), "sparse-checkout", "set", subpath], check=True)
    commit_sha = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()

    root = repo_dir / subpath
    added = 0
    for md_file in sorted(root.rglob("*.md")):
        if added >= max_per_source:
            break
        rel = md_file.relative_to(root).as_posix()
        if rel.endswith("_index.md"):
            continue
        raw = md_file.read_text(encoding="utf-8", errors="ignore")
        title, body = clean_markdown(raw)
        if len(body.split()) < 60:
            continue
        partition = classifier_fn(rel)
        if counts[partition] >= caps[partition]:
            continue

        dest_name = f"{source_name}__{rel.replace('/', '__')}"
        dest_path = out_dir / partition / dest_name
        header = f"# {title}\n\n" if title and not body.startswith("#") else ""
        dest_path.write_text(header + body + "\n", encoding="utf-8")
        write_acl_sidecar(dest_path, ROLE_PARTITIONS[partition], f"{repo_url}@{commit_sha}:{rel}", license_id)
        counts[partition] += 1
        added += 1
        manifest_entries.append({
            "path": f"{partition}/{dest_name}",
            "sha256": sha256_file(dest_path),
            "source": source_name,
            "commit": commit_sha,
            "license": license_id,
            "allowed_roles": ROLE_PARTITIONS[partition],
        })


def stage_linked_service_runbooks(
    out_dir: Path,
    counts: dict[str, int],
    manifest_entries: list[dict[str, Any]],
) -> None:
    """Write 45 engineering runbooks matching enterprise.sqlite3 engineering_services.runbook_doc_id."""
    runbook_dir = out_dir / "02_engineering" / "runbooks"
    runbook_dir.mkdir(parents=True, exist_ok=True)
    for sid in range(1, 46):
        slug = f"svc-core-{sid:02d}"
        tier = "tier0" if sid <= 5 else f"tier{(sid % 3) + 1}"
        dest = runbook_dir / f"{slug}.md"
        body = (
            f"# Runbook: Core Platform Service {sid:02d} ({slug})\n\n"
            f"Service slug: `{slug}` | Tier: `{tier}` | Owner: Engineering Platform.\n\n"
            "## Incident Triage\n"
            f"1. Verify readiness probe health and error budget burn rate for `{slug}`.\n"
            "2. Check recent deployments, pod restart loops, and upstream TLS certificate validity.\n"
            "3. Escalate P1 outages to the on-call engineer listed in `engineering.service_catalog`.\n\n"
            "## Rollback Procedure\n"
            f"Execute staged rollback for `{slug}` using the pinned artifact digest in change control, "
            "monitor p95 latency for 15 minutes, and record incident timeline in the internal audit trail.\n"
        )
        dest.write_text(body, encoding="utf-8")
        write_acl_sidecar(dest, ROLE_PARTITIONS["02_engineering"], "aerogrid:internal-runbook", "Apache-2.0")
        counts["02_engineering"] += 1
        manifest_entries.append({
            "path": f"02_engineering/runbooks/{slug}.md",
            "sha256": sha256_file(dest),
            "source": "aerogrid_runbooks",
            "license": "Apache-2.0",
            "allowed_roles": ROLE_PARTITIONS["02_engineering"],
        })


def stage_hr_qa_json(
    hr_jsonl_path: Path,
    out_dir: Path,
    counts: dict[str, int],
    manifest_entries: list[dict[str, Any]],
    group_size: int = 6,
    max_docs: int = 110,
) -> None:
    """Group strova-ai/hr-policies-qa-dataset (MIT, 644 rows) into Markdown HR policy bulletins."""
    if not hr_jsonl_path.is_file():
        return
    rows = [json.loads(line) for line in hr_jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    partition = "03_hr_people"
    for idx in range(0, len(rows), group_size):
        if counts[partition] >= max_docs:
            break
        batch = rows[idx : idx + group_size]
        doc_num = (idx // group_size) + 1
        sections = [f"# Enterprise HR Policy & Compliance Bulletin {doc_num:03d}\n"]
        for item in batch:
            msgs = item.get("messages", []) if isinstance(item, dict) else []
            q = next((m["content"] for m in msgs if m.get("role") == "user"), "")
            a = next((m["content"] for m in msgs if m.get("role") == "assistant"), "")
            if q and a:
                sections.append(f"## {q.strip()}\n\n{a.strip()}\n")
        if len(sections) <= 1:
            continue
        dest = out_dir / partition / f"hr_policy_bulletin_{doc_num:03d}.md"
        dest.write_text("\n".join(sections), encoding="utf-8")
        write_acl_sidecar(dest, ROLE_PARTITIONS[partition], "huggingface:strova-ai/hr-policies-qa-dataset", "MIT")
        counts[partition] += 1
        manifest_entries.append({
            "path": f"{partition}/{dest.name}",
            "sha256": sha256_file(dest),
            "source": "strova-ai/hr-policies-qa-dataset",
            "license": "MIT",
            "allowed_roles": ROLE_PARTITIONS[partition],
        })


def stage_cuad_contracts(
    cuad_dir: Path,
    out_dir: Path,
    counts: dict[str, int],
    manifest_entries: list[dict[str, Any]],
    limit: int = 200,
) -> None:
    """Copy pre-downloaded CUAD v1 contracts (CC-BY-4.0) into 04_analyst_legal/."""
    import shutil

    if not cuad_dir.is_dir():
        return
    partition = "04_analyst_legal"
    files = sorted(p for p in cuad_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".txt", ".pdf"})
    for src in files:
        if counts[partition] >= limit:
            break
        safe_name = f"cuad__{re.sub(r'[^A-Za-z0-9._-]', '_', src.name)}"
        dest = out_dir / partition / safe_name
        shutil.copy2(src, dest)
        write_acl_sidecar(dest, ROLE_PARTITIONS[partition], "huggingface:theatticusproject/cuad", "CC-BY-4.0")
        counts[partition] += 1
        manifest_entries.append({
            "path": f"{partition}/{safe_name}",
            "sha256": sha256_file(dest),
            "source": "theatticusproject/cuad",
            "license": "CC-BY-4.0",
            "allowed_roles": ROLE_PARTITIONS[partition],
        })


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage offline 500-1,000+ document enterprise corpus.")
    parser.add_argument("--out", type=Path, default=Path("data/corpus_bundle"))
    parser.add_argument("--tmp", type=Path, default=Path("data/_staging_repos"))
    parser.add_argument("--k8s-limit", type=int, default=350)
    parser.add_argument("--docker-limit", type=int, default=350)
    parser.add_argument("--hr-jsonl", type=Path, default=None)
    parser.add_argument("--cuad-dir", type=Path, default=None)
    parser.add_argument("--cuad-limit", type=int, default=200)
    args = parser.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    args.tmp.mkdir(parents=True, exist_ok=True)
    for part, roles in ROLE_PARTITIONS.items():
        pdir = args.out / part
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "_acl_policy.json").write_text(json.dumps({"allowed_roles": roles}, indent=2) + "\n", encoding="utf-8")

    counts: dict[str, int] = defaultdict(int)
    manifest_entries: list[dict[str, Any]] = []
    caps = {
        "01_general_employee": 200,
        "02_engineering": 450,
        "03_hr_people": 100,
        "04_analyst_legal": 200,
        "05_security_admin": 150,
    }

    def classify_k8s(rel: str) -> str:
        if any(k in rel for k in ("security", "access-authn-authz", "audit", "certificates")):
            return "05_security_admin"
        if rel.startswith(("concepts/overview", "tutorials/")):
            return "01_general_employee"
        return "02_engineering"

    def classify_docker(rel: str) -> str:
        if any(k in rel for k in ("enterprise", "security", "admin", "sso", "scim")):
            return "05_security_admin"
        if any(k in rel for k in ("get-started", "desktop/use-desktop")):
            return "01_general_employee"
        return "02_engineering"

    stage_linked_service_runbooks(args.out, counts, manifest_entries)
    stage_git_markdown(
        "https://github.com/kubernetes/website.git",
        "content/en/docs",
        args.tmp,
        args.out,
        "CC-BY-4.0",
        "k8s_docs",
        classify_k8s,
        caps,
        counts,
        manifest_entries,
        args.k8s_limit,
    )
    stage_git_markdown(
        "https://github.com/docker/docs.git",
        "content/manuals",
        args.tmp,
        args.out,
        "Apache-2.0",
        "docker_docs",
        classify_docker,
        caps,
        counts,
        manifest_entries,
        args.docker_limit,
    )

    if args.hr_jsonl is not None:
        stage_hr_qa_json(args.hr_jsonl, args.out, counts, manifest_entries, max_docs=caps["03_hr_people"])
    if args.cuad_dir is not None:
        stage_cuad_contracts(args.cuad_dir, args.out, counts, manifest_entries, limit=args.cuad_limit)

    manifest = {
        "total_documents": len(manifest_entries),
        "partition_counts": dict(counts),
        "documents": manifest_entries,
    }
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Staged {len(manifest_entries)} documents at {args.out}: {dict(counts)}")


if __name__ == "__main__":
    main()
