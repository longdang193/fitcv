from __future__ import annotations

import re

_PLACEHOLDER_PATTERNS = (
    re.compile(r"\b(?:TODO|TBD|Lorem ipsum)\b", re.IGNORECASE),
    re.compile(r"\[(?:your name|company name|insert [^\]]+)\]", re.IGNORECASE),
    re.compile(r"\bnot provided\b", re.IGNORECASE),
)


def check_markdown(markdown: str, required_sections: list[str] | None = None) -> list[str]:
    """Return mandatory machine-check failures; editorial targets stay advisory."""
    text = str(markdown or "").strip()
    errors: list[str] = []
    if not text:
        return ["markdown_empty"]
    if not text.startswith("# "):
        errors.append("missing_document_title")
    headings = {line[3:].strip().casefold() for line in text.splitlines() if line.startswith("## ")}
    for section in required_sections or []:
        if str(section).strip().casefold() not in headings:
            errors.append("missing_required_section:" + str(section).strip())
    for pattern in _PLACEHOLDER_PATTERNS:
        if pattern.search(text):
            errors.append("unresolved_placeholder")
            break
    return errors
