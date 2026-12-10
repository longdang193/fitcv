## ADDED Requirements

### Requirement: Display labels and language order are deterministic
myCVs display SHALL normalize known technology and skill names to standard capitalization and use configured language labels/order without mutating canonical profile values. Functional title clarifiers and optional GPA, grading-scale, and thesis details SHALL appear only when supported by canonical evidence and enabled by policy. When a displayed GPA has a supported grading scale, the scale SHALL be displayed with it; missing values SHALL NOT be inferred.

#### Scenario: Language presentation is configured and profile-safe
- **WHEN** language display preferences are configured
- **THEN** visible labels follow configured order and mapping while stored canonical values remain unchanged; unmapped languages retain their source label and proficiency

#### Scenario: Optional details remain evidence-backed
- **WHEN** a role has a supported functional clarifier or education record has supported GPA, grading-scale, or thesis data and policy enables that field
- **THEN** each supported detail is displayed, a supported grading scale accompanies a displayed GPA, and missing details are omitted without inference

### Requirement: Education details preserve separate presentation lines
When policy enables supported education details, `Relevant subjects`, `GPA` with supported grading scale, and `Thesis` SHALL remain separate display lines through compatibility serialization, composition serialization, text normalization, and PDF rendering. Structured fields own these values; display formatting SHALL NOT reconstruct or infer them from flattened prose.

#### Scenario: Education details survive both serializers
- **WHEN** an education record has supported subjects, GPA/grading scale, and thesis data
- **THEN** each enabled detail appears on its own rendered line in both serializer paths after normalization

#### Scenario: Missing education facts remain omitted
- **WHEN** one or more education fields lack canonical support or are disabled by policy
- **THEN** unsupported details are omitted without disturbing line separation of supported fields

### Requirement: Technical display names and Skills categories are canonicalized conservatively
Project tags, Skills, and certificate Focus topics SHALL use shared presentation-only terminology normalization for known technical names while preserving unknown and intentionally mixed-case labels. The canonical Skills group label SHALL be `Tools & Frameworks`; legacy `Tools` inputs MAY be accepted as aliases but SHALL render with the canonical label. Canonical source values SHALL remain unchanged.

#### Scenario: Lowercase technical terms receive recognized display casing
- **WHEN** a known technical term enters through project tags, Skills, or certificate Focus in lowercase or mixed case
- **THEN** the standard recruiter-facing display name is rendered without changing its canonical source value

#### Scenario: Unknown casing is preserved safely
- **WHEN** a term is not in the curated terminology set and is not safely normalizable
- **THEN** its source display is preserved rather than applying unconditional title casing

#### Scenario: Legacy Skills category maps to canonical label
- **WHEN** source Skills data uses `Tools` or `tools & frameworks`
- **THEN** output uses exactly `Tools & Frameworks` and validators/fixtures accept that canonical category


### Requirement: Recruiter-facing content follows one application language and job relevance
Composition SHALL use one resolved application language for headings, dates, education, qualifiers, projects, Focus, and Skills while preserving official identities and technical terms. Relevance SHALL use JD context, recruiter priorities, authorized evidence, curriculum, policy, and style-only examples; examples SHALL NOT authorize facts. Preserve compound-requirement provenance and assess constituents separately; keep language fragments out of technical skills.

#### Scenario: German application localizes narrative presentation
- **WHEN** the resolved application language is German and source evidence supports the displayed content
- **THEN** headings, dates, education details, qualifiers, project prose, Focus, and Skills labels use German presentation while official names and recognized technical terms remain intact

#### Scenario: Job relevance does not expand authorized facts
- **WHEN** writer selection uses job requirements, recruiter priorities, curriculum, policy, and style examples
- **THEN** displayed claims remain limited to authorized evidence and style examples contribute no factual claims

#### Scenario: Compound and language requirements retain correct identities
- **WHEN** analysis encounters a compound requirement with shared qualifiers or a written/oral language phrase
- **THEN** source wording/provenance remains traceable, constituents are assessed separately, qualifiers apply to relevant constituents, and language fragments are not emitted as technical skills
