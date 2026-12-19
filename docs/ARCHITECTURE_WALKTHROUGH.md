# AeroGrid AI — Complete Architecture & Flow Walkthrough

**Last Updated:** December 19, 2026 (`da47192`)  
**Scope:** Private, air-gapped enterprise AI assistant combining **Hybrid RAG** (`pgvector` HNSW + `tsvector` GIN + RRF), **read-only parameterized SQL catalog**, **strict RBAC/clearance/RLS enforcement**, and **local LLM inference**.

For the item-by-item audit scorecard and upcoming roadmap, see [AUDIT_COMPLETION_AND_ROADMAP.md](AUDIT_COMPLETION_AND_ROADMAP.md).

---

## 1. Repository & Live Baseline

- **Tracked files:** `201` (de-bloated from `214`, `-4.56 MB` duplicate PNGs, `-17,877` lines of obsolete artifacts).
- **Database:** PostgreSQL `16.16` + `pgvector 1.0.0` (`pgvector/pgvector:pg16`, Alembic `0002_ingestion_jobs`).
- **Live `aerogrid` database counts:**
  - `users`: `5` (`alice.employee`/`OPS`, `bob.engineer`/`ENG`, `carol.hr`/`HR`, `dave.analyst`/`FIN`, `admin.root`/`SEC`)
  - `documents`: `285` | `document_chunks`: `2,389` | `document_acls`: `609`
  - `ingestion_jobs`: `0` | `chat_sessions`: `6` | `messages`: `34` | `audit_logs`: `1`
  - Enterprise SQL catalog tables: `departments` (`8`), `employees` (`150`), `leave_balances` (`450`), `it_tickets` (`400`), `engineering_services` (`45`), `budget_approvals` (`180`)
- **Security & quality baseline:**
  - SQL injection audit (`scripts/audit_sql_entrypoints.py`): **`183` SQL sites, `0` dynamic SQL risk sites**.
  - `tests/security/test_oidc_simulation.py`: **`7/7` passing** against live PostgreSQL.
  - RLS check (`aerogrid_app_ro` without `set_config`): **`0` rows** returned on `leave_balances`, `it_tickets`, `budget_approvals`.
  - RAG evaluation (`285` docs, `112` queries, `105` forbidden-role probes): **`0` ACL leaks**; FTS `p50=11.2 ms`, Dense `p50=16.2 ms`, Hybrid RRF `p50=23.6 ms` (`R@5=0.982`).

---

## 2. System & Network Architecture Flowchart

```mermaid
flowchart TD
    User["Employee Browser"] --> Nginx["Nginx Reverse Proxy (TLS, Rate Limits, SSE proxy_buffering off)"]
    Nginx -->|"/"| NextUI["Next.js 16 Standalone (opt-in profile, nonce CSP)"]
    Nginx -->|"/api/v1/*"| API["FastAPI App (app/main.py + app/routers/*)"]

    subgraph ControlPlane["Security, Auth & Caching"]
        Auth["Authenticator (Local PBKDF2 / OIDC RS256 JWKS)"]
        Coord["CacheCoordinator (app/cache.py, Fail-Closed Bypass)"]
        RState["redis-state (64MB noeviction + AOF: leases, epochs)"]
        RCache["redis-cache (256MB allkeys-lru: embeddings, RAG/SQL cache)"]
    end

    subgraph Orchestration["LangGraph Orchestration & MCP Tools"]
        Graph["IntranetAssistantService (app/orchestration/graph.py)"]
        MCP["MCPToolRegistry (RBAC-checked tool dispatch)"]
        DocTool["DocumentSearchMCPTool (HybridDocumentStore)"]
        SQLTool["DatabaseQueryMCPTool (DatabaseQueryService)"]
        Embed["LocalOnnxEmbedder (CPU bge-small-en-v1.5)"]
    end

    subgraph DataPlane["Authoritative Data Plane"]
        PG["PostgreSQL 16 + pgvector 1.0.0"]
        HNSW["HNSW Cosine Index (relaxed_order, ef_search=80)"]
        GIN["GIN tsvector Index (ts_rank_cd)"]
        RLS["RLS Policies (aerogrid_app_ro, NOBYPASSRLS, InitPlan NULLIF)"]
        Queue["ingestion_jobs (FOR UPDATE SKIP LOCKED)"]
    end

    subgraph Inference["Air-Gapped Local LLM"]
        Adm["Admission Control (PostgresAdmission / RedisLeaseAdmission)"]
        LLM["Ollama (qwen2.5:1.5b, q8_0 KV) / vLLM (future prod)"]
    end

    API --> Auth
    API --> Coord
    Coord -.->|"optional"| RState
    Coord -.->|"optional"| RCache
    API --> Graph
    Graph --> MCP
    MCP --> DocTool
    MCP --> SQLTool
    DocTool --> Embed
    DocTool --> PG
    SQLTool --> PG
    PG --- HNSW
    PG --- GIN
    PG --- RLS
    PG --- Queue
    Graph --> Adm
    Adm -.->|"redis backend"| RState
    Adm --> LLM
```

