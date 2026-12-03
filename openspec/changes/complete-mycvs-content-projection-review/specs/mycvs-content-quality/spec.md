## ADDED Requirements

### Requirement: Project descriptions contain grounded substance
A Project description SHALL communicate purpose, problem, or value using canonical project evidence or grounded generated prose. A title, URL, or identity-only variant SHALL be treated as missing content both before canonical merge and at serialization. When evidence is sparse, output SHALL omit unsupported prose and record a diagnostic; it SHALL NOT enforce arbitrary sentence-length or word-count gates.

#### Scenario: Title-only overview allows grounded fallback
- **WHEN** a canonical Project overview matches its project name after case, whitespace, and punctuation normalization
- **THEN** composition treats it as missing, promotes substantive canonical project-context evidence if available, otherwise accepts grounded generated prose, and never renders the title as a description

#### Scenario: Sparse Project evidence remains safe
- **WHEN** canonical and generated content contain no supported substantive description
- **THEN** output does not invent a description and records an item-level diagnostic without failing unrelated Projects or jobs

#### Scenario: Both serializer paths suppress identity-only descriptions
- **WHEN** a Project overview repeats its title, including title-plus-subtitle or punctuation/case variants, and serialization uses either composition-backed or compatibility path
- **THEN** neither path renders that value as a standalone description, while meaningful grounded overviews remain visible

#### Scenario: Render validation checks the description position
- **WHEN** the structured Project has a meaningful composed overview
- **THEN** rendered-Markdown validation verifies a non-identity paragraph between Project metadata and bullets, without accepting a title or bullet elsewhere in the Project block as the paragraph

#### Scenario: Sparse Project has no supported description
- **WHEN** no canonical context, business value, or grounded generated overview supports a description
- **THEN** the description is omitted with an item-level diagnostic; no lexical quality gate, extra generation stage, or unrelated-item failure is introduced

### Requirement: Project tags are atomic and relevant
The generator SHALL select up to three distinct display tags using approved claims, selected skills, and job relevance signals. Display normalization SHALL strip category prefixes, split grouped labels where safe, deduplicate case-insensitively, preserve meaningful tokens such as `CI/CD`, and normalize known technical capitalization. Full canonical project stack SHALL remain intact.

#### Scenario: Relevant tags outrank raw stack order
- **WHEN** a Project has more than three candidate tags and job-linked approved evidence distinguishes relevance
- **THEN** the most relevant distinct atomic tags are displayed, with stable source order as tie-breaker and no loss to canonical stack

#### Scenario: Grouped stack is normalized safely
- **WHEN** source tags contain category prefixes or grouped delimiters
- **THEN** display tags are atomic and human-readable while acronyms and punctuation-bearing technologies remain intact

### Requirement: Certificate Focus uses certificate-scoped evidence
A certificate `Focus:` line SHALL use supported canonical `focus_topics` or an explicit legacy `Focus:` line in that certificate's own details. Generic details, unsupported evidence kinds, and certificate names SHALL NOT be interpreted as topics. Available grounded topics SHALL render without requiring an arbitrary minimum; missing topics SHALL be diagnosed without fabrication.

#### Scenario: Canonical Focus survives projection
- **WHEN** a certificate contains supported canonical `focus_topics` or an explicit legacy `Focus:` line
- **THEN** projection and composition preserve distinct topics and the serializer renders them under that certificate

#### Scenario: Unrelated evidence is excluded
- **WHEN** a certificate has no supported Focus evidence but has generic details or a descriptive name
- **THEN** no Focus topics are inferred from those fields

### Requirement: Duplicate Certificates are suppressed by stable identity
Projection SHALL suppress repeated records for the same credential while retaining distinct credentials and issuances. Similar names alone SHALL NOT establish identity.

