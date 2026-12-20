"""Hardened, permissively-licensed document parsers with pre-parse safety guards.

Enforces:
- 25 MB hard upload size cap (MAX_UPLOAD_BYTES).
- Magic-byte checks (%PDF-, PK\\x03\\x04, valid UTF-8) instead of trusting MIME headers.
- .docx ZIP-bomb defenses (max 2,000 members, max 100 MB uncompressed, max 100:1 ratio,
  reject encrypted entries and path traversal '../' or leading '/').
- Optional defusedxml pre-validation on word/document.xml before python-docx parsing.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_DOCX_MEMBERS = 2_000
MAX_DOCX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MB
MAX_DOCX_COMPRESSION_RATIO = 100.0
MAX_PDF_PAGES = 500


class DocumentParseError(ValueError):
    """Raised when an upload fails safety validation or cannot be parsed cleanly."""


def validate_upload_size(data: bytes, max_bytes: int = MAX_UPLOAD_BYTES) -> None:
    if len(data) > max_bytes:
        raise DocumentParseError(f"Upload exceeds maximum size of {max_bytes} bytes")
    if not data:
        raise DocumentParseError("Upload payload is empty")


def validate_docx_archive(data: bytes) -> None:
    """Inspect ZIP headers before decompression to reject ZIP bombs, traversal, and encryption."""
    validate_upload_size(data)
    if not data.startswith(b"PK\x03\x04"):
        raise DocumentParseError("Invalid DOCX magic bytes (expected PK zip header)")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_DOCX_MEMBERS:
                raise DocumentParseError(f"DOCX contains too many archive members ({len(infos)})")
            total_uncompressed = 0
            for info in infos:
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/"):
                    raise DocumentParseError(f"DOCX contains unsafe path entry: {info.filename!r}")
                if info.flag_bits & 0x1:
                    raise DocumentParseError("Encrypted DOCX archive entries are rejected")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise DocumentParseError("DOCX uncompressed size exceeds 100 MB safety cap")
                if info.compress_size > 0:
                    ratio = info.file_size / info.compress_size
                    if ratio > MAX_DOCX_COMPRESSION_RATIO:
                        raise DocumentParseError("DOCX compression ratio exceeds 100:1 ZIP-bomb limit")
            if "word/document.xml" not in zf.namelist():
                raise DocumentParseError("DOCX is missing required word/document.xml")
            xml_bytes = zf.read("word/document.xml")
    except zipfile.BadZipFile as error:
        raise DocumentParseError("Malformed DOCX zip archive") from error

    try:
        import defusedxml.ElementTree as DET  # type: ignore[import-not-found]

        DET.fromstring(xml_bytes)
    except ImportError:
        pass
    except Exception as error:
        raise DocumentParseError("DOCX XML failed safe-parse validation") from error


def parse_document_bytes(filename: str, data: bytes) -> str:
    """Validate and extract plain text from .md, .txt, .pdf, or .docx bytes."""
    validate_upload_size(data)
    ext = Path(filename).suffix.lower()
    if ext in {".md", ".txt"}:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise DocumentParseError("Text/Markdown upload is not valid UTF-8") from error
    if ext == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise DocumentParseError("Invalid PDF magic bytes (expected %PDF-)")
        try:
            from pypdf import PdfReader  # type: ignore[import-not-found]
        except ImportError as error:
            raise DocumentParseError("Optional 'ingestion' extra (pypdf) is not installed") from error
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise DocumentParseError(f"PDF exceeds page cap ({MAX_PDF_PAGES})")
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    if ext == ".docx":
        validate_docx_archive(data)
        try:
            import docx  # type: ignore[import-not-found]
        except ImportError as error:
            raise DocumentParseError("Optional 'ingestion' extra (python-docx) is not installed") from error
        doc = docx.Document(io.BytesIO(data))
        return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())
    raise DocumentParseError(f"Unsupported upload extension: {ext!r}")
