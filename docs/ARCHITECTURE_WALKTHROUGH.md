# AeroGrid AI — Complete Architecture & System Walkthrough

**Snapshot Date:** 2026-12-19  
**Git HEAD:** `88c4296` (`origin/main`)  
**Primary Database:** PostgreSQL 16.16 + `pgvector 1.0.0` (container `aerogrid-postgres`, loopback `127.0.0.1:5432`)  
**Local LLM:** Ollama `qwen2.5:1.5b` (`http://127.0.0.1:11434/v1`, 100% GPU)  
**Test Status:** **241 / 241 passed** against real PostgreSQL 16 + `pgvector` (`aerogrid_test`); **175 SQL sites, 0 dynamic SQL risk sites**

---

## 1. Executive Summary

AeroGrid AI is a self-hosted, privacy-first enterprise intranet AI assistant built with **FastAPI**, **LangGraph**, **MCP-style schema-validated tools**, **PostgreSQL 16 + `pgvector`**, and an **offline CPU ONNX embedding model (`BAAI/bge-small-en-v1.5`, 384-dim)**.

It lets employees ask natural-language questions over:
1. **Authorized internal documents** (Markdown, TXT, PDF) via **permission-aware hybrid RAG** (`tsvector` GIN full-text search + `pgvector` HNSW cosine KNN fused with Reciprocal Rank Fusion `k=60`).
2. **Approved enterprise relational data** via **static, reviewed, parameterized SQL catalog queries** (zero model-generated SQL).

There are **zero SQLite / `sqlite-vec` dependencies** remaining in `app/`, `tests/`, `migrations/`, `deploy/`, or `scripts/`.

---

## 2. Repository Structure (213 Tracked Files)

| Path | Files | Role |
| --- | ---: | --- |
| `app/` | 38 | FastAPI backend, auth/RBAC, DB pool/catalog, hybrid RAG, LangGraph orchestration, MCP tools, guardrails, static SPA UI (`app/static/`) |
| `frontend/` | 65 | Separate Next.js 16 / React 19 / TypeScript / Tailwind 4 modular frontend (`frontend/enterprise-intranet-ai-assistant1/`) |
| `tests/` | 33 | Unit, integration, and security test suites running against real PostgreSQL 16 + `pgvector` (`TEST_DATABASE_URL`) |
| `migrations/` | 3 | Alembic migration environment + `0001_initial_postgres_pgvector.py` |
| `deploy/` | 16 | `docker-compose.yml` (`pgvector/pgvector:pg16`, Nginx, FastAPI, optional Redis profile, optional vLLM profile), `Dockerfile`, smoke/rotation scripts |
| `scripts/` | 10 | Corpus stager, RAG evaluator, enterprise DB seeder, dev account seeder, AST secret & SQL auditors |
| `docs/` | 15 | Runbooks, provenance, deployment, orchestration, validation docs + this walkthrough |
| `sample_docs/` | 8 | Small demo Markdown documents + `.acl.json` sidecars |
| Root | 25 | `pyproject.toml`, `alembic.ini`, `.env.example`, `.gitleaks.toml`, `.pre-commit-config.yaml`, `.secrets.baseline`, `conftest.py`, `README.md`, `Test.ipynb`, 10 `benchmark_*.json`, `deep-research-report.md`, `build_sanitized_bundle.py`, `verify_bundle.py`, `image.png`, `LICENSE` |

**Local gitignored runtime artifacts (NOT in zip):** `.env`, `.venv/`, `.git/`, `data/` (`corpus_bundle/`, `_eval_corpus_subset/`), `models/bge-small-en-v1.5/`, `*.sqlite3*`, `*.zip`, `__pycache__/`, `node_modules/`.

---

## 3. End-to-End Architecture & Request Flow

