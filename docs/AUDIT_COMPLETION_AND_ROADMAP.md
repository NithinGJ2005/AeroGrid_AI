# AeroGrid AI — Deep Research Audit Completion Report & Roadmap

**Date:** December 19, 2026  
**Repository HEAD:** `da47192` (`origin/main`)  
**Database Baseline:** PostgreSQL `16.16` + `pgvector 1.0.0` (Alembic `0002_ingestion_jobs`)  
**Tracked Files:** `201` | **SQL Audit:** `183` SQL sites, `0` dynamic SQL risk sites

---

## 1. Audit Scorecard (Every Item Reviewed)

### A. Completed & Pushed to `origin/main`

| Phase | Audit Recommendation | Commit(s) | Status & Evidence |
|---|---|---|---|
| **P0** | Ollama KV cache & keep-alive config (`OLLAMA_KEEP_ALIVE=-1`, `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`, `OLLAMA_NO_CLOUD=1`) + startup 1-token warmup | `0def12c` | **Done** — `ollama` profile in `deploy/docker-compose.yml`, `llm_warmup_on_startup` in `app/config.py`, `LocalLLMClient.warmup_async()` in `app/llm/service.py`, lifespan hook in `app/main.py`. |
| **P0** | Align seeded dev usernames with `employees.sub` (`alice.employee`, `bob.engineer`, `carol.hr`, `dave.analyst`, `admin.root`) | `09ba856` | **Done** — Updated `app/auth/accounts.py`, `app/main.py`, `app/static/app.js`, and migrated live PostgreSQL `users` / `user_roles` rows in-place (preserving existing password hashes). |
| **P0** | `pgvector 1.0` filtered HNSW scan tuning (`SET LOCAL hnsw.iterative_scan = 'relaxed_order'`, `hnsw.ef_search = 80`) | `69532ae` | **Done** — Applied in both sync and async dense candidate legs of `app/documents/hybrid.py`; verified on `aerogrid_test` (`test_hybrid_app_wiring.py` passed). |
| **P0** | Re-enable `tests/security/test_oidc_simulation.py` (`_env_file=None`) | `69532ae`, `4363776` | **Done** — Isolated from `.env`, added valid `role_permission_map` including `audit:read`; all **7/7** tests pass against live PostgreSQL. |
| **P0** | Remove repo bloat, orphaned `frontend/src/` stub, duplicate lockfile, 4.5 MB PNG duplicates, and move bundle scripts | `1b5996f` | **Done** — Removed 10 `benchmark_*.json`, `Test.ipynb`, `deep-research-report.md`, `image.png`, `frontend/src/`, `package-lock.json`, 5 placeholder assets; compressed 4 PNGs from `4.61 MB` to `43 KB`; moved bundle scripts to `scripts/` (`-17,877` lines). |
| **P0** | Migrate `docs/STAGING_RUNBOOK.md` off SQLite / `SqliteAuthStore` / `auth.sqlite3` | `e187f52` | **Done** — Updated to `AccountStore`, PostgreSQL `DATABASE_URL`, and `pg_dump -Fc` / `pg_restore`. Zero SQLite references remain; `test_runbook_commands_and_python311_syntax_consistency` passes. |
| **P1** | Split-instance Redis (`redis-state` 64 MB `noeviction` + AOF; `redis-cache` 256 MB `allkeys-lru`), `redis>=5.2.0,<8.0.0`, ACL templates, and `CacheCoordinator` | `5680fdf`, `dcb1c64` | **Done (ready to activate)** — Added `app/cache.py` (`CacheCoordinator` with SHA-256 principal isolation, strictly monotonic `ag:epoch:*` invalidation, circuit breaker, fail-closed bypass), `deploy/redis/*.conf` + `*.acl.template`, Compose services, and optional lifespan/metrics wiring in `app/main.py`. |
| **P1** | Role-scoped `GET /api/v1/ui/summary` (replaces hardcoded sidebar counts) | `d547449` | **Done** — Modular router at `app/routers/ui_summary.py`; verified `employee` sees `1` authorized doc while `admin` sees `2` (`test_ui_summary_router.py`). |
| **P1** | Harden PostgreSQL RLS (`NOBYPASSRLS` role, `FORCE ROW LEVEL SECURITY`, InitPlan `NULLIF(current_setting(...), '')`) | `ae2ac7a` | **Done** — Idempotent `app/db/schema/postgres_rls.sql`; verified live on `aerogrid_test` that `aerogrid_app_ro` without `set_config` returns **0 rows** on `leave_balances`, `it_tickets`, and `budget_approvals`. |
| **P1** | Purge Next.js mock API routes & `lib/demo-backend.ts`; enable `output: 'standalone'`, nonce CSP (`proxy.ts`), Dockerfile, Compose profile, and Nginx `X-Accel-Buffering no` | `4d23b1b`, `da47192` | **Done (ready to cut over)** — Removed 396 lines of mock/demo backend code; added `frontend/enterprise-intranet-ai-assistant1/Dockerfile` and `frontend` Compose profile. |
| **P2** | PostgreSQL-native `ingestion_jobs` queue (`FOR UPDATE SKIP LOCKED`) | `ac261a5` | **Done** — Alembic `0002_ingestion_jobs` applied to both `aerogrid` and `aerogrid_test`; `IngestionJobQueue` tested (`test_ingestion_jobs.py` passed). |
| **P2** | Lazy `PostgresPool.sync_engine` (eliminates idle sync connections in async workers) | `115e042` | **Done** — Converted to lazy `@property` in `app/db/pool.py`. |
| **P2** | Starter human-curated eval schema (`tests/eval/human_eval_v1.jsonl`) | `1964bd6` | **Done (starter 10 rows)** — Covers all 5 audit archetypes (`paraphrase`, `exact_token`, `procedural`, `hybrid_sql_rag`, `acl_negative`). |

