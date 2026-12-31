import pytest

from fitcv.application_clearance import (
    application_requirement_fields,
    assess_application_requirements,
)
from fitcv_cp.worker_job import _cv_review_state


def _classify(source, notes, *, clauses=(), objective=(), language=()):
    job = {
        "description_cleaned": source,
        "mandatory_clauses": list(clauses),
        "language_requirements": list(language),
    }
    assessed = assess_application_requirements(job, notes, objective)
    return application_requirement_fields(assessed)


def _requirement(quote, occurrence="r1", verified=True, **extra):
    return {
        "required": True,
        "source_grounding": "verified" if verified else "unverified",
        "occurrence_id": occurrence,
        "source_spans": [{"source_field": "description", "text": quote}],
        **extra,
    }


@pytest.mark.parametrize("note", [
    "No degree grade is recorded. Do not invent one.",
    "Work authorization and availability are not established in the supplied profile.",
    "Confirm work authorization and availability through the application process; neither is established by the supplied profile.",
    "Any employer-specific external recordings or cover letters must be completed separately if requested; they cannot be established by the CV.",
    "German is recorded as B1 and rendered as “German (intermediate),” which is an honest display. Assess whether that level meets the employer’s needs; the JD does not specify a German-level threshold.",
])
def test_generic_notes_with_no_matching_source_are_informational(note):
    fields = _classify("Analyze usage data and support product development.", [note])
    assert fields["application_requirements"] == []
    assert fields["application_informational_warnings"] == [note]
    assert fields["application_requirement_assessments"][0]["classification"] == "informational"
    assert _cv_review_state(
        fit_classification="strong", generation_status="generated", has_content=True,
        has_application_requirements=bool(fields["application_requirements"]),
    ) == "approved"


@pytest.mark.parametrize("note", [
    "Work authorization and Java experience are not established in the supplied profile.",
    "Confirm availability for the employer’s stated mid-February start.",
    "Work authorization, availability/start date, and willingness to attend occasional Mannheim appointments are not established in the supplied profile.",
    "The profile records current study but does not establish enrollment for the full employment duration; be prepared to provide enrollment proof covering the contract period if applicable.",
    "The candidate does not establish a comparable degree field. Confirm with the employer.",
    "The profile does not establish Java programming experience.",
    "German is recorded as B1, below the JD's B2/C1 requirement.",
])
def test_mixed_or_material_notes_never_downgrade_on_topic_absence(note):
    fields = _classify("Analyze usage data and support product development.", [note])
    assert fields["application_requirements"] == [note]
    assert fields["application_informational_warnings"] == []
    assert fields["application_requirement_assessments"][0]["classification"] == "review_required"


def test_required_source_quote_remains_blocking_even_if_validator_says_if_requested():
    quote = "A work permit for Germany."
    note = "Work authorization is not established by the profile; confirm it if requested."
    fields = _classify(quote, [note], clauses=[_requirement(quote)])
    row = fields["application_requirement_assessments"][0]
    assert fields["application_requirements"] == [note]
    assert row["classification"] == "source_required_review"
    assert row["source_evidence"] == [{"quote": quote, "occurrence_id": "r1"}]


@pytest.mark.parametrize("verified,source", [
    (True, "Support the team."),
    (False, "A work permit for Germany."),
])
def test_unverified_or_absent_quote_not_mandatory_evidence(verified, source):
    quote = "A work permit for Germany."
    note = "Confirm whether the candidate can satisfy the work authorization requirement."
    fields = _classify(source, [note], clauses=[_requirement(quote, verified=verified)])
    row = fields["application_requirement_assessments"][0]
    assert fields["application_requirements"] == [note]
    assert row["classification"] == "review_required"
    assert row["source_evidence"] == []


def test_source_language_requirement_not_erased_by_generic_note():
    quote = "Deutsch B2/C1"
    note = "German is recorded as B1, below the JD's B2/C1 requirement."
    fields = _classify(quote, [note], language=[{
        "language": "German", "requirement_type": "required", "extraction_status": "complete",
        "evidence": [{"source_field": "description", "text": quote}],
    }])
    assert fields["application_requirements"] == [note]
    # Source text must be retained for high-confidence German-language claims
    # (language topic recognition is bilingual).
    assert fields["application_requirement_assessments"][0]["source_evidence"][0]["quote"] == quote