---

## 3. End-to-End Chat & Tool Request Flow

```mermaid
sequenceDiagram
    autonumber
    actor U as Employee
    participant N as Nginx
    participant A as FastAPI
    participant AU as Auth / PostgreSQL
    participant G as LangGraph Agent
    participant R as Hybrid RAG (pgvector + FTS)
    participant S as SQL Catalog (RO + RLS)
    participant L as Admission + Ollama

    U->>N: POST /api/v1/chat/stream (+ HttpOnly Cookie & X-CSRF-Token)
    N->>A: Forward (proxy_buffering off, read_timeout 180s)
    A->>AU: Verify JWT/cookie, revocation, live roles, dept & clearance_level
    AU-->>A: Identity(subject, roles, permissions, department, clearance_level)
    A->>G: Run orchestration loop (history from chat_sessions/messages)

    alt Knowledge / Policy Question
        G->>R: search_documents(query, identity)
        R->>R: Embed query on CPU (ONNX bge-small-en-v1.5)
        R->>AU: SET LOCAL hnsw.iterative_scan='relaxed_order', ef_search=80 + ACL WHERE
        R->>AU: FTS tsvector GIN query (bounded OR) + ACL WHERE
        R-->>G: RRF (k=60) fused, ACL-filtered citations
    else Structured Internal Data Question
        G->>S: query_database(template_id, validated_params, identity)
        S->>AU: SET TRANSACTION READ ONLY + statement_timeout + set_config('app.ctx_*', true)
        S-->>G: Parameterized rows (RLS enforced, row cap applied)
    end

    G->>L: Acquire bounded lease (PostgresAdmission or RedisLeaseAdmission)
    L-->>A: Stream SSE events (status -> token -> citation -> done)
    A-->>U: Real-time streamed response + verified citations
    A->>AU: Persist assistant message & audit_logs entry
```

---

## 4. Incremental Document Ingestion & Cache Invalidation Flow

```mermaid
flowchart LR
    Upload["Admin Upload / Corpus Watcher"] --> Validate["Fail-Closed ACL Validation (roles, clearance, dept)"]
    Validate --> Enqueue["IngestionJobQueue.enqueue() (Active-job unique index)"]
    Enqueue --> Table["PostgreSQL ingestion_jobs"]
    Table --> Worker["Worker: SELECT ... FOR UPDATE SKIP LOCKED"]
    Worker --> Parse["Chunk & Embed OUTSIDE DB Transaction"]
    Parse --> Swap["Short ACID Tx: Replace Chunks + Upsert Docs/ACLs"]
    Swap --> Commit["COMMIT"]
    Commit --> Bump["CacheCoordinator.bump_epoch('rag') (O(1) invalidation)"]
```

---

## 5. Directory Map (Core Modules)

