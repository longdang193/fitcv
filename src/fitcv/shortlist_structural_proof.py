"""Conservative deterministic routing of source-attested standalone clauses."""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from fitcv.evidence import _assess_requirement_support, _parse_requirement_qualifiers, source_attested_skill_value_matches
from fitcv.requirement_source_blocks import complete_group_scope, exact_clause_quote, source_attested_skill_mode, project_required_skill_entities
from fitcv.rule_filter import canonicalize_skill
from fitcv.source_clause_context import source_clause_context, strip_source_bullet

_SKILL_PREFIX = re.compile(r"^(?:sicherer umgang mit|sicher in|sicher im umgang(?: mit)?|gute kenntnisse in|proficiency in|confident use of|very proficient use of)\s+", re.I)
_OFFICE = re.compile(
    r"(?:sehr gute |gute |standard |common )?(?:(?:ms|microsoft) office|microsoft 365)"
    r"(?: (?:programs|applications|kenntnisse))?(?:,? (?:especially|including|insbesondere) | \()?"
    r"(?:(?:excel|power ?point|word)(?:(?:, ?| and | und |, and )(?:excel|power ?point|word))*)?\)?", re.I,
)
_OFFICE_COMPONENTS = ("Microsoft Excel", "Microsoft PowerPoint", "Microsoft Word")

# Source hints nominate an atomic concept, never prove the whole clause.
# A preference, example, negation, or independent conjunction requires
# faithful decomposition before a single anchor can be used as evidence.
_UNSAFE_SKILL_SCOPE = re.compile(
    r"\b(?:and|or|und|oder|not|no|without|nicht|kein\w*|ohne|optional|preferred|"
    r"ideally|idealerweise|wünschenswert|von vorteil|interest|interesse|"
    r"for example|zum beispiel|such as|nice[ -]to[ -]have)\b|\bz\.\s*b\.",
    re.I,
)


_SKILL_ASSERTION_CUE = re.compile(
    r"\b(?:experience|knowledge|familiarity|proficiency|skills?|competence|"
    r"erfahrung\w*|kenntnisse?|umgang|beherrsch\w*|praxis)\b",
    re.I,
)
_DIRECT_SKILL_PREPOSITION = re.compile(r"\b(?:with|in|of|using|mit|von)(?:\s+(?:the|der|dem|den))?\s*$", re.I)


def _literal_skill_anchor(clause, wording):
    if clause.get("scope_kind") not in {None, "candidate"} or clause.get("clause_type") != "required_skill":
        return None
    anchor = _wording(clause.get("skill_text"))
    if not anchor:
        return None
    matches = list(re.finditer(r"(?<![\w+#])" + re.escape(anchor) + r"(?![\w+#])", wording))
    if len(matches) != 1:
        return None
    match = matches[0]
    residual = wording[:match.start()] + " " + wording[match.end():]
    if _UNSAFE_SKILL_SCOPE.search(residual):
        return None
    # In a longer sentence, a literal mention alone is not a technical
    # requirement (e.g. "we sell Python courses"). Require a skill assertion
    # linked directly to the anchor, and leave the larger scope unverified.
    if wording != anchor and not (
        _SKILL_ASSERTION_CUE.search(residual)
        and (_DIRECT_SKILL_PREPOSITION.search(wording[:match.start()])
             or _SKILL_ASSERTION_CUE.fullmatch(wording[match.end():].strip()))
    ):
        return None
    return anchor


def _wording(value: Any) -> str:
    return " ".join(str(value or "").split()).rstrip(".!?").casefold()


def _office_identity(text):
    text = _SKILL_PREFIX.sub("", text)
    if not _OFFICE.fullmatch(text):
        return None
    components = tuple(s for s in ("excel", "powerpoint", "word") if s in text.replace("power point", "powerpoint"))
    suite = "microsoft 365" if "microsoft 365" in text else "office"
    return suite, components


