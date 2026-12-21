"""Incremental Local/SMB shared-folder connector with .acl.json sidecar & deletion tracking."""

from __future__ import annotations

import hashlib
import json
import mimetypes
from pathlib import Path

from app.connectors.base import ACLSpec, BaseConnector, SourceDocument, SyncBatch

SUPPORTED_EXTENSIONS = frozenset({".md", ".txt", ".pdf", ".docx"})


def _load_sidecar_acl(path: Path, default_acl: ACLSpec) -> ACLSpec:
    """Read `<file>.acl.json` or folder `.acl.json` override; fail closed on invalid JSON."""
    candidates = [path.with_name(f"{path.name}.acl.json"), path.parent / ".acl.json"]
    for sidecar in candidates:
        if sidecar.is_file():
            raw = json.loads(sidecar.read_text(encoding="utf-8"))
            spec = ACLSpec(
                roles=tuple(sorted(set(raw.get("roles", ())))),
                department_code=raw.get("department_code"),
                min_clearance_level=int(raw.get("min_clearance_level", 1)),
                user_subs=tuple(sorted(set(raw.get("user_subs", ())))),
                external_groups=tuple(sorted(set(raw.get("external_groups", ())))),
            )
            spec.validate()
            return spec
    default_acl.validate()
    return default_acl


class LocalFSConnector(BaseConnector):
    """Scans a local/SMB folder tree, emitting content upserts, ACL-only updates, and deletions."""

    connector_type = "local_fs"

    def __init__(
        self,
        root_dir: Path,
        default_acl: ACLSpec,
        *,
        authority_tier: int = 2,
        base_url: str = "",
    ) -> None:
        default_acl.validate()
        self.root_dir = Path(root_dir).resolve()
        self.default_acl = default_acl
        self.authority_tier = authority_tier
        self.base_url = base_url.rstrip("/")

    def poll_changes(self, cursor: str | None = None) -> SyncBatch:
        """Cursor is a JSON map of `{rel_path: {content_sha, acl_sha}}` for exact delta/delete detection."""
        previous: dict[str, dict[str, str]] = json.loads(cursor) if cursor else {}
        current: dict[str, dict[str, str]] = {}
        batch = SyncBatch()

        if self.root_dir.exists():
            for path in sorted(self.root_dir.rglob("*")):
                if not path.is_file():
                    continue
                if path.name.endswith(".acl.json"):
                    continue
                if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    continue
                rel = path.relative_to(self.root_dir).as_posix()
                raw_bytes = path.read_bytes()
                content_sha = hashlib.sha256(raw_bytes).hexdigest()
                acl = _load_sidecar_acl(path, self.default_acl)
                acl_sha = acl.sha256()
                current[rel] = {"content_sha": content_sha, "acl_sha": acl_sha}

                prev = previous.get(rel)
                if prev is None or prev.get("content_sha") != content_sha:
                    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                    source_url = f"{self.base_url}/{rel}" if self.base_url else f"file://{path}"
                    batch.upserts.append(
                        SourceDocument(
                            external_id=rel,
                            title=path.stem.replace("_", " ").replace("-", " ").strip(),
                            source_uri=str(path),
                            source_url=source_url,
                            mime_type=mime,
                            content_sha256=content_sha,
                            acl=acl,
                            authority_tier=self.authority_tier,
                            raw_bytes=raw_bytes,
                        )
                    )
                elif prev.get("acl_sha") != acl_sha:
                    # Zero re-embed fast lane!
                    batch.acl_updates.append((rel, acl))

        for old_rel in sorted(set(previous.keys()) - set(current.keys())):
            batch.deletions.append(old_rel)

        batch.next_cursor = json.dumps(current, sort_keys=True)
        return batch
