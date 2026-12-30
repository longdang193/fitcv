"""Shared, bounded source-clause context for deterministic proof adapters."""
from __future__ import annotations

import re
from dataclasses import dataclass

_BULLET = re.compile(r"^\s*(?:[-*\u2022\u25aa\u25cf]|\d+[.)])\s*")
_OPTIONAL_HEADING = re.compile(
    r"(?:preferred|optional|desirable|desired|nice[ -]to[ -]have|not required|not necessary|"
    r"w\u00fcnschenswert(?:e)?|bevorzugt(?:e|en|er)?|idealerweise|von vorteil|nicht erforderlich|keine voraussetzung)"
    r"(?:\s+(?:qualifications|requirements|skills|experience|kenntnisse|qualifikationen|anforderungen))?"
    r"(?:\s*\(optional\))?\s*:?", re.I,
)
_OPEN_PREFIX = re.compile(r"\b(?:and|or|und|oder|sowie|not|no|without|nicht|kein\w*|ohne)\s*$", re.I)
_CONTINUATION = re.compile(
    r"^(?:[,;(]|\b(?:and|or|und|oder|sowie|is|are|ist|sind|not|no|nicht|kein\w*|"
    r"with|without|mit|ohne|including|insbesondere|certificate|zertifikat|proof|nachweis|"
    r"experience|erfahrung|proficiency|kenntnisse|advanced|professional|fortgeschritten\w*|"
    r"at least|minimum|mindestens|for|f\u00fcr|must|muss|m\u00fcssen|you must|du musst|sie m\u00fcssen|"
    r"required|erforderlich|optional|preferred|ideally|idealerweise|available|availability|verf\u00fcgbar|verf\u00fcgbarkeit|"
    r"through|until|bis|remaining|noch|lang|aber|m\u00f6glich|sein|w\u00e4re|von vorteil|bevorzugt)\b)", re.I,
)
_SECTION_HEADING = re.compile(r"(?:experience|skills|qualifications|requirements|erfahrung|kenntnisse|qualifikationen|anforderungen)\s*:", re.I)
_POST_NEGATION = re.compile(r"^(?:(?:is|are|ist|sind|sein ist) )?(?:not required|not necessary|nicht erforderlich)\b", re.I)


def strip_source_bullet(text: str) -> str:
    return _BULLET.sub("", text).strip()


def optional_source_heading(text: str) -> bool:
    return bool(_OPTIONAL_HEADING.fullmatch(text.strip().strip("*").strip()))


@dataclass(frozen=True)
class SourceClauseContext:
    prefix: str
    suffix: str
    previous: str
    next_line: str

    def unsafe_wrapped_scope(self, *, required: bool, terminated: bool) -> bool:
        """Detect obvious soft-line continuation and inherited modality.

        Stop at a nearby sentence or section boundary; never infer that an
        arbitrary word elsewhere in a job description qualifies this clause.
        """
        immediate = True
        for previous in reversed(self.previous.splitlines()):
            previous = previous.strip()
            if not previous:
                if not immediate:
                    break
                continue
            if immediate and _OPEN_PREFIX.search(previous):
                return True
            immediate = False
            if required and optional_source_heading(previous):
                return True
            if _BULLET.match(previous):
                continue
            if previous.endswith((":", ".", "!", "?")):
                break
        if _POST_NEGATION.match(self.next_line):
            return True
        return bool(not terminated and _CONTINUATION.match(self.next_line)
                    and not _SECTION_HEADING.fullmatch(self.next_line))


def source_clause_context(source: str, start: int, end: int) -> SourceClauseContext:
    """Extract exact neighboring line context for already verified offsets."""
    line_start = source.rfind("\n", 0, start) + 1
    line_end = source.find("\n", end)
    if line_end == -1:
        line_end = len(source)
    return SourceClauseContext(
        prefix=source[line_start:start], suffix=source[end:line_end],
        previous=source[:line_start], next_line=source[line_end + 1:].split("\n", 1)[0].strip(),
    )
