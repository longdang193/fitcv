"""Conservative positive application proof from the frozen source and profile.

The model's note is a locator, not evidence. Only a complete, uniquely located
source clause and a narrow, independently verified candidate predicate may
resolve it. We never infer missing credentials, professional experience,
availability or authorization; those remain on the existing review path.
"""
from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from typing import Any

from fitcv.fit_factors import _language_truth, _verified_expected_language_level, build_candidate_fit_context
from fitcv.language_requirements import canonical_language_name, language_mentioned, language_only_requirement_wording, multiple_languages_mentioned
from fitcv.source_clause_context import source_clause_context, strip_source_bullet
from fitcv.requirement_source_blocks import (
    complete_group_scope,
    noncandidate_source_spans,
    source_blocks,
)


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _words(value: str) -> set[str]:
    return set(re.findall(r"[\w+#]+", value.casefold()))


def _objects(value: Any) -> list[Mapping[str, Any]]:
    return [x for x in value if isinstance(x, Mapping)] if isinstance(value, (list, tuple)) else []


_CITATION = re.compile(r"\bSource requirement:\s*(.+)$", re.I)
_QUOTE_PREFIX = re.compile(r"^followed by the exact verbatim posting quote:\s*", re.I)
# The note may suggest an unrelated unknown in addition to its cited source.
# Limit automatic resolution to explanations using the source/fact vocabulary,
# plus generic review prose. Any extra subject stays on the review path.
# Supplement the existing routine advisory vocabulary only for independently
# verified education, language, or practical skill predicates.
_PROOF_NOTE_WORDS = frozenset("""
compares comparative comparable considers comparability degree degree-status
currently current ongoing enrolled named enrollment enrolment
study student field program programme masters master bachelors bachelor m sc
eligibility criterion criteria states shows lists specific mandatory qualification
marks unverified still determine unresolved context whether least which
threshold level renderer rendered fluent intermediate display label honest
describes documented demonstrates initial practical using project projects work
generation evaluation based development proficiency language experience
treated establishing met meets meet but records posting defect remains required supports at
""".split())
# No other candidate-specific external condition can be inferred from this proof.
_EXTERNAL = re.compile(
    r"\b(?:work[- ]authorization|work permit|right to work|visa|citizenship|"
    r"availability|available|duration|contract period|start date|hours|semester|"
    r"transcript|certificate|documentation|cover letter|driving licen[cs]e|"
    r"salary|relocation|willingness|full[- ]time|part[- ]time)\b", re.I,
)

_ACTIVE = {"present", "ongoing", "current", "in progress", "laufend", "bis heute"}
_DEGREE = re.compile(r"(?:master|bachelor)(?:['’]s)?(?: degree| of [\w &-]+)?|[mb]\.?\s*(?:sc|a|eng)\.?", re.I)
_UNIVERSITY = re.compile(r"\b(?:university|universit\u00e4t|hochschule)\b", re.I)
_ENROLLMENT = re.compile(
    r"(?:du bist in (?P<de>.+) eingeschrieben|"
    r"(?:you are )?(?:currently )?enrolled in (?P<en>.+?)(?: degree (?:program(?:me)?s?|course))?)"
    r"[.!]?", re.I,
)
_FIELD_ALT = re.compile(r"\s+(?:or|oder)\s+|,\s*", re.I)
_COMPARABLE_FIELD = re.compile(r"(?:einem vergleichbaren studiengang|a comparable (?:field(?: of study)?|degree (?:program(?:me)?)?)|a related field(?: of study)?)", re.I)
_FIELD_WORDS = re.compile(r"[^\W\d_]+(?:[ -][^\W\d_]+){0,5}", re.UNICODE)
_FIELD_QUALIFIER = re.compile(
    r"\b(?:and|und|with|mit|without|ohne|not|no|kein\w*|nicht|through|until|bis|"
    r"semester|year|years|duration|remaining|certificate|nachweis|experience|erfahrung|"
    r"advanced|fortgeschritten\w*|minimum|mindestens|preferred|optional)\b", re.I,
)
_INITIAL = re.compile(r"(?:initial|first) (?:practical )?experience (?:with|using|in) (.+?)[.!]?", re.I)
_AND = re.compile(r"\s+(?:and|und)\s+", re.I)
_SKILL_WORDS = re.compile(r"[\w+#.-]+(?:[ /-][\w+#.-]+){0,5}", re.UNICODE)
_SKILL_QUALIFIER = re.compile(
    r"\b(?:or|oder|professional|commercial|production|advanced|expert|"
    r"working|years?|months?|certified|certificate|knowledge|interest|"
    r"for|with|without|not|no|nicht|kein\w*|preferred|optional)\b", re.I,
)

