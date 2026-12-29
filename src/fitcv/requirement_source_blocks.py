"""Locate model quotations against source lines without another model call.

Line IDs identify where a quotation starts, not new text or proof.  They are
computed from the same unmodified description later used for character offsets.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from fitcv.source_clause_context import optional_source_heading, source_clause_context, strip_source_bullet


@dataclass(frozen=True)
class SourceBlock:
    block_id: str
    start: int
    end: int


def source_blocks(source: str) -> dict[str, SourceBlock]:
    blocks = {}
    for match in re.finditer(r"[^\r\n]+", source):
        if not match.group().strip():
            continue
        block_id = f"B{len(blocks) + 1}"
        blocks[block_id] = SourceBlock(block_id, match.start(), match.end())
    return blocks


def render_source_blocks(source: str) -> str:
    """Supply stable start anchors without duplicating description text."""
    blocks = source_blocks(source)
    parts = []
    pos = 0
    for block in blocks.values():
        parts.extend((source[pos:block.start], f"[{block.block_id}] ", source[block.start:block.end]))
        pos = block.end
    parts.append(source[pos:])
    return "".join(parts)


def quote_matches(pattern: re.Pattern[str], source: str, *, block: SourceBlock | None = None,
                  start: int = 0, end: int | None = None) -> Iterator[re.Match[str]]:
    """A cross-line quote may start in a block and end in the following block."""
    if block is not None:
        start = max(start, block.start)
    limit = len(source) if end is None else end
    while start < limit and (match := pattern.search(source, start, limit)) is not None:
        if block is not None and match.start() >= block.end:
            break
        yield match
        # A repeated phrase can overlap itself; parent scope may identify
        # only the second witness. Advancing one character preserves that.
        start = match.start() + 1


def unique_match(matches: Iterator[re.Match[str]]) -> re.Match[str] | None:
    first = next(matches, None)
    if first is None or next(matches, None) is not None:
        return None
    return first

# Only use this for fresh top-level groups. A nested group inherits the
# already-verified parent scope, not the description's surrounding line.
_REQUIRED_HEADING = re.compile(
    r"(?:requirements|qualifications|skills|your profile|anforderungen|qualifikationen|dein profil)\s*:",
    re.IGNORECASE,
)
_EXPLICIT_NONREQUIRED = re.compile(
    r"\b(?:not|no|without|nicht|kein\w*|ohne|ideally|idealerweise|"
    r"kein\w* voraussetzung|optional|preferred|wünschenswert|von vorteil)\b",
    re.IGNORECASE,
)


def complete_group_scope(source: str, start: int, end: int) -> bool:
    """A top-level fresh group must cite the complete local requirement."""
    context = source_clause_context(source, start, end)
    prefix = strip_source_bullet(context.prefix)
    suffix = context.suffix.strip()
    quote = source[start:end]
    return (not prefix or bool(_REQUIRED_HEADING.fullmatch(prefix))) and (
        suffix in {"", ".", "!", ";"} or suffix.startswith(". ") or quote.rstrip().endswith((".", "!"))
    ) and not _EXPLICIT_NONREQUIRED.search(quote + " " + suffix) and not context.unsafe_wrapped_scope(
        required=True, terminated=quote.rstrip().endswith((".", "!")) or suffix in {".", "!"}
    )

# Heading-only zoning is deliberately conservative, advisory, and cheap.
# Unrecognized layout does not invalidate extraction or create requirements.
_CANDIDATE_HEADING = re.compile(
    r"(?:dein profil|ihr profil|deine qualifikationen|qualifikationen|anforderungen|"
    r"das bringst du mit|das bringen sie mit|was du mitbringst|requirements|qualifications|"
    r"your profile|what you bring|what you'll bring|what you will bring|minimum qualifications)",
    re.I,
)
_OTHER_HEADING = re.compile(
    r"(?:aufgaben|deine aufgaben|ihre aufgaben|das erwartet dich|wir bieten|was wir bieten|"
    r"was wir dir bieten|was wir ihnen bieten|unser angebot|deine vorteile|vorteile|"
    r"arbeitsumfeld\s*(?:&|und)\s*benefits|benefits|weitere hinweise|zusätzliche informationen|bewerbung|"
    r"responsibilities|your responsibilities|what we offer|our offer|our benefits|why join us|about us|how to apply|additional information)",
    re.I,
)


def unquoted_candidate_block_ids(source: str, clauses: list[dict]) -> list[str]:
    """Report omitted lines in recognized requirements zones, without gating.

    A source block may be an unassessed clause or just layout/context. Keep the
    warning separate from mandatory facts and screening decisions. Unverified
    quotes do not establish that the source line was successfully extracted.
    """
    ranges = sorted(
        (span["start"], span["end"])
        for clause in clauses if clause.get("source_grounding") == "verified"
        for span in clause.get("source_spans", [])
        if (span.get("source_field") == "description" and type(span.get("start")) is int
            and type(span.get("end")) is int and 0 <= span["start"] < span["end"] <= len(source)
            and source[span["start"]:span["end"]] == span.get("text"))
    )
    active = False
    pending = []
    at = 0
    for block in source_blocks(source).values():
        text = strip_source_bullet(source[block.start:block.end]).strip()
        heading = text.rstrip(":").strip()
        if _CANDIDATE_HEADING.fullmatch(heading):
            active = True
            continue
        if _OTHER_HEADING.fullmatch(heading) or optional_source_heading(heading):
            active = False
            continue
        if not active or not text or text.endswith(":"):
            continue
        while at < len(ranges) and ranges[at][1] <= block.start:
            at += 1
        if at == len(ranges) or ranges[at][0] >= block.end:
            pending.append(block.block_id)
    return pending
