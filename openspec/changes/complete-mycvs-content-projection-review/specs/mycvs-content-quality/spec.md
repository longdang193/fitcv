## ADDED Requirements

### Requirement: myCVs strategy always uses pinned converter
When the configured renderer strategy is `mycvs_v1`, PDF generation SHALL use the release-pinned bundled myCVs converter without an environment opt-in. Missing or mismatched renderer assets SHALL fail PDF generation and SHALL NOT fall back to Pandoc/XeLaTeX.

#### Scenario: myCVs strategy selects bundled renderer by default
- **WHEN** `cv.renderer.strategy` is `mycvs_v1` and no renderer override is provided
- **THEN** FitCV selects the bundled converter, stylesheet, and fonts and records myCVs renderer identity

#### Scenario: invalid myCVs release fails closed
- **WHEN** the myCVs release manifest is missing, invalid, or does not match selected converter assets
- **THEN** PDF generation fails with renderer diagnostics and does not invoke native Pandoc/XeLaTeX

#### Scenario: PDF failure retains accepted Markdown
- **WHEN** accepted myCVs Markdown cannot be converted to PDF for one job
- **THEN** FitCV persists the Markdown with `pdf_failed` status and renderer diagnostics, exposes the Markdown for review/download, and continues independent jobs without substituting another renderer

### Requirement: Project descriptions contain grounded substance
A Project description SHALL communicate grounded purpose, problem, or value. Identity-only descriptions SHALL be omitted, and rendered content SHALL correspond to accepted composition after serialization.

#### Scenario: Title-only overview allows grounded fallback
- **WHEN** a canonical Project overview matches its project name after case, whitespace, and punctuation normalization
- **THEN** composition treats it as missing, promotes substantive canonical project-context evidence if available, otherwise accepts grounded generated prose, and never renders the title as a description

#### Scenario: Descriptive subtitle remains visible
- **WHEN** a title-plus-subtitle overview adds supported purpose, problem, or value beyond identity or location
- **THEN** both serializer paths preserve that substantive description

#### Scenario: Sparse Project evidence remains safe
- **WHEN** canonical and generated content contain no supported substantive description
- **THEN** output does not invent a description and records an item-level diagnostic without failing unrelated Projects or jobs

#### Scenario: Render validation checks accepted composition at the description position
- **WHEN** a Project has an accepted composed overview and is rendered
- **THEN** validation checks the paragraph between metadata and bullets against that composition after known serialization transformations, rejecting unrelated text in that position without requiring canonical source wording verbatim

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

#### Scenario: Display normalization precedes duplicate removal
- **WHEN** distinct source spellings normalize to the same recognized technical display name
- **THEN** the normalized display tag appears once, and source order/relevance determines which occurrence is retained

### Requirement: Certificate Focus uses one certificate-scoped candidate policy
Certificate Focus SHALL use only explicitly supported certificate-scoped sources, deduplicate before relevance ranking, display at most six topics, and preserve canonical evidence. Names and generic details SHALL NOT be interpreted as topics.

#### Scenario: Any allowed source supplies certificate Focus
- **WHEN** a certificate has supported canonical topics, an explicit legacy Focus line, or admitted typed evidence linked to that certificate
- **THEN** distinct supported topics from all available allowed sources are eligible for projection under that certificate

#### Scenario: Mixed sources rank before six-topic cap
- **WHEN** allowed canonical, legacy, and linked-evidence sources together contain more than six distinct topics
- **THEN** the six most job-relevant topics display, with stable source order for relevance ties, and canonical evidence remains unchanged

#### Scenario: Unrelated or untyped evidence is excluded
- **WHEN** a certificate has no allowed Focus evidence but has generic details, unsupported evidence kinds, or a descriptive name
- **THEN** no Focus topic is inferred from those fields

#### Scenario: Sparse linked topics remain advisory
- **WHEN** fewer than three allowed topics exist for a certificate
- **THEN** available topics render and no minimum causes CV failure

### Requirement: Clarifier generation preserves evidence associations
The existing writer contract SHALL request an optional job-relevant functional clarifier when same-role evidence supports one. Its response schema and composition SHALL preserve each proposed claim's evidence references through content-budget projection. Lexical overlap alone SHALL NOT prove factual support.

#### Scenario: Clarifier evidence association survives projection
- **WHEN** content budgeting selects clarifier wording and its supporting evidence
- **THEN** each claim retains its authorized same-role evidence association through composition and validation