def test_objective_mark_is_not_reclassified_even_with_generic_phrase():
    objective = "Confirm work authorization and availability through the application process."
    fields = _classify("No job requirement stated.", [], objective=[objective])
    assert fields["application_requirements"] == [objective]
    assert fields["application_requirement_assessments"][0]["reason"] == "objective_prerequisite_confirmation"


def test_explicit_application_material_instruction_not_omitted_if_validator_silent():
    quote = "Please send us your complete application documents, including your CV and relevant certificates."
    fields = _classify(quote, [])
    assert len(fields["application_requirements"]) == 1
    assert "relevant certificates" in fields["application_requirements"][0]
    assessment = fields["application_requirement_assessments"][0]
    assert assessment["classification"] == "source_required_review"
    assert assessment["source_evidence"][0]["quote"] in quote


def test_optional_documents_or_missing_description_are_conservative():
    note = "Confirm work authorization and availability through the application process; neither is established by the supplied profile."
    assert _classify("", [note])["application_requirements"] == [note]
    assert not _classify("A cover letter is optional; include a cover letter if applicable.", [])["application_requirements"]


def test_status_rules_for_informational_notes_do_not_override_stretch_or_review():
    fields = _classify("Analyze data.", ["No degree grade is recorded. Do not invent one."])
    assert not fields["application_requirements"]
    for fit, status, expected in (
        ("stretch", "generated", "stretch"),
        ("strong", "review_required", "manual_required"),
        ("strong", "failed", "none"),
    ):
        assert _cv_review_state(
            fit_classification=fit, generation_status=status,
            has_content=True, has_application_requirements=False,
        ) == expected


def test_conditional_documentary_proof_without_source_request_is_informational():
    note = (
        "The profile records an ongoing M.Sc. in Operations Research and Business Analytics. "
        "Any enrollment proof requested by the employer must be provided separately; "
        "the CV alone does not establish documentary proof."
    )
    fields = _classify("Current university study is desirable.", [note])
    assert fields["application_requirements"] == []
    assert fields["application_informational_warnings"] == [note]
    with_required_document = _classify("Please provide a current enrollment certificate.", [note])
    assert note in with_required_document["application_requirements"]
    assert not with_required_document["application_informational_warnings"]


def test_optional_or_negated_quote_is_not_mislabeled_as_mandatory():
    quote = "Work permit"
    note = "Confirm whether the candidate can satisfy the work authorization requirement."
    for source in ("Preferred: Work permit", "Work permit is not required"):
        fields = _classify(source, [note], clauses=[_requirement(quote)])
        item = fields["application_requirement_assessments"][0]
        assert item["classification"] == "review_required"
        assert not item["source_evidence"]


def test_verified_explicit_source_quote_types_an_unfamiliar_skill_gap():
    quote = "Practical XQuery development experience."
    note = "The supplied profile does not establish XQuery. Source requirement: " + quote
    fields = _classify(quote, [note], clauses=[_requirement(quote, occurrence="skill-1")])
    item = fields["application_requirement_assessments"][0]
    assert item["classification"] == "source_required_review"
    assert item["source_evidence"] == [{"quote": quote, "occurrence_id": "skill-1"}]
    unverifiable = _classify("General data duties.", [note], clauses=[_requirement(quote)])
    assert unverifiable["application_requirements"] == [note]
    assert unverifiable["application_requirement_assessments"][0]["classification"] == "review_required"

@pytest.mark.parametrize("quote", [
    "Deutschkenntnisse auf C1-Niveau",
    "Englischkenntnisse auf B2-Niveau",
    "Mindestens Niveau C1",
])
def test_language_advisory_cannot_clear_a_verified_cefr_requirement(quote):
    note = (
        "German is recorded as B1 and rendered as “German (intermediate),” which is an honest display. "
        "Assess whether that level meets the employer’s needs; the JD does not specify a German-level threshold."
    )
    fields = _classify(quote, [note], clauses=[_requirement(quote)])
    assert fields["application_requirements"] == [note]
    assert fields["application_informational_warnings"] == []
    assessment = fields["application_requirement_assessments"][0]
    assert assessment["classification"] == "source_required_review"
    assert assessment["source_evidence"] == [{"quote": quote, "occurrence_id": "r1"}]


