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


_MYCVS_HEADINGS = ("Summary", "Education", "Experience", "Projects", "Certificates", "Skills", "Languages")
# The template owns the outer list. Its bullets must start with text, not another Markdown block.
_NESTED_BULLET_BLOCK = re.compile(
    r"^\s*- +(?:#{1,6}(?=\s|$)|[-+*](?=\s|$)|[0-9]+[.)](?=\s|$)"
    r"|(?:-(?: *-){2,}|\*(?: *\*){2,}|_(?: *_){2,})(?=\s*$)|>|: +|```|~~~|<!--)"
)


def check_template_markdown(markdown: str, required_sections: list[str] | None = None) -> list[str]:
    """Check hard myCVs presentation rules on the exact artifact handed to rendering."""
    errors = check_markdown(markdown, required_sections)
    lines = markdown.strip().splitlines()
    if not lines:
        return errors
    if not lines[0].startswith("# "):
        errors.append("mycvs_title_must_be_first_line")
    if any(line.startswith("# ") for line in lines[1:]):
        errors.append("mycvs_multiple_document_titles")
    headings = [(i, line[3:]) for i, line in enumerate(lines) if line.startswith("## ")]
    names = [name for _, name in headings]
    if not names:
        errors.append("mycvs_no_content_sections")
    if names != [name for name in _MYCVS_HEADINGS if name in names]:
        errors.append("mycvs_invalid_section_order_or_duplicate")
    if any(
        re.match(r"^\s*(?:#{3,}\s|\|.*\||```|~~~|<!--)", line) or _NESTED_BULLET_BLOCK.match(line)
        for line in lines
    ):
        errors.append("mycvs_unexpected_markup")
    for pos, (start, name) in enumerate(headings):
        if name != "Summary":
            continue
        end = headings[pos + 1][0] if pos + 1 < len(headings) else len(lines)
        count = len(" ".join(lines[start + 1:end]).split())
        if count == 0:
            errors.append("mycvs_summary_empty")
        elif count > 50:
            errors.append(f"mycvs_summary_over_50_words:{count}")
    return errors