```mermaid
flowchart TD
    U[Employee Browser<br/>http://127.0.0.1:8000] -->|1. HttpOnly Cookie or Bearer JWT| API[FastAPI App<br/>app/main.py]
    API -->|2. Pure-ASGI request/correlation ID middleware| AUTH[(PostgreSQL: users, user_roles,<br/>session_revocations)]
    AUTH -->|3. Live roles, department_code, clearance_level| API
    API -->|4. Load owner-scoped turn history| MEM[(PostgreSQL: chat_sessions, messages)]
    API -->|5. Bounded multi-hop loop| LG[LangGraph Orchestrator<br/>app/orchestration/graph.py]
    LG <-->|6. LLM inference via admission lock| ADM[PostgresAdmission / RedisLeaseAdmission<br/>app/llm/admission.py]
    ADM <--> LLM[Ollama qwen2.5:1.5b / vLLM<br/>127.0.0.1:11434/v1]
    LG -->|7. Schema-validated tool calls| MCP[MCP Tool Registry<br/>app/orchestration/mcp.py]
    MCP -->|search_documents| RAG[HybridDocumentStore<br/>app/documents/hybrid.py]
    MCP -->|query_database| DB[DatabaseQueryService<br/>app/db/service.py]
    RAG -->|8a. Query embedding on CPU ONNX| ONNX[BAAI/bge-small-en-v1.5<br/>384-dim float32]
    ONNX -->|8b. ACL+Dept+Clearance pre-filtered<br/>HNSW cosine + GIN ts_rank_cd + RRF k=60| PGVEC[(PostgreSQL: documents,<br/>document_acls, document_chunks)]
    DB -->|8c. Read-only tx + :ctx_* binding + RLS| PGDATA[(PostgreSQL: 6 enterprise tables)]
    PGVEC -->|9. Untrusted evidence tags| LG
    PGDATA -->|9. Untrusted evidence tags| LG
    LG -->|10. Sanitize, persist turn, stream SSE + citations| U
```

### Request Lifecycle
1. **Middleware & Headers (`app/main.py`):** Pure-ASGI `RequestContextMiddleware` propagates `X-Request-ID` / `X-Correlation-ID` and emits structured completion logs (including `exc_info=True` on unhandled 500s).
2. **Authentication & Authorization (`app/auth/`):**
   - Modes: `development` (HS256 dev tokens), `local` (PBKDF2-HMAC-SHA256 at 600,000 iterations in PostgreSQL), `oidc` (RS256/ES256 JWKS verification).
   - Browser sessions use `HttpOnly` cookie `assistant_session` + double-submit CSRF cookie `assistant_csrf`. API clients use `Authorization: Bearer <jwt>`.
   - `get_auth_state()` checks session revocation, active status, `token_version`, live roles, `department_code`, and `clearance_level` in a **single PostgreSQL round-trip**.
   - `ROLE_PERMISSION_MAP` is deny-by-default. Unmapped roles receive zero permissions.
3. **Conversation Memory (`app/orchestration/memory.py`):**
   - Reads/writes `chat_sessions` + `messages` strictly scoped to `owner_subject` (cross-user access returns `403`).
   - Enforces `conversation_max_history_messages` and `conversation_history_char_budget`.
4. **Bounded Multi-Hop Orchestration (`app/orchestration/graph.py`):**
   - LangGraph state loop (`reason -> tool -> ... -> synthesize`), capped by `ORCHESTRATION_MAX_ITERATIONS` (default `3`).
   - Supports both JSON tool-calling fallback and native OpenAI tool calling (`LLM_NATIVE_TOOL_CALLING`).
   - Wraps all retrieved chunks and database rows in randomized `<untrusted_evidence_*>` tags to defend against indirect prompt injection.
5. **Admission Control (`app/llm/admission.py`):**
   - Three backends configured via `LLM_ADMISSION_BACKEND`:
     - `local`: in-process semaphore/queue (single worker or `WEB_CONCURRENCY <= LLM_MAX_CONCURRENT_GENERATIONS`).
     - `postgres`: cross-worker ACID leases using `pg_advisory_xact_lock(724910234)` on `llm_leases`, `llm_queue`, `llm_metrics`.
     - `redis`: **already implemented** (`RedisLeaseAdmission`) using atomic Lua sorted-set leases + hash metrics (not yet enabled by default or paired with a running Redis container).
