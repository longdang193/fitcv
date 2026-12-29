"""A bounded model-facing proof packet; the full diagnostics remain in saved artifacts."""
from __future__ import annotations

import json
from typing import Any

# Byte guard, not a provider-specific token estimate. An oversized proof is a
# technical failure, not an invitation to silently discard qualification gaps.
MAX_CV_PROMPT_BYTES = 640 * 1024

_DIAGNOSTIC_KEYS = frozenset({
    "coverage_fingerprints", "semantic_alignment", "scoring_context",
    "channel_scores", "channel_subscores", "channel_rationales", "selection_score",
})


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _group_evidence_findings(value: list[Any]) -> list[Any]:
    grouped: dict[str, dict[str, Any]] = {}
    result: list[Any] = []
    for item in value:
        if not isinstance(item, dict) or not item.get("evidence_id") or "evidence_ids" in item:
            result.append(_compact(item))
            continue
        # All facts are identical apart from evidence ID. Preserve every ID and
        # distinguish contradiction/qualifier failure from unknown and support.
        fields = {k: _compact(v) for k, v in item.items() if k != "evidence_id"}
        key = json.dumps(fields, sort_keys=True, ensure_ascii=False, default=str)
        if key not in grouped:
            grouped[key] = {**fields, "evidence_ids": []}
            result.append(grouped[key])
        grouped[key]["evidence_ids"].append(item["evidence_id"])
    return result


def _compact_manifest(value: dict[str, Any]) -> dict[str, Any]:
    # Fingerprints/display rows are audit material. Missing evidence revision
    # or hash must remain visible as an integrity limitation, with exact refs.
    output = {k: _compact(v) for k, v in value.items() if k not in {"display_references", "invalid_references"}}
    invalid = value.get("invalid_references")
    if isinstance(invalid, list):
        output["invalid_reference_count"] = len(invalid)
        output["invalid_references"] = _group_evidence_findings([
            {k: v for k, v in item.items() if k != "index"} if isinstance(item, dict) else item
            for item in invalid
        ])
    return output


def _compact(value: Any) -> Any:
    if isinstance(value, list):
        return [_compact(item) for item in value]
    if not isinstance(value, dict):
        return value
    output: dict[str, Any] = {}
    for key, item in value.items():
        if key in _DIAGNOSTIC_KEYS:
            continue
        if key == "evidence_manifest" and isinstance(item, dict):
            output[key] = _compact_manifest(item)
        elif key in {"evidence_findings", "requirement_coverage", "qualifiers"} and isinstance(item, list):
            output[key] = _group_evidence_findings(item)
        elif key in {"name", "business_value"} and item == value.get("text"):
            continue
        else:
            output[key] = _compact(item)
    return output


def cv_prompt_proof_packet(
    evidence: Any, selection_summary: Any, requirement_context: Any,
) -> tuple[Any, Any, Any]:
    """Deduplicate copies, not distinct findings; keep source claims unchanged."""
    compact_evidence = _compact(evidence)
    compact_summary = _compact(selection_summary)
    context = _compact(requirement_context)
    if not isinstance(context, dict):
        return compact_evidence, compact_summary, context
    gap = context.get("gap_summary")
    if isinstance(gap, dict) and "clause_coverage" in context and gap.get("clause_coverage") == context["clause_coverage"]:
        gap.pop("clause_coverage", None)
    coverage = context.get("clause_coverage")
    if isinstance(gap, dict) and isinstance(coverage, dict):
        by_occurrence: dict[str, tuple[str, Any]] = {}
        ambiguous: set[str] = set()
        for collection in ("states", "compound_diagnostics"):
            for row in coverage.get(collection) or []:
                if isinstance(row, dict) and row.get("occurrence_id"):
                    occurrence = str(row["occurrence_id"])
                    if occurrence in by_occurrence:
                        ambiguous.add(occurrence)
                    by_occurrence[occurrence] = (collection, row)
        for kind in ("confirmed_gaps", "confirmed_unknowns"):
            if not isinstance(gap.get(kind), list):
                continue
            for index, row in enumerate(gap[kind]):
                if not isinstance(row, dict):
                    continue
                occurrence = str(row.get("occurrence_id") or "")
                item = by_occurrence.get(occurrence)
                if item and occurrence not in ambiguous and item[1] == row:
                    # Preserve explicit gap membership and reference the exact
                    # identical coverage state, rather than copying all findings.
                    gap[kind][index] = {"occurrence_id": occurrence,
                        "coverage_ref": f"clause_coverage.{item[0]}"}
    grounding = context.get("analysis_grounding")
    if isinstance(grounding, dict):
        # Only strip byte-for-byte equivalent model-facing fields. Keep an
        # independently differing grounding payload, even when it costs more.
        for key in ("evidence_payload", "evidence_used"):
            if key in grounding and grounding[key] == compact_evidence:
                grounding.pop(key)
        if grounding.get("evidence_selection_summary") == compact_summary:
            grounding.pop("evidence_selection_summary", None)
        for key in tuple(grounding):
            if key in context and grounding[key] == context[key]:
                grounding.pop(key)
        if not grounding:
            context.pop("analysis_grounding", None)
    # Preserve semantic retrieval health separately from repeated job-wide match
    # traces attached to individual rows. These states aren't positive proof.
    if isinstance(evidence, list):
        health = []
        for item in evidence:
            alignment = item.get("semantic_alignment") if isinstance(item, dict) else None
            if isinstance(alignment, dict):
                status = {k: alignment[k] for k in ("enabled", "requested_enabled", "disabled_reason", "refreshable_degradation") if k in alignment}
                if status and status not in health:
                    health.append(status)
        if health:
            context["semantic_retrieval_health"] = health
    return compact_evidence, compact_summary, context


def compact_cv_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Intern repeated evidence-reference lists, preserving every exact reference.

    This is only the prompt representation. The renderer and checks still use
    the immutable canonical profile. No qualification is synthesized or omitted.
    """
    from collections import Counter

    counts: Counter[tuple[str, ...]] = Counter()

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            refs = value.get("evidence_refs")
            if isinstance(refs, list) and len(refs) > 1 and all(isinstance(item, str) for item in refs):
                counts[tuple(refs)] += 1
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(profile)
    groups = {refs: f"refs_{index}" for index, refs in enumerate(
        (refs for refs, count in counts.items() if count > 1), 1
    )}
    if not groups or "evidence_ref_groups" in profile:
        return profile

    def project(value: Any) -> Any:
        if isinstance(value, list):
            return [project(child) for child in value]
        if not isinstance(value, dict):
            return value
        result = {key: project(child) for key, child in value.items()}
        refs = value.get("evidence_refs")
        if isinstance(refs, list) and all(isinstance(item, str) for item in refs) and tuple(refs) in groups:
            if "evidence_refs_group" not in result:
                result.pop("evidence_refs", None)
                result["evidence_refs_group"] = groups[tuple(refs)]
        return result

    result = project(profile)
    result["evidence_ref_groups"] = {key: list(refs) for refs, key in groups.items()}
    return result
