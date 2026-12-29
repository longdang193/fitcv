"""Positive application proof must clear only the exact attested prerequisite."""
from copy import deepcopy

import pytest

from fitcv.application_clearance import application_requirement_fields, assess_application_requirements, update_application_warnings
from fitcv_cp.worker_job import _cv_review_state


DOC = {"id": "doc", "origin": "uploaded"}
REFS = [{"document_id": "doc"}]
PROFILE = {
    "source_documents": [DOC],
    "languages": [
        {"id": "en", "name": "English", "level": "C1", "source_refs": REFS},
        {"id": "de", "name": "German", "level": "B1", "source_refs": REFS},
    ],
    "education": [{
        "id": "edu", "degree": "Master of Science", "field": "Operations Research and Business Analytics",
        "institution": "Example University", "start": "2024-10", "end": "Present", "source_refs": REFS,
    }],
}
EDU = "Du bist in Wirtschaftsinformatik, Business Analytics, Data Science oder einem vergleichbaren Studiengang eingeschrieben."
EDU_NOTE = (
    "The supplied profile does not establish whether the employer considers this program comparable. "
    "Source requirement: \u201e" + EDU + "\u201c"
)
SKILL = "Initial experience with Python and the use of Large Language Models (LLMs)"
SKILL_NOTE = (
    "The CV describes documented LLM-based generation and evaluation project work, but the supplied "
    "requirement context still marks the specific mandatory qualification as unverified. "
    "Source requirement: " + SKILL
)
MIXED = "Sehr gute Deutschkenntnisse (mind. C1) , gute Englischkenntinsse (mind. B2) und sehr gute MS-Office Kenntnisse bringst du mit."
ENG = "gute Englischkenntinsse (mind. B2)"
DE = "Sehr gute Deutschkenntnisse (mind. C1)"
EN_NOTE = "The posting states English at least B2; the recorded level is English C1, which supports the stated threshold. Source requirement: \u201e" + MIXED + "\u201c"
DE_NOTE = "German is recorded as B1, below the C1 requirement. Source requirement: " + MIXED
OFFICE_NOTE = "MS-Office proficiency is unverified. Source requirement: " + MIXED


def root(source, quote, kind, **kwargs):
    start = source.index(quote)
    return {
        "required": True, "source_grounding": "verified", "occurrence_id": "root",
        "clause_type": kind, "source_spans": [{
            "source_field": "description", "text": quote, "start": start, "end": start + len(quote),
        }], **kwargs,
    }


def lang(name, quote, expected="unspecified", extraction_status="complete"):
    return {"language": name, "requirement_type": "required", "extraction_status": extraction_status,
            "expected_level": expected, "evidence": [{"source_field": "description", "text": quote}]}


def assess(job, notes, profile=PROFILE, objective=()):
    return application_requirement_fields(assess_application_requirements(job, notes, objective, candidate_profile=profile))


@pytest.mark.parametrize("operator", [None, "OR"])
def test_named_field_alternative_is_met_not_comparability_hold(operator):
    source = "Das bringst Du mit:\n" + EDU
    job = {"description_cleaned": source,
           "description": source.replace("\n", ""),
           "mandatory_clauses": [root(source, EDU, "education", compound_operator=operator)]}
    result = assess(job, [EDU_NOTE])
    assert not result["application_requirements"]
    item = result["application_requirement_assessments"][0]
    assert item["reason"] == "verified_candidate_requirement_met"
    assert item["candidate_proof"]["candidate_evidence_ids"] == ["edu"]
    assert item["reported_message"] == EDU_NOTE
    assert update_application_warnings([EDU_NOTE, "Keep an unrelated warning"], [item]) == [
        "Keep an unrelated warning", item["message"],
    ]
    assert _cv_review_state(fit_classification="strong", generation_status="generated", has_content=True,
                            has_application_requirements=bool(result["application_requirements"])) == "approved"
    replay = assess(job, result["application_informational_warnings"])
    assert replay["application_requirements"] == []
    assert replay["application_informational_warnings"] == result["application_informational_warnings"]


@pytest.mark.parametrize("case", ["completed", "unreferenced", "wrong_field", "mixed_note", "qualifier",
                                  "negation", "optional_section", "truncated", "second_source", "invalid_span"])