def test_language_metadata_blocks_advisory_clearance_even_without_keyword():
    note = "German is not established by the profile; verify these separately."
    quote = "Ability to communicate effectively"
    fields = _classify(quote, [note], language=[{
        "language": "German", "requirement_type": "required", "extraction_status": "complete",
        "evidence": [{"source_field": "description", "text": quote}],
    }])
    assert fields["application_requirements"] == [note]
    assert not fields["application_informational_warnings"]


@pytest.mark.parametrize("note", [
    "The profile records an ongoing Master's degree but lacks Python experience. Any enrollment proof requested by the employer must be provided separately; the CV alone does not establish documentary proof.",
    "Provide enrollment proof if requested. The CV records an ongoing Master's degree but lacks Python experience but does not itself establish documentary proof of enrollment.",
    "Provide enrollment proof if requested. The CV’s current Master's degree but lacks Python experience entry is supported by the profile, but enrollment-document evidence is not supplied here.",
])
def test_enrollment_advisory_with_embedded_material_gap_still_requires_review(note):
    quote = "Python experience is required."
    fields = _classify(quote, [note], clauses=[_requirement(quote)])
    assert fields["application_requirements"] == [note]
    assert not fields["application_informational_warnings"]


@pytest.mark.parametrize("note", [
    "Provide enrollment proof if requested. The CV records an ongoing M.Sc. in Operations Research but does not itself establish documentary proof of enrollment.",
    "Provide enrollment proof if requested. The CV’s current Master's degree in Business Analytics entry is supported by the profile, but enrollment-document evidence is not supplied here.",
])
def test_fixed_enrollment_advisory_with_degree_label_remains_informational(note):
    fields = _classify("Analyze data.", [note])
    assert not fields["application_requirements"]
    assert fields["application_informational_warnings"] == [note]


@pytest.mark.parametrize("source", [
    "Please submit a cover letter. Portfolio optional.",
    "Please submit a cover letter; a portfolio is optional.",
    "A portfolio is optional. Please submit a cover letter.",
    "Please submit a cover letter if applicable; submit relevant certificates.",
])
def test_required_document_request_survives_separate_optional_clause(source):
    fields = _classify(source, [])
    assert len(fields["application_requirements"]) == 1
    item = fields["application_requirement_assessments"][0]
    assert item["classification"] == "source_required_review"
    expected = "relevant certificates" if "certificates" in source else "cover letter"
    assert expected in item["source_evidence"][0]["quote"]


@pytest.mark.parametrize("source", [
    "Please submit a cover letter if applicable.",
    "Optional: provide an enrollment certificate.",
    "Please provide a current transcript if requested.",
])
def test_optional_modifier_in_document_clause_does_not_create_requirement(source):
    assert not _classify(source, [])["application_requirements"]


@pytest.mark.parametrize("quote,note", [
    ("Applicants must be legally entitled to work in Germany.", "Work authorization is not established by the supplied profile."),
    ("The applicant must be able to commence work on 1 January.", "Availability is not established by the supplied profile."),
    ("A copy of your university registration is compulsory.", "Enrollment documentation is not established by the supplied profile."),
    ("Applicants must possess a qualification that allows professional activity.", "Work authorization is not established by the supplied profile."),
    ("Work permit and immediate commitment to joining the team next Monday are compulsory.", "Availability is not established by the supplied profile."),
])
def test_generic_unconfirmed_prerequisite_cannot_clear_verified_or_unclassified_source(quote, note):
    fields = _classify(quote, [note], clauses=[_requirement(quote, clause_type="employment_constraint")])
    assert fields["application_requirements"] == [note]
    assert not fields["application_informational_warnings"]
    assert _cv_review_state(fit_classification="strong", generation_status="generated", has_content=True,
                            has_application_requirements=bool(fields["application_requirements"])) == "manual_required"


def test_unrelated_verified_skill_does_not_turn_routine_advisory_into_hold():
    quote = "Python programming experience is required."
    note = "Work authorization and availability are not established in the supplied profile."
    fields = _classify(quote, [note], clauses=[_requirement(quote, clause_type="required_skill")])
    assert fields["application_informational_warnings"] == [note]
    assert not fields["application_requirements"]