6. **Output Sanitization & Streaming (`app/guardrails.py`, `app/main.py`):**
   - Strips zero-width/bidi/control characters from inputs and leaked `<untrusted_evidence_*>` scaffolding from outputs.
   - `POST /api/v1/chat/stream` emits SSE events (`status`, `token`, `citation`, `done`) with `X-Accel-Buffering: no`.

---

## 4. Database & Vector Database Layer (PostgreSQL 16 + `pgvector`)

- **Connection Pool (`app/db/pool.py`):**
  - Single driver: **`psycopg` v3** (`3.3.10`) + `psycopg-pool` (`3.3.4`) + **`SQLAlchemy[asyncio]==2.0.36`** + **`pgvector 0.4.2`**.
  - Rejects `sqlite://` or any non-PostgreSQL scheme in `normalize_postgres_url()`.
  - Provides pooled `AsyncEngine` (`postgresql+psycopg_async://`) and sync `Engine` (`postgresql+psycopg://`) with `pool_pre_ping=True`, `pool_recycle=1800`, and `pgvector` codec registration.
  - Read-only catalog engine enforces `default_transaction_read_only=on`, `SET TRANSACTION READ ONLY`, `statement_timeout`, and per-transaction `set_config('app.ctx_*', ..., true)` for PostgreSQL Row-Level Security (`app/db/schema/postgres_rls.sql`).
- **Alembic Schema (`migrations/versions/0001_initial_postgres_pgvector.py`):**
  - No auto-`CREATE TABLE` on startup; migrations run explicitly via `alembic upgrade head`.
  - **22 tables total:**
    - Identity & Audit: `roles`, `permissions`, `role_permissions`, `users`, `user_roles`, `session_revocations`, `audit_logs`
    - Hybrid RAG: `documents`, `document_acls`, `document_chunks`
    - Conversations: `chat_sessions`, `messages`
    - LLM Admission: `llm_leases`, `llm_queue`, `llm_metrics`
    - Enterprise Catalog (+ sample): `employee_directory`, `departments`, `employees`, `leave_balances`, `it_tickets`, `engineering_services`, `budget_approvals`
  - **Key Vector & Full-Text Indexes on `document_chunks`:**
    - `idx_document_chunks_embedding_hnsw`: `USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)`
    - `idx_document_chunks_search_vector_gin`: `USING gin (search_vector)` where `search_vector` is a `GENERATED ALWAYS AS (...) STORED` weighted `tsvector` (`title` = A, `section_path` = B, `content` = C)
    - `idx_document_chunks_doc_id` and `UNIQUE (doc_id, chunk_index)`

---

## 5. Permission-Aware Hybrid RAG (`app/documents/hybrid.py`)

- **Embeddings:** `LocalOnnxEmbedder` loads `models/bge-small-en-v1.5/model.onnx` (FP32, 133 MB, 384-dim) via `onnxruntime` + `tokenizers` + `numpy`. Zero PyTorch, zero GPU VRAM, zero outbound network calls at runtime.
- **Query Execution:** Separate parameterized SQL queries for:
  - **FTS leg (`_FTS_CANDIDATES_SQL`):** Bounded alphanumeric OR `to_tsquery('english', :query_text)` (max 16 unique tokens, injection-proof) ranked by `ts_rank_cd`.
  - **Dense leg (`_VEC_CANDIDATES_SQL`):** `pgvector` cosine distance `dc.embedding <=> CAST(:query_vec AS vector)`.
  - **Fusion:** Reciprocal Rank Fusion (`k=60`) + chunk hydration + per-document diversity cap (`max_chunks_per_doc=2`) + bounded in-memory TTL cache (`BoundedTTLCache`, key includes generation, mode, query, roles, department, clearance, `top_k`).
- **Pre-Filtering (Before Any Chunk Reaches the LLM):**
  1. `d.min_clearance_level <= :clearance_level` (defaults resolved from role: `employee=1`, `engineer=2`, `hr=2`, `analyst=3`, `admin=4`)
  2. `d.department_code IS NULL OR d.department_code = :department_code OR :is_admin = TRUE`
  3. `EXISTS (SELECT 1 FROM document_acls a WHERE a.doc_id = d.doc_id AND a.role_name = ANY(CAST(:roles AS text[])))`
  - Missing or malformed `.acl.json` / `_acl_policy.json` skips ingestion (fail-closed).

