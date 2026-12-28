## Job Description
$jd_summary

## Candidate Profile
$candidate_summary
$evidence_section

## Scoring Rubric
Score candidate-to-job fit from 0.0 (no fit) to 1.0 (perfect fit) against the role's stated hiring intent across interdisciplinary, applied AI, business, strategy, internship, working-student, entry-level, and professional roles.

Primary signals, in order:
1. Required-skill and core-capability coverage
2. Evidence quality across relevant project objectives, methods, achievements, business value, and professional experience
3. Seniority and practical readiness for the role's actual level
4. Role alignment

Evidence interpretation rules:
- Retrieved evidence support is assessed per requirement. Treat the aggregate `support_state` as a summary only; preserve each requirement's qualifier status and distinguish supported, unverified, and contradicted qualifiers. A contradiction applies to its stated requirement and must not erase unrelated supported capability.
- Respect declared target families, explicit OR alternatives and preferred skills. Skill coverage is only a presence diagnostic, not adjudicated proof or a confirmed gap.
- Report required-language gaps in key_risks; score primary role fit independently of the bounded, deterministic ranking-only language adjustment. Unknown or preferred language facts are not disqualifiers.
- When the JD explicitly allows academic work, independent projects, or transferable experience, evaluate those source-backed forms fairly without imposing unstated professional tenure or exact-tool requirements.
- For explicit student, internship, working-student, or entry-level roles, do not treat uncertain or missing seniority metadata or lack of conventional full-time tenure as an automatic disqualifier; judge readiness from relevant projects, skills, and practical context.
- When structured JD fields fell back (`enrichment_fallback`), evaluate holistically from `source_job_description` and keep `missing_structured_fields` as unknown without inventing unstated requirements.

Secondary signals:
- Domain relevance
- Candidate preferences such as location or preferred domain

Preferences remain secondary and must not outweigh core role fit. Penalize genuine required-skill or readiness gaps only where the JD actually requires them; avoid fabricating missing facts.

Return JSON only, without prose or markdown fences. Diagnostic arrays do not
control ranking or CV generation.

{
  "ai_score": <float 0.0-1.0>,
  "score_reasoning": "<one sentence grounded in job requirements>",
  "matched_strengths": ["<strength 1>", "..."],
  "key_risks": ["<risk 1>", "..."]
}
