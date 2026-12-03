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