def _job_label_identity(text: str):
    """Match only common employer labels and their unambiguous paraphrases."""
    text = _wording(text)
    duration = re.fullmatch(
        r"(?:dauer:\s*|umfang:\s*|duration:\s*|praktikumsdauer(?: von)? |internship duration(?: of| is)? )"
        r"(\d+) (?:monate[n]?|months?)", text,
    )
    if duration:
        return "duration", int(duration[1])
    start = re.fullmatch(
        r"(?:start(?:datum| date)?(?::\s*| )|internship starts? |arbeitsbeginn(?::\s*| ))"
        r"((?:fr\u00fchestens (?:ab |am )?|no earlier than |ab )?\d{1,2}\.\d{1,2}\.\d{4}|ab sofort|immediately)", text,
    )
    if start:
        value = re.sub(r"^fr\u00fchestens (?:ab |am )?", "no earlier than ", start[1])
        return "start", value
    mode = re.fullmatch(r"(?:(?:arbeitszeit|working time):\s*)?(vollzeit|teilzeit|full-time|part-time)(?: working hours)?", text)
    if mode:
        return "hours", {"vollzeit": "full-time", "teilzeit": "part-time"}.get(mode[1], mode[1])
    return None


def standalone_clause_quotes(job: Mapping[str, Any]):
    """Only complete typed leaves with an independently exact source line.

    This is deliberately not a parser for arbitrary compound requirements.
    """
    source = job.get("description_cleaned") or job.get("description")
    if not isinstance(source, str):
        return
    clauses = [c for c in job.get("mandatory_clauses") or [] if isinstance(c, Mapping)]
    children = {x for c in clauses for x in c.get("child_occurrence_ids") or []}
    for c in clauses:
        oid = c.get("occurrence_id")
        if (not oid or oid in children or c.get("compound_child") or c.get("compound_operator")
                or c.get("child_occurrence_ids") or c.get("source_grounding") != "verified"
                or c.get("required") is not True
                or (c.get("qualifiers") is not None and not isinstance(c["qualifiers"], Mapping))):
            continue
        spans = c.get("source_spans") or []
        if len(spans) != 1 or not isinstance(spans[0], Mapping):
            continue
        span = spans[0]
        start, end, quote_text = span.get("start"), span.get("end"), span.get("text")
        # Unlike a language factor's unlocated quotation, a verified exact
        # offset independently identifies repeated source text.
        if (span.get("source_field") != "description" or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= len(source) or source[start:end] != quote_text):
            continue
        context = source_clause_context(source, start, end)
        suffix = context.suffix.strip()
        # Only a neutral bullet/affirmative sentence start; trailing text
        # is permissible after an actual sentence terminator, not comma/AND.
        prefix = strip_source_bullet(context.prefix).casefold()
        # A non-negated enumeration can independently attest an explicit
        # suite component, but never a complete proficiency claim.
        office_quote = _office_identity(re.sub(r"^(?:du bist|you are) ", "", _wording(quote_text)))
        list_member = bool(office_quote and re.search(r"(?:,\s*sowie|,\s*as well as)$", prefix)
                           and not re.search(r"\b(?:not|no|without|optional|preferred|kein\w*|nicht|ohne|idealerweise|w\u00fcnschenswert)\b", prefix))
        if (prefix not in {"", "du bist", "you are"} and not list_member
                and not (span.get("source_block_id") and complete_group_scope(source, start, end))):
            continue
        quote_ends_sentence = str(span["text"]).rstrip().endswith((".", "!"))
        if str(span["text"]).rstrip().endswith("?") or re.match(
            r"^\.?\s*(?:not required|not necessary|nicht erforderlich|optional|preferred|von vorteil)\b", suffix, re.I
        ):
            continue
        if suffix not in {"", ".", ";"} and not quote_ends_sentence and not suffix.startswith(". ") and not (list_member and suffix.startswith(";")):
            continue
        if context.unsafe_wrapped_scope(required=True, terminated=quote_ends_sentence or suffix.endswith((".", "!", "?"))):
            continue
        value = _wording(c.get("value") or c.get("text") or c.get("raw_text"))
        quote = _wording(quote_text)
        # Explicit equivalent wording, limited to the exact known
        # proficiency and employer-label forms; not semantic similarity.
        def identity(text):
            text = re.sub(r"^(?:du bist|you are) ", "", text)
            text = text.replace("start: ", "start ")
            text = re.sub(r"^vertrag: für (\d+) monate$", r"praktikumsdauer von \1 monaten", text)
            return _SKILL_PREFIX.sub("proficiency: ", text)
        if (identity(value) == identity(quote)
                or (office_quote is not None and _office_identity(_SKILL_PREFIX.sub("", value)) == office_quote)
                or _literal_skill_anchor(c, quote) is not None
                or (c.get("scope_kind") == "candidate" and office_quote is not None)
                or (c.get("clause_type") == "employment_constraint"
                    and _ATTESTED_JOB_LABEL.fullmatch(quote)
                    and _job_label_identity(quote) is not None
                    and _job_label_identity(value) == _job_label_identity(quote))
                or (c.get("scope_kind") == "job_condition" and _ATTESTED_JOB_LABEL.fullmatch(quote))):
            yield c, re.sub(r"^(?:du bist|you are) ", "", quote).replace("start: ", "start ") if not quote.startswith("vertrag: ") else value


