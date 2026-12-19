"""Safe local document discovery, extraction, incremental SQLite FTS5 indexing, and BM25 search."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from pathlib import Path

import fitz

from app.auth.service import Identity
from app.cache import BoundedTTLCache
from app.documents.models import DocumentChunk, IndexingReport, SearchResult, SourceCitation

SUPPORTED_SUFFIXES = frozenset({".pdf", ".txt", ".md", ".markdown"})
TOKEN_PATTERN = re.compile(r"[\w-]{1,64}", re.UNICODE)
MAX_FTS_QUERY_TOKENS = 16


class DocumentRootError(ValueError):
    pass


def _tokens(value: str) -> list[str]:
    cleaned = value.replace("\x00", " ")
    return [item.lower() for item in TOKEN_PATTERN.findall(cleaned) if item]


def _build_fts_query(query: str, max_tokens: int = MAX_FTS_QUERY_TOKENS) -> str:
    """Convert raw user text into a bounded, sanitized FTS5 OR query immune to syntax/operator injection."""
    if not query:
        return ""
    seen: set[str] = set()
    terms: list[str] = []
    for token in _tokens(query):
        if token not in seen:
            seen.add(token)
            escaped = token.replace('"', '""')
            terms.append(f'"{escaped}"')
            if len(terms) >= max_tokens:
                break
    return " OR ".join(terms)


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class DocumentIndexer:
    """Thread-safe incremental document indexer backed by SQLite FTS5 BM25 and strict ACL pre-filtering."""

    def __init__(
        self,
        roots: list[Path],
        chunk_size: int,
        chunk_overlap: int,
        index_db_path: Path | str | None = None,
        search_cache_ttl_seconds: float = 30.0,
        search_cache_max_size: int = 256,
    ) -> None:
        self._roots = [self._validated_root(root) for root in roots]
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self._lock = threading.RLock()
        self._local = threading.local()
        self._search_cache: BoundedTTLCache[tuple[str, tuple[str, ...], int], list[SearchResult]] = (
            BoundedTTLCache(max_size=search_cache_max_size, ttl_seconds=search_cache_ttl_seconds)
        )

        self._db_path_str = str(index_db_path) if index_db_path is not None else ":memory:"
        self._is_memory = self._db_path_str == ":memory:"
        if not self._is_memory:
            Path(self._db_path_str).parent.mkdir(parents=True, exist_ok=True)
        self._memory_conn = (
            sqlite3.connect(":memory:", check_same_thread=False) if self._is_memory else None
        )
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._db_path_str, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            self._local.conn = conn
        return conn

    def _close_if_needed(self, conn: sqlite3.Connection) -> None:
        # Connection is kept thread-local to avoid per-search open/close syscalls.
        del conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS indexed_documents (
                        document_id TEXT PRIMARY KEY,
                        content_hash TEXT NOT NULL,
                        filename TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS document_acls (
                        document_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        PRIMARY KEY (document_id, role)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_document_acls_role
                    ON document_acls (role, document_id)
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chunks (
                        chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        document_id TEXT NOT NULL,
                        filename TEXT NOT NULL,
                        page INTEGER,
                        content TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_chunks_doc_id
                    ON chunks (document_id)
                    """
                )
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                        filename,
                        content,
                        content='chunks',
                        content_rowid='chunk_id',
                        tokenize='unicode61 tokenchars ''-_'''
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
                        INSERT INTO chunks_fts(rowid, filename, content)
                        VALUES (new.chunk_id, new.filename, new.content);
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
                        INSERT INTO chunks_fts(chunks_fts, rowid, filename, content)
                        VALUES ('delete', old.chunk_id, old.filename, old.content);
                    END
                    """
                )
                conn.commit()
            finally:
                self._close_if_needed(conn)

    @staticmethod
    def _validated_root(root: Path) -> Path:
        resolved = root.resolve(strict=True)
        if not resolved.is_dir():
            raise DocumentRootError("Configured document root is not a directory")
        return resolved

    def reindex(self) -> IndexingReport:
        with self._lock:
            conn = self._connect()
            try:
                existing_hashes = {
                    row[0]: row[1]
                    for row in conn.execute(
                        "SELECT document_id, content_hash FROM indexed_documents"
                    ).fetchall()
                }
                seen_ids: set[str] = set()
                indexed = reused = skipped = 0

                for root in self._roots:
                    for path in root.rglob("*"):
                        if not path.is_file() or path.is_symlink() or path.suffix.lower() not in SUPPORTED_SUFFIXES:
                            continue
                        try:
                            resolved = path.resolve(strict=True)
                        except OSError:
                            skipped += 1
                            continue
                        if not _is_inside(resolved, root):
                            skipped += 1
                            continue
                        identity_input = f"{root}:{resolved.relative_to(root)}"
                        document_id = hashlib.sha256(identity_input.encode("utf-8")).hexdigest()[:24]
                        acl_path = resolved.with_suffix(resolved.suffix + ".acl.json")
                        try:
                            content = resolved.read_bytes()
                            acl_content = acl_path.read_bytes() if acl_path.is_file() else b""
                        except OSError:
                            skipped += 1
                            continue
                        # ACL changes must invalidate cached chunks even if the document is unchanged.
                        content_hash = hashlib.sha256(content + b"\0" + acl_content).hexdigest()
                        seen_ids.add(document_id)

                        if existing_hashes.get(document_id) == content_hash:
                            reused += 1
                            continue

                        roles = self._parse_acl_bytes(acl_content)
                        try:
                            chunks = self._extract_chunks(resolved, document_id, roles, raw_bytes=content)
                        except (OSError, ValueError, fitz.FileDataError):
                            skipped += 1
                            seen_ids.discard(document_id)
                            continue

                        # Replace document chunks and ACLs atomically inside the transaction
                        conn.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
                        conn.execute("DELETE FROM document_acls WHERE document_id = ?", (document_id,))
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO indexed_documents (document_id, content_hash, filename)
                            VALUES (?, ?, ?)
                            """,
                            (document_id, content_hash, resolved.name),
                        )
                        if roles:
                            conn.executemany(
                                "INSERT INTO document_acls (document_id, role) VALUES (?, ?)",
                                [(document_id, role) for role in sorted(roles)],
                            )
                        if chunks:
                            conn.executemany(
                                """
                                INSERT INTO chunks (document_id, filename, page, content)
                                VALUES (?, ?, ?, ?)
                                """,
                                [(c.document_id, c.filename, c.page, c.content) for c in chunks],
                            )
                        indexed += 1

                # Remove deleted documents so stale chunks are never searchable
                stale_ids = [doc_id for doc_id in existing_hashes if doc_id not in seen_ids]
                for stale_id in stale_ids:
                    conn.execute("DELETE FROM chunks WHERE document_id = ?", (stale_id,))
                    conn.execute("DELETE FROM document_acls WHERE document_id = ?", (stale_id,))
                    conn.execute("DELETE FROM indexed_documents WHERE document_id = ?", (stale_id,))

                conn.commit()
                self._search_cache.clear()
                return IndexingReport(indexed, reused, skipped)
            finally:
                self._close_if_needed(conn)

    @staticmethod
    def _parse_acl_bytes(acl_bytes: bytes) -> frozenset[str]:
        """Parse an administrator-managed adjacent ACL; missing/invalid ACL denies retrieval."""
        if not acl_bytes:
            return frozenset()
        try:
            content = json.loads(acl_bytes.decode("utf-8"))
            roles = content["allowed_roles"]
        except (UnicodeDecodeError, ValueError, KeyError, TypeError):
            return frozenset()
        if not isinstance(roles, list) or not all(isinstance(role, str) and role for role in roles):
            return frozenset()
        return frozenset(roles)

    @classmethod
    def _read_acl(cls, path: Path) -> frozenset[str]:
        """Read an administrator-managed adjacent ACL; missing/invalid ACL denies retrieval."""
        acl_path = path.with_suffix(path.suffix + ".acl.json")
        try:
            return cls._parse_acl_bytes(acl_path.read_bytes())
        except OSError:
            return frozenset()

    def _extract_chunks(
        self,
        path: Path,
        document_id: str,
        roles: frozenset[str],
        raw_bytes: bytes | None = None,
    ) -> list[DocumentChunk]:
        if path.suffix.lower() == ".pdf":
            if raw_bytes is not None:
                with fitz.open(stream=raw_bytes, filetype="pdf") as pdf:
                    pages = [(page.number + 1, page.get_text("text")) for page in pdf]
            else:
                with fitz.open(path) as pdf:
                    pages = [(page.number + 1, page.get_text("text")) for page in pdf]
        else:
            text_content = (
                raw_bytes.decode("utf-8", errors="replace")
                if raw_bytes is not None
                else path.read_text(encoding="utf-8", errors="replace")
            )
            pages = [(None, text_content)]
        chunks: list[DocumentChunk] = []
        for page, content in pages:
            for part in self._split(content):
                chunks.append(DocumentChunk(document_id, path.name, page, part, roles))
        return chunks

    def close(self) -> None:
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None
            return
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _split(self, content: str) -> list[str]:
        normalized = " ".join(content.split())
        if not normalized:
            return []
        chunks: list[str] = []
        start = 0
        while start < len(normalized):
            end = min(start + self._chunk_size, len(normalized))
            chunks.append(normalized[start:end])
            if end == len(normalized):
                break
            start = end - self._chunk_overlap
        return chunks

    def search(self, query: str, identity: Identity, limit: int = 5) -> list[SearchResult]:
        if "documents:search" not in identity.permissions or not identity.roles:
            return []
        fts_query = _build_fts_query(query)
        if not fts_query:
            return []

        roles = tuple(sorted(identity.roles))
        bounded_limit = max(1, min(limit, 50))
        cache_key = (fts_query, roles, bounded_limit)
        cached = self._search_cache.get(cache_key)
        if cached is not None:
            return list(cached)

        role_placeholders = ",".join("?" for _ in roles)

        sql = f"""
            SELECT
                c.content,
                c.document_id,
                c.filename,
                c.page,
                bm25(chunks_fts, 2.0, 1.0) AS rank_score
            FROM chunks_fts
            JOIN chunks c ON c.chunk_id = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
              AND EXISTS (
                  SELECT 1
                  FROM document_acls a
                  WHERE a.document_id = c.document_id
                    AND a.role IN ({role_placeholders})
              )
            ORDER BY rank_score ASC, c.document_id ASC
            LIMIT ?
        """

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, [fts_query, *roles, bounded_limit]).fetchall()
            except sqlite3.OperationalError:
                return []
            finally:
                self._close_if_needed(conn)

        results: list[SearchResult] = []
        for content, doc_id, filename, page, rank_score in rows:
            # SQLite bm25() returns negative scores where lower = stronger match.
            positive_score = max(0.0001, -float(rank_score))
            results.append(
                SearchResult(
                    content=content,
                    citation=SourceCitation(doc_id, filename, page),
                    score=round(positive_score, 6),
                )
            )
        self._search_cache.set(cache_key, results)
        return list(results)