def test_enrollment_proof_preserves_unknown_qualifiers_and_mixed_notes(case):
    profile = deepcopy(PROFILE)
    source, note = "Requirements:\n" + EDU, EDU_NOTE
    if case == "completed":
        profile["education"][0]["end"] = "2024"
    elif case == "unreferenced":
        profile["education"][0]["source_refs"] = []
    elif case == "wrong_field":
        profile["education"][0]["field"] = "Computer Science"
    elif case == "mixed_note":
        note = "Enrollment and professional experience are not established. Source requirement: " + EDU
    elif case == "qualifier":
        quote = EDU[:-1] + ", und musst noch mindestens sechs Monate eingeschrieben bleiben."
        source, note = "Requirements:\n" + quote, "Confirm remaining enrollment. Source requirement: " + quote
    elif case == "negation":
        source = "Requirements:\nNicht " + EDU
    elif case == "optional_section":
        source = "What we offer:\n" + EDU
    elif case == "truncated":
        source = "Requirements:\n" + EDU[:-1] + "; und musst noch mindestens sechs Monate eingeschrieben bleiben."
        # The cited fragment lacks the end of the actual condition.
        note = "Confirm enrollment. Source requirement: " + EDU[:-1]
    quote = note.rsplit("Source requirement: ", 1)[1].strip("\u201e\u201c")
    row = root(source, quote, "education")
    job = {"description_cleaned": source, "mandatory_clauses": [row]}
    if case == "second_source":
        job["description"] = "Requirements:\nNicht " + EDU
    elif case == "invalid_span":
        row["source_spans"][0]["start"] += 1
    assert assess(job, [note], profile)["application_requirements"] == [note]


def test_coordinated_explicit_language_member_resolves_only_with_other_holds_preserved():
    job = {"description_cleaned": "Requirements:\n" + MIXED, "language_requirements": [
        lang("English", ENG, extraction_status="partial"), lang("German", DE, "c1"),
    ]}
    result = assess(job, [EN_NOTE, DE_NOTE, OFFICE_NOTE])
    assert result["application_requirements"] == [DE_NOTE, OFFICE_NOTE]
    item = result["application_requirement_assessments"][0]
    assert item["candidate_proof"]["truth"] == "met"
    assert item["candidate_proof"]["source_member"] == ENG
    assert item["candidate_proof"]["actual_level"] == "c1"
    assert item["candidate_proof"]["required_level"] == "b2"
    assert item["candidate_proof"]["partial_root"] is True
    assert assess(job, [EN_NOTE])["application_requirements"] == [EN_NOTE]
    # The second real persistence pass examines canonical messages afresh.
    replay = assess(job, result["application_requirements"] + result["application_informational_warnings"])
    assert replay["application_requirements"] == [DE_NOTE, OFFICE_NOTE]


@pytest.mark.parametrize("variant", ["unmet", "compound_unattested", "missing_credential", "mixed_topic", "partial_source"])
def test_language_proof_does_not_infer_other_members_or_condition(variant):
    profile = deepcopy(PROFILE)
    source = "Requirements:\nEnglish at least B2"
    quote = "English at least B2"
    note = "English is recorded as C1. Source requirement: " + quote
    if variant == "unmet":
        profile["languages"][0]["level"] = "B1"
    elif variant == "compound_unattested":
        source += " and German at least B2"
    elif variant == "missing_credential":
        source += " certificate"
    elif variant == "mixed_topic":
        note = "English C1 but work authorization is unverified. Source requirement: " + quote
    elif variant == "partial_source":
        source = "Requirements:\n" + quote + "\nthroughout the internship"
    job = {"description_cleaned": source, "language_requirements": [lang("English", quote, "b2")]}
    assert assess(job, [note], profile)["application_requirements"] == [note]