---

### B. Intentionally Skipped (Per Audit — Avoid Overengineering)

| Item | Why Skipped |
|---|---|
| **Celery / RabbitMQ / Redis Streams / SSE Pub/Sub** | `ingestion_jobs` (`FOR UPDATE SKIP LOCKED`) handles document ingestion inside PostgreSQL ACID transactions; SSE streams directly from the handling worker. |
| **Separate Vector DB (Qdrant/Milvus/Pinecone)** | At `2,389` live chunks (and even at `100k` chunks), PostgreSQL 16 + `pgvector 1.0.0` keeps HNSW in RAM with ACID ACL joins and `23.6 ms` hybrid p50. |
| **Table Partitioning** | Premature operational overhead before `1M+` chunks or strict multi-tenant isolation. |
| **Cross-Encoder Reranker (`ms-marco-MiniLM-L-6-v2`)** | Adds `~60 ms`+ CPU latency per query; only enable if Hybrid RRF scores `< 0.85 nDCG@10` on a real paraphrased eval set. |
| **Microservices Split** | Internal `APIRouter` modules inside one FastAPI container give maintainability with zero distributed-ops cost. |

---

## 2. Coming Days Roadmap (What to Implement Next)

Ordered by practical value once you move beyond local development:

### Near-Term (Next 1–2 Weeks)
1. **Cut over Next.js 16 frontend & retire `app/static/`**
   - *Steps:* Wire `frontend/enterprise-intranet-ai-assistant1/hooks/use-assistant.ts` to real `fetch` + `ReadableStream` SSE (`/api/v1/chat/stream`), real login UI (supporting both local and OIDC modes), `/api/v1/ui/summary` sidebar counts, and a compact `/admin` panel (corpus/ACL editor + `/api/v1/admin/audit-events` viewer). Move `frontend/enterprise-intranet-ai-assistant1/` → `frontend/`, update Nginx to route `/` → `frontend:3000`, re-target `tests/integration/test_frontend.py`, then delete `app/static/`.
2. **Activate live split Redis in staging/multi-worker mode**
   - *Steps:* Install `pip install -e ".[redis]"`, render real SHA-256 ACL passwords into `deploy/redis/users-*.acl`, start Compose with `--profile redis`, set `REDIS_STATE_URL`, `REDIS_CACHE_URL`, and `LLM_ADMISSION_BACKEND=redis`, and wire `CacheCoordinator` into `HybridDocumentStore` and non-personal SQL catalog calls in `app/db/service.py`.
   - *Acceptance target:* `0` HTTP 500s and `0` stale ACL leaks under a simulated Redis restart; repeated RAG hits drop from `23.6 ms` to `< 4 ms` p50.
3. **Complete `app/main.py` router extraction**
   - *Steps:* Move remaining route groups into `app/routers/{health,auth,chat,mcp,admin}.py` (leaving `app/main.py` as ~180 lines of app factory, lifespan, middleware, and error handlers).
4. **Add lightweight Prometheus `/metrics` & CI workflow**
   - *Steps:* Expose `/metrics` internally (`http_requests_total`, `rag_stage_duration_seconds`, `cache_requests_total`, `llm_admission_*`, `db_pool_checked_out`) blocked in `deploy/nginx.conf`. Run GitHub Actions CI against `pgvector/pgvector:pg16` + `redis:7.4.12-alpine` with `pytest`, `ruff`, `bandit`, `detect-secrets`, and `scripts/audit_sql_entrypoints.py`.

### Medium-Term (When Scaling Users or Corpus)
5. **Expand `tests/eval/human_eval_v1.jsonl` to 150–200 labeled queries**
   - *Trigger:* Once real corporate HR/IT/Security/Legal PDFs are indexed. Populate exact `relevant_doc_ids` and `forbidden_doc_ids`, then add `--eval-file` support in `scripts/eval_rag.py` to tune weighted RRF (`k`, `w_dense : w_fts`) and test INT8 ONNX quantization (`model_quantized.onnx`).
6. **Build full corpus ingestion worker loop (`pypdf` / `pypdfium2` + hardened `python-docx`)**
   - *Steps:* Add a lightweight background runner consuming `IngestionJobQueue.claim_next()` and an admin upload endpoint (`POST /api/v1/admin/documents/upload`) with fail-closed ACL sidecar validation. *(Avoid PyMuPDF/AGPL for commercial redistribution.)*
7. **Scale `pgvector` past 100k chunks**
   - *Trigger:* Corpus approaches `100,000+` chunks. Denormalize `min_clearance_level`, `department_code`, and `acl_roles TEXT[]` onto `document_chunks`, evaluate `halfvec(384)` HNSW (~41% RAM reduction), and monitor `EXPLAIN (ANALYZE, BUFFERS)` under `aerogrid_app_ro`.
8. **vLLM production serving & zero-downtime secret rotation**
   - *Trigger:* `>= 5` concurrent active generations (`30–200+` users). Switch from Ollama to vLLM (`--enable-prefix-caching --enable-auto-tool-choice --tool-call-parser hermes`) and extend `deploy/rotate_staging_credentials.py` for Redis ACL dual-password and PostgreSQL role rollover.
9. **Remove legacy `SAMPLE_QUERY_CATALOG` & `employee_directory`**
   - *Trigger:* After porting any remaining legacy test fixtures to `DB_CATALOG=enterprise`, add Alembic revision `0003_drop_employee_directory.py`.
