"""Air-gapped hybrid RAG engine on PostgreSQL 16 + pgvector (HNSW) + tsvector (GIN) + RRF (k=60).

Runs embeddings strictly on CPU via ONNX Runtime + tokenizers (zero PyTorch, zero GPU VRAM,
zero outbound network calls at runtime). All retrieval queries strictly enforce ACL roles,
department boundaries, and clearance level BEFORE returning chunks to the LLM.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

import fitz
from sqlalchemy import Engine, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.service import DEFAULT_ROLE_CLEARANCE, Identity, resolve_clearance_level
from app.cache import BoundedTTLCache
from app.db.pool import create_postgres_async_engine, create_postgres_sync_engine
from app.documents.models import SearchResult, SourceCitation

BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
EMBEDDING_DIM = 384
SUPPORTED_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".pdf"})
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_DEFAULT_ALLOWED_ROLES = frozenset({"employee", "engineer", "hr", "analyst", "admin"})


class TextEmbedder(Protocol):
    dimension: int

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...
    def embed_query(self, query: str) -> list[float]: ...


def reciprocal_rank_fusion(
    fts_ids: Sequence[int],
    vec_ids: Sequence[int],
    k: int = 60,
    w_fts: float = 1.0,
    w_vec: float = 1.0,
) -> list[tuple[int, float]]:
    """Combine ranked lexical and dense chunk IDs via rank-based Reciprocal Rank Fusion."""
    scores: dict[int, float] = {}
    for rank, cid in enumerate(fts_ids, start=1):
        scores[cid] = scores.get(cid, 0.0) + (w_fts / (k + rank))
    for rank, cid in enumerate(vec_ids, start=1):
        scores[cid] = scores.get(cid, 0.0) + (w_vec / (k + rank))
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def format_pgvector(vector: Sequence[float] | bytes) -> str:
    """Serialize a float vector (or little-endian float32 bytes) to pgvector text syntax."""
    if isinstance(vector, (bytes, bytearray)):
        if len(vector) % 4 != 0:
            raise ValueError("Vector byte buffer length must be a multiple of 4")
        count = len(vector) // 4
        values = struct.unpack(f"<{count}f", vector)
    else:
        values = tuple(float(v) for v in vector)
    return "[" + ",".join(f"{v:.7f}" for v in values) + "]"


def sanitize_tsquery_input(query: str, max_tokens: int = 16) -> str:
    """Build a bounded, operator-injection-proof PostgreSQL OR tsquery string."""
    if not query:
        return ""
    cleaned = query.replace("\x00", " ").strip()
    tokens = re.findall(r"[A-Za-z0-9]{2,64}", cleaned)
    if not tokens:
        return ""
    deduped: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        if low in seen:
            continue
        seen.add(low)
        deduped.append(low)
        if len(deduped) >= max_tokens:
            break
    return " | ".join(deduped)


class LocalOnnxEmbedder:
    """Strictly offline CPU-only ONNX embedder for BAAI/bge-small-en-v1.5 (384-dim)."""

    def __init__(
        self,
        model_dir: Path,
        dimension: int = EMBEDDING_DIM,
        max_length: int = 512,
        intra_op_threads: int = 4,
    ) -> None:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self._np = np
        self.dimension = dimension
        self._max_length = max_length

        tokenizer_path = model_dir / "tokenizer.json"
        if not tokenizer_path.is_file():
            raise FileNotFoundError(f"Offline tokenizer not found: {tokenizer_path}")
        model_path = model_dir / "model_quantized.onnx"
        if not model_path.is_file():
            model_path = model_dir / "model.onnx"
        if not model_path.is_file():
            raise FileNotFoundError(f"Offline ONNX model not found in {model_dir}")

        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self._tokenizer.enable_truncation(max_length=max_length)
        self._tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = intra_op_threads
        opts.enable_cpu_mem_arena = False  # Keep worker RAM flat after batch indexing
        self._session = ort.InferenceSession(
            str(model_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self._input_names = {inp.name for inp in self._session.get_inputs()}

    def _encode_batch(self, texts: Sequence[str], batch_size: int = 32) -> list[list[float]]:
        np = self._np
        vectors: list[list[float]] = []
        for start in range(0, len(texts), batch_size):
            batch = list(texts[start : start + batch_size])
            encodings = self._tokenizer.encode_batch(batch)
            input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
            attention_mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)
            feeds: dict[str, object] = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
            }
            if "token_type_ids" in self._input_names:
                feeds["token_type_ids"] = np.zeros_like(input_ids)
            hidden = self._session.run(None, feeds)[0]
            # CLS pooling (standard BGE v1.5 retrieval pooling) + L2 normalization
            pooled = hidden[:, 0, :].astype(np.float32)
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            norms = np.where(norms == 0.0, 1.0, norms)
            normalized = pooled / norms
            for row in normalized:
                vectors.append(row.astype(np.float32).tolist())
        return vectors

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        return self._encode_batch(texts)

    def embed_query(self, query: str) -> list[float]:
        prompt = f"{BGE_QUERY_PREFIX}{query}" if len(query.split()) <= 25 else query
        return self._encode_batch([prompt], batch_size=1)[0]


@dataclass(frozen=True)
class HybridSearchHit:
    chunk_id: int
    doc_id: str
    rel_path: str
    title: str
    section_path: str
    page_number: int | None
    content: str
    rrf_score: float


@dataclass(frozen=True)
class DocumentAclMetadata:
    allowed_roles: frozenset[str]
    department_code: str | None
    min_clearance_level: int


def _split_words(text_body: str, target_words: int = 240, overlap_words: int = 36) -> list[str]:
    words = text_body.split()
    if not words:
        return []
    if len(words) <= target_words:
        return [" ".join(words)]
    parts: list[str] = []
    step = max(1, target_words - overlap_words)
    for start in range(0, len(words), step):
        window = words[start : start + target_words]
        if window:
            parts.append(" ".join(window))
        if start + target_words >= len(words):
            break
    return parts


def extract_structured_chunks(
    path: Path,
    raw_bytes: bytes,
    target_words: int = 240,
    overlap_words: int = 36,
) -> tuple[str, list[tuple[str, int | None, str]]]:
    """Extract (title, [(section_path, page_number, chunk_text), ...]) from Markdown, TXT, or PDF."""
    title = path.stem.replace("_", " ").replace("-", " ").strip() or path.name
    chunks: list[tuple[str, int | None, str]] = []

    if path.suffix.lower() == ".pdf":
        with fitz.open(stream=raw_bytes, filetype="pdf") as pdf:
            for page in pdf:
                page_text = " ".join(page.get_text("text").split())
                for part in _split_words(page_text, target_words, overlap_words):
                    chunks.append((f"{title} > Page {page.number + 1}", page.number + 1, part))
        return title, chunks

    body = raw_bytes.decode("utf-8", errors="replace")
    headings: list[str] = [title]
    buffer_lines: list[str] = []

    def flush() -> None:
        paragraph = " ".join(" ".join(buffer_lines).split())
        buffer_lines.clear()
        if not paragraph:
            return
        section_path = " > ".join(headings)
        for part in _split_words(paragraph, target_words, overlap_words):
            chunks.append((section_path, None, f"[{section_path}] {part}"))

    for line in body.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            flush()
            level = len(m.group(1))
            heading = m.group(2).strip()
            if level == 1 and len(headings) == 1:
                title = heading
                headings = [heading]
            else:
                headings = headings[:level] + [heading]
        else:
            buffer_lines.append(line)
    flush()
    return title, chunks


def resolve_acl_metadata(path: Path, root: Path) -> DocumentAclMetadata | None:
    """Hierarchical fail-closed ACL resolution from .acl.json sidecar or nearest _acl_policy.json."""
    sidecar = path.with_name(f"{path.name}.acl.json")
    candidates: list[Path] = [sidecar]
    current = path.parent
    while True:
        candidates.append(current / "_acl_policy.json")
        if current == root or current.parent == current:
            break
        current = current.parent

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
            roles = payload["allowed_roles"]
            if not (isinstance(roles, list) and roles and all(isinstance(r, str) and r for r in roles)):
                return None
            allowed_roles = frozenset(roles)
            raw_dept = payload.get("department_code")
            dept = raw_dept.strip() if isinstance(raw_dept, str) and raw_dept.strip() else None
            raw_clearance = payload.get("min_clearance_level")
            if isinstance(raw_clearance, int) and not isinstance(raw_clearance, bool) and raw_clearance >= 0:
                min_clearance = raw_clearance
            else:
                min_clearance = min((DEFAULT_ROLE_CLEARANCE.get(r, 1) for r in allowed_roles), default=1)
            return DocumentAclMetadata(
                allowed_roles=allowed_roles,
                department_code=dept,
                min_clearance_level=min_clearance,
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return None


def resolve_acl_roles(path: Path, root: Path) -> frozenset[str]:
    meta = resolve_acl_metadata(path, root)
    return meta.allowed_roles if meta is not None else frozenset()


_FTS_CANDIDATES_SQL = text(
    """
    SELECT dc.chunk_id
    FROM document_chunks dc
    JOIN documents d ON d.doc_id = dc.doc_id
    WHERE dc.search_vector @@ to_tsquery('english', :query_text)
      AND d.min_clearance_level <= :clearance_level
      AND (
          d.department_code IS NULL
          OR d.department_code = :department_code
          OR :is_admin = TRUE
      )
      AND EXISTS (
          SELECT 1 FROM document_acls a
          WHERE a.doc_id = d.doc_id AND a.role_name = ANY(CAST(:roles AS text[]))
      )
    ORDER BY ts_rank_cd(dc.search_vector, to_tsquery('english', :query_text)) DESC,
             dc.chunk_id ASC
    LIMIT :cand_k
    """
)

_VEC_CANDIDATES_SQL = text(
    """
    SELECT dc.chunk_id
    FROM document_chunks dc
    JOIN documents d ON d.doc_id = dc.doc_id
    WHERE d.min_clearance_level <= :clearance_level
      AND (
          d.department_code IS NULL
          OR d.department_code = :department_code
          OR :is_admin = TRUE
      )
      AND EXISTS (
          SELECT 1 FROM document_acls a
          WHERE a.doc_id = d.doc_id AND a.role_name = ANY(CAST(:roles AS text[]))
      )
    ORDER BY dc.embedding <=> CAST(:query_vec AS vector) ASC,
             dc.chunk_id ASC
    LIMIT :cand_k
    """
)

_HYDRATE_CHUNKS_SQL = text(
    """
    SELECT
        dc.chunk_id, dc.doc_id, d.rel_path, d.title,
        dc.section_path, dc.page_number, dc.content
    FROM document_chunks dc
    JOIN documents d ON d.doc_id = dc.doc_id
    WHERE dc.chunk_id = ANY(CAST(:chunk_ids AS bigint[]))
    """
)


class HybridDocumentStore:
    """PostgreSQL 16 + pgvector (HNSW) + tsvector (GIN) hybrid RAG store with strict ACL pre-filtering.

    Schema must be created via Alembic migrations (`alembic upgrade head`); no DDL runs on startup.
    """

    def __init__(
        self,
        database_url: str | None = None,
        *,
        embedder: TextEmbedder | None = None,
        engine: Engine | None = None,
        async_engine: AsyncEngine | None = None,
        dimension: int = EMBEDDING_DIM,
        cache_ttl_seconds: float = 30.0,
        cache_max_size: int = 256,
        pool_size: int = 10,
        max_overflow: int = 20,
        cache_coordinator: Any = None,
    ) -> None:
        self._cache_coordinator = cache_coordinator
        if engine is not None:
            self._engine = engine
            self._owns_engine = False
        elif database_url:
            self._engine = create_postgres_sync_engine(
                database_url, pool_size=pool_size, max_overflow=max_overflow
            )
            self._owns_engine = True
        else:
            raise ValueError("HybridDocumentStore requires a PostgreSQL database_url or engine")

        if async_engine is not None:
            self._async_engine = async_engine
            self._owns_async_engine = False
        elif database_url:
            self._async_engine = create_postgres_async_engine(
                database_url, pool_size=pool_size, max_overflow=max_overflow
            )
            self._owns_async_engine = True
        else:
            self._async_engine = None
            self._owns_async_engine = False

        self._embedder = embedder
        self._dimension = dimension
        self._generation = 0
        self._cache: BoundedTTLCache[tuple[Any, ...], list[HybridSearchHit]] = BoundedTTLCache(
            max_size=cache_max_size, ttl_seconds=cache_ttl_seconds
        )

    def index_corpus(
        self,
        corpus_dir: Path,
        max_files: int | None = None,
        prune_missing: bool = True,
    ) -> dict[str, int]:
        """Incrementally index supported files inside corpus_dir into PostgreSQL + pgvector."""
        if self._embedder is None:
            raise ValueError("HybridDocumentStore.index_corpus requires an embedder")

        root = corpus_dir.resolve(strict=True)
        now = datetime.now(timezone.utc)
        indexed = reused = skipped = total_chunks = 0
        seen_paths: set[str] = set()

        with self._engine.begin() as conn:
            existing = {
                row[1]: (row[0], row[2], row[3])
                for row in conn.execute(
                    text("SELECT doc_id, rel_path, file_sha256, acl_sha256 FROM documents")
                ).fetchall()
            }
            all_files = [
                p
                for p in sorted(root.rglob("*"))
                if p.is_file()
                and not p.is_symlink()
                and p.suffix.lower() in SUPPORTED_SUFFIXES
                and not p.name.endswith(".acl.json")
                and p.name != "_acl_policy.json"
            ]
            if max_files is not None:
                all_files = all_files[:max_files]

            for path in all_files:
                resolved = path.resolve(strict=True)
                try:
                    rel_path = resolved.relative_to(root).as_posix()
                except ValueError:
                    skipped += 1
                    continue
                seen_paths.add(rel_path)
                acl = resolve_acl_metadata(resolved, root)
                if acl is None or not acl.allowed_roles:
                    skipped += 1
                    continue
                raw_bytes = resolved.read_bytes()
                file_sha = hashlib.sha256(raw_bytes).hexdigest()
                acl_material = (
                    ",".join(sorted(acl.allowed_roles))
                    + f"|dept={acl.department_code or ''}|clr={acl.min_clearance_level}"
                )
                acl_sha = hashlib.sha256(acl_material.encode("utf-8")).hexdigest()
                doc_id = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:24]

                prev = existing.get(rel_path)
                if prev is not None and prev[1] == file_sha and prev[2] == acl_sha:
                    reused += 1
                    continue

                try:
                    title, extracted = extract_structured_chunks(resolved, raw_bytes)
                except (OSError, ValueError, fitz.FileDataError):
                    skipped += 1
                    continue
                if not extracted:
                    skipped += 1
                    continue

                chunk_texts = [c[2] for c in extracted]
                embeddings = self._embedder.embed_documents(chunk_texts)

                conn.execute(text("DELETE FROM document_chunks WHERE doc_id = :id"), {"id": doc_id})
                conn.execute(text("DELETE FROM document_acls WHERE doc_id = :id"), {"id": doc_id})
                conn.execute(
                    text(
                        """
                        INSERT INTO documents (
                            doc_id, rel_path, title, file_sha256, acl_sha256,
                            mime_type, department_code, min_clearance_level, indexed_at
                        )
                        VALUES (
                            :doc_id, :rel_path, :title, :file_sha, :acl_sha,
                            :mime_type, :dept, :clearance, :indexed_at
                        )
                        ON CONFLICT (doc_id) DO UPDATE SET
                            rel_path = EXCLUDED.rel_path,
                            title = EXCLUDED.title,
                            file_sha256 = EXCLUDED.file_sha256,
                            acl_sha256 = EXCLUDED.acl_sha256,
                            mime_type = EXCLUDED.mime_type,
                            department_code = EXCLUDED.department_code,
                            min_clearance_level = EXCLUDED.min_clearance_level,
                            indexed_at = EXCLUDED.indexed_at
                        """
                    ),
                    {
                        "doc_id": doc_id,
                        "rel_path": rel_path,
                        "title": title,
                        "file_sha": file_sha,
                        "acl_sha": acl_sha,
                        "mime_type": resolved.suffix.lower(),
                        "dept": acl.department_code,
                        "clearance": acl.min_clearance_level,
                        "indexed_at": now,
                    },
                )
                conn.execute(
                    text("INSERT INTO document_acls (doc_id, role_name) VALUES (:doc_id, :role)"),
                    [{"doc_id": doc_id, "role": r} for r in sorted(acl.allowed_roles)],
                )
                chunk_rows = []
                for idx, ((section_path, page_num, text_body), emb_vec) in enumerate(
                    zip(extracted, embeddings)
                ):
                    if len(emb_vec) != self._dimension:
                        raise ValueError(
                            f"Embedding dimension mismatch: expected {self._dimension}, got {len(emb_vec)}"
                        )
                    c_sha = hashlib.sha256(text_body.encode("utf-8")).hexdigest()
                    chunk_rows.append(
                        {
                            "doc_id": doc_id,
                            "chunk_index": idx,
                            "title": title,
                            "section_path": section_path,
                            "page_number": page_num,
                            "content": text_body,
                            "content_sha256": c_sha,
                            "embedding": format_pgvector(emb_vec),
                        }
                    )
                conn.execute(
                    text(
                        """
                        INSERT INTO document_chunks (
                            doc_id, chunk_index, title, section_path, page_number,
                            content, content_sha256, embedding
                        )
                        VALUES (
                            :doc_id, :chunk_index, :title, :section_path, :page_number,
                            :content, :content_sha256, CAST(:embedding AS vector)
                        )
                        """
                    ),
                    chunk_rows,
                )
                total_chunks += len(chunk_rows)
                indexed += 1

            if prune_missing:
                stale_ids = [
                    stale_id for stale_rel, (stale_id, _, _) in existing.items() if stale_rel not in seen_paths
                ]
                for stale_id in stale_ids:
                    conn.execute(text("DELETE FROM documents WHERE doc_id = :id"), {"id": stale_id})

        self._generation += 1
        if self._cache_coordinator is not None and hasattr(self._cache_coordinator, "bump_epoch"):
            self._cache_coordinator.bump_epoch("rag")
        self._cache.clear()
        return {
            "indexed_documents": indexed,
            "reused_documents": reused,
            "skipped_documents": skipped,
            "indexed_chunks": total_chunks,
        }

    def _build_query_params(
        self,
        query: str,
        identity: Identity,
        top_k: int,
        cand_k: int,
        mode: str,
    ) -> tuple[tuple[Any, ...], dict[str, Any]] | None:
        if "documents:search" not in identity.permissions:
            return None
        roles = tuple(sorted(r for r in identity.roles if r in _DEFAULT_ALLOWED_ROLES))
        if not roles or not query.strip():
            return None

        use_fts = mode in ("hybrid", "fts", "bm25")
        use_vec = mode in ("hybrid", "dense") and self._embedder is not None
        if not use_fts and not use_vec:
            return None

        bounded_k = max(1, min(top_k, 50))
        query_text = sanitize_tsquery_input(query)
        dept = identity.department or ""
        clearance = resolve_clearance_level(frozenset(roles), getattr(identity, "clearance_level", None))
        is_admin = "admin" in roles
        cache_key = (self._generation, mode, query_text.lower(), roles, dept, clearance, bounded_k)

        query_vec_str: str | None = None
        if use_vec and self._embedder is not None:
            query_vec_str = format_pgvector(self._embedder.embed_query(query))

        params = {
            "use_fts": use_fts,
            "use_vec": use_vec,
            "query_text": query_text,
            "query_vec": query_vec_str,
            "roles": list(roles),
            "department_code": dept,
            "clearance_level": clearance,
            "is_admin": is_admin,
            "cand_k": max(bounded_k * 2, cand_k),
            "fetch_k": bounded_k * 4,
            "rrf_k": 60,
            "w_fts": 1.0,
            "w_vec": 1.0,
        }
        return cache_key, params

    def _diversify_rows(
        self,
        rows: Sequence[Any],
        top_k: int,
        max_chunks_per_doc: int,
    ) -> list[HybridSearchHit]:
        bounded_k = max(1, min(top_k, 50))
        hits: list[HybridSearchHit] = []
        per_doc_count: dict[str, int] = {}
        for row in rows:
            doc_id = str(row["doc_id"])
            if per_doc_count.get(doc_id, 0) >= max_chunks_per_doc:
                continue
            per_doc_count[doc_id] = per_doc_count.get(doc_id, 0) + 1
            hits.append(
                HybridSearchHit(
                    chunk_id=int(row["chunk_id"]),
                    doc_id=doc_id,
                    rel_path=str(row["rel_path"]),
                    title=str(row["title"]),
                    section_path=str(row["section_path"]),
                    page_number=row["page_number"],
                    content=str(row["content"]),
                    rrf_score=round(float(row["rrf_score"]), 6),
                )
            )
            if len(hits) >= bounded_k:
                break
        return hits

    def search(
        self,
        query: str,
        identity: Identity,
        top_k: int = 5,
        cand_k: int = 40,
        max_chunks_per_doc: int = 2,
        mode: str = "hybrid",
    ) -> list[HybridSearchHit]:
        """Execute permission-filtered pgvector HNSW + tsvector ts_rank_cd fused with RRF (k=60)."""
        if "documents:search" not in identity.permissions:
            return []
        roles = tuple(sorted(r for r in identity.roles if r in _DEFAULT_ALLOWED_ROLES))
        if not roles or not query.strip():
            return []
        bounded_k = max(1, min(top_k, 50))
        norm_q = sanitize_tsquery_input(query).lower()
        dept = identity.department or ""
        clearance = resolve_clearance_level(frozenset(roles), getattr(identity, "clearance_level", None))
        cache_key = (self._generation, mode, norm_q, roles, dept, clearance, bounded_k)
        if self._cache_coordinator is not None:
            raw_cached = self._cache_coordinator.get_rag_results(
                mode, bounded_k, roles, clearance, dept or None, ("admin" in roles), norm_q
            )
            if raw_cached is not None:
                return [HybridSearchHit(**item) for item in raw_cached]
        else:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return list(cached)

        built = self._build_query_params(query, identity, bounded_k, cand_k, mode)
        if built is None:
            return []
        _, params = built
        with self._engine.connect() as conn:
            fts_ids: list[int] = []
            if params["use_fts"] and params["query_text"]:
                fts_ids = [
                    int(r[0])
                    for r in conn.execute(
                        _FTS_CANDIDATES_SQL,
                        {
                            "query_text": params["query_text"],
                            "roles": params["roles"],
                            "department_code": params["department_code"],
                            "clearance_level": params["clearance_level"],
                            "is_admin": params["is_admin"],
                            "cand_k": params["cand_k"],
                        },
                    ).fetchall()
                ]
            vec_ids: list[int] = []
            if params["use_vec"] and params["query_vec"] is not None:
                conn.execute(text("SET LOCAL hnsw.iterative_scan = 'relaxed_order'"))
                conn.execute(text("SET LOCAL hnsw.ef_search = 80"))
                vec_ids = [
                    int(r[0])
                    for r in conn.execute(
                        _VEC_CANDIDATES_SQL,
                        {
                            "query_vec": params["query_vec"],
                            "roles": params["roles"],
                            "department_code": params["department_code"],
                            "clearance_level": params["clearance_level"],
                            "is_admin": params["is_admin"],
                            "cand_k": params["cand_k"],
                        },
                    ).fetchall()
                ]
            fused = reciprocal_rank_fusion(fts_ids, vec_ids, k=60)
            if not fused:
                return []
            fetch_ids = [cid for cid, _ in fused[: params["fetch_k"]]]
            score_map = dict(fused[: params["fetch_k"]])
            raw_rows = conn.execute(
                _HYDRATE_CHUNKS_SQL, {"chunk_ids": fetch_ids}
            ).mappings().fetchall()
        row_by_id = {int(r["chunk_id"]): r for r in raw_rows}
        ordered_rows = [
            {**dict(row_by_id[cid]), "rrf_score": score_map[cid]}
            for cid in fetch_ids
            if cid in row_by_id
        ]
        hits = self._diversify_rows(ordered_rows, bounded_k, max_chunks_per_doc)
        if self._cache_coordinator is not None:
            self._cache_coordinator.set_rag_results(
                mode,
                bounded_k,
                roles,
                clearance,
                dept or None,
                ("admin" in roles),
                norm_q,
                [
                    {
                        "chunk_id": h.chunk_id,
                        "doc_id": h.doc_id,
                        "rel_path": h.rel_path,
                        "title": h.title,
                        "section_path": h.section_path,
                        "page_number": h.page_number,
                        "content": h.content,
                        "score": h.score,
                        "min_clearance_level": h.min_clearance_level,
                        "department_code": h.department_code,
                    }
                    for h in hits
                ],
            )
        else:
            self._cache.set(cache_key, hits)
        return list(hits)

    async def search_async(
        self,
        query: str,
        identity: Identity,
        top_k: int = 5,
        cand_k: int = 40,
        max_chunks_per_doc: int = 2,
        mode: str = "hybrid",
    ) -> list[HybridSearchHit]:
        """Async pgvector HNSW + tsvector ts_rank_cd hybrid search via SQLAlchemy AsyncEngine."""
        if self._async_engine is None:
            import asyncio

            return await asyncio.to_thread(
                self.search, query, identity, top_k, cand_k, max_chunks_per_doc, mode
            )
        if "documents:search" not in identity.permissions:
            return []
        roles = tuple(sorted(r for r in identity.roles if r in _DEFAULT_ALLOWED_ROLES))
        if not roles or not query.strip():
            return []
        bounded_k = max(1, min(top_k, 50))
        norm_q = sanitize_tsquery_input(query).lower()
        dept = identity.department or ""
        clearance = resolve_clearance_level(frozenset(roles), getattr(identity, "clearance_level", None))
        cache_key = (self._generation, mode, norm_q, roles, dept, clearance, bounded_k)
        if self._cache_coordinator is not None:
            raw_cached = self._cache_coordinator.get_rag_results(
                mode, bounded_k, roles, clearance, dept or None, ("admin" in roles), norm_q
            )
            if raw_cached is not None:
                return [HybridSearchHit(**item) for item in raw_cached]
        else:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return list(cached)

        built = self._build_query_params(query, identity, bounded_k, cand_k, mode)
        if built is None:
            return []
        _, params = built
        async with self._async_engine.connect() as conn:
            fts_ids: list[int] = []
            if params["use_fts"] and params["query_text"]:
                fts_res = await conn.execute(
                    _FTS_CANDIDATES_SQL,
                    {
                        "query_text": params["query_text"],
                        "roles": params["roles"],
                        "department_code": params["department_code"],
                        "clearance_level": params["clearance_level"],
                        "is_admin": params["is_admin"],
                        "cand_k": params["cand_k"],
                    },
                )
                fts_ids = [int(r[0]) for r in fts_res.fetchall()]
            vec_ids: list[int] = []
            if params["use_vec"] and params["query_vec"] is not None:
                await conn.execute(text("SET LOCAL hnsw.iterative_scan = 'relaxed_order'"))
                await conn.execute(text("SET LOCAL hnsw.ef_search = 80"))
                vec_res = await conn.execute(
                    _VEC_CANDIDATES_SQL,
                    {
                        "query_vec": params["query_vec"],
                        "roles": params["roles"],
                        "department_code": params["department_code"],
                        "clearance_level": params["clearance_level"],
                        "is_admin": params["is_admin"],
                        "cand_k": params["cand_k"],
                    },
                )
                vec_ids = [int(r[0]) for r in vec_res.fetchall()]
            fused = reciprocal_rank_fusion(fts_ids, vec_ids, k=60)
            if not fused:
                return []
            fetch_ids = [cid for cid, _ in fused[: params["fetch_k"]]]
            score_map = dict(fused[: params["fetch_k"]])
            hyd_res = await conn.execute(_HYDRATE_CHUNKS_SQL, {"chunk_ids": fetch_ids})
            raw_rows = hyd_res.mappings().fetchall()
        row_by_id = {int(r["chunk_id"]): r for r in raw_rows}
        ordered_rows = [
            {**dict(row_by_id[cid]), "rrf_score": score_map[cid]}
            for cid in fetch_ids
            if cid in row_by_id
        ]
        hits = self._diversify_rows(ordered_rows, bounded_k, max_chunks_per_doc)
        if self._cache_coordinator is not None:
            self._cache_coordinator.set_rag_results(
                mode,
                bounded_k,
                roles,
                clearance,
                dept or None,
                ("admin" in roles),
                norm_q,
                [
                    {
                        "chunk_id": h.chunk_id,
                        "doc_id": h.doc_id,
                        "rel_path": h.rel_path,
                        "title": h.title,
                        "section_path": h.section_path,
                        "page_number": h.page_number,
                        "content": h.content,
                        "score": h.score,
                        "min_clearance_level": h.min_clearance_level,
                        "department_code": h.department_code,
                    }
                    for h in hits
                ],
            )
        else:
            self._cache.set(cache_key, hits)
        return list(hits)

    def search_documents(
        self,
        query: str,
        identity: Identity,
        limit: int = 5,
        mode: str = "hybrid",
    ) -> list[SearchResult]:
        """Adapter returning standard SearchResult items for DocumentSearchMCPTool."""
        effective_mode = mode if (mode != "hybrid" or self._embedder is not None) else "fts"
        hits = self.search(query, identity, top_k=limit, mode=effective_mode)
        return [
            SearchResult(
                content=h.content,
                citation=SourceCitation(document_id=h.doc_id, filename=h.rel_path, page=h.page_number),
                score=h.rrf_score,
            )
            for h in hits
        ]

    async def aclose(self) -> None:
        if self._owns_async_engine and self._async_engine is not None:
            await self._async_engine.dispose()
        if self._owns_engine:
            self._engine.dispose()

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()


def allowed_roles_all() -> Iterable[str]:
    return sorted(_DEFAULT_ALLOWED_ROLES)
