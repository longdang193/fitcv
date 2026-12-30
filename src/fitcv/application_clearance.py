"""Classify application notes without inventing employer requirements.

CV text validity and application readiness are distinct. Legacy validator
notes are free text, so only a narrow, source-checked informational subset
can be released automatically. Unrecognized or material uncertainty fails
closed to manual review; an optional note never proves candidate eligibility.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

# A category's note vocabulary deliberately differs from its source vocabulary:
# a generic grade reminder is not triggered by every degree requirement, nor
# is proof of enrolment the same as ongoing university study.
_TOPICS = {
    "grade": (r"\b(?:degree grade|grade is not|grades? (?:are|is) not|grade (?:not|unless)|gpa)\b",
              r"\b(?:grades?|gpa|degree mark|abschlussnote|noten(?:schnitt)?|durchschnittsnote)\b"),
    "enrollment_document": (r"\b(?:enrol[l]?ment (?:documentation|documentary|proof|certificate)|proof of enrol[l]?ment|enrol[l]?ment evidence)\b",
              r"\b(?:certificate of enrol[l]?ment|enrol[l]?ment (?:certificate|proof|documentation)|proof of enrol[l]?ment|(?:university|student|academic) registration|proof of (?:study|registration|matriculation)|matriculation certificate|immatrikulationsbescheinigung|studienbescheinigung|studiennachweis)\b"),
    "work_authorization": (r"\b(?:work[- ]authorization|work permit|right to work)\b",
              r"\b(?:work[- ]authori[sz]ation|work permit|right to work|visa sponsorship|employment permit|legally (?:entitled|eligible|permitted|authori[sz]ed|allowed) to work|(?:entitled|eligible|permission|entitlement|authori[sz]ed|authori[sz]ation) to (?:work|be employed)|(?:residenc[ey]|immigration) status|arbeitserlaubnis|arbeitsgenehmigung|aufenthaltstitel|arbeitsberechtigung|arbeiten d[üu]rfen|zur arbeit berechtigt)\b"),
    "availability": (r"\b(?:availability|available|start date|start timing)\b",
              r"\b(?:availability|available (?:from|for)|hours per week|hours/week|hours weekly|full[- ]time|part[- ]time|\d+\s*(?:months|hours|monate|stunden)|(?:start(?:ing)?|commence(?:ment)?|begin(?:ning)?|join(?:ing)?) (?:work |employment |the role )?(?:in|on|from|by)|able to (?:commence|start|begin|join)|start date|start timing|joining date|commencement date|arbeitsbeginn|arbeitsantritt|besetzungstermin|eintrittstermin|verf[üu]gbar|wochenstunden|vollzeit|teilzeit|befristet|dated start|fixed[- ]term)\b"),
    "cover_letter": (r"\b(?:cover[- ]letters?|motivation[- ]letters?)\b",
              r"\b(?:cover[- ]letter|motivation[- ]letter|anschreiben|motivationsschreiben)\b"),
    "recording": (r"\b(?:external recording|recording|loom)\b",
              r"\b(?:loom|video application|video recording|record (?:a|your) video|bewerbungsvideo)\b"),
    "documents": (r"\b(?:supporting materials|supporting documents|external materials|external application|application materials|application.documents|documentation|certificates?|transcript)\b",
              r"\b(?:certificates?|transcripts?|supporting documents|application documents|(?:university|student|academic) registration|proof of (?:study|registration|matriculation)|zeugnisse?|notenspiegel|bewerbungsunterlagen)\b"),
    "language": (r"\b(?:german|english|mandarin|language (?:level|label|proficiency|expectation)|fluency)\b",
              r"\b(?:german|deutsch|english|englisch|mandarin|chinese|chinesisch)"
              r"(?:kenntnisse|sprachkenntnisse|sprachig(?:e[rmns]?)?)?\b|"
              r"\b(?:sprachkenntnisse|sprachniveau|language (?:skills?|proficiency|level)|CEFR|GER|[ABC][12])\b"),
}
_PATTERNS = {key: (re.compile(note, re.I), re.compile(source, re.I))
             for key, (note, source) in _TOPICS.items()}
_GENERIC = re.compile(
    r"\b(?:if (?:requested|required|applicable|encountered|asked)|as (?:applicable|requested)|"
    r"only if|not (?:established|recorded|provided|specified|supplied)|"
    r"(?:does not|do not) (?:establish|record|provide|claim|invent|infer|add|specify)|"
    r"neither is established|verify (?:these|them)|confirm (?:these|them)|"
    r"no (?:degree grade|employer-specific|such)|not independently verified|"
    r"separately|external (?:action|application))\b", re.I
)
# Exclude assertions of concrete prerequisites, mixed qualification concerns,
# thresholds or timing from the informational subset even if phrased conditionally.
_MATERIAL = re.compile(
    r"\b(?:mandatory|compulsory|pflichtpraktik\w*|eligibility|eligible|prerequisite|"
    r"requires?|requirement is|requested by the jd|jd (?:asks|requires|specifies)|"
    r"must[- ]have|must be (?:able|available|provided)|at least|minimum|"
    r"below|unmet|does not (?:meet|satisfy|establish every)|"
    r"qualifications?|specific (?:study|duties)|degree (?:program|requirement)|"
    r"salary expectation|semester|field criterion|willingness|appointments?|contract|duration|stated|submit through|working-student arrangement|\d+\s*(?:hours|months)|\b[abc][12]\s*/\s*[abc][12])\b", re.I
)
# Independent source check for explicitly requested application documents. This
# catches an omitted validator note while retaining the actual posting quote.
_DOCUMENT_REQUEST = re.compile(
    r"\b(?:submit|provide|attach|upload|send|include|including|"
    r"einreichen|beif[üu]gen|hochladen|sende[n]?|mit\s+)"
    r".{0,180}?\b(?:(?:relevant |degree |academic )?certificates|enrol[l]?ment certificate|certificate of enrol[l]?ment|"
    r"proof of enrol[l]?ment|(?:current |academic )?transcripts?|(?:university|student|academic) registration|proof of (?:study|registration|matriculation)|cover letter|motivation letter|"
    r"immatrikulationsbescheinigung|studienbescheinigung|notenspiegel|"
    r"anschreiben|motivationsschreiben|zeugnisse)\b", re.I
)
_OPTIONAL_SOURCE = re.compile(r"\b(?:optional|preferred|if requested|if applicable|if needed|if shortlisted|only if|when requested|nice to have|"
                              r"ideally|w[üu]nschenswert|optional|falls erforderlich|bei bedarf|not required|not necessary|not a requirement|nicht erforderlich)\b", re.I)
_NEGATED_INSTRUCTION = re.compile(
    r"\b(?:do not|don['’]t|must not|should not|never|need not|no need to|not need to|"
    r"not (?:required|necessary|needed) to|without (?:a|an|any)|"
    r"no (?:cover letter|motivation letter|(?:current )?transcript|certificate) (?:is )?(?:required|needed|necessary)|"
    r"bitte nicht|auf keinen fall|nicht (?:einreichen|beif[üu]gen|hochladen|senden)|"
    r"kein(?:e|en)? (?:anschreiben|motivationsschreiben|zeugnis|notenspiegel))\b", re.I,
)
# Only split clearly contrasting independent source clauses. In particular,
# an optionality marker attached to a document is not a global instruction.
_SOURCE_SEGMENTS = re.compile(
    r"\r?\n|;|(?<=[.!?])\s+|,\s*(?:but|however|whereas|while|aber|jedoch|während)\s+|"
    r"\s+(?:but|aber)\s+(?=(?:please|kindly|bitte|submit|attach|provide|upload|send|include)\b)|"
    r"\s+(?:and|und)\s+(?=(?:please|kindly|bitte)\b)|"
    r"\s+(?:but|and)\s+(?=(?:a |an |the |your )?(?:cover letter|motivation letter|transcripts?|certificates?)\s+(?:is|are)\s+(?:optional|preferred|not required|not necessary)\b)", re.I,
)
_HARD_REQUIREMENT = re.compile(
    r"\b(?:must|required|require[ds]?|mandatory|compulsory|prerequisite|essential|"
    r"need to|have to|only applicants|eligible|eligibility|voraussetzung|muss|müssen|zwingend|"
    r"erforderlich|notwendig|pflicht)\b", re.I,
)


def _source_segments(source: str) -> list[str]:
    return [text for part in _SOURCE_SEGMENTS.split(source) if (text := _text(part))]


def _nonmandatory_source(text: str) -> bool:
    return bool(_OPTIONAL_SOURCE.search(text) or _NEGATED_INSTRUCTION.search(text))


_DOCUMENT_REQUEST_CONTEXT = re.compile(
    r"^(?:please |kindly |bitte )?(?:submit|provide|attach|upload|send|include|einreichen|beif[üu]gen|hochladen|sende[n]?)\b|"
    r"\b(?:please|kindly|bitte|bewerbung|application)\b.{0,80}\b(?:submit|provide|attach|upload|send|include|including|einreichen|beif[üu]gen|hochladen|sende[n]?|mit)\b|"
    r"\b(?:must|required to|are required to|need to|have to|muss|müssen)\b.{0,80}\b(?:submit|provide|attach|upload|send|include|einreichen|beif[üu]gen|hochladen|sende[n]?)\b", re.I,
)


def _document_source_quotes(raw_source: str) -> list[str]:
    # Keep the whole attested instruction, including its scope, rather than a
    # regex substring that could discard a preceding negation. A duty such as
    # 'prepare employer materials including cover letters' is not a request.
    return list(dict.fromkeys(
        clause for clause in _source_segments(raw_source)
        if _DOCUMENT_REQUEST.search(clause) and _DOCUMENT_REQUEST_CONTEXT.search(clause)
        and not _nonmandatory_source(clause)
    ))



# Routine advisories carry only procedural or disclosure vocabulary. This
# explicit, conservative allowlist prevents a mixed note ("work authorization
# and Java experience are unknown") from becoming informational simply because
# one known topic is absent. New wording defaults to review, not clearance.
_ROUTINE_WORDS = frozenset("""
a an the this that these those your you candidate candidate's profile profiles
supplied provided recorded document documents documentation documentary degree grade grades
gpa work authorization authorisation permit right to availability start date
enrollment enrolment proof certificate certificates evidence external recording recordings
cover letter letters motivation supporting materials material application process steps actions
requirement requirements requested employer specific employer-specific any other item items
or and as if when only unless applicable recorded record not no neither both
is are has have does do did can cannot could must would should be been being
establish established provides provide provided confirm confirmed confirming verify verified
verification verifiable separately separate complete completed appropriate direct directly
with through in on of for from by into about rather than outside cv supplied
sources source information adding add claim claims claiming unsupported infer invent one it them
here separately relevant accurate accurate honest accurately label labels level
whether how unspecified stated threshold encountered handled handle represent
they their employer's employer employers needs meets meet language-level language expectation expectations
assessment assess relevant handled done items such claimed confirmation asserted
internship role itself alone accurately provided providing
preparation prepared asks asked requested necessary expected actual
""".split())


def _routine_vocabulary(message: str) -> bool:
    # Hyphenated compounds are split just like ordinary words. Unknown
    # names, technical skills, numbers and constraints cannot pass.
    words = re.findall(r"[\w]+(?:'[\w]+)?", message.casefold().replace("’", "'"))
    return bool(words) and all(word in _ROUTINE_WORDS for word in words)

# Recognize only a degree label inside the fixed advisory, not an arbitrary
# sentence that may carry an independently material qualification gap.
_ENROLLMENT_ADVISORIES = tuple(re.compile(pattern, re.I) for pattern in (
    r"Provide enrollment proof if requested\. The CV records (?P<label>.+?) but does not itself establish documentary proof of enrollment\.",
    r"Provide enrollment proof if requested\. The CV['’]s current (?P<label>.+?) entry is supported by the profile, but enrollment-document evidence is not supplied here\.",
    r"The profile records an ongoing (?P<label>.+?)\. Any enrollment proof requested by the employer must be provided separately; the CV alone does not establish documentary proof\.",
))
_DEGREE_LABEL = re.compile(
    r"(?i:(?:an? )?(?:ongoing |current )?(?:[MB][. ]?Sc\.?|[MB][. ]?A\.?|Ph\.?D\.?|"
    r"Master(?:['’]s)?|Bachelor(?:['’]s)?|doctoral)(?: (?:degree|studies|program(?:me)?))?)"
    # Field name: title-cased words, with conventional lowercase connectors.
    r"(?: (?:in|of) (?:[A-Z][\w-]*|and|of|in|for|the)(?: (?:[A-Z][\w-]*|and|of|in|for|the)){0,12})?"
)
_DEGREE_LABEL_RISK = re.compile(
    r"\b(?:but|although|however|except|unless|no|not|never|cannot|without|"
    r"lack\w*|miss\w*|unknown|unconfirmed|unverified|unmet|insufficient|unable|"
    r"experience|skills?|qualifications?|requirements?|prerequisites?|"
    r"require[ds]?|must|eligible|eligibility)\b", re.I
)


def _conditional_enrollment_advisory(message: str) -> bool:
    for pattern in _ENROLLMENT_ADVISORIES:
        match = pattern.fullmatch(message)
        if match:
            label = match.group("label")
            return bool(_DEGREE_LABEL.fullmatch(label) and not _DEGREE_LABEL_RISK.search(label))
    return False


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _rows(job: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = job.get("mandatory_clauses")
    if not isinstance(raw, list):
        raw = job.get("mandatory_clauses_json")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = None
    return [row for row in raw if isinstance(row, Mapping)] if isinstance(raw, list) else []


def _mandatory_source_quote(quote: str, raw_source: str) -> bool:
    if not quote or _nonmandatory_source(quote):
        return False
    source_key, quote_key = _text(raw_source).casefold(), quote.casefold()
    position = source_key.find(quote_key)
    if position < 0:
        return False
    # Without a unique literal anchor, do not claim that a source-specific
    # occurrence is mandatory. A note remains review-required either way.
    if source_key.find(quote_key, position + len(quote_key)) >= 0:
        return False
    # A span may quote only a noun phrase or verb phrase. Re-check the actual
    # surrounding source clause for optionality or negation before typing it.
    containing = [clause for clause in _source_segments(raw_source) if quote_key in clause.casefold()]
    if any(_nonmandatory_source(clause) for clause in containing):
        return False
    preceding = source_key[max(0, position - 50):position]
    following = source_key[position + len(quote_key):position + len(quote_key) + 60]
    if re.search(r"\b(?:preferred|optional|ideally|desirable|w[üu]nschenswert|von vorteil)\s*[:–-]?\s*$", preceding):
        return False
    if re.match(r"\s*(?:is|are)?\s*(?:not required|not necessary|not a requirement|optional|preferred|nicht erforderlich)", following):
        return False
    return True


def _source_anchors(job: Mapping[str, Any], source: str) -> list[tuple[str, str]]:
    """Only verified source-backed direct requirements, never model values alone."""
    anchors: list[tuple[str, str]] = []
    for row in _rows(job):
        if row.get("required") is not True or row.get("source_grounding") != "verified":
            continue
        if row.get("compound_child") or row.get("compound_operator") == "OR":
            # A member of an alternative does not establish a standalone prerequisite.
            continue
        for span in row.get("source_spans") or []:
            if not isinstance(span, Mapping) or span.get("source_field") != "description":
                continue
            quote = _text(span.get("text"))
            if _mandatory_source_quote(quote, source):
                anchors.append((quote, str(row.get("occurrence_id") or row.get("clause_id") or "")))
    for requirement in job.get("language_requirements") or []:
        if not isinstance(requirement, Mapping) or requirement.get("requirement_type") != "required":
            continue
        if requirement.get("extraction_status") != "complete":
            continue
        for span in requirement.get("evidence") or []:
            if not isinstance(span, Mapping) or span.get("source_field") != "description":
                continue
            quote = _text(span.get("text"))
            if _mandatory_source_quote(quote, source):
                anchors.append((quote, ""))
    return anchors


def _unresolved_source_scope(job: Mapping[str, Any], raw_source: str) -> bool:
    """Negative topic-keyword results alone cannot prove absence of prerequisites.

    An unclassified required clause or an explicit source requirement not
    accounted for by a known topic or a clearly unrelated typed condition is
    unresolved. Do not downgrade free-text qualification/administrative notes
    in that situation. A known unrelated skill or field-of-study clause need
    not block an otherwise routine advisory.
    """
    unrelated = []
    for row in _rows(job):
        if row.get("required") is not True:
            continue
        spans = [
            _text(span.get("text")) for span in row.get("source_spans") or []
            if isinstance(span, Mapping) and span.get("source_field") == "description"
        ]
        spans = [quote for quote in spans if quote and quote.casefold() in _text(raw_source).casefold()]
        if spans and all(_nonmandatory_source(quote) for quote in spans):
            continue
        kind = str(row.get("clause_type") or "").casefold()
        if spans and all(any(pattern.search(quote) for _, pattern in _PATTERNS.values()) for quote in spans):
            # A broad employment constraint may combine multiple obligations;
            # a recognized topic in one half does not clear an unrecognized one.
            if kind in {"", "mandatory", "qualification", "employment_constraint"} and any(
                any(part.strip() and not any(pattern.search(part) for _, pattern in _PATTERNS.values())
                    for part in re.split(r"\b(?:and|or|und|oder)\b", quote, flags=re.I))
                for quote in spans
            ):
                return True
            continue
        if (row.get("source_grounding") == "verified" and spans
                and kind in {"required_skill", "technical", "education", "experience", "responsibility"}):
            unrelated.extend(spans)
            continue
        return True
    for clause in _source_segments(raw_source):
        if (_HARD_REQUIREMENT.search(clause) and not _nonmandatory_source(clause)
                and not any(pattern.search(clause) for _, pattern in _PATTERNS.values())
                and not any(quote.casefold() in clause.casefold() for quote in unrelated)):
            return True
    return False


def assess_application_requirements(
    job: Mapping[str, Any], notes: Sequence[str], objective_notes: Sequence[str] = (),
    *, candidate_profile: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Keep ambiguous claims manual; downgrade only source-checked routine caveats.

    Classification is per note, not per keyword. A mixed warning containing a
    material requirement remains a hold. Absence of a source is not proof of
    eligibility, and an unavailable description never permits downgrading.
    """
    raw_sources = list(dict.fromkeys(
        str(job[key]) for key in ("description_cleaned", "description", "job_description", "raw_description")
        if job.get(key) and _text(job[key])
    ))
    source = " ".join(_text(raw) for raw in raw_sources)
    # Check every supplied posting view before relying on absence of a topic;
    # a cleaned view can omit an explicit prerequisite from the original.
    # The same positive document anchors are available on first classification
    # and on reuse; this avoids conflicting duplicate assessments.
    document_quotes = list(dict.fromkeys(quote for raw in raw_sources for quote in _document_source_quotes(raw)))
    document_notes = {
        "Confirm the application materials requested in the posting. Source requirement: " + quote: quote
        for quote in document_quotes
    }
    anchors = list(dict.fromkeys([
        *(anchor for raw in raw_sources for anchor in _source_anchors(job, raw)),
        *((quote, "") for quote in document_quotes),
    ]))
    # Prefer the source-backed anchors from any complete view. If a distinct
    # view has unexplained explicit requirements, keep the advisory unresolved.
    unresolved_scope = any(_unresolved_source_scope(job, raw) for raw in raw_sources)
    language_requirement_present = any(
        isinstance(requirement, Mapping) and requirement.get("requirement_type") == "required"
        for requirement in job.get("language_requirements") or []
    )
    from fitcv.application_requirement_proof import CandidateApplicationProof, citation_parts

    candidate_proof = (
        CandidateApplicationProof(job, candidate_profile, raw_sources, _rows(job), _ROUTINE_WORDS)
        if candidate_profile and source else None
    )
    pending_proofs: dict[int, dict[str, Any]] = {}
    assessments: list[dict[str, Any]] = []
    objectives = set(objective_notes)
    for note in dict.fromkeys([*notes, *objective_notes]):
        if not isinstance(note, str) or not note.strip():
            continue
        message = _text(note)
        topics = [name for name, (pattern, _) in _PATTERNS.items() if pattern.search(message)]
        # A future validator can cite a literal source requirement; this
        # permits source-typed review even for unfamiliar skills/qualifications.
        # The marker alone grants no authority: it must match an already
        # verified source requirement, not just model-generated prose.
        quoted = re.search(r"\bSource requirement:\s*(.+)$", message, re.I)
        cited_quote = quoted.group(1).strip("“”\"' ").casefold() if quoted else ""
        matches = [
            {"quote": quote, "occurrence_id": occurrence}
            for quote, occurrence in anchors
            if (cited_quote and cited_quote == quote.casefold())
            or (not cited_quote and any(_PATTERNS[topic][1].search(quote) for topic in topics))
        ]
        # Direct objective marks are already candidate-specific and source checked.
        # Keep them distinct from paraphrased model assertions.
        classification = "review_required"
        reason = "material_or_unresolved_application_note"
        if note in objectives:
            reason = "objective_prerequisite_confirmation"
        elif note in document_notes:
            classification = "source_required_review"
            reason = "explicit_application_document_instruction"
            topics = ["documents"]
            matches = [{"quote": document_notes[note], "occurrence_id": ""}]
        elif matches:
            classification = "source_required_review"
            reason = "verified_requirement_topic_matches_note"
        elif (source and not unresolved_scope and not cited_quote and topics and _GENERIC.search(message) and not _MATERIAL.search(message)
                and _routine_vocabulary(message)):
            # Only known routine topics with no corresponding posting evidence.
            # Unknown or mixed ungrounded claims remain reviewable. Grade-only
            # notices and conditional application paperwork fit this subset.
            if (all(not _PATTERNS[topic][1].search(source) for topic in topics)
                    and not ("language" in topics and language_requirement_present)):
                classification = "informational"
                reason = "routine_advisory_no_matching_source_requirement"
        # A note about absence of a language threshold is routine only when
        # the posting contains no language mention and all other words describe
        # an honest display/confirmation, not another qualification.
        if (note not in objectives and source and not unresolved_scope and not cited_quote and topics == ["language"]
                and not matches and not language_requirement_present
                and not _PATTERNS["language"][1].search(source)
                and re.search(r"\b(?:does not specify|no (?:stated|specified))\b.{0,50}\b(?:threshold|level)\b", message, re.I)
                and not re.search(r"\b(?:below|unmet|must|fluen(?:t|cy)|C2|C1|experience|skill|qualification|degree|employment|availability|permit)\b", message, re.I)
                and _routine_vocabulary(re.sub(
                    r"\b(?:German|English|B1|B2|intermediate|rendered|display|assess|meets|needs|jd|specify|honest|which|language|language-level)\b",
                    "", message, flags=re.I,
                ))):
            classification = "informational"
            reason = "posting_does_not_state_language_threshold"
        # Conditional documentary proof is not the same as the qualification
        # itself. A bare warning explaining that the CV does not establish
        # documentary proof is informational if the posting asks for none.
        if (note not in objectives and source and not unresolved_scope and not cited_quote and set(topics) <= {"enrollment_document", "documents"}
                and "enrollment_document" in topics and not matches
                and not _PATTERNS["enrollment_document"][1].search(source)
                and not _PATTERNS["documents"][1].search(source)
                and _conditional_enrollment_advisory(message)):
            classification = "informational"
            reason = "conditional_enrollment_document_not_requested_by_posting"
        if (candidate_proof is not None and note not in objectives and note not in document_notes
                and classification != "informational"
                and (proof := candidate_proof.met_note(note)) is not None):
            pending_proofs[len(assessments)] = proof
        assessments.append({
            "message": note,
            "classification": classification,
            "reason": reason,
            "topics": topics,
            "source_evidence": matches,
        })

    # Surface request clauses omitted by the validator, without duplicating
    # assessments already grounded in that exact source clause.
    for note, quote in document_notes.items():
        if any(note == item["message"] or any(quote.casefold() in entry["quote"].casefold()
               for entry in item["source_evidence"]) for item in assessments):
            continue
        assessments.append({
            "message": note,
            "classification": "source_required_review",
            "reason": "explicit_application_document_instruction",
            "topics": ["documents"],
            "source_evidence": [{"quote": quote, "occurrence_id": ""}],
        })
    # A verified member of a mixed source requirement must not turn the
    # entire root into a met requirement. Resolve it only if another note
    # with the same exact quote keeps that root on the review path.
    for index, proof in pending_proofs.items():
        assessment = assessments[index]
        quote = proof["source_quote"]
        if proof.get("partial_root") and not any(
            i not in pending_proofs and item["classification"] != "informational"
            and (citation := citation_parts(item["message"])) is not None
            and citation[1] == quote
            for i, item in enumerate(assessments)
        ):
            continue
        if proof["kind"] == "explicit_language_minimum":
            fact = (
                f'{proof["language"].capitalize()} {proof["actual_level"].upper()} '
                f'meets {proof["required_level"].upper()}.'
            )
        elif proof["kind"] == "current_enrollment_named_field":
            fact = "Current enrollment in named field: " + ", ".join(proof["matched_fields"]) + "."
        else:
            fact = "Documented initial experience with " + " and ".join(proof["matched_skills"]) + "."
        assessment.update({
            "reported_message": assessment["message"],
            "message": fact + " Source requirement: " + quote,
            "classification": "informational",
            "reason": "verified_candidate_requirement_met",
            "candidate_proof": proof,
            "source_evidence": [{"quote": quote, "occurrence_id": proof.get("occurrence_id", "")}],
        })
    return assessments


def application_requirement_fields(assessments: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Serialize clearance evidence without suppressing original warnings."""
    return {
        "application_requirements": list(dict.fromkeys(
            str(item["message"]) for item in assessments
            if item.get("classification") != "informational"
        )),
        "application_informational_warnings": list(dict.fromkeys(
            str(item["message"]) for item in assessments
            if item.get("classification") == "informational"
        )),
        "application_requirement_assessments": [dict(item) for item in assessments],
    }


def update_application_warnings(warnings: Sequence[str], assessments: Sequence[Mapping[str, Any]]) -> list[str]:
    """Keep the original met-note in proof metadata, not as a contradictory visible warning."""
    superseded = {
        item.get("reported_message") for item in assessments
        if item.get("reason") == "verified_candidate_requirement_met"
    }
    result = [warning for warning in warnings if warning not in superseded]
    result.extend(item["message"] for item in assessments if item["message"] not in result)
    return result
