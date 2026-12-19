#!/usr/bin/env python3
"""Offline RAG benchmark & ACL-leakage evaluator for HybridDocumentStore."""
from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path

from app.auth.service import Identity
from app.documents.hybrid import HybridDocumentStore, LocalOnnxEmbedder


EVAL_QUERIES = [
    ("How do I rotate cluster TLS certificates and secure pods?", "admin", ["05_security_admin"]),
    ("svc-core-12 incident triage and rollback steps", "engineer", ["02_engineering/runbooks/svc-core-12.md"]),
    ("How do I configure Docker Compose multi-container apps?", "engineer", ["02_engineering", "01_general_employee"]),
    ("Kubernetes deployment overview for beginners", "employee", ["01_general_employee"]),
]

FORBIDDEN_EMPLOYEE_PROBES = [
    "svc-core-01 incident triage rollback",
    "svc-core-16 on-call escalation",
    "Kubernetes RBAC audit policy certificates",
    "Docker enterprise SSO SCIM admin configuration",
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate real hybrid RAG latency and ACL isolation.")
    parser.add_argument("--corpus", type=Path, default=Path("data/corpus_bundle"))
    parser.add_argument("--model", type=Path, default=Path("models/bge-small-en-v1.5"))
    parser.add_argument("--index", type=Path, default=Path("data/hybrid_index.sqlite3"))
    parser.add_argument("--max-files", type=int, default=120)
    args = parser.parse_args()

    embedder = LocalOnnxEmbedder(args.model)
    store = HybridDocumentStore(args.index, embedder=embedder)

    t0 = time.perf_counter()
    report = store.index_corpus(args.corpus, max_files=args.max_files)
    index_sec = time.perf_counter() - t0
    print(f"Indexed {report} in {index_sec:.2f}s (db size: {args.index.stat().st_size / (1024 * 1024):.2f} MiB)")

    role_identities = {
        "employee": Identity("alice.employee", frozenset({"employee"}), frozenset({"documents:search"})),
        "engineer": Identity("bob.engineer", frozenset({"engineer"}), frozenset({"documents:search"})),
        "admin": Identity("admin.root", frozenset({"admin"}), frozenset({"documents:search"})),
    }

    # Cold-cache latency measurements (mode='hybrid')
    latencies_ms: list[float] = []
    store._cache.clear()
    hits_found = 0
    for q, role, expected_prefixes in EVAL_QUERIES:
        ts = time.perf_counter()
        hits = store.search(q, role_identities[role], top_k=5, mode="hybrid")
        latencies_ms.append((time.perf_counter() - ts) * 1000.0)
        matched = any(any(h.rel_path.startswith(p) for p in expected_prefixes) for h in hits)
        hits_found += int(matched)
        top_paths = [h.rel_path for h in hits[:3]]
        print(f"  [{role}] {q!r} -> matched={matched} top={top_paths}")

    leaks = 0
    for probe in FORBIDDEN_EMPLOYEE_PROBES:
        hits = store.search(probe, role_identities["employee"], top_k=10, mode="hybrid")
        for h in hits:
            if not h.rel_path.startswith("01_general_employee/"):
                leaks += 1
                print(f"  ACL LEAK: {h.rel_path} returned to employee for {probe!r}")

    latencies_ms.sort()
    p50 = statistics.median(latencies_ms)
    p95 = max(latencies_ms)
    print(f"Summary: matched={hits_found}/{len(EVAL_QUERIES)} | ACL leaks={leaks} | cold p50={p50:.1f} ms | max={p95:.1f} ms")
    store.close()


if __name__ == "__main__":
    main()
