# AeroGrid AI — Complete Status, Changes & Real-World Transition Brief

**Date:** December 21, 2026  
**Repository Base:** `46c124c` (`origin/main`)  
**Tracked Files:** `211` (before this brief)  
**CI Status:** **Green** (`lint-security-frontend`: 42s, `test-live-services`: 1m 25s, total **1m 33s**)  
**Security Audit (Mini ReviewSentinel `50dc31bc1734b6e0`):** `APPROVED_WITH_WARNINGS | LOW | 0 HIGH / 0 MEDIUM / 47 LOW`

---

## 1. Executive Summary

AeroGrid AI has completed its full engineering hardening phase. It is now a **clean, tested, CI-green, PostgreSQL 16 + `pgvector 1.0` enterprise AI assistant foundation** with zero SQLite remaining, zero dynamic SQL risks, zero hardcoded secrets, a verified Next.js 16 standalone Docker image with per-request nonce CSP, and crash-safe ingestion leases.

**The next challenge is NOT more refactoring — it is making AeroGrid AI genuinely useful in the real world** (beyond seeded sample datasets and static PDFs): connecting real live enterprise knowledge sources, real operational databases/APIs, real SSO/RBAC identity & ACL sync, completing the live Next.js 16 cutover, and operating reliably for concurrent employees.

---

## 2. Verified Current Baseline

| Layer | Status | Verified Details |
|---|---|---|
| **Database & Vector Store** | Live | PostgreSQL `16.16` + `pgvector 1.0.0` (`pgvector/pgvector:pg16`), SQLAlchemy 2.0 + `psycopg` v3 async pool with lazy `sync_engine` (`app/db/pool.py`). Alembic migrations at **`0003_ingestion_job_leases`** (`0001` → `0002` → `0003`) applied on both `aerogrid` and `aerogrid_test`. |
| **Hybrid RAG Retrieval** | Live | `pgvector` HNSW (`SET LOCAL hnsw.iterative_scan = 'relaxed_order'`, `hnsw.ef_search = 80`) + `tsvector` GIN (`ts_rank_cd`, bounded OR query) + Reciprocal Rank Fusion (`k=60`) + CPU `LocalOnnxEmbedder` (`bge-small-en-v1.5`). Live `aerogrid`: `285` docs, `2,389` chunks, `609` ACL rows. Verified `112`-query eval: **0 ACL leaks** (`105` forbidden probes), FTS `p50=11.2ms`, Dense `p50=16.2ms`, Hybrid `p50=23.6ms` (`R@5=0.982`). |
| **SQL Catalog & RLS** | Live | Static parameterized catalog (`183` SQL sites, `0` dynamic SQL risk sites). Default-deny `cacheable: bool = False` on `QueryDefinition` (hard-blocks `my.*` personal queries). Idempotent `app/db/schema/postgres_rls.sql` with `NOBYPASSRLS` role `aerogrid_app_ro` + `FORCE ROW LEVEL SECURITY` + InitPlan `NULLIF` predicates (verified returning **`0` rows** without `set_config` in live DB and CI). |
| **Split Redis Layer** | Ready | `redis-state` (`64mb` `noeviction` + AOF) and `redis-cache` (`256mb` `allkeys-lru`, `-@scripting`) Compose services + hardened ACL templates (`deploy/redis/users-*.acl.template`). Fail-fast distinct-endpoint & production-auth validation in `app/config.py`. `CacheCoordinator` (`app/cache.py`) with SHA-256 principal isolation, strictly monotonic `ag:epoch:*` invalidation, circuit breaker, and fail-closed bypass wired into `app/main.py`, `app/db/service.py`, and `app/documents/hybrid.py`. |
| **Ingestion Pipeline** | Foundation Ready | Alembic `0002_ingestion_jobs` + `0003_ingestion_job_leases` (`lease_expires_at`, `worker_id`, `max_attempts`, expired-lease index). `IngestionJobQueue` (`app/documents/ingestion.py`) with `FOR UPDATE SKIP LOCKED`, `heartbeat()`, and post-commit `bump_epoch("rag")`. Hardened parsers (`app/documents/parsers.py`) with 25 MB cap, magic-byte validation, `.docx` ZIP-bomb/traversal/encryption guards, and `defusedxml`. |
| **Auth & Security** | Verified | Local PBKDF2 + OIDC RS256 JWKS (`tests/security/test_oidc_simulation.py` **7/7 passing**). Seeded dev usernames aligned with `employees.sub` (`alice.employee`/`OPS`, `bob.engineer`/`ENG`, `carol.hr`/`HR`, `dave.analyst`/`FIN`, `admin.root`/`SEC`). `audit_hardcoded_secrets.py` exits `0` (`0` findings), `bandit -r app scripts -ll` exits `0`, `ruff check --select F,E9` exits `0`. |
| **Observability & CI** | Green | Low-cardinality Prometheus helpers (`app/metrics.py`, multiprocess-safe), extracted `app/routers/health.py` (`/health/live`, `/health/ready`, internal `/metrics` blocked with `404` in Nginx), and `.github/workflows/ci.yml` passing **double green** (`1m 33s`). |
| **Frontend (Next.js 16)** | Container Verified | `frontend/enterprise-intranet-ai-assistant1/` on **Next.js `16.5.3`** Turbopack, `output: 'standalone'`, `poweredByHeader: false`, `dangerouslyAllowSVG: false`, dynamic nonce CSP (`proxy.ts` + `await connection()` + `ThemeProvider nonce`), `HttpOnly` cookie/CSRF + `ReadableStream` SSE `streamChat()` (`lib/api.ts`), real sign-in dialog (`token-dialog.tsx`), `pnpm-workspace.yaml` overrides (`0` high/critical prod advisories). Docker image `aerogrid-frontend:check` built & smoke-tested (HTTP `200`, fresh nonce per request, `X-Powered-By` stripped). |
| **Edge Proxy (Nginx)** | Hardened | Shared `deploy/nginx-security-headers.conf` (prevents `location`-level `add_header` from dropping HSTS/X-Frame-Options/CSP), static CSP removed from `/`, `/metrics` blocked (`404`), SSE `proxy_buffering off` / `read_timeout 180s` (FastAPI emits `X-Accel-Buffering: no`). |
| **Local LLM** | Live | Ollama (`qwen2.5:1.5b`, `q8_0` KV cache, `keep_alive=-1`, `flash_attention=1`) + optional `llm_warmup_on_startup` (`app/llm/service.py`). Cold `17.4s`, warm `0.48s`. |

