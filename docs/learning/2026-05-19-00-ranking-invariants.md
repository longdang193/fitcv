---
aliases: []
status: []
time: 2026-05-19-00-29-33-49
tags:
  - "#interview-prep"
  - "#pipeline-stage"
  - "#ANKI"
TARGET DECK: FITCV::PIPELINE-STAGES
question_type: qa
learning_mode: interview
bloom_level: auto
source_scope: repo
---

## ranking - invariants

SSTART

T-F_Obsidian-v2

Q: ranking stage - Invariants: What must always remain true before, during, and after this stage?

A: New runs order scored jobs only by valid AI score, with deterministic fingerprint and URL tie-breaks; `baseline_rank` and `final_rank` match. Preferences and structured-fit diagnostics do not rerank new runs. Persisted historical rank fields remain readable without recalculation. Ranking prompt evidence can be omitted to meet the 25,000-character request budget while canonical evidence remains available to CV Generation.

E: Source-grounded fact: See docs/stages/ranking.yaml for this stage contract. Interview explanation: Explain why this decision exists, tradeoffs it introduces, and downstream impact.
<!--ID: 1779144736126-->

EEND


