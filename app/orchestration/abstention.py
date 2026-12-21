"""Evidence-gated abstention and deterministic post-generation citation verification."""

from __future__ import annotations

import re
from collections.abc import Iterable

# Uniform non-disclosure wording: never reveals whether a forbidden document exists.
ABSTENTION_MESSAGE = (
    "I could not find authorized internal evidence to answer this question. "
    "The information may not be indexed yet or may require additional access permissions."
)

_CITATION_TAG_RE = re.compile(r"\[([A-Za-z0-9_.-]+)(?:#[^\]]+)?\]")


def should_abstain(
    chunk_count: int,
    sql_row_count: int = 0,
    top_dense_score: float | None = None,
    min_dense_score: float = 0.58,
) -> bool:
    """Short-circuit before LLM generation when authorized evidence is absent or below threshold."""
    if sql_row_count > 0:
        return False
    if chunk_count <= 0:
        return True
    if top_dense_score is not None and top_dense_score < min_dense_score:
        return True
    return False


def find_unverified_citations(answer_text: str, authorized_doc_ids: Iterable[str]) -> list[str]:
    """Return any [doc_id#chunk_id] citations emitted by the LLM that were NOT authorized this turn."""
    allowed = {str(doc_id) for doc_id in authorized_doc_ids}
    invalid: list[str] = []
    for match in _CITATION_TAG_RE.finditer(answer_text):
        cited_doc = match.group(1)
        if cited_doc not in allowed and cited_doc not in invalid:
            invalid.append(cited_doc)
    return invalid
