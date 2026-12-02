"""@meta
name: section_policy
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Shared Certifications section-policy helpers for generator/validator symmetry.
inputs:
  - CV configuration
  - Candidate profile certifications
  - Evidence-selected certifications
outputs:
  - Policy decision objects and formatted certification evidence lines
lifecycle:
  - status: active
"""

from __future__ import annotations

import re
from typing import Any

from fitcv.config import CV_SECTION_KEY_TO_NAME

MYCVS_V1_SECTION_ORDER = (
    "header",
    "summary",
    "education",
    "experience",
    "projects",
    "certifications",
    "skills",
    "languages",
)

MYCVS_V1_SECTION_PRIORITY = {
    "header": 0,
    "summary": 1,
    "education": 2,
    "experience": 3,
    "projects": 4,
    "certifications": 5,
    "skills": 6,
    "languages": 7,
}

MYCVS_V1_SECTION_BUDGET = {
    "summary": {"min_sentences": 2, "max_sentences": 4},
    "education": {"min_records": 0, "max_records": 2},
    "experience": {
        "min_bullets": 3,
        "max_bullets": 10,
        "max_records": 2,
        "min_bullets_per_record": 3,
        "max_bullets_per_record": 5,
        "zero_claim_backfill": True,
    },
    "projects": {
        "min_bullets": 2,
        "max_bullets": 9,
        "max_records": 3,
        "min_bullets_per_record": 2,
        "max_bullets_per_record": 3,
        "zero_claim_backfill": True,
    },
    "certifications": {
        "min_records": 0,
        "max_records": 3,
        "display_mode": "standalone",
    },
    "skills": {
        "min_tokens": 0,
        "max_tokens": 10,
        "max_items": 10,
        "display_mode": "grouped",
    },
    "languages": {"min_records": 0, "max_records": 5},
}

# This matrix is the myCVs source-of-truth contract. It deliberately does not
# reuse Europass' enabled/required-section semantics.
MYCVS_V1_SECTION_MATRIX = {
    "header": {
        "source_of_truth": "canonical_profile",
        "tailoring": "none",
        "presence": "mandatory",
        "validation": "canonical_name_and_optional_contact_fields",
    },
    "summary": {
        "source_of_truth": "canonical_profile_and_selected_job_support",
        "tailoring": "job_description",
        "presence": "mandatory",
        "validation": "2_to_4_grounded_sentences",
    },
    "education": {
        "source_of_truth": "canonical_profile",
        "tailoring": "relevant_optional_details",
        "presence": "source_driven",
        "validation": "definition_list_records",
    },
    "experience": {
        "source_of_truth": "canonical_profile_and_selected_job_support",
        "tailoring": "selected_support_controls_emphasis",
        "presence": "source_driven",
        "validation": "budgeted_grounded_achievements",
    },
    "projects": {
        "source_of_truth": "canonical_profile_and_selected_job_support",
        "tailoring": "relevant_projects_first",
        "presence": "source_driven",
        "validation": "budgeted_grounded_highlights_and_links",
    },
    "certifications": {
        "source_of_truth": "canonical_profile",
        "tailoring": "bounded_prioritized_against_jd",
        "presence": "source_driven",
        "validation": "canonical_records_bounded_by_budget_and_display_mode",
    },
    "skills": {
        "source_of_truth": "canonical_profile_and_selected_job_support",
        "tailoring": "normalize_dedupe_and_prioritize_against_jd",
        "presence": "source_driven",
        "validation": "bounded_grounded_canonical_skills",
    },
    "languages": {
        "source_of_truth": "canonical_profile",
        "tailoring": "none",
        "presence": "source_driven",
        "validation": "canonical_languages",
    },
}