def test_raw_posting_view_can_preserve_prerequisite_missing_from_cleaned_view():
    note = "Work authorization is not established by the supplied profile."
    job = {"description_cleaned": "Support analytics.", "description": "Applicants must be legally entitled to work in Germany."}
    fields = application_requirement_fields(assess_application_requirements(job, [note]))
    assert fields["application_requirements"] == [note]


@pytest.mark.parametrize("quote", [
    "Please do not include a cover letter.",
    "Never submit a current transcript.",
    "Do not upload your degree certificates.",
    "Please submit a cover letter only if shortlisted.",
    "Prepare employer materials including cover letters.",
])
def test_negated_conditional_and_duty_text_does_not_invent_document_request(quote):
    fields = _classify(quote, [])
    assert fields["application_requirements"] == []
    assert fields["application_requirement_assessments"] == []


def test_negative_source_context_disqualifies_partial_positive_span():
    quote = "include a cover letter"
    note = "Confirm the application materials required. Source requirement: " + quote
    fields = _classify("Please do not include a cover letter.", [note], clauses=[_requirement(quote)])
    assert fields["application_requirement_assessments"][0]["classification"] == "review_required"
    assert not fields["application_requirement_assessments"][0]["source_evidence"]


@pytest.mark.parametrize("source,required,optional", [
    ("Please submit relevant certificates, but a cover letter is optional.", "Please submit relevant certificates", "cover letter"),
    ("A cover letter is optional, but please submit a current transcript.", "please submit a current transcript.", "cover letter"),
    ("Please do not include a cover letter, but attach your current transcript.", "attach your current transcript.", "cover letter"),
])
def test_mixed_document_requirement_scope_retains_full_positive_clause(source, required, optional):
    first = _classify(source, [])
    assert len(first["application_requirements"]) == 1
    assessment = first["application_requirement_assessments"][0]
    assert assessment["source_evidence"] == [{"quote": required, "occurrence_id": ""}]
    assert optional not in assessment["source_evidence"][0]["quote"]
    assert _classify(source, first["application_requirements"] + first["application_informational_warnings"]) == first


@pytest.mark.parametrize("source,required", [
    ("Please submit relevant certificates and a cover letter is optional.", "Please submit relevant certificates"),
    ("Please do not include a cover letter but submit a current transcript.", "submit a current transcript."),
])
def test_scope_without_comma_still_preserves_independent_document_instruction(source, required):
    item = _classify(source, [])["application_requirement_assessments"][0]
    assert item["source_evidence"] == [{"quote": required, "occurrence_id": ""}]


def test_unverified_cited_requirement_is_not_a_generic_advisory():
    note = "Work authorization is not established by the supplied profile. Source requirement: work authorization."
    fields = _classify("Analyze data.", [note])
    assert fields["application_requirements"] == [note]


def _vague_language(quote="sicheres Deutsch", name="German"):
    return {
        "language": name, "expected_level": "unspecified", "qualitative_level": "confident",
        "requirement_type": "required", "extraction_status": "complete",
        "evidence": [{"source_field": "description", "text": quote}],
    }


def test_cited_vague_language_is_ranking_advice_not_submission_hold():
    from fitcv.application_clearance import update_application_warnings

    quote = "sicheres Deutsch"
    source = (
        "Kommunikation: Du kommunizierst klar und freundlich, fragst nach und bringst "
        "sicheres Deutsch und gutes Englisch mit\n"
        "Weitere Anforderungen: Kenntnisse in Tabellenkalkulation"
    )
    note = (
        "The CV records German as intermediate, while the posting asks for confident German. "
        "The supplied information does not establish whether the recorded level meets "
        "the employer's criterion; this is an application prerequisite, not a CV wording defect. "
        'Source requirement: "sicheres Deutsch"'
    )
    other = "The supplied profile does not establish spreadsheet experience."
    job = {"description_cleaned": source,
           "language_requirements": [_vague_language(quote), _vague_language("gutes Englisch", "English")]}
    rows = assess_application_requirements(job, [note, other])
    fields = application_requirement_fields(rows)
    assert fields["application_requirements"] == [other]
    assert len(fields["application_informational_warnings"]) == 1
    assessment = rows[0]
    assert assessment["classification"] == "informational"
    assert assessment["reason"] == "ranking_only_qualitative_language"
    assert assessment["source_evidence"] == [{"quote": quote, "occurrence_id": ""}]
    assert assessment["reported_message"] == note
    assert "ranking fit consideration" in assessment["message"]
    assert note not in update_application_warnings([note, other], rows)
    # Reuse of the already-rendered informational message stays informational.
    reused = assess_application_requirements(job, [assessment["message"]])
    assert reused[0]["classification"] == "informational"
    assert reused[0]["message"] == assessment["message"]
    assert _cv_review_state(fit_classification="strong", generation_status="generated", has_content=True,
                            has_application_requirements=bool(application_requirement_fields(reused)["application_requirements"])) == "approved"


