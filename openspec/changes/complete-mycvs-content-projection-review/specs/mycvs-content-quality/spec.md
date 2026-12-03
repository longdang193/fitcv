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