### Requirement: Certificate Focus projection follows canonical evidence schema
Projection SHALL read evidence links from the canonical candidate-profile schema and collect every eligible source additively. When records are proven duplicates by the stable-identity requirement, merging SHALL retain the union of their distinct supported Focus topics.

#### Scenario: Canonical linked topics are collected additively
- **WHEN** schema-valid certificate-scoped evidence contains topics alongside explicit canonical or legacy Focus topics
- **THEN** all distinct supported topics are eligible before ranking and the six-topic cap

#### Scenario: Duplicate credential merge preserves Focus evidence
- **WHEN** records for the same credential contain distinct supported Focus topics
- **THEN** the merged record retains all distinct eligible topics before ranking and the six-topic cap

### Requirement: Duplicate Certificates are suppressed by stable identity
Projection SHALL merge certificate records only when stable credential identity and all available issuance identity fields agree. Similar names alone SHALL NOT establish identity. Conflicting credential IDs, issuers, issue dates, expiry dates, or credential URLs SHALL remain separate; when identity is missing or uncertain, use conservative non-merging.

#### Scenario: Only unconflicted duplicate credentials merge
- **WHEN** records have matching credential ID, issuer, issue date, expiry date, and URL, or identical normalized full-record evidence when no credential ID exists
- **THEN** they render once; any conflicting identity field, distinct URL, or uncertainty keeps records separate

### Requirement: Selected Experience is presented chronologically
After relevance selection and backfill, Experience records SHALL be ordered by supported start-date precision: calendar year descending; within a year, complete dates descending before year-only dates; missing or unparseable dates follow dated records in stable selection order. Ties SHALL preserve selection order. Ordering SHALL NOT invent date precision or change selected membership.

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
A rendered Project description SHALL suppress exact or conservatively normalized duplicates of its own Project bullets. Semantic redundancy SHALL be minimized through the existing writer and assessed as editorial checklist guidance, not a semantic similarity gate. Necessary technical terminology MAY recur between tags and narrative. If deterministic duplicate suppression leaves no supported distinct description, omit it with an item-level diagnostic.

#### Scenario: Deterministic duplicate description is replaced or omitted
- **WHEN** a composed Project description exactly or conservatively repeats a bullet
- **THEN** supported distinct context is used if already available; otherwise the duplicate description is omitted with an item-level diagnostic

#### Scenario: Sparse Project does not fabricate a description
- **WHEN** the only available description duplicates a bullet and no distinct supporting evidence exists
- **THEN** the redundant description is omitted with an item-level diagnostic and the Project remains processable

### Requirement: Experience clarifiers preserve identity and evidence provenance
The official role title SHALL remain unchanged. A functional clarifier MAY be displayed only when its support references resolve to authorized evidence belonging to the same experience record AND that evidence substantively supports every material part of the proposed wording. Reference authorization alone SHALL NOT establish factual support. Missing, foreign-role, partially supported, or unsupported clarifiers SHALL be omitted without failing the CV.

#### Scenario: Generated clarifier is grounded to its role
- **WHEN** composition proposes a clarifier with evidence references authorized for that experience record
- **THEN** the clarifier is displayed after the unchanged official title

#### Scenario: Authorized but irrelevant evidence does not support a clarifier
- **WHEN** references resolve to evidence on the correct role but the evidence does not support the proposed function
- **THEN** only the official title is displayed and the item remains processable

#### Scenario: Compound clarifier requires support for every material claim
- **WHEN** a compound clarifier contains both supported and unsupported material claims
- **THEN** the clarifier is omitted unless existing composition safely reduces it to fully supported wording

#### Scenario: Mixed valid and foreign-role references are rejected
- **WHEN** a clarifier cites both same-role evidence and evidence belonging to another role
- **THEN** foreign-role evidence cannot support it; display only if remaining same-role evidence independently supports every material part

#### Scenario: Clarifier evidence association survives projection
- **WHEN** content budgeting selects clarifier wording and its supporting evidence
- **THEN** each claim retains its authorized same-role evidence association through composition and validation

#### Scenario: Supported clarifier renders through either serializer
- **WHEN** an accepted experience includes an evidence-grounded functional clarifier
- **THEN** both compatibility and composition serializers display it after the unchanged official title


