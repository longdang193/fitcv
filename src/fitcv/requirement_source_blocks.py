"""Locate model quotations against source lines without another model call.

Line IDs identify where a quotation starts, not new text or proof.  They are
computed from the same unmodified description later used for character offsets.
"""
from __future__ import annotations

import re
from bisect import bisect_right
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


# A negated numeric comparison is a qualifier, not a negated requirement.
# Keep this limited to explicit bounded time quantities; do not strip arbitrary
# negation from source text, and never apply it to a trailing continuation.
_BOUND_COMPARISON = re.compile(
    r"\b(?:(?:not|no)\s+(?:more|less|longer|older|fewer)\s+than|nicht\s+(?:mehr|weniger|l\u00e4nger|k\u00fcrzer|\u00e4lter)\s+als)"
    r"\s+\d+(?:[.,]\d+)?\s+(?:months?|years?|weeks?|days?|hours?|monate[n]?|jahre[n]?|wochen?|tage[n]?|stunden?)\b",
    re.I,
)

# A distinct optional proposition following a semicolon does not qualify the
# preceding required clause. Require its own lexical subject and explicit
# preference predicate; do not accept dangling, anaphoric or overlapping
# subjects that could change the requirement's modality.
_OPTIONAL_PROPOSITION = re.compile(
    r";\s*(?P<subject>[^;.!?\r\n]+?)\s+(?:is|are|ist|sind)\s+"
    r"(?:advantageous|a plus|preferred|nice to have|von vorteil|w\u00fcnschenswert)\s*[.!]?",
    re.I,
)
_NONINDEPENDENT_SUBJECT = re.compile(
    r"^(?:and|or|but|und|oder|aber|sowie|this|these|that|those|they|it|both|das|diese\w*|sie|beide\w*)\b",
    re.I,
)
_SCOPE_STOPWORDS = frozenset("and or und oder the a an in with mit von der die das den dem des skills skill kenntnisse kenntnis".split())


def _independent_optional_suffix(quote: str, suffix: str) -> bool:
    match = _OPTIONAL_PROPOSITION.fullmatch(suffix)
    if not match:
        return False
    subject = match["subject"].strip()
    if not subject or _NONINDEPENDENT_SUBJECT.match(subject):
        return False
    quote_terms = set(re.findall(r"\w+", quote.casefold())) - _SCOPE_STOPWORDS
    subject_terms = set(re.findall(r"\w+", subject.casefold())) - _SCOPE_STOPWORDS
    return bool(subject_terms and not quote_terms.intersection(subject_terms))


