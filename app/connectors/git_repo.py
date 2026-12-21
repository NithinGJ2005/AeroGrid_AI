"""Incremental Git repository / Markdown wiki connector using commit-SHA diffs."""

from __future__ import annotations

import hashlib
import subprocess  # nosec B404 - fixed argv list, shell=False
from pathlib import Path

from app.connectors.base import ACLSpec, BaseConnector, SourceDocument, SyncBatch

DOC_EXTENSIONS = frozenset({".md", ".txt"})


class GitRepoConnector(BaseConnector):
    """Tracks a local Git checkout or bare mirror via `git diff --name-status <cursor> HEAD`."""

    connector_type = "git"

    def __init__(
        self,
        repo_path: Path,
        default_acl: ACLSpec,
        *,
        branch: str = "main",
        repo_web_url: str = "",
        authority_tier: int = 2,
    ) -> None:
        default_acl.validate()
        self.repo_path = Path(repo_path).resolve()
        self.default_acl = default_acl
        self.branch = branch
        self.repo_web_url = repo_web_url.rstrip("/")
        self.authority_tier = authority_tier

    def _git(self, *args: str) -> str:
        return subprocess.check_output(  # nosec B603 B607 - fixed git binary, no shell
            ["git", "-C", str(self.repo_path), *args],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()

    def _source_url(self, rel: str) -> str:
        if self.repo_web_url:
            return f"{self.repo_web_url}/blob/{self.branch}/{rel}"
        return f"git://{self.repo_path.name}/{rel}"

    def _make_doc(self, rel: str) -> SourceDocument | None:
        p = self.repo_path / rel
        if not p.is_file() or p.suffix.lower() not in DOC_EXTENSIONS:
            return None
        raw = p.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        return SourceDocument(
            external_id=rel,
            title=p.stem.replace("_", " ").replace("-", " ").strip(),
            source_uri=str(p),
            source_url=self._source_url(rel),
            mime_type="text/markdown" if p.suffix.lower() == ".md" else "text/plain",
            content_sha256=sha,
            acl=self.default_acl,
            authority_tier=self.authority_tier,
            raw_bytes=raw,
        )

    def poll_changes(self, cursor: str | None = None) -> SyncBatch:
        head_sha = self._git("rev-parse", "HEAD")
        batch = SyncBatch(next_cursor=head_sha)
        if cursor and cursor == head_sha:
            return batch

        if not cursor:
            files = self._git("ls-files").splitlines()
            for rel in sorted(files):
                doc = self._make_doc(rel)
                if doc is not None:
                    batch.upserts.append(doc)
            return batch

        diff_out = self._git("diff", "--name-status", f"{cursor}..{head_sha}")
        for line in diff_out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            status, rel = parts[0], parts[-1]
            if status.startswith("D"):
                batch.deletions.append(rel)
            elif status.startswith("R") and len(parts) == 3:
                batch.deletions.append(parts[1])
                doc = self._make_doc(parts[2])
                if doc is not None:
                    batch.upserts.append(doc)
            else:
                doc = self._make_doc(rel)
                if doc is not None:
                    batch.upserts.append(doc)
        return batch