#### Scenario: Duplicate credential records render once
- **WHEN** canonical input contains duplicate records with the same credential ID and issuer/issue date, or identical normalized record evidence when no credential ID exists
- **THEN** the credential is rendered once while records with different credentials, issue dates, or expiry dates remain distinct

### Requirement: Selected Experience is presented chronologically
After relevance selection and backfill, Experience records SHALL be ordered newest-first using supported date fields, with stable selection order when dates cannot be parsed.

#### Scenario: Selected roles use reverse chronology
- **WHEN** selected Experience records have parseable start dates
- **THEN** the newest role appears first without changing which records passed relevance selection

### Requirement: Existing writer supports grounded Project-description compression
The existing CV-writing request SHALL permit concise CV-specific rewrites of canonical Project descriptions while preserving supported meaning. Composition SHALL NOT freeze nonempty source wording, mutate canonical profile evidence, or require verbatim source text in rendered output.

#### Scenario: Longer canonical description is concisely rewritten
- **WHEN** canonical evidence contains a meaningful Project description and the existing writer returns a shorter grounded description
- **THEN** composition uses the CV-specific wording while canonical profile data remains unchanged

#### Scenario: Grounded paraphrase passes positional validation
- **WHEN** a rendered Project has a substantive paraphrase that differs from canonical wording and appears between its metadata and bullets
- **THEN** validation accepts the description without requiring a literal source-text match

### Requirement: Editorial targets guide writing without becoming hard gates
The existing CV-writing request SHALL prioritize relevant evidence, concise wording, and non-duplicative Project descriptions and bullets. Word and sentence targets SHALL guide generation but SHALL NOT alone reject an otherwise usable item or abort unrelated items.

#### Scenario: Project description targets guide generation
- **WHEN** the existing writer generates a Project description
- **THEN** its request guides it toward one or two sentences and fewer than 25 words, without a new count-based acceptance gate or provider call

#### Scenario: Document budget guides prioritization
- **WHEN** the existing writer prepares a complete CV
- **THEN** its request targets approximately 580 words and prioritizes relevant evidence and reduced redundancy without failing solely on word-count deviation

#### Scenario: Editorial failure stays item-scoped
- **WHEN** one item's writing or validation attempt fails
- **THEN** the canonical retry policy governs that item and unrelated items continue; only a shared/global failure may abort the stage or run

### Requirement: Project descriptions do not repeat Project bullets
A rendered Project description SHALL not restate a Project bullet. Composition SHALL use the existing grounded description path to produce distinct purpose/value wording when evidence supports it; otherwise it SHALL omit the redundant description and record an item-level advisory without failing unrelated records.

#### Scenario: Duplicate description is replaced with distinct grounded prose
- **WHEN** a composed Project description repeats a bullet after conservative normalization and distinct canonical context or existing grounded composition is available
- **THEN** the rendered description communicates supported purpose/value without repeating the bullet text

#### Scenario: Sparse Project does not fabricate a description
- **WHEN** the only available description duplicates a bullet and no distinct supporting evidence exists
- **THEN** the redundant description is omitted with an item-level diagnostic and the Project remains processable

### Requirement: Certificate Focus can use linked typed evidence
Certificate Focus SHALL preserve explicit canonical topics and may select additional topics only from already-admitted typed evidence linked to that certificate. Topics SHALL be deduplicated and relevance-ranked, with a display maximum of six; fewer than three SHALL remain valid when fewer are grounded. Certificate names and generic unlinked details SHALL NOT be used to infer topics.

#### Scenario: Linked certificate evidence supplies Focus topics
- **WHEN** explicit Focus topics are absent but schema-supported evidence is explicitly linked to the certificate
- **THEN** relevant grounded topics may be projected under that certificate without creating unsupported evidence kinds or a new provider stage

#### Scenario: Sparse linked topics remain advisory
- **WHEN** fewer than three supported topics exist for a certificate
- **THEN** available topics render and no missing-topic minimum causes CV failure

