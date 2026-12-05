from __future__ import annotations

import re

import yaml

_PLACEHOLDER_PATTERNS = (
    re.compile(r"\b(?:TODO|TBD|Lorem ipsum)\b", re.IGNORECASE),
    re.compile(r"\[(?:your name|company name|insert [^\]]+)\]", re.IGNORECASE),
    re.compile(r"\bnot provided\b", re.IGNORECASE),
)


def check_markdown(markdown: str, required_sections: list[str] | None = None) -> list[str]:
    """Return mandatory machine-check failures; editorial targets stay advisory."""
    text = str(markdown or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    errors: list[str] = []
    if not text:
        return ["markdown_empty"]

    body = text
    lines = text.splitlines()
    if lines[0].strip() == "---":
        closing = next((index for index, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
        if closing is None:
            errors.append("invalid_frontmatter")
            body = ""
        else:
            try:
                frontmatter = yaml.safe_load("\n".join(lines[1:closing]))
                if frontmatter is not None and not isinstance(frontmatter, dict):
                    raise ValueError("frontmatter must be a YAML mapping")
            except (yaml.YAMLError, ValueError):
                errors.append("invalid_frontmatter")
            body = "\n".join(lines[closing + 1:]).lstrip()

    if not body.startswith("# "):
        errors.append("missing_document_title")
    headings = {line[3:].strip().casefold() for line in body.splitlines() if line.startswith("## ")}
    for section in required_sections or []:
        if str(section).strip().casefold() not in headings:
            errors.append("missing_required_section:" + str(section).strip())
    for pattern in _PLACEHOLDER_PATTERNS:
        if pattern.search(body):
            errors.append("unresolved_placeholder")
            break
    return errors
