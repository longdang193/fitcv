from __future__ import annotations

import re

_PLACEHOLDER_PATTERNS = (
    re.compile(r"\b(?:TODO|TBD|Lorem ipsum)\b", re.IGNORECASE),
    re.compile(r"\[(?:your name|company name|insert [^\]]+)\]", re.IGNORECASE),
)


def check_markdown(markdown: str) -> list[str]:
    """Return mandatory machine-check failures; editorial targets stay advisory."""
    text = str(markdown or "").strip()
    errors: list[str] = []
    if not text:
        return ["markdown_empty"]
    if not text.startswith("# "):
        errors.append("missing_document_title")
    for pattern in _PLACEHOLDER_PATTERNS:
        if pattern.search(text):
            errors.append("unresolved_placeholder")
            break
    return errors
