"""Source-exact projections for facts outside candidate core assessment."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from fitcv.contracts import job_language_requirements
from fitcv.fit_factors import _verified_expected_language_level
from fitcv.language_requirements import (
    attested_cefr_range_levels,
    canonical_language_name,
    language_only_requirement_wording,
    qualitative_language_level,
)

RANKING_LANGUAGE_SCOPE = "ranking_only_language"
_CEFR = re.compile(r"(?<!\w)[abc][12](?!\w)", re.I)
_NEGATION = re.compile(
    r"\b(?:not|no|without|kein\w*|nicht|ohne)\b", re.I,
)
_OPTIONAL = re.compile(r"\b(?:preferred|optional|ideally|desirable|advantageous|a plus|nice to have|"
                       r"wünschenswert|idealerweise|von vorteil)\b", re.I)


def exact_description_quotes(
    spans: Any, source: str, *, require_offsets: bool = False,
) -> tuple[str, ...] | None:
    """Do not resolve quotes that are ambiguous, incomplete, or from another field."""
    if not isinstance(spans, (list, tuple)) or not spans or not source:
        return None
    result = []
    for span in spans:
        if not isinstance(span, Mapping) or span.get("source_field") != "description":
            return None
        text = span.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        a, b = span.get("start"), span.get("end")
        if require_offsets or a is not None or b is not None:
            if type(a) is not int or type(b) is not int or not (0 <= a < b <= len(source)) or source[a:b] != text:
                return None
        # The frozen factor's quotes have no offsets. A repeated quote cannot
        # prove which of multiple source requirements the factor represents.
        if source.count(text) != 1:
            return None
        result.append(text)
    return tuple(sorted(set(result)))


# Source spans can be literally correct but clip a negation, certificate,
# adjacent required skill, or an alternative. Inspect the containing clause,
# not the whole job description or an arbitrary window of characters.
_CLAUSE_BOUNDARY = re.compile(r"[.!?;](?:\s+|$)|\n")
_BULLET = re.compile(r"^\s*(?:[-*\u2022\u25aa\u25cf]|\d+[.)])\s*")
_SCOPE_HEADING = re.compile(r"(?:required(?: qualifications| requirements| skills)?|requirements|qualifications|mandatory|anforderungen|qualifikationen|dein profil|ihr profil|your profile|language(?: skills| requirements)?|sprachkenntnisse|sprachkompetenz|sprachanforderungen)\s*:", re.I)
_OPTIONAL_HEADING = re.compile(r"(?:preferred(?: qualifications| requirements| skills)?|optional|desirable|nice to have|w\u00fcnschenswert|idealerweise|von vorteil)\s*:?", re.I)


def _quote_context_matches(quote: str, source: str, language: str, modality: str) -> bool:
    start = source.index(quote)  # unique exact quote checked by caller
    end = start + len(quote)
    before = _CLAUSE_BOUNDARY.split(source[:start])[-1]
    after = "" if quote.rstrip().endswith((".", ";", "!", "?")) else _CLAUSE_BOUNDARY.split(source[end:], maxsplit=1)[0]
    before = _BULLET.sub("", before).strip().strip("*").strip()
    after = after.strip().rstrip(".!?;").strip()
    # A preceding section's modality also covers its subsequent bullets.
    if modality == "required":
        previous_lines = source[:source.rfind("\n", 0, start) + 1].splitlines()
        for previous in reversed(previous_lines):
            previous = previous.strip()
            if not previous or _BULLET.match(previous):
                continue
            if _OPTIONAL_HEADING.fullmatch(previous):
                return False
            break
    if _SCOPE_HEADING.fullmatch(before) or (modality == "preferred" and _OPTIONAL_HEADING.fullmatch(before)):
        before = ""
    # Positive AND-enumeration: a complete language member can be separate
    # from an earlier skill. Do not cross a negation, optional marker, or OR,
    # nor accept a clipped qualification after the language phrase itself.
    if (re.search(r"\b(?:and|und|sowie)\s*$", before, re.I)
            and not _NEGATION.search(before) and not _OPTIONAL.search(before)
            and not re.search(r"\b(?:or|oder)\b", before, re.I)
            and language_only_requirement_wording(quote, language, allow_coordinated=True)):
        before = ""
    # A wrapped qualifier immediately adjoining the quote is still in
    # scope, even when a scraper inserted a newline within the clause.
    if not after and not quote.rstrip().endswith((".", ";", "!", "?")):
        continuation = source[end:].lstrip(" \t\r\n")
        if re.match(r"(?:and|und|or|oder|certificate|zertifikat|proof|nachweis|with|without|minimum|mindestens|not required|nicht erforderlich)\b", continuation, re.I):
            return False
    if not before and not after:
        # In a complete OR group the same full language quote may attest
        # multiple members; its already-frozen factor remains authoritative.
        return not bool(re.match(r"^\s*(?:not required|not necessary|nicht erforderlich)\b", source[end:], re.I))
    expanded = " ".join(part for part in (before, quote, after) if part)
    if _NEGATION.search(expanded) or (modality == "required" and _OPTIONAL.search(expanded)):
        return False
    # Recognize simple affirmative language grammar around a clipped source
    # phrase, but never absorb an unrelated noun, compound, or new level.
    expanded = re.sub(r"\b(?:is|are) required\b", "required", expanded, flags=re.I)
    quoted_level = _verified_expected_language_level({"evidence": [quote]}, language)
    expanded_level = _verified_expected_language_level({"evidence": [expanded]}, language)
    return (language_only_requirement_wording(expanded, language, allow_coordinated=True)
            and quoted_level == expanded_level
            and attested_cefr_range_levels([expanded], language) == attested_cefr_range_levels([quote], language)
            and qualitative_language_level(expanded, language) == qualitative_language_level(quote, language))


def _language_identity(row: Mapping[str, Any], source: str) -> tuple[Any, ...] | None:
    language = canonical_language_name(row.get("language"))
    modality = row.get("requirement_type")
    evidence = row.get("evidence")
    quotes = exact_description_quotes(evidence, source)
    if not language or modality not in ("required", "preferred") or not quotes:
        return None
    if any(_NEGATION.search(quote) or (modality == "required" and _OPTIONAL.search(quote))
           or not _quote_context_matches(quote, source, language, modality) for quote in quotes):
        return None
    expected = _verified_expected_language_level(dict(row), language)
    qualitative = qualitative_language_level(evidence, language)
    # The outcome and typed raw record must agree, not simply share a name.
    if row.get("expected_level") not in (expected, None, ""):
        return None
    if row.get("qualitative_level") not in (qualitative, None, ""):
        return None
    return language.casefold(), modality, expected, qualitative, quotes


def _factor_links(job: Mapping[str, Any], source: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    factors = job.get("fit_factor_results")
    factor = factors.get("language_fit") if isinstance(factors, Mapping) else None
    if not isinstance(factor, Mapping) or factor.get("mode") != "ranking_only" or factor.get("eligibility_decision") != "retain" or factor.get("ranking_enabled") is not True:
        return []
    evaluation = factor.get("evaluation")
    evidence = evaluation.get("evidence") if isinstance(evaluation, Mapping) else None
    groups = evidence.get("requirements") if isinstance(evidence, Mapping) else None
    if not isinstance(groups, list):
        return []
    raw_identities = Counter(
        key for row in job_language_requirements(job)
        if isinstance(row, Mapping) and row.get("extraction_status") == "complete"
        and (key := _language_identity(row, source)) is not None
    )
    links = []
    for index, group in enumerate(groups):
        if not isinstance(group, Mapping) or group.get("truth") not in ("met", "unmet", "unknown"):
            continue
        members = group.get("alternative_members") or [group]
        if not isinstance(members, list) or not all(isinstance(row, Mapping) for row in members):
            continue
        keys = [_language_identity(row, source) for row in members]
        if any(key is None or raw_identities[key] != 1 for key in keys) or len(set(keys)) != len(keys):
            continue
        if any(key[1] != group.get("requirement_type") for key in keys):
            continue
        # This is the already-computed factor truth. An OR group remains one
        # factor, with all members recorded; no individual alternative's gap
        # is promoted to a new candidate requirement or gate.
        detail = {
            "factor_index": index,
            "language": str(group.get("language") or ""),
            "requirement_type": group["requirement_type"],
            "truth": group["truth"],
            "members": [
                {"language": row["language"], "expected_level": key[2],
                 "qualitative_level": key[3], "source_quotes": list(key[4])}
                for key, row in zip(keys, members, strict=True)
            ],
        }
        links.extend((key, detail) for key in keys)
    # The same exact witness cannot stand for two distinct factor groups.
    counts = Counter(key for key, _ in links)
    return [(key, detail) for key, detail in links if counts[key] == 1]


def _qualifiers_match(qualifiers: Mapping[str, Any], key: tuple[Any, ...], wording: str) -> bool:
    language, modality, expected, qualitative, _ = key
    if set(qualifiers) - {"language", "expected_level", "level", "qualitative_level", "requirement_type"}:
        return False
    if qualifiers.get("language") and canonical_language_name(qualifiers["language"]).casefold() != language:
        return False
    if qualifiers.get("requirement_type") and qualifiers["requirement_type"] != modality:
        return False
    levels = set(re.findall(_CEFR, wording.casefold()))
    level = qualifiers.get("expected_level") or qualifiers.get("level")
    if level:
        level = str(level).casefold()
        if level != expected:
            return False
        if level not in {"unspecified", "native"}:
            levels.add(level)
    expected_levels = {expected} if expected not in {"unspecified", "native"} else set()
    if levels != expected_levels:
        # Preserve the frozen factor's minimum only for the same directly
        # attested CEFR range. A different or disconnected range is not an alias.
        source_range = attested_cefr_range_levels(key[4], language)
        wording_range = attested_cefr_range_levels(wording, language)
        if not (source_range and source_range == wording_range and source_range[0] == expected
                and levels == set(source_range)):
            return False
    value = qualifiers.get("qualitative_level") or qualitative_language_level(wording, language)
    return value == qualitative


def project_ranking_language_scope(job: Mapping[str, Any], states: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Delegate exact language-only occurrences to frozen ranking truth.

    Keep original occurrence IDs and a neutral core state. Mixed/compound
    clauses and ambiguous links keep their original core assessment.
    """
    source = job.get("description_cleaned") or job.get("description")
    if not isinstance(source, str):
        return list(states)
    links = _factor_links(job, source)
    if not links:
        return list(states)
    flat_counts = Counter(
        (canonical_language_name(row.get("language")).casefold(), row.get("requirement_type"))
        for row in job_language_requirements(job) if isinstance(row, Mapping)
    )
    clauses = defaultdict(list)
    for row in job.get("mandatory_clauses") or []:
        if isinstance(row, Mapping):
            clauses[str(row.get("occurrence_id") or "")].append(row)
    result = []
    for state in states:
        category = state.get("category")
        wording = str(state.get("source_wording") or "")
        qualifiers = state.get("qualifiers") or {}
        if (category not in {"required", "preferred"} or state.get("compound_child")
                or state.get("compound_operator") or "satisfying_child_ids" in state
                or state.get("failure_derived") or not isinstance(qualifiers, Mapping)):
            result.append(state)
            continue
        modality = "required" if category == "required" else "preferred"
        if state.get("source_requirement_id") == "language":
            # The flat legacy occurrence has no source span. Bind only one
            # language/modality to a unique raw typed row and frozen factor.
            candidates = [(key, detail) for key, detail in links
                          if key[0] == canonical_language_name(wording).casefold()
                          and key[1] == modality and not qualifiers and flat_counts[key[:2]] == 1]
        else:
            rows = clauses.get(str(state.get("occurrence_id") or ""), [])
            candidates = []
            if len(rows) == 1:
                clause = rows[0]
                quotes = exact_description_quotes(clause.get("source_spans"), source, require_offsets=True)
                if (clause.get("source_grounding") == "verified"
                    and clause.get("required") is (category == "required")
                    and clause.get("clause_type") in {"language", "language_requirement", "qualification", "mandatory"}
                    and not clause.get("compound_operator") and not clause.get("child_occurrence_ids")
                    and not clause.get("compound_child") and quotes):
                    candidates = [
                        (key, detail) for key, detail in links
                        if key[1] == modality and key[4] == quotes
                        and language_only_requirement_wording(wording, key[0])
                        and all(language_only_requirement_wording(quote, key[0]) for quote in quotes)
                        and _qualifiers_match(qualifiers, key, wording)
                    ]
        if len(candidates) != 1:
            result.append(state)
            continue
        _, detail = candidates[0]
        result.append({
            **state,
            "category": RANKING_LANGUAGE_SCOPE,
            "source_category": category,
            "state": "U",  # No candidate-core S/E is inferred from ranking truth.
            "evidence_ids": [], "evidence_findings": [],
            "contradiction": False, "qualifier_failure": False, "provenance": 0,
            "unmet_qualifiers": [], "unmet_parts": [],
            "assessment_complete": True, "retry_eligible": False,
            "retry_reason": None, "unknown_classification": None,
            "ranking_language_factor": detail,
        })
    return result


def ranking_language_scope_summary(states: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[int, dict[str, Any]] = {}
    for state in states:
        detail = state.get("ranking_language_factor")
        if state.get("category") != RANKING_LANGUAGE_SCOPE or not isinstance(detail, Mapping):
            continue
        group = groups.setdefault(detail["factor_index"], {**detail, "occurrences": []})
        group["occurrences"].append({key: state.get(key) for key in (
            "occurrence_id", "source_requirement_id", "source_wording", "source_category"
        )})
    return [groups[index] for index in sorted(groups)]