---

## 3. Complete Change Log (Since Initial PostgreSQL Migration)

| Commit | Summary |
|---|---|
| `0def12c` | Added Ollama KV/keep-alive Compose profile and optional startup 1-token warmup. |
| `09ba856` | Aligned seeded dev usernames with `employees.sub` (`alice.employee`, `bob.engineer`, `carol.hr`, `dave.analyst`, `admin.root`). |
| `69532ae` | Enabled `pgvector 1.0` `hnsw.iterative_scan='relaxed_order'`, `ef_search=80`; isolated OIDC test settings. |
| `1b5996f` | De-bloated repo (`-17,877` lines, compressed 4.61 MB PNGs → 43 KB, removed orphaned `frontend/src/` stub & duplicate lockfile). |
| `4363776` | Fixed OIDC admin fixture (`audit:read`); migrated live `aerogrid` users to `employees.sub`. |
| `5680fdf` | Added split `redis-state` / `redis-cache` Compose, ACL templates, and `CacheCoordinator`. |
| `d547449` | Added modular `app/routers/ui_summary.py` (`GET /api/v1/ui/summary`, ACL-scoped counts). |
| `ae2ac7a` | Hardened `app/db/schema/postgres_rls.sql` (idempotent `NOBYPASSRLS` + InitPlan `NULLIF`). |
| `4d23b1b` | Purged Next.js mock API routes & `lib/demo-backend.ts`; added standalone nonce CSP `proxy.ts`. |
| `e187f52` | Migrated `docs/STAGING_RUNBOOK.md` completely off SQLite to PostgreSQL 16 + `pg_dump`. |
| `ac261a5` | Added Alembic `0002_ingestion_jobs` + `IngestionJobQueue` (`FOR UPDATE SKIP LOCKED`). |
| `115e042` | Made `PostgresPool.sync_engine` lazy (zero idle sync pools in async workers). |
| `1964bd6` | Added starter `tests/eval/human_eval_v1.jsonl` (10 seed rows across 5 archetypes). |
| `dcb1c64` | Wired optional split `CacheCoordinator` into `app/main.py` lifespan & `/api/v1/admin/metrics`. |
| `da47192` | Added Next.js 16 standalone `Dockerfile` and Compose `frontend` profile. |
| `81a45db` | Updated `ARCHITECTURE_WALKTHROUGH.md` with Mermaid flowcharts & audit roadmap. |
| `ad872f8` | Action 1: Nginx shared security headers, hardened Redis ACL templates, Next.js `>=16.4.5` & dynamic nonce CSP. |
| `fc07d67` | Updated `pnpm-lock.yaml` to `next 16.5.3` inside `node:22-alpine`. |
| `5b7d72c` | Added `make_test_credential()` helper and replaced static literals in `ui_summary` & injection tests. |
| `764cdf8` | Action 2: `app/metrics.py`, `app/routers/health.py`, Nginx `/metrics` block, `.github/workflows/ci.yml`. |
| `e093f46` | Action 3: fail-fast split Redis validation, default-deny SQL `cacheable` flag, `CacheCoordinator` wired into SQL & RAG. |
| `aaff1e2` | Action 5: Alembic `0003_ingestion_job_leases`, `heartbeat()`/reclaim, `app/documents/parsers.py`. |
| `038816a` | Action 4: `HttpOnly` cookie/CSRF + `ReadableStream` SSE `streamChat()`, real login dialog in Next.js. |
| `10bb5b7` | Replaced retired username & static negative-test password in `deploy/validate_staging_e2e.py`. |
| `c143f53`–`46c124c` | Added frontend `.dockerignore` (548.8 MB → 3.5 KB context), fixed CI `ruff`/Bandit `B310`/RLS/test fixtures/`shadcn` placement, and added `pnpm-workspace.yaml` overrides (`browserslist`, `source-map-js`, `nanoid`) → **CI double green**. |

