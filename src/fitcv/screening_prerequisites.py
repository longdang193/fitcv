"""Conservative screening checks for source-backed objective prerequisites.

These are not a general fit evaluator: no skills, languages, inferred
qualifications or field similarity are grounds for rejection here.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from collections.abc import Mapping
from typing import Any


_SPACE = re.compile(r"\s+")
_ACTIVE = {"present", "current", "ongoing", "now", "seit", "heute", "laufend", "in progress", "bis heute"}
_DOCTORATE = re.compile(r"\b(?:ph\.?\s*d\.?|doctorat(?:e|al)|doktorand(?:in)?|promotion)\b", re.I)
_UNIVERSITY = re.compile(r"\b(?:master|bachelor|m\.?\s*sc\.?|b\.?\s*sc\.?|m\.?\s*a\.?|b\.?\s*a\.?)\b", re.I)
_PHD_CURRENT_PURSUIT = r"currently\s+(?:pursuing|enrolled\s+in)\s+(?:an?\s+)?(?:ph\.?\s*d\.?|doctorate|doctoral\s+(?:degree|program(?:me)?))"
_PHD_ENROLMENT = re.compile(
    r"\b(?:ph\.?\s*d\.?|doctoral)\s+(?:student|candidate)\b|"
    r"\b(?:doktorand(?:in)?|promovierend[eern]*)\b|\b" + _PHD_CURRENT_PURSUIT + r"\b", re.I,
)
_PHD_YEAR_STAGE = re.compile(r"\b(?:in (?:your|the) (?:third|3rd) year or later|(?:at least|minimum) (?:the )?third year)\b", re.I)
_SCHOOL_ROLE = re.compile(r"\bschülerpraktikum\b|\bfos[- ]praktik\w*|\bschool\s+(?:pupil|student)\s+internship\b", re.I)
_SCHOOL_CONDITION = re.compile(r"\b(?:schulzeit|schulferien|school\s+holidays|currently\s+attend\w*\s+school|fachoberschule|fos[- ]jahrespraktikum)\b", re.I)
_OPTIONAL = re.compile(r"\b(?:preferred|desirable|optional|ideally|nice\s+to\s+have|wünschenswert|idealerweise|von vorteil|plus)\b", re.I)
_AMBIGUOUS_ALT = re.compile(r"\b(?:or|oder)\b(?!\s+(?:a\s+)?related\s+(?:field|discipline)\b)", re.I)
# Only an anchored list of study fields sharing one explicit doctorate status
# can justify treating OR as a field choice, rather than an applicant path.
_PHD_FIELD = r"[^,;.!?/:()\[\]]+"
_PHD_RELATED_FIELD = r"(?:a\s+)?(?:(?:closely|directly)\s+)?related\s+(?:field|discipline)"
_PHD_FIELD_ALTERNATIVE = re.compile(
    r"(?:(?:you\s+)?are\s+)?(?:(?:an?\s+)?(?:ph\.?\s*d\.?|doctoral)\s+(?:student|candidate)|"
    + _PHD_CURRENT_PURSUIT + r")\s+in\s+(?P<fields>" + _PHD_FIELD + r"(?:,\s*" + _PHD_FIELD + r")*?)"
    r",?\s+or\s+" + _PHD_RELATED_FIELD
    + r"(?:,?\s+in\s+(?:your|the)\s+(?:third|3rd)\s+year\s+or\s+later)?[.!]?", re.I,
)
_PHD_AMBIGUOUS_ALT = re.compile(r"\b(?:or|oder)\b(?!\s+" + _PHD_RELATED_FIELD + r"\b)", re.I)
_PHD_NON_FIELD = re.compile(
    r"\b(?:degree|student|candidate|graduate|experience|training|qualification|"
    r"certificate|certification|enrolment|enrollment|programme|program|"
    r"without|not|instead|alternatively|either|eligible|preferred|optional)\b", re.I,
)
_PHD_CURRENT_PURSUIT_CLAUSE = re.compile(
    r"(?:(?:you\s+)?are\s+)?" + _PHD_CURRENT_PURSUIT
    + r"(?:\s+in\s+(?P<fields>" + _PHD_FIELD + r"))?[.!]?", re.I,
)
_YEAR_ALTERNATIVE = re.compile(r"\bor\s+later\b|\boder\s+später\b", re.I)
# This exception can turn an OR from ambiguous into a hard exclusion. Only
# grant it where the cited enrolment phrase has a compatible requirement
# scope, not merely because the extractor labels a literal quote required.
_PHD_EXPLICIT_REQUIRED_PREFIX = re.compile(
    r"(?:(?:you\s+)?(?:must\s+be|need\s+to\s+be)|"
    r"applicants?\s+must\s+be|candidates?\s+must\s+be|"
    r"we\s+require|(?:mandatory|required|essential|minimum)"
    r"(?:\s+(?:qualifications?|requirements?|education))?\s*:?)", re.I
)
_PHD_NEUTRAL_PREFIX = re.compile(r"(?:you\s+)?are|currently", re.I)
_OPTIONAL_EDUCATION_HEADING = re.compile(
    r"(?:preferred|optional|desirable|nice\s+to\s+have|ideally|idealerweise|"
    r"wünschenswert|von\s+vorteil)"
    r"(?:\s+(?:qualifications?|requirements?|skills?|experience|education|"
    r"criteria|background|kenntnisse|erfahrung|voraussetzungen))*\s*:?", re.I
)
_REQUIRED_EDUCATION_HEADING = re.compile(
    r"(?:(?:required|mandatory|essential|minimum)(?:\s+"
    r"(?:qualifications?|requirements?|skills?|experience|education|criteria|background))*|"
    r"qualifications?|requirements?|your\s+profile|who\s+you\s+are|"
    r"what\s+you\s+bring|what\s+you\s+need|"
    r"we(?:'|’)d\s+love\s+to\s+meet\s+you\s+if\s+you\s+are)\s*:?", re.I
)
_NON_DOCTORAL_PATH = re.compile(
    r"\b(?:master|bachelor)(?:['’]s)?\s+(?:degrees?|students?|candidates?|graduates?|programmes?|programs?|in)\b|"
    r"\b(?:master|bachelor)stud\w*\b|\b(?:[mb]\.\s*(?:sc|a)\.?)\b|"
    r"\b(?:without|no)\s+(?:an?\s+)?(?:current\s+)?(?:ph\.?\s*d\.?|doctorate|doctoral\s+(?:degree|enrolment|enrollment))\b|"
    r"\bnon[- ](?:ph\.?\s*d\.?|doctoral)\s+(?:applicants?|candidates?|students?)\b|"
    r"\b(?:equivalent|comparable|relevant)\s+(?:(?:industry|professional|work|research)\s+)?experience\b", re.I
)
_ALTERNATIVE_ELIGIBILITY = re.compile(
    r"\b(?:alternatives?|alternatively|instead|consider(?:ed|s)?|welcome(?:d)?|"
    r"accept(?:ed|able|s)?|eligible|(?:may|can)\s+(?:also\s+)?apply|open\s+to|"
    r"alternativ|willkommen|können\s+sich\s+bewerben)\b", re.I
)

_MANDATORY_INTERNSHIP = re.compile(r"\bmandatory internship\b|\bcompulsory internship\b|\bpflichtpraktik(?:um(?:s)?|a|ant(?:in|:in|\*in)?)\b", re.I)
_MANDATORY_INTERNSHIP_PROOF = re.compile(
    r"\b(?:prescribed|required|proof|confirmation|regulations|must|curricul\w*|"
    r"nachweis|vorgeschrieben|prüfungsordnung|studienordnung|pflichtpraktik(?:um|ant))\b", re.I
)
_WORK_PERMIT = re.compile(r"\b(?:work permit|right to work|work authori[sz]ation|arbeitserlaubnis|arbeitsgenehmigung)\b", re.I)
# Only unqualified *total professional experience* upper bounds are directly
# comparable with the dated professional record; sector-specific caps are not.
_TOTAL_EXP_CAP = re.compile(
    r"(?:less than|fewer than|no more than|at most|up to|maximum(?: of)?)\s+"
    r"(?P<amount>\d+|one|two|three|four|five)\s+years?\s+(?:of\s+)?(?:professional|work)\s+experience[.!]?",
    re.I,
)
_ANY_EXP_CAP = re.compile(r"\b(?:up to|less than|fewer than|maximum(?: of)?|bis zu|maximal|höchstens)\s+(?:\d+|one|two|three|four|five|eins|zwei|drei|vier|fünf)\s+(?:years?|jahr\w*)\s+(?:of\s+)?(?:work\s+experience|professional\s+experience|arbeitserfahrung|berufserfahrung)\b", re.I)
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}

# Explicit, narrow credentials. A missing credential in a profile is uncertainty
# (review), not proof the candidate does not hold it.
_CREDENTIAL_RULES = (
    ("pharmacy_second_state_exam", re.compile(r"\b(?:2\.|zweites?|second)\s*(?:staats\s*examen|state\s+exam(?:ination)?)\b", re.I), re.compile(r"\b(?:2\.|zweites?|second)\s*(?:staats\s*examen|state\s+exam(?:ination)?)\b", re.I)),
    ("law_degree", re.compile(r"\b(?:abgeschlossen\w*\s+juristisches\s+studium|completed\s+law\s+degree|degree\s+in\s+law)\b", re.I), re.compile(r"\b(?:law|juris doctor|ll\.?\s*[bm]\.?|rechtswissenschaft\w*|juristisches?\s+studium|jura)\b", re.I)),
    ("speech_therapy_qualification", re.compile(r"\b(?:abgeschlossen\w*\s+(?:berufs)?ausbildung\s+als\s+logopäd\w*|qualified\s+speech\s+(?:and\s+language\s+)?therapist)\b", re.I), re.compile(r"\b(?:logopäd\w*|speech\s+(?:and\s+language\s+)?therap\w*)\b", re.I)),
    ("legal_professional_training", re.compile(r"\babgeschlossen\w*\s+(?:berufs)?ausbildung\s+als\s+rechtsanwaltsfachangestellte\w*\b", re.I), re.compile(r"\b(?:rechtsanwaltsfachangestellte\w*|rechtsfachwirt\w*)\b", re.I)),
)


def _text(value: object) -> str:
    return _SPACE.sub(" ", str(value or "")).strip()


def _rows(profile: Mapping[str, Any], key: str, alternative: str = "") -> list[Mapping[str, Any]]:
    entries = profile.get(key)
    if entries is None and alternative:
        entries = profile.get(alternative)
    return [entry for entry in entries if isinstance(entry, Mapping)] if isinstance(entries, list) else []


def _active_study(profile: Mapping[str, Any]) -> tuple[bool, bool, list[str]]:
    """Return known active doctorate, known university stage, and active level labels."""
    levels = []
    current_doctorate = False
    current_university = False
    for entry in _rows(profile, "education"):
        degree = _text(entry.get("degree"))
        status = _text(entry.get("end") or entry.get("end_date") or entry.get("status")).casefold()
        if status not in _ACTIVE:
            # Missing/ambiguous doctorate dates leave concurrent enrolment open.
            if _DOCTORATE.search(degree) and not re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", status):
                levels.append("")
            continue
        levels.append(degree)
        current_doctorate |= bool(_DOCTORATE.search(degree))
        current_university |= bool(_UNIVERSITY.search(degree))
    return current_doctorate, current_university, levels


def _month_ordinal(value: Any) -> int | None:
    # Exclude year-only/imprecise and ongoing records: use a conservative lower
    # bound from completed, dated professional records only.
    match = re.fullmatch(r"(\d{4})-(\d{2})(?:-\d{2})?", _text(value))
    if not match or not 1 <= int(match.group(2)) <= 12:
        return None
    return int(match.group(1)) * 12 + int(match.group(2)) - 1


def _professional_months_lower_bound(profile: Mapping[str, Any]) -> int:
    periods: set[int] = set()
    for entry in _rows(profile, "experiences", "experience"):
        label = " ".join(_text(entry.get(k)) for k in ("role", "title", "employment_type", "type"))
        if re.search(r"\b(?:intern(?:ship)?|praktikant|volunteer|student|apprentice|trainee)\b", label, re.I):
            continue
        if not _text(entry.get("company") or entry.get("employer")) or not label.strip():
            continue
        start = _month_ordinal(entry.get("start") or entry.get("start_date"))
        end = _month_ordinal(entry.get("end") or entry.get("end_date"))
        if start is not None and end is not None and 0 < end - start <= 12 * 80:
            # Dates at month precision establish all intervening months, not the
            # start/end partial month. Union removes overlapping roles.
            periods.update(range(start + 1, end))
    return len(periods)


def _credential_evidence(profile: Mapping[str, Any], pattern: re.Pattern[str], *, allow_certifications: bool = True) -> bool:
    for entry in _rows(profile, "education"):
        end = _text(entry.get("end") or entry.get("end_date"))
        if end and end.casefold() not in _ACTIVE and pattern.search(" ".join(_text(entry.get(k)) for k in ("degree", "field"))):
            return True
    return allow_certifications and any(pattern.search(_text(entry.get("name") or entry.get("title"))) for entry in _rows(profile, "certifications"))


def _source_anchor_bounds(
    source: str, span: Mapping[str, Any], quote: str, *, unique_fallback: bool = False,
) -> tuple[int, int] | None:
    """Bind the quotation to its actual witnessed occurrence.

    Older rows may omit offsets. A unique literal occurrence is adequate for
    the narrow doctoral exception, but ambiguous or invalid supplied offsets
    must never select a different occurrence of the same words.
    """
    start, end = span.get("start"), span.get("end")
    if type(start) is int and type(end) is int:
        if 0 <= start < end <= len(source) and _text(source[start:end]).casefold() == quote.casefold():
            return start, end
        return None
    if start is not None or end is not None or not unique_fallback:
        return None
    pattern = r"\s+".join(re.escape(part) for part in quote.split())
    matches = re.finditer(r"(?<!\w)" + pattern + r"(?!\w)", source, re.I)
    match = next(matches, None)
    if match is None or next(matches, None) is not None:
        return None
    return match.span()


def _shared_doctoral_requirement_scope(source: str, start: int, end: int) -> bool:
    """Reject optional, negative, truncated, or otherwise unclear modality.

    Keep the surrounding line structure to distinguish qualification headings
    from individual bullets. Only permit a complete qualification line or a
    narrow explicit requirement prefix; a literal phrase within a larger
    narrative is not independent proof of mandatory status.
    """
    before = source[:start]
    after = source[end:]
    boundary = r"[\s,;.:()\[\]{}–—-]*"
    if re.search(r"(?:\b(?:or|oder|alternatively)\b|/)" + boundary + r"$", before[-100:], re.I) or re.match(
        boundary + r"(?:or\b|oder\b|alternatively\b|/)", after[:100], re.I
    ):
        return False

    line_prefix = before.rsplit("\n", 1)[-1]
    # A previous sentence can precede the cited requirement on the same line.
    # Do not split off internal punctuation or negation within its own clause.
    prefix = re.split(r"(?<=[.!?])\s+", line_prefix)[-1]
    prefix = _text(prefix).lstrip("•*-–— ").strip()
    explicit_required = bool(_PHD_EXPLICIT_REQUIRED_PREFIX.fullmatch(prefix))
    if prefix and not explicit_required and not _PHD_NEUTRAL_PREFIX.fullmatch(prefix):
        return False

    # A parenthetical qualification or any unfinished same-sentence text may
    # change the modality or introduce a missing alternative. A punctuation
    # boundary is safe to inspect separately in the wider source below.
    suffix = _text(after.split("\n", 1)[0])
    if suffix:
        if source[end-1:end] not in ".!?" and not re.match(r"^[.!?](?:\s|$)", suffix):
            return False
        # A qualifier can follow even a captured terminal punctuation mark.
        if re.match(boundary + r"(?:preferred|optional|desirable|not\s+(?:required|mandatory|necessary))\b", suffix, re.I):
            return False
    elif re.match(r"\s*[\[(]\s*(?:preferred|optional|desirable|not\s+(?:required|mandatory|necessary))\b", after, re.I):
        # Also recognize a wrapped parenthetical on its own continuation line.
        return False

    # Recognize the nearest explicit qualification heading, even when other
    # bullets intervene. An explicit mandatory prefix on this line overrides
    # an earlier heading, but an unqualified bullet under Preferred does not.
    if not explicit_required:
        for line in reversed(before.splitlines()[:-1] if line_prefix else before.splitlines()):
            heading = _text(line).strip("•*-–— ")
            if _OPTIONAL_EDUCATION_HEADING.fullmatch(heading):
                return False
            if _REQUIRED_EDUCATION_HEADING.fullmatch(heading):
                break

    # The model can omit a separate, source-explicit alternative applicant
    # path. Inspect sentences/lines, not raw token proximity: mentioning a
    # degree or experience in unrelated narrative is not enough.
    for segment in re.split(r"\n|(?<!\bPh\.D\.)(?<!\b[MB]\.Sc\.)(?<!\b[MB]\.A\.)(?<=[.!?])\s+", source, flags=re.I):
        if _NON_DOCTORAL_PATH.search(segment) and _ALTERNATIVE_ELIGIBILITY.search(segment):
            return False
    return True


def _safe_doctoral_fields(match: re.Match[str]) -> bool:
    fields = match.group("fields") or ""
    return not (_PHD_NON_FIELD.search(fields) or _NON_DOCTORAL_PATH.search(fields)
                or _UNIVERSITY.search(fields) or _OPTIONAL.search(fields))


def _source_proves_shared_doctoral_status(
    quote: str, row: Mapping[str, Any], children: Mapping[str, Mapping[str, Any]],
    source: str, anchor: tuple[int, int] | None,
) -> bool:
    """An OR can vary the academic field while keeping PhD enrolment mandatory.

    Only allow this narrow exception when the literal parent quote independently
    establishes doctoral status and covers every verified direct alternative.
    Model child values alone are not source evidence; missing or wider branches
    leave the OR ambiguous.
    """
    without_year = _YEAR_ALTERNATIVE.sub("", quote)
    field_match = _PHD_FIELD_ALTERNATIVE.fullmatch(quote)
    if (anchor is None or not field_match or _PHD_AMBIGUOUS_ALT.search(without_year)
            or not _safe_doctoral_fields(field_match)):
        return False
    # A single complete parent anchor is necessary: another parent span may
    # express an alternative not captured by the direct child anchors.
    parent_spans = row.get("source_spans")
    if not isinstance(parent_spans, list) or len(parent_spans) != 1:
        return False
    child_ids = row.get("child_occurrence_ids")
    if not isinstance(child_ids, list) or len(set(map(str, child_ids))) < 2:
        return False
    parent_start, parent_end = anchor
    parent_source = source[parent_start:parent_end]
    for child_id in child_ids:
        child = children.get(str(child_id))
        if not child or child.get("source_grounding") != "verified" or child.get("required") is not True:
            return False
        spans = child.get("source_spans")
        if not isinstance(spans, list) or not spans:
            return False
        for span in spans:
            if not isinstance(span, Mapping) or span.get("source_field") != "description":
                return False
            child_quote = _text(span.get("text"))
            if not child_quote:
                return False
            if span.get("start") is not None or span.get("end") is not None:
                child_anchor = _source_anchor_bounds(source, span, child_quote)
                if child_anchor is None or not parent_start <= child_anchor[0] < child_anchor[1] <= parent_end:
                    return False
            elif _source_anchor_bounds(parent_source, span, child_quote, unique_fallback=True) is None:
                return False
        # A conflicting explicit alternative in the parsed meaning must not be
        # silently ignored, even when its source anchor was too narrowly split.
        value = _text(child.get("value"))
        if _UNIVERSITY.search(value) and not _PHD_ENROLMENT.search(value):
            return False
    # A model may quote the shared doctoral field requirement and represent
    # the immediately following year condition as a separate occurrence.
    # Widen only the scope check, not the original verified source anchor;
    # require the complete literal year suffix, never a new applicant path.
    tail = source[parent_end:].split("\n", 1)[0]
    if re.fullmatch(r",\s*in\s+(?:your|the)\s+(?:third|3rd)\s+year\s+or\s+later[.!]?", _text(tail), re.I):
        scope_end = parent_end + len(tail)
        if re.match(r"\s*(?:is\s+)?not\s+(?:required|mandatory|necessary)\b", source[scope_end:], re.I):
            return False
        return _shared_doctoral_requirement_scope(source, parent_start, scope_end)
    return _shared_doctoral_requirement_scope(source, *anchor)


def _source_quotes(job: Mapping[str, Any]) -> list[tuple[str, bool, bool, bool]]:
    """Return source anchors, verification, OR-parent, and shared-PhD proof status.

    Re-check literal source presence even for verified metadata. Unverified
    extraction spans which can be independently located permit review only.
    """
    raw_source = str(job.get("description_cleaned") or job.get("description") or "")
    source = _text(raw_source).casefold()
    rows = job.get("mandatory_clauses")
    if not source or not isinstance(rows, list):
        return []
    result = []
    children = {str(row.get("occurrence_id")): row for row in rows
                if isinstance(row, Mapping) and row.get("occurrence_id")}
    child_ids = {
        str(child_id)
        for row in rows if isinstance(row, Mapping) and row.get("compound_operator") == "OR"
        for child_id in (row.get("child_occurrence_ids") or [])
    }
    for row in rows:
        if not isinstance(row, Mapping) or row.get("required") is not True:
            continue
        if row.get("compound_child") or str(row.get("occurrence_id") or "") in child_ids:
            continue
        if row.get("clause_type") not in {"education", "qualification", "employment_constraint", "certification", "experience"}:
            continue
        spans = row.get("source_spans")
        if not isinstance(spans, list):
            continue
        for span in spans:
            if not isinstance(span, Mapping) or span.get("source_field") != "description":
                continue
            quote = _text(span.get("text"))
            if not quote or quote.casefold() not in source or _OPTIONAL.search(quote):
                continue
            # Prefer verified offsets when available; the first occurrence of
            # identical words may be under a different qualification heading.
            is_or = row.get("compound_operator") == "OR"
            anchor = _source_anchor_bounds(
                raw_source, span, quote, unique_fallback=bool(
                    _PHD_FIELD_ALTERNATIVE.fullmatch(quote) or _PHD_CURRENT_PURSUIT_CLAUSE.fullmatch(quote)
                ),
            )
            if anchor is not None:
                start, end = anchor
                before = _text(raw_source[max(0, start-200):start]).casefold()[-40:]
                after = _text(raw_source[end:end+200]).casefold()[:45]
            else:
                idx = source.find(quote.casefold())
                end = idx + len(quote.casefold())
                before, after = source[max(0, idx-40):idx], source[end:end+45]
            if re.search(r"(?:ideally|preferred|optional|desirable|idealerweise|wünschenswert|von vorteil)\s*[:–-]?\s*$", before, re.I):
                continue
            if re.match(r"\s*(?:is|are)?\s*(?:not required|not necessary|not a requirement|nicht erforderlich|nicht notwendig|kein muss|optional|preferred|wünschenswert)", after, re.I):
                continue
            shared_phd = is_or and _source_proves_shared_doctoral_status(
                quote, row, children, raw_source, anchor
            )
            # Newly recognized pursuit wording and field lists do not bypass
            # full scope even when extraction omitted the OR graph.
            field_match = _PHD_FIELD_ALTERNATIVE.fullmatch(quote)
            if not is_or and (field_match or re.search(_PHD_CURRENT_PURSUIT, quote, re.I)):
                match = field_match or _PHD_CURRENT_PURSUIT_CLAUSE.fullmatch(quote)
                if (anchor is None or match is None or not _safe_doctoral_fields(match)
                        or _PHD_AMBIGUOUS_ALT.search(_YEAR_ALTERNATIVE.sub("", quote))
                        or not _shared_doctoral_requirement_scope(raw_source, *anchor)):
                    continue
                shared_phd = bool(field_match)
            result.append((quote, row.get("source_grounding") == "verified", is_or, shared_phd))
    return result


def assess_objective_prerequisites(
    job: Mapping[str, Any], candidate_profile: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Identify known conflicts and review-only unknown objective prerequisites.

    Candidate profile absence is unknown. A known current degree-stage conflict
    or dated *total* professional experience beyond a literal employer cap can
    be rejected. Missing licenses, mandatory internship proof and authorization
    remain review-only. Language and transferable subject relevance are excluded.
    """
    if candidate_profile is None:
        return []
    profile = candidate_profile
    result: dict[str, dict[str, Any]] = {}
    doctorate, university, levels = _active_study(profile)
    unknown_active_level = any(not (_DOCTORATE.search(level) or _UNIVERSITY.search(level)) for level in levels)
    title = _text(job.get("title") or job.get("job_title"))
    prefs = profile.get("preferences") or profile.get("search_preferences") or {}
    prefs = prefs if isinstance(prefs, Mapping) else {}

    def add(requirement: str, quote: str, *, conflict: bool = False, detail: str = "Confirm prerequisite against the candidate profile.") -> None:
        code = "objective_credential_conflict" if conflict else "objective_credential_review"
        previous = result.get(requirement)
        if previous is not None and (not conflict or previous["code"] == code):
            return
        result[requirement] = {
            "code": code,
            "message": detail,
            "details": {"requirement": requirement, "source_quote": quote, "assessment": "conflict" if conflict else "unknown"},
        }

    quotes = _source_quotes(job)
    phd_context = any(_PHD_ENROLMENT.search(quote) for quote, _, _, _ in quotes)
    for quote, verified, is_or, shared_phd in quotes:
        ambiguous_alternative = is_or or bool(_AMBIGUOUS_ALT.search(quote))
        # "or a related field" and "third year or later" are alternatives
        # within the required PhD status, not alternatives to that status.
        phd_alternative = (is_or and not shared_phd) or (
            not shared_phd and bool(_AMBIGUOUS_ALT.search(_YEAR_ALTERNATIVE.sub("", quote)))
        )
        if _PHD_ENROLMENT.search(quote) and not phd_alternative and not doctorate:
            conflict = verified and university and not unknown_active_level
            add("current_doctorate_enrolment", quote, conflict=conflict,
                detail="Required current doctoral enrolment conflicts with the documented active degree stage." if conflict else "Current doctoral enrolment is not confirmed.")
        if phd_context and doctorate and _PHD_YEAR_STAGE.search(quote):
            add("current_doctorate_year", quote, detail="Required year of doctoral enrolment is not confirmed.")
        if _SCHOOL_ROLE.search(title) and _SCHOOL_CONDITION.search(quote):
            conflict = verified and (university or doctorate) and not unknown_active_level
            add("current_school_enrolment", quote, conflict=conflict,
                detail="Required school-pupil internship conflicts with the documented active university stage." if conflict else "Current school-pupil status is not confirmed.")
        if not ambiguous_alternative:
            for requirement, requirement_pattern, profile_pattern in _CREDENTIAL_RULES:
                if requirement == "pharmacy_second_state_exam" and not re.search(r"pharmaz|pharmazeut|pharmac", quote + " " + title, re.I):
                    continue
                if requirement_pattern.search(quote) and not _credential_evidence(profile, profile_pattern, allow_certifications=requirement != "law_degree"):
                    add(requirement, quote, detail="A specific required credential is not confirmed in the profile.")
            if _WORK_PERMIT.search(quote) and prefs.get("work_authorized") is not True:
                add("work_authorization", quote, detail="Required work authorization is not confirmed by the profile.")
            cap_match = _TOTAL_EXP_CAP.fullmatch(quote)
            if cap_match:
                amount = cap_match.group("amount").casefold()
                bound_months = 12 * (int(amount) if amount.isdigit() else _NUMBER_WORDS[amount])
                months = _professional_months_lower_bound(profile)
                exclusive = quote.casefold().startswith(("less than", "fewer than"))
                if verified and (months > bound_months or (exclusive and months >= bound_months)):
                    add("maximum_total_professional_experience", quote, conflict=True,
                        detail=f"Documented non-overlapping professional experience is at least {months} months, incompatible with the employer's total-experience cap.")
                elif not verified or not _rows(profile, "experiences", "experience") or any(
                    _month_ordinal(entry.get("start") or entry.get("start_date")) is None
                    or _month_ordinal(entry.get("end") or entry.get("end_date")) is None
                    for entry in _rows(profile, "experiences", "experience")
                ):
                    add("maximum_total_professional_experience", quote,
                        detail="Exact total professional experience is not confirmed against the employer's cap.")
        # Alternatives between study and examination regulations do not make
        # the internship voluntary. Only a genuinely different internship
        # option prevents the mandatory requirement from being marked.
        if (_MANDATORY_INTERNSHIP.search(quote) and (_MANDATORY_INTERNSHIP_PROOF.search(quote) or re.search(r"\bpflichtpraktikant", quote, re.I))
                and prefs.get("mandatory_internship") is not True
                and not re.search(r"\b(?:voluntary|freiwillig\w*|optional|thesis|abschlussarbeit)\b", quote, re.I)
                and not is_or):
            add("mandatory_internship", quote, detail="University-mandated internship status or required proof is not confirmed.")
        if _ANY_EXP_CAP.search(quote) and not _TOTAL_EXP_CAP.fullmatch(quote):
            add("maximum_scoped_professional_experience", quote,
                detail="An experience cap has a specific or ambiguous scope; confirm the relevant experience rather than counting all professional history.")
    # An explicitly labelled mandatory internship is itself a source fact, but
    # mixed internship/thesis/voluntary roles are not treated as mandatory.
    source = _text(job.get("description_cleaned") or job.get("description"))
    if (prefs.get("mandatory_internship") is not True and _MANDATORY_INTERNSHIP.search(title)
            and not re.search(r"\b(?:freiwillig\w*|voluntary|thesis|abschlussarbeit)\b|\(pflicht-\)", title, re.I)
            and _MANDATORY_INTERNSHIP.search(source)
            and not re.search(r"pflichtpraktikum\s*(?:/|oder|or)\s*(?:freiwillig|voluntary)|(?:freiwillig|voluntary)\w*\s+(?:praktikum|internship)\s*(?:/|oder|or)", source, re.I)):
        add("mandatory_internship", title, detail="University-mandated internship status is not confirmed for the explicitly labelled mandatory internship.")
    if _SCHOOL_ROLE.search(title) and "current_school_enrolment" not in result and (university or doctorate):
        add("current_school_enrolment", title, detail="A school-stage placement appears incompatible with the active degree stage; confirm the target school status.")
    if (university or doctorate) and re.search(r"\b(?:dual(?:es|er|e)\s+(?:studium|student)|duale[rn]?\s+student|berufsbegleitende[rn]?(?::r)?\s+(?:student|masterstudent))\b", title, re.I):
        # A second degree is a possible choice, not a credential conflict.
        # Do not silently assume that the applicant wants to restart study.
        add("new_degree_program_intent", title, detail="This is a new degree program, not a regular junior vacancy; confirm that the candidate wants this study path.")
    months = {"januar": 1, "februar": 2, "märz": 3, "april": 4, "mai": 5, "juni": 6, "juli": 7, "august": 8, "september": 9, "oktober": 10, "november": 11, "dezember": 12}
    for quote, verified, is_or, _ in quotes:
        start = re.fullmatch(r"(?:start|studienstart|ausbildungsbeginn)\s*:\s*(" + "|".join(months) + r")\s+(20\d{2})(?:\s*\([^)]*\))?", quote, re.I)
        if verified and not is_or and start:
            now = datetime.now(timezone.utc)
            if (int(start[2]), months[start[1].casefold()]) < (now.year, now.month):
                add("stale_cohort_start", quote, detail="The source explicitly names a cohort start in the past; confirm that this vacancy has an updated intake date.")
    return list(result.values())


def objective_prerequisite_confirmation_messages(
    job: Mapping[str, Any], candidate_profile: Mapping[str, Any] | None,
) -> list[str]:
    """Keep objectively unresolved application prerequisites separate from CV text quality.

    Recompute on the exact candidate snapshot so manual regeneration and the automatic
    workflow have the same clearance rule; explicit screening marks cover inputs whose
    extracted source was narrowed in the downstream handoff. No language fit is evaluated.
    """
    marks = list(assess_objective_prerequisites(job, candidate_profile))
    for key in ("marks", "rule_filter_marks", "objective_credential_marks"):
        value = job.get(key)
        if isinstance(value, list):
            marks.extend(dict(mark) for mark in value if isinstance(mark, Mapping))
    messages: list[str] = []
    for mark in marks:
        if mark.get("code") not in {"objective_credential_review", "objective_credential_conflict"}:
            continue
        detail = mark.get("details")
        quote = str(detail.get("source_quote") or "").strip() if isinstance(detail, Mapping) else ""
        message = str(mark.get("message") or "Confirm objective job prerequisite.").strip()
        if quote:
            message += " Source requirement: " + quote
        if message and message not in messages:
            messages.append(message)
    return messages
