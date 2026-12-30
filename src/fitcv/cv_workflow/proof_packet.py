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


def _group_occurrence_links(value: list[Any]) -> list[Any]:
    """Group identical evidence facts across occurrence links, not across decisions.

    An occurrence link is a relation; all non-link fields (including integrity
    hashes, provenance, reviewed state, qualifiers and contradiction) remain
    exact. Unknown or differently shaped entries retain their original form.
    """
    grouped: dict[str, dict[str, Any]] = {}
    result: list[Any] = []
    for item in value:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("occurrence_id"), str)
            or not item["occurrence_id"]
            or not isinstance(item.get("evidence_id"), str)
            or not item["evidence_id"]
            or "occurrence_links" in item
            or "occurrence_ids" in item
            or "occurrence_ids_group" in item
            or "requirement_ids_equal_occurrence_ids" in item
            or ("requirement_id" in item and not isinstance(item["requirement_id"], str))
        ):
            result.append(_compact(item))
            continue
        fields = {k: _compact(v) for k, v in item.items() if k not in {"occurrence_id", "requirement_id"}}
        has_requirement = "requirement_id" in item
        same_requirement = has_requirement and item["requirement_id"] == item["occurrence_id"]
        # Keep distinct requirement identities paired instead of introducing a
        # cartesian product. Missing IDs and equal IDs are not interchangeable.
        mode = "same" if same_requirement else "paired" if has_requirement else "occurrence"
        key = json.dumps([mode, fields], ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
        if key not in grouped:
            link_key = "occurrence_links" if mode == "paired" else "occurrence_ids"
            row = {**fields, link_key: []}
            if mode == "same":
                row["requirement_ids_equal_occurrence_ids"] = True
            grouped[key] = row
            result.append(row)
        row = grouped[key]
        if mode == "paired":
            row["occurrence_links"].append({"occurrence_id": item["occurrence_id"], "requirement_id": item["requirement_id"]})
        else:
            row["occurrence_ids"].append(item["occurrence_id"])
    # A singleton need not incur a new representation or instruction burden.
    # Preserve the grouped representation only if it can save repeated facts.
    grouped_row_ids = {id(row) for row in grouped.values()}
    for index, row in enumerate(result):
        if not isinstance(row, dict):
            continue
        if id(row) not in grouped_row_ids:
            continue
        if "occurrence_ids" in row and len(row["occurrence_ids"]) == 1:
            row = dict(row)
            row["occurrence_id"] = row.pop("occurrence_ids")[0]
            if row.pop("requirement_ids_equal_occurrence_ids", False):
                row["requirement_id"] = row["occurrence_id"]
            result[index] = row
        elif "occurrence_links" in row and len(row["occurrence_links"]) == 1:
            row = dict(row)
            row.update(row.pop("occurrence_links")[0])
            result[index] = row
    return result


def _compact_manifest(value: dict[str, Any]) -> dict[str, Any]:
    # Fingerprints/display rows are audit material. Missing evidence revision
    # or hash must remain visible as an integrity limitation, with exact refs.
    output = {k: _compact(v) for k, v in value.items() if k not in {"display_references", "invalid_references", "references"}}
    if "references" in value:
        references = value["references"]
        output["references"] = _group_occurrence_links(references) if isinstance(references, list) else _compact(references)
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
        elif key == "requirement_coverage" and isinstance(item, list):
            # Choose the smaller lossless axis: dense evidence-per-occurrence
            # and occurrence-per-evidence workloads have different shapes.
            by_occurrence = _group_occurrence_links(item)
            by_evidence = _group_evidence_findings(item)
            output[key] = min((by_occurrence, by_evidence), key=lambda rows: len(compact_json(rows).encode("utf-8")))
        elif key in {"evidence_findings", "qualifiers"} and isinstance(item, list):
            output[key] = _group_evidence_findings(item)
        elif key in {"name", "business_value"} and item == value.get("text"):
            continue
        else:
            output[key] = _compact(item)
    return output


def _intern_context_id_lists(context: dict[str, Any]) -> dict[str, Any]:
    """Intern repeated exact long ID lists; preserve identity, order, and multiplicity."""
    from collections import Counter

    fields = ("evidence_ids", "occurrence_ids")
    counts: Counter[tuple[str, ...]] = Counter()

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if (
                    key in fields
                    and f"{key}_group" not in value
                    and isinstance(child, list)
                    and len(child) >= 8
                    and all(isinstance(item, str) for item in child)
                ):
                    counts[tuple(child)] += 1
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    if "proof_id_groups" in context:
        return context
    collect(context)
    groups = {ids: f"ids_{number}" for number, ids in enumerate(
        (ids for ids, count in counts.items() if count > 1), 1
    )}
    if not groups:
        return context

    def project(value: Any) -> Any:
        if isinstance(value, list):
            return [project(child) for child in value]
        if not isinstance(value, dict):
            return value
        result = {key: project(child) for key, child in value.items()}
        for key in fields:
            ids = value.get(key)
            if (
                isinstance(ids, list)
                and all(isinstance(item, str) for item in ids)
                and tuple(ids) in groups
                and f"{key}_group" not in result
            ):
                result.pop(key)
                result[f"{key}_group"] = groups[tuple(ids)]
        return result

    packed = project(context)
    packed["proof_id_groups"] = {group: list(ids) for ids, group in groups.items()}
    return packed



def _intern_evidence_row_fields(evidence: Any, context: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Share exact repeated values in evidence rows, without sharing proof decisions.

    Keep each evidence identity, all unique fields, and its own qualifier and
    contradiction decisions inline. The dictionary contains the original values
    (not nested references), so each link resolves independently.
    """
    from collections import Counter

    fields = ("skills", "responsibility_themes", "domain_tags", "source_refs",
              "source_ref", "support_fragments")
    if (not isinstance(evidence, list) or "evidence_field_groups" in context
            or any(isinstance(row, dict) and "field_groups" in row for row in evidence)):
        return evidence, context
    counts: Counter[tuple[str, str]] = Counter()
    for row in evidence:
        if isinstance(row, dict):
            for field in fields:
                if field in row:
                    value = compact_json(row[field])
                    if len(value.encode("utf-8")) >= 100:
                        counts[field, value] += 1
    groups = {}
    table = {}
    for (field, value), count in counts.items():
        key = f"e{len(table) + 1}"
        # Account for the row reference and the single copy in the table;
        # do not turn tiny repeated values into extra indirection.
        if count > 1 and (count - 1) * len(value) > count * (len(field) + 30) + 30:
            groups[field, value] = key
            table[key] = json.loads(value)
    if not table:
        return evidence, context
    projected = []
    for row in evidence:
        if not isinstance(row, dict):
            projected.append(row)
            continue
        result = dict(row)
        links = {}
        for field in fields:
            if field in row and (key := groups.get((field, compact_json(row[field])))):
                result.pop(field)
                links[field] = key
        if links:
            result["field_groups"] = links
        projected.append(result)
    packed_context = {**context, "evidence_field_groups": table}
    if len(compact_json([projected, packed_context]).encode("utf-8")) >= len(compact_json([evidence, context]).encode("utf-8")):
        return evidence, context
    return projected, packed_context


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
    compact_evidence, context = _intern_evidence_row_fields(compact_evidence, _intern_context_id_lists(context))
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


def index_profile_evidence_refs(profile: dict[str, Any]) -> dict[str, Any]:
    """Use one literal reference dictionary for dense profile provenance.

    Only evidence_refs lists and the existing exact-list group table change
    representation. A reference is never normalized, inferred or dropped.
    Keep the simpler inline representation when indexing cannot save space.
    """
    from collections import Counter

    if "evidence_ref_index" in profile:
        return profile
    counts: Counter[str] = Counter()
    invalid_shape = False
    groups = profile.get("evidence_ref_groups")
    if isinstance(groups, dict):
        for refs in groups.values():
            if isinstance(refs, list) and all(isinstance(item, str) for item in refs):
                counts.update(refs)
            else:
                return profile
    elif groups is not None:
        return profile

    def visit(value: Any) -> None:
        nonlocal invalid_shape
        if isinstance(value, dict):
            if value is not profile and "evidence_ref_groups" in value:
                invalid_shape = True
            refs = value.get("evidence_refs")
            if "evidence_refs" in value:
                if isinstance(refs, list) and all(isinstance(item, str) for item in refs):
                    counts.update(refs)
                else:
                    invalid_shape = True
            for key, child in value.items():
                if key != "evidence_ref_groups":
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(profile)
    # Index all refs in a dense profile; use no mixed integer/string encoding.
    # A single unique ref might cost more, but the final size guard handles that.
    if invalid_shape or not counts or sum(counts.values()) < 2 * len(counts):
        return profile
    index = list(counts)
    positions = {ref: i for i, ref in enumerate(index)}

    def encode(refs: Any) -> Any:
        if isinstance(refs, list) and all(isinstance(item, str) for item in refs):
            return [positions[item] for item in refs]
        return refs

    def project(value: Any) -> Any:
        if isinstance(value, list):
            return [project(child) for child in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, child in value.items():
            if key == "evidence_refs":
                result[key] = encode(child)
            elif key == "evidence_ref_groups" and isinstance(child, dict):
                result[key] = {name: encode(refs) for name, refs in child.items()}
            else:
                result[key] = project(child)
        return result

    result = project(profile)
    result["evidence_ref_index"] = index
    return result if len(compact_json(result).encode("utf-8")) < len(compact_json(profile).encode("utf-8")) else profile
