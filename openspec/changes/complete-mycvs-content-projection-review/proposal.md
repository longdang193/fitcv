# Proposal

## Why

Reviews of commits `1ba4c32b061d8276c6e2cdf08a45805477ad0836` and `3eaf495a0ec882b1dd8f4053a16b366c38f165d9` found remaining myCVs output defects: project identity labels can pass as descriptions, meaningful canonical descriptions cannot be shortened for the CV, project tags and certificate Focus can be lost or poorly presented, and A4 one-page output lacks passing real-data proof. Close these gaps while preserving grounded facts, canonical profile data, and independent item processing.

## What Changes

- Treat title-only project overviews as missing during canonical merge and serialization; promote substantive canonical project-context evidence before grounded generated prose.
- Let the existing CV writer concisely rewrite meaningful canonical project descriptions and avoid repeating project tags or bullets; retain writing targets as prompt guidance, not hard validation thresholds.
- Rank and normalize up to three atomic project display tags using approved claims, selected skills, and job relevance while preserving full canonical stack.
- Project only certificate-scoped, schema-supported Focus evidence; never infer topics from certificate names or generic details, and suppress duplicate canonical certificate records without merging distinct credentials.
- Make native PDF paper size explicitly A4 and keep failed one-page/checklist evidence open until matching artifact identity passes.
- Preserve supported presentation rules for Experience chronology, functional title clarifiers, configured language ordering/labels, and optional GPA, grading-scale, and thesis details without inference.
- Keep item-scoped failures isolated and existing retry policy authoritative; do not add provider calls, stages, taxonomy services, repair loops, or subjective length gates.

## Capabilities

### New Capabilities
- None.

### Modified Capabilities
- `mycvs-content-quality`: Complete grounded content projection and acceptance behavior already introduced by the prior content-quality change.
- `mycvs-output-policy-projection`: Keep display normalization and canonical evidence projection consistent with existing output policy.
- `mycvs-output-artifact-integrity`: Require explicit A4 renderer identity and successful matching render evidence before marking one-page acceptance complete.

## Impact

- Likely code/tests: existing CV writer prompt, `src/fitcv/cv_generator.py`, canonical candidate/evidence projection, native renderer configuration, focused CV tests, and OpenSpec acceptance artifacts.
- No new retry framework or shared failure coupling. No unrelated/untracked files included.
- The reviewed change's fixed 10-skill cap remains unchanged because review materials conflict on that policy.