### Current Corpus State
- **Staged (`data/corpus_bundle/`):** 798 documents (11,421 chunks) — Kubernetes docs (CC-BY-4.0), Docker docs (Apache-2.0), 45 internal-style `svc-core-01..45` runbooks, 100 HR policy bulletins (`strova-ai/hr-policies-qa-dataset`, MIT), 100 CUAD contracts (`theatticusproject/cuad`, CC-BY-4.0).
- **Indexed in live PostgreSQL (`aerogrid`):** 285 documents / 2,389 chunks / 609 ACL rows (`01_general_employee`: 28, `02_engineering`: 100, `03_hr_people`: 100, `04_analyst_legal`: 12, `05_security_admin`: 45).
- **Enterprise relational seed (`aerogrid`):** 1,233 rows (`departments`: 8, `employees`: 150, `leave_balances`: 450, `it_tickets`: 400, `engineering_services`: 45, `budget_approvals`: 180).

---

## 6. Approved SQL Catalog (`app/db/catalog.py`)

- `DB_CATALOG=enterprise` (default, 8 reviewed static `SELECT` queries):
  - `my.leave_balance`, `my.open_tickets` (bound to `:ctx_sub`)
  - `my.department_open_tickets` (bound to `:ctx_department`)
  - `enterprise.employee_directory_search` (escaped `LIKE`)
  - `engineering.service_catalog` (requires `engineering:read`, links to `runbooks/svc-core-*.md`)
  - `hr.department_leave_summary` (requires `hr:read`)
  - `finance.budget_approvals`, `finance.department_budget_utilization` (requires `admin:diagnostics`)
- `DB_CATALOG=sample` (3 legacy queries on `employee_directory`, kept for legacy tests).
- Static startup gate (`validate_catalog_static_safety`) rejects semicolons, SQL comments, and DDL/DML verbs.
- Caller-supplied parameters starting with `ctx_`, `_ctx_`, `sys_`, `internal_` raise `ParameterSmugglingError` and log `db_param_smuggling_blocked`.

---

## 7. Measured Benchmarks & Verification

### Real PostgreSQL 16 + `pgvector` RAG Evaluation (285 docs / 2,389 chunks / 112 queries)
- Indexing: `329.07s` cold (FP32 ONNX CPU, 8 threads); **`0.22s` incremental** (285 reused, 0 skipped).