### Requirement: Experience clarifiers preserve identity and evidence provenance
The official role title SHALL remain unchanged. A functional clarifier MAY be displayed when explicit canonical data or a composition proposal is supported by authorized evidence references belonging to the same experience record. Missing or unsupported clarifiers SHALL be omitted without failing the CV.

#### Scenario: Generated clarifier is grounded to its role
- **WHEN** composition proposes a clarifier with evidence references authorized for that experience record
- **THEN** the clarifier is displayed after the unchanged official title

#### Scenario: Unsupported clarifier is omitted
- **WHEN** a proposed clarifier has no valid authorized support reference for that role
- **THEN** only the official title is displayed and the item remains processable


### Requirement: CV narrative uses one resolved output language
The CV composition pipeline SHALL resolve narrative output language from an explicit application-language requirement when present, otherwise from the primary language of substantive job-description text, and apply that language consistently to generated narrative and accepted fallback content. Official names and recognized technical terminology MAY retain their established forms. Equivalent localized numeric representations SHALL preserve the factual claim during evidence checks.

#### Scenario: Explicit application language takes precedence
- **WHEN** an application requirement explicitly specifies CV language
- **THEN** the resolved language is used for generated narrative regardless of other language signals in the job description

#### Scenario: Job description determines language by default
- **WHEN** no explicit CV language is supplied and substantive job-description text has a detectable primary language
- **THEN** the pipeline resolves that language once and passes it through writing, normalization, and validation

#### Scenario: Localized numeric representation does not restore source prose
- **WHEN** a grounded rewrite preserves a source metric using an equivalent locale-specific representation
- **THEN** evidence validation accepts the equivalent claim and does not replace the localized sentence with canonical prose in another language

### Requirement: Evidence selection and bullet composition preserve relevant facts
Experience and Project composition SHALL prioritize job-relevant, supported evidence; preserve supported quantitative claims; and avoid duplicate or low-value repetition. Rewriting, reordering, or compression SHALL retain traceability to evidence for the same record. Editorial targets remain guidance, not hard style gates.

#### Scenario: Cross-language equivalent evidence ranks comparably
- **WHEN** candidate evidence and job requirements express equivalent concepts in German and English
- **THEN** existing retrieval/ranking selects relevant evidence without systematic penalty solely from language mismatch

#### Scenario: Reordered bullets retain evidence linkage
- **WHEN** generated role bullets reorder or compress canonical achievements
- **THEN** each accepted bullet remains grounded in evidence belonging to that role, quantitative claims remain supported, and repeated achievements are removed where safely identifiable

#### Scenario: Sparse evidence does not trigger fabrication
- **WHEN** relevant evidence is insufficient to fill editorial targets
- **THEN** composition emits only supported content and uses existing item-scoped diagnostics and retry behavior

### Requirement: Technical terminology has consistent presentation
Presentation SHALL use the existing terminology normalization capability consistently across Project tags, Skills, certificate Focus, and generated narrative where safe. It SHALL preserve canonical source values and intentional or unknown casing when no recognized display form exists.

#### Scenario: Known technical term is normalized consistently
- **WHEN** the same recognized term appears in structured labels and narrative
- **THEN** its approved display casing is consistent without mutating canonical evidence

### Requirement: Certificate Focus survives grounded production composition
Certificate Focus topics SHALL be selected before truncation from explicit canonical topics and already-admitted typed evidence linked to the same certificate, ordered by relevance to the job, and capped at six. Lack of evidence SHALL result in fewer or no topics, never inferred content.

#### Scenario: Relevant linked topics outrank unrelated topics
- **WHEN** a certificate has more than six grounded topics and job-relevance signals distinguish them
- **THEN** the most relevant distinct topics appear, with stable order for ties

#### Scenario: No topics are inferred from certificate name
- **WHEN** explicit and linked typed Focus evidence is absent
- **THEN** no Focus topic is fabricated from the certificate name or generic details