### Requirement: CV narrative uses one resolved output language
The CV pipeline SHALL resolve one narrative language by this precedence: explicit user/application request, explicit CV-language instruction in the job description, detectable primary language of substantive job-description text, then deterministic English fallback. It SHALL apply the single resolved language through writing, normalization, and validation. Accepted rewrites SHALL preserve grounded facts; fallback SHALL NOT reintroduce foreign-language prose.

#### Scenario: Explicit application language takes precedence
- **WHEN** an application requirement explicitly specifies CV language
- **THEN** the resolved language is used for generated narrative regardless of other language signals in the job description

#### Scenario: Job description determines language by default
- **WHEN** no higher-precedence explicit language is supplied and substantive job-description text has a detectable primary language
- **THEN** the pipeline resolves that language once and passes it through writing, normalization, and validation

#### Scenario: Conflicting explicit signals use precedence
- **WHEN** user/application request and JD contain conflicting explicit CV-language instructions
- **THEN** the higher-precedence user/application request determines narrative language consistently

#### Scenario: Explicit job-description language instruction precedes language detection
- **WHEN** no user/application language request is supplied and the job description explicitly requests a CV language
- **THEN** the pipeline resolves to the requested language rather than the detected primary language of the job-description text

#### Scenario: Unresolved language uses deterministic fallback
- **WHEN** explicit instructions are absent and substantive JD language is undetectable
- **THEN** narrative uses the defined English fallback without an extra provider stage

#### Scenario: Bilingual job description without a detectable primary language uses fallback
- **WHEN** explicit instructions are absent and substantive job-description text contains multiple languages without a detectable primary language
- **THEN** narrative uses the defined English fallback consistently through writing, normalization, and validation

#### Scenario: Foreign-language fallback is omitted safely
- **WHEN** the available canonical fallback is in another language and no verified localized composition exists
- **THEN** optional content is omitted with an item diagnostic, while required content follows existing item-level failure policy; mixed-language canonical prose is not restored

#### Scenario: Metric equivalence is semantic, not punctuation-only
- **WHEN** a localized rewrite represents a source metric
- **THEN** validation accepts only matching numeric value, unit, scale, currency, direction, and material qualifiers (for example `1,500 users` and `1.500 Nutzer`) and rejects changed values, units, currencies, or claim qualifiers

### Requirement: Evidence selection and bullet composition preserve relevant facts
Experience and Project composition SHALL select job-relevant supported claims and retain same-record evidence traceability. Omitted claims need not be preserved; retained claims SHALL remain materially accurate and SHALL NOT be combined into misleading composites.

#### Scenario: Controlled cross-language fixture preserves relevance
- **WHEN** paired fixtures differ only in German versus English wording for the same job requirement and evidence, alongside clearly irrelevant evidence
- **THEN** relevant supported evidence remains eligible, outranks clearly irrelevant evidence, and retains its same-record traceability in both fixtures, without requiring identical scores across languages

#### Scenario: Requirement extraction handles malformed text and rejects false aliases
- **WHEN** requirement input contains malformed separators or a near-match alias that is not semantically equivalent
- **THEN** extraction preserves separable valid requirements and does not treat the false alias as a match

#### Scenario: Reordered or compressed bullets retain selected claims
- **WHEN** generated role bullets reorder, omit lower-relevance claims, or combine related achievements
- **THEN** every retained claim remains supported by that role's evidence, material quantities remain accurate, and unrelated metrics are not merged into a composite claim

#### Scenario: Sparse evidence does not trigger fabrication
- **WHEN** relevant evidence is insufficient to fill editorial targets
- **THEN** composition emits only supported content and uses existing item-scoped diagnostics and retry behavior

### Requirement: Technical terminology has consistent presentation
Presentation SHALL use the existing terminology normalization capability consistently across Project tags, Skills, certificate Focus, and generated narrative where safe. It SHALL preserve canonical source values and intentional or unknown casing when no recognized display form exists.

#### Scenario: Known technical term is normalized consistently
- **WHEN** the same recognized term appears in structured labels and narrative
- **THEN** its approved display casing is consistent without mutating canonical evidence

### Requirement: Writer selects from authorized evidence within output budgets
The existing writer SHALL receive the authorized evidence pool independently of displayed-item budgets and SHALL choose relevant, supported claims and structured display items within the existing output budgets. Deterministic composition SHALL preserve canonical identities and final structure without requiring source-order or source-wording reproduction.