def citation_parts(note: str) -> tuple[str, str] | None:
    match = _CITATION.search(_text(note))
    if not match:
        return None
    body = match.string[:match.start()].strip()
    if not body or _CITATION.search(body):
        return None
    quote = _QUOTE_PREFIX.sub("", match[1]).strip().strip("\"'“”„‚‘’ ")
    return (body, quote) if quote else None


class CandidateApplicationProof:
    """Lazy profile proof shared by all clearance notes for one job."""

    def __init__(self, job: Mapping[str, Any], profile: Mapping[str, Any],
                 raw_sources: Sequence[str], clauses: Sequence[Mapping[str, Any]],
                 note_vocabulary: frozenset[str]):
        self.job = job
        self.profile = profile
        self.sources = list(raw_sources)
        self.clauses = clauses
        self.note_words = note_vocabulary | _PROOF_NOTE_WORDS
        self.uploaded = {
            str(row.get("id")) for row in _objects(profile.get("source_documents"))
            if row.get("origin") == "uploaded" and row.get("id")
        }
        self._projected = None

    def _refs(self, row: Mapping[str, Any]) -> bool:
        return any(ref.get("document_id") in self.uploaded for ref in _objects(row.get("source_refs")))

    def _source(self, quote: str) -> tuple[str, int, int] | None:
        # Exact words, permitting raw/clean whitespace differences only.
        pattern = re.compile(r"\s+".join(re.escape(word) for word in quote.split()))
        found = []
        # The cleaned description restores source line breaks from HTML. A
        # verbatim flattened copy is not independent contradictory evidence.
        compact = set()
        for source in self.sources:
            identity = re.sub(r"\s+", "", html.unescape(source))
            if identity in compact:
                continue
            compact.add(identity)
            matches = list(pattern.finditer(source))
            if len(matches) != 1:
                return None
            start, end = matches[0].span()
            context = source_clause_context(source, start, end)
            # A soft wrap may carry a qualifier or modality not included in
            # the typed quote. If the line has no sentence terminator, accept
            # only clearly separate requirements (or a real list/heading).
            # This defaults unknown next-line syntax to review, rather than
            # maintaining an ever-growing continuation blacklist.
            next_line = context.next_line
            next_content = strip_source_bullet(next_line)
            starts_continuation = bool(re.match(
                r"^(?:plus|combined with|spoken and|written and|only if|verified by|"
                r"would|and|or|but|auch|bleiben|und|oder|aber|sein)\b", next_content, re.I,
            ))
            independent_next = not starts_continuation and (
                not next_line or next_content != next_line
                or bool(re.match(
                    r"^(?:basic knowledge|strong interest|additional skills|"
                    r"you (?:are|have|bring)|du (?:bist|hast|bringst))\b", next_line, re.I,
                ))
                or bool(re.fullmatch(
                    r"(?:requirements|qualifications|benefits|your profile|education|"
                    r"experience|what we offer|responsibilities|anforderungen|qualifikationen):",
                    next_line, re.I,
                ))
            )
            if (starts_continuation
                    or (not independent_next and not source[start:end].rstrip().endswith((".", "!")))
                    or (next_line and next_line[0].islower() and not independent_next)
                    or not complete_group_scope(source, start, end)
                    or noncandidate_source_spans(source, source_blocks(source))(start, end)):
                return None
            found.append((source, start, end))
        return found[0] if found else None

    def _root(self, quote: str, kind: str) -> Mapping[str, Any] | None:
        # Require a full source-backed typed root, not a model's paraphrased
        # value, nor a child clipped out of a larger qualification.
        roots = [
            row for row in self.clauses
            if row.get("clause_type") == kind and row.get("required") is True
            and row.get("source_grounding") == "verified" and not row.get("compound_child")
            and row.get("scope_kind") in (None, "candidate") and not row.get("qualifiers")
            and any(span.get("source_field") == "description" and _text(span.get("text")) == quote
                    for span in _objects(row.get("source_spans")))
        ]
        if len(roots) != 1:
            return None
        row = roots[0]
        spans = _objects(row.get("source_spans"))
        if len(spans) != 1:
            return None
        span = spans[0]
        start, end = span.get("start"), span.get("end")
        if type(start) is not int or type(end) is not int or not any(
            0 <= start < end <= len(source) and _text(source[start:end]) == quote
            for source in self.sources
        ):
            return None
        return row

    def _education(self, quote: str) -> tuple[dict[str, Any], str] | None:
        root = self._root(quote, "education")
        matches = _ENROLLMENT.fullmatch(quote)
        if root is None or not matches or root.get("compound_operator") not in (None, "OR"):
            return None
        body = matches.group("de") or matches.group("en")
        fields = _FIELD_ALT.split(body)
        if len(fields) > 8 or any(
            not (_COMPARABLE_FIELD.fullmatch(field) or _FIELD_WORDS.fullmatch(field))
            or _FIELD_QUALIFIER.search(field) for field in fields
        ):
            return None
        # Every independent alternative is a bounded field name. A composite
        # candidate degree title may explicitly contain either named field.
        choices = {field.casefold() for field in fields if not _COMPARABLE_FIELD.fullmatch(field)}
        for record in _objects(self.profile.get("education")):
            degree, field = _text(record.get("degree")), _text(record.get("field"))
            if (str(record.get("end") or record.get("end_date") or "").casefold() not in _ACTIVE
                    or not record.get("start") or not record.get("id") or not self._refs(record)
                    or not _DEGREE.fullmatch(degree)
                    or not _UNIVERSITY.search(str(record.get("institution") or ""))):
                continue
            components = set(re.split(r"\s+(?:and|und)\s+|&", field.casefold()))
            matched = choices.intersection({field.casefold(), *(part.strip() for part in components)})
            if matched:
                return ({
                    "kind": "current_enrollment_named_field", "truth": "met",
                    "occurrence_id": str(root.get("occurrence_id") or ""),
                    "candidate_evidence_ids": [str(record["id"])],
                    "matched_fields": sorted(matched),
                }, f"{degree} {field}")
        return None

    @staticmethod
    def _applied_action(text: str) -> bool:
        return bool(
            re.match(
                r"^(?:(?:I|we)\s+)?(?:built|implemented|developed|created|used|"
                r"delivered|deployed|integrated|analyzed|analysed|validated|tested|"
                r"automated|evaluated|maintained|optimized|optimised)\b", text.strip(), re.I,
            )
            and not CandidateApplicationProof._hypothetical(text)
        )

    @staticmethod
    def _hypothetical(text: str) -> bool:
        return bool(re.search(
            r"\b(?:no|not|without|lack\w*|future|hypothetical|could|would|may|might|should|will|"
            r"propos\w*|intend\w*|plan\w*|learning|interested in|expected to|next phase|"
            r"optionally|conditional\w*|if needed)\b", text, re.I,
        ))

    def _skill_evidence(self, skill: str) -> str | None:
        # Use the same candidate projection as matching, but initial practical
        # experience requires an affirmative use/implementation, not a bare
        # supported skill label or a planned future project.
        if self._projected is None:
            from fitcv.evidence import project_candidate_evidence

            try:
                self._projected = project_candidate_evidence({
                    key: value for key, value in self.profile.items() if key != "_projected_evidence_pool"
                })
            except (TypeError, ValueError):
                self._projected = []
        aliases = {"large language models", "llm", "llms"} if skill in {"large language models", "llm", "llms"} else {skill}
        literal = re.compile(r"(?<![\w+#])(?:" + "|".join(re.escape(x) for x in sorted(aliases)) + r")(?![\w+#])", re.I)
        linked = [
            item for item in self._projected
            if (item.get("source_section") in {"projects", "experiences"}
                and item.get("evidence_id") and item.get("content_hash") and self._refs(item)
                and aliases.intersection(str(x).casefold() for x in item.get("skills") or []))
        ]
        for item in linked:
            text = str(item.get("text") or "")
            if not literal.search(text) or self._hypothetical(text):
                continue
            if self._applied_action(text):
                return str(item["evidence_id"])
            # A canonical project technology tag records the actual stack
            # only when the same project has independently sourced evidence
            # of completed implementation. Do not treat other prose as a tag.
            parent = next((record for record in _objects(self.profile.get("projects"))
                           if record.get("id") == item.get("parent_id")), None)
            if (str(item["evidence_id"]).startswith("project_technology_")
                    and parent and self._refs(parent)
                    and text in (parent.get("technology_tags") or [])
                    and any(peer.get("parent_id") == item["parent_id"]
                            and self._applied_action(str(peer.get("text") or ""))
                            for peer in linked)):
                return str(item["evidence_id"])
        return None

    def _initial_experience(self, quote: str) -> tuple[dict[str, Any], str] | None:
        root = self._root(quote, "required_skill")
        match = _INITIAL.fullmatch(quote)
        if root is None or not match or root.get("compound_operator") not in (None, "AND"):
            return None
        parts = _AND.split(match[1])
        if not 1 <= len(parts) <= 5:
            return None
        skills = []
        for part in parts:
            part = re.sub(r"^(?:the )?use of\s+", "", part, flags=re.I)
            part = re.sub(r"\s+\((LLMs?)\)$", "", part, flags=re.I)
            if not _SKILL_WORDS.fullmatch(part) or _SKILL_QUALIFIER.search(part):
                return None
            skills.append(part.casefold())
        ids = [self._skill_evidence(skill) for skill in skills]
        if all(ids):
            return ({
                "kind": "initial_experience_all_named_skills", "truth": "met",
                "occurrence_id": str(root.get("occurrence_id") or ""),
                "candidate_evidence_ids": sorted(set(ids)), "matched_skills": skills,
            }, "LLM large language models " + " ".join(skills))
        return None

    def _language(self, body: str, quote: str) -> tuple[dict[str, Any], str] | None:
        # Reuse the ranking language source/CEFR evaluator, but require one
        # exact separately attested member. Do not propagate a shared level
        # across coordinated languages, nor treat a partial root as satisfied.
        if multiple_languages_mentioned(body) or re.search(
            r"\b(?:or|oder|not|no|nicht|kein\w*|without|ohne)\b", quote, re.I,
        ):
            return None
        parts = re.split(r"\s*,\s*|\s+(?:and|und|sowie)\s+", quote, flags=re.I)
        matches = []
        for row in _objects(self.job.get("language_requirements")):
            language = canonical_language_name(row.get("language"))
            if (not language_mentioned(body, language) or row.get("requirement_type") != "required"
                    or row.get("extraction_status") not in {"complete", "partial"}
                    or row.get("alternative_group_id")):
                continue
            for span in _objects(row.get("evidence")):
                member = _text(span.get("text"))
                if (span.get("source_field") == "description" and parts.count(member) == 1
                        and language_only_requirement_wording(member, language)):
                    expected = _verified_expected_language_level({**row, "evidence": [member]}, language)
                    if expected not in {"unspecified", "native"} and row.get("expected_level") in (None, "", "unspecified", expected):
                        matches.append((row, language, member, expected))
        if len(matches) != 1:
            return None
        row, language, member, expected = matches[0]
        candidates = [
            entry for entry in _objects(self.profile.get("languages"))
            if canonical_language_name(entry.get("name")) == language and self._refs(entry)
        ]
        if len(candidates) != 1 or not candidates[0].get("id"):
            return None
        context = build_candidate_fit_context({"languages": [dict(candidates[0])]}, valid_work_modes=())
        # Resolve legacy partial extraction only after witnessing the complete
        # independent explicit CEFR member above, from its exact description.
        truth, _, _ = _language_truth({**row, "extraction_status": "complete", "evidence": [member]}, context)
        if truth != "met":
            return None
        capability = next((entry for entry in context["language_capabilities"] if entry["language"] == language), None)
        if not capability:
            return None
        level = capability["level"]
        return ({
            "kind": "explicit_language_minimum", "truth": "met", "language": language,
            "candidate_evidence_ids": [str(candidates[0]["id"])],
            "actual_level": level, "required_level": expected, "source_member": member,
            "partial_root": len(parts) != 1,
        }, f"{language} {level} {expected}")

    def met_note(self, note: str) -> dict[str, Any] | None:
        citation = citation_parts(note)
        if not citation:
            return None
        body, quote = citation
        if _EXTERNAL.search(body) or self._source(quote) is None:
            return None
        result = self._education(quote) or self._initial_experience(quote) or self._language(body, quote)
        if result is None:
            return None
        proof, factual_vocabulary = result
        if proof["kind"] == "current_enrollment_named_field" and re.search(
            r"\b(?:experience|professional|skills?|proficiency|language|german|english)\b", body, re.I,
        ):
            return None
        if proof["kind"] != "current_enrollment_named_field" and re.search(
            r"\b(?:degree|enrol[l]?ment|enrol[l]?ed|semester|university)\b", body, re.I,
        ):
            return None
        # Reject any unrecognized extra concern, including other qualifications
        # which may have been packed into the same free-text note.
        allowed = self.note_words | _words(proof.get("source_member", quote)) | _words(factual_vocabulary)
        if _words(body) - allowed:
            return None
        return {**proof, "source_quote": quote}