def test_initial_experience_requires_all_named_skills_with_literal_practical_evidence(monkeypatch):
    # The production projection is shared; isolate the input contract here
    # instead of reproducing full canonical profile construction for every test.
    evidence = [
        {"evidence_id": "p", "content_hash": "1", "source_section": "projects", "source_refs": REFS,
         "skills": ["python"], "text": "Built an integration using Python."},
        {"evidence_id": "l", "content_hash": "2", "source_section": "projects", "source_refs": REFS,
         "skills": ["large language models"], "text": "Built an integration using LLMs."},
    ]
    monkeypatch.setattr("fitcv.evidence.project_candidate_evidence", lambda _: evidence)
    source = "Qualifications:\n" + SKILL
    job = {"description_cleaned": source, "mandatory_clauses": [root(source, SKILL, "required_skill", compound_operator="AND")]}
    result = assess(job, [SKILL_NOTE])
    assert result["application_requirements"] == []
    assert set(result["application_requirement_assessments"][0]["candidate_proof"]["candidate_evidence_ids"]) == {"p", "l"}
    for change in (
        {"source_section": "education"}, {"text": "Interested in LLMs."},
        {"text": "Backend runtime: Java"}, {"source_refs": []},
    ):
        original = dict(evidence[1])
        evidence[1].update(change)
        assert assess(job, [SKILL_NOTE])["application_requirements"] == [SKILL_NOTE]
        evidence[1] = original
    mixed = "Python and Java experience unverified. Source requirement: " + SKILL
    assert assess(job, [mixed])["application_requirements"] == [mixed]


def test_positive_proof_never_overrides_objective_hold_or_stretch():
    source = "Requirements:\nEnglish at least B2"
    quote = "English at least B2"
    note = "English is recorded as C1. Source requirement: " + quote
    job = {"description_cleaned": source, "language_requirements": [lang("English", quote, "b2")]}
    assert assess(job, [note])["application_requirements"] == []
    assert assess(job, [note], objective=[note])["application_requirements"] == [note]
    objective = "Required work authorization is not confirmed by the profile."
    result = assess(job, [note], objective=[objective])
    assert result["application_requirements"] == [objective]
    for fit, status, expected in (("stretch", "generated", "stretch"), ("strong", "review_required", "manual_required")):
        assert _cv_review_state(fit_classification=fit, generation_status=status, has_content=True,
                                has_application_requirements=False) == expected



@pytest.mark.parametrize("suffix", [
    "sein ist nicht erforderlich", "ist von Vorteil", "aber ab sofort auch Vollzeit verfügbar",
    "bleiben bis zum 31.12.2028", "auch im naechsten Jahr",
])
def test_german_soft_wrap_continuation_does_not_clear_enrollment(suffix):
    quote = EDU[:-1]
    source = "Requirements:\n" + quote + "\n" + suffix
    job = {"description_cleaned": source, "mandatory_clauses": [root(source, quote, "education")]}
    note = "Current enrollment is unverified. Source requirement: " + quote
    assert assess(job, [note])["application_requirements"] == [note]

def test_language_proof_does_not_borrow_cefr_from_other_occurrence():
    quote = "Good English"
    note = "English is recorded as C1. Source requirement: " + quote
    row = lang("English", quote, "b2")
    row["evidence"].append({"source_field": "description", "text": "English at least B2"})
    job = {"description_cleaned": "Requirements:\n" + quote + "\nEnglish at least B2", "language_requirements": [row]}
    assert assess(job, [note])["application_requirements"] == [note]


@pytest.mark.parametrize("suffix", [
    "plus a recognized B2 certificate",
    "plus C2 written English",
    "combined with a C2 speaking certificate",
    "spoken and written at C2 level",
    "only if independently certified",
    "verified by IELTS minimum 7.5",
    "would be nice", "- plus a recognized B2 certificate", "- only if independently certified",
])
def test_language_proof_rejects_unterminated_clause_soft_wrap(suffix):
    quote = "English at least B2"
    source = "Requirements:\n" + quote + "\n" + suffix
    job = {"description_cleaned": source, "language_requirements": [lang("English", quote, "b2")]}
    note = "English is recorded as C1. Source requirement: " + quote
    assert assess(job, [note])["application_requirements"] == [note]