#### Scenario: Relevant evidence falls outside initial display budget
- **WHEN** authorized same-record evidence contains relevant content beyond the initial displayed-bullet budget
- **THEN** the writer may select it within the output budget, and each emitted claim remains linked to its supporting evidence

#### Scenario: Writer selects structured display items
- **WHEN** authorized Project tags, certificate Focus topics, and Skills are available
- **THEN** the writer may select and order relevant authorized items, while composition rejects arbitrary additions and preserves official identities

### Requirement: Factual safeguards protect retained claims without blocking supported editing
Composition SHALL verify material retained facts and quantities against the evidence associated with each claim. It SHALL permit supported paraphrase, compression, reordering, and omission of irrelevant facts without requiring lexical containment, equal whole-source metric sets, or canonical position. Unsupported material claims SHALL be omitted or handled under existing item-scoped failure policy; stylistic preferences SHALL NOT become new rejection gates.

#### Scenario: Accurate compression omits unrelated metrics
- **WHEN** a rewritten claim preserves a supported outcome but omits an unrelated metric from a longer source bullet
- **THEN** composition accepts the grounded retained claim without requiring every source metric to appear

#### Scenario: Matching citation and number do not authorize a new claim
- **WHEN** generated wording cites valid evidence and repeats a number but changes the supported outcome or relationship
- **THEN** composition does not treat the citation or number alone as proof of the rewritten claim

#### Scenario: Functional qualifier abstracts supported responsibilities
- **WHEN** cited responsibilities jointly support a concise functional description whose words are not literally present in the evidence
- **THEN** the writer may express that abstraction without an all-token lexical containment requirement, while official title remains unchanged

### Requirement: Writer brief supplies role context and authoritative style guidance
The existing writer SHALL receive substantive job context, recruiter priorities where available, authorized evidence, authoritative editorial policy, and an acceptable CV example for style and structure. Examples SHALL NOT authorize facts or claims unrelated to the candidate evidence.

#### Scenario: Example informs presentation only
- **WHEN** the writer uses an example CV to shape structure or style
- **THEN** candidate-specific claims remain grounded only in the candidate's authorized evidence

### Requirement: Display labels preserve technical identity and improve descriptive readability
Display normalization SHALL preserve recognized technical spelling, acronyms, official identities, and intentional casing while applying context-appropriate capitalization to ordinary descriptive labels. Normalization SHALL NOT mutate canonical source values.

#### Scenario: Unknown descriptive tag uses readable casing
- **WHEN** an unrecognized ordinary descriptive Project tag is lowercase
- **THEN** its display form uses context-appropriate capitalization without changing its canonical value


### Requirement: Writer selections survive composition and final structural validation
The composition boundary SHALL resolve writer selections against complete authorized inventories, preserve supported subsets and order, and recover relevant authorized content when a selection is unusable. Validation SHALL enforce authorization and structure without requiring canonical inventory counts or wording.

#### Scenario: Evidence beyond initial display projection survives
- **WHEN** the writer selects an authorized same-record claim outside the initial display projection
- **THEN** composition resolves its evidence reference from the complete inventory and the selected claim can appear in final Markdown within output budgets

#### Scenario: Certificate Focus selection is an authorized subset
- **WHEN** the writer selects one or more authorized Focus topics from the complete inventory
- **THEN** composition preserves that subset without requiring the source topic count and displays no more than six

#### Scenario: Empty or unusable Focus selection recovers relevant topics
- **WHEN** the writer selects no authorized Focus topics while curriculum evidence exists
- **THEN** composition selects the most relevant authorized topics using existing job relevance and does not rely on validator failure to repair the output

#### Scenario: Missing curriculum evidence is diagnosed without invention
- **WHEN** a certificate has no authorized curriculum topics and writer selection is empty or unusable
- **THEN** Focus remains absent and composition records an item-scoped diagnostic without inventing topics

#### Scenario: Writer-selected Skills order is retained
- **WHEN** the writer orders authorized Skills by relevance
- **THEN** composition preserves that order within existing taxonomy and display limits

#### Scenario: Evidence text and references remain stable
- **WHEN** composition resolves multiple ordered evidence references or trims a claim for page fit
- **THEN** original source text and the accepted claim-to-evidence associations remain deterministic and available for validation and audit

