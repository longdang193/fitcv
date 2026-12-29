# Source-attested extraction experiment

**Status: opt-in, not the default enrichment contract.** The current production
prompt remains `enrich.extraction.v1`.

For an isolated evaluation run, select the existing prompt configuration:

```yaml
prompts:
  enrich:
    extraction:
      prompt_id: enrich.extraction.source_attested.v2
```

The existing enrichment request contains numbered source blocks. The numbers
identify quotation starts; the original description and absolute character
offsets are unchanged. Repeated quotes cannot be guessed from the first hit.
Exact standalone claims receive a deterministic occurrence ID when the model
omits one. Compound children must remain within their parent source span;
ambiguous connector/scope claims are not promoted.

The optional `scope_kind` and `skill_text` fields are extraction hints, not
candidate proof. The typed structural assessor links literal, source-attested
skills to the existing candidate evidence index. A broader experience or
proficiency statement remains partial unless independently evidenced. Explicit
job-side terms preserve unknown candidate availability. Language remains
ranking-only. Omitted blocks in recognized candidate zones are advisory and
available through the existing bounded ranking review channel; they never
create a mandatory claim, a hard eligibility gate, a retry, or another AI call.

## Evaluation, 2026-12-29

Read-only frozen replay: 342 raw jobs, 335 unique, 324 enriched, 302 passed
screening, 50 selected. Existing source-grounding counts and the saved shortlist
membership were preserved (the previously fixed screening regression remains
excluded). No extra provider calls in the replay.

The existing configured extraction model was evaluated on 16 archived job
descriptions and then six follow-up cases, with one request per case. Because
these are repeated stochastic extractions against stored previous responses,
they are not a randomized model comparison.

| Measure | 16 saved baseline | 16 experimental |
|---|---:|---:|
| Verified top-level source clauses | 85 | 100 |
| Supported core requirements | 4 | 9 |
| Partial core requirements | 0 | 1 |
| Unknown core requirements | 112 / 116 | 135 / 145 |
| Explicit job conditions separated | 0 | 4 |
| Screened pass | 16 | 16 |

Follow-up (six): verified top-level clauses 28 to 41; unknown core
requirements 40/42 to 55/56; screening passes 6 to 6. The model still omitted
entire source lines in some cases. Therefore enable only for explicit
evaluation, not production by default. Improve completeness and the
source-backed projection contract before considering activation. Keep
unknowns visible and do not infer an unsupported qualification.

The experiment needs no new runtime library or provider stage.