class StructuralSkillProof:
    """Run-local canonical evidence index; no retrieval or additional API calls."""

    def __init__(self, items, config):
        self.config = config
        self.index = defaultdict(list)
        for item in items:
            if not isinstance(item, dict) or not item.get("evidence_id") or not item.get("content_hash") or not item.get("source_refs"):
                continue
            for skill in {canonicalize_skill(str(s), config) for s in item.get("skills") or []}:
                if skill:
                    base = {"canonical_skill": skill, "requirement": skill, "qualifiers": {}}
                    if _assess_requirement_support(item, base, config)["qualified_support"]:
                        self.index[skill].append(item)

    def candidates(self, job, *, skip_ids=(), allowed_ids=None):
        skip_ids = set(skip_ids)
        if not self.index:
            return
        projected = defaultdict(set)
        source_attested = source_attested_skill_mode(job)
        if source_attested:
            for entity in project_required_skill_entities(job):
                if entity.get("proof_role") == "source_projection":
                    projected[entity["source_requirement_id"]].add(str(entity.get("raw_text") or ""))
        for clause, wording in standalone_clause_quotes(job):
            oid = clause["occurrence_id"]
            if oid in skip_ids or (allowed_ids is not None and oid not in allowed_ids):
                continue
            if (clause.get("clause_type") not in {"required_skill", "technical", "qualification", "mandatory"}
                    or clause.get("scope_kind") in {"job_condition", "application_instruction"}):
                continue
            if source_attested:
                source = str(job.get("description_cleaned") or job.get("description") or "")
                quote = exact_clause_quote(clause, source)
                if quote is None or not source_attested_skill_value_matches(job, clause, quote, self.config):
                    continue
            residual = _SKILL_PREFIX.sub("", wording)
            qualified = residual != wording or bool(clause.get("qualifiers"))
            skill = canonicalize_skill(residual, self.config)
            office = _office_identity(residual)
            hint = clause.get("skill_text")
            if not hint and len(projected[oid]) == 1:
                # A uniquely linked literal projection may nominate an anchor,
                # but the complete source wording still controls proof.
                hint = next(iter(projected[oid]))
            anchor = _literal_skill_anchor({**clause, "skill_text": hint}, wording)
            if office is not None:
                # The complete verified suite clause itself attests the
                # requested suite; individual components are only partial.
                named = [s for s in _OFFICE_COMPONENTS if s.split()[-1].casefold() in office[1]]
                skills = [canonicalize_skill(s, self.config) for s in (named or _OFFICE_COMPONENTS)]
                qualified = True
            elif hint:
                # Fail safely on malformed provider hints instead of silently
                # treating a normalized or translated claim as full support.
                if anchor is None:
                    continue
                canonical_anchor = canonicalize_skill(anchor, self.config)
                if canonical_anchor not in self.index:
                    continue
                skills = [canonical_anchor]
                qualified = wording != anchor or bool(clause.get("qualifiers"))
            elif skill in self.index and residual and not re.search(r"\b(?:and|or|und|oder|not|no|nicht|kein\w*)\b", residual):
                skills = [skill]
            else:
                continue
            for canonical in skills:
                for item in self.index.get(canonical, ()):
                    descriptor = {"canonical_skill": canonical, "requirement": wording,
                                  "qualifiers": {**_parse_requirement_qualifiers(wording), **(clause.get("qualifiers") or {})}}
                    assessment = _assess_requirement_support(item, descriptor, self.config)
                    if assessment["qualifier_status"] == "contradicted":
                        continue
                    if qualified:
                        # Preserve the wording and qualifiers; presence alone
                        # cannot prove a proficiency level or suite coverage.
                        assessment.update(qualified_support=False, qualifier_status="unverified")
                    if assessment["canonical_match"]:
                        yield {**item, "requirement_assessments": {oid: assessment}}