### Requirement: Output language follows application intent end to end
The existing generation pipeline SHALL resolve CV language from explicit application-language intent or primary substantive JD language, without treating language proficiency requirements as output-language instructions. The resolved language SHALL govern narrative composition and localized presentation while preserving official identities and recognized technical terminology.

#### Scenario: Proficiency requirement does not override JD language
- **WHEN** a German JD lists English proficiency but does not request an English application
- **THEN** output remains German

#### Scenario: Explicit English CV request overrides German JD prose
- **WHEN** a German JD explicitly requests an English CV
- **THEN** output language is English throughout generated narrative and presentation labels

### Requirement: Factual associations remain attached to retained claims
For each retained rewritten claim, composition SHALL preserve its authorized evidence association and verify enforceable material facts without relying on citation presence, lexical overlap, or numeric equality alone. Supported compression, reordering, and localization SHALL remain allowed; editorial preferences SHALL NOT become new rejection gates.

#### Scenario: Metric association is preserved
- **WHEN** a rewrite repeats a source number but changes its measured object, unit, outcome, or material qualifier
- **THEN** matching numeric value alone does not establish support

#### Scenario: Claim references survive composition and trimming
- **WHEN** composition or page-fit trimming retains a rewritten claim
- **THEN** its stable evidence references remain available for validation and audit

### Requirement: Artifact reuse respects writer and composition contracts
The pipeline SHALL reject reuse of generated artifacts whose writer, composition, or presentation contract fingerprints are incompatible with current behavior while retaining compatible upstream artifacts.

#### Scenario: Changed writer contract invalidates only incompatible descendants
- **WHEN** writer schema or composition behavior changes its contract fingerprint
- **THEN** incompatible generated or presented artifacts are recomputed without discarding compatible upstream analysis and evidence

### Requirement: Project purpose prose stays distinct from achievements
Project descriptions SHALL communicate concise supported purpose, problem, or business value; achievement bullets SHALL carry implementation, evidence, responsibility, and impact. Description length targets SHALL remain editorial guidance, not hard acceptance gates, and fallback composition SHALL NOT replace a supported concise rewrite with longer canonical prose solely due to lexical mismatch.

#### Scenario: Concise supported project description survives composition
- **WHEN** a concise writer description is grounded in authorized project evidence but uses paraphrased or localized wording
- **THEN** composition preserves its supported meaning, keeps implementation achievements in bullets, and does not restore longer source prose based only on vocabulary mismatch

#### Scenario: Evidence-rich experience retains supported achievements
- **WHEN** a substantive role has multiple relevant authorized achievement facts but a writer proposal or downstream filtering would leave the record without meaningful achievement coverage
- **THEN** existing record-level recovery preserves supported information or emits item-scoped loss diagnostics; no fixed bullet count, mandatory metric, or whole-CV rejection gate is introduced

### Requirement: Composition recovers supported content without editorial rejection gates
Composition SHALL preserve supported candidate content when a writer proposal is rejected, unmatched, untranslated, or unusable. It SHALL use existing localized composition or item-repair behavior when possible and record item-scoped incompleteness when safe recovery is unavailable. It SHALL NOT silently present a substantive source record as complete after dropping all supported content, nor reject a whole CV for stylistic sparsity.

#### Scenario: Unusable localized bullets do not silently empty an experience record
- **WHEN** a substantive canonical employment record has supported achievements but all proposed localized bullets are unusable
- **THEN** existing composition/item-repair behavior recovers supported localized achievements when available, otherwise records item-scoped incompleteness without silently treating identity-only output as complete

#### Scenario: Missing or unmatched writer record uses the same language policy
- **WHEN** a canonical Experience or Project record has no unique writer-record match
- **THEN** fallback content follows the same resolved-language and diagnostic policy as matched records, without bypassing localization or silently deleting supported source content

#### Scenario: Later canonical fallback cannot reintroduce untranslated prose
- **WHEN** composition supplies a canonical Project overview or other narrative fallback after writer merging
- **THEN** the fallback follows the resolved language policy or is omitted with an item-scoped diagnostic; no separate fallback path bypasses language handling

### Requirement: Skills selection separates authorization, identity, relevance, and presentation
The existing writer SHALL select among authorized capability identities independently of localized display labels. Composition SHALL resolve writer labels to authorized identities before presentation, preserve intentional omissions and writer order, and recover relevant authorized alternatives only when identity-resolution failure causes unintended sparsity. Display maxima SHALL remain ceilings, not minimum-count gates.