def complete_group_scope(source: str, start: int, end: int) -> bool:
    """A top-level fresh group must cite the complete local requirement."""
    context = source_clause_context(source, start, end)
    prefix = strip_source_bullet(context.prefix)
    suffix = context.suffix.strip()
    quote = source[start:end]
    separate_optional = _independent_optional_suffix(quote, suffix)
    modality_text = _BOUND_COMPARISON.sub(" ", quote) + (" " if separate_optional else " " + suffix)
    return (not prefix or bool(_REQUIRED_HEADING.fullmatch(prefix))) and (
        suffix in {"", ".", "!", ";"} or suffix.startswith(". ") or quote.rstrip().endswith((".", "!"))
        or separate_optional
    ) and not _EXPLICIT_NONREQUIRED.search(modality_text) and not context.unsafe_wrapped_scope(
        required=True, terminated=quote.rstrip().endswith((".", "!")) or suffix in {".", "!"} or separate_optional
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


# Only explicitly recognized headings establish a noncandidate zone. An inline
# heading has a colon; a new unrecognized heading resets scope to unknown.
# Retain a clear candidate requirement even if it is placed under the wrong
# heading, or follows independent employer context on the same line.
_CANDIDATE_CUE = re.compile(
    r"\b(?:(?:candidates?|applicants?|you|du|sie|bewerber(?:innen)?)\s+(?:must|need to|are required to|musst|m\u00fcssen|ben\u00f6tigst|ben\u00f6tigen)"
    r"|must have|must know|required(?: skills?| knowledge| experience)?|erforderlich|vorausgesetzt|zwingend)\b", re.I,
)
_CLAUSE_BREAK = re.compile(r";|(?<=[.!?])\s+")
_UNKNOWN_INLINE_HEADING = re.compile(r"[^\W\d_]+(?:[ /&-]+[^\W\d_]+){0,5}", re.UNICODE)
_OPEN_CANDIDATE_CUE = re.compile(r"(?:must have|must know|required|erforderlich|vorausgesetzt)\s*$", re.I)


def _is_candidate_heading(heading: str) -> bool:
    return bool(_CANDIDATE_HEADING.fullmatch(heading) or _REQUIRED_HEADING.fullmatch(heading + ":"))


def _block_zone(text: str, current: str) -> tuple[str, bool]:
    """Return zone and heading-only flag; recognize inline and bare headings."""
    content = strip_source_bullet(text).strip("*").strip()
    heading, separator, body = content.partition(":")
    heading = heading.strip().strip("*").strip()
    if _is_candidate_heading(heading):
        return "candidate", not body.strip("* ")
    if _OTHER_HEADING.fullmatch(heading) or optional_source_heading(heading):
        return "other", not body.strip("* ")
    if separator and not _DISCOURSE_PREFIX.fullmatch(heading + ":") and (not body.strip("* ") or _UNKNOWN_INLINE_HEADING.fullmatch(heading)):
        return "unknown", not body.strip("* ")
    return current, False


def noncandidate_source_spans(source: str, blocks: dict[str, SourceBlock]):
    """Build a cheap per-description classifier for exact citation offsets.

    Return true only if every intersected source line is in an explicitly
    noncandidate section and no local affirmative candidate cue exists. A
    provider block ID never establishes zone; the verified offsets do.
    """
    zone = "unknown"
    lines = []
    for block in blocks.values():
        zone, heading_only = _block_zone(source[block.start:block.end], zone)
        lines.append((block, zone, heading_only))
    starts = [block.start for block, _, _ in lines]

    def noncandidate(start: int, end: int) -> bool:
        first = bisect_right(starts, start) - 1
        if first < 0:
            return False
        for index in range(first, len(lines)):
            block, scope, heading_only = lines[index]
            if block.start >= end:
                break
            if scope != "other" or heading_only or start >= block.end:
                return False
            left, right = max(start, block.start), min(end, block.end)
            line = source[block.start:block.end]
            # Bound candidate cues to the same proposition, not a later
            # semicolon-separated requirement in employer context.
            local_start, local_end = 0, len(line)
            for boundary in _CLAUSE_BREAK.finditer(line):
                if boundary.end() <= left - block.start:
                    local_start = boundary.end()
                elif boundary.start() >= right - block.start:
                    local_end = boundary.start()
                    break
            proposition = line[local_start:local_end]
            prefix, separator, _ = proposition.partition(":")
            if (_CANDIDATE_CUE.search(proposition)
                    or (separator and _is_candidate_heading(prefix.strip()))):
                return False
            if index > 0 and left == block.start:
                previous = lines[index - 1][0]
                if _OPEN_CANDIDATE_CUE.search(source[previous.start:previous.end]):
                    return False
        return True

    return noncandidate


_DISCOURSE_PREFIX = re.compile(r"(?:last but not least|lastly|finally|zu guter letzt|nicht zuletzt)\s*:", re.I)
_MATERIAL_TEXT = re.compile(r"[\w+#]")


def _incomplete_block(source: str, block: SourceBlock, ranges: list[tuple[int, int]], at: int) -> bool:
    """Check uncovered gaps in an intersected block; formatting alone is not a gap."""
    cursor = block.start
    while at < len(ranges) and ranges[at][0] < block.end:
        left, right = ranges[at]
        if cursor < left:
            gap = source[cursor:left]
            if cursor == block.start:
                gap = strip_source_bullet(gap)
                if _DISCOURSE_PREFIX.fullmatch(gap) or (gap.endswith(":") and _is_candidate_heading(gap[:-1].strip())):
                    gap = ""
            if _MATERIAL_TEXT.search(gap):
                return True
        cursor = max(cursor, min(block.end, right))
        at += 1
    suffix = source[cursor:block.end].strip()
    return bool(_MATERIAL_TEXT.search(suffix) and not _independent_optional_suffix(source[block.start:cursor], suffix))


def unquoted_candidate_block_ids(source: str, clauses: list[dict], *, require_complete: bool = True) -> list[str]:
    """Report omitted or incomplete lines in recognized requirements zones, without gating.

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
    if require_complete:
        # Merge overlapping/adjacent verified witnesses before the block sweep.
        # Each block is visited once, even when a parent and its leaves quote
        # the same interval; uncovered words/connectors still trigger review.
        covered: list[tuple[int, int]] = []
        for left, right in ranges:
            if covered and left <= covered[-1][1]:
                covered[-1] = (covered[-1][0], max(covered[-1][1], right))
            else:
                covered.append((left, right))
        ranges = covered
    active = False
    pending = []
    at = 0
    for block in source_blocks(source).values():
        text = strip_source_bullet(source[block.start:block.end]).strip()
        heading = text.rstrip(":").strip()
        if require_complete:
            zone, heading_only = _block_zone(text, "candidate" if active else "unknown")
            active = zone == "candidate"
            if heading_only:
                continue
        else:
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
        if (at == len(ranges) or ranges[at][0] >= block.end
                or require_complete and _incomplete_block(source, block, ranges, at)):
            pending.append(block.block_id)
    return pending


# Explicit, persisted opt-in mode. Legacy enrichment remains compatible.
SOURCE_ATTESTED_SKILL_MODE = "source_attested_projection_v1"
SOURCE_ATTESTED_SCOPE_REVISION = "scope_v4"


def source_attested_skill_mode(job) -> bool:
    # Only an application-owned mode marker activates the experimental route.
    # Model-supplied scope/occurrence metadata cannot opt a legacy run in.
    return job.get("required_skill_proof_mode") == SOURCE_ATTESTED_SKILL_MODE


def exact_clause_quote(clause, source: str) -> str | None:
    spans = clause.get("source_spans") or []
    if len(spans) != 1 or not isinstance(spans[0], dict):
        return None
    span = spans[0]
    start, end = span.get("start"), span.get("end")
    if (span.get("source_field") != "description" or type(start) is not int or type(end) is not int
            or not 0 <= start < end <= len(source) or source[start:end] != span.get("text")):
        return None
    return source[start:end]


def literal_skill_mention(text: str, skill: str) -> bool:
    text = " ".join(text.casefold().split())
    skill = " ".join(skill.casefold().split())
    # Letter/digit/code-symbol boundaries avoid matching C inside C++, SQL
    # inside NoSQL, or a token inside a different compound expression.
    return bool(skill and re.search(r"(?<![\w+#])" + re.escape(skill) + r"(?![\w+#])", text))


def verified_skill_leaves(job):
    """Yield authoritative typed leaf records with an exact source witness.

    Never use a supplied flat-entity ID to manufacture a requirement.
    """
    source = str(job.get("description_cleaned") or job.get("description") or "")
    for clause in job.get("mandatory_clauses") or []:
        if (not isinstance(clause, dict) or clause.get("source_grounding") != "verified"
                or clause.get("required") is not True or not clause.get("occurrence_id")
                or clause.get("clause_type") not in {"required_skill", "technical"}
                or clause.get("scope_kind") in {"job_condition", "application_instruction"}
                or clause.get("compound_operator") or clause.get("child_occurrence_ids")):
            continue
        quote = exact_clause_quote(clause, source)
        if quote is not None:
            yield clause, quote


def project_required_skill_entities(job):
    """Associate each flat signal with at most one literal source occurrence.

    Metadata is traceability, not support. Ambiguous or unlinked signals stay
    available for retrieval/relevance but cannot mint a mandatory occurrence.
    """
    leaves = list(verified_skill_leaves(job))
    projected = []
    for entity in job.get("required_skill_entities") or []:
        if not isinstance(entity, dict):
            continue
        entry = dict(entity)
        entry.pop("source_requirement_id", None)
        raw = str(entry.get("raw_text") or "").strip()
        matches = {clause["occurrence_id"] for clause, quote in leaves if literal_skill_mention(quote, raw)}
        if len(matches) == 1:
            entry["source_requirement_id"] = next(iter(matches))
            entry["proof_role"] = "source_projection"
        else:
            entry["proof_role"] = "relevance_only"
        projected.append(entry)
    return projected


def compound_shared_scope_unverified(job, occurrence_id: str) -> bool:
    """A bare child cannot prove unmodeled scope preceding/following a group.

    Existing structured parent qualifiers use the scoped evaluator. Otherwise
    only a connector-only group (plus a neutral requirement label) is fully
    established by its bare children; leave richer shared scope partial.
    """
    source = str(job.get("description_cleaned") or job.get("description") or "")
    clauses = {
        str(c.get("occurrence_id")): c for c in job.get("mandatory_clauses") or []
        if isinstance(c, dict) and c.get("occurrence_id") and c.get("source_grounding") == "verified"
    }
    child = occurrence_id
    seen = set()
    neutral = re.compile(r"(?:requirements?|required(?: skills)?|qualifications?|you (?:must )?have|must have|du (?:musst|hast))\s*:?", re.I)
    while child not in seen:
        seen.add(child)
        parents = [c for c in clauses.values() if child in (c.get("child_occurrence_ids") or [])]
        if not parents:
            return False
        # A graph with more than one parent has ambiguous inherited scope.
        if len(parents) != 1:
            return True
        parent = parents[0]
        if exact_clause_quote(parent, source) is None:
            return True
        if not ({k: v for k, v in (parent.get("qualifiers") or {}).items() if k not in {"parts", "required_parts"}}):
            span = parent["source_spans"][0]
            direct = [clauses.get(str(cid)) for cid in parent.get("child_occurrence_ids") or []]
            if any(not c or exact_clause_quote(c, source) is None for c in direct):
                return True
            spans = [c["source_spans"][0] for c in direct]
            prefix = source[span["start"]:min(s["start"] for s in spans)].strip(" \t\r\n.,:;()")
            suffix = source[max(s["end"] for s in spans):span["end"]].strip(" \t\r\n.,:;()!?")
            if (prefix and not neutral.fullmatch(prefix)) or suffix:
                return True
        child = str(parent["occurrence_id"])
    return True


def source_skill_requirement_contexts(job) -> list[str]:
    """Return full source roots for downstream contextual summaries."""
    source = str(job.get("description_cleaned") or job.get("description") or "")
    clauses = {
        str(c.get("occurrence_id")): c for c in job.get("mandatory_clauses") or []
        if isinstance(c, dict) and c.get("occurrence_id") and c.get("source_grounding") == "verified"
    }
    parents = {str(cid): oid for oid, row in clauses.items() for cid in row.get("child_occurrence_ids") or []}
    roots = []
    for leaf, _ in verified_skill_leaves(job):
        oid = str(leaf["occurrence_id"])
        seen = set()
        while oid in parents and oid not in seen:
            seen.add(oid)
            oid = parents[oid]
        if oid in seen:
            continue
        quote = exact_clause_quote(clauses[oid], source)
        if quote and quote not in roots:
            roots.append(quote)
    return roots