def _coerce_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def resolve_mycvs_v1_policy(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the deterministic source-driven policy for the myCVs renderer."""
    section_policy = {
        section: dict(MYCVS_V1_SECTION_MATRIX[section])
        for section in MYCVS_V1_SECTION_ORDER
    }
    section_budget = {key: dict(value) for key, value in MYCVS_V1_SECTION_BUDGET.items()}
    composition = ((config or {}).get("cv") or {}).get("composition") or {}
    if not isinstance(composition, dict):
        composition = {}
    diagnostics: list[str] = []

    certification_config = composition.get("certifications")
    if isinstance(certification_config, dict) and "enabled" in certification_config:
        diagnostics.append("mycvs_v1 ignores cv.composition.certifications.enabled; presence is source-driven")

    for section_key in ("education", "experience", "projects", "certifications", "skills", "languages"):
        section_cfg = composition.get(section_key)
        if not isinstance(section_cfg, dict):
            continue
        budget = section_budget.setdefault(section_key, {})
        for int_key in ("max_records", "max_bullets", "max_bullets_per_record", "max_items", "max_tokens"):
            parsed = _coerce_nonneg_int(section_cfg.get(int_key))
            if parsed is not None:
                budget[int_key] = parsed
                if section_key == "certifications" and int_key == "max_items":
                    budget["max_records"] = parsed
                elif section_key == "skills" and int_key == "max_items":
                    budget["max_tokens"] = parsed
                elif section_key == "skills" and int_key == "max_tokens":
                    budget["max_items"] = parsed
                elif section_key == "languages" and int_key == "max_items":
                    budget["max_records"] = parsed
                elif section_key == "education" and int_key == "max_items":
                    budget["max_records"] = parsed
        bounds = {
            "experience": {"max_records": (1, 2), "max_bullets": (6, 10), "max_bullets_per_record": (3, 5)},
            "projects": {"max_records": (2, 3), "max_bullets": (4, 9), "max_bullets_per_record": (2, 3)},
            "certifications": {"max_records": (0, 3)},
            "skills": {"max_items": (0, 10), "max_tokens": (0, 10)},
            "education": {"max_records": (0, 2)},
            "languages": {"max_records": (0, 5)},
        }.get(section_key, {})
        for key, (minimum, maximum) in bounds.items():
            value = budget.get(key)
            if isinstance(value, int) and not minimum <= value <= maximum:
                diagnostics.append(f"mycvs_v1 clamps cv.composition.{section_key}.{key} to contract bounds")
                budget[key] = min(max(value, minimum), maximum)
        if "zero_claim_backfill" in section_cfg and isinstance(section_cfg.get("zero_claim_backfill"), bool):
            if section_key in {"experience", "projects"} and not section_cfg["zero_claim_backfill"]:
                diagnostics.append(f"mycvs_v1 requires cv.composition.{section_key}.zero_claim_backfill")
            else:
                budget["zero_claim_backfill"] = bool(section_cfg["zero_claim_backfill"])
        if "display_mode" in section_cfg:
            mode = str(section_cfg.get("display_mode") or "").strip().lower()
            if section_key == "certifications" and mode in {"combined_with_skills", "standalone", "separate"}:
                if mode != "standalone":
                    diagnostics.append("mycvs_v1 forces standalone certificate display")
                budget["display_mode"] = "standalone"
            elif section_key == "skills" and mode in {"grouped", "flat"}:
                budget["display_mode"] = mode

    return {
        "version": "mycvs_v1_section_policy_v1",
        "section_order": list(MYCVS_V1_SECTION_ORDER),
        "section_policy": section_policy,
        "section_priority": dict(MYCVS_V1_SECTION_PRIORITY),
        "section_budget": section_budget,
        "legacy_setting_diagnostics": diagnostics,
    }


def _normalize_placeholder_token(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    normalized = normalized.replace("–", "-").replace("—", "-")
    return " ".join(normalized.split())


def _is_placeholder_token(value: Any) -> bool:
    return _normalize_placeholder_token(value) in {
        "",
        "n/a",
        "na",
        "none",
        "null",
        "tbd",
        "to be determined",
        "placeholder",
        "sample",
        "example",
        "your certification",
        "certification name",
        "issuer",
        "year",
        "yyyy",
    }


def _section_enabled(config: dict[str, Any], section_key: str) -> bool:
    composition = ((config.get("cv") or {}).get("composition") or {})
    section_cfg = composition.get(section_key)
    if not isinstance(section_cfg, dict):
        return True
    return bool(section_cfg.get("enabled", True))


def certification_rows_from_profile(profile: dict[str, Any] | None) -> list[dict[str, Any]]:
    rows = profile.get("certifications") if isinstance(profile, dict) else []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def is_meaningful_certification_row(row: dict[str, Any]) -> bool:
    name = str(row.get("name") or "").strip()
    issuer = str(row.get("issuer") or "").strip()
    year = row.get("year")
    if name and not _is_placeholder_token(name):
        return True
    if issuer and not _is_placeholder_token(issuer):
        return True
    if year and not _is_placeholder_token(year):
        return True
    return False


def meaningful_certification_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if is_meaningful_certification_row(row)]


def certification_policy_decisions(
    *,
    config: dict[str, Any],
    profile: dict[str, Any] | None,
    evidence_selected_certifications: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    section_key = "certifications"
    section_name = CV_SECTION_KEY_TO_NAME.get(section_key, "Certifications")
    enabled = _section_enabled(config, section_key)

    profile_rows = certification_rows_from_profile(profile)
    meaningful_profile_rows = meaningful_certification_rows(profile_rows)

    evidence_rows = [row for row in (evidence_selected_certifications or []) if isinstance(row, dict)]
    meaningful_evidence_rows = meaningful_certification_rows(evidence_rows)

    # Certifications are canonical profile records, not selected-evidence claims.
    # Keep evidence rows for tailoring/audit, but never use them as a gate.
    admissible_rows = meaningful_profile_rows
    admissible_via = "profile" if meaningful_profile_rows else "none"

    required = bool(admissible_rows)

    return {
        "section_key": section_key,
        "section_name": section_name,
        "enabled": enabled,
        "profile_rows": profile_rows,
        "meaningful_profile_rows": meaningful_profile_rows,
        "evidence_rows": evidence_rows,
        "meaningful_evidence_rows": meaningful_evidence_rows,
        "admissible_rows": admissible_rows,
        "admissible_via": admissible_via,
        "required": required,
    }


def certification_evidence_lines(policy: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for row in list(policy.get("admissible_rows") or []):
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        issuer = str(row.get("issuer") or "").strip()
        year = row.get("year")
        if not name:
            continue
        parts = [name]
        if issuer:
            parts.append(issuer)
        line = " — ".join(parts)
        if year:
            line = f"{line} ({year})"
        focus = row.get("focus_topics") or row.get("focus")
        if not focus:
            details = row.get("details") or row.get("description")
            match = re.match(r"(?is)^\s*Focus\s*:", str(details or ""))
            focus = details if match else None
        if not focus and isinstance(row.get("evidence"), list):
            focus = [
                evidence.get("text") or evidence.get("title")
                for evidence in row["evidence"]
                if isinstance(evidence, dict)
                and str(evidence.get("kind") or "").strip().casefold().replace("-", "_")
                in {"focus", "focus_topic", "certification_focus"}
            ]
        if isinstance(focus, list):
            topics = list(dict.fromkeys(str(topic).strip() for topic in focus if str(topic).strip()))
        else:
            match = re.search(r"(?im)^\s*Focus\s*:\s*(.+)$", str(focus or ""))
            topics = list(dict.fromkeys(part.strip() for part in re.split(r"[,;·|]", match.group(1) if match else "") if part.strip()))
        if topics:
            line += " | Focus: " + ", ".join(topics[:6])
        lines.append(line)
    return lines
