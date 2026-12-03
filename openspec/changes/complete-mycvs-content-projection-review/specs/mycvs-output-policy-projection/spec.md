## ADDED Requirements

### Requirement: Display labels and language order are deterministic
myCVs display SHALL normalize known technology and skill names to standard capitalization and use configured language labels/order without mutating canonical profile values. Functional title clarifiers and optional GPA, grading-scale, and thesis details SHALL appear only when supported by canonical evidence and enabled by policy. When a displayed GPA has a supported grading scale, the scale SHALL be displayed with it; missing values SHALL NOT be inferred.

#### Scenario: Language presentation is configured and profile-safe
- **WHEN** language display preferences are configured
- **THEN** visible labels follow configured order and mapping while stored canonical values remain unchanged; unmapped languages retain their source label and proficiency

#### Scenario: Optional details remain evidence-backed
- **WHEN** a role has a supported functional clarifier or education record has supported GPA, grading-scale, or thesis data and policy enables that field
- **THEN** each supported detail is displayed, a supported grading scale accompanies a displayed GPA, and missing details are omitted without inference