@pytest.mark.parametrize("next_line", ["- Initial experience with SQL", "Basic knowledge of APIs is an advantage"])
def test_explicit_member_can_precede_independent_next_requirement(next_line):
    quote = "English at least B2"
    job = {"description_cleaned": "Requirements:\n- " + quote + "\n" + next_line,
           "language_requirements": [lang("English", quote, "b2")]}
    assert assess(job, ["English is recorded as C1. Source requirement: " + quote])["application_requirements"] == []


@pytest.mark.parametrize(("texts", "met"), [
    (["A future implementation could use Python.", "The design proposes using large language models in the next phase."], False),
    (["Built a prototype that could use Python.", "Developed a solution; the next phase would use large language models."], False),
    (["Built a data tool with Python.", "Implemented a prototype using large language models."], True),
])
def test_initial_experience_uses_affirmative_real_project_evidence(texts, met):
    from fitcv.evidence import project_candidate_evidence

    refs = [{"document_id": "doc"}]
    profile = {
        "schema_version": "candidate-profile.v2", "name": "Example Candidate",
        "source_documents": [{"id": "doc", "origin": "uploaded", "sha256": "a" * 64}],
        "projects": [{"id": "proj", "name": "Example Project", "source_refs": refs,
                      "evidence": [{"id": key, "kind": "academic_project", "text": text, "source_refs": refs}
                                   for key, text in zip(["ev-python", "ev-llm"], texts, strict=True)]}],
        "skills": [{"id": "s1", "name": "Python", "support_status": "supported", "origin": "user",
                    "confidence": 1.0, "evidence_refs": ["ev-python"]},
                   {"id": "s2", "name": "Large Language Models", "support_status": "supported", "origin": "user",
                    "confidence": 1.0, "evidence_refs": ["ev-llm"]}],
        "experiences": [], "education": [], "achievements": [], "certifications": [],
        "volunteering": [], "languages": [], "role_families": [], "domain_tags": [], "responsibility_themes": [],
    }
    projected = project_candidate_evidence(profile)
    assert {item["evidence_id"] for item in projected} >= {"ev-python", "ev-llm"}
    source = "Qualifications:\n" + SKILL
    job = {"description_cleaned": source, "mandatory_clauses": [root(source, SKILL, "required_skill", compound_operator="AND")]}
    result = assess(job, [SKILL_NOTE], profile)
    assert bool(result["application_informational_warnings"]) is met
    assert bool(result["application_requirements"]) is not met


@pytest.mark.parametrize("applied", [True, False])
def test_project_stack_needs_a_realized_source_backed_project(applied):
    from fitcv.evidence import project_candidate_evidence

    refs = [{"document_id": "doc"}]
    texts = [
        "Backend API: Python, FastAPI", "LLM runtime: OpenAI",
        "Built an AI application with a retrieval layer." if applied else "A future application could be built.",
    ]
    ids = ["project_technology_proj_python", "project_technology_proj_llm", "ev-application"]
    profile = {
        "schema_version": "candidate-profile.v2", "name": "Example Candidate",
        "source_documents": [{"id": "doc", "origin": "uploaded", "sha256": "a" * 64}],
        "projects": [{"id": "proj", "name": "Example Project", "source_refs": refs,
                      "technology_tags": texts[:2],
                      "evidence": [{"id": key, "kind": "project_highlight", "text": text, "source_refs": refs}
                                   for key, text in zip(ids, texts, strict=True)]}],
        "skills": [{"id": "s1", "name": "Python", "support_status": "supported", "origin": "user",
                    "confidence": 1.0, "evidence_refs": [ids[0], ids[2]]},
                   {"id": "s2", "name": "Large Language Models", "support_status": "supported", "origin": "user",
                    "confidence": 1.0, "evidence_refs": [ids[1], ids[2]]}],
        "experiences": [], "education": [], "achievements": [], "certifications": [],
        "volunteering": [], "languages": [], "role_families": [], "domain_tags": [], "responsibility_themes": [],
    }
    projected = project_candidate_evidence(profile)
    assert {item["evidence_id"] for item in projected} >= set(ids)
    source = "Qualifications:\n" + SKILL
    job = {"description_cleaned": source, "mandatory_clauses": [root(source, SKILL, "required_skill", compound_operator="AND")]}
    result = assess(job, [SKILL_NOTE], profile)
    assert bool(result["application_informational_warnings"]) is applied
