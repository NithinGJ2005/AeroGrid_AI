"""Unit tests for Week 3 declarative YAML SQL catalog, abstention gate, and citation verifier."""

from __future__ import annotations

import pytest

from app.db.external_catalog import ExternalSQLTemplate, load_yaml_sql_catalog
from app.orchestration.abstention import (
    ABSTENTION_MESSAGE,
    find_unverified_citations,
    should_abstain,
)


def test_loads_valid_example_yaml_sql_catalog():
    catalog = load_yaml_sql_catalog()
    assert "example.open_tickets_by_dept" in catalog
    tpl = catalog["example.open_tickets_by_dept"]
    assert tpl.cacheable is False
    assert tpl.identity_bindings == {"ctx_department": "identity.department"}


@pytest.mark.parametrize(
    "bad_sql,match",
    [
        ("DELETE FROM it_tickets LIMIT 10", "must start with SELECT"),
        ("SELECT id FROM it_tickets; DROP TABLE users LIMIT 1", "forbidden SQL"),
        ("SELECT * FROM it_tickets LIMIT 10", "SELECT \\*"),
        ("SELECT id FROM it_tickets", "LIMIT"),
        ("SELECT ssn FROM employees LIMIT 5", "PII column"),
    ],
)
def test_yaml_sql_template_blocks_unsafe_queries(bad_sql: str, match: str):
    tpl = ExternalSQLTemplate(
        id="ext.bad",
        datasource="replica",
        description="bad",
        sql=bad_sql,
        required_roles=("analyst",),
    )
    with pytest.raises(ValueError, match=match):
        tpl.validate()


def test_evidence_gated_abstention_and_citation_verification():
    assert "may not be indexed" in ABSTENTION_MESSAGE
    assert should_abstain(chunk_count=0, sql_row_count=0) is True
    assert should_abstain(chunk_count=0, sql_row_count=3) is False
    assert should_abstain(chunk_count=2, top_dense_score=0.41, min_dense_score=0.58) is True
    assert should_abstain(chunk_count=2, top_dense_score=0.81, min_dense_score=0.58) is False

    invalid = find_unverified_citations(
        "See [doc-a#c1] and [doc-fake#c9] for details.",
        authorized_doc_ids=["doc-a"],
    )
    assert invalid == ["doc-fake"]
