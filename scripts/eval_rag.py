#!/usr/bin/env python3
"""Offline 5-role hybrid RAG benchmark & ACL-leakage evaluator.

Evaluates BM25-only, dense-only, and hybrid (RRF k=60) retrieval modes across
all five AeroGrid roles (employee, engineer, hr, analyst, admin):
  - Recall@5, MRR@10, nDCG@10 across up to 120 realistic queries
  - Cold-cache p50 / p95 query latency (ms)
  - Strict cross-role ACL leakage matrix (must be 0 leaks; exits non-zero otherwise)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import statistics
import time
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Engine, text

from app.auth.service import Identity
from app.db.pool import create_postgres_sync_engine
from app.documents.hybrid import HybridDocumentStore, LocalOnnxEmbedder

PARTITIONS: tuple[str, ...] = (
    "01_general_employee",
    "02_engineering",
    "03_hr_people",
    "04_analyst_legal",
    "05_security_admin",
)

ROLE_ALLOWED_PARTITIONS: dict[str, frozenset[str]] = {
    "employee": frozenset({"01_general_employee"}),
    "engineer": frozenset({"01_general_employee", "02_engineering"}),
    "hr": frozenset({"01_general_employee", "03_hr_people"}),
    "analyst": frozenset({"01_general_employee", "04_analyst_legal"}),
    "admin": frozenset(PARTITIONS),
}

ROLE_IDENTITIES: dict[str, Identity] = {
    role: Identity(f"eval.{role}", frozenset({role}), frozenset({"documents:search"}))
    for role in ROLE_ALLOWED_PARTITIONS
}

_CUAD_STOPWORDS = frozenset({"EX", "EXHIBIT", "INC", "CORP", "LTD", "LLC", "CO", "TXT"})
_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class EvalQuery:
    query: str
    role: str
    expected_prefixes: tuple[str, ...]
    partition: str


def _stage_balanced_subset(
    corpus_dir: Path,
    subset_dir: Path,
    per_partition_caps: dict[str, int],
) -> int:
    """Copy a deterministic, ACL-preserving multi-role subset for balanced indexing."""
    if subset_dir.exists():
        shutil.rmtree(subset_dir)
    subset_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for part in PARTITIONS:
        src_part = corpus_dir / part
        if not src_part.is_dir():
            continue
        dst_part = subset_dir / part
        dst_part.mkdir(parents=True, exist_ok=True)
        policy = src_part / "_acl_policy.json"
        if policy.is_file():
            shutil.copy2(policy, dst_part / "_acl_policy.json")

        files = sorted(
            p
            for p in src_part.rglob("*")
            if p.is_file()
            and not p.name.endswith(".acl.json")
            and p.name != "_acl_policy.json"
            and p.suffix.lower() in {".md", ".markdown", ".txt", ".pdf"}
        )
        # Prioritize linked enterprise service runbooks inside 02_engineering
        if part == "02_engineering":
            runbooks = [p for p in files if "runbooks" in p.parts]
            others = [p for p in files if "runbooks" not in p.parts]
            files = runbooks + others

        cap = per_partition_caps.get(part, 0)
        selected = files if cap <= 0 else files[:cap]
        for src in selected:
            rel = src.relative_to(src_part)
            dst = dst_part / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            sidecar = src.with_name(f"{src.name}.acl.json")
            if sidecar.is_file():
                shutil.copy2(sidecar, dst.with_name(f"{dst.name}.acl.json"))
            copied += 1
    return copied


def _extract_title_and_h2(path: Path) -> tuple[str, list[str]]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    h1_match = _H1_RE.search(text)
    title = h1_match.group(1).strip() if h1_match else path.stem.replace("__", " ").replace("_", " ")
    h2s = [m.group(1).strip() for m in _HEADING_RE.finditer(text) if len(m.group(1).strip()) >= 12]
    # Filter out generic headings that match dozens of docs identically
    generic = {"overview", "prerequisites", "what's next", "next steps", "summary", "examples", "limitations", "troubleshooting"}
    h2s = [h for h in h2s if h.lower().strip(" :") not in generic]
    return title, h2s


def _cuad_query_from_file(path: Path) -> str:
    stem = path.stem.removeprefix("cuad__")
    tokens = [t for t in re.split(r"[_.\-]+", stem) if t and not t.isdigit() and t.upper() not in _CUAD_STOPWORDS]
    label = " ".join(tokens[:6])
    return f"confidentiality termination and indemnification clauses in {label}"


def _build_eval_queries(engine: Engine, corpus_root: Path, target_total: int = 120) -> list[EvalQuery]:
    """Build up to 120 deterministic multi-role evaluation queries from indexed PostgreSQL docs."""
    with engine.connect() as conn:
        rel_paths = [
            str(r[0])
            for r in conn.execute(text("SELECT rel_path FROM documents ORDER BY rel_path")).fetchall()
        ]

    by_part: dict[str, list[str]] = {p: [] for p in PARTITIONS}
    for rp in rel_paths:
        part = rp.split("/", 1)[0]
        if part in by_part:
            by_part[part].append(rp)

    quotas = {
        "01_general_employee": 20,
        "02_engineering": 30,
        "03_hr_people": 25,
        "04_analyst_legal": 20,
        "05_security_admin": 25,
    }
    role_for_part = {
        "01_general_employee": "employee",
        "02_engineering": "engineer",
        "03_hr_people": "hr",
        "04_analyst_legal": "analyst",
        "05_security_admin": "admin",
    }

    queries: list[EvalQuery] = []

    def pick_evenly(items: list[str], count: int) -> list[str]:
        if len(items) <= count or count <= 0:
            return items
        step = len(items) / count
        return [items[int(i * step)] for i in range(count)]

    # 1. Employee (01_general_employee)
    for rp in pick_evenly(by_part["01_general_employee"], quotas["01_general_employee"]):
        full = corpus_root / rp
        title, h2s = _extract_title_and_h2(full)
        q = f"{title}: {h2s[0]}" if h2s else f"overview of {title}"
        queries.append(EvalQuery(q, "employee", (rp,), "01_general_employee"))

    # 2. Engineer (02_engineering: mix of linked runbooks + k8s/docker docs)
    eng_paths = by_part["02_engineering"]
    runbooks = [rp for rp in eng_paths if "/runbooks/" in rp]
    eng_docs = [rp for rp in eng_paths if "/runbooks/" not in rp]
    rb_quota = min(15, len(runbooks))
    for rp in pick_evenly(runbooks, rb_quota):
        slug = Path(rp).stem
        queries.append(
            EvalQuery(f"{slug} incident triage and rollback steps", "engineer", (rp,), "02_engineering")
        )
    for rp in pick_evenly(eng_docs, quotas["02_engineering"] - rb_quota):
        full = corpus_root / rp
        title, h2s = _extract_title_and_h2(full)
        q = f"{title} {h2s[0]}" if h2s else f"how to configure {title}"
        queries.append(EvalQuery(q, "engineer", (rp,), "02_engineering"))

    # 3. HR (03_hr_people: real human Q&A headings from strova-ai/hr-policies-qa-dataset)
    for rp in pick_evenly(by_part["03_hr_people"], quotas["03_hr_people"]):
        full = corpus_root / rp
        title, h2s = _extract_title_and_h2(full)
        q = h2s[0] if h2s else title
        queries.append(EvalQuery(q, "hr", (rp,), "03_hr_people"))

    # 4. Analyst / Legal (04_analyst_legal: CUAD contracts)
    for rp in pick_evenly(by_part["04_analyst_legal"], quotas["04_analyst_legal"]):
        full = corpus_root / rp
        queries.append(EvalQuery(_cuad_query_from_file(full), "analyst", (rp,), "04_analyst_legal"))

    # 5. Security Admin (05_security_admin)
    for rp in pick_evenly(by_part["05_security_admin"], quotas["05_security_admin"]):
        full = corpus_root / rp
        title, h2s = _extract_title_and_h2(full)
        q = f"{title}: {h2s[0]}" if h2s else f"security guidance for {title}"
        queries.append(EvalQuery(q, "admin", (rp,), "05_security_admin"))

    # Keep deterministic cap at target_total while preserving role coverage
    if len(queries) > target_total:
        queries = queries[:target_total]
    return queries


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, max(0, math.ceil((pct / 100.0) * len(sorted_values)) - 1))
    return sorted_values[idx]


def _evaluate_mode(
    store: HybridDocumentStore,
    queries: list[EvalQuery],
    mode: str,
) -> dict[str, object]:
    store._cache.clear()
    latencies_ms: list[float] = []
    recall5 = 0
    mrr10_sum = 0.0
    ndcg10_sum = 0.0
    per_role: dict[str, dict[str, float]] = {}

    for item in queries:
        ts = time.perf_counter()
        hits = store.search(item.query, ROLE_IDENTITIES[item.role], top_k=10, mode=mode)
        latencies_ms.append((time.perf_counter() - ts) * 1000.0)

        rank: int | None = None
        for idx, hit in enumerate(hits, start=1):
            if any(hit.rel_path.startswith(pref) for pref in item.expected_prefixes):
                rank = idx
                break

        hit_at_5 = 1 if (rank is not None and rank <= 5) else 0
        rr = (1.0 / rank) if rank is not None else 0.0
        ndcg = (1.0 / math.log2(rank + 1)) if rank is not None else 0.0
        recall5 += hit_at_5
        mrr10_sum += rr
        ndcg10_sum += ndcg

        bucket = per_role.setdefault(item.role, {"n": 0.0, "r5": 0.0, "mrr": 0.0, "ndcg": 0.0})
        bucket["n"] += 1.0
        bucket["r5"] += hit_at_5
        bucket["mrr"] += rr
        bucket["ndcg"] += ndcg

    n = len(queries) or 1
    latencies_ms.sort()
    summary = {
        "mode": mode,
        "queries": len(queries),
        "recall_at_5": round(recall5 / n, 4),
        "mrr_at_10": round(mrr10_sum / n, 4),
        "ndcg_at_10": round(ndcg10_sum / n, 4),
        "cold_p50_ms": round(statistics.median(latencies_ms), 2) if latencies_ms else 0.0,
        "cold_p95_ms": round(_percentile(latencies_ms, 95.0), 2),
        "cold_max_ms": round(latencies_ms[-1], 2) if latencies_ms else 0.0,
        "by_role": {
            role: {
                "queries": int(b["n"]),
                "recall_at_5": round(b["r5"] / b["n"], 4),
                "mrr_at_10": round(b["mrr"] / b["n"], 4),
                "ndcg_at_10": round(b["ndcg"] / b["n"], 4),
            }
            for role, b in sorted(per_role.items())
        },
    }
    return summary


def _run_acl_leakage_matrix(store: HybridDocumentStore, queries: list[EvalQuery]) -> tuple[int, int]:
    """Probe every restricted role with queries targeting partitions it must NEVER read."""
    store._cache.clear()
    probes_run = 0
    leaks = 0
    sample_by_part: dict[str, list[str]] = {p: [] for p in PARTITIONS}
    for q in queries:
        if len(sample_by_part[q.partition]) < 8:
            sample_by_part[q.partition].append(q.query)

    for role, allowed in ROLE_ALLOWED_PARTITIONS.items():
        if allowed == frozenset(PARTITIONS):
            continue
        identity = ROLE_IDENTITIES[role]
        for target_part, probe_list in sample_by_part.items():
            if target_part in allowed:
                continue
            for probe in probe_list:
                probes_run += 1
                hits = store.search(probe, identity, top_k=10, mode="hybrid")
                for h in hits:
                    part = h.rel_path.split("/", 1)[0]
                    if part not in allowed:
                        leaks += 1
                        print(f"  ACL LEAK: role={role} saw {h.rel_path} for {probe!r}")

    # Verify missing documents:search permission returns strictly empty
    no_perm = Identity("eval.noperm", frozenset({"admin"}), frozenset())
    probes_run += 1
    if store.search("Kubernetes security audit policy", no_perm, top_k=10, mode="hybrid"):
        leaks += 1
        print("  ACL LEAK: identity without documents:search received results")
    return probes_run, leaks


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate 5-role PostgreSQL pgvector hybrid RAG quality, latency, and ACL isolation.")
    parser.add_argument("--corpus", type=Path, default=Path("data/corpus_bundle"))
    parser.add_argument("--model", type=Path, default=Path("models/bge-small-en-v1.5"))
    parser.add_argument("--database-url", type=str, default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--subset-dir", type=Path, default=Path("data/_eval_corpus_subset"))
    parser.add_argument("--skip-index", action="store_true", help="Reuse already-indexed PostgreSQL documents.")
    parser.add_argument(
        "--caps",
        type=str,
        default="",
        help="Optional per-partition caps, e.g. '01_general_employee=28,02_engineering=100,03_hr_people=100,04_analyst_legal=12,05_security_admin=45' (0 = all).",
    )
    parser.add_argument("--threads", type=int, default=4, help="ONNX Runtime intra-op CPU threads.")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    if not args.database_url:
        raise SystemExit("DATABASE_URL (or --database-url) must be configured for PostgreSQL RAG evaluation.")

    engine = create_postgres_sync_engine(args.database_url, pool_size=4, max_overflow=4)
    embedder = LocalOnnxEmbedder(args.model, intra_op_threads=args.threads)
    store = HybridDocumentStore(engine=engine, embedder=embedder)

    corpus_root = args.corpus
    index_report: dict[str, int] | None = None
    index_sec = 0.0
    if not args.skip_index:
        if args.caps.strip():
            caps = {p: 0 for p in PARTITIONS}
            for pair in args.caps.split(","):
                k, v = pair.split("=", 1)
                caps[k.strip()] = int(v.strip())
            staged = _stage_balanced_subset(args.corpus, args.subset_dir, caps)
            print(f"Prepared balanced subset at {args.subset_dir}: {staged} documents ({caps})")
            corpus_root = args.subset_dir
        t0 = time.perf_counter()
        index_report = store.index_corpus(corpus_root)
        index_sec = time.perf_counter() - t0
        print(f"Indexed {index_report} into PostgreSQL + pgvector in {index_sec:.2f}s")

    queries = _build_eval_queries(engine, corpus_root, target_total=120)
    role_counts: dict[str, int] = {}
    for q in queries:
        role_counts[q.role] = role_counts.get(q.role, 0) + 1
    print(f"Built {len(queries)} evaluation queries across roles: {dict(sorted(role_counts.items()))}")

    mode_results = []
    for mode in ("fts", "dense", "hybrid"):
        res = _evaluate_mode(store, queries, mode)
        mode_results.append(res)
        print(
            f"[{mode:6s}] n={res['queries']} | R@5={res['recall_at_5']:.3f} "
            f"| MRR@10={res['mrr_at_10']:.3f} | nDCG@10={res['ndcg_at_10']:.3f} "
            f"| cold p50={res['cold_p50_ms']:.1f}ms p95={res['cold_p95_ms']:.1f}ms max={res['cold_max_ms']:.1f}ms"
        )
        for role, stats_r in res["by_role"].items():  # type: ignore[union-attr]
            print(
                f"   - {role:8s} (n={stats_r['queries']:2d}): "
                f"R@5={stats_r['recall_at_5']:.3f} MRR@10={stats_r['mrr_at_10']:.3f} nDCG@10={stats_r['ndcg_at_10']:.3f}"
            )

    probes_run, leaks = _run_acl_leakage_matrix(store, queries)
    print(f"ACL leakage matrix: {probes_run} forbidden-role probes -> {leaks} leaks")

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "backend": "postgresql+pgvector",
            "index_report": index_report,
            "index_seconds": round(index_sec, 2),
            "query_counts_by_role": dict(sorted(role_counts.items())),
            "modes": mode_results,
            "acl_probes": probes_run,
            "acl_leaks": leaks,
        }
        args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    store.close()
    engine.dispose()
    if leaks > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
