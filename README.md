<div align="center">
  <img src="app/static/logo.png" alt="AeroGrid AI logo" width="128" />
  <h1>AeroGrid AI</h1>
  <p><strong>Connected intelligence. Clear direction.</strong></p>
  <p>
    <a href="https://www.python.org/"><img alt="Python 3.11-3.13" src="https://img.shields.io/badge/Python-3.11--3.13-3776AB?style=for-the-badge&logo=python&logoColor=white"></a>
    <a href="https://fastapi.tiangolo.com/"><img alt="FastAPI" src="https://img.shields.io/badge/API-FastAPI-009688?style=for-the-badge&logo=fastapi&logoColor=white"></a>
    <a href="https://www.postgresql.org/"><img alt="PostgreSQL 16 + pgvector" src="https://img.shields.io/badge/PostgreSQL%2016-pgvector-4169E1?style=for-the-badge&logo=postgresql&logoColor=white"></a>
    <a href="https://redis.io/"><img alt="Redis" src="https://img.shields.io/badge/Cache-Redis%207.4-DC382D?style=for-the-badge&logo=redis&logoColor=white"></a>
    <a href="docs/ORCHESTRATION_MCP.md"><img alt="LangGraph" src="https://img.shields.io/badge/Orchestration-LangGraph-1C3C3C?style=for-the-badge"></a>
    <a href="frontend/enterprise-intranet-ai-assistant1/package.json"><img alt="Next.js 16" src="https://img.shields.io/badge/UI-Next.js%2016-000000?style=for-the-badge&logo=nextdotjs&logoColor=white"></a>
    <a href="docs/DEPLOYMENT.md"><img alt="Private deployment" src="https://img.shields.io/badge/Deployment-Private%20Network-17324D?style=for-the-badge&logo=docker&logoColor=white"></a>
  </p>
</div>

A private, self-hosted enterprise intranet AI assistant built for strict access control, zero-dynamic-SQL safety, hybrid document retrieval, and air-gapped or private-VPC deployment.

All retrieval, database querying, authentication, auditing, and inference stay inside your controlled environment. Every query enforces role-based access control (RBAC), department scoping, clearance levels, and PostgreSQL Row-Level Security (RLS) before any context reaches the language model.

---

## Verified Project Baseline

| Area | Current State |
|---|---|
| **Database & Vector Store** | PostgreSQL `16.16` + `pgvector 1.0.0` (`pgvector/pgvector:pg16`), SQLAlchemy 2.0 + `psycopg` v3 async pool with lazy `sync_engine`, Alembic migrations `0001` through `0005`. Zero SQLite in code, Docker, tests, or repo root. |
| **Hybrid RAG** | `pgvector` HNSW (`SET LOCAL hnsw.iterative_scan = 'relaxed_order'`, `ef_search = 80`) + `tsvector` GIN (`ts_rank_cd`, bounded OR query) + Reciprocal Rank Fusion (`k=60`) + CPU ONNX embeddings (`bge-small-en-v1.5`). |
| **Live Index Metrics** | `285` indexed documents, `2,389` chunks, `609` ACL rows. Verified `112`-query eval: `0` ACL leaks across `105` forbidden-role probes; FTS `p50=11.2ms`, Dense `p50=16.2ms`, Hybrid `p50=23.6ms` (`R@5=0.982`). |
| **SQL Safety & RLS** | Static parameterized catalog + declarative YAML external catalog validator (`183` SQL sites, `0` dynamic SQL risks). Default-deny SQL caching (personal `my.*` queries are never cached). `NOBYPASSRLS` role `aerogrid_app_ro` with InitPlan `NULLIF` policies returns `0` rows without `set_config`. |
| **Caching & Admission** | Split Redis architecture: `redis-state` (`64mb`, `noeviction`, AOF) for distributed LLM leases and invalidation epochs; `redis-cache` (`256mb`, `allkeys-lru`, `-@scripting`) for embeddings and ACL-keyed results with fail-closed bypass on outage. |
| **Ingestion & Connectors** | PostgreSQL-native `ingestion_jobs` queue (`FOR UPDATE SKIP LOCKED`, crash-safe lease expiration, heartbeat, priority lanes) + `LocalFSConnector` (`.acl.json` sidecars) + `GitRepoConnector` (commit-SHA diffs) + hardened parsers (25 MB cap, magic-byte validation, `.docx` ZIP-bomb and `defusedxml` guards). |
| **Identity & Revocation** | Local PBKDF2 + OIDC RS256 JWKS (`7/7` security tests passing). Optional `Keycloak 26.8.3` Compose `sso` profile (PKCE `S256`, Full-Group-Path mapper, Back-Channel Logout). `principal_version` in cache keys enables O(1) invalidation on offboarding or department transfer. |
| **Frontend & Edge Proxy** | Next.js `16.5.3` standalone Docker build (non-root Alpine, `HttpOnly` cookie/CSRF + `ReadableStream` SSE client, per-request cryptographic nonce CSP, `X-Powered-By` stripped, `0` high/critical prod advisories) behind Nginx TLS proxy (shared security headers include, `/metrics` blocked externally with `404`). |
| **LLM Inference** | OpenAI-compatible client supporting local Ollama (`qwen2.5:1.5b`, `q8_0` KV cache, `keep_alive=-1`, startup warmup; cold `17.4s`, warm `0.48s`) or vLLM / llama.cpp. |
| **CI & Security Audits** | GitHub Actions CI (`.github/workflows/ci.yml`): `ruff`, `bandit -r app scripts -ll`, SQL/secret audits (`0` findings), Next.js build, `pnpm audit --prod --audit-level=high`, live `pgvector/pgvector:pg16` + `redis:7.4.12-alpine`, Alembic, RLS zero-row check, and full `pytest` suite. |