---

## 4. What Is Still "Demo-Like" vs Real-World Production Ready

These are the exact gaps we want Gemini Deep Research to design practical, lean solutions for:

1. **Knowledge Sources (No Live Connectors Yet):** Currently relies on staged static files (`285` Docker/K8s docs in `aerogrid`) rather than real live connectors (Google Drive, SharePoint/OneDrive, Confluence, Notion, Slack, Git repositories, internal wiki, or incremental SMB/S3 file drops) with automatic **ACL sync & deletion propagation**.
2. **Ingestion Worker Runtime & Admin Upload UI:** `IngestionJobQueue` (`0003_ingestion_job_leases`) and `parsers.py` exist, **but** there is no running background worker process (`app/workers/ingestion_worker.py`) and no admin upload/connector-management API or UI yet.
3. **Structured Data Sources (Sample Enterprise Schema Only):** `ENTERPRISE_QUERY_CATALOG` queries seeded synthetic tables (`employees`, `leave_balances`, `it_tickets`, `budget_approvals`) instead of connecting to real internal ERP/HRIS/ITSM/BI systems (Jira, Linear, ServiceNow, BambooHR, SAP, read-replica Postgres/Snowflake) with safe schema discovery & human-approved query onboarding.
4. **Real Identity, SSO & SCIM Sync:** OIDC verification is tested (`7/7`), **but** there is no live IdP integration (Keycloak/Authentik/Entra ID/Okta), no browser Authorization Code + PKCE callback route, and no automated group-to-role/department/clearance sync on offboarding or team transfer.
5. **Frontend Cutover:** Next.js 16 container builds and serves fresh nonces, **but** `app/static/` is still served on FastAPI `/`, `hooks/use-assistant.ts` and `components/assistant/sidebar.tsx` are not yet fully wired to `streamChat()` + `/api/v1/ui/summary`, and there is no `/admin` view yet.
6. **Multi-User LLM & Eval Loop:** Ollama (`qwen2.5:1.5b`) is ideal for 1–4 users; multi-user production needs vLLM/llama.cpp sizing, prompt/tool-call accuracy testing, and a real user-feedback + golden evaluation loop (`tests/eval/human_eval_v1.jsonl` + thumbs up/down + hallucination/citation grounding checks).
7. **Deployment & Operations:** No single one-command turnkey deployment (Docker Compose / Helm / TLS / backups / alerting / log aggregation) tailored for a real small-to-mid-size company (e.g., 25–200 employees).
