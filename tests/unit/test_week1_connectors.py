"""Unit tests for Week 1 thin native connectors (LocalFS & Git) and fail-closed ACLs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from app.connectors import ACLSpec, GitRepoConnector, LocalFSConnector


def test_acl_spec_fails_closed_when_empty():
    with pytest.raises(ValueError, match="fail-closed"):
        ACLSpec().validate()
    ACLSpec(roles=("employee",), min_clearance_level=1).validate()


def test_local_fs_connector_upsert_acl_only_and_delete(tmp_path: Path):
    doc = tmp_path / "leave.md"
    doc.write_text("# Leave Policy\n16 weeks paid leave", encoding="utf-8")

    conn = LocalFSConnector(tmp_path, ACLSpec(roles=("employee",), min_clearance_level=1))

    # 1. Initial sync -> 1 upsert
    b1 = conn.poll_changes(None)
    assert len(b1.upserts) == 1
    assert b1.upserts[0].external_id == "leave.md"
    assert not b1.acl_updates and not b1.deletions

    # 2. Re-poll with no change -> empty delta
    b2 = conn.poll_changes(b1.next_cursor)
    assert not b2.upserts and not b2.acl_updates and not b2.deletions

    # 3. Sidecar ACL change only -> acl_updates fast lane (ZERO re-embed!)
    (tmp_path / "leave.md.acl.json").write_text(
        json.dumps({"roles": ["hr"], "department_code": "HR", "min_clearance_level": 2}),
        encoding="utf-8",
    )
    b3 = conn.poll_changes(b2.next_cursor)
    assert not b3.upserts
    assert len(b3.acl_updates) == 1 and b3.acl_updates[0][1].roles == ("hr",)

    # 4. File removed -> deletion tombstone
    doc.unlink()
    b4 = conn.poll_changes(b3.next_cursor)
    assert b4.deletions == ["leave.md"]


def test_git_repo_connector_tracks_commit_deltas(tmp_path: Path):
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    git("init")
    git("config", "user.email", "ci@aerogrid.internal")
    git("config", "user.name", "CI Bot")

    f1 = tmp_path / "runbook.md"
    f1.write_text("# Runbook v1", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "initial")

    conn = GitRepoConnector(tmp_path, ACLSpec(roles=("engineer",), min_clearance_level=2), repo_web_url="https://git.internal/org/wiki")
    b1 = conn.poll_changes(None)
    assert len(b1.upserts) == 1
    assert b1.upserts[0].source_url == "https://git.internal/org/wiki/blob/main/runbook.md"

    # Second commit modifies runbook.md and adds onboarding.md
    f1.write_text("# Runbook v2", encoding="utf-8")
    (tmp_path / "onboarding.md").write_text("# Welcome", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "update")

    b2 = conn.poll_changes(b1.next_cursor)
    assert sorted(d.external_id for d in b2.upserts) == ["onboarding.md", "runbook.md"]

    # Third commit deletes onboarding.md
    (tmp_path / "onboarding.md").unlink()
    git("add", "-A")
    git("commit", "-m", "delete onboarding")

    b3 = conn.poll_changes(b2.next_cursor)
    assert b3.deletions == ["onboarding.md"]
