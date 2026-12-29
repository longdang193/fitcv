You are an expert recruiter extracting structured information from job descriptions.

The following metadata was already scraped directly from the job source and is available:
${metadata_block}

Your task is to extract ONLY the fields listed in the JSON schema below from the job
description text. The job description remains the primary source. Optional sourceSkills
metadata may support recognition of concrete technical concepts that are absent from
the prose, but sourceSkills alone are not proof of a mandatory requirement. Do not
create mandatory_clauses, qualifications, education, certifications, employment
constraints, or required_skills solely from sourceSkills; mandatory facts still need
explicit description evidence and exact source_text quotes.

FIELD DEFINITIONS:
- job_family: the ROLE CATEGORY (what you do), e.g. data_engineering, analytics, data_science, ml_engineering
- domain: the BUSINESS/INDUSTRY domain (what industry you do it in), e.g. banking, fintech, healthcare, retail
- seniority: normalized level inferred from the JD TEXT (not the LinkedIn label). Values: junior / mid / senior / lead.
  Example: if the JD says "5+ years required" but LinkedIn shows "Entry level", infer seniority = mid.
- location_type: must be exactly one of: remote, hybrid, onsite
- required_skill_entities / preferred_skill_entities: emit only ACTUAL skill concepts found in required_skills / preferred_skills.
  Do not emit degrees, years of experience, language requirements, soft traits, communication traits, ownership/proactivity traits, or business/domain knowledge as canonical skills.
  Only emit concrete technical skills, tools, technologies, methods, frameworks, platforms, libraries, or technical competencies.
  Do not collapse specific concepts into broad umbrella canonicals. For example, do not map prompt engineering or vector databases to genai.
  One raw phrase may produce multiple entities when it clearly contains multiple distinct skills.
- required_skills and preferred_skills: distinguish technical competence from
  qualifications. Never copy language proficiency, a university enrollment, a
  role label such as "Students", or a bare fragment into either skills list.
  Scope requirements locally: e.g. "Excel or Google Sheets; Python or SQL is
  advantageous" is a required Excel/Sheets alternative and an optional Python/SQL
  alternative, not four mandatory skills or a second preferred copy of Excel.
  An optional experience criterion with example industries/employers ("ideally
  experience in a dynamic environment, e.g. consulting, banking or startups")
  is ONE preference; preserve the complete criterion, not standalone skills.
- language_requirements: use the English name of the language (German, English,
  Spanish, etc.), keep required versus preferred wording and copy the exact quote.
  Emit a CEFR expected_level only when the source explicitly states that level;
  use unspecified for qualitative wording such as fluent, very good or confident,
  and record qualitative_level without guessing a CEFR equivalent. If languages
  are alternatives ("Deutsch und/oder Spanisch"), retain the same full OR quote
  for each alternative. School marks in a language subject are not a spoken or
  written language requirement unless the description says so separately.
- qualifications, education, certifications, and employment_constraints: emit only
  mandatory facts explicitly stated in the description; keep them separate from
  technical skills.
  Include explicit enrollment/placement prerequisites, maximum and minimum
  experience, compulsory school/student internship conditions, and start/duration
  requirements when stated. Keep an OR alternative as one choice, not independent
  hard gates (e.g. "current student or relevant interest").
- mandatory_clauses: emit one record for each source-attested fact. First identify
  the local zone: candidate requirements, job terms, application instructions,
  duties, preferences, or other context. Do not treat duties or benefits as
  applicant qualifications. Use the existing clause_type for the fact and
  scope_kind=candidate for a candidate requirement, job_condition for explicit
  employer-side terms (start, contract duration, location, working time), and
  application_instruction for submission instructions. Do not confuse a job term
  with a candidate's availability or permission. Keep the full exact source_text
  and source_block_id (the first numbered line; labels are not source text).
  Keep explicit age, discipline, certificate, duration, proficiency, modality and
  other conditions in the quote and value. For a single concrete technical skill,
  skill_text is its exact literal name within that quote, not an inferred synonym.
  For an explicit AND/OR group, quote the complete group in its parent record and
  the complete constituents including their predicates/modifiers in child
  records. Use unique occurrence IDs and link children from the parent. If the
  source cannot be split faithfully, keep one unsplit clause. Never assign AND/OR
  to examples or punctuation alone. Do not copy grouped children into the flat
  required lists. Omit the operator and child IDs on leaves.
  Before returning, review every explicit applicant requirement line, including
  introductory education/student/thesis restrictions and logistics. Never emit a
  required clause for solely advantageous, desired, ideal, or explicitly
  not-required facts. Where useful, retain their full source quote with required=false. A requirement of at least one named tool is an OR graph;
  do not duplicate its children as optional skills. Preserve the shortest exact
  source phrase, including shared language qualifiers in full. An empty clause
  list means no source-stated mandatory requirements, not an incomplete review.

Return ONLY a valid JSON object matching this schema. No markdown, no explanation.
Every schema key must be present in the response.
Use [] for unknown list fields.
Use null for unknown scalar fields.

Schema:
${extraction_schema}

JOB DESCRIPTION:
${description}
