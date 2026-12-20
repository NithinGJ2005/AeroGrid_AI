"""Unit tests for hardened document upload/parser validation (Action 5)."""

from __future__ import annotations

import io
import zipfile

import pytest

from app.documents.parsers import (
    MAX_UPLOAD_BYTES,
    DocumentParseError,
    parse_document_bytes,
    validate_docx_archive,
)


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, body in entries.items():
            zf.writestr(name, body)
    return buf.getvalue()


def test_markdown_valid_and_invalid_utf8():
    assert parse_document_bytes("policy.md", b"# Leave Policy\n16 weeks") == "# Leave Policy\n16 weeks"
    with pytest.raises(DocumentParseError, match="UTF-8"):
        parse_document_bytes("bad.txt", b"\xff\xfe\x00\x01")


def test_rejects_oversized_and_bad_magic_bytes():
    with pytest.raises(DocumentParseError, match="maximum size"):
        parse_document_bytes("big.txt", b"a" * (MAX_UPLOAD_BYTES + 1))
    with pytest.raises(DocumentParseError, match="%PDF-"):
        parse_document_bytes("fake.pdf", b"not a pdf")
    with pytest.raises(DocumentParseError, match="Unsupported"):
        parse_document_bytes("macro.docm", b"PK\x03\x04")


def test_docx_rejects_zip_bomb_and_path_traversal():
    traversal = _make_zip({"../evil.xml": b"<x/>", "word/document.xml": b"<w/>"})
    with pytest.raises(DocumentParseError, match="unsafe path"):
        validate_docx_archive(traversal)

    bomb = _make_zip({"word/document.xml": b"A" * 200_000})
    with pytest.raises(DocumentParseError, match="ZIP-bomb"):
        validate_docx_archive(bomb)
