"""Air-gapped hybrid RAG engine: SQLite FTS5 BM25 + sqlite-vec cosine KNN + RRF (k=60).

Runs embeddings strictly on CPU via ONNX Runtime + tokenizers (zero PyTorch, zero GPU VRAM,
zero mmh3/fastembed bloat, zero outbound network calls at runtime).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import fitz

from app.auth.service import Identity
from app.cache import BoundedTTLCache
from app.documents.models import SearchResult, SourceCitation
from app.documents.service import _build_fts_query

BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
EMBEDDING_DIM = 384
SUPPORTED_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".pdf"})
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_DEFAULT_ALLOWED_ROLES = frozenset({"employee", "engineer", "hr", "analyst", "admin"})


class TextEmbedder(Protocol):
    dimension: int

    def embed_documents(self, texts: Sequence[str]) -> list[bytes]: ...
    def embed_query(self, query: str) -> bytes: ...


def reciprocal_rank_fusion(
    bm25_ids: Sequence[int],
    vec_ids: Sequence[int],
    k: int = 60,
    w_bm25: float = 1.0,
    w_vec: float = 1.0,
) -> list[tuple[int, float]]:
    """Combine ranked lexical and dense chunk IDs via rank-based Reciprocal Rank Fusion."""
    scores: dict[int, float] = {}
    for rank, cid in enumerate(bm25_ids, start=1):
        scores[cid] = scores.get(cid, 0.0) + (w_bm25 / (k + rank))
    for rank, cid in enumerate(vec_ids, start=1):
        scores[cid] = scores.get(cid, 0.0) + (w_vec / (k + rank))
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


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

    def _encode_batch(self, texts: Sequence[str], batch_size: int = 32) -> list[bytes]:
        np = self._np
        blobs: list[bytes] = []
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
                blobs.append(row.astype(np.float32).tobytes())
        return blobs

    def embed_documents(self, texts: Sequence[str]) -> list[bytes]:
        if not texts:
            return []
        return self._encode_batch(texts)

    def embed_query(self, query: str) -> bytes:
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


def _load_sqlite_vec(conn: sqlite3.Connection) -> None:
    import sqlite_vec

    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)


def _split_words(text: str, target_words: int = 240, overlap_words: int = 36) -> list[str]:
    words = text.split()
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
                text = " ".join(page.get_text("text").split())
                for part in _split_words(text, target_words, overlap_words):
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


def resolve_acl_roles(path: Path, root: Path) -> frozenset[str]:
    """Hierarchical fail-closed ACL resolution: sidecar .acl.json -> nearest parent _acl_policy.json -> empty."""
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
            if isinstance(roles, list) and all(isinstance(r, str) and r for r in roles):
                return frozenset(roles)
        except (OSError, ValueError, KeyError, TypeError):
            return frozenset()
    return frozenset()


class HybridDocumentStore:
    """Single-file SQLite WAL store combining FTS5 BM25 + sqlite-vec cosine KNN with strict ACL pre-filtering."""

    def __init__(
        self,
        db_path: Path,
        embedder: TextEmbedder,
        dimension: int = EMBEDDING_DIM,
        cache_ttl_seconds: float = 30.0,
        cache_max_size: int = 256,
    ) -> None:
        self._db_path = db_path
        self._embedder = embedder
        self._dimension = dimension
        self._lock = threading.RLock()
        self._local = threading.local()
        self._generation = 0
        self._cache: BoundedTTLCache[tuple[int, str, tuple[str, ...], int], list[HybridSearchHit]] = (
            BoundedTTLCache(max_size=cache_max_size, ttl_seconds=cache_ttl_seconds)
        )
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect_rw(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        _load_sqlite_vec(conn)
        return conn

    def _connect_ro(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "ro_conn", None)
        if conn is None:
            ro_uri = f"file:{self._db_path.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            _load_sqlite_vec(conn)
            self._local.ro_conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect_rw()
            try:
                conn.executescript(
                    f"""
                    CREATE TABLE IF NOT EXISTS documents (
                        doc_id      TEXT PRIMARY KEY,
                        rel_path    TEXT NOT NULL UNIQUE,
                        title       TEXT NOT NULL,
                        file_sha256 TEXT NOT NULL,
                        acl_sha256  TEXT NOT NULL,
                        mime_type   TEXT NOT NULL,
                        indexed_at  TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS document_acls (
                        doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                        role   TEXT NOT NULL,
                        PRIMARY KEY (doc_id, role)
                    );
                    CREATE INDEX IF NOT EXISTS idx_doc_acls_role ON document_acls(role, doc_id);
                    CREATE TABLE IF NOT EXISTS chunks (
                        chunk_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                        doc_id         TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                        chunk_index    INTEGER NOT NULL,
                        section_path   TEXT NOT NULL,
                        page_number    INTEGER,
                        content        TEXT NOT NULL,
                        content_sha256 TEXT NOT NULL,
                        UNIQUE (doc_id, chunk_index)
                    );
                    CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                        title,
                        section_path,
                        content,
                        content='',
                        tokenize='porter unicode61 remove_diacritics 2'
                    );
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec USING vec0(
                        chunk_id INTEGER PRIMARY KEY,
                        embedding float[{self._dimension}] distance_metric=cosine
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def index_corpus(
        self,
        corpus_dir: Path,
        max_files: int | None = None,
        prune_missing: bool = True,
    ) -> dict[str, int]:
        """Incrementally index supported files inside corpus_dir into FTS5 + sqlite-vec."""
        root = corpus_dir.resolve(strict=True)
        now = datetime.now(timezone.utc).isoformat()
        indexed = reused = skipped = total_chunks = 0
        seen_paths: set[str] = set()

        with self._lock:
            conn = self._connect_rw()
            try:
                existing = {
                    row["rel_path"]: (row["doc_id"], row["file_sha256"], row["acl_sha256"])
                    for row in conn.execute(
                        "SELECT doc_id, rel_path, file_sha256, acl_sha256 FROM documents"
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
                    roles = resolve_acl_roles(resolved, root)
                    if not roles:
                        skipped += 1
                        continue
                    raw_bytes = resolved.read_bytes()
                    file_sha = hashlib.sha256(raw_bytes).hexdigest()
                    acl_sha = hashlib.sha256(",".join(sorted(roles)).encode("utf-8")).hexdigest()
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

                    # Remove prior FTS5 and vec0 entries before replacing chunks
                    old_rows = conn.execute(
                        "SELECT chunk_id, section_path, content FROM chunks WHERE doc_id = ?",
                        (doc_id,),
                    ).fetchall()
                    old_title_row = conn.execute(
                        "SELECT title FROM documents WHERE doc_id = ?", (doc_id,)
                    ).fetchone()
                    old_title = old_title_row["title"] if old_title_row else title
                    for old in old_rows:
                        conn.execute(
                            "INSERT INTO chunks_fts(chunks_fts, rowid, title, section_path, content) VALUES ('delete', ?, ?, ?, ?)",
                            (old["chunk_id"], old_title, old["section_path"], old["content"]),
                        )
                        conn.execute("DELETE FROM chunks_vec WHERE chunk_id = ?", (old["chunk_id"],))
                    conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                    conn.execute("DELETE FROM document_acls WHERE doc_id = ?", (doc_id,))

                    conn.execute(
                        """
                        INSERT OR REPLACE INTO documents (doc_id, rel_path, title, file_sha256, acl_sha256, mime_type, indexed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (doc_id, rel_path, title, file_sha, acl_sha, resolved.suffix.lower(), now),
                    )
                    conn.executemany(
                        "INSERT INTO document_acls (doc_id, role) VALUES (?, ?)",
                        [(doc_id, r) for r in sorted(roles)],
                    )

                    chunk_texts = [c[2] for c in extracted]
                    embeddings = self._embedder.embed_documents(chunk_texts)
                    for idx, ((section_path, page_num, text_body), emb_blob) in enumerate(
                        zip(extracted, embeddings)
                    ):
                        c_sha = hashlib.sha256(text_body.encode("utf-8")).hexdigest()
                        cur = conn.execute(
                            """
                            INSERT INTO chunks (doc_id, chunk_index, section_path, page_number, content, content_sha256)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (doc_id, idx, section_path, page_num, text_body, c_sha),
                        )
                        chunk_id = int(cur.lastrowid)
                        conn.execute(
                            "INSERT INTO chunks_fts (rowid, title, section_path, content) VALUES (?, ?, ?, ?)",
                            (chunk_id, title, section_path, text_body),
                        )
                        conn.execute(
                            "INSERT INTO chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                            (chunk_id, emb_blob),
                        )
                        total_chunks += 1
                    indexed += 1

                # Purge deleted documents when performing a full-root sync
                if prune_missing:
                    for stale_rel, (stale_id, _, _) in existing.items():
                        if stale_rel in seen_paths:
                            continue
                        old_rows = conn.execute(
                            "SELECT chunk_id, section_path, content FROM chunks WHERE doc_id = ?",
                            (stale_id,),
                        ).fetchall()
                        old_title_row = conn.execute(
                            "SELECT title FROM documents WHERE doc_id = ?", (stale_id,)
                        ).fetchone()
                        old_title = old_title_row["title"] if old_title_row else ""
                        for old in old_rows:
                            conn.execute(
                                "INSERT INTO chunks_fts(chunks_fts, rowid, title, section_path, content) VALUES ('delete', ?, ?, ?, ?)",
                                (old["chunk_id"], old_title, old["section_path"], old["content"]),
                            )
                            conn.execute("DELETE FROM chunks_vec WHERE chunk_id = ?", (old["chunk_id"],))
                        conn.execute("DELETE FROM documents WHERE doc_id = ?", (stale_id,))

                conn.commit()
                self._generation += 1
                self._cache.clear()
                return {
                    "indexed_documents": indexed,
                    "reused_documents": reused,
                    "skipped_documents": skipped,
                    "indexed_chunks": total_chunks,
                }
            finally:
                conn.close()

    def search(
        self,
        query: str,
        identity: Identity,
        top_k: int = 5,
        cand_k: int = 40,
        max_chunks_per_doc: int = 2,
        mode: str = "hybrid",
    ) -> list[HybridSearchHit]:
        """Execute ACL-pre-filtered BM25 + vec0 cosine KNN fused with RRF (k=60)."""
        if "documents:search" not in identity.permissions:
            return []
        roles = tuple(sorted(r for r in identity.roles if r in _DEFAULT_ALLOWED_ROLES))
        if not roles or not query.strip():
            return []

        bounded_k = max(1, min(top_k, 50))
        norm_q = " ".join(query.lower().split())
        cache_key = (self._generation, f"{mode}:{norm_q}", roles, bounded_k)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return list(cached)

        role_placeholders = ",".join("?" for _ in roles)
        conn = self._connect_ro()

        bm25_ids: list[int] = []
        if mode in ("hybrid", "bm25"):
            fts_query = _build_fts_query(query, max_tokens=16)
            if fts_query:
                bm25_sql = f"""
                    SELECT c.chunk_id
                    FROM chunks_fts
                    JOIN chunks c ON c.chunk_id = chunks_fts.rowid
                    WHERE chunks_fts MATCH ?
                      AND EXISTS (
                          SELECT 1 FROM document_acls a
                          WHERE a.doc_id = c.doc_id AND a.role IN ({role_placeholders})
                      )
                    ORDER BY bm25(chunks_fts, 4.0, 2.0, 1.0) ASC
                    LIMIT ?
                """
                try:
                    bm25_ids = [
                        int(r["chunk_id"])
                        for r in conn.execute(bm25_sql, [fts_query, *roles, cand_k]).fetchall()
                    ]
                except sqlite3.OperationalError:
                    bm25_ids = []

        vec_ids: list[int] = []
        if mode in ("hybrid", "dense"):
            query_blob = self._embedder.embed_query(query)
            vec_sql = f"""
                SELECT v.chunk_id
                FROM chunks_vec v
                WHERE v.embedding MATCH ?
                  AND k = ?
                  AND v.chunk_id IN (
                      SELECT c.chunk_id
                      FROM chunks c
                      WHERE EXISTS (
                          SELECT 1 FROM document_acls a
                          WHERE a.doc_id = c.doc_id AND a.role IN ({role_placeholders})
                      )
                  )
                ORDER BY v.distance ASC
            """
            vec_ids = [
                int(r["chunk_id"])
                for r in conn.execute(vec_sql, [query_blob, cand_k, *roles]).fetchall()
            ]

        fused = reciprocal_rank_fusion(bm25_ids, vec_ids, k=60)
        if not fused:
            return []

        fetch_ids = [cid for cid, _ in fused[: bounded_k * 4]]
        score_map = dict(fused[: bounded_k * 4])
        id_placeholders = ",".join("?" for _ in fetch_ids)
        rows = conn.execute(
            f"""
            SELECT c.chunk_id, c.doc_id, d.rel_path, d.title, c.section_path, c.page_number, c.content
            FROM chunks c
            JOIN documents d ON d.doc_id = c.doc_id
            WHERE c.chunk_id IN ({id_placeholders})
            """,
            fetch_ids,
        ).fetchall()
        row_by_id = {int(r["chunk_id"]): r for r in rows}

        hits: list[HybridSearchHit] = []
        per_doc_count: dict[str, int] = {}
        for cid in fetch_ids:
            row = row_by_id.get(cid)
            if row is None:
                continue
            doc_id = str(row["doc_id"])
            if per_doc_count.get(doc_id, 0) >= max_chunks_per_doc:
                continue
            per_doc_count[doc_id] = per_doc_count.get(doc_id, 0) + 1
            hits.append(
                HybridSearchHit(
                    chunk_id=cid,
                    doc_id=doc_id,
                    rel_path=str(row["rel_path"]),
                    title=str(row["title"]),
                    section_path=str(row["section_path"]),
                    page_number=row["page_number"],
                    content=str(row["content"]),
                    rrf_score=round(score_map[cid], 6),
                )
            )
            if len(hits) >= bounded_k:
                break

        self._cache.set(cache_key, hits)
        return list(hits)

    def search_documents(
        self,
        query: str,
        identity: Identity,
        limit: int = 5,
    ) -> list[SearchResult]:
        """Adapter returning standard SearchResult items for DocumentSearchMCPTool."""
        hits = self.search(query, identity, top_k=limit, mode="hybrid")
        return [
            SearchResult(
                content=h.content,
                citation=SourceCitation(document_id=h.doc_id, filename=h.rel_path, page=h.page_number),
                score=h.rrf_score,
            )
            for h in hits
        ]

    def close(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "ro_conn", None)
        if conn is not None:
            conn.close()
            self._local.ro_conn = None


def allowed_roles_all() -> Iterable[str]:
    return sorted(_DEFAULT_ALLOWED_ROLES)
