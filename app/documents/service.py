"""PostgreSQL-backed document indexer wrapping HybridDocumentStore (pgvector + tsvector)."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.service import Identity
from app.documents.hybrid import HybridDocumentStore, TextEmbedder
from app.documents.models import IndexingReport, SearchResult


class DocumentRootError(ValueError):
    pass


class DocumentIndexer:
    """Thread-safe document indexer backed by PostgreSQL tsvector (GIN) and pgvector (HNSW)."""

    def __init__(
        self,
        roots: list[Path],
        chunk_size: int = 800,
        chunk_overlap: int = 120,
        database_url: str | None = None,
        *,
        engine: Engine | None = None,
        async_engine: AsyncEngine | None = None,
        embedder: TextEmbedder | None = None,
        mode: str = "hybrid",
        search_cache_ttl_seconds: float = 30.0,
        search_cache_max_size: int = 256,
    ) -> None:
        self._roots = [self._validated_root(root) for root in roots]
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self._mode = mode
        self._store = HybridDocumentStore(
            database_url,
            embedder=embedder,
            engine=engine,
            async_engine=async_engine,
            cache_ttl_seconds=search_cache_ttl_seconds,
            cache_max_size=search_cache_max_size,
        )
        self._search_cache = self._store._cache

    @staticmethod
    def _validated_root(root: Path) -> Path:
        resolved = root.resolve(strict=False)
        if not resolved.exists() or not resolved.is_dir():
            raise DocumentRootError(f"Approved document root does not exist or is not a directory: {root}")
        return resolved

    def reindex(self) -> IndexingReport:
        indexed = reused = skipped = 0
        for root in self._roots:
            stats = self._store.index_corpus(root, prune_missing=False)
            indexed += stats["indexed_documents"]
            reused += stats["reused_documents"]
            skipped += stats["skipped_documents"]
        return IndexingReport(
            indexed_documents=indexed,
            reused_documents=reused,
            skipped_documents=skipped,
        )

    def search_documents(
        self,
        query: str,
        identity: Identity,
        limit: int = 5,
    ) -> list[SearchResult]:
        return self._store.search_documents(query, identity, limit=limit, mode=self._mode)

    def close(self) -> None:
        self._store.close()
