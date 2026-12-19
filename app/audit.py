"""Minimal, privacy-preserving audit event recording."""

from __future__ import annotations

import json
import threading
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Protocol


@dataclass(frozen=True)
class AuditEvent:
    timestamp: str
    action: str
    decision: str
    request_id: str
    actor: str | None = None
    resource: str | None = None


class AuditSink(Protocol):
    def record(self, event: AuditEvent) -> None: ...


class InMemoryAuditSink:
    """Bounded non-persistent sink reserved for tests and local development."""

    def __init__(self, max_events: int = 10_000) -> None:
        self.events: deque[AuditEvent] = deque(maxlen=max_events)

    def record(self, event: AuditEvent) -> None:
        self.events.append(event)


class JsonlAuditSink:
    """Append-only JSONL audit sink for request stream tracking and external SIEM ingestion.

    Security & Integrity Boundaries:
    1. Tamper-Resistance Boundary: This JSONL audit file is NOT inherently tamper-proof merely
       because entries are appended. Privileged host processes or storage administrators can alter,
       truncate, or delete local flat files. True non-repudiation requires immutable write-once media (WORM),
       filesystem immutable flags (e.g. Linux 'chattr +a'), or real-time remote SIEM log forwarding.
    2. Fail-Closed Error Policy: Logging failures (disk full, permission denials, I/O errors) raise an
       exception immediately and are NEVER silently caught or bypassed.
    3. Transactional Isolation: This sink operates outside PostgreSQL ACID transaction boundaries. It does not
       participate in PostgreSQL rollback. If a database transaction rolls back, database rows are undone, while
       filesystem JSONL append events remain preserved for post-incident forensic investigation.
    """

    def __init__(self, path: Path) -> None:
        if str(path).strip() in ("", ".") or (path.exists() and path.is_dir()):
            raise ValueError(f"AUDIT_LOG_PATH must be a file path, not a directory: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._lock = threading.Lock()
        self._file: IO[str] | None = None

    def _ensure_open(self) -> IO[str]:
        if self._file is None or self._file.closed:
            self._file = self._path.open("a", encoding="utf-8", buffering=1)
        return self._file

    def record(self, event: AuditEvent) -> None:
        line = json.dumps(asdict(event), separators=(",", ":")) + "\n"
        with self._lock:
            handle = self._ensure_open()
            handle.write(line)
            handle.flush()

    def close(self) -> None:
        with self._lock:
            if self._file is not None and not self._file.closed:
                self._file.flush()
                self._file.close()
                self._file = None


def new_event(
    action: str, decision: str, request_id: str, actor: str | None = None, resource: str | None = None
) -> AuditEvent:
    return AuditEvent(
        timestamp=datetime.now(timezone.utc).isoformat(),
        action=action,
        decision=decision,
        request_id=request_id,
        actor=actor,
        resource=resource,
    )
