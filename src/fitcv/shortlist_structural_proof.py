"""Conservative deterministic routing of source-attested standalone clauses."""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from fitcv.evidence import _assess_requirement_support, _parse_requirement_qualifiers
from fitcv.rule_filter import canonicalize_skill

_SKILL_PREFIX = re.compile(r"^(?:sicherer umgang mit|sicher in|sicher im umgang(?: mit)?|gute kenntnisse in|proficiency in|confident use of|very proficient use of)\s+", re.I)
_OFFICE = re.compile(
    r"(?:sehr gute |gute |standard |common )?(?:(?:ms|microsoft) office|microsoft 365)"
    r"(?: (?:programs|applications|kenntnisse))?(?:,? (?:especially|including|insbesondere) | \()?"
    r"(?:(?:excel|power ?point|word)(?:(?:, ?| and | und |, and )(?:excel|power ?point|word))*)?\)?", re.I,
)
_OFFICE_COMPONENTS = ("Microsoft Excel", "Microsoft PowerPoint", "Microsoft Word")


def _wording(value: Any) -> str:
    return " ".join(str(value or "").split()).rstrip(".!?").casefold()


def _office_identity(text):
    text = _SKILL_PREFIX.sub("", text)
    if not _OFFICE.fullmatch(text):
        return None
    components = tuple(s for s in ("excel", "powerpoint", "word") if s in text.replace("power point", "powerpoint"))
    suite = "microsoft 365" if "microsoft 365" in text else "office"
    return suite, components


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
        line_start = source.rfind("\n", 0, start) + 1
        line_end = source.find("\n", end)
        prefix = source[line_start:start].strip()
        suffix = source[end:line_end if line_end != -1 else len(source)].strip()
        # Only a neutral bullet/affirmative sentence start; trailing text
        # is permissible after an actual sentence terminator, not comma/AND.
        prefix = prefix.lstrip("-*\u2022\u25aa\u25cf").strip().casefold()
        # A non-negated enumeration can independently attest an explicit
        # suite component, but never a complete proficiency claim.
        office_quote = _office_identity(re.sub(r"^(?:du bist|you are) ", "", _wording(quote_text)))
        list_member = bool(office_quote and re.search(r"(?:,\s*sowie|,\s*as well as)$", prefix)
                           and not re.search(r"\b(?:not|no|without|optional|preferred|kein\w*|nicht|ohne|idealerweise|w\u00fcnschenswert)\b", prefix))
        if prefix not in {"", "du bist", "you are"} and not list_member:
            continue
        quote_ends_sentence = str(span["text"]).rstrip().endswith((".", "!"))
        if str(span["text"]).rstrip().endswith("?") or re.match(
            r"^\.?\s*(?:not required|not necessary|nicht erforderlich|optional|preferred|von vorteil)\b", suffix, re.I
        ):
            continue
        if suffix not in {"", ".", ";"} and not quote_ends_sentence and not suffix.startswith(". ") and not (list_member and suffix.startswith(";")):
            continue
        # Avoid optional/negated sections even if a model labels a bullet required.
        previous = ""
        for prior in reversed(source[:line_start].splitlines()):
            prior = prior.strip()
            if not prior or prior.startswith(("-", "*", "\u2022", "\u25aa", "\u25cf")):
                continue
            previous = prior.rstrip(":").casefold()
            break
        if previous in {"preferred", "optional", "nice to have", "preferred qualifications", "w\u00fcnschenswert", "von vorteil", "idealerweise", "not required"}:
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
        if identity(value) == identity(quote) or (office_quote is not None and _office_identity(_SKILL_PREFIX.sub("", value)) == office_quote):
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
        for clause, wording in standalone_clause_quotes(job):
            oid = clause["occurrence_id"]
            if oid in skip_ids or (allowed_ids is not None and oid not in allowed_ids):
                continue
            if clause.get("clause_type") not in {"required_skill", "technical", "qualification", "mandatory"}:
                continue
            residual = _SKILL_PREFIX.sub("", wording)
            qualified = residual != wording or bool(clause.get("qualifiers"))
            skill = canonicalize_skill(residual, self.config)
            office = _office_identity(residual)
            if office is not None:
                named = [s for s in _OFFICE_COMPONENTS if s.split()[-1].casefold() in office[1]]
                skills = [canonicalize_skill(s, self.config) for s in (named or _OFFICE_COMPONENTS)]
                qualified = True  # A component does not prove the suite.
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


def _condition_qualifiers_match(clause, wording):
    qualifiers = clause.get("qualifiers") or {}
    if not qualifiers:
        return True
    duration = re.fullmatch(r"(?:praktikumsdauer von |internship duration of )(\d+) (?:monaten|months)", wording)
    return bool(duration and qualifiers == {"duration": {"months": int(duration[1]), "comparator": "eq"}})


def project_job_conditions(job, states):
    conditions = {c["occurrence_id"]: wording for c, wording in standalone_clause_quotes(job)
                  if c.get("clause_type") == "employment_constraint" and _condition_qualifiers_match(c, wording)
                  and _JOB_CONDITION.fullmatch(wording)}
    return [
        {**row, "category": "job_condition", "source_category": row["category"],
         "candidate_availability": "unknown", "assessment_complete": True,
         "retry_eligible": False, "retry_reason": None, "unknown_classification": None}
        if row.get("category") == "required" and row.get("state") == "U"
        and not row.get("compound_child") and not row.get("compound_operator")
        and not row.get("failure_derived") and not row.get("contradiction") and not row.get("qualifier_failure")
        and row.get("occurrence_id") in conditions else row for row in states
    ]
