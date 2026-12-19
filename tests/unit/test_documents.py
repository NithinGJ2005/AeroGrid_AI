import json
from pathlib import Path

import fitz
from sqlalchemy import Engine

from app.auth.service import Identity
from app.documents.service import DocumentIndexer
from conftest import DeterministicHashEmbedder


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


def _make_indexer(root: Path, engine: Engine, mode: str = "hybrid") -> DocumentIndexer:
    return DocumentIndexer(
        [root],
        chunk_size=300,
        chunk_overlap=20,
        engine=engine,
        embedder=DeterministicHashEmbedder(),
        mode=mode,
    )


def test_lexical_search_filters_document_acl_and_returns_safe_citation(tmp_path: Path, pg_clean: Engine):
    write_document(tmp_path, "benefits.md", "Health benefits include dental cover.", ["employee"])
    write_document(tmp_path, "payroll.txt", "Salary adjustment information.", ["analyst"])
    index = _make_indexer(tmp_path, pg_clean)
    index.reindex()
    results = index.search_documents("health benefits", identity("employee"))
    assert len(results) == 1
    assert results[0].citation.filename == "benefits.md"
    assert str(tmp_path) not in results[0].content


def test_missing_acl_is_denied_and_deleted_documents_are_removed(tmp_path: Path, pg_clean: Engine):
    document = write_document(tmp_path, "policy.txt", "Remote work policy", ["employee"])
    index = _make_indexer(tmp_path, pg_clean)
    index.reindex()
    assert index.search_documents("remote work", identity("employee"))
    document.unlink()
    document.with_suffix(document.suffix + ".acl.json").unlink()
    index._store.index_corpus(tmp_path, prune_missing=True)
    assert not index.search_documents("remote work", identity("employee"))


def test_acl_change_invalidates_reused_document(tmp_path: Path, pg_clean: Engine):
    document = write_document(tmp_path, "plan.txt", "Confidential roadmap", ["employee"])
    index = _make_indexer(tmp_path, pg_clean)
    index.reindex()
    assert index.search_documents("roadmap", identity("employee"))
    document.with_suffix(document.suffix + ".acl.json").write_text(
        json.dumps({"allowed_roles": ["admin"]}), encoding="utf-8"
    )
    report = index.reindex()
    assert report.indexed_documents == 1
    assert not index.search_documents("roadmap", identity("employee"))


def test_unauthorized_or_unpermitted_identity_receives_no_content(tmp_path: Path, pg_clean: Engine):
    write_document(tmp_path, "restricted.txt", "Acquisition strategy", ["admin"])
    index = _make_indexer(tmp_path, pg_clean)
    index.reindex()
    assert not index.search_documents("acquisition", identity("employee"))
    assert not index.search_documents("acquisition", identity("admin", permissions=set()))


def test_pdf_extraction_includes_page_number(tmp_path: Path, pg_clean: Engine):
    document = tmp_path / "guide.pdf"
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Incident response guide")
    pdf.save(document)
    pdf.close()
    document.with_suffix(".pdf.acl.json").write_text(json.dumps({"allowed_roles": ["employee"]}), encoding="utf-8")
    index = _make_indexer(tmp_path, pg_clean)
    index.reindex()
    results = index.search_documents("incident response", identity("employee"))
    assert results[0].citation.page == 1


def test_postgres_fts_ranks_rare_matches_and_sanitizes_syntax(tmp_path: Path, pg_clean: Engine):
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
    index = _make_indexer(tmp_path, pg_clean, mode="fts")
    index.reindex()

    results = index.search_documents("What is Policy EMP-001 / 401(k)? NOT AND OR *", identity("employee"))
    assert results
    assert results[0].citation.filename == "emp-001_leave_policy.md"
    assert results[0].score > 0


def test_persistent_postgres_index_reuses_unchanged_docs_and_prefilters_acls(tmp_path: Path, pg_clean: Engine):
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    for i in range(49):
        write_document(docs_dir, f"public_{i}.md", f"Quarterly engineering update number {i}.", ["employee"])
    write_document(docs_dir, "exec_merger.md", "Project Falcon acquisition budget terms.", ["admin"])

    index = _make_indexer(docs_dir, pg_clean)
    report1 = index.reindex()
    assert report1.indexed_documents == 50

    emp_hits = index.search_documents("Falcon acquisition budget", identity("employee"))
    assert all(h.citation.filename != "exec_merger.md" for h in emp_hits)
    assert index._store.search("Falcon acquisition budget", identity("employee"), mode="fts") == []
    adm_hits = index.search_documents("Falcon acquisition budget", identity("admin"))
    assert len(adm_hits) == 1
    assert adm_hits[0].citation.filename == "exec_merger.md"

    index2 = _make_indexer(docs_dir, pg_clean)
    report2 = index2.reindex()
    assert report2.reused_documents == 50
    assert report2.indexed_documents == 0
    assert index2.search_documents("Falcon acquisition budget", identity("admin"))[0].citation.filename == "exec_merger.md"