#### Scenario: Localized or synonymous labels resolve to authorized capabilities
- **WHEN** the writer presents an authorized skill using a supported localized or synonymous label
- **THEN** composition resolves the canonical capability identity and renders the label in the resolved application language

#### Scenario: Sparse selection is caused by unresolved identities
- **WHEN** writer selection resolves to an unexpectedly sparse Skills section because authorized labels could not be mapped
- **THEN** composition recovers relevant authorized capabilities using existing relevance order without inventing items or enforcing a minimum count

#### Scenario: Intentional omission remains editorial
- **WHEN** the writer intentionally omits an authorized capability and all selected labels resolve
- **THEN** composition preserves the omission rather than expanding Skills to a fixed target count

### Requirement: Compound JD requirements retain provenance and are assessed by constituent
Requirement extraction SHALL preserve original requirement text and source provenance while separating independently assessable concepts and shared qualifiers where supported. Language, proficiency, written, and oral requirements SHALL remain distinct from technical-skill requirements. Coverage SHALL assess compound constituents independently and SHALL NOT infer complete compound coverage from one constituent alone.

#### Scenario: Compound Office requirement is decomposed without losing source text
- **WHEN** one JD requirement names an Office context, Excel, PowerPoint, and a shared proficiency qualifier
- **THEN** the original requirement remains traceable, each separable capability is assessed independently, and aggregate coverage does not claim full satisfaction from Excel evidence alone

#### Scenario: Language phrase fragment is not promoted to a technical skill
- **WHEN** extraction encounters a fragment such as `Schrift` within a written-language proficiency statement
- **THEN** the language and written/oral qualifier remain part of a language requirement and do not become an unrelated technical-skill gap

### Requirement: Accepted claim provenance contains only resolved applicable evidence
Accepted composition SHALL associate each retained claim with resolved, authorized evidence that actually supports the accepted wording. Duplicate identity, display lookup, and evidence association SHALL use consistent normalized keys while preserving the first accepted display string and deterministic citation order. Unresolved or unused proposed IDs MAY remain in raw writer output or diagnostics but SHALL NOT be represented as accepted provenance.

#### Scenario: Case-variant duplicate bullets merge without failure
- **WHEN** two otherwise duplicate bullet strings differ only by case
- **THEN** composition retains the first accepted display string, merges only applicable resolved references deterministically, and does not raise a lookup error

#### Scenario: Unknown or unused references do not enter accepted provenance
- **WHEN** a proposal contains valid and unknown references, or falls back to only one of several cited source statements
- **THEN** accepted provenance includes only resolved, applicable supporting references while diagnostics may retain the original proposal references

### Requirement: Final audit distinguishes authorization from displayed output
CV audit metadata SHALL distinguish authorized candidates, writer proposals, accepted composition, final displayed selections, and omitted content with item-scoped reasons. Planned or authorized inventories SHALL NOT be represented as if every item appeared in final Markdown or PDF.

#### Scenario: Writer selection and final display differ
- **WHEN** composition omits or recovers Skills, Focus topics, tags, or claims
- **THEN** persisted audit records the actual accepted and displayed selections plus applicable omission/recovery reasons without overwriting the original authorization inventory


### Requirement: Composition preserves supported meaning without lexical subset gating
Composition SHALL preserve factual boundaries, metric associations, responsibility scope, and authorized evidence for retained claims. Supported paraphrase, compression, and localization SHALL be allowed. Lexical containment or shared vocabulary alone SHALL NOT decide meaning or support. Unsafe recovery SHALL produce item-scoped diagnostics and preserve item-level failure isolation.

#### Scenario: Supported paraphrase and localization are retained
- **WHEN** proposed wording is a supported paraphrase or translation whose factual subject, action, scope, quantities, and outcomes remain grounded in authorized evidence
- **THEN** composition accepts the wording even when it is not a lexical subset of source prose

#### Scenario: Same vocabulary does not prove unsupported content
- **WHEN** proposed wording repeats source terms but changes responsibility, scope, metric association, or outcome beyond the cited evidence
- **THEN** composition rejects or repairs the unsupported claim and records an item-scoped reason

#### Scenario: Safe localized recovery is unavailable
- **WHEN** a record's candidate text is filtered or rejected and authorized evidence cannot safely support localized recovery
- **THEN** composition records the omitted item and reason without silently presenting an identity-only record as complete or failing unrelated records