@pytest.mark.parametrize("source,note,language", [
    ("Qualifications:\n- Good German skills.", "The CV records German as intermediate. Source requirement: Good German skills",
     _vague_language("Good German skills")),
    ("Qualifications:\n- Sicheres Deutsch.", "The CV records German as intermediate. Source requirement: Sicheres Deutsch",
     _vague_language("Sicheres Deutsch")),
])
def test_simple_vague_language_advisories_stay_informational(source, note, language):
    fields = _classify(source, [note], language=[language])
    assert not fields["application_requirements"]
    assert fields["application_requirement_assessments"][0]["reason"] == "ranking_only_qualitative_language"


@pytest.mark.parametrize("source,note", [
    ("sicheres Deutsch und Python", "German is recorded as intermediate. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch B2", "German is recorded as intermediate. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch\nC1", "German is recorded as intermediate. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch mit Sprachzertifikat", "German is recorded as intermediate. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch", "German proficiency and Python experience are not established. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch", "German proficiency and work authorization are not established. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch", "German proficiency and a driving license are not established. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch", "German proficiency is not established by the profile; verify these separately."),
    ("sicheres Deutsch", "The CV claims fluent German but the level is intermediate. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch", "German B1 is rendered as C1. Source requirement: sicheres Deutsch"),
    ("sicheres Deutsch\nLevel: C1", "German is recorded as intermediate. Source requirement: sicheres Deutsch"),
])
def test_vague_language_never_waives_mixed_explicit_or_unattested_notes(source, note):
    fields = _classify(source, [note], language=[_vague_language()])
    assert fields["application_requirements"] == [note]
    assert not fields["application_informational_warnings"]


def test_vague_language_qualifier_not_waived_if_raw_source_has_explicit_level():
    note = "German is recorded as intermediate. Source requirement: sicheres Deutsch"
    job = {"description_cleaned": "sicheres Deutsch", "raw_description": "sicheres Deutsch C1",
           "language_requirements": [_vague_language()]}
    fields = application_requirement_fields(assess_application_requirements(job, [note]))
    assert fields["application_requirements"] == [note]


@pytest.mark.parametrize("source", [
    "Bitte bewirb dich online und lade deinen Lebenslauf sowie relevante Bewerbungsunterlagen hoch.",
    "Bitte lade deinen Lebenslauf und weitere Bewerbungsunterlagen hoch.",
    "Bitte lade deine Zeugnisse hoch.",
    "Laden Sie bitte Ihre Zeugnisse hoch.",
])
def test_german_separable_upload_with_additional_material_is_review_only(source):
    fields = _classify(source, [])
    assert len(fields["application_requirements"]) == 1
    row = fields["application_requirement_assessments"][0]
    assert row["reason"] == "explicit_application_document_instruction"
    assert row["classification"] == "source_required_review"
    assert row["source_evidence"][0]["quote"] == source
    # The note cites what is actually requested, not an invented document.
    assert row["message"] == "Confirm the application materials requested in the posting. Source requirement: " + source
    assert _cv_review_state(fit_classification="strong", generation_status="generated", has_content=True,
                            has_application_requirements=True) == "manual_required"


@pytest.mark.parametrize("source", [
    "Bitte bewirb dich online und lade deinen Lebenslauf hoch.",
    "Bitte lade deinen Lebenslauf und relevante Bewerbungsunterlagen hoch, falls vorhanden.",
    "Bitte lade keine weiteren Bewerbungsunterlagen hoch.",
    "Lade Zeugnisse der Bewerber in das interne System hoch.",
    "In dieser Position lädst du Bewerbungsunterlagen von Kunden hoch.",
])
def test_german_upload_does_not_invent_additional_documents(source):
    fields = _classify(source, [])
    assert not fields["application_requirements"]