_JOB_CONDITION = re.compile(
    r"(?:praktikumsdauer von \d+(?:[-\u2013]\d+)? monaten|internship duration of \d+ months|"
    r"befristung bis \d{1,2}\.\d{1,2}\.\d{4}|"
    r"start (?:mitte |anfang |ende )?(?:januar|februar|märz|april|mai|juni|juli|august|september|oktober|november|dezember) \d{4})"
)


_ATTESTED_JOB_LABEL = re.compile(
    r"(?:arbeitsort:\s*(?:vor ort|remote|hybrid)|work location:\s*(?:on-site|onsite|remote|hybrid)|"
    r"(?:start(?:datum)?|arbeitsbeginn|start date)(?::\s*|\s+)"
    r"(?:ab sofort|immediately|as soon as possible|(?:frühestens )?(?:ab )?"
    r"(?:\d{1,2}\.\d{1,2}\.\d{4}|(?:januar|februar|märz|april|mai|juni|juli|august|"
    r"september|oktober|november|dezember) \d{4}))|"
    r"(?:umfang|dauer|duration):\s*\d+(?:(?:\s*[-–]\s*| oder | or )\d+)? (?:monate|months)|"
    r"(?:arbeitszeit|working time):\s*(?:vollzeit|teilzeit|full-time|part-time|\d+(?:-\d+)? (?:stunden|hours)/(?:woche|week)))",
    re.I,
)

def _condition_qualifiers_match(clause, wording):
    qualifiers = clause.get("qualifiers") or {}
    if not qualifiers:
        return True
    duration = re.fullmatch(r"(?:praktikumsdauer von |internship duration of |(?:umfang|dauer|duration):\s*)(\d+) (?:monaten|monate|months)", wording)
    return bool(duration and qualifiers == {"duration": {"months": int(duration[1]), "comparator": "eq"}})


def project_job_conditions(job, states):
    conditions = {c["occurrence_id"]: wording for c, wording in standalone_clause_quotes(job)
                  if c.get("clause_type") == "employment_constraint" and _condition_qualifiers_match(c, wording)
                  and (_JOB_CONDITION.fullmatch(wording) or (
                      _ATTESTED_JOB_LABEL.fullmatch(wording)
                      and (c.get("scope_kind") == "job_condition"
                           or (_job_label_identity(wording) is not None
                               and _job_label_identity(c.get("value")) == _job_label_identity(wording)))
                  ))}
    return [
        {**row, "category": "job_condition", "source_category": row["category"],
         "candidate_availability": "unknown", "assessment_complete": True,
         "retry_eligible": False, "retry_reason": None, "unknown_classification": None}
        if row.get("category") == "required" and row.get("state") == "U"
        and not row.get("compound_child") and not row.get("compound_operator")
        and not row.get("failure_derived") and not row.get("contradiction") and not row.get("qualifier_failure")
        and row.get("occurrence_id") in conditions else row for row in states
    ]
