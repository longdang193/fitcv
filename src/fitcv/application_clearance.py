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
              r"\b(?:certificate of enrol[l]?ment|enrol[l]?ment (?:certificate|proof|documentation)|proof of enrol[l]?ment|immatrikulationsbescheinigung|studienbescheinigung)\b"),
    "work_authorization": (r"\b(?:work[- ]authorization|work permit|right to work)\b",
              r"\b(?:work[- ]authori[sz]ation|work permit|right to work|visa sponsorship|arbeitserlaubnis|arbeitsgenehmigung|aufenthaltstitel)\b"),
    "availability": (r"\b(?:availability|available|start date|start timing)\b",
              r"\b(?:availability|available (?:from|for)|hours per week|hours/week|hours weekly|full[- ]time|part[- ]time|\d+\s*(?:months|hours|monate|stunden)|starting (?:in|on)|start date|start timing|besetzungstermin|eintrittstermin|verf[üu]gbar|wochenstunden|vollzeit|teilzeit|befristet|dated start|fixed[- ]term)\b"),
    "cover_letter": (r"\b(?:cover[- ]letters?|motivation[- ]letters?)\b",
              r"\b(?:cover[- ]letter|motivation[- ]letter|anschreiben|motivationsschreiben)\b"),
    "recording": (r"\b(?:external recording|recording|loom)\b",
              r"\b(?:loom|video application|video recording|record (?:a|your) video|bewerbungsvideo)\b"),
    "documents": (r"\b(?:supporting materials|supporting documents|external materials|external application|application materials|application.documents|documentation|certificates?|transcript)\b",
              r"\b(?:certificates?|transcripts?|supporting documents|application documents|zeugnisse?|notenspiegel|bewerbungsunterlagen)\b"),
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
    r".{0,180}?\b(?:relevant certificates|enrol[l]?ment certificate|certificate of enrol[l]?ment|"
    r"proof of enrol[l]?ment|current transcript|cover letter|motivation letter|"
    r"immatrikulationsbescheinigung|studienbescheinigung|notenspiegel|"
    r"anschreiben|motivationsschreiben|zeugnisse)\b", re.I
)
_OPTIONAL_SOURCE = re.compile(r"\b(?:optional|preferred|if requested|if applicable|nice to have|"
                              r"ideally|w[üu]nschenswert|optional|falls erforderlich|bei bedarf|not required|not necessary|not a requirement|nicht erforderlich)\b", re.I)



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


def _mandatory_source_quote(quote: str, source: str) -> bool:
    if not quote or _OPTIONAL_SOURCE.search(quote):
        return False
    source_key, quote_key = source.casefold(), quote.casefold()
    position = source_key.find(quote_key)
    if position < 0:
        return False
    # Without a unique literal anchor, do not claim that a source-specific
    # occurrence is mandatory. A note remains review-required either way.
    if source_key.find(quote_key, position + len(quote_key)) >= 0:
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


def assess_application_requirements(
    job: Mapping[str, Any], notes: Sequence[str], objective_notes: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Keep ambiguous claims manual; downgrade only source-checked routine caveats.

    Classification is per note, not per keyword. A mixed warning containing a
    material requirement remains a hold. Absence of a source is not proof of
    eligibility, and an unavailable description never permits downgrading.
    """
    raw_source = str(job.get("description_cleaned") or job.get("description") or "")
    source = _text(raw_source)
    anchors = _source_anchors(job, source)
    language_requirement_present = any(
        isinstance(requirement, Mapping) and requirement.get("requirement_type") == "required"
        for requirement in job.get("language_requirements") or []
    )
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
        elif matches:
            classification = "source_required_review"
            reason = "verified_requirement_topic_matches_note"
        elif (source and topics and _GENERIC.search(message) and not _MATERIAL.search(message)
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
        if (note not in objectives and source and topics == ["language"]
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
        if (note not in objectives and source and set(topics) <= {"enrollment_document", "documents"}
                and "enrollment_document" in topics and not matches
                and not _PATTERNS["enrollment_document"][1].search(source)
                and not _PATTERNS["documents"][1].search(source)
                and _conditional_enrollment_advisory(message)):
            classification = "informational"
            reason = "conditional_enrollment_document_not_requested_by_posting"
        assessments.append({
            "message": note,
            "classification": classification,
            "reason": reason,
            "topics": topics,
            "source_evidence": matches,
        })

    # The source itself can name requested documents overlooked by the model.
    # This is not a new screening gate. Require a literal instruction, avoid
    # inferring that the person has or has not already submitted the item.
    # Optional wording in a separate sentence or semicolon-delimited clause
    # cannot suppress a document request. Keep closely connected clauses intact
    # so a condition on the request itself still applies.
    for clause in re.split(r"\r?\n|;|(?<=[.!?])\s+", raw_source):
        clause_text = _text(clause)
        match = _DOCUMENT_REQUEST.search(clause_text)
        if not match or _OPTIONAL_SOURCE.search(clause_text):
            continue
        quote = match.group()
        if any(quote.casefold() in entry["quote"].casefold()
               for item in assessments for entry in item["source_evidence"]):
            continue
        assessments.append({
            "message": "Confirm the application materials requested in the posting. Source requirement: " + quote,
            "classification": "source_required_review",
            "reason": "explicit_application_document_instruction",
            "topics": ["documents"],
            "source_evidence": [{"quote": quote, "occurrence_id": ""}],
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
