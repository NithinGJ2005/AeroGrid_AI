"""Thin native incremental knowledge connectors for AeroGrid AI."""

from app.connectors.base import ACLSpec, BaseConnector, SourceDocument, SyncBatch
from app.connectors.git_repo import GitRepoConnector
from app.connectors.local_fs import LocalFSConnector

__all__ = [
    "ACLSpec",
    "BaseConnector",
    "GitRepoConnector",
    "LocalFSConnector",
    "SyncBatch",
    "SourceDocument",
]