---

## Security Review

AeroGrid AI is audited continuously with GitHub Actions static/live checks and **Mini ReviewSentinel**:

- **Live Security Review App:** [Mini ReviewSentinel](https://github.com/NithinGJ2005) *(replace with your exact Mini ReviewSentinel Vercel deployment URL)*
- **Latest Scan Result (`50dc31bc1734b6e0`):** `APPROVED_WITH_WARNINGS` | Static Risk: `LOW` | Findings: **`0 HIGH / 0 MEDIUM / 47 LOW`** (all `47` are non-blocking test-fixture advisories inside `tests/`).
- **Local Audits:** `scripts/audit_sql_entrypoints.py` (`0` dynamic SQL risk sites) and `scripts/audit_hardcoded_secrets.py` (`0` findings, exit `0`).

---

## Architecture Flowcharts

### 1. System and Network Architecture

```mermaid
flowchart TD
    User["Employee Browser"] --> Nginx["Nginx Reverse Proxy (TLS, Rate Limits, Shared Security Headers)"]
    Nginx -->|"/"| NextUI["Next.js 16.5.3 Standalone (Nonce CSP, Non-Root Alpine)"]
    Nginx -->|"/api/v1/*"| API["FastAPI App (app/main.py + app/routers/*)"]
    Nginx -.->|"/metrics -> 404"| Blocked["External Scrape Blocked"]

    subgraph ControlPlane["Auth, Caching and Admission"]
        Auth["Authenticator (Local PBKDF2 / OIDC RS256 / Keycloak 26.8.3)"]
        Coord["CacheCoordinator (Fail-Closed, principal_version + Epoch Hashing)"]
        RState["redis-state (64MB noeviction + AOF: Leases, Epochs)"]
        RCache["redis-cache (256MB allkeys-lru, -@scripting: Emb, RAG, SQL)"]
    end

    subgraph Orchestration["Orchestration and Guardrails"]
        Graph["LangGraph Assistant (app/orchestration/graph.py)"]
        Abstain["Evidence-Gated Abstention & Citation Verifier"]
        MCP["MCPToolRegistry (RBAC-Filtered Dispatch)"]
        Embed["LocalOnnxEmbedder (CPU bge-small-en-v1.5)"]
    end

    subgraph DataPlane["Authoritative Data Plane"]
        PG["PostgreSQL 16 + pgvector 1.0.0"]
        HNSW["HNSW Cosine Index (relaxed_order, ef_search=80)"]
        GIN["GIN tsvector Index (ts_rank_cd)"]
        RLS["RLS Policies (aerogrid_app_ro, NOBYPASSRLS, InitPlan NULLIF)"]
        Queue["ingestion_jobs (SKIP LOCKED, Leases, Priority Lanes)"]
    end

    subgraph Inference["Local or Private-VPC LLM"]
        Adm["Admission Control (PostgresAdmission / RedisLeaseAdmission)"]
        LLM["Ollama (dev) / vLLM (multi-user prod)"]
    end

    API --> Auth
    API --> Coord
    Coord -.->|"optional"| RState
    Coord -.->|"optional"| RCache
    API --> Graph
    Graph --> MCP
    Graph --> Abstain
    MCP --> Embed
    MCP --> PG
    PG --- HNSW
    PG --- GIN
    PG --- RLS
    PG --- Queue
    Graph --> Adm
    Adm -.->|"redis backend"| RState
    Adm --> LLM
```

### 2. End-to-End Request Lifecycle (RAG, SQL, and SSE Streaming)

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
    participant L as Admission + LLM

    U->>N: POST /api/v1/chat/stream (HttpOnly Cookie + X-CSRF-Token)
    N->>A: Proxy (proxy_buffering off, read_timeout 180s)
    A->>AU: Verify session/JWT, revocation, live roles, dept, clearance, principal_version
    AU-->>A: Verified Identity
    A->>G: Run orchestration loop with persisted chat_sessions/messages

    alt Knowledge / Policy Query
        G->>R: search_documents(query, identity)
        R->>R: Embed query on CPU (ONNX bge-small-en-v1.5)
        R->>AU: HNSW relaxed_order (ef_search=80) + FTS tsvector GIN with ACL WHERE
        R-->>G: RRF (k=60) fused authorized citations
    else Structured Internal Data Query
        G->>S: query_database(template_id, Pydantic-validated params, identity)
        S->>AU: SET TRANSACTION READ ONLY + statement_timeout + set_config('app.ctx_*', true)
        S-->>G: Parameterized rows (RLS enforced, row cap applied)
    end

    G->>G: Evidence gate (abstain uniformly if authorized evidence is absent/weak)
    G->>L: Acquire bounded admission lease
    L-->>A: Stream SSE (status -> token -> citation -> done)
    A->>A: Verify emitted [doc_id#chunk_id] match authorized context
    A-->>U: Streamed response + verified citations
    A->>AU: Persist message and audit_logs record
```

### 3. Incremental Connector Sync and Ingestion Pipeline

```mermaid
flowchart LR
    Src["Sources (LocalFS / SMB / Git / Admin Upload)"] --> Poll["BaseConnector.poll_changes(cursor)"]
    Poll --> Validate["Fail-Closed ACL Validation (roles / user_sub / external_group)"]
    Validate --> Enqueue["IngestionJobQueue.enqueue() (Active-Job Unique Index)"]
    Enqueue --> Fast["Priority 10 Lane: ACL-Only Update / Delete (Zero Re-Embed)"]
    Enqueue --> Slow["Priority 50 Lane: Content Upsert"]
    Slow --> Parse["Hardened Parsers (25MB Cap, Magic Bytes, ZIP-Bomb / defusedxml)"]
    Parse --> Embed["Chunk + CPU ONNX Embed (OUTSIDE DB Transaction)"]
    Fast --> Tx["Short ACID PostgreSQL Commit"]
    Embed --> Tx
    Tx --> Bump["CacheCoordinator.bump_epoch('rag') (O(1) Invalidation)"]
```

---

## Repository Layout

| Path | Purpose |
|---|---|
| `app/main.py` | FastAPI factory, lifespan (optional LLM warmup, optional split Redis `CacheCoordinator`, clean pool disposal), middleware, core routes. |
| `app/routers/` | Modular routers: `health.py` (`/health/live`, `/health/ready`, internal `/metrics`), `ui_summary.py`, `admin_ingestion.py`, `feedback.py`. |
| `app/auth/` | Local PBKDF2 / OIDC RS256 auth (`service.py`), PostgreSQL account/revocation store (`accounts.py`), atomic `RevocationCascade` & group mapping (`revocation.py`). |
| `app/db/` | `pool.py` (async pool + lazy sync engine), `catalog.py` (static SQL catalog, default-deny caching), `external_catalog.py` (YAML read-only SQL validator), `service.py` (RO + RLS execution), `schema/postgres_rls.sql`. |
| `app/documents/` | `hybrid.py` (`pgvector` HNSW + `tsvector` GIN + RRF), `ingestion.py` (`SKIP LOCKED` queue + leases + heartbeat), `parsers.py` (hardened upload validation). |
| `app/connectors/` | `base.py`, `local_fs.py` (`.acl.json` sidecars + deletions), `git_repo.py` (commit-SHA diffs). |
| `app/workers/` | `ingestion_worker.py` (out-of-band priority-lane worker with `SIGTERM` shutdown). |
| `app/orchestration/` | LangGraph agent (`graph.py`), MCP tool registry (`mcp.py`), conversation memory (`memory.py`), `abstention.py` (uniform non-oracle abstention & citation verifier). |
| `app/llm/` | OpenAI-compatible client with startup warmup (`service.py`), `PostgresAdmission` and `RedisLeaseAdmission` (`admission.py`). |
| `app/cache.py`, `app/metrics.py`, `app/config.py` | Split-Redis `CacheCoordinator`, multiprocess-safe Prometheus metrics, Pydantic `Settings` with strict production invariants. |
| `migrations/versions/` | Alembic `0001_initial_postgres_pgvector.py` through `0005_oidc_sessions_and_feedback.py`. |
| `config/` | `rbac_group_mapping.yaml` and `sql_catalog/example_replica/open_tickets.yaml`. |
| `frontend/enterprise-intranet-ai-assistant1/` | Next.js `16.5.3` standalone app (`Dockerfile`, `.dockerignore`, `proxy.ts` nonce CSP, `pnpm-workspace.yaml` overrides, cookie/CSRF + SSE client). |
| `deploy/` | `docker-compose.yml` (profiles: `ollama`, `redis`, `sso`, `frontend`, `mock-llm`), `nginx.conf`, `nginx-security-headers.conf`, `redis/*.conf` & `*.acl.template`, `keycloak/realm-aerogrid.json`, `prometheus/*.yml`. |
| `scripts/` | `seed_dev_accounts.py`, `seed_enterprise_db.py`, `eval_rag.py`, `audit_sql_entrypoints.py`, `audit_hardcoded_secrets.py`, `backup_postgres.sh`, `backup_restore_drill.sh`, `deploy_turnkey.sh`. |
| `docs/` | `ARCHITECTURE_WALKTHROUGH.md`, `AUDIT_COMPLETION_AND_ROADMAP.md`, `CURRENT_STATUS_AND_REAL_WORLD_BRIEF.md`, `STAGING_RUNBOOK.md`, `SECURITY.md`, `DEPLOYMENT.md`, `BENCHMARKS.md`, `DATA_PROVENANCE.md`, `PERMISSION_MATRIX.md`. |

---

## Quick Start (Local Development)

### Prerequisites
- Python `3.11+`
- Docker Desktop (for `pgvector/pgvector:pg16`)
- Ollama (local LLM serving, e.g., `ollama pull qwen2.5:1.5b`)

### 1. Start PostgreSQL 16 + pgvector and Apply Migrations

```powershell
docker compose -f deploy/docker-compose.yml up -d postgres
Copy-Item .env.example .env
# Edit .env with URL-safe POSTGRES_PASSWORD, DATABASE_URL, and SECRET_KEY

$env:DATABASE_URL = (Select-String -Path .env -Pattern '^DATABASE_URL=(.+)$').Matches.Groups[1].Value
.\.venv\Scripts\python.exe -m alembic upgrade head
```

### 2. Seed Enterprise Data and Local Dev Accounts

```powershell
.\.venv\Scripts\python.exe scripts/seed_enterprise_db.py --database-url $env:DATABASE_URL
.\.venv\Scripts\python.exe scripts/seed_dev_accounts.py --database-url $env:DATABASE_URL
```

Canonical dev accounts (aligned with `employees.sub` so personal `my.*` queries return real rows):
- `alice.employee` (`OPS`, clearance `1`)
- `bob.engineer` (`ENG`, clearance `2`)
- `carol.hr` (`HR`, clearance `2`)
- `dave.analyst` (`FIN`, clearance `3`)
- `admin.root` (`SEC`, clearance `4`)

### 3. Run the Assistant

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

### Turnkey Single-Host Docker Deployment (Linux)

```bash
PROFILES="redis sso frontend" ./scripts/deploy_turnkey.sh
```

Nightly backup and weekly disposable restore drill:

```bash
./scripts/backup_postgres.sh
./scripts/backup_restore_drill.sh
```

---

## Testing and Audits

```bash
# Run full pytest suite against PostgreSQL 16 + pgvector
TEST_DATABASE_URL="postgresql+psycopg://aerogrid:<password>@127.0.0.1:5432/aerogrid_test" pytest -q

# Static security audits
ruff check --select F,E9 app scripts
bandit -r app scripts -ll
python scripts/audit_sql_entrypoints.py
python scripts/audit_hardcoded_secrets.py

# Hybrid RAG evaluation + ACL leakage matrix
python scripts/eval_rag.py --corpus data/corpus_bundle --model models/bge-small-en-v1.5 --database-url "$DATABASE_URL"
```

---

## Further Documentation

- [docs/ARCHITECTURE_WALKTHROUGH.md](docs/ARCHITECTURE_WALKTHROUGH.md) — detailed system walkthrough and flow diagrams.
- [docs/CURRENT_STATUS_AND_REAL_WORLD_BRIEF.md](docs/CURRENT_STATUS_AND_REAL_WORLD_BRIEF.md) — full engineering baseline and commit history.
- [docs/AUDIT_COMPLETION_AND_ROADMAP.md](docs/AUDIT_COMPLETION_AND_ROADMAP.md) — completed audit items and future scaling triggers.
- [docs/STAGING_RUNBOOK.md](docs/STAGING_RUNBOOK.md) — PostgreSQL 16 provisioning, RBAC controls, and `pg_dump` rollback runbook.

---

## License

Licensed under the terms in [LICENSE](LICENSE).
