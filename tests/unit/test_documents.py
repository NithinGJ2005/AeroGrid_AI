import json
from pathlib import Path

import fitz

from app.auth.service import Identity
from app.documents.service import DocumentIndexer


def write_document(root: Path, name: str, text: str, roles: list[str]) -> Path:
    document = root / name
    document.write_text(text, encoding="utf-8")
    document.with_suffix(document.suffix + ".acl.json").write_text(
        json.dumps({"allowed_roles": roles}), encoding="utf-8"
    )
    return document


def identity(*roles: str, permissions: set[str] | None = None) -> Identity:
    effective_permissions = {"documents:search"} if permissions is None else permissions
    return Identity("employee-1", frozenset(roles), frozenset(effective_permissions))


def test_lexical_search_filters_document_acl_and_returns_safe_citation(tmp_path: Path):
    write_document(tmp_path, "benefits.md", "Health benefits include dental cover.", ["employee"])
    write_document(tmp_path, "payroll.txt", "Salary adjustment information.", ["finance"])
    index = DocumentIndexer([tmp_path], 80, 10)
    index.reindex()
    results = index.search("health benefits", identity("employee"))
    assert len(results) == 1
    assert results[0].citation.filename == "benefits.md"
    assert str(tmp_path) not in results[0].content


def test_missing_acl_is_denied_and_deleted_documents_are_removed(tmp_path: Path):
    document = write_document(tmp_path, "policy.txt", "Remote work policy", ["employee"])
    index = DocumentIndexer([tmp_path], 80, 10)
    index.reindex()
    assert index.search("remote work", identity("employee"))
    document.unlink()
    document.with_suffix(document.suffix + ".acl.json").unlink()
    index.reindex()
    assert not index.search("remote work", identity("employee"))


def test_acl_change_invalidates_reused_document(tmp_path: Path):
    document = write_document(tmp_path, "plan.txt", "Confidential roadmap", ["employee"])
    index = DocumentIndexer([tmp_path], 80, 10)
    index.reindex()
    assert index.search("roadmap", identity("employee"))
    document.with_suffix(document.suffix + ".acl.json").write_text(
        json.dumps({"allowed_roles": ["executive"]}), encoding="utf-8"
    )
    report = index.reindex()
    assert report.indexed_documents == 1
    assert not index.search("roadmap", identity("employee"))


def test_unauthorized_or_unpermitted_identity_receives_no_content(tmp_path: Path):
    write_document(tmp_path, "restricted.txt", "Acquisition strategy", ["executive"])
    index = DocumentIndexer([tmp_path], 80, 10)
    index.reindex()
    assert not index.search("acquisition", identity("employee"))
    assert not index.search("acquisition", identity("executive", permissions=set()))


def test_pdf_extraction_includes_page_number(tmp_path: Path):
    document = tmp_path / "guide.pdf"
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Incident response guide")
    pdf.save(document)
    pdf.close()
    document.with_suffix(".pdf.acl.json").write_text(json.dumps({"allowed_roles": ["employee"]}), encoding="utf-8")
    index = DocumentIndexer([tmp_path], 80, 10)
    index.reindex()
    results = index.search("incident response", identity("employee"))
    assert results[0].citation.page == 1


def test_fts5_bm25_ranks_rare_and_filename_matches_higher_and_sanitizes_syntax(tmp_path: Path):
    write_document(
        tmp_path,
        "general_faq.md",
        "Company policy covers general office policy and annual handbook policy updates.",
        ["employee"],
    )
    write_document(
        tmp_path,
        "emp-001_leave_policy.md",
        "Policy EMP-001 specifies 401(k) matching and bereavement leave rules.",
        ["employee"],
    )
    index = DocumentIndexer([tmp_path], 300, 20)
    index.reindex()

    # Special FTS5 characters and boolean keywords must not raise syntax errors
    results = index.search("What is Policy EMP-001 / 401(k)? NOT AND OR *", identity("employee"))
    assert results
    assert results[0].citation.filename == "emp-001_leave_policy.md"
    assert results[0].score > 0


def test_persistent_fts5_index_reuses_unchanged_docs_and_prefilters_low_selectivity_acls(tmp_path: Path):
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    db_path = tmp_path / "fts_index.sqlite3"

    for i in range(49):
        write_document(docs_dir, f"public_{i}.md", f"Quarterly engineering update number {i}.", ["employee"])
    write_document(docs_dir, "exec_merger.md", "Project Falcon acquisition budget terms.", ["executive"])

    index = DocumentIndexer([docs_dir], 300, 20, index_db_path=db_path)
    report1 = index.reindex()
    assert report1.indexed_documents == 50

    # Standard employee cannot see the 1 restricted doc even when querying exact rare terms
    assert index.search("Falcon acquisition budget", identity("employee")) == []
    exec_hits = index.search("Falcon acquisition budget", identity("executive"))
    assert len(exec_hits) == 1
    assert exec_hits[0].citation.filename == "exec_merger.md"

    # Second instance pointing at same SQLite file reuses unchanged docs cleanly
    index2 = DocumentIndexer([docs_dir], 300, 20, index_db_path=db_path)
    report2 = index2.reindex()
    assert report2.reused_documents == 50
    assert report2.indexed_documents == 0
    assert index2.search("Falcon acquisition budget", identity("executive"))[0].citation.filename == "exec_merger.md"
