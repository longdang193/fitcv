## ADDED Requirements

### Requirement: Per-record content budgets use grounded evidence
The generator SHALL target 3-5 Experience bullets and 2-3 Project bullets per record, plus one concise Project description and up to three relevant grounded technologies. It SHALL allocate supported minima per record before optional content and never fabricate missing content.

#### Scenario: Evidence-rich records meet individual budgets
- **WHEN** selected Experience and Project records contain enough distinct relevant evidence
- **THEN** each record meets its per-record bullet range, and each Project has one concise description and 2-3 relevant technologies

#### Scenario: Sparse evidence does not cause fabrication
- **WHEN** a selected record has fewer supported claims or technologies than its target
- **THEN** the generator preserves supported content and records a diagnostic naming the record and unmet target

### Requirement: Project selection prefers the strongest bounded set
The generator SHALL select at most three Projects, prefer two when relevant support is weak, and include a third only when it has distinct relevant evidence.

#### Scenario: Weak support uses two-project fallback
- **WHEN** at least two canonical Projects exist but none has direct job-specific claims
- **THEN** the two strongest transferable Projects are selected without selecting a third solely to fill the maximum

### Requirement: Composition preserves grounded record content
Composition SHALL preserve selected canonical records. Claim matching SHALL prioritize rather than exclude otherwise relevant canonical Experience records. Existing relevance ranking MAY backfill relevant unmatched positions within capacity; exactly two positions are not required, and irrelevant history SHALL NOT be added.

#### Scenario: Partial claim coverage retains relevant experience
- **WHEN** claims match one of multiple relevant canonical Experience records and the section budget has capacity
- **THEN** the matched record ranks first and other relevant records may be backfilled, while irrelevant records remain excluded

### Requirement: Project descriptions use grounded generated prose
A generated Project description MAY fill a matched canonical record's missing overview only when grounded in canonical project content. An existing canonical overview SHALL remain authoritative.

#### Scenario: Generated Project description fills missing overview
- **WHEN** a matched canonical Project has no overview and generated prose contains a grounded description
- **THEN** composition preserves the canonical record and adds the generated description; when canonical overview exists, it remains unchanged

### Requirement: Rewritten claims preserve quantitative evidence
The generator SHALL associate rewritten claims with record-level evidence and SHALL NOT introduce unsupported numeric values, percentages, currencies, quantities, units, dates, or factual identifiers. Token overlap alone SHALL NOT establish factual support.

#### Scenario: Unsupported metric is rejected
- **WHEN** canonical evidence says `50+` concepts and generated prose changes the quantity to `80`
- **THEN** the rewrite is rejected or replaced with grounded canonical wording and a record-level diagnostic

#### Scenario: Relevant metric is preserved
- **WHEN** generated prose paraphrases a canonical claim containing a relevant metric
- **THEN** the rendered claim preserves an equivalent supported metric, or records why the fact was omitted under a content budget

### Requirement: Certificate count and Focus are bounded
The output SHALL include no more than three Certificates. Each certificate SHALL have a Markdown-linked name when a validated URL exists. Render up to six distinct, relevant, evidence-grounded topics in a `Focus:` line, aiming for three or more when source data supports them; preserve fewer grounded topics rather than suppressing them or inventing additional topics. Missing data SHALL be diagnosed, not invented.

#### Scenario: Eligible certificates render bounded Focus topics
- **WHEN** more than three eligible certificates each have at least six grounded focus topics
- **THEN** at most three are rendered and each has a linked name and a Focus line with no more than six distinct topics

#### Scenario: Certificate data is incomplete
- **WHEN** a certificate lacks a validated URL or has fewer than three grounded focus topics
- **THEN** no URL or topic is fabricated; any available grounded topics remain visible and diagnostics report only the missing fields; existing evidence policy determines eligibility

### Requirement: Language presentation is deterministic and profile-safe
The generator SHALL format displayed languages as `Language (Proficiency)` when proficiency is supported, apply only configured display labels and preferred ordering, and preserve canonical profile values. Unconfigured languages SHALL retain grounded proficiency and stable source order; missing languages or proficiency SHALL NOT be manufactured.

#### Scenario: Configured language labels and order render without profile mutation
- **WHEN** configured presentation labels and preferred order apply to selected canonical language records
- **THEN** Markdown uses those labels and order while stored canonical names and proficiency values remain unchanged

#### Scenario: Unconfigured or sparse language records remain factual
- **WHEN** a language has no configured display mapping or has no supported proficiency
- **THEN** its canonical value or name-only form is retained in stable order, with no fabricated language or proficiency

### Requirement: Final validation enforces contract across all paths
One shared check SHALL validate final structured content and visible Markdown during generation, repair, replay, serialization, and page-fit. It SHALL check per-record budgets, Project description and technology bounds, certificate count and Focus, supported language proficiency syntax, and exact ordered Skills labels. It SHALL identify affected records and distinguish data shortages from structural violations.

#### Scenario: Alternate paths cannot bypass validation
- **WHEN** local repair or replay produces invalid Skills labels or underfilled records with sufficient evidence
- **THEN** the shared check reports the affected records and violations

#### Scenario: Page-fit preserves supported content floors
- **WHEN** an initially compliant CV exceeds page fit and records have enough evidence
- **THEN** trimming preserves at least three Experience bullets and two Project bullets per record, removes optional content first, and reports unresolved page fit if needed

#### Scenario: Configuration cannot bypass mandatory bounds
- **WHEN** current-policy configuration requests excessive Projects or Certificates, disables required fallback, or sets incompatible budgets
- **THEN** effective policy stays within contract bounds and emits diagnostics for conflicting settings

#### Scenario: Missing language proficiency remains truthful
- **WHEN** a language lacks supported proficiency data
- **THEN** the generator does not invent a level and reports a missing-proficiency diagnostic

### Requirement: Education projection remains concise and relevant
The generator SHALL present no more than five relevant subjects per degree, prioritizing job relevance and preserving source order for ties.

#### Scenario: Long subject lists are capped
- **WHEN** a degree has more than five supported relevant subjects
- **THEN** at most five are displayed in relevance order without changing canonical education data

### Requirement: Production-path tests cover content quality
Deterministic tests SHALL exercise planning, provider normalization, canonical composition, validation, repair/replay, and page-fit without live provider calls. Fixtures SHALL cover supported budgets, metric preservation, concise Project metadata, certificate Focus, and sparse-data diagnostics.

#### Scenario: Fixture rejects weak or unsupported output
- **WHEN** the production fixture receives evidence-rich, sparse, and conflicting generated claims
- **THEN** tests assert contract bounds, unsupported-metric rejection, and diagnostics without fabricated content
