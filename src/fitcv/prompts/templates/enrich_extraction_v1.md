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
- qualifications, education, certifications, and employment_constraints: emit only
  mandatory facts explicitly stated in the description; keep them separate from
  technical skills.
- mandatory_clauses: emit one record for every mandatory fact, including required
  skills, qualifications, education, certifications, language requirements, and
  employment constraints. Copy a short exact source_text quote; never invent a
  fact or quote. For an explicit AND/OR group, quote the complete group in its parent
  record and quote each alternative or conjunct in a separate child record. Use
  unique occurrence IDs and link the children from the parent. Do not copy those
  grouped children into the flat required lists. Omit the operator and child IDs on leaves.

Return ONLY a valid JSON object matching this schema. No markdown, no explanation.
Every schema key must be present in the response.
Use [] for unknown list fields.
Use null for unknown scalar fields.

Schema:
${extraction_schema}

JOB DESCRIPTION:
${description}
