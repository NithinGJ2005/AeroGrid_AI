"""Input and output guardrails for prompt-injection hygiene and safe responses."""

from __future__ import annotations

import re
import unicodedata

# Strip ASCII control characters (except \t, \n, \r) and invisible/bidi-override Unicode.
_UNSAFE_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)

# Strip accidentally echoed internal evidence/scaffolding markers from small-model output.
_EVIDENCE_TAG_RE = re.compile(r"</?untrusted_evidence_[0-9a-fA-F]+(?:\s+[^>]*)?>")
_SCAFFOLD_LINE_RE = re.compile(
    r"^(?:\[Internal Tool Result[^\]]*\]|\[End of Tool Result[^\]]*\]|===\s*(?:APPROVED TOOLS|SECURITY AND SAFETY INVARIANTS)\s*===)\s*$",
    re.MULTILINE,
)


def sanitize_user_input(text: str) -> str:
    """Normalize Unicode and strip control/bidi-override characters from user input."""
    normalized = unicodedata.normalize("NFKC", text)
    cleaned = _UNSAFE_CHARS_RE.sub("", normalized).strip()
    if not cleaned:
        raise ValueError("Message must contain printable text")
    return cleaned


def sanitize_assistant_output(text: str) -> str:
    """Remove any leaked internal evidence tags or prompt scaffolding from model output."""
    if not text:
        return "I could not produce a response."
    cleaned = _EVIDENCE_TAG_RE.sub("", text)
    cleaned = _SCAFFOLD_LINE_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned or "I could not produce a response."
