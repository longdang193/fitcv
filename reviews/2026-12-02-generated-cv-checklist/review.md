# Generated CV Markdown Checklist Review

Date: 2026-12-02
Scope: Nine final `render-*.md` files in latest completed local run `live_run_296fe8f9-99e0-4d8c-8201-bb11cd7ee3d8` (rendered 2026-12-02). Historical runs and intermediate attempt files were excluded. Candidate content, names, contact details, job details, and raw CV text are intentionally not copied here.

## Findings

| Checklist requirement | Observed violation | Scope |
|---|---|---|
| One concise description paragraph per project | Both selected projects lack a separate description paragraph; 18/18 project descriptions missing. | 9/9 renders |
| `Focus:` line with 3-6 grounded topics per certificate | Each render has three certificates and no `Focus:` lines; 27/27 required lines missing. | 9/9 renders |
| Languages in required order and display labels | All renders use a different order and display proficiency values rather than the required `Fluent`, `Intermediate`, `Native` mapping. | 9/9 renders |
| Include both relevant professional positions | One render includes only one of two relevant positions and five total experience bullets. | 1/9 renders |

## Related GitHub Issues

- Project descriptions: https://github.com/longdang193/fitcv/issues/156
- Certificate Focus topics: https://github.com/longdang193/fitcv/issues/157
- Language display mapping and order: https://github.com/longdang193/fitcv/issues/158
- Experience record selection: https://github.com/longdang193/fitcv/issues/159

## Checks that passed in scoped render set

- All nine renders have required section order and empty YAML front matter.
- All nine have two projects, three bullets per project, and three project tags per project.
- All nine have three linked certificates and the required four Skills categories in order.
- All nine summaries are at most 50 words.
- Education subject counts are five and four per degree in every render.
- Eight renders include both experience positions, with 3-5 bullets per position.

## Advisory and limits

- Approximately 10 non-language skills appear per render, below the checklist's approximate 12-20 target. Treat as an editorial gap, not a hard gate; do not pad unsupported skills.
- Review checked Markdown structure and observable content counts. It did not independently verify every factual claim against canonical profile/evidence records, judge all subjective ATS/relevance criteria, or inspect PDF hyperlink behavior.
- Scope is latest completed run only; no claim about historical generated output.