| Path | Responsibility |
|---|---|
| `app/main.py` | FastAPI factory, lifespan (optional LLM warmup + optional split Redis `CacheCoordinator` + pool disposal), middleware (`RequestContextMiddleware`, CORS), auth/chat/MCP/admin endpoints. |
| `app/routers/ui_summary.py` | Modular `GET /api/v1/ui/summary` returning real ACL-scoped doc/chunk counts, permitted MCP tools, and SQL templates. |
| `app/config.py` | Pydantic `Settings` with strict production security invariants, empty-`Path` guard, Ollama warmup toggle, and split Redis URLs/timeouts. |
| `app/cache.py` | `BoundedTTLCache` + `CacheCoordinator` (canonical SHA-256 principal hashing, monotonic `ag:epoch:*`, circuit breaker, fail-closed bypass). |
| `app/auth/service.py`, `app/auth/accounts.py` | Local PBKDF2 / OIDC RS256 JWKS auth, `Identity` with `department` & `clearance_level`, `AccountStore` (PostgreSQL), `SessionRevocationStore`. |
| `app/db/pool.py`, `app/db/catalog.py`, `app/db/service.py` | `PostgresPool` (async pool + lazy `sync_engine`), parameterized SQL catalog (`183` SQL sites, `0` dynamic risks), RO transactions + RLS `set_config`. |
| `app/db/schema/postgres_rls.sql` | Idempotent `NOBYPASSRLS` role (`aerogrid_app_ro`) + `FORCE ROW LEVEL SECURITY` + InitPlan `NULLIF` policies. |
| `app/documents/hybrid.py` | `HybridDocumentStore` (`pgvector` HNSW `relaxed_order` + `tsvector` GIN + RRF `k=60`) + CPU `LocalOnnxEmbedder`. |
| `app/documents/ingestion.py` | `IngestionJobQueue` backed by PostgreSQL `ingestion_jobs` (`FOR UPDATE SKIP LOCKED`). |
| `app/llm/service.py`, `app/llm/admission.py` | OpenAI-compatible `LocalLLMClient` (with `warmup_async()`), `BoundedAdmission`, `PostgresAdmission`, and `RedisLeaseAdmission`. |
| `migrations/versions/` | `0001_initial_postgres_pgvector.py`, `0002_ingestion_jobs.py`. |
| `frontend/enterprise-intranet-ai-assistant1/` | Next.js 16 frontend (`output: 'standalone'`, `proxy.ts` nonce CSP, `Dockerfile`, mock routes removed). |
| `app/static/` | Legacy FastAPI-served SPA kept working during local dev until Next.js cutover. |
| `deploy/` | `docker-compose.yml` (`postgres`, `app`, `reverse-proxy`, plus `ollama`, `redis`, `frontend`, `mock-llm` profiles), `nginx.conf` (SSE buffering disabled), `redis/*.conf` & `*.acl.template`. |
| `docs/STAGING_RUNBOOK.md` | PostgreSQL 16 staging provisioning, RBAC rules, and `pg_dump` / `pg_restore` rollback runbook. |
| `scripts/` | `seed_dev_accounts.py`, `seed_enterprise_db.py`, `eval_rag.py`, `audit_sql_entrypoints.py`, `stage_offline_corpus.py`, `build_sanitized_bundle.py`, `verify_bundle.py`. |

---

## 6. How to Run Locally (Quick Reference)

```powershell
# 1. Start PostgreSQL 16 + pgvector (Docker Desktop running)
docker start aerogrid-postgres

# 2. Load DATABASE_URL from .env and run migrations
$env:DATABASE_URL = (Select-String -Path .env -Pattern '^DATABASE_URL=(.+)$').Matches.Groups[1].Value
.\.venv\Scripts\python.exe -m alembic upgrade head

# 3. Start FastAPI (local Ollama running qwen2.5:1.5b)
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

**Canonical dev usernames** (aligned with `employees.sub` so `my.*` personal SQL queries work out of the box):  
`alice.employee` (`OPS`), `bob.engineer` (`ENG`), `carol.hr` (`HR`), `dave.analyst` (`FIN`), `admin.root` (`SEC`).