| Mode | Queries | Recall@5 | MRR@10 | nDCG@10 | Cold p50 | Cold p95 | Max |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fts` (`tsvector` GIN) | 112 | 1.000 | 0.963 | 0.972 | 11.2 ms | 20.7 ms | 27.1 ms |
| `dense` (`pgvector` HNSW) | 112 | 0.973 | 0.965 | 0.969 | 16.2 ms | 22.2 ms | 22.9 ms |
| `hybrid` (RRF `k=60`) | 112 | 0.982 | 0.961 | 0.971 | 23.6 ms | 35.8 ms | 44.0 ms |

- **ACL Leakage Matrix:** `105` forbidden-role probes → **`0` leaks**.
- **Note:** Auto-generated queries from headings/titles favor exact lexical matching (`fts`). Paraphrased/semantic queries need a separate human-curated eval set.

### Ollama Inference Latency (`qwen2.5:1.5b`, 100% GPU)
- Cold first request: `17.4s` (10-token prompt); full RAG prompts hit `LLM_REQUEST_TIMEOUT_SECONDS=60` when cold.
- Warm request: **`0.48s`** (10-token prompt).

### Automated Tests & Static Audits
- `pytest --ignore=tests/security/test_oidc_simulation.py` against real PostgreSQL `aerogrid_test`: **`241 passed, 0 failed`** (`160.30s`).
- `scripts/audit_sql_entrypoints.py`: **`175` SQL sites, `0` dynamic SQL risk sites**.
- `detect-secrets` v1.5.0 baseline (`.secrets.baseline`): **0 findings in `app/`**, 76 benign entries verified across tests/metadata.
- `app/auth/accounts.py` has **0 hardcoded fallback passwords** (`DEV_DEMO_PASSWORD_*` env vars only).

---

## 8. Key Architectural Gaps & Cleanup Candidates (For Deep Research Review)

### A. Redis Integration (Planned Next)
- `RedisLeaseAdmission` already exists in `app/llm/admission.py` and `deploy/docker-compose.yml` has a `profiles: ["redis"]` service (`redis:7.4-alpine`), **but**:
  - `redis` Python package is not yet listed in `pyproject.toml` optional extras.
  - Per-worker in-memory `BoundedTTLCache` (`app/documents/hybrid.py`, `app/db/service.py`, `app/main.py` department lookup) is **not shared or invalidated across workers**.
  - No Redis-backed distributed rate limiting, embedding cache, session/revocation cache, or async ingestion job queue exists yet.

### B. Dual Frontends & UX Issues
- **Two separate frontends exist:**
  1. `app/static/` (vanilla React via local scripts, **actually served by FastAPI** at `http://127.0.0.1:8000`). Has hardcoded sidebar sample inquiries/knowledge counts (`12 docs`, `v4.2`, `9 docs`) and uses non-streaming/basic error rendering in places.
  2. `frontend/enterprise-intranet-ai-assistant1/` (Next.js 16 / React 19 / TypeScript / Tailwind 4 — **not wired into `docker-compose.yml`** and contains demo-backend fallbacks).
- Browser session auth shows no Quick Sign In buttons unless `DEV_DEMO_PASSWORD_*` is present in the Uvicorn process env; `alice.chen` / `bob.smith` / `david.miller` / `emma.watson` / `admin.system` in `seed_dev_accounts.py` do **not** match `employees.sub` (`alice.employee`, `bob.engineer`, `carol.hr`, `dave.analyst`, `admin.root`).

### C. Backend & Repo Bloat / Cleanup Candidates
- Root clutter: 10 historical `benchmark_*.json` files, `deep-research-report.md`, `Test.ipynb` (old Colab/SQLite script), `build_sanitized_bundle.py`, `verify_bundle.py`, `image.png`.
- `app/documents/service.py` is now a thin wrapper around `app/documents/hybrid.py` (`DocumentIndexer` -> `HybridDocumentStore`).
- `SAMPLE_QUERY_CATALOG` in `app/db/catalog.py` (and `employee_directory` table in Alembic) exists only for legacy tests/demos.
- `app/main.py` (`1,184` lines) mixes middleware, lifecycle, auth, admin, chat, SSE streaming, conversations, MCP, and static file serving — candidate for splitting into FastAPI `APIRouter` modules if justified.
- `app/db/pool.py` maintains both sync `Engine` and `AsyncEngine` pools; many FastAPI endpoints still run sync store methods via `anyio.to_thread.run_sync(...)` instead of pure async `psycopg` v3.
- Historical docs (`docs/STAGING_RUNBOOK.md`, `docs/BENCHMARKS.md`, `docs/COLAB_VALIDATION.md`) still mention the previous SQLite staging setup (`test_runbook_commands_and_python311_syntax_consistency` parses `docs/STAGING_RUNBOOK.md`).
- Unfinished blueprint items:
  - Full 798-doc (11,421-chunk) index + human-curated semantic eval set (vs auto-generated heading queries).
  - INT8 quantized ONNX embedder (`model_quantized.onnx`) to cut indexing time & RAM.
  - Automated document ingestion / file-watcher / upload API (currently manual script or `POST /api/v1/admin/documents/reindex`).
  - Live `tests/security/test_oidc_simulation.py` fixture (`_env_file=None`).
  - `deploy/docker-compose.yml` does not yet include an Ollama/dev profile or Next.js frontend service.
  - Live observability (OpenTelemetry / Prometheus metrics, slow-query & HNSW recall monitoring).
