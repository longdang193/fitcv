"""@meta
name: cv_generator
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.cv_generator.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import hashlib
from decimal import Decimal, InvalidOperation
import html
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import tempfile
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable
from urllib.parse import urlsplit

from jinja2 import BaseLoader, Environment, TemplateError

from fitcv.candidate_name_policy import resolved_candidate_profile_name
from fitcv.candidate import flatten_skills
from fitcv.placeholder_policy import (
    is_placeholder_token as _shared_is_placeholder_token,
    normalize_placeholder_token as _shared_normalize_placeholder_token,
)
from fitcv.config import (
    CV_SECTION_KEY_TO_NAME,
    CV_STRUCTURED_SECTION_KEYS,
    MYCVS_V1_AUDIT_LINE_RE,
    MYCVS_V1_HEADINGS,
    MYCVS_V1_COMPOSED_HEADINGS,
    MYCVS_V1_METADATA_LINE_RE,
    get_cv_generation_structured_prompt_id,
    get_cv_renderer_strategy,
    get_prompt_replacement,
    get_required_structured_section_keys,
)
from fitcv.contracts import (
    ANALYSIS_CHANNEL_DEFINITIONS,
    DOMAIN_ALIGNMENT_CHANNEL,
    FINAL_ARTIFACT_CONTRACT_VERSION,
    REQUIRED_SKILL_SUPPORT_CHANNEL,
    RESPONSIBILITY_ALIGNMENT_CHANNEL,
    ROLE_ALIGNMENT_CHANNEL,
    STRUCTURED_CV_SCHEMA_VERSION,
)
from fitcv.cv_presets import get_section_order
from fitcv.prompts import render_prompt
from fitcv.section_policy import (
    certification_evidence_lines,
    certification_policy_decisions,
    resolve_mycvs_v1_policy,
)
from fitcv.llm_runtime import (
    LlmAdapter,
    LlmAdapterResponse,
    LlmRuntimeResult,
    LlmTaskRequest,
    LlmValidationResult,
    execute_llm_task,
    project_llm_runtime_evidence,
)
from fitcv.runtime_routing import resolve_llm_routing
from fitcv.rule_filter import canonicalize_skill
from fitcv_cp.run_artifact_contracts import render_proof_is_verified

# ── template variant map ─────────────────────────────────────────────────────
# Maps job_family values (populated by enrichment) to styling hints.
# No new classification is performed here — job_family is read as-is.

_TEMPLATE_VARIANTS: dict[str, str] = {
    "data_engineering": "engineering",
    "analytics":        "analytics",
    "data_science":     "science",
    "ml_engineering":   "engineering",
}

_DEFAULT_VARIANT = "standard"
DEFAULT_CV_LOCALE = "en"
DEFAULT_SUPPORTING_EVIDENCE_PER_ROLE = 1
LEGACY_MARKDOWN_PROMPT_ID = "cv_generation.write.v1"
NATIVE_RENDER_CONTRACT_VERSION = "fitcv_native_render_v1"


class MissingGroundedSummaryError(ValueError):
    diagnostic_code = "missing_summary"


_EDUCATION_PLACEHOLDER_TOKENS = {
    "",
    "none",
    "null",
    "n/a",
    "na",
    "not specified",
    "not provided",
    "unknown",
}


_RENDER_CONTRACT_VERSION = "cv_native_render_v2"
MYCVS_V1_RENDERER_CONTRACT_VERSION = "mycvs_v1"
CV_CONTENT_PLAN_VERSION = "cv_content_plan_v1"
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")

def _is_mycvs_v1_composition_plan(
    content_plan: Any,
    config: dict[str, Any] | None = None,
) -> bool:
    return (
        isinstance(content_plan, dict)
        and str(content_plan.get("schema_version") or "").strip() == CV_CONTENT_PLAN_VERSION
        and isinstance(content_plan.get("section_policy"), dict)
        and (
            str(content_plan.get("renderer_strategy") or "").strip() == "mycvs_v1"
            or (
                "renderer_strategy" not in content_plan
                and config is not None
                and get_cv_renderer_strategy(config) == "mycvs_v1"
            )
            or "renderer_strategy" not in content_plan and config is None
        )
    )

def _runtime_project_root() -> Path:
    frozen_root = getattr(sys, "_MEIPASS", None)
    return Path(frozen_root) if frozen_root else Path(__file__).resolve().parents[2]


def _bundled_resource_root() -> Path:
    runtime_root = _runtime_project_root()
    renderer_dir = runtime_root / "scripts" / "renderers" / "mycvs_v1"
    if (
        (renderer_dir / "build_refined_converter_generic.py").is_file()
        and (runtime_root / "config" / "policy" / "mycvs_v1_release.json").is_file()
    ):
        return runtime_root
    return Path(__file__).resolve().parents[2]


def _stable_render_fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def build_render_proof_identity(structured_cv: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    proof = {
        "final_artifact_contract_version": FINAL_ARTIFACT_CONTRACT_VERSION,
        "artifact_content_sha256": _stable_render_fingerprint(structured_cv),
        "template_sha256": _template_sha256(config) or "",
        "render_config_fingerprint": _render_config_fingerprint(config),
        "renderer_contract_version": (
            "mycvs_external_render_v1"
            if _external_renderer_config(config).get("enabled", "").lower() in {"1", "true", "yes", "on"}
            else _RENDER_CONTRACT_VERSION
        ),
        "renderer_strategy": get_cv_renderer_strategy(config),
    }
    if proof["renderer_strategy"] == "mycvs_v1":
        _, handoff = _mycvs_handoff_context(structured_cv)
        proof["handoff_fingerprint"] = handoff
    return proof


def build_markdown_render_proof_identity(markdown: str, config: dict[str, Any]) -> dict[str, Any]:
    return {
        "final_artifact_contract_version": FINAL_ARTIFACT_CONTRACT_VERSION,
        "artifact_content_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "template_sha256": _template_sha256(config) or "",
        "render_config_fingerprint": _render_config_fingerprint(config),
        "renderer_contract_version": (
            "mycvs_external_render_v1"
            if _external_renderer_config(config).get("enabled", "").lower() in {"1", "true", "yes", "on"}
            else _RENDER_CONTRACT_VERSION
        ),
        "renderer_strategy": get_cv_renderer_strategy(config),
    }


def _trim_item_identity(item: Any) -> str:
    if not isinstance(item, dict):
        return str(item or "").strip().casefold()
    for key in ("canonical_record_id", "evidence_id", "claim_id", "id", "name", "title"):
        value = str(item.get(key) or "").strip()
        if value:
            return value.casefold()
    return _stable_render_fingerprint(item)


def select_template_variant(jd: dict[str, Any]) -> str:
    """Return a template variant name for the given enriched job description.

    Reads ``jd["job_family"]`` (populated by the enrichment stage).
    No new classification is performed — the value is used as a lookup key only.
    Unknown or missing job_family → ``"standard"`` (safe default).
    """
    family = str(jd.get("job_family") or "").strip().lower()
    return _TEMPLATE_VARIANTS.get(family, _DEFAULT_VARIANT)


def _get_enabled_section_names(config: dict[str, Any] | None) -> list[str]:
    if config is None:
        return []
    if get_cv_renderer_strategy(config) == "mycvs_v1":
        return [
            CV_SECTION_KEY_TO_NAME[key]
            for key in resolve_mycvs_v1_policy(config)["section_order"]
        ]
    composition = (config.get("cv") or {}).get("composition") or {}
    enabled_sections: list[str] = []
    preset = str((config.get("cv") or {}).get("preset") or "europass").strip().lower()
    ordered_keys = list(get_section_order(preset))
    ordered_keys.extend(str(key) for key in composition if str(key) not in ordered_keys)
    for section_key in ordered_keys:
        section_cfg = composition.get(section_key)
        if isinstance(section_cfg, dict) and section_cfg.get("enabled", True):
            enabled_sections.append(CV_SECTION_KEY_TO_NAME.get(section_key, section_key.title()))
    return enabled_sections




def _filter_template_by_enabled_sections(template: str, enabled_sections: list[str]) -> str:
    if not enabled_sections:
        return template

    preamble_lines: list[str] = []
    section_blocks: dict[str, list[str]] = {}
    current_section: str | None = None
    has_seen_section = False

    for line in template.splitlines():
        if line.startswith("## "):
            has_seen_section = True
            current_section = line[3:].strip()
            section_blocks[current_section] = [line]
            continue
        if not has_seen_section:
            preamble_lines.append(line)
            continue
        if current_section is not None:
            section_blocks[current_section].append(line)

    filtered_blocks: list[str] = []
    for section_name in enabled_sections:
        block = section_blocks.get(section_name)
        if block:
            filtered_blocks.append("\n".join(block).strip())

    if not filtered_blocks:
        return template

    preamble = "\n".join(preamble_lines).strip()
    parts = [part for part in [preamble, *filtered_blocks] if part]
    return "\n\n".join(parts) + "\n"


def _format_certification_lines(profile: dict[str, Any] | None) -> list[str]:
    if not profile:
        return []

    lines: list[str] = []
    for cert in profile.get("certifications") or []:
        if not isinstance(cert, dict):
            continue
        name = str(cert.get("name") or "").strip()
        if not name:
            continue
        issuer = str(cert.get("issuer") or "").strip()
        year = cert.get("year")
        parts = [name]
        if issuer:
            parts.append(issuer)
        line = " \u2014 ".join(parts)
        if year:
            line = f"{line} ({year})"
        lines.append(line)
    return lines


def _format_language_lines(profile: dict[str, Any] | None) -> list[str]:
    if not profile:
        return []

    lines: list[str] = []
    for language in profile.get("languages") or []:
        if not isinstance(language, dict):
            continue
        name = str(language.get("name") or "").strip()
        if not name:
            continue
        if language.get("native"):
            lines.append(f"{name} (native)")
            continue

        proficiency_parts: list[str] = []
        for label, key in (("read", "read"), ("write", "write"), ("speak", "speak")):
            level = str(language.get(key) or "").strip()
            if level:
                proficiency_parts.append(f"{label}: {level}")

        line = name
        if proficiency_parts:
            line = f"{line} ({', '.join(proficiency_parts)})"
        notes = str(language.get("notes") or "").strip()
        if notes:
            line = f"{line} — {notes}"
        lines.append(line)
    return lines

def _format_education_lines(profile: dict[str, Any] | None) -> list[str]:
    if not profile:
        return []

    lines: list[str] = []
    for education in profile.get("education") or []:
        if not isinstance(education, dict):
            continue
        degree = str(education.get("degree") or "").strip()
        institution = str(education.get("institution") or "").strip()
        if not degree and not institution:
            continue

        field = str(education.get("field") or "").strip()
        start = str(education.get("start") or "").strip()
        end = str(education.get("end") or "").strip()

        parts = [part for part in (degree, institution) if part]
        line = " \u2014 ".join(parts)
        if field:
            line = f"{line} ({field})"
        if start or end:
            date_range = "\u2013".join(part for part in (start, end) if part)
            line = f"{line} [{date_range}]"
        lines.append(line)
    return lines


def _format_evidence_block(item: dict[str, Any]) -> str:
    evidence_type = str(item.get("evidence_type") or "")
    if evidence_type == "experience_entry":
        role = str(item.get("role") or "").strip()
        company = str(item.get("company") or "").strip()
        start = str(item.get("start") or "").strip()
        end = str(item.get("end") or "").strip()
        dates = " to ".join(part for part in (start, end) if part) or "(dates unavailable)"
        bullet_lines = [
            f"- {bullet}"
            for bullet in item.get("bullets") or []
            if isinstance(bullet, str) and bullet.strip()
        ]
        skills = ", ".join(str(skill).strip() for skill in item.get("skills") or [] if str(skill).strip())
        parts = [
            "Experience Entry",
            f"Role: {role or '(role unavailable)'}",
            f"Company: {company or '(company unavailable)'}",
            f"Dates: {dates}",
        ]
        if skills:
            parts.append(f"Skills: {skills}")
        if bullet_lines:
            parts.append("Relevant bullets:")
            parts.extend(bullet_lines)
        return "\n".join(parts)
    if evidence_type == "project_entry":
        name = str(item.get("name") or "").strip()
        duration = str(item.get("duration") or "").strip()
        business_value = str(item.get("business_value") or "").strip()
        tech_stack = [
            f"- {line}"
            for line in item.get("tech_stack") or []
            if isinstance(line, str) and line.strip()
        ]
        highlights = [
            f"- {line}"
            for line in item.get("highlights") or []
            if isinstance(line, str) and line.strip()
        ]
        parts = [
            "Project Entry",
            f"Name: {name or '(name unavailable)'}",
        ]
        if duration:
            parts.append(f"Duration: {duration}")
        if business_value:
            parts.append(f"Business value: {business_value}")
        if tech_stack:
            parts.append("Relevant stack:")
            parts.extend(tech_stack)
        if highlights:
            parts.append("Relevant highlights:")
            parts.extend(highlights)
        return "\n".join(parts)
    if evidence_type == "candidate_evidence":
        source_section = str(item.get("source_section") or "").strip().lower()
        text = str(item.get("text") or item.get("name") or "").strip()
        if source_section == "experiences":
            role = str(item.get("parent_title") or item.get("role") or "").strip()
            company = str(item.get("organization") or item.get("company") or "").strip()
            skills = ", ".join(str(skill).strip() for skill in item.get("skills") or [] if str(skill).strip())
            parts = [
                "Selected Experience Evidence",
                f"Role: {role or '(role unavailable)'}",
                f"Company: {company or '(company unavailable)'}",
                f"Relevant bullet: {text or '(text unavailable)'}",
            ]
            if skills:
                parts.append(f"Skills: {skills}")
            return "\n".join(parts)
        if source_section == "projects":
            project_name = str(item.get("parent_title") or item.get("name") or "").strip()
            return "\n".join(
                [
                    "Selected Project Evidence",
                    f"Name: {project_name or '(name unavailable)'}",
                    f"Relevant detail: {text or '(text unavailable)'}",
                ]
            )
        if source_section:
            return "\n".join(
                [
                    f"Selected {source_section.title()} Evidence (not work history)",
                    f"Relevant detail: {text or '(text unavailable)'}",
                ]
            )

    name = str(item.get("name", "Unknown"))
    skills = ", ".join(item.get("skills") or [])
    return f"- {name}: {skills}"


def _supporting_evidence_priority(evidence_type: str) -> int:
    priorities = {
        "achievement": 0,
        "project_entry": 1,
        "project": 2,
    }
    return priorities.get(evidence_type, 9)


def _supporting_evidence_score(
    *,
    experience_item: dict[str, Any],
    support_item: dict[str, Any],
    jd_skills: list[str],
) -> int:
    experience_skills = {
        str(skill).strip().lower()
        for skill in experience_item.get("skills") or []
        if str(skill).strip()
    }
    support_skills = {
        str(skill).strip().lower()
        for skill in support_item.get("skills") or []
        if str(skill).strip()
    }
    jd_skill_set = {str(skill).strip().lower() for skill in jd_skills if str(skill).strip()}
    return len(experience_skills & support_skills) + len(jd_skill_set & support_skills)


def _format_supporting_evidence_line(item: dict[str, Any]) -> str:
    evidence_type = str(item.get("evidence_type") or "")
    name = str(item.get("name") or "").strip() or "Unknown"
    label = {
        "achievement": "Achievement",
        "project_entry": "Related project",
        "project": "Related project",
    }.get(evidence_type, "Supporting evidence")
    return f"- {label}: {name}"


def _select_supporting_evidence_for_experience(
    *,
    experience_item: dict[str, Any],
    evidence: list[dict[str, Any]],
    jd_skills: list[str],
    enabled_section_names: list[str],
) -> list[dict[str, Any]]:
    projects_enabled = "Projects" in enabled_section_names
    candidates: list[dict[str, Any]] = []
    for item in evidence:
        evidence_type = str(item.get("evidence_type") or "")
        if evidence_type not in {"achievement", "project_entry", "project"}:
            continue
        if evidence_type in {"project_entry", "project"} and projects_enabled:
            continue
        score = _supporting_evidence_score(
            experience_item=experience_item,
            support_item=item,
            jd_skills=jd_skills,
        )
        if score <= 0:
            continue
        candidates.append(item)

    candidates.sort(
        key=lambda item: (
            -_supporting_evidence_score(
                experience_item=experience_item,
                support_item=item,
                jd_skills=jd_skills,
            ),
            _supporting_evidence_priority(str(item.get("evidence_type") or "")),
            str(item.get("name") or ""),
        )
    )
    return candidates[:DEFAULT_SUPPORTING_EVIDENCE_PER_ROLE]


def _build_selected_evidence_lines(
    evidence: list[dict[str, Any]],
    *,
    jd_skills: list[str],
    enabled_section_names: list[str],
) -> str:
    lines: list[str] = []
    has_experience_entries = any(
        str(item.get("evidence_type") or "") == "experience_entry"
        or (
            str(item.get("evidence_type") or "") == "candidate_evidence"
            and str(item.get("source_section") or "").strip().lower() == "experiences"
        )
        for item in evidence
    )
    for item in evidence:
        evidence_type = str(item.get("evidence_type") or "")
        if evidence_type == "achievement" and has_experience_entries:
            continue
        if evidence_type in {"project_entry", "project"} and has_experience_entries and "Projects" not in enabled_section_names:
            continue

        block = _format_evidence_block(item)
        matched_channels = _coerce_string_list(item.get("matched_channels"))
        selection_reasons = _coerce_string_list(item.get("selection_reasons"))
        metadata_lines: list[str] = []
        if matched_channels:
            metadata_lines.append(
                "Matched channels: " + ", ".join(matched_channels)
            )
        if selection_reasons:
            metadata_lines.append(
                "Selection reasons: " + ", ".join(selection_reasons)
            )
        if evidence_type == "experience_entry":
            supporting_items = _select_supporting_evidence_for_experience(
                experience_item=item,
                evidence=evidence,
                jd_skills=jd_skills,
                enabled_section_names=enabled_section_names,
            )
            if supporting_items:
                support_lines = [_format_supporting_evidence_line(support_item) for support_item in supporting_items]
                metadata_lines.extend(["Supporting evidence:", *support_lines])
        if metadata_lines:
            block = "\n".join([block, *metadata_lines])
        lines.append(block)
    return "\n".join(lines) or "(none)"


def _build_evidence_usage_guidance(evidence: list[dict[str, Any]]) -> str:
    matched_channels = {
        channel
        for item in evidence
        for channel in _coerce_string_list(item.get("matched_channels"))
    }
    selection_reasons = {
        reason
        for item in evidence
        for reason in _coerce_string_list(item.get("selection_reasons"))
    }
    channels_or_reasons = matched_channels | selection_reasons
    if not channels_or_reasons:
        return "(no channel-aware evidence guidance available)"

    guidance_by_channel = {
        REQUIRED_SKILL_SUPPORT_CHANNEL: f"Use evidence tagged `{REQUIRED_SKILL_SUPPORT_CHANNEL}` to justify concrete technical and skills claims.",
        ROLE_ALIGNMENT_CHANNEL: f"Use evidence tagged `{ROLE_ALIGNMENT_CHANNEL}` to shape the summary, headline, and role positioning.",
        DOMAIN_ALIGNMENT_CHANNEL: f"Use evidence tagged `{DOMAIN_ALIGNMENT_CHANNEL}` only for grounded domain familiarity or business-context claims.",
        RESPONSIBILITY_ALIGNMENT_CHANNEL: f"Use evidence tagged `{RESPONSIBILITY_ALIGNMENT_CHANNEL}` to craft experience bullets around similar work and outcomes.",
    }
    guidance_lines = [
        guidance_by_channel[channel_definition.channel_id]
        for channel_definition in ANALYSIS_CHANNEL_DEFINITIONS.values()
        if channel_definition.channel_id in channels_or_reasons
    ]
    guidance_lines.append(
        "Prefer evidence selected by multiple channels when deciding what to emphasize in the final CV."
    )
    return "\n".join(f"- {line}" for line in guidance_lines)


def _profile_contact_value(profile: dict[str, Any] | None, key: str) -> str | None:
    if not profile:
        return None
    direct_value = profile.get(key)
    if isinstance(direct_value, str) and direct_value.strip():
        return direct_value.strip()
    contact = profile.get("contact")
    if isinstance(contact, dict):
        nested_value = contact.get(key)
        if isinstance(nested_value, str) and nested_value.strip():
            return nested_value.strip()
    return None


def project_authorized_profile(
    profile: dict[str, Any],
    evidence: list[dict[str, Any]] | None = None,
    *,
    preserve_canonical: bool = False,
) -> dict[str, Any]:
    """Keep identity and only profile records represented by authorized evidence."""
    if evidence is None or preserve_canonical:
        return deepcopy(profile)
    selected_ids = {
        str(value)
        for item in evidence
        for value in (item.get("evidence_id"), item.get("parent_id"), item.get("id"))
        if str(value or "").strip()
    }
    projected: dict[str, Any] = {}
    for key, value in profile.items():
        if key in {"name", "contact", "email", "phone", "linkedin", "github", "location"}:
            projected[key] = deepcopy(value)
            continue
        if not isinstance(value, list):
            continue
        selected_items = []
        for item in value:
            if not isinstance(item, dict):
                continue
            item_ids = {
                str(candidate)
                for candidate in (item.get("id"), item.get("evidence_id"), item.get("parent_id"))
                if str(candidate or "").strip()
            }
            item_ids.update(
                str(child.get("id") or child.get("evidence_id"))
                for child in list(item.get("evidence") or item.get("bullets") or [])
                if isinstance(child, dict) and str(child.get("id") or child.get("evidence_id") or "").strip()
            )
            if item_ids & selected_ids:
                selected_items.append(deepcopy(item))
        projected[key] = selected_items
    return projected


def _project_authorized_gap(
    gap: dict[str, Any],
    evidence: list[dict[str, Any]],
) -> dict[str, Any]:
    projected = deepcopy(gap)
    allowed_skills = {
        canonicalize_skill(str(skill))
        for item in evidence
        for skill in list(item.get("skills") or [])
        if str(skill).strip()
    }
    projected["matched"] = [
        skill
        for skill in list(gap.get("matched") or [])
        if canonicalize_skill(str(skill)) in allowed_skills
    ]
    coverage = []
    for item in list(gap.get("requirement_coverage") or []):
        if not isinstance(item, dict):
            continue
        selected_support = str(item.get("selected_support") or "").strip().lower()
        requirement = canonicalize_skill(str(item.get("requirement") or ""))
        if selected_support in {"selected_supported", "supported"} or requirement in allowed_skills:
            coverage.append(deepcopy(item))
    if "requirement_coverage" in gap:
        projected["requirement_coverage"] = coverage
    return projected


def _coerce_string_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for value in values:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                result.append(stripped)
    return result


_LOCALIZED_METRIC_TERMS = {
    "user": "people", "users": "people", "nutzer": "people", "nutzerinnen": "people",
    "euro": "currency:EUR", "eur": "currency:EUR", "usd": "currency:USD", "dollar": "currency:USD",
    "pound": "currency:GBP", "gbp": "currency:GBP", "sku": "sku", "skus": "sku",
    "percent": "percent", "prozent": "percent", "%": "percent",
}
_LOCALIZED_METRIC_WORDS = {
    "managed": "manage", "betreute": "manage", "betreut": "manage",
    "cut": "reduce", "reduced": "reduce", "reduce": "reduce",
    "built": "build", "created": "build", "create": "build",
    "increased": "increase", "increase": "increase", "steigerte": "increase", "stieg": "increase", "erhöhte": "increase",
    "decreased": "decrease", "declined": "decrease", "sank": "decrease", "senkte": "decrease", "reduzierte": "decrease",
    "activation": "activation", "aktivierung": "activation", "revenue": "revenue", "umsatz": "revenue",
    "at": "at", "least": "least", "mindestens": "at_least", "more": "more", "than": "than", "über": "more_than",
    "mehr": "more", "als": "than", "user": "people", "users": "people",
    "nutzer": "people", "nutzerinnen": "people", "percent": "percent", "prozent": "percent",
}


def _detect_text_language(value: Any) -> str | None:
    words = re.findall(r"[a-zA-ZäöüÄÖÜß]+", str(value or "").casefold())
    markers = {
        "de": {"der", "die", "das", "und", "mit", "für", "sind", "sie", "wir", "erfahrung", "kenntnisse", "aufgaben", "anforderungen", "bewerbung", "datenanalyse", "berichterstattung", "betreute", "betreut", "steigerte", "nutzer", "aktivierung", "umsatz", "senkte", "stieg"},
        "en": {"the", "and", "with", "for", "are", "you", "your", "we", "experience", "skills", "responsibilities", "requirements", "application", "analysis", "reporting", "seeking", "must", "knowledge", "managed", "increased", "users", "activation", "revenue", "declined"},
    }
    counts = {lang: sum(word in vocab for word in words) for lang, vocab in markers.items()}
    winner = max(counts, key=counts.get)
    other = "en" if winner == "de" else "de"
    return winner if counts[winner] >= 2 and counts[winner] >= counts[other] * 1.5 else None


def _localized_metric_signature(value: Any, language: str) -> tuple[tuple[str, str, str, str], ...]:
    text = str(value or "").casefold()
    signatures = []
    pattern = re.compile(r"(?P<currency>€|\$|£)?\s*(?P<number>\d+(?:[.,]\d{3})*(?:[.,]\d+)?)\s*(?P<scale>k|m|bn|thousand|million|tausend|millionen)?\s*(?P<unit>%|percent|prozent|users?|nutzer(?:innen)?|skus?|euro|eur|usd|dollars?|gbp|pounds?)?", re.IGNORECASE)
    for match in pattern.finditer(text):
        number = match.group("number")
        if language.casefold().startswith("de"):
            number = number.replace(".", "").replace(",", ".")
        else:
            number = number.replace(",", "")
        try:
            numeric_value = Decimal(number)
        except InvalidOperation:
            continue
        scale = (match.group("scale") or "").casefold()
        numeric_value *= {"k": 1000, "thousand": 1000, "tausend": 1000, "m": 1_000_000, "million": 1_000_000, "millionen": 1_000_000, "bn": 1_000_000_000}.get(scale, 1)
        normalized_number = format(numeric_value.normalize(), "f")
        unit_text = (match.group("unit") or "count").casefold()
        unit = _LOCALIZED_METRIC_TERMS.get(unit_text, unit_text)
        currency = match.group("currency") or ""
        currency = {"€": "currency:EUR", "$": "currency:USD", "£": "currency:GBP"}.get(currency, currency)
        if unit.startswith("currency:"):
            currency, unit = unit, "currency"
        elif currency:
            unit = "currency"
        context = text[max(0, match.start() - 32): min(len(text), match.end() + 32)]
        direction = "up" if re.search(r"\b(increased|increase|steigerte|stieg|erhöhte)\b", context) else "down" if re.search(r"\b(decreased|declined|sank|senkte|reduzierte)\b", context) else "neutral"
        qualifier = "at_least" if re.search(r"\b(at least|mindestens)\b", context) else "more_than" if re.search(r"\b(more than|over|über|mehr als)\b", context) else ""
        signatures.append((normalized_number, unit, currency, f"{direction}:{qualifier}"))
    return tuple(signatures)


def _localized_support_tokens(value: Any) -> set[str]:
    tokens = re.findall(r"[a-zA-ZäöüÄÖÜß+#]+", str(value or "").casefold())
    ignored = {"a", "an", "and", "by", "for", "from", "in", "of", "the", "to", "with", "across", "und", "von", "zu", "im", "um", "people", "percent"}
    return {_LOCALIZED_METRIC_WORDS.get(token, token) for token in tokens if token not in ignored}


def _cv_language_label(language: str) -> str:
    normalized = str(language or "").strip().casefold().replace("_", "-")
    if normalized == "de" or normalized.startswith("de-") or normalized in {"german", "deutsch", "deutsche"}:
        return "German"
    if normalized == "en" or normalized.startswith("en-") or normalized in {"english", "englisch"}:
        return "English"
    return str(language or "English").strip()


def _explicit_jd_cv_language(description: str) -> str | None:
    patterns = (
        ("de", r"\b(?:cv|resume|curriculum vitae|lebenslauf)\s+(?:in|auf)\s+(?:german|deutsch)\b|\bauf\s+deutsch\b|\bin\s+deutscher\s+sprache\b"),
        ("en", r"\b(?:cv|resume|curriculum vitae|lebenslauf)\s+(?:in|auf)\s+(?:english|englisch)\b|\bin\s+englischer\s+sprache\b"),
    )
    matches = [
        (match.start(), language)
        for language, pattern in patterns
        if (match := re.search(pattern, description, flags=re.IGNORECASE))
    ]
    return min(matches)[1] if matches else None


def _detect_jd_cv_language(description: str) -> str | None:
    markers = {
        "de": {"der", "die", "das", "und", "mit", "für", "sind", "sie", "wir", "erfahrung", "kenntnisse", "aufgaben", "anforderungen", "bewerbung", "datenanalyse", "berichterstattung", "gesucht"},
        "en": {"the", "and", "with", "for", "are", "you", "your", "we", "experience", "skills", "responsibilities", "requirements", "application", "analysis", "reporting", "seeking", "must", "knowledge"},
    }
    words = re.findall(r"[a-zA-ZäöüÄÖÜß]+", description.casefold())
    counts = {language: sum(word in vocabulary for word in words) for language, vocabulary in markers.items()}
    winner = max(counts, key=counts.get)
    other = "en" if winner == "de" else "de"
    return winner if counts[winner] >= 2 and counts[winner] >= counts[other] * 1.5 else None


def _resolve_cv_language(jd: dict[str, Any], config: dict[str, Any] | None) -> str:
    cv_config = (config or {}).get("cv") or {}
    configured = str(cv_config.get("locale") or "").strip()
    if configured:
        return configured
    for key in ("requested_cv_language", "cv_language", "application_language"):
        language = str(jd.get(key) or "").strip()
        if language:
            return language
    description = " ".join(
        value for value in (
            str(jd.get("description_cleaned") or jd.get("description") or ""),
            str(jd.get("summary") or ""),
        ) if value
    )
    requested = _explicit_jd_cv_language(description)
    if requested:
        return requested
    language_neutralized = re.sub(
        r"(?i)\b(?:fluent|proficient|professional proficiency|native speaker)\s+(?:in|with)\s+(?:english|german|deutsch|englisch)\b",
        "",
        description,
    )
    return _detect_jd_cv_language(language_neutralized) or DEFAULT_CV_LOCALE


def _build_generation_prompt_context(
    *,
    jd: dict[str, Any],
    evidence: list[dict[str, Any]],
    gap: dict[str, Any],
    template: str,
    profile: dict[str, Any] | None,
    config: dict[str, Any] | None,
    evidence_selection_summary: dict[str, Any] | None,
    repair_missing_sections: list[str] | None,
    content_plan: dict[str, Any] | None,
    target_sections: list[str] | None,
) -> dict[str, str]:
    title = str(jd.get("title") or "")
    required_skills = list(jd.get("required_skills") or [])
    job_context_lines = [str(jd.get("description_cleaned") or jd.get("description") or "").strip()]
    responsibilities = _coerce_string_list(jd.get("responsibilities"))
    recruiter_priorities = _coerce_string_list(jd.get("recruiter_priorities"))
    if responsibilities:
        job_context_lines.append("Responsibilities: " + "; ".join(responsibilities))
    if recruiter_priorities:
        job_context_lines.append("Recruiter priorities: " + "; ".join(recruiter_priorities))
    job_context = "\n\n".join(line for line in job_context_lines if line) or "(not provided)"
    candidate_name = resolved_candidate_profile_name(profile)

    composition_mode = _is_mycvs_v1_composition_plan(content_plan, config)
    prompt_profile = _profile_for_content_plan(profile, content_plan) if composition_mode else profile
    enabled_section_names = _get_enabled_section_names(config)

    allowed_skill_set = _collect_allowed_skill_set(evidence, config=config)
    allowed_skills = sorted(skill for skill in allowed_skill_set if skill)

    allowed_certifications: list[str] = []
    if not composition_mode and "Certifications" in enabled_section_names and not allowed_certifications:
        enabled_section_names = [name for name in enabled_section_names if name != "Certifications"]
    prompt_required_sections = ["Summary"] if composition_mode else enabled_section_names

    evidence_lines = _build_selected_evidence_lines(
        evidence,
        jd_skills=required_skills,
        enabled_section_names=enabled_section_names,
    )
    evidence_usage_guidance = _build_evidence_usage_guidance(evidence)

    matched_skills = list(gap.get("matched") or [])
    missing_skills = list(gap.get("missing") or [])

    constraint_lines: list[str] = []
    if missing_skills:
        constraint_lines.append(
            "Do NOT claim the candidate has the following skills "
            f"(they are missing from their profile): {', '.join(missing_skills)}"
        )
    do_not_claim = [str(item) for item in list(gap.get("do_not_claim") or []) if str(item)]
    if do_not_claim:
        constraint_lines.append(
            "Do NOT claim the following unsupported items: "
            + ", ".join(do_not_claim)
        )
    if matched_skills:
        constraint_lines.append(
            f"The candidate does have: {', '.join(matched_skills)}"
        )
    if profile:
        if candidate_name:
            constraint_lines.append(
                f"Use this exact candidate name in the header: {candidate_name}"
            )
            constraint_lines.append(
                "Do not output placeholder names such as Candidate Name, [Candidate Name], Your Name, or [Your Name]."
            )
        selected_employers = sorted(
            {
                str(item.get("company") or item.get("organization") or "").strip()
                for item in evidence
                if (
                    str(item.get("evidence_type") or "").strip().lower() == "experience_entry"
                    or (
                        str(item.get("evidence_type") or "").strip().lower() == "candidate_evidence"
                        and str(item.get("source_section") or "").strip().lower() == "experiences"
                    )
                )
                and str(item.get("company") or item.get("organization") or "").strip()
            }
        )
        selected_projects = sorted(
            {
                str(item.get("parent_title") or item.get("name") or "").strip()
                for item in evidence
                if (
                    str(item.get("evidence_type") or "").strip().lower() in {"project", "project_entry"}
                    or (
                        str(item.get("evidence_type") or "").strip().lower() == "candidate_evidence"
                        and str(item.get("source_section") or "").strip().lower() == "projects"
                    )
                )
                and str(item.get("parent_title") or item.get("name") or "").strip()
            }
        )
        selected_experience_evidence = any(
            str(item.get("evidence_type") or "").strip().lower() == "experience_entry"
            or (
                str(item.get("evidence_type") or "").strip().lower() == "candidate_evidence"
                and str(item.get("source_section") or "").strip().lower() == "experiences"
            )
            for item in evidence
        )
        has_non_experience_evidence = any(
            str(item.get("evidence_type") or "").strip().lower() == "candidate_evidence"
            and str(item.get("source_section") or "").strip().lower() != "experiences"
            for item in evidence
        )
        if not composition_mode and selected_employers:
            constraint_lines.append(
                "Only use employers named in selected evidence: "
                + ", ".join(selected_employers)
            )
        elif not composition_mode and evidence:
            constraint_lines.append(
                "Do not include employer names unless they appear in selected evidence."
            )
            constraint_lines.append(
                "No selected experience evidence exists: set the Experience section to [] and do not convert project, education, or achievement evidence into work history."
            )
        if not composition_mode and selected_experience_evidence:
            constraint_lines.append(
                "Use only selected Experience evidence for the Experience section; never convert education, achievement, volunteering, or project evidence into employment."
            )
        elif not composition_mode and has_non_experience_evidence:
            constraint_lines.append(
                "Non-experience evidence belongs only in its matching section; never convert education, achievement, volunteering, or project evidence into employment."
            )
        if not composition_mode and selected_projects:
            constraint_lines.append(
                "Only use project names named in selected evidence: "
                + ", ".join(selected_projects)
            )
            constraint_lines.append(
                "Keep project evidence in the Projects section; never use a project name as an Experience.company or employer."
            )
        elif not composition_mode and evidence:
            constraint_lines.append(
                "Do not include project names unless they appear in selected evidence."
            )
        if not composition_mode and allowed_skills:
            constraint_lines.append(
                "Allowed Skills (selected-evidence only): " + ", ".join(allowed_skills)
            )
            constraint_lines.append(
                "In the Skills section, list only skills from Allowed Skills. Do not add profile-only skills."
            )
    if prompt_required_sections:
        section_requirement = (
            "The generated CV MUST include these mandatory sections: "
            if composition_mode
            else "The generated CV MUST include these sections in this order: "
        )
        constraint_lines.append(section_requirement + ", ".join(prompt_required_sections))
        constraint_lines.append(
            "Use markdown headings exactly: '# {Candidate Name}', optional one-line subtitle, then each required section as '## Section'."
        )
        constraint_lines.append(
            "Use '- ' as the only bullet marker and keep exactly one blank line between top-level sections."
        )
    if repair_missing_sections:
        constraint_lines.append(
            "Regenerate the CV and fix the previous structural failure by including these missing sections with grounded content: "
            + ", ".join(repair_missing_sections)
        )
        constraint_lines.append(
            "Do not leave required sections empty. Each required section must contain at least one grounded line or bullet."
        )
    approved_claims = [
        item for item in list((content_plan or {}).get("approved_claims") or []) if isinstance(item, dict)
    ]
    has_approved_job_claims = bool(approved_claims)
    allow_baseline_profile = (
        isinstance(content_plan, dict)
        and "approved_claims" in content_plan
        and not approved_claims
    )
    if content_plan:
        if composition_mode:
            constraint_lines.extend(
                [
                    "Use resolved render records from cv_content_plan_v1 as the factual baseline for Header, Education, Experience, Projects, Certifications, and Skills.",
                    "Use selected job evidence only to tailor relevance and support job-specific claims; do not re-expand excluded profile records.",
                    "You own relevance-based selection, ordering, and concise reformulation of supported Experience and Project bullets; source order and wording are not mandatory.",
                    "Choose Experience and Project bullets from available_bullets, which contains all authorized candidates regardless of initial display budget; final section and item budgets still apply.",
                    "For each rewritten or combined Experience or Project bullet, return evidence_ids from that same record that support every retained claim; omit claims you cannot support.",
                    "For Projects, select up to three relevant selected_tags only from available_tags on that same record. For Certifications, select relevant selected_focus_topics only from the listed topics for that record. For Skills, select relevant selected_skills only from authorized Skills candidates.",
                    "A functional clarifier may concisely abstract several cited responsibilities; do not inflate seniority, ownership, or official title beyond the evidence.",
                    "Treat unsupported or unknown requirements as gaps; never turn them into candidate claims.",
                    "A supported candidate capability may remain in the CV even without a direct JD requirement match; never present it as satisfying an unsupported requirement.",
                    "Do not expose evidence IDs, requirement IDs, claim IDs, fingerprints, or provenance in recruiter-facing Markdown.",
                    "Summary is mandatory and must contain 2-4 grounded tailored sentences.",
                    "Preserve official Experience titles. Add a concise job-relevant functional_clarifier only when supported by cited evidence from that same role; return its supporting_evidence_ids.",
                    "Preserve canonical Experience records with one overview and 3-5 achievement bullets where grounded; preserve canonical Projects and their validated links.",
                    "Certifications come from resolved render records and are omitted only when no meaningful selected certifications exist.",
                    "Skills come from resolved render records, normalized and deduplicated deterministically; do not invent unsupported job-only skills.",
                ]
            )
        elif has_approved_job_claims:
            constraint_lines.append(
                "Use only approved claims and evidence ids from this cv_content_plan_v1; omit every claim not listed: "
                + json.dumps(content_plan, sort_keys=True, ensure_ascii=False)
            )
        elif allow_baseline_profile:
            constraint_lines.append(
                "No verified job-specific claims were approved. Use factual baseline records from the authorized candidate profile "
                "for the enabled sections; do not leave sections empty solely because approved_claims is empty."
            )
        space_budget = dict(content_plan.get("space_budget") or {})
        max_summary_lines = space_budget.get("max_summary_lines")
        section_limits = dict(space_budget.get("section_claim_limits") or {})
        if max_summary_lines is not None:
            constraint_lines.append(f"Keep Summary at most {int(max_summary_lines)} lines; page fit is verified by the host renderer.")
        if section_limits:
            constraint_lines.append(
                "Keep each section within these claim budgets: "
                + ", ".join(f"{section}={limit}" for section, limit in sorted(section_limits.items()))
                + "."
            )
        constraint_lines.append("Do not add unsupported filler or duplicate claims.")
        if composition_mode:
            constraint_lines.append(
                "Omit optional sections only when their resolved render source is genuinely empty; do not restore excluded employment, projects, certifications, or skills to satisfy an evidence allowlist."
            )
        else:
            constraint_lines.append(
                "Omit optional sections deterministically when space is constrained: publications, certifications, languages, then projects."
            )
    if target_sections:
        normalized_targets = [str(item).strip().lower() for item in target_sections if str(item).strip()]
        constraint_lines.append(
            "Return and modify only these section keys: " + ", ".join(normalized_targets)
        )
        constraint_lines.append("Do not return unrelated sections or alter their content.")

    if config is not None:
        composition = (config.get("cv") or {}).get("composition") or {}
        for section_key, section_cfg in composition.items():
            if isinstance(section_cfg, dict) and not section_cfg.get("enabled", True):
                display_name = CV_SECTION_KEY_TO_NAME.get(section_key, section_key.title())
                constraint_lines.append(
                    f"Do NOT include a '{display_name}' section."
                )
    requirement_coverage = [
        dict(item)
        for item in list(gap.get("requirement_coverage") or [])
        if isinstance(item, dict)
    ]
    if requirement_coverage:
        supported = [
            str(item.get("requirement") or "").strip()
            for item in requirement_coverage
            if (
                str(item.get("selected_support") or "").strip().lower() == "verified"
                or (
                    not str(item.get("selected_support") or "").strip()
                    and str(item.get("support_strength") or "").strip().lower() == "supported"
                )
            )
            and str(item.get("requirement") or "").strip()
        ]
        unsupported = [
            str(item.get("requirement") or "").strip()
            for item in requirement_coverage
            if (
                str(item.get("selected_support") or "").strip().lower() == "unsupported"
                or (
                    not str(item.get("selected_support") or "").strip()
                    and str(item.get("support_strength") or "").strip().lower() == "unsupported"
                )
            )
            and str(item.get("requirement") or "").strip()
        ]
        non_authoritative = [
            str(item.get("requirement") or "").strip()
            for item in requirement_coverage
            if str(item.get("selected_support") or "").strip().lower()
            in {"relevant_unverified", "not_selected"}
            and str(item.get("requirement") or "").strip()
        ]
        if supported:
            constraint_lines.append(
                "Prioritize these strongly supported requirements: " + ", ".join(supported)
            )
        if unsupported:
            constraint_lines.append(
                "Treat these requirements as unsupported unless explicit evidence is present: "
                + ", ".join(unsupported)
            )
        if non_authoritative:
            constraint_lines.append(
                "Treat these requirements as non-authoritative for generation: "
                + ", ".join(non_authoritative)
            )
    section_confidence_hints = dict(gap.get("section_confidence_hints") or {})
    if section_confidence_hints:
        hints_text = ", ".join(
            f"{section}={str(level)}"
            for section, level in section_confidence_hints.items()
            if str(section).strip() and str(level).strip()
        )
        if hints_text:
            constraint_lines.append("Section confidence hints: " + hints_text)
    if any(str(item.get("evidence_type") or "") == "experience_entry" for item in evidence):
        constraint_lines.append(
            "For the Experience section, emphasize the bullets most relevant to the target JD."
        )
        constraint_lines.append(
            "For the Experience section, summarize or combine grounded facts where helpful."
        )
    if evidence:
        if composition_mode:
            constraint_lines.append(
                "Selected evidence controls job-specific relevance, emphasis, and claim support; only resolved render records remain eligible as factual content."
            )
            constraint_lines.append(
                "Do not invent job-specific claims or present evidence IDs, provenance, or internal metadata in the recruiter-facing CV."
            )
        else:
            constraint_lines.append(
                "Stay within the selected evidence bundle for this job."
            )
            constraint_lines.append(
                "If a responsibility, domain, or role-positioning claim is not supported by the selected evidence, omit it."
            )
        if not composition_mode:
            if has_approved_job_claims:
                constraint_lines.append(
                    "Every summary, experience bullet, and project bullet must be supported by selected evidence text; do not use profile-only technologies or claims."
                )
            elif allow_baseline_profile:
                constraint_lines.append(
                    "Use baseline profile records for factual sections, and use the selected evidence bundle only to tailor job-specific positioning; do not invent facts."
                )
            else:
                constraint_lines.append(
                    "Every summary, experience bullet, and project bullet must be supported by selected evidence text; do not use profile-only technologies or claims."
                )

    resolved_language = _resolve_cv_language(jd, config)
    language_label = _cv_language_label(resolved_language)
    constraint_lines.append(
        f"Write all recruiter-facing narrative in {language_label}; preserve official titles, proper names, and recognized technical terms."
    )
    constraints = "\n".join(constraint_lines) or "(no specific constraints)"
    filtered_template = _filter_template_by_enabled_sections(template, enabled_section_names)
    section_evidence_lines: list[str] = []
    if composition_mode:
        selected_records = content_plan.get("records_selected_for_render") if isinstance(content_plan, dict) else None
        compact_experience, compact_projects = _build_compact_writer_section_records(prompt_profile)
        if "Experience" in enabled_section_names or not enabled_section_names:
            if compact_experience:
                section_evidence_lines.append(
                    "Use these resolved canonical Experience records (preserve record_id and evidence IDs; write tailored overview, functional_clarifier, and bullets only):\n"
                    + json.dumps(compact_experience, ensure_ascii=False)
                )
            elif isinstance(selected_records, dict) and "experience" in selected_records:
                section_evidence_lines.append(
                    "Experience selection is explicitly empty ([]): return \"experience\": []."
                )
        if "Projects" in enabled_section_names or not enabled_section_names:
            if compact_projects:
                section_evidence_lines.append(
                    "Use these resolved canonical Project records (preserve record_id; write tailored overview/bullets only):\n"
                    + json.dumps(compact_projects, ensure_ascii=False)
                )
            elif isinstance(selected_records, dict) and "projects" in selected_records:
                section_evidence_lines.append(
                    "Projects selection is explicitly empty ([]): return \"projects\": []."
                )
    if composition_mode and isinstance(prompt_profile, dict):
        skill_options = flatten_skills(prompt_profile)
        if skill_options:
            section_evidence_lines.append(
                "Authorized Skills candidates (select only relevant items): " + json.dumps(skill_options, ensure_ascii=False)
            )
        certificate_options = []
        for item in list(prompt_profile.get("certifications") or []):
            if not isinstance(item, dict):
                continue
            record_id = str(item.get("canonical_record_id") or item.get("record_id") or item.get("id") or "").strip()
            topics = _project_certificate_focus(item, limit=None)
            if record_id and topics:
                certificate_options.append({"record_id": record_id, "focus_topics": topics})
        if certificate_options:
            section_evidence_lines.append(
                "Authorized certificate Focus candidates; select only these topics for matching records: "
                + json.dumps(certificate_options, ensure_ascii=False)
            )
    if "Certifications" in enabled_section_names:
        cert_policy = certification_policy_decisions(
            config=config,
            profile=prompt_profile,
            evidence_selected_certifications=[],
        )
        certification_lines = certification_evidence_lines(cert_policy)
        if certification_lines:
            section_evidence_lines.append(
                "Use these candidate certifications when filling the Certifications section:\n"
                + "\n".join(f"- {line}" for line in certification_lines)
            )
    if "Languages" in enabled_section_names:
        language_lines = _format_language_lines(prompt_profile)
        if language_lines:
            section_evidence_lines.append(
                "Use these candidate languages when filling the Languages section:\n"
                + "\n".join(f"- {line}" for line in language_lines)
            )
    if "Education" in enabled_section_names:
        education_lines = _format_education_lines(prompt_profile)
        if education_lines:
            section_evidence_lines.append(
                "Use these candidate education entries when filling the Education section:\n"
                + "\n".join(f"- {line}" for line in education_lines)
            )
    section_evidence = "\n\n".join(section_evidence_lines) or "(no additional section-specific evidence)"
    analysis_summary_lines: list[str] = []
    if evidence_selection_summary:
        selected_count = evidence_selection_summary.get("selected_evidence_count")
        if selected_count is not None:
            analysis_summary_lines.append(
                f"Selected evidence count: {selected_count}"
            )
        selected_ids = _coerce_string_list(
            evidence_selection_summary.get("selected_evidence_ids")
        )
        if selected_ids:
            analysis_summary_lines.append(
                "Selected evidence ids: " + ", ".join(selected_ids)
            )
        channel_counts = evidence_selection_summary.get("channel_counts")
        if isinstance(channel_counts, dict) and channel_counts:
            ordered_counts = ", ".join(
                f"{key}={channel_counts[key]}"
                for key in sorted(channel_counts)
            )
            analysis_summary_lines.append(
                "Evidence channel counts: " + ordered_counts
            )
    analysis_summary = "\n".join(analysis_summary_lines) or "(no analysis summary available)"
    return {
        "title": title,
        "required_skills": ", ".join(required_skills) or "(none specified)",
        "job_context": job_context,
        "selected_evidence": evidence_lines,
        "evidence_usage_guidance": evidence_usage_guidance,
        "analysis_summary": analysis_summary,
        "constraints": constraints,
        "allowed_skills": ", ".join(allowed_skills) or "(none)",
        "allowed_certifications": ", ".join(allowed_certifications) or "(none)",
        "section_evidence": section_evidence,
        "output_template": filtered_template,
    }


def _build_default_sections(
    *,
    profile: dict[str, Any] | None,
    jd: dict[str, Any],
) -> dict[str, Any]:
    return {
        "header": {
            "name": str((profile or {}).get("name") or "").strip(),
            "title": str(jd.get("title") or "").strip(),
            "location": _profile_contact_value(profile, "location"),
            "contact": {
                "email": _profile_contact_value(profile, "email"),
                "phone": _profile_contact_value(profile, "phone"),
                "linkedin": _profile_contact_value(profile, "linkedin"),
                "github": _profile_contact_value(profile, "github"),
            },
        },
        "summary": {"text": ""},
        "experience": [],
        "projects": [],
        "education": [],
        "skills": {"groups": []},
        "certifications": [],
        "publications": [],
        "languages": [],
    }


def build_empty_structured_cv(
    *,
    jd: dict[str, Any],
    profile: dict[str, Any] | None,
    config: dict[str, Any],
    fit_classification: str,
) -> dict[str, Any]:
    """Return the canonical empty structured CV document for one generation run."""
    cv_cfg = config.get("cv") or {}
    return {
        "schema_version": STRUCTURED_CV_SCHEMA_VERSION,
        "preset": str(cv_cfg.get("preset") or ""),
        "locale": _resolve_cv_language(jd, config),
        "job_url": str(jd.get("job_url") or ""),
        "fit_classification": str(fit_classification or "unclassified"),
        "target_role": str(jd.get("title") or ""),
        "sections": _build_default_sections(profile=profile, jd=jd),
    }


def build_live_structured_cv_response_schema(
    config: dict[str, Any] | None = None,
    *,
    writer_only: bool = False,
) -> dict[str, Any]:
    nullable_string_schema = {
        "anyOf": [
            {"type": "string"},
            {"type": "null"},
        ]
    }
    bullet_schema = {
        "type": "string",
    }
    required_sections = [
        "header",
        "summary",
        "experience",
        "projects",
        "education",
        "skills",
        "certifications",
        "publications",
        "languages",
    ]
    if config is not None:
        if get_cv_renderer_strategy(config) == "mycvs_v1":
            required_sections = ["header", "summary"]
        else:
            required_sections = ["header", *get_required_structured_section_keys(config)]
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["sections"],
        "properties": {
            "sections": {
                "type": "object",
                "additionalProperties": False,
                "required": required_sections,
                "properties": {
                    "header": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name", "title", "location", "contact"],
                        "properties": {
                            "name": {"type": "string"},
                            "title": {"type": "string"},
                            "location": nullable_string_schema,
                            "contact": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["email", "phone", "linkedin", "github"],
                                "properties": {
                                    "email": nullable_string_schema,
                                    "phone": nullable_string_schema,
                                    "linkedin": nullable_string_schema,
                                    "github": nullable_string_schema,
                                },
                            },
                        },
                    },
                    "summary": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["text"],
                        "properties": {
                            "text": {"type": "string"},
                        },
                    },
                    "experience": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["role", "company", "start", "end", "location", "overview", "bullets"],
                            "properties": {
                                "role": {"type": "string"},
                                "company": {"type": "string"},
                                "start": nullable_string_schema,
                                "end": nullable_string_schema,
                                "location": nullable_string_schema,
                                "overview": nullable_string_schema,
                                "bullets": {"type": "array", "items": bullet_schema},
                            },
                        },
                    },
                    "projects": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["name", "context", "url", "overview", "bullets"],
                            "properties": {
                                "name": {"type": "string"},
                                "context": nullable_string_schema,
                                "url": nullable_string_schema,
                                "overview": nullable_string_schema,
                                "bullets": {"type": "array", "items": bullet_schema},
                            },
                        },
                    },
                    "education": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["degree", "institution", "field", "start", "end"],
                            "properties": {
                                "degree": {"type": "string"},
                                "institution": {"type": "string"},
                                "field": nullable_string_schema,
                                "start": nullable_string_schema,
                                "end": nullable_string_schema,
                            },
                        },
                    },
                    "skills": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["groups"],
                        "properties": {
                            "groups": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["label", "items"],
                                    "properties": {
                                        "label": {"type": "string"},
                                        "items": {"type": "array", "items": {"type": "string"}},
                                    },
                                },
                            },
                        },
                    },
                    "certifications": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["name", "issuer", "year", "url"],
                            "properties": {
                                "name": {"type": "string"},
                                "issuer": nullable_string_schema,
                                "year": nullable_string_schema,
                                "url": nullable_string_schema,
                            },
                        },
                    },
                    "publications": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["title", "publisher", "year"],
                            "properties": {
                                "title": {"type": "string"},
                                "publisher": nullable_string_schema,
                                "year": nullable_string_schema,
                            },
                        },
                    },
                    "languages": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["name", "level"],
                            "properties": {
                                "name": {"type": "string"},
                                "level": nullable_string_schema,
                            },
                        },
                    },
                },
            },
        },
    }
    if writer_only:
        sections_schema = schema["properties"]["sections"]
        sections_schema["required"] = ["summary"]
        sections_schema["additionalProperties"] = False
        section_properties = sections_schema["properties"]
        section_properties["header"]["additionalProperties"] = False
        section_properties["header"]["required"] = []
        section_properties["header"]["properties"] = {}
        writer_shapes = {
            "experience": {"record_id": {"type": "string"}, "overview": nullable_string_schema, "functional_clarifier": nullable_string_schema, "supporting_evidence_ids": {"type": "array", "items": {"type": "string"}}, "bullets": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["text", "evidence_ids"], "properties": {"text": {"type": "string"}, "evidence_ids": {"type": "array", "items": {"type": "string"}}}}}},
            "projects": {"record_id": {"type": "string"}, "overview": nullable_string_schema, "functional_clarifier": nullable_string_schema, "selected_tags": {"type": "array", "items": {"type": "string"}}, "bullets": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["text", "evidence_ids"], "properties": {"text": {"type": "string"}, "evidence_ids": {"type": "array", "items": {"type": "string"}}}}}},
            "education": {"record_id": {"type": "string"}, "details": nullable_string_schema},
            "certifications": {"record_id": {"type": "string"}, "details": nullable_string_schema, "selected_focus_topics": {"type": "array", "items": {"type": "string"}}},
            "publications": {"record_id": {"type": "string"}, "details": nullable_string_schema},
            "languages": {"record_id": {"type": "string"}},
        }
        for section_name, properties in writer_shapes.items():
            section = section_properties[section_name]
            section["additionalProperties"] = False
            section["items"]["additionalProperties"] = False
            section["items"]["properties"] = properties
            section["items"]["required"] = []
        section_properties["skills"]["additionalProperties"] = False
        section_properties["skills"]["required"] = []
        section_properties["skills"]["properties"] = {
            "selected_skills": {"type": "array", "items": {"type": "string"}}
        }
    return schema

def validate_structured_cv(
    structured_cv: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> None:
    """Validate the canonical structured CV document shape."""
    required_keys = (
        "schema_version",
        "preset",
        "locale",
        "job_url",
        "fit_classification",
        "target_role",
        "sections",
    )
    missing_keys = [key for key in required_keys if key not in structured_cv]
    if missing_keys:
        raise ValueError(f"Structured CV missing required keys: {', '.join(missing_keys)}")

    sections = structured_cv.get("sections")
    if not isinstance(sections, dict):
        raise ValueError("Structured CV sections must be an object")

    required_sections = set(CV_STRUCTURED_SECTION_KEYS)
    if config is not None:
        if get_cv_renderer_strategy(config) == "mycvs_v1":
            required_sections = {"header", "summary"}
        else:
            required_sections = {"header", *get_required_structured_section_keys(config)}
    missing_sections = [key for key in required_sections if key not in sections]
    if missing_sections:
        raise ValueError(f"Structured CV missing required sections: {', '.join(missing_sections)}")

    if not isinstance(sections["header"], dict):
        raise ValueError("Structured CV header section must be an object")
    if "summary" in sections and not isinstance(sections["summary"], dict):
        raise ValueError("Structured CV summary section must be an object")
    if "skills" in sections and not isinstance(sections["skills"], dict):
        raise ValueError("Structured CV skills section must be an object")

    for list_section in ("experience", "projects", "education", "certifications", "publications", "languages"):
        if list_section in sections and not isinstance(sections[list_section], list):
            raise ValueError(f"Structured CV {list_section} section must be a list")

    if "skills" in sections:
        groups = sections["skills"].get("groups")
        if not isinstance(groups, list):
            raise ValueError("Structured CV skills.groups must be a list")
        for group in groups:
            if not isinstance(group, dict):
                raise ValueError("Structured CV skills.groups entries must be objects")
            if not isinstance(group.get("label"), str) or not group.get("label", "").strip():
                raise ValueError("Structured CV skills.groups entries require a non-empty label")
            if not isinstance(group.get("items"), list):
                raise ValueError("Structured CV skills.groups entries require list items")
            if not all(isinstance(item, str) for item in group["items"]):
                raise ValueError("Structured CV skills.groups items must be strings")


def _extract_json_payload(response_text: str) -> dict[str, Any]:
    stripped = response_text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3:
            stripped = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("Model response did not contain a JSON object") from None
        parsed = json.loads(stripped[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Structured CV response must be a JSON object")
    return parsed


def _normalize_contact(raw_header: dict[str, Any], default_header: dict[str, Any]) -> dict[str, Any]:
    raw_contact = raw_header.get("contact")
    default_contact = default_header["contact"]
    if not isinstance(raw_contact, dict):
        raw_contact = {}
    return {
        "email": str(raw_contact.get("email") or default_contact.get("email") or "").strip() or None,
        "phone": str(raw_contact.get("phone") or default_contact.get("phone") or "").strip() or None,
        "linkedin": str(raw_contact.get("linkedin") or default_contact.get("linkedin") or "").strip() or None,
        "github": str(raw_contact.get("github") or default_contact.get("github") or "").strip() or None,
    }


_PROSE_PLACEHOLDER_TOKENS = frozenset({
    "",
    "none",
    "null",
    "n/a",
    "na",
    "not specified",
    "not provided",
    "none provided",
    "unknown",
    "tbd",
    "to be determined",
    "placeholder",
    "sample",
    "example",
    "not applicable",
    "no data",
    "no details",
    "no information",
})

_MAX_CANONICAL_PROJECTED_BULLETS = 8
_EXPERIENCE_EVIDENCE_KINDS = frozenset({
    "work_achievement",
    "work_responsibility",
    "achievement",
    "volunteer_contribution",
    "overview",
})
_PROJECT_EVIDENCE_KINDS = frozenset({
    "project_highlight",
    "academic_project",
    "achievement",
    "work_achievement",
    "overview",
})


def _is_prose_placeholder(value: Any) -> bool:
    if _is_placeholder_token(value):
        return True
    normalized = _normalize_placeholder_token(value).rstrip(".:;")
    return normalized in _PROSE_PLACEHOLDER_TOKENS


def _clean_prose_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or _is_prose_placeholder(cleaned):
        return None
    return cleaned


def _normalize_prose_bullets(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        text = raw.get("text") if isinstance(raw, dict) else raw
        cleaned = _clean_prose_text(text)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result

def _normalize_linked_prose_bullets(values: Any) -> list[Any]:
    if not isinstance(values, list):
        return []
    if not any(isinstance(value, dict) for value in values):
        return _normalize_prose_bullets(values)
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, dict):
            continue
        text = _clean_prose_text(raw.get("text"))
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        result.append({"text": text, "evidence_ids": _mycvs_list(raw.get("evidence_ids"))})
    return result


def _project_section_record_prose(
    item: dict[str, Any],
    *,
    section_key: str,
    max_evidence_bullets: int = _MAX_CANONICAL_PROJECTED_BULLETS,
) -> dict[str, Any]:
    """Shared bounded prose projection for Experience and Projects records."""
    overview = next(
        (
            cleaned
            for key in ("overview", "summary", "description")
            if (cleaned := _clean_prose_text(item.get(key))) is not None
            and (section_key != "projects" or _mycvs_visible_project_overview(cleaned, item) is not None)
        ),
        None,
    )
    functional_clarifier = _clean_prose_text(item.get("functional_clarifier"))
    configured_cap = item.get("_bullet_budget")
    try:
        bullet_cap = max(0, int(configured_cap)) if configured_cap is not None else max_evidence_bullets
    except (TypeError, ValueError):
        bullet_cap = max_evidence_bullets
    prioritized_ids = {
        str(value).strip().casefold()
        for value in list(item.get("_prioritized_evidence_ids") or [])
        if str(value).strip()
    }
    candidates: list[dict[str, Any]] = []
    project_name = str(item.get("name") or item.get("title") or "").strip().casefold()
    supported_kinds = _EXPERIENCE_EVIDENCE_KINDS if section_key == "experience" else _PROJECT_EVIDENCE_KINDS
    def add_candidate(raw: Any, *, evidence_kind: str | None = None, evidence_title: str = "") -> None:
        text = _clean_prose_text(raw.get("text") if isinstance(raw, dict) else raw)
        if not text:
            return
        if section_key == "projects" and evidence_kind:
            if evidence_title == "technology stack":
                return
            if evidence_title == "project context" and project_name and text.casefold() == project_name:
                return
        if overview and text.casefold() == overview.casefold():
            return
        if section_key == "projects" and text.casefold() == str(item.get("business_value") or "").strip().casefold():
            return
        raw_id = raw.get("id") or raw.get("evidence_id") if isinstance(raw, dict) else None
        candidate = next((entry for entry in candidates if entry["text"].casefold() == text.casefold()), None)
        if candidate is None:
            candidate = {"text": text, "evidence_ids": [], "index": len(candidates)}
            candidates.append(candidate)
        if raw_id:
            evidence_id = str(raw_id).strip()
            if evidence_id and evidence_id.casefold() not in {value.casefold() for value in candidate["evidence_ids"]}:
                candidate["evidence_ids"].append(evidence_id)
    for field in ("bullets", "achievements", "highlights"):
        raw_list = item.get(field)
        if isinstance(raw_list, list):
            for entry in raw_list:
                add_candidate(entry)
    raw_evidence = item.get("evidence")
    if isinstance(raw_evidence, list):
        for entry in raw_evidence:
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get("kind") or "").strip().lower()
            title = str(entry.get("title") or "").strip().casefold()
            text = _clean_prose_text(entry.get("text"))
            if not text or (kind and kind not in supported_kinds):
                continue
            if kind == "overview" or entry.get("is_overview") is True:
                if overview is None and not (
                    section_key == "projects" and _is_identity_only_overview(text, item)
                ):
                    overview = text
                continue
            if section_key == "projects" and title == "project context":
                if overview is None and not _is_identity_only_overview(text, item):
                    overview = text
                continue
            add_candidate(entry, evidence_kind=kind, evidence_title=title)
    seen: set[str] = set()
    bullets: list[str] = []
    ordered = sorted(candidates, key=lambda entry: (0 if prioritized_ids.intersection(value.casefold() for value in entry["evidence_ids"]) else 1, 0 if re.search(r"(?:\d+\+|\d+%|[€$£]\s*\d|\d+\s+(?:markets?|projects?|products?|customers?|users?|teams?|years?|months?|interviews?|SKUs?|records?|campaigns?|concepts?|percent))", entry["text"], re.IGNORECASE) else 1, entry["index"]))
    bullet_evidence: dict[str, list[str]] = {}
    for entry in ordered:
        text = entry["text"]
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        bullets.append(text)
        if entry["evidence_ids"]:
            bullet_evidence[text.casefold()] = entry["evidence_ids"]
        if len(bullets) >= bullet_cap:
            break
    return {
        "overview": overview,
        "functional_clarifier": functional_clarifier,
        "bullets": bullets,
        "available_bullets": [
            {"text": entry["text"], "evidence_ids": list(entry["evidence_ids"])}
            for entry in ordered
        ],
        "bullet_evidence": bullet_evidence,
    }

def _build_compact_writer_section_records(
    profile: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(profile, dict):
        return [], []
    experiences: list[dict[str, Any]] = []
    for item in list(profile.get("experiences") or []):
        if not isinstance(item, dict):
            continue
        prose = _project_section_record_prose(item, section_key="experience")
        record_id = str(
            item.get("canonical_record_id") or item.get("record_id") or item.get("id") or item.get("evidence_id") or ""
        ).strip()
        compact: dict[str, Any] = {}
        if record_id:
            compact["record_id"] = record_id
        for out_key, in_keys in (
            ("role", ("role", "title")),
            ("company", ("company", "employer")),
            ("start", ("start", "start_date")),
            ("end", ("end", "end_date")),
            ("location", ("location",)),
        ):
            value = next((str(item.get(k) or "").strip() for k in in_keys if str(item.get(k) or "").strip()), "")
            if value:
                compact[out_key] = value
        if prose["overview"]:
            compact["overview"] = prose["overview"]
        if prose["functional_clarifier"]:
            compact["functional_clarifier"] = prose["functional_clarifier"]
        if support_ids := _mycvs_support_evidence_ids(item):
            compact["supporting_evidence_ids"] = support_ids
        if isinstance(item.get("evidence"), list):
            compact["evidence"] = [
                {"id": evidence.get("id") or evidence.get("evidence_id"), **{key: evidence[key] for key in ("kind", "title", "text") if evidence.get(key)}}
                for evidence in item["evidence"]
                if isinstance(evidence, dict) and (evidence.get("id") or evidence.get("evidence_id"))
            ]
        if prose["bullets"]:
            compact["bullets"] = [
                {"text": bullet, "evidence_ids": prose["bullet_evidence"].get(bullet.casefold(), [])}
                for bullet in prose["bullets"]
            ]
            compact["available_bullets"] = prose["available_bullets"]
        if compact:
            experiences.append(compact)

    projects: list[dict[str, Any]] = []
    for item in list(profile.get("projects") or []):
        if not isinstance(item, dict):
            continue
        prose = _project_section_record_prose(item, section_key="projects")
        record_id = str(
            item.get("canonical_record_id") or item.get("record_id") or item.get("id") or item.get("evidence_id") or ""
        ).strip()
        compact = {}
        if record_id:
            compact["record_id"] = record_id
        for out_key, in_keys in (
            ("name", ("name", "title")),
            ("context", ("context", "technologies")),
            ("url", ("url", "link")),
            ("start", ("start", "start_date")),
            ("end", ("end", "end_date")),
        ):
            value = next((str(item.get(k) or "").strip() for k in in_keys if str(item.get(k) or "").strip()), "")
            if value:
                compact[out_key] = value
        if prose["overview"]:
            compact["overview"] = prose["overview"]
        raw_tags = [
            value
            for key in ("capability_tags", "method_tags", "domain_tags", "responsibility_themes", "technology_tags", "tech_stack", "technologies", "display_tags")
            for value in (item.get(key) if isinstance(item.get(key), list) else [item.get(key)])
            if value
        ]
        if raw_tags:
            _, compact["available_tags"] = _normalize_project_technology_tags(raw_tags, limit=None)
        if _clean_prose_text(item.get("business_value")):
            compact["business_value"] = _clean_prose_text(item.get("business_value"))
        if prose["functional_clarifier"]:
            compact["functional_clarifier"] = prose["functional_clarifier"]
        if prose["bullets"]:
            compact["bullets"] = [
                {"text": bullet, "evidence_ids": prose["bullet_evidence"].get(bullet.casefold(), [])}
                for bullet in prose["bullets"]
            ]
            compact["available_bullets"] = prose["available_bullets"]
        if compact:
            projects.append(compact)
    return experiences, projects


def _normalize_bullets(values: Any) -> list[str]:
    return _normalize_prose_bullets(values)


def _coerce_object_list(values: Any) -> list[dict[str, Any]]:
    if not isinstance(values, list):
        return []
    result: list[dict[str, Any]] = []
    for value in values:
        if isinstance(value, dict):
            result.append(value)
    return result


def _with_canonical_record_id(entry: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    record_id = str(
        source.get("canonical_record_id") or source.get("record_id") or source.get("id") or ""
    ).strip()
    if record_id:
        entry["canonical_record_id"] = record_id
    return entry


def _normalize_placeholder_token(value: Any) -> str:
    return _shared_normalize_placeholder_token(value)


def _is_placeholder_token(value: Any) -> bool:
    return _shared_is_placeholder_token(value)


def _has_canonical_record_id(entry: dict[str, Any]) -> bool:
    return any(
        _clean_prose_text(entry.get(key)) is not None
        for key in ("canonical_record_id", "record_id", "id")
    )


def _is_synthetic_education_entry(entry: dict[str, Any]) -> bool:
    if _has_canonical_record_id(entry) or _clean_prose_text(entry.get("details")) is not None:
        return False
    degree = entry.get("degree")
    institution = entry.get("institution")
    field = entry.get("field")
    start = entry.get("start")
    end = entry.get("end")
    all_placeholder = all(
        _is_placeholder_token(value)
        for value in (degree, institution, field, start, end)
    )
    if all_placeholder:
        return True
    if _is_placeholder_token(degree) and _is_placeholder_token(institution):
        if _is_placeholder_token(start) and _is_placeholder_token(end):
            return True
    return False


def _section_enabled(config: dict[str, Any], section_key: str) -> bool:
    composition = ((config.get("cv") or {}).get("composition") or {})
    section_cfg = composition.get(section_key)
    if not isinstance(section_cfg, dict):
        return True
    return bool(section_cfg.get("enabled", True))

def _is_synthetic_experience_entry(entry: dict[str, Any]) -> bool:
    if _has_canonical_record_id(entry):
        return False
    if _clean_prose_text(entry.get("overview")) is not None:
        return False
    if _clean_prose_text(entry.get("functional_clarifier")) is not None:
        return False
    bullets = [bullet for bullet in (entry.get("bullets") or []) if isinstance(bullet, str)]
    if any(not _is_prose_placeholder(bullet) for bullet in bullets):
        return False
    return all(
        _is_placeholder_token(value)
        for value in (
            entry.get("role"),
            entry.get("company"),
            entry.get("start"),
            entry.get("end"),
            entry.get("location"),
        )
    )

def _is_synthetic_projects_entry(entry: dict[str, Any]) -> bool:
    if _has_canonical_record_id(entry):
        return False
    if _clean_prose_text(entry.get("overview")) is not None:
        return False
    if _clean_prose_text(entry.get("functional_clarifier")) is not None:
        return False
    if _clean_prose_text(entry.get("url")) is not None:
        return False
    bullets = [bullet for bullet in (entry.get("bullets") or []) if isinstance(bullet, str)]
    if any(not _is_prose_placeholder(bullet) for bullet in bullets):
        return False
    return _is_placeholder_token(entry.get("name")) and _is_placeholder_token(entry.get("context"))

def _is_synthetic_certifications_entry(entry: dict[str, Any]) -> bool:
    if _has_canonical_record_id(entry) or _clean_prose_text(entry.get("details")) is not None:
        return False
    return all(
        _is_placeholder_token(value)
        for value in (entry.get("name"), entry.get("issuer"), entry.get("year"))
    )

def _is_synthetic_publications_entry(entry: dict[str, Any]) -> bool:
    if _has_canonical_record_id(entry) or _clean_prose_text(entry.get("details")) is not None:
        return False
    return all(
        _is_placeholder_token(value)
        for value in (entry.get("title"), entry.get("publisher"), entry.get("year"))
    )

def _is_synthetic_languages_entry(entry: dict[str, Any]) -> bool:
    if _has_canonical_record_id(entry):
        return False
    return all(
        _is_placeholder_token(value)
        for value in (entry.get("name"), entry.get("level"))
    )

def _sanitize_section_entries(
    section_key: str,
    entries: list[dict[str, Any]],
    *,
    config: dict[str, Any],
    ignore_enabled: bool = False,
) -> list[dict[str, Any]]:
    if not ignore_enabled and not _section_enabled(config, section_key):
        return []
    checks = {
        "education": _is_synthetic_education_entry,
        "experience": _is_synthetic_experience_entry,
        "projects": _is_synthetic_projects_entry,
        "certifications": _is_synthetic_certifications_entry,
        "publications": _is_synthetic_publications_entry,
        "languages": _is_synthetic_languages_entry,
    }
    checker = checks.get(section_key)
    if checker is None:
        return entries
    return [entry for entry in entries if not checker(entry)]


def _sanitize_education_entries(
    education_entries: list[dict[str, Any]],
    *,
    config: dict[str, Any],
    ignore_enabled: bool = False,
) -> list[dict[str, Any]]:
    return _sanitize_section_entries(
        "education", education_entries, config=config, ignore_enabled=ignore_enabled
    )

def _normalize_header_section(
    raw_sections: dict[str, Any],
    default_sections: dict[str, Any],
    *,
    canonical_only: bool = False,
) -> dict[str, Any]:
    raw_header = raw_sections.get("header")
    if canonical_only or not isinstance(raw_header, dict):
        raw_header = {}
    return {
        "name": str(raw_header.get("name") or default_sections["header"]["name"]).strip(),
        "title": str(raw_header.get("title") or default_sections["header"]["title"]).strip(),
        "location": str(raw_header.get("location") or default_sections["header"]["location"] or "").strip() or None,
        "contact": _normalize_contact(raw_header, default_sections["header"]),
    }

def _normalize_summary_section(raw_sections: dict[str, Any]) -> dict[str, str]:
    raw_summary = raw_sections.get("summary")
    if isinstance(raw_summary, dict):
        summary_text = str(raw_summary.get("text") or "").strip()
    elif isinstance(raw_summary, str):
        summary_text = raw_summary.strip()
    else:
        summary_text = ""
    return {"text": summary_text}

def _normalize_experience_section(raw_sections: dict[str, Any], *, config: dict[str, Any]) -> list[dict[str, Any]]:
    experience_entries: list[dict[str, Any]] = []
    for item in _coerce_object_list(raw_sections.get("experience")):
        entry = _with_canonical_record_id({
            "role": str(item.get("role") or "").strip(),
            "company": str(item.get("company") or "").strip(),
            "start": str(item.get("start") or "").strip() or None,
            "end": str(item.get("end") or "").strip() or None,
            "location": str(item.get("location") or "").strip() or None,
            "bullets": _normalize_linked_prose_bullets(item.get("bullets")),
            "supporting_evidence_ids": _mycvs_list(item.get("supporting_evidence_ids")),
        }, item)
        if (overview := _clean_prose_text(item.get("overview"))) is not None:
            entry["overview"] = overview
        if (clarifier := _clean_prose_text(item.get("functional_clarifier"))) is not None:
            entry["functional_clarifier"] = clarifier
        experience_entries.append(entry)
    return _sanitize_section_entries("experience", experience_entries, config=config)

def _normalize_projects_section(raw_sections: dict[str, Any], *, config: dict[str, Any]) -> list[dict[str, Any]]:
    project_entries: list[dict[str, Any]] = []
    for item in _coerce_object_list(raw_sections.get("projects")):
        entry = _with_canonical_record_id({
            "name": str(item.get("name") or "").strip(),
            "context": str(item.get("context") or "").strip() or None,
            "url": str(item.get("url") or item.get("link") or "").strip() or None,
            "bullets": _normalize_linked_prose_bullets(item.get("bullets")),
        }, item)
        for date_key in ("start", "end"):
            if str(item.get(date_key) or "").strip():
                entry[date_key] = str(item.get(date_key)).strip()
        if (overview := _clean_prose_text(item.get("overview"))) is not None:
            entry["overview"] = overview
        if (clarifier := _clean_prose_text(item.get("functional_clarifier"))) is not None:
            entry["functional_clarifier"] = clarifier
        if isinstance(item.get("selected_tags"), list):
            entry["selected_tags"] = _coerce_string_list(item["selected_tags"])
        project_entries.append(entry)
    return _sanitize_section_entries("projects", project_entries, config=config)

def _normalize_education_section(raw_sections: dict[str, Any], *, config: dict[str, Any]) -> list[dict[str, Any]]:
    education_entries: list[dict[str, Any]] = []
    for item in _coerce_object_list(raw_sections.get("education")):
        education_entries.append(
            _with_canonical_record_id({
                "degree": str(item.get("degree") or "").strip(),
                "institution": str(item.get("institution") or "").strip(),
                "field": str(item.get("field") or "").strip() or None,
                "start": str(item.get("start") or "").strip() or None,
                "end": str(item.get("end") or "").strip() or None,
            }, item)
        )
    return _sanitize_education_entries(education_entries, config=config)

def _normalize_skills_section(
    raw_sections: dict[str, Any],
    *,
    allowed_skill_set: set[str] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    raw_skills = raw_sections.get("skills")
    raw_groups = raw_skills.get("groups") if isinstance(raw_skills, dict) else []
    mycvs = get_cv_renderer_strategy(config or {}) == "mycvs_v1"
    normalized_groups: list[dict[str, Any]] = []
    grouped: dict[str, list[str]] = {label: [] for label in MYCVS_ALLOWED_SKILL_CATEGORIES}
    if isinstance(raw_groups, list):
        for group in raw_groups:
            if not isinstance(group, dict):
                continue
            items = _coerce_string_list(group.get("items"))
            if allowed_skill_set is not None:
                items = [
                    item
                    for item in items
                    if canonicalize_skill(item, config or {}) in allowed_skill_set
                ]
            if not items:
                continue
            raw_label = str(group.get("label") or "").strip()
            if not mycvs:
                normalized_groups.append({"label": raw_label, "items": items})
                continue
            label = _MYCVS_SKILL_CATEGORY_ALIASES.get(raw_label.casefold(), raw_label)
            if label not in grouped:
                continue
            grouped[label].extend(item for item in items if item.casefold() not in {value.casefold() for value in grouped[label]})
    if not mycvs:
        return {"groups": normalized_groups}
    return {"groups": [{"label": label, "items": grouped[label]} for label in MYCVS_ALLOWED_SKILL_CATEGORIES if grouped[label]]}


def _profile_for_content_plan(
    profile: dict[str, Any] | None,
    content_plan: dict[str, Any] | None,
) -> dict[str, Any]:
    """Project composition records without re-expanding excluded profile rows."""
    if not isinstance(profile, dict) or not isinstance(content_plan, dict):
        return profile if isinstance(profile, dict) else {}
    selected = content_plan.get("records_selected_for_render")
    if not isinstance(selected, dict):
        return profile
    projected = deepcopy(profile)
    for plan_key, profile_key in {
        "education": "education",
        "experience": "experiences",
        "projects": "projects",
        "certifications": "certifications",
        "skills": "skills",
        "languages": "languages",
        "publications": "publications",
    }.items():
        if plan_key in selected:
            projected[profile_key] = deepcopy(selected.get(plan_key) or [])
    return projected



MYCVS_ALLOWED_SKILL_CATEGORIES = (
    "Business / Domain Knowledge",
    "Programming",
    "Tools & Frameworks",
    "Languages",
)

_MYCVS_SKILL_CATEGORY_ALIASES = {
    "business / domain knowledge": "Business / Domain Knowledge",
    "core skills": "Business / Domain Knowledge",
    "business": "Business / Domain Knowledge",
    "domain": "Business / Domain Knowledge",
    "domain knowledge": "Business / Domain Knowledge",
    "business & domain": "Business / Domain Knowledge",
    "market intelligence": "Business / Domain Knowledge",
    "market research": "Business / Domain Knowledge",
    "pricing": "Business / Domain Knowledge",
    "analytics": "Business / Domain Knowledge",
    "business analysis": "Business / Domain Knowledge",
    "programming": "Programming",
    "programming languages": "Programming",
    "programming & engineering": "Programming",
    "tools & frameworks": "Tools & Frameworks",
    "tools": "Tools & Frameworks",
    "frameworks": "Tools & Frameworks",
    "business intelligence tools": "Tools & Frameworks",
    "analytics tools": "Tools & Frameworks",
    "analytics & bi": "Tools & Frameworks",
    "bi": "Tools & Frameworks",
    "cloud": "Tools & Frameworks",
    "devops": "Tools & Frameworks",
    "databases": "Tools & Frameworks",
}

_MYCVS_PROGRAMMING_SKILLS = {
    "python", "sql", "r", "java", "javascript", "typescript", "c++", "c#", "go", "scala", "bash", "vba",
}

_MYCVS_TOOL_SKILLS = {
    "microsoft excel", "excel", "power query", "microsoft power bi", "power bi", "dax", "powerpoint",
    "microsoft powerpoint", "bigquery", "google bigquery", "spss", "tableau", "git", "github",
    "github actions", "docker", "fastapi", "bruin", "microsoft agent framework", "mlflow", "pytest",
    "sqlite", "azure machine learning", "pandas", "numpy", "scikit-learn",
}

_MYCVS_SKILL_DISPLAY_NAMES = {
    "python": "Python",
    "terraform": "Terraform",
    "node.js": "Node.js",
    "pytest": "pytest",
    "mlops": "MLOps",
    "ai-assisted": "AI-Assisted",
    "sql": "SQL",
    "microsoft power bi": "Power BI",
    "power bi": "Power BI",
    "spss": "SPSS",
    "dax": "DAX",
    "api": "API",
    "ml": "ML",
    "ai": "AI",
    "vba": "VBA",
    "kpi": "KPI",
    "kpi reporting": "KPI Reporting",
    "github actions": "GitHub Actions",
    "github": "GitHub",
    "bigquery": "BigQuery",
    "google bigquery": "BigQuery",
    "power query": "Power Query",
    "powerpoint": "PowerPoint",
    "microsoft powerpoint": "Microsoft PowerPoint",
    "microsoft excel": "Microsoft Excel",
    "microsoft agent framework": "Microsoft Agent Framework",
    "fastapi": "FastAPI",
    "mlflow": "MLflow",
    "llm": "LLM",
    "llm infrastructure": "LLM Infrastructure",
    "context management": "Context Management",
    "agent-directed context management": "Agent-Directed Context Management",
    "ai-assisted software development": "AI-Assisted Software Development",
    "sqlite": "SQLite",
}


def _normalize_mycvs_display_terms(value: str) -> str:
    for source, display in sorted(_MYCVS_SKILL_DISPLAY_NAMES.items(), key=lambda item: -len(item[0])):
        value = re.sub(
            rf"(?<!\w){re.escape(source)}(?!\w)",
            lambda _: display,
            value,
            flags=re.IGNORECASE,
        )
    return value
def _resolve_mycvs_language_level(item: dict[str, Any]) -> str | None:
    level = str(item.get("level") or item.get("proficiency") or "").strip()
    if level:
        return level
    if item.get("native"):
        return "Native"
    rws = [str(item.get(k) or "").strip() for k in ("read", "write", "speak") if str(item.get(k) or "").strip()]
    if rws and len(set(rws)) == 1:
        return rws[0]
    return None


def _display_mycvs_language_level(item: dict[str, Any]) -> str | None:
    level = str(item.get("level") or "").strip()
    language = str(item.get("name") or item.get("language") or "").strip().casefold()
    return {
        ("english", "c1"): "Fluent",
        ("german", "b1"): "Intermediate",
        ("deutsch", "b1"): "Intermediate",
        ("vietnamese", "native"): "Native",
    }.get((language, level.casefold()), level or None)

def _resolve_mycvs_skill_category(value: str, raw_category: str, presentation_map: dict[str, Any]) -> str:
    val_key = value.casefold()
    pres = presentation_map.get(val_key) if isinstance(presentation_map, dict) else None
    if isinstance(pres, dict):
        mapped = str(pres.get("category") or "").strip()
        if mapped in MYCVS_ALLOWED_SKILL_CATEGORIES[:3]:
            return mapped
    cat_key = raw_category.strip().casefold()
    if cat_key in _MYCVS_SKILL_CATEGORY_ALIASES:
        return _MYCVS_SKILL_CATEGORY_ALIASES[cat_key]
    if val_key in _MYCVS_PROGRAMMING_SKILLS:
        return "Programming"
    if val_key in _MYCVS_TOOL_SKILLS:
        return "Tools & Frameworks"
    return "Business / Domain Knowledge"


def _mycvs_link_label(value: Any) -> str:
    label = _mycvs_line(value)
    unwrapped = False
    while True:
        label, count = re.subn(r"\[([^\[\]]+)\]\((?:<[^>\r\n]+>|[^)\r\n]+)\)", r"\1", label)
        if not count:
            break
        unwrapped = True
    if unwrapped:
        label = re.sub(r"^\[([^\[\]]+)\]$", r"\1", label)
    return label

def _mycvs_markdown_link(label: str, url: str) -> str:
    label = _mycvs_link_label(label)
    if any(ch in url for ch in (" ", "(", ")", "<", ">")):
        return f"[{label}](<{url}>)"
    return f"[{label}]({url})"


def _mycvs_compact_contact_label(value: str) -> str:
    text = _mycvs_line(value)
    text = re.sub(r"^https?://", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^www\.", "", text, flags=re.IGNORECASE)
    return text.rstrip("/")


def _is_identity_only_overview(overview: str, item: dict[str, Any]) -> bool:
    cleaned = _mycvs_line(overview)
    if not cleaned:
        return False
    if "|" in cleaned:
        identity_tokens = [
            _mycvs_line(item.get(k)).casefold()
            for k in ("role", "company", "location", "name", "url")
            if _mycvs_line(item.get(k))
        ]
        if identity_tokens and sum(1 for tok in identity_tokens if tok in cleaned.casefold()) >= min(2, len(identity_tokens)):
            return True
    url = _mycvs_line(item.get("url"))
    name = _mycvs_line(item.get("name"))
    def identity_key(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()

    cleaned_key = identity_key(cleaned)
    if name and cleaned_key == identity_key(name):
        return True
    if url and name and cleaned_key in {
        identity_key(f"{name} | {url}"), identity_key(f"{name} ({url})"),
    }:
        return True
    return False

def _mycvs_education_details(item: dict[str, Any]) -> str | None:
    details = [
        line.strip()
        for line in str(item.get("details") or "").splitlines()
        if line.strip() and not _is_placeholder_token(line.strip())
    ]
    semantic_lines = []
    thesis = _mycvs_line(item.get("thesis"))
    subjects = _mycvs_list(item.get("relevant_subjects"))
    gpa = _mycvs_line(item.get("gpa"))
    if thesis:
        semantic_lines.append(f"Thesis: {thesis}")
    if subjects:
        semantic_lines.append(f"Relevant subjects: {', '.join(subjects)}")
    if gpa:
        semantic_lines.append(f"GPA: {gpa}")
    semantic_prefixes = ("thesis:", "relevant subjects:", "gpa:")
    details = [line for line in details if not line.casefold().startswith(semantic_prefixes)]
    result = semantic_lines + details
    return "<br>".join(result) if result else None

def _mycvs_visible_project_overview(value: Any, item: dict[str, Any]) -> str | None:
    overview = _mycvs_line(value)
    if not overview or _is_placeholder_token(overview) or _is_identity_only_overview(overview, item):
        return None
    return overview

def _normalize_project_tag_display(value: str) -> str:
    normalized = _normalize_mycvs_display_terms(value)
    known = _MYCVS_SKILL_DISPLAY_NAMES.get(normalized.casefold())
    if known:
        return known
    if any(character.isupper() for character in normalized[1:]):
        return normalized
    return re.sub(
        r"[A-Za-z][A-Za-z0-9]*(?:[-'][A-Za-z][A-Za-z0-9]*)*",
        lambda match: match.group(0).title(),
        normalized,
    )

def _normalize_project_technology_tags(
    raw_stack: Any,
    relevance_tokens: set[str] | None = None,
    *,
    limit: int | None = 3,
) -> tuple[list[str], list[str]]:
    if isinstance(raw_stack, str):
        source = [raw_stack]
    elif isinstance(raw_stack, list):
        source = [str(value) for value in raw_stack if str(value).strip()]
    else:
        source = []
    canonical = [value.strip() for value in source if value.strip()]
    candidates: list[str] = []
    for value in source:
        # Category prefixes and common grouped delimiters are display syntax, not tag text.
        value = re.sub(r"^[A-Za-z][A-Za-z0-9 _-]{1,30}:\s*", "", value.strip())
        candidates.extend(part.strip() for part in re.split(r"[,;·|]|\s+/\s+", value) if part.strip())
    distinct: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        candidate = _normalize_project_tag_display(candidate)
        key = candidate.casefold()
        if key not in seen:
            seen.add(key)
            distinct.append(candidate)
    tokens = relevance_tokens or set()
    distinct = [
        value for value in distinct
        if not any(
            value.casefold() != other.casefold()
            and any(
                other_tokens[index:index + len(value_tokens)] == value_tokens
                for index in range(len(other_tokens) - len(value_tokens) + 1)
            )
            for other in distinct
            for value_tokens in [re.findall(r"[a-z0-9]+", value.casefold())]
            for other_tokens in [re.findall(r"[a-z0-9]+", other.casefold())]
            if value_tokens
        )
    ]
    ranked = sorted(enumerate(distinct), key=lambda pair: (
        -len(set(re.findall(r"[a-z0-9]+", pair[1].casefold())) & tokens), pair[0]
    ))
    return canonical, [value for _, value in ranked[:limit]] if limit is not None else [value for _, value in ranked]

def _canonical_profile_sections(
    profile: dict[str, Any] | None,
    *,
    config: dict[str, Any],
    relevance_tokens: set[str] | None = None,
) -> dict[str, Any]:
    """Project canonical profile records into the structured CV shape."""
    profile = profile if isinstance(profile, dict) else {}

    def rows(key: str) -> list[dict[str, Any]]:
        value = profile.get(key)
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    experiences = []
    for item in rows("experiences"):
        prose = _project_section_record_prose(item, section_key="experience")
        record = {
            "canonical_record_id": item.get("id") or item.get("record_id") or item.get("evidence_id"),
            "role": str(item.get("role") or item.get("title") or "").strip(),
            "company": str(item.get("company") or item.get("employer") or "").strip(),
            "start": str(item.get("start") or item.get("start_date") or "").strip() or None,
            "end": str(item.get("end") or item.get("end_date") or "").strip() or None,
            "location": str(item.get("location") or "").strip() or None,
            "overview": prose["overview"],
            "bullets": prose["bullets"],
            "_bullet_evidence": prose["bullet_evidence"],
            "_available_bullets": prose["available_bullets"],
            "supporting_evidence_ids": _mycvs_support_evidence_ids(item),
            "_source_evidence": deepcopy(item.get("evidence", [])) if isinstance(item.get("evidence"), list) else [],
        }
        if prose["functional_clarifier"]:
            record["functional_clarifier"] = prose["functional_clarifier"]
        experiences.append(record)
    projects = []
    for item in rows("projects"):
        prose = _project_section_record_prose(item, section_key="projects")
        raw_stack = [
            value
            for key in ("capability_tags", "method_tags", "domain_tags", "responsibility_themes", "technology_tags", "tech_stack", "technologies", "display_tags")
            for value in (item.get(key) if isinstance(item.get(key), list) else [item.get(key)])
            if value
        ]
        context_tags = item.get("context")
        if not raw_stack and isinstance(context_tags, str) and re.search(r"[,;·|]|\s+/\s+", context_tags):
            raw_stack = [context_tags]
        technology_evidence, tech_stack = _normalize_project_technology_tags(raw_stack, relevance_tokens)
        duration = str(item.get("duration") or "").strip()
        duration_parts = [part.strip() for part in re.split(r"\s+(?:-|\u2013|\u2014|to)\s+", duration) if part.strip()]
        record = {
            "canonical_record_id": item.get("id") or item.get("record_id") or item.get("evidence_id"),
            "name": str(item.get("name") or item.get("title") or "").strip(),
            "context": " · ".join(tech_stack) or None,
            "technology_stack": technology_evidence,
            "_available_tags": _normalize_project_technology_tags(raw_stack, limit=None)[1],
            "overview": prose["overview"],
            "business_value": _clean_prose_text(item.get("business_value")),
            "start": str(item.get("start") or item.get("start_date") or (duration_parts[0] if duration_parts else "")).strip() or None,
            "end": str(item.get("end") or item.get("end_date") or (duration_parts[1] if len(duration_parts) > 1 else "")).strip() or None,
            "url": str(item.get("url") or item.get("link") or "").strip() or None,
            "bullets": prose["bullets"],
            "_bullet_evidence": prose["bullet_evidence"],
            "_available_bullets": prose["available_bullets"],
        }
        if prose["functional_clarifier"]:
            record["functional_clarifier"] = prose["functional_clarifier"]
        projects.append(record)
    education = []
    education_config = (((config.get("cv") or {}).get("composition") or {}).get("education") or {})
    for item in rows("education"):
        base_detail = str(item.get("details") or item.get("description") or "").strip()
        courses = list(dict.fromkeys(
            str(value).strip()
            for value in list(item.get("relevant_subjects") or item.get("courses") or [])
            if str(value).strip()
        ))
        if relevance_tokens:
            courses = [
                value for _, value in sorted(
                    enumerate(courses),
                    key=lambda pair: (
                        -len(set(re.findall(r"[a-z0-9]+", pair[1].casefold())) & relevance_tokens),
                        pair[0],
                    ),
                )
            ]
        courses = courses[:5]
        gpa_val = str(item.get("gpa") or "").strip() if education_config.get("include_grade", True) else ""
        gpa_scale = str(item.get("gpa_scale") or item.get("grade_scale") or "").strip()
        if gpa_val and gpa_scale and gpa_scale not in gpa_val:
            gpa_display = f"{gpa_val} ({gpa_scale})"
        else:
            gpa_display = gpa_val
        thesis = item.get("thesis")
        thesis_mode = str((education_config.get("thesis") or {}).get("mode") or "inline").strip().lower()
        thesis_display = ""
        if thesis and thesis_mode != "off":
            thesis_title = thesis.get("title") if isinstance(thesis, dict) else thesis
            if str(thesis_title or "").strip():
                thesis_display = str(thesis_title).strip()
        detail_lines = [part for part in (
            f"Thesis: {thesis_display}" if thesis_display else "",
            f"Relevant subjects: {', '.join(courses)}" if courses else "",
            f"GPA: {gpa_display}" if gpa_display else "",
            base_detail,
        ) if part]
        education.append({
            "canonical_record_id": item.get("id") or item.get("record_id") or item.get("evidence_id"),
            "degree": str(item.get("degree") or item.get("qualification") or "").strip(),
            "institution": str(item.get("institution") or item.get("school") or "").strip(),
            "location": str(item.get("location") or "").strip() or None,
            "field": str(item.get("field") or item.get("major") or "").strip() or None,
            "start": str(item.get("start") or item.get("start_date") or "").strip() or None,
            "end": str(item.get("end") or item.get("end_date") or "").strip() or None,
            "relevant_subjects": courses or None,
            "gpa": gpa_display or None,
            "thesis": thesis_display or None,
            "details": "\n".join(detail_lines) or None,
        })
    certifications = []
    for item in _deduplicate_certification_records(rows("certifications")):
        certifications.append({
            "canonical_record_id": item.get("id") or item.get("record_id") or item.get("evidence_id"),
            "name": str(item.get("name") or item.get("title") or "").strip(),
            "issuer": str(item.get("issuer") or item.get("organization") or "").strip() or None,
            "year": str(item.get("year") or item.get("issue_date") or item.get("date") or "").strip() or None,
            "url": str(item.get("url") or item.get("link") or "").strip() or None,
            "details": str(item.get("details") or item.get("description") or "").strip() or None,
            "focus_topics": _project_certificate_focus(item, relevance_tokens),
            "_available_focus_topics": _project_certificate_focus(item, relevance_tokens, limit=None),
        })
    publications = []
    for item in rows("publications"):
        publications.append({
            "canonical_record_id": item.get("id") or item.get("record_id") or item.get("evidence_id"),
            "title": str(item.get("title") or item.get("name") or "").strip(),
            "publisher": str(item.get("publisher") or "").strip() or None,
            "year": str(item.get("year") or item.get("date") or "").strip() or None,
            "details": str(item.get("details") or item.get("description") or "").strip() or None,
        })
    languages = []
    for item in rows("languages"):
        languages.append({
            "canonical_record_id": item.get("id") or item.get("record_id") or item.get("evidence_id"),
            "name": str(item.get("name") or item.get("language") or "").strip(),
            "level": _resolve_mycvs_language_level(item),
        })
    skill_config = (((config.get("cv") or {}).get("composition") or {}).get("skills") or {})
    presentation_map = skill_config.get("skill_presentation") if isinstance(skill_config.get("skill_presentation"), dict) else {}
    skill_rows = list(profile.get("skills") or []) if isinstance(profile.get("skills"), list) else []
    grouped_skills: dict[str, list[str]] = {label: [] for label in MYCVS_ALLOWED_SKILL_CATEGORIES[:3]}
    flat_skills: list[str] = []
    seen: set[str] = set()
    for raw_skill in skill_rows:
        if isinstance(raw_skill, dict):
            value = str(raw_skill.get("name") or "").strip()
            category = str(raw_skill.get("category") or "").strip()
        else:
            value = str(raw_skill).strip()
            category = ""
        if not value:
            continue
        canonical = canonicalize_skill(value, config)
        if canonical in seen:
            continue
        seen.add(canonical)
        pres = presentation_map.get(value.casefold()) if isinstance(presentation_map, dict) else None
        if isinstance(pres, dict) and str(pres.get("label") or "").strip():
            shown = str(pres["label"]).strip()
        else:
            if value.casefold() in _MYCVS_SKILL_DISPLAY_NAMES:
                shown = _MYCVS_SKILL_DISPLAY_NAMES[value.casefold()]
            else:
                acronyms = {"ai": "AI", "llm": "LLM", "kpi": "KPI", "bi": "BI", "sql": "SQL", "api": "API", "ml": "ML", "cv": "CV"}
                shown = " ".join(acronyms.get(w.casefold(), w.title()) for w in value.split())
        label = _resolve_mycvs_skill_category(value, category, presentation_map)
        grouped_skills.setdefault(label, []).append(shown)
        flat_skills.append(shown)
    allowed = set(flat_skills)
    skill_groups = [
        {"label": label, "items": [item for item in grouped_skills.get(label, []) if item in allowed]}
        for label in MYCVS_ALLOWED_SKILL_CATEGORIES[:3]
    ]
    skill_groups = [group for group in skill_groups if group["items"]]
    return {
        "experience": _sanitize_section_entries("experience", experiences, config=config, ignore_enabled=True),
        "projects": _sanitize_section_entries("projects", projects, config=config, ignore_enabled=True),
        "education": _sanitize_education_entries(education, config=config, ignore_enabled=True),
        "certifications": _sanitize_section_entries("certifications", certifications, config=config, ignore_enabled=True),
        "skills": {"groups": skill_groups},
        "publications": publications,
        "languages": languages,
    }


def _merge_canonical_section_records(
    generated: Any,
    canonical: list[dict[str, Any]] | None,
    *,
    allow_overview: bool = True,
    fill_missing_overview: bool = False,
    output_language: str | None = None,
    diagnostics: list[str] | None = None,
    section_key: str = "records",
) -> list[dict[str, Any]]:
    generated_rows = [item for item in generated if isinstance(item, dict)] if isinstance(generated, list) else []
    if canonical is None:
        return generated_rows
    if not canonical:
        return []

    def protected_values(value: Any) -> tuple[str, ...]:
        text = str(value or "")
        return tuple(re.findall(r"(?<![A-Za-z])(?:€|\$|£)?\d+(?:[.,]\d+)?%?(?:\+)?", text))

    def support_tokens(value: Any) -> set[str]:
        return {
            token
            for token in re.findall(r"[a-z0-9+#.-]+", str(value or "").casefold())
            if token not in {"a", "an", "and", "by", "for", "from", "in", "of", "the", "to", "with"}
        }

    def norm_str(value: Any) -> str:
        cleaned = _clean_prose_text(value) if isinstance(value, str) else None
        if cleaned is not None:
            return cleaned.casefold()
        raw = str(value or "").strip()
        return "" if _is_prose_placeholder(raw) else raw.casefold()

    def explicit_ids(item: dict[str, Any]) -> list[str]:
        return [
            val
            for key in ("canonical_record_id", "record_id", "id")
            if (val := norm_str(item.get(key)))
        ]

    def evidence_ids(item: dict[str, Any]) -> list[str]:
        ids: list[str] = []
        for key in ("evidence_id", "evidence_ids", "supporting_evidence_ids"):
            values = item.get(key) or []
            values = list(values) if isinstance(values, (list, tuple, set)) else [values]
            ids.extend(val for value in values if (val := norm_str(value)))
        for ev in list(item.get("evidence") or []):
            if isinstance(ev, dict) and (val := norm_str(ev.get("id") or ev.get("evidence_id"))):
                ids.append(val)
        return list(dict.fromkeys(ids))

    def legacy_key_tiers(item: dict[str, Any]) -> list[list[tuple[str, ...]]]:
        role = norm_str(item.get("role"))
        company = norm_str(item.get("company"))
        start = norm_str(item.get("start"))
        end = norm_str(item.get("end"))
        name = norm_str(item.get("name"))
        url = norm_str(item.get("url") or item.get("link"))
        context = norm_str(item.get("context"))
        degree = norm_str(item.get("degree"))
        institution = norm_str(item.get("institution"))
        field = norm_str(item.get("field"))
        issuer = norm_str(item.get("issuer"))
        year = norm_str(item.get("year"))
        title = norm_str(item.get("title"))
        publisher = norm_str(item.get("publisher"))

        tier1: list[tuple[str, ...]] = []
        tier2: list[tuple[str, ...]] = []
        if role and company:
            if start or end:
                tier1.append(("exp_dates", role, company, start, end))
            tier2.append(("exp", role, company))
        if degree and institution:
            if field or start or end:
                tier1.append(("edu_full", degree, institution, field, start, end))
            tier2.append(("edu", degree, institution))
        if name:
            if url:
                tier1.append(("name_url", name, url))
            if context or start or end:
                tier1.append(("name_ctx", name, context, start, end))
            if issuer or year:
                tier1.append(("cert", name, issuer, year))
            tier2.append(("name", name))
        if title:
            if publisher or year:
                tier1.append(("pub", title, publisher, year))
            tier2.append(("title", title))
        return [tier1, tier2]

    canonical_by_id: dict[str, list[int]] = {}
    canonical_by_ev: dict[str, list[int]] = {}
    canonical_by_tier: list[dict[tuple[str, ...], list[int]]] = [{}, {}]
    for index, item in enumerate(canonical):
        for val in explicit_ids(item):
            canonical_by_id.setdefault(val, []).append(index)
        for val in evidence_ids(item):
            canonical_by_ev.setdefault(val, []).append(index)
        tiers = legacy_key_tiers(item)
        for tier_idx, keys in enumerate(tiers):
            for key in keys:
                canonical_by_tier[tier_idx].setdefault(key, []).append(index)

    matched_rows_by_index: dict[int, list[dict[str, Any]]] = {}
    for item in generated_rows:
        item_ids = explicit_ids(item)
        if item_ids:
            matches = {
                index
                for val in item_ids
                for index in canonical_by_id.get(val, [])
            }
            if len(matches) == 1:
                matched_rows_by_index.setdefault(next(iter(matches)), []).append(item)
            continue

        item_ev_ids = evidence_ids(item)
        if item_ev_ids:
            matches = {
                index
                for val in item_ev_ids
                for index in canonical_by_ev.get(val, [])
            }
            if len(matches) == 1:
                matched_rows_by_index.setdefault(next(iter(matches)), []).append(item)
            continue

        tiers = legacy_key_tiers(item)
        for tier_idx, keys in enumerate(tiers):
            if not keys:
                continue
            matches = {
                index
                for key in keys
                for index in canonical_by_tier[tier_idx].get(key, [])
            }
            if len(matches) == 1:
                matched_rows_by_index.setdefault(next(iter(matches)), []).append(item)
                break
            if len(matches) > 1:
                break

    merged: list[dict[str, Any]] = []
    for index, item in enumerate(canonical):
        candidate = deepcopy(item)
        original_bullet_count = len(candidate.get("bullets") or [])
        matched_rows = matched_rows_by_index.get(index) or []
        if len(matched_rows) == 1:
            generated_item = matched_rows[0]
            # Overview stays canonical; writer may add clarifiers/details only.
            prose_keys = ("overview", "functional_clarifier", "details") if allow_overview else (
                ("overview", "functional_clarifier", "details") if fill_missing_overview else ("functional_clarifier", "details")
            )
            for prose_key in prose_keys:
                existing = _clean_prose_text(candidate.get(prose_key))
                if (
                    prose_key == "overview"
                    and fill_missing_overview
                    and existing is not None
                    and _mycvs_visible_project_overview(generated_item.get(prose_key), candidate) is None
                ):
                    continue
                cleaned = _clean_prose_text(generated_item.get(prose_key))
                if cleaned is not None:
                    cleaned = _normalize_mycvs_display_terms(cleaned)
                if prose_key == "functional_clarifier" and cleaned is not None:
                    authorized_ids = set(evidence_ids(candidate))
                    cited_ids = {
                        val for value in (generated_item.get("supporting_evidence_ids") or [])
                        if (val := norm_str(value))
                    }
                    linked_ids = authorized_ids.intersection(cited_ids)
                    if not linked_ids:
                        continue
                    evidence_rows = []
                    for key in ("_source_evidence", "evidence", "_available_bullets"):
                        for entry in candidate.get(key) or []:
                            if not isinstance(entry, dict):
                                continue
                            entry_ids = [entry.get("id"), entry.get("evidence_id"), *(entry.get("evidence_ids") or [])]
                            if linked_ids.intersection(str(value).strip().casefold() for value in entry_ids if value):
                                evidence_rows.append(entry)
                    support_text = " ".join(str(entry.get("text") or entry.get("title") or "") for entry in evidence_rows)

                    def content_tokens(value: str) -> set[str]:
                        aliases = {"berichterstattung": "reporting", "monatsabschluss": "month end close"}
                        tokens = set(re.findall(r"[a-z0-9]+", value.casefold()))
                        expanded = {
                            alias
                            for token in tokens
                            for alias in aliases.get(token, token).split()
                        }
                        return {
                            token[:-3] if token.endswith("ing") and len(token) > 5
                            else token[:-2] if token.endswith("ed") and len(token) > 4
                            else token[:-1] if token.endswith("s") and len(token) > 4
                            else token
                            for token in expanded
                            if token not in {"and", "the", "for", "with", "from", "of", "to", "der", "die", "das", "und", "fuer", "fur"}
                        }
                    if not support_text.strip():
                        continue
                    claim_language = _detect_text_language(cleaned)
                    evidence_language = _detect_text_language(support_text)
                    if not content_tokens(cleaned).intersection(content_tokens(support_text)):
                        continue
                    qualifier_scope = set(re.findall(r"[a-z]+", cleaned.casefold()))
                    source_scope = set(re.findall(r"[a-z]+", support_text.casefold()))
                    role_scope = set(re.findall(r"[a-z]+", str(candidate.get("role") or "").casefold()))
                    seniority_terms = {"senior", "junior", "lead", "manager", "director", "head", "chief", "executive", "principal"}
                    if any(term in qualifier_scope and term not in source_scope | role_scope for term in seniority_terms):
                        continue
                    candidate["supporting_evidence_ids"] = sorted(linked_ids)
                if cleaned is not None and not (
                    prose_key == "overview" and fill_missing_overview
                    and _is_identity_only_overview(cleaned, candidate)
                ):
                    candidate[prose_key] = cleaned
            if section_key == "projects" and isinstance(generated_item.get("selected_tags"), list):
                allowed_tags = list(candidate.get("_available_tags") or [])
                allowed_by_key = {str(value).casefold(): value for value in allowed_tags}
                selected_tags = []
                for value in generated_item["selected_tags"]:
                    selected = allowed_by_key.get(str(value).strip().casefold())
                    if selected and selected not in selected_tags:
                        selected_tags.append(selected)
                candidate["context"] = " · ".join(selected_tags[:3]) or None
            if "bullets" in generated_item:
                canonical_bullets = list(candidate.get("bullets") or [])
                raw_bullets = generated_item.get("bullets")
                if isinstance(raw_bullets, list) and any(isinstance(bullet, dict) for bullet in raw_bullets):
                    source_map = candidate.get("_bullet_evidence") or {}
                    source_by_id: dict[str, str] = {}
                    for source_bullet in candidate.get("_available_bullets") or []:
                        if not isinstance(source_bullet, dict):
                            continue
                        for source_id in source_bullet.get("evidence_ids") or []:
                            source_by_id.setdefault(str(source_id).strip().casefold(), str(source_bullet.get("text") or ""))
                    if isinstance(source_map, dict):
                        for source_text, source_ids in source_map.items():
                            values = source_ids if isinstance(source_ids, (list, tuple, set)) else [source_ids]
                            if isinstance(values, set):
                                values = sorted(values, key=str)
                            for source_id in values:
                                source_by_id.setdefault(str(source_id).strip().casefold(), str(source_text))
                    linked_bullets: list[str] = []
                    linked_bullet_keys: dict[str, str] = {}
                    linked_bullet_evidence: dict[str, list[str]] = {}
                    for raw_bullet in raw_bullets:
                        if not isinstance(raw_bullet, dict):
                            continue
                        rewritten = _clean_prose_text(raw_bullet.get("text"))
                        if not rewritten:
                            continue
                        proposed_ids = list(dict.fromkeys(
                            str(value).strip().casefold()
                            for value in (raw_bullet.get("evidence_ids") or []) if str(value).strip()
                        ))
                        cited_ids = [value for value in proposed_ids if value in source_by_id]
                        if diagnostics is not None and len(cited_ids) != len(proposed_ids):
                            record_id = next(iter(explicit_ids(candidate)), str(index))
                            diagnostics.append(f"unresolved_evidence_refs:{section_key}:{record_id}:bullets")
                        source_texts = list(dict.fromkeys(source_by_id[value] for value in cited_ids))
                        if not source_texts:
                            continue
                        source_text = " ".join(source_texts)
                        source_language = _detect_text_language(source_text)
                        rewrite_language = _detect_text_language(rewritten)
                        localized_metrics_match = bool(
                            source_language and rewrite_language and source_language != rewrite_language
                            and _localized_metric_signature(source_text, source_language)
                            == _localized_metric_signature(rewritten, rewrite_language)
                            and _localized_metric_signature(source_text, source_language)
                        )
                        source_language_for_metrics = source_language or rewrite_language or "en"
                        rewrite_language_for_metrics = rewrite_language or source_language or "en"
                        source_metrics = _localized_metric_signature(source_text, source_language_for_metrics)
                        rewrite_metrics = _localized_metric_signature(rewritten, rewrite_language_for_metrics)
                        source_numeric = protected_values(source_text)
                        rewrite_numeric = protected_values(rewritten)
                        def metric_fact(metric: tuple[str, str, str, str]) -> tuple[str, str, str, str]:
                            number, unit, currency, direction = metric
                            return (number, unit, currency, direction if unit != "count" else "")
                        source_facts = [metric_fact(metric) for metric in source_metrics]
                        rewrite_facts = [metric_fact(metric) for metric in rewrite_metrics]
                        metric_subset = (
                            all(rewrite_facts.count(metric) <= source_facts.count(metric) for metric in set(rewrite_facts))
                            and all(rewrite_numeric.count(value) <= source_numeric.count(value) for value in set(rewrite_numeric))
                        )
                        rewrite_tokens = _localized_support_tokens(rewritten)
                        source_tokens = _localized_support_tokens(source_text)
                        meaning_preserved = bool(rewrite_tokens) and rewrite_tokens.issubset(source_tokens)
                        display_text = rewritten if meaning_preserved and (metric_subset or localized_metrics_match) else source_texts[0]
                        if output_language:
                            expected_language = "de" if _cv_language_label(output_language) == "German" else "en"
                            detected_language = _detect_text_language(display_text)
                            if detected_language and detected_language != expected_language:
                                fallback = next(
                                    (value for value in source_texts if _detect_text_language(value) in {None, expected_language}),
                                    None,
                                )
                                if fallback is None:
                                    continue
                                display_text = fallback
                        applicable_ids = cited_ids if display_text == rewritten else [
                            value for value in cited_ids if source_by_id[value] == display_text
                        ]
                        display_text = _normalize_mycvs_display_terms(display_text)
                        key = display_text.casefold()
                        existing_display = linked_bullet_keys.get(key)
                        if existing_display is None:
                            linked_bullets.append(display_text)
                            linked_bullet_keys[key] = display_text
                            linked_bullet_evidence[display_text] = applicable_ids
                        else:
                            existing_ids = linked_bullet_evidence[existing_display]
                            linked_bullet_evidence[existing_display] = list(dict.fromkeys(existing_ids + applicable_ids))
                    cleaned_bullets = linked_bullets or canonical_bullets
                    if linked_bullet_evidence:
                        candidate["_bullet_evidence"] = linked_bullet_evidence
                else:
                    cleaned_bullets = [
                        _normalize_mycvs_display_terms(bullet)
                        for bullet in _normalize_prose_bullets(raw_bullets)
                    ]
                if canonical_bullets and not (isinstance(raw_bullets, list) and any(isinstance(bullet, dict) for bullet in raw_bullets)):
                    accepted_bullets = []
                    for index, rewritten in enumerate(cleaned_bullets[:len(canonical_bullets)]):
                        source_bullet = canonical_bullets[index]
                        # shortcut: lexical overlap rejects unrelated rewrites; use claim-level grounding when available.
                        rewrite_tokens = _localized_support_tokens(rewritten)
                        source_tokens = _localized_support_tokens(source_bullet)
                        source_language = _detect_text_language(source_bullet)
                        rewrite_language = _detect_text_language(rewritten)
                        overlap_threshold = 0.75 if source_language and rewrite_language and source_language != rewrite_language else 0.5
                        supported = bool(rewrite_tokens) and (
                            len(rewrite_tokens & source_tokens) / len(rewrite_tokens) >= overlap_threshold
                        )
                        localized_metrics_match = bool(
                            source_language and rewrite_language and source_language != rewrite_language
                            and _localized_metric_signature(source_bullet, source_language)
                            == _localized_metric_signature(rewritten, rewrite_language)
                            and _localized_metric_signature(source_bullet, source_language)
                        )
                        if supported and (
                            protected_values(rewritten) == protected_values(source_bullet)
                            or localized_metrics_match
                        ) and (not output_language or not rewrite_language or rewrite_language == ("de" if _cv_language_label(output_language) == "German" else "en")):
                            accepted_bullets.append(rewritten)
                        else:
                            accepted_bullets.append(source_bullet)
                    cleaned_bullets = accepted_bullets
                if output_language:
                    expected_language = "de" if _cv_language_label(output_language) == "German" else "en"
                    record_id = next(iter(explicit_ids(candidate)), str(index))
                    localized = []
                    for bullet in cleaned_bullets or candidate.get("bullets", []):
                        detected = _detect_text_language(bullet)
                        if detected and detected != expected_language:
                            if diagnostics is not None:
                                diagnostics.append(f"foreign_language_content:{section_key}:{record_id}:bullets")
                            continue
                        localized.append(bullet)
                    candidate["bullets"] = localized
                elif cleaned_bullets:
                    candidate["bullets"] = cleaned_bullets
        if output_language:
            expected_language = "de" if _cv_language_label(output_language) == "German" else "en"
            record_id = next(iter(explicit_ids(candidate)), str(index))
            bullets = [str(value) for value in (candidate.get("bullets") or []) if str(value).strip()]
            localized_bullets = [
                value for value in bullets
                if not (detected := _detect_text_language(value)) or detected == expected_language
            ]
            if len(localized_bullets) != len(bullets) and diagnostics is not None:
                diagnostic = f"foreign_language_content:{section_key}:{record_id}:bullets"
                if diagnostic not in diagnostics:
                    diagnostics.append(diagnostic)
            if not localized_bullets and original_bullet_count:
                fallback_bullets: list[str] = []
                fallback_evidence: dict[str, list[str]] = {}
                for source in candidate.get("_available_bullets") or []:
                    if not isinstance(source, dict):
                        continue
                    text = _clean_prose_text(source.get("text"))
                    if not text:
                        continue
                    detected = _detect_text_language(text)
                    if detected and detected != expected_language:
                        continue
                    display = _normalize_mycvs_display_terms(text)
                    key = display.casefold()
                    if any(value.casefold() == key for value in fallback_bullets):
                        continue
                    fallback_bullets.append(display)
                    refs = [str(value).strip().casefold() for value in (source.get("evidence_ids") or []) if str(value).strip()]
                    if refs:
                        fallback_evidence[display] = refs
                    if len(fallback_bullets) >= original_bullet_count:
                        break
                localized_bullets = fallback_bullets or localized_bullets
                if fallback_evidence:
                    candidate["_bullet_evidence"] = fallback_evidence
            candidate["bullets"] = localized_bullets
            for prose_key in ("overview", "details", "functional_clarifier"):
                value = _clean_prose_text(candidate.get(prose_key))
                detected = _detect_text_language(value)
                if value and detected and detected != expected_language:
                    candidate.pop(prose_key, None)
                    if diagnostics is not None:
                        diagnostics.append(f"foreign_language_content:{section_key}:{record_id}:{prose_key}")
        _trim_bullet_evidence(candidate)
        merged.append(candidate)
    for candidate in merged:
        candidate.pop("_source_evidence", None)
        candidate.pop("_available_bullets", None)
        candidate.pop("_available_tags", None)
        candidate.pop("_available_focus_topics", None)
    return merged


def _normalize_certificate_focus(value: Any) -> list[str]:
    if isinstance(value, list):
        candidates = [str(item).strip() for item in value]
    else:
        text = str(value or "").strip()
        match = re.search(r"(?im)^\s*Focus\s*:\s*(.+)$", text)
        candidates = re.split(r"[,;·|]", match.group(1) if match else text)
    result: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        topic = re.sub(r"\s+", " ", item).strip()
        topic = _MYCVS_SKILL_DISPLAY_NAMES.get(topic.casefold(), topic)
        key = topic.casefold()
        if topic and key not in seen:
            result.append(topic)
            seen.add(key)
    return result


def _sort_mycvs_experience_chronologically(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def start_key(item: dict[str, Any]) -> int:
        match = re.match(r"^\s*(\d{4})(?:-(\d{1,2}))?", str(item.get("start") or ""))
        if not match:
            return -1
        return int(match.group(1)) * 100 + int(match.group(2) or 1)

    return [item for _, item in sorted(enumerate(rows), key=lambda pair: (-start_key(pair[1]), pair[0]))]

def _trim_bullet_evidence(item: dict[str, Any]) -> None:
    associations = item.get("_bullet_evidence")
    if not isinstance(associations, dict):
        return
    visible = {str(bullet).strip().casefold() for bullet in item.get("bullets") or []}
    item["_bullet_evidence"] = {
        text: ids for text, ids in associations.items()
        if str(text).strip().casefold() in visible
    }

def _project_certificate_focus(
    item: dict[str, Any], relevance_tokens: set[str] | None = None, *, limit: int | None = 6
) -> list[str]:
    details = item.get("details") or item.get("description")
    candidates = [
        item.get("focus_topics"),
        item.get("focus"),
        details if re.match(r"(?is)^\s*Focus\s*:", str(details or "")) else None,
    ]
    topics = _normalize_certificate_focus([
        value for candidate in candidates[:2]
        for value in (candidate if isinstance(candidate, list) else [candidate])
        if value
    ])
    if candidates[2]:
        topics.extend(_normalize_certificate_focus(candidates[2]))
    for evidence in item.get("evidence") or []:
        if not isinstance(evidence, dict) or str(evidence.get("kind") or "").casefold() not in {"course", "seminar"}:
            continue
        topic = evidence.get("title") or evidence.get("text")
        if topic:
            topics.extend(_normalize_certificate_focus([topic]))
    topics = _normalize_certificate_focus(topics)
    tokens = relevance_tokens or set()
    ranked = sorted(enumerate(topics), key=lambda pair: (
        -len(set(re.findall(r"[a-z0-9]+", pair[1].casefold())) & tokens), pair[0]
    ))
    return [topic for _, topic in (ranked if limit is None else ranked[:limit])]

def _deduplicate_certification_records(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        credential_id = re.sub(
            r"\s+", " ", str(item.get("credential_id") or "").strip()
        )
        name = re.sub(
            r"\s+", " ", str(item.get("name") or item.get("title") or "").strip()
        ).casefold()
        issuer = re.sub(
            r"\s+", " ", str(item.get("issuer") or item.get("organization") or "").strip()
        ).casefold()
        issued = re.sub(
            r"\s+",
            " ",
            str(item.get("year") or item.get("issue_date") or item.get("date") or "").strip(),
        ).casefold()
        expires = re.sub(
            r"\s+", " ", str(item.get("expires") or item.get("expiry") or "").strip()
        ).casefold()
        url = str(item.get("url") or item.get("link") or "").strip()
        details = re.sub(
            r"\s+", " ", str(item.get("details") or item.get("description") or "").strip()
        ).casefold()
        focus = item.get("focus_topics") or item.get("focus") or []
        focus_values = focus if isinstance(focus, list) else [focus]
        focus_key = tuple(sorted({
            re.sub(r"\s+", " ", str(value).strip()).casefold()
            for value in focus_values
            if str(value).strip()
        }))
        if credential_id:
            identity = ("credential", issuer, credential_id, issued, expires)
        elif name and issuer and (issued or expires or url or details or focus_key):
            identity = ("record", name, issuer, issued, expires, url, details, focus_key)
        else:
            identity = ()
        if identity and identity in seen:
            existing = next(row for row in unique if row.get("_dedup_identity") == identity)
            existing["focus_topics"] = _normalize_certificate_focus([
                *(existing.get("focus_topics") or existing.get("focus") or []),
                *(item.get("focus_topics") or item.get("focus") or []),
            ])
            existing["evidence"] = [
                *list(existing.get("evidence") or []),
                *list(item.get("evidence") or []),
            ]
            continue
        if identity:
            seen.add(identity)
            item = deepcopy(item)
            item["_dedup_identity"] = identity
        unique.append(item)
    for item in unique:
        item.pop("_dedup_identity", None)
    return unique


def _normalize_certifications_section(raw_sections: dict[str, Any], *, config: dict[str, Any]) -> list[dict[str, Any]]:
    certification_entries: list[dict[str, Any]] = []
    for item in _deduplicate_certification_records(_coerce_object_list(raw_sections.get("certifications"))):
        certification_entries.append(
            {
                "canonical_record_id": item.get("canonical_record_id") or item.get("record_id") or item.get("id"),
                "name": str(item.get("name") or "").strip(),
                "issuer": str(item.get("issuer") or "").strip() or None,
                "year": str(item.get("year") or "").strip() or None,
                "url": str(item.get("url") or item.get("link") or "").strip() or None,
                "details": str(item.get("details") or item.get("description") or "").strip() or None,
                "focus_topics": _project_certificate_focus(item, limit=None),
                "_available_focus_topics": _project_certificate_focus(item, limit=None),
                **({"selected_focus_topics": _normalize_certificate_focus(item.get("selected_focus_topics"))} if isinstance(item.get("selected_focus_topics"), list) else {}),
            }
        )
    return _sanitize_section_entries("certifications", certification_entries, config=config)

def _normalize_publications_section(raw_sections: dict[str, Any], *, config: dict[str, Any]) -> list[dict[str, Any]]:
    publication_entries: list[dict[str, Any]] = []
    for item in _coerce_object_list(raw_sections.get("publications")):
        publication_entries.append(
            {
                "canonical_record_id": item.get("canonical_record_id") or item.get("record_id") or item.get("id"),
                "title": str(item.get("title") or "").strip(),
                "publisher": str(item.get("publisher") or "").strip() or None,
                "year": str(item.get("year") or "").strip() or None,
                "details": str(item.get("details") or item.get("description") or "").strip() or None,
            }
        )
    return _sanitize_section_entries("publications", publication_entries, config=config)

def _apply_mycvs_language_presentation(rows: list[dict[str, Any]], *, config: dict[str, Any]) -> list[dict[str, Any]]:
    language_config = (((config.get("cv") or {}).get("composition") or {}).get("languages") or {})
    labels = language_config.get("display_labels") if isinstance(language_config, dict) else {}
    labels = {str(key).strip().casefold(): str(value).strip() for key, value in labels.items() if str(value).strip()} if isinstance(labels, dict) else {}
    preferred = language_config.get("display_order") if isinstance(language_config, dict) else []
    order = {str(name).strip().casefold(): index for index, name in enumerate(preferred) if str(name).strip()} if isinstance(preferred, list) else {}
    presented = []
    for index, row in enumerate(rows):
        item = deepcopy(row)
        canonical_name = str(item.get("name") or "").strip()
        item["name"] = labels.get(canonical_name.casefold(), canonical_name)
        rank = order.get(str(item["name"]).casefold(), order.get(canonical_name.casefold(), len(order)))
        presented.append((rank, index, item))
    return [item for _, _, item in sorted(presented)]


def _normalize_languages_section(raw_sections: dict[str, Any], *, config: dict[str, Any]) -> list[dict[str, Any]]:
    language_entries: list[dict[str, Any]] = []
    for item in _coerce_object_list(raw_sections.get("languages")):
        language_entries.append(
            {
                "canonical_record_id": item.get("canonical_record_id") or item.get("record_id") or item.get("id"),
                "name": str(item.get("name") or "").strip(),
                "level": _resolve_mycvs_language_level(item),
            }
        )
    return _sanitize_section_entries("languages", language_entries, config=config)


def _normalize_structured_cv(
    raw_structured_cv: dict[str, Any],
    *,
    jd: dict[str, Any],
    evidence: list[dict[str, Any]] | None,
    profile: dict[str, Any] | None,
    config: dict[str, Any],
    fit_classification: str,
    ranking_cv_handoff: dict[str, Any] | None = None,
    content_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized = build_empty_structured_cv(
        jd=jd,
        profile=profile,
        config=config,
        fit_classification=fit_classification,
    )
    raw_sections = raw_structured_cv.get("sections")
    if not isinstance(raw_sections, dict):
        raw_sections = {}
    default_sections = normalized["sections"]

    composition_mode = _is_mycvs_v1_composition_plan(content_plan, config)
    if composition_mode:
        canonical_header = deepcopy(default_sections["header"])
        canonical_profile = profile if isinstance(profile, dict) else {}
        canonical_header["title"] = str(
            canonical_profile.get("title")
            or canonical_profile.get("headline")
            or canonical_profile.get("role")
            or ""
        ).strip()
        canonical_defaults = {"header": canonical_header}
        normalized["sections"]["header"] = _normalize_header_section(
            {}, canonical_defaults, canonical_only=True
        )
    else:
        normalized["sections"]["header"] = _normalize_header_section(raw_sections, default_sections)
    normalized["sections"]["summary"] = _normalize_summary_section(raw_sections)

    projected_profile = _profile_for_content_plan(profile, content_plan) if composition_mode else profile
    jd_values = [jd.get("title"), jd.get("job_title"), jd.get("description")]
    for key in ("required_skills", "preferred_skills"):
        value = jd.get(key) or []
        jd_values.extend(value if isinstance(value, list) else [value])
    relevance_values = [str(value or "") for value in jd_values]
    if composition_mode:
        for claim in list(content_plan.get("approved_claims") or []):
            if isinstance(claim, dict):
                relevance_values.extend(str(claim.get(key) or "") for key in ("claim", "canonical_source_label"))
        selected = content_plan.get("records_selected_for_render")
        selected_skills = selected.get("skills") if isinstance(selected, dict) else []
        for skill in list(selected_skills or []):
            relevance_values.append(str(skill.get("name") or "") if isinstance(skill, dict) else str(skill or ""))
    relevance_tokens = set(re.findall(r"[a-z0-9]+", " ".join(relevance_values).casefold()))
    canonical_sections = _canonical_profile_sections(
        projected_profile, config=config, relevance_tokens=relevance_tokens
    ) if composition_mode else {}
    selected_records = content_plan.get("records_selected_for_render") if composition_mode else None
    normalized["sections"]["experience"] = _normalize_experience_section(raw_sections, config=config)
    normalized["sections"]["projects"] = _normalize_projects_section(raw_sections, config=config)
    normalized["sections"]["education"] = _normalize_education_section(raw_sections, config=config)
    normalized["sections"]["skills"] = _normalize_skills_section(
        raw_sections,
        allowed_skill_set=None if composition_mode else _collect_allowed_skill_set(evidence or [], config=config),
        config=config,
    )

    projection_diagnostics: list[str] = []
    if composition_mode:
        summary_text = str((normalized["sections"].get("summary") or {}).get("text") or "")
        summary_language = _detect_text_language(summary_text)
        expected_language = "de" if _cv_language_label(_resolve_cv_language(jd, config)) == "German" else "en"
        if summary_language and summary_language != expected_language:
            normalized["sections"]["summary"] = {"text": ""}
            projection_diagnostics.append("foreign_language_content:summary:summary:text")
        for key in ("experience", "projects", "education", "publications"):
            generated = normalized["sections"].get(key)
            canonical = (
                canonical_sections.get(key)
                if not isinstance(selected_records, dict) or key in selected_records
                else None
            )
            normalized["sections"][key] = _merge_canonical_section_records(
                generated, canonical, allow_overview=False, fill_missing_overview=key == "projects",
                output_language=_resolve_cv_language(jd, config), diagnostics=projection_diagnostics, section_key=key,
            )
        normalized["sections"]["experience"] = _sort_mycvs_experience_chronologically(
            normalized["sections"].get("experience", [])
        )
        canonical_skills = deepcopy(canonical_sections.get("skills") or {"groups": []})
        raw_skill_selection = (raw_sections.get("skills") or {}).get("selected_skills") if isinstance(raw_sections.get("skills"), dict) else None
        skill_config = (((config.get("cv") or {}).get("composition") or {}).get("skills") or {})
        presentation_map = skill_config.get("skill_presentation") if isinstance(skill_config.get("skill_presentation"), dict) else {}
        display_identities: dict[str, str] = {}
        for raw_skill in list(projected_profile.get("skills") or []):
            name = str(raw_skill.get("name") or "").strip() if isinstance(raw_skill, dict) else str(raw_skill).strip()
            presentation = presentation_map.get(name.casefold()) if isinstance(presentation_map, dict) else None
            label = str(presentation.get("label") or "").strip() if isinstance(presentation, dict) else ""
            if name and label:
                display_identities.setdefault(label.casefold(), canonicalize_skill(name, config).casefold())

        def skill_identity(value: Any) -> str:
            text = str(value).strip()
            return display_identities.get(text.casefold(), canonicalize_skill(text, config).casefold())

        selected_order: dict[str, int] = {}
        if isinstance(raw_skill_selection, list):
            selected_keys = {skill_identity(value) for value in raw_skill_selection}
            selected_order = {skill_identity(value): index for index, value in enumerate(raw_skill_selection)}
            canonical_skills["groups"] = [
                {**group, "items": [item for item in group.get("items", []) if skill_identity(item) in selected_keys]}
                for group in canonical_skills.get("groups", []) if isinstance(group, dict)
            ]
            canonical_skills["groups"] = [group for group in canonical_skills["groups"] if group["items"]]
            for group in canonical_skills["groups"]:
                group["items"].sort(key=lambda item: selected_order[skill_identity(item)])

        max_items = skill_config.get("max_items", 12)
        try:
            max_items = max(0, int(max_items)) if max_items is not None else None
        except (TypeError, ValueError):
            max_items = None
        ordered_items = [item for group in canonical_skills["groups"] for item in group["items"]]
        if selected_order:
            ordered_items.sort(key=lambda item: selected_order.get(skill_identity(item), len(selected_order)))
        if max_items is not None:
            allowed_items = {skill_identity(item) for item in ordered_items[:max_items]}
            canonical_skills["groups"] = [
                {**group, "items": [item for item in group["items"] if skill_identity(item) in allowed_items]}
                for group in canonical_skills["groups"]
            ]
            canonical_skills["groups"] = [group for group in canonical_skills["groups"] if group["items"]]
        # Writer selection can narrow canonical skills but cannot add unsupported ones.
        normalized["sections"]["skills"] = canonical_skills
        for project in normalized["sections"].get("projects", []):
            if not isinstance(project, dict):
                continue
            overview = _clean_prose_text(project.get("overview"))
            if overview is None or _is_identity_only_overview(overview, project):
                business_value = _clean_prose_text(project.get("business_value"))
                expected_language = "de" if _cv_language_label(_resolve_cv_language(jd, config)) == "German" else "en"
                detected_language = _detect_text_language(business_value)
                if business_value and detected_language and detected_language != expected_language:
                    record_id = str(project.get("canonical_record_id") or "unknown")
                    projection_diagnostics.append(
                        f"foreign_language_content:projects:{record_id}:business_value"
                    )
                    business_value = None
                project["overview"] = (
                    business_value
                    if business_value and not _is_identity_only_overview(business_value, project)
                    else None
                )

    normalized["sections"]["certifications"] = _normalize_certifications_section(raw_sections, config=config)
    if composition_mode:
        normalized["sections"]["certifications"] = _merge_canonical_section_records(
            normalized["sections"]["certifications"],
            canonical_sections.get("certifications")
            if not isinstance(selected_records, dict) or "certifications" in selected_records
            else None,
            allow_overview=False,
            output_language=_resolve_cv_language(jd, config), diagnostics=projection_diagnostics, section_key="certifications",
        )
        canonical_certificates = {
            str(item.get("canonical_record_id") or "").casefold(): item
            for item in canonical_sections.get("certifications", []) if isinstance(item, dict)
        }
        for certificate in normalized["sections"]["certifications"]:
            source = canonical_certificates.get(str(certificate.get("canonical_record_id") or "").casefold(), {})
            allowed = {topic.casefold(): topic for topic in source.get("_available_focus_topics", source.get("focus_topics", []))}
            selection = next((
                item.get("selected_focus_topics") for item in _coerce_object_list(raw_sections.get("certifications"))
                if isinstance(item, dict)
                and str(item.get("record_id") or item.get("canonical_record_id") or "").casefold()
                == str(certificate.get("canonical_record_id") or "").casefold()
                and isinstance(item.get("selected_focus_topics"), list)
            ), None)
            selected_topics = list(dict.fromkeys(
                allowed[str(value).strip().casefold()] for value in (selection or [])
                if str(value).strip().casefold() in allowed
            ))
            if selected_topics:
                certificate["focus_topics"] = selected_topics[:6]
            elif allowed:
                certificate["focus_topics"] = list(source.get("focus_topics") or [])[:6]
            else:
                certificate["focus_topics"] = []
                projection_diagnostics.append(
                    f"missing_curriculum_evidence:certifications:{certificate.get('canonical_record_id') or 'unknown'}"
                )
    normalized["sections"]["publications"] = _normalize_publications_section(raw_sections, config=config)
    normalized["sections"]["languages"] = _normalize_languages_section(raw_sections, config=config)
    if projection_diagnostics:
        normalized["projection_diagnostics"] = list(dict.fromkeys(projection_diagnostics))
    if composition_mode:
        normalized["sections"]["languages"] = canonical_sections.get("languages") or []
    normalized["sections"]["languages"] = _apply_mycvs_language_presentation(
        normalized["sections"]["languages"], config=config
    )
    if isinstance(ranking_cv_handoff, dict):
        normalized["ranking_cv_handoff"] = deepcopy(ranking_cv_handoff)
    if composition_mode:
        normalized["composition_plan"] = deepcopy(content_plan)

    validate_structured_cv(normalized, config=config)
    return normalized


def build_structured_generation_prompt(
    jd: dict[str, Any],
    evidence: list[dict[str, Any]],
    gap: dict[str, Any],
    template: str,
    profile: dict[str, Any] | None = None,
    *,
    config: dict[str, Any] | None = None,
    evidence_selection_summary: dict[str, Any] | None = None,
    repair_missing_sections: list[str] | None = None,
    content_plan: dict[str, Any] | None = None,
    target_sections: list[str] | None = None,
) -> str:
    composition_mode = _is_mycvs_v1_composition_plan(content_plan, config)
    if composition_mode:
        structured_schema = textwrap.dedent(
            """\
            {
              "sections": {
                "summary": {"text": "..."},
                "experience": [{"record_id": "...", "overview": null, "functional_clarifier": null, "supporting_evidence_ids": ["..."], "bullets": [{"text": "...", "evidence_ids": ["..."]}]}],
                "projects": [{"record_id": "...", "overview": null, "functional_clarifier": null, "selected_tags": ["..."], "bullets": [{"text": "...", "evidence_ids": ["..."]}]}],
                "education": [{"record_id": "...", "details": null}],
                "certifications": [{"record_id": "...", "details": null, "selected_focus_topics": ["..."]}],
                "skills": {"selected_skills": ["..."]},
                "publications": [{"record_id": "...", "details": null}],
                "languages": [{"record_id": "..."}]
              }
            }
            """
        )
    else:
        structured_schema = textwrap.dedent(
            """\
            {
              "sections": {
                "header": {
                  "name": "...",
                  "title": "...",
                  "location": null,
                  "contact": {"email": null, "phone": null, "linkedin": null, "github": null}
                },
                "summary": {"text": "..."},
                "experience": [{"role": "...", "company": "...", "start": null, "end": null, "location": null, "overview": null, "bullets": ["..."]}],
                "projects": [{"name": "...", "context": null, "url": null, "overview": null, "bullets": ["..."]}],
                "education": [{"degree": "...", "institution": "...", "field": null, "start": null, "end": null}],
                "skills": {"groups": [{"label": "...", "items": ["..."]}]},
                "certifications": [{"name": "...", "issuer": null, "year": null, "url": null}],
                "publications": [{"title": "...", "publisher": null, "year": null}],
                "languages": [{"name": "...", "level": null}]
              }
            }
            """
        )
    prompt_context = _build_generation_prompt_context(
        jd=jd,
        evidence=evidence,
        gap=gap,
        template=template,
        profile=profile,
        config=config,
        evidence_selection_summary=evidence_selection_summary,
        repair_missing_sections=repair_missing_sections,
        content_plan=content_plan,
        target_sections=target_sections,
    )
    prompt_id = get_cv_generation_structured_prompt_id(config or {})
    return render_prompt(
        prompt_id,
        {
            **prompt_context,
            "structured_schema": structured_schema,
            "output_instruction": (
                "Write only valid JSON matching the schema below. "
                "Do not add commentary. Do not wrap the JSON in markdown code fences."
            ),
        },
        replacement_text=get_prompt_replacement(
            "cv_generation_structured_write", config
        ),
    ).text


# ── prompt assembly ───────────────────────────────────────────────────────────

def build_generation_prompt(
    jd: dict[str, Any],
    evidence: list[dict[str, Any]],
    gap: dict[str, Any],
    template: str,
    profile: dict[str, Any] | None = None,
    *,
    config: dict[str, Any] | None = None,
    evidence_selection_summary: dict[str, Any] | None = None,
    repair_missing_sections: list[str] | None = None,
    content_plan: dict[str, Any] | None = None,
    target_sections: list[str] | None = None,
) -> str:
    """Assemble the full LLM prompt for CV generation.

    The prompt contains:
    - JD context (title + required skills)
    - Selected evidence items (name + skills)
    - Gap constraints (matched and missing skills)
    - The Jinja2 template string as the output format guide

    Returns a plain string suitable for sending to an LLM as a single user message.
    """
    prompt_context = _build_generation_prompt_context(
        jd=jd,
        evidence=evidence,
        gap=gap,
        template=template,
        profile=profile,
        config=config,
        evidence_selection_summary=evidence_selection_summary,
        repair_missing_sections=repair_missing_sections,
        content_plan=content_plan,
        target_sections=target_sections,
    )
    return render_prompt(
        LEGACY_MARKDOWN_PROMPT_ID,
        {
            **prompt_context,
            "output_instruction": "Write only the completed CV markdown. Do not add commentary.",
        },
    ).text


# ── template rendering ────────────────────────────────────────────────────────

def render_cv_template(
    template_str: str,
    selected_skills: list[str],
    selected_experiences: list[dict[str, Any]],
    selected_projects: list[dict[str, Any]],
    candidate: dict[str, Any],
    headline: str,
    summary: str,
    selected_education: list[dict[str, Any]] | None = None,
    selected_publications: list[dict[str, Any]] | None = None,
    selected_certifications: list[dict[str, Any]] | None = None,
    selected_languages: list[dict[str, Any]] | None = None,
) -> str:
    """Render a Jinja2 CV template with the selected evidence slots.

    Args:
        template_str:          Jinja2 template source string.
        selected_skills:       Skills to populate the Skills section.
        selected_experiences:  Experience dicts (role, company, start, end, bullets).
        selected_projects:     Project dicts (name, description).
        candidate:             Candidate metadata dict (must include ``name``).
        headline:              One-line professional headline.
        summary:               Professional summary paragraph.

    Returns the rendered markdown string.
    Raises TemplateError on rendering failure (propagated to caller).
    """
    env = Environment(loader=BaseLoader(), autoescape=False)  # noqa: S701 — output is markdown, not HTML
    tmpl = env.from_string(template_str)
    return tmpl.render(
        selected_skills=selected_skills,
        selected_experiences=selected_experiences,
        selected_projects=selected_projects,
        selected_education=selected_education or [],
        selected_publications=selected_publications or [],
        selected_certifications=selected_certifications or [],
        selected_languages=selected_languages or [],
        candidate=candidate,
        headline=headline,
        summary=summary,
    )

def _collect_allowed_skill_set(
    evidence: list[dict[str, Any]],
    *,
    config: dict[str, Any] | None,
) -> set[str]:
    allowed_skill_set: set[str] = set()
    for item in evidence:
        for raw_skill in item.get("skills") or []:
            text = str(raw_skill or "").strip()
            if not text:
                continue
            canonical = canonicalize_skill(text, config or {})
            if canonical:
                allowed_skill_set.add(canonical)
    return allowed_skill_set

def _normalize_cv_markdown(markdown: str) -> str:
    """Deterministically normalize rendered CV markdown formatting."""
    text = str(markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?m)^\s*[\*\u2022]\s+", "- ", text)
    text = re.sub(r"(?m)^\s*-\s{2,}", "- ", text)
    raw_lines = [line.rstrip() for line in text.split("\n")]
    lines: list[str] = []
    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if stripped:
            lines.append(line)
            continue
        prev_nonempty = ""
        next_nonempty = ""
        for prev_idx in range(idx - 1, -1, -1):
            if raw_lines[prev_idx].strip():
                prev_nonempty = raw_lines[prev_idx].strip()
                break
        for next_idx in range(idx + 1, len(raw_lines)):
            if raw_lines[next_idx].strip():
                next_nonempty = raw_lines[next_idx].strip()
                break
        # Drop empty lines between adjacent list bullets for compact, consistent lists.
        if prev_nonempty.startswith("- ") and next_nonempty.startswith("- "):
            continue
        lines.append(line)

    normalized_lines: list[str] = []
    previous_was_blank = False
    for line in lines:
        is_blank = not line.strip()
        if is_blank:
            if not previous_was_blank:
                normalized_lines.append("")
            previous_was_blank = True
            continue
        normalized_lines.append(line)
        previous_was_blank = False
    text = "\n".join(normalized_lines).strip()
    text = re.sub(r"\n{2,}(## )", r"\n\n\1", text)
    text = re.sub(r"(?<!\n)\n(## )", r"\n\n\1", text)
    return text.strip() + "\n"


def _normalize_mycvs_v1_text(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    normalized: list[str] = []
    for index, line in enumerate(lines):
        if line.startswith("## ") and normalized and normalized[-1]:
            normalized.append("")
        normalized.append(line)
        if line.startswith("## ") and index + 1 < len(lines) and lines[index + 1]:
            normalized.append("")
    return "\n".join(normalized).strip() + "\n"


def _mycvs_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\r", " ").replace("\n", " ")).strip()


def _mycvs_list(value: Any) -> list[str]:
    if isinstance(value, (str, int, float)):
        value = [value]
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(_mycvs_line(item) for item in value if _mycvs_line(item)))


def _append_mycvs_bullets(lines: list[str], value: Any, *, exclude_text: Any = None) -> None:
    bullets = [bullet for bullet in _mycvs_list(value) if not _is_placeholder_token(bullet)]
    excluded = re.sub(r"[^a-z0-9]+", "", str(exclude_text or "").casefold())
    if excluded:
        bullets = [bullet for bullet in bullets if re.sub(r"[^a-z0-9]+", "", bullet.casefold()) != excluded]
    if not bullets:
        return
    if lines and lines[-1] != "":
        lines.append("")
    lines.extend(f"- {bullet}" for bullet in bullets)
    lines.append("")


def _mycvs_handoff_context(structured_cv: dict[str, Any]) -> tuple[dict[str, Any], str]:
    handoff = next(
        (
            structured_cv.get(key)
            for key in ("handoff", "ranking_handoff", "ranking_cv_handoff")
            if structured_cv.get(key) not in (None, "")
        ),
        {},
    )
    handoff_mapping = handoff if isinstance(handoff, dict) else {}

    def first_value(*keys: str) -> Any:
        for key in keys:
            if structured_cv.get(key) not in (None, ""):
                return structured_cv[key]
            if handoff_mapping.get(key) not in (None, ""):
                return handoff_mapping[key]
        return None

    fingerprint = first_value("handoff_fingerprint", "fingerprint", "identity", "checksum")
    if isinstance(fingerprint, dict):
        fingerprint = fingerprint.get("sha256") or fingerprint.get("value")
    if not str(fingerprint or "").strip() and handoff_mapping:
        fingerprint = _stable_render_fingerprint(handoff_mapping)
    fingerprint = _mycvs_line(fingerprint)
    if not fingerprint or ";" in fingerprint or "-->" in fingerprint:
        raise ValueError("mycvs_v1 requires a safe ranking handoff identity")
    context = {
        "job_id": first_value("job_id", "job_identifier", "job_url"),
        "profile_revision": first_value("profile_revision", "candidate_profile_revision"),
        "score_status": first_value("score_status"),
        "gaps": first_value("confirmed_gaps", "gaps"),
        "unknowns": first_value("unknowns", "confirmed_unknowns"),
    }
    return context, fingerprint


def _mycvs_source_ids(item: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("source_ids", "evidence_ids", "supporting_evidence_ids", "source_refs", "evidence_refs"):
        raw = item.get(key)
        if isinstance(raw, dict):
            raw = list(raw.keys())
        values.extend(_mycvs_list(raw))
    for evidence in list(item.get("evidence") or []):
        if isinstance(evidence, dict):
            source_id = evidence.get("id") or evidence.get("evidence_id")
            if source_id:
                values.append(_mycvs_line(source_id))
    return list(dict.fromkeys(value for value in values if value))


def _mycvs_support_evidence_ids(item: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("supporting_evidence_ids", "evidence_ids", "evidence_id"):
        raw = item.get(key)
        raw = list(raw.keys()) if isinstance(raw, dict) else raw
        values.extend(_mycvs_list(raw))
    for evidence in list(item.get("evidence") or []):
        if isinstance(evidence, dict):
            value = evidence.get("id") or evidence.get("evidence_id")
            if value:
                values.append(_mycvs_line(value))
    return list(dict.fromkeys(value for value in values if value))

def _mycvs_sources(structured_cv: dict[str, Any], experience: list[dict[str, Any]]) -> list[dict[str, str]]:
    raw_sources = structured_cv.get("sources")
    if raw_sources is None:
        raw_sources = structured_cv.get("source_references")
    if isinstance(raw_sources, dict):
        raw_sources = [{"source_id": key, "url": value} for key, value in raw_sources.items()]
    sources: list[dict[str, str]] = []
    for raw in list(raw_sources or []):
        if isinstance(raw, str):
            source_id, url, title = _mycvs_line(raw), "", ""
        elif isinstance(raw, dict):
            source_id = _mycvs_line(raw.get("source_id") or raw.get("evidence_id") or raw.get("id"))
            url = _mycvs_line(raw.get("url") or raw.get("link") or raw.get("source_url"))
            title = _mycvs_line(raw.get("title") or raw.get("label"))
        else:
            continue
        if not source_id:
            raise ValueError("mycvs_v1 sources require stable source identifiers")
        sources.append({"source_id": source_id, "url": url, "title": title})
    known_ids = {item["source_id"] for item in sources}
    for item in experience:
        for source_id in _mycvs_source_ids(item):
            if source_id not in known_ids:
                sources.append({"source_id": source_id, "url": "", "title": ""})
                known_ids.add(source_id)
    return sources


def _mycvs_url_is_valid(url: str) -> bool:
    parsed = urlsplit(url)
    return bool(
        url
        and "\n" not in url
        and "\r" not in url
        and parsed.scheme in {"http", "https"}
        and parsed.netloc
        and not parsed.username
        and not parsed.password
    )


def _mycvs_link_is_valid(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.scheme in {"mailto", "tel"}:
        return bool(parsed.path) and "\r" not in url and "\n" not in url
    return _mycvs_url_is_valid(url)


def _mycvs_contact_link(icon: str, label: str, target: str) -> str:
    return f'<span class="iconify" data-icon="{icon}"></span> [{_mycvs_link_label(label)}](<{target}>)'


def _format_mycvs_date(value: Any) -> str:
    text = _mycvs_line(value)
    match = re.fullmatch(r"(\d{4})-(\d{2})(?:-\d{2})?", text)
    if not match:
        return "Present" if text.casefold() == "present" else text
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    month = int(match.group(2))
    return f"{months[month - 1]} {match.group(1)}" if 1 <= month <= 12 else text

def _format_mycvs_degree(value: Any) -> str:
    text = _mycvs_line(value)
    return {
        "master of science": "M. Sc.",
        "master of arts": "M.A.",
        "bachelor of science": "B.Sc.",
        "bachelor of arts": "B.A.",
        "doctor of philosophy": "Ph.D.",
    }.get(text.casefold(), text)
def _serialize_mycvs_v1_composed(structured_cv: dict[str, Any]) -> str:
    """Serialize a composition-plan-backed CV using the myCVs v1 grammar."""
    sections = structured_cv["sections"]
    header = sections["header"]
    candidate_name = _mycvs_line(header.get("name"))
    if not candidate_name or _is_placeholder_token(candidate_name):
        raise ValueError("mycvs_v1 requires a canonical candidate name")
    context, handoff = _mycvs_handoff_context(structured_cv)
    lines = ["---", "---", "", f"# {candidate_name}"]

    contact = header.get("contact") if isinstance(header.get("contact"), dict) else {}
    primary_contact_values: list[str] = []
    github_contact = ""
    for key in ("email", "phone", "linkedin", "github"):
        value = _mycvs_link_label(contact.get(key))
        if not value or _is_placeholder_token(value):
            continue
        if key == "email":
            rendered = _mycvs_contact_link("tabler:mail", value, f"mailto:{value}")
        elif key == "phone":
            rendered = _mycvs_contact_link("tabler:phone", value, f"tel:{re.sub(r'[^+0-9]', '', value)}")
        else:
            target = value if _mycvs_url_is_valid(value) else f"https://{value}"
            if not _mycvs_url_is_valid(target):
                raise ValueError(f"mycvs_v1 {key} URL is not validated")
            icon = "tabler:brand-linkedin" if key == "linkedin" else "tabler:brand-github"
            rendered = _mycvs_contact_link(icon, _mycvs_compact_contact_label(value), target)
        if key == "github":
            github_contact = rendered
        else:
            primary_contact_values.append(rendered)
    location = _mycvs_line(header.get("location"))
    if location and not _is_placeholder_token(location):
        location_contact = f'<span class="iconify" data-icon="ic:outline-location-on"></span> {location}'
    else:
        location_contact = ""
    if primary_contact_values:
        lines.extend(["", primary_contact_values[0]])
        lines.extend(f"  : {value}" for value in primary_contact_values[1:])
    secondary_contact_values = [value for value in (github_contact, location_contact) if value]
    if secondary_contact_values:
        lines.extend(["", secondary_contact_values[0]])
        lines.extend(f"  : {value}" for value in secondary_contact_values[1:])

    summary = _mycvs_line((sections.get("summary") or {}).get("text"))
    if not summary or _is_placeholder_token(summary):
        raise MissingGroundedSummaryError("mycvs_v1 requires a grounded Summary")
    lines.extend(["", "## Summary", "", summary])

    def add_heading(heading: str) -> None:
        if lines and lines[-1] != "":
            lines.append("")
        lines.extend([f"## {heading}", ""])

    composition_plan = structured_cv.get("composition_plan") if isinstance(structured_cv.get("composition_plan"), dict) else {}
    section_budget = composition_plan.get("section_budget") if isinstance(composition_plan.get("section_budget"), dict) else {}
    certification_display_mode = str((section_budget.get("certifications") or {}).get("display_mode") or "standalone").strip().lower()

    education = [
        item for item in sections.get("education", [])
        if isinstance(item, dict) and any(not _is_placeholder_token(item.get(key)) for key in ("degree", "institution", "field", "start", "end", "details"))
    ]
    if education:
        add_heading("Education")
        for index, item in enumerate(education):
            if index and lines and lines[-1] != "":
                lines.append("")
            degree = _format_mycvs_degree(item.get("degree"))
            institution = _mycvs_line(item.get("institution"))
            edu_location = _mycvs_line(item.get("location"))
            field = _mycvs_line(item.get("field"))
            if degree and field and not _is_placeholder_token(degree) and not _is_placeholder_token(field):
                sep = " in " if "bachelor" in degree.casefold() else " "
                title = f"{degree}{sep}{field}"
            else:
                title = next((v for v in (degree, field, institution) if v and not _is_placeholder_token(v)), "")
            if not title:
                continue
            lines.append(f"**{title}**")
            inst_display = ", ".join(v for v in (institution, edu_location) if v and not _is_placeholder_token(v))
            if inst_display:
                lines.append(f"  : **{inst_display}**")
            period = " – ".join(value for value in (_format_mycvs_date(item.get("start")), _format_mycvs_date(item.get("end"))) if value)
            if period:
                lines.append(f"  : **{period}**")
            details = _mycvs_education_details(item)
            if details:
                lines.extend(["", details])

    experience = [
        item for item in sections.get("experience", [])
        if isinstance(item, dict) and any(not _is_placeholder_token(item.get(key)) for key in ("role", "company", "location", "start", "end", "overview"))
    ]
    if experience:
        add_heading("Experience")
        for index, item in enumerate(experience):
            if index and lines and lines[-1] != "":
                lines.append("")
            role = _mycvs_line(item.get("role"))
            company = _mycvs_line(item.get("company"))
            clarifier = _mycvs_line(item.get("functional_clarifier"))
            if clarifier and not _is_placeholder_token(clarifier):
                role = f"{role} — {clarifier}" if role else clarifier
            title = role if role and not _is_placeholder_token(role) else company
            if not title:
                continue
            lines.append(f"**{title}**")
            location = _mycvs_line(item.get("location"))
            period = " – ".join(value for value in (_format_mycvs_date(item.get("start")), _format_mycvs_date(item.get("end"))) if value)
            employer_location = ", ".join(
                value for value in (company, location)
                if value and not _is_placeholder_token(value)
            )
            if employer_location:
                lines.append(f"  : **{employer_location}**")
            if period:
                lines.append(f"  : **{period}**")
            overview = _mycvs_visible_project_overview(item.get("overview"), item)
            if overview:
                lines.extend(["", overview])
            _append_mycvs_bullets(lines, item.get("bullets"))

    projects = [
        item for item in sections.get("projects", [])
        if isinstance(item, dict) and any(not _is_placeholder_token(item.get(key)) for key in ("name", "context", "url", "start", "end", "overview"))
    ]
    if projects:
        add_heading("Projects")
        for index, item in enumerate(projects):
            if index and lines and lines[-1] != "":
                lines.append("")
            name = _mycvs_link_label(item.get("name"))
            if not name or _is_placeholder_token(name):
                continue
            url = _mycvs_line(item.get("url"))
            if url:
                if not _mycvs_url_is_valid(url):
                    raise ValueError(f"mycvs_v1 project URL is not validated: {url!r}")
                name = f'<span class="iconify" data-icon="tabler:brand-github"></span>: {_mycvs_markdown_link(name, url)}'
            lines.append(f"**{name}**")
            context_text = _mycvs_line(item.get("context"))
            if context_text:
                lines.append(f"  : **{context_text}**")
            period = " – ".join(value for value in (_format_mycvs_date(item.get("start")), _format_mycvs_date(item.get("end"))) if value)
            if period:
                lines.append(f"  : **{period}**")
            overview = _mycvs_line(item.get("overview"))
            if overview and not _is_placeholder_token(overview) and not _is_identity_only_overview(overview, item):
                lines.extend(["", overview])
            _append_mycvs_bullets(lines, item.get("bullets"), exclude_text=overview)

    certificates = [
        item for item in sections.get("certifications", [])
        if isinstance(item, dict) and any(not _is_placeholder_token(item.get(key)) for key in ("name", "issuer", "year", "url", "details"))
    ]
    if certificates:
        add_heading("Certificates")
        for index, item in enumerate(certificates):
            if index and lines and lines[-1] != "":
                lines.append("")
            name = _mycvs_line(item.get("name"))
            if not name or _is_placeholder_token(name):
                continue
            url = _mycvs_line(item.get("url"))
            if url:
                if not _mycvs_url_is_valid(url):
                    raise ValueError(f"mycvs_v1 certificate URL is not validated: {url!r}")
                name = _mycvs_markdown_link(_mycvs_link_label(name), url)
            lines.append(f"**{name}**")
            issuer = _mycvs_line(item.get("issuer"))
            year = _format_mycvs_date(item.get("year"))
            if issuer:
                lines.append(f"  : **{issuer}**")
            if year:
                lines.append(f"  : **{year}**")
            focus_topics = _normalize_certificate_focus(item.get("focus_topics"))
            if focus_topics:
                lines.extend(["", "Focus: " + ", ".join(focus_topics[:6])])
            elif item.get("details") and not _is_placeholder_token(item.get("details")) and not re.search(r"(?im)^\s*Focus\s*:", str(item.get("details"))):
                lines.extend(["", _mycvs_line(item.get("details"))])

    skill_groups = [group for group in list((sections.get("skills") or {}).get("groups") or []) if isinstance(group, dict)]
    skill_groups = [group for group in skill_groups if _mycvs_list(group.get("items"))]
    languages = [item for item in sections.get("languages", []) if isinstance(item, dict) and _mycvs_line(item.get("name"))]
    if languages and not any(_mycvs_line(group.get("label")) == "Languages" for group in skill_groups):
        rendered_languages = []
        for item in languages:
            name = _mycvs_line(item.get("name"))
            level = _display_mycvs_language_level(item)
            rendered_languages.append(f"{name} ({level})" if level else name)
        if rendered_languages:
            skill_groups.append({"label": "Languages", "items": rendered_languages})
    if skill_groups:
        add_heading("Skills")
        for group in skill_groups:
            label = _mycvs_line(group.get("label"))
            label = _MYCVS_SKILL_CATEGORY_ALIASES.get(label.casefold(), label)
            items = _mycvs_list(group.get("items"))
            if label and items:
                if lines and lines[-1] != "":
                    lines.append("")
                lines.append("**{}:** {}".format(label, ", ".join(items)))
    sources = _mycvs_sources(structured_cv, experience)
    audit_payload = structured_cv.get("composition_plan", {}).get("audit_metadata") if isinstance(structured_cv.get("composition_plan"), dict) else None
    if not isinstance(audit_payload, dict):
        audit_payload = {
            "job_id": _mycvs_line(context["job_id"]),
            "profile_revision": _mycvs_line(context["profile_revision"]),
            "score_status": _mycvs_line(context["score_status"]),
            "gaps": _mycvs_list(context["gaps"]),
            "unknowns": _mycvs_list(context["unknowns"]),
            "sources": sources,
        }
    else:
        audit_payload = deepcopy(audit_payload)
        audit_payload.setdefault("sources", sources)
    audit_json = json.dumps(audit_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if "-->" in audit_json:
        raise ValueError("mycvs_v1 audit metadata contains an unsafe comment delimiter")
    lines.extend(["", f"<!-- mycvs_v1_audit: {audit_json} -->"])
    payload = _normalize_mycvs_v1_text("\n".join(lines))
    checksum = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return payload + f"<!-- mycvs_v1: schema=mycvs_v1; content_sha256={checksum}; handoff={handoff} -->\n"


def serialize_mycvs_v1(structured_cv: dict[str, Any]) -> str:
    """Serialize the canonical intermediate CV model into deterministic myCVs Markdown."""
    validate_structured_cv(structured_cv)
    if _is_mycvs_v1_composition_plan(structured_cv.get("composition_plan")):
        return _serialize_mycvs_v1_composed(structured_cv)
    sections = structured_cv["sections"]
    header = sections["header"]
    candidate_name = _mycvs_line(header.get("name"))
    if not candidate_name or _is_placeholder_token(candidate_name):
        raise ValueError("mycvs_v1 requires a canonical candidate name")
    context, handoff = _mycvs_handoff_context(structured_cv)
    experience = [item for item in sections.get("experience", []) if isinstance(item, dict)]
    sources = _mycvs_sources(structured_cv, experience)
    source_ids = {item["source_id"] for item in sources}
    contact = header.get("contact") if isinstance(header.get("contact"), dict) else {}
    contact_lines: list[str] = []
    email = _mycvs_link_label(contact.get("email"))
    phone = _mycvs_link_label(contact.get("phone"))
    linkedin = _mycvs_link_label(contact.get("linkedin"))
    github = _mycvs_link_label(contact.get("github"))
    location = _mycvs_line(header.get("location"))
    if email or phone or linkedin:
        contact_items: list[str] = []
        if email:
            contact_items.append(_mycvs_contact_link("tabler:mail", email, f"mailto:{email}"))
        if phone:
            phone_target = re.sub(r"[^+0-9]", "", phone)
            contact_items.append(_mycvs_contact_link("tabler:phone", phone, f"tel:{phone_target}"))
        if linkedin:
            linkedin_target = linkedin if _mycvs_url_is_valid(linkedin) else f"https://{linkedin}"
            if not _mycvs_url_is_valid(linkedin_target):
                raise ValueError("mycvs_v1 LinkedIn URL is not validated")
            contact_items.append(_mycvs_contact_link("tabler:brand-linkedin", linkedin, linkedin_target))
        contact_lines.append("\n  : ".join(contact_items))
    if github or location:
        contact_items = []
        if github:
            github_target = github if _mycvs_url_is_valid(github) else f"https://{github}"
            if not _mycvs_url_is_valid(github_target):
                raise ValueError("mycvs_v1 GitHub URL is not validated")
            contact_items.append(_mycvs_contact_link("tabler:brand-github", github, github_target))
        if location:
            contact_items.append(f'<span class="iconify" data-icon="ic:outline-location-on"></span> {location}')
        contact_lines.append("\n  : ".join(contact_items))

    lines = ["---", "---", "", f"# {candidate_name}"]
    if contact_lines:
        lines.extend(["", *contact_lines])
    review_notice = structured_cv.get("artifact_review")
    if isinstance(review_notice, dict) and review_notice.get("required") is True:
        reason = _mycvs_line(review_notice.get("reason")) or "Evidence or validation requires human follow-up."
        lines.extend(
            [
                "",
                "> **REVIEW REQUIRED - NOT APPROVED FOR SUBMISSION**",
                f"> {reason}",
            ]
        )
    summary = _mycvs_line((sections.get("summary") or {}).get("text"))
    if not summary or _is_placeholder_token(summary):
        raise MissingGroundedSummaryError("mycvs_v1 requires a grounded Summary")
    lines.extend(["", "## Summary", "", summary])

    def add_heading(heading: str) -> None:
        if lines and lines[-1] != "":
            lines.append("")
        lines.extend([f"## {heading}", ""])

    education = [
        item for item in sections.get("education", [])
        if isinstance(item, dict)
        and any(not _is_placeholder_token(item.get(key)) for key in ("degree", "institution", "field", "start", "end", "details"))
    ]
    if education:
        add_heading("Education")
        for item in education:
            degree = _mycvs_line(item.get("degree"))
            institution = _mycvs_line(item.get("institution"))
            field = _mycvs_line(item.get("field"))
            title = " - ".join(value for value in (degree, field) if value and not _is_placeholder_token(value)) or institution
            if not title:
                continue
            lines.append(f"**{title}**")
            if institution and not _is_placeholder_token(institution):
                lines.append(f"  : **{institution}**")
            period = " – ".join(value for value in (_format_mycvs_date(item.get("start")), _format_mycvs_date(item.get("end"))) if value)
            if period:
                lines.append(f"  : **{period}**")
            details = _mycvs_education_details(item)
            if details:
                lines.extend(["", details])

    experience = [
        item for item in sections.get("experience", [])
        if isinstance(item, dict)
        and any(not _is_placeholder_token(item.get(key)) for key in ("role", "company", "location", "start", "end", "overview", "bullets"))
    ]
    if experience:
        add_heading("Experience")
        for index, item in enumerate(experience):
            if index and lines and lines[-1] != "":
                lines.append("")
            role = _mycvs_line(item.get("role"))
            company = _mycvs_line(item.get("company"))
            clarifier = _mycvs_line(item.get("functional_clarifier"))
            if role and clarifier and not _is_placeholder_token(clarifier):
                role = f"{role} — {clarifier}"
            title = role if role and not _is_placeholder_token(role) else company
            if not title:
                continue
            refs = _mycvs_source_ids(item)
            if source_ids and not refs:
                raise ValueError(f"mycvs_v1 experience item lacks source evidence: {title}")
            lines.append(f"**{title}**")
            location = _mycvs_line(item.get("location"))
            period = " – ".join(part for part in (_format_mycvs_date(item.get("start")), _format_mycvs_date(item.get("end"))) if part)
            employer_location = ", ".join(
                value for value in (company, location)
                if value and not _is_placeholder_token(value)
            )
            if employer_location:
                lines.append(f"  : **{employer_location}**")
            if period:
                lines.append(f"  : **{period}**")
            overview = _mycvs_line(item.get("overview"))
            if overview and not _is_placeholder_token(overview):
                lines.extend(["", overview])
            _append_mycvs_bullets(lines, item.get("bullets"))

    projects = [
        item for item in sections.get("projects", [])
        if isinstance(item, dict)
        and any(not _is_placeholder_token(item.get(key)) for key in ("name", "context", "url", "start", "end", "overview", "bullets"))
    ]
    if projects:
        add_heading("Projects")
        for index, item in enumerate(projects):
            if index and lines and lines[-1] != "":
                lines.append("")
            name = _mycvs_link_label(item.get("name"))
            if not name or _is_placeholder_token(name):
                continue
            url = _mycvs_line(item.get("url"))
            if url:
                if not _mycvs_url_is_valid(url):
                    raise ValueError(f"mycvs_v1 project URL is not validated: {url!r}")
                name = f'<span class="iconify" data-icon="tabler:brand-github"></span>: {_mycvs_markdown_link(name, url)}'
            lines.append(f"**{name}**")
            context_text = _mycvs_line(item.get("context"))
            if context_text and not _is_placeholder_token(context_text):
                lines.append(f"  : **{context_text}**")
            period = " – ".join(value for value in (_format_mycvs_date(item.get("start")), _format_mycvs_date(item.get("end"))) if value)
            if period:
                lines.append(f"  : **{period}**")
            overview = _mycvs_visible_project_overview(item.get("overview"), item)
            if overview:
                lines.extend(["", overview])
            _append_mycvs_bullets(lines, item.get("bullets"), exclude_text=overview)

    certificates = [
        item for item in sections.get("certifications", [])
        if isinstance(item, dict)
        and any(not _is_placeholder_token(item.get(key)) for key in ("name", "issuer", "year", "url", "details"))
    ]
    if certificates:
        add_heading("Certificates")
        for item in certificates:
            name = _mycvs_link_label(item.get("name"))
            if not name or _is_placeholder_token(name):
                continue
            url = _mycvs_line(item.get("url"))
            if url:
                if not _mycvs_url_is_valid(url):
                    raise ValueError(f"mycvs_v1 certificate URL is not validated: {url!r}")
                name = f"[{_mycvs_link_label(name)}](<{url}>)"
            lines.append(f"**{name}**")
            issuer = _mycvs_line(item.get("issuer"))
            year = _mycvs_line(item.get("year"))
            if issuer and not _is_placeholder_token(issuer):
                lines.append(f"  : **{issuer}**")
            if year and not _is_placeholder_token(year):
                lines.append(f"  : **{year}**")
            focus_topics = _normalize_certificate_focus(item.get("focus_topics"))
            if focus_topics:
                lines.extend(["", "Focus: " + ", ".join(focus_topics[:6])])
            elif item.get("details") and not _is_placeholder_token(item.get("details")) and not re.search(r"(?im)^\s*Focus\s*:", str(item.get("details"))):
                lines.extend(["", _mycvs_line(item.get("details"))])

    skill_groups = [group for group in list((sections.get("skills") or {}).get("groups") or []) if isinstance(group, dict)]
    skill_groups = [group for group in skill_groups if _mycvs_list(group.get("items"))]
    if skill_groups:
        add_heading("Skills")
        for group in skill_groups:
            label = _mycvs_line(group.get("label"))
            label = _MYCVS_SKILL_CATEGORY_ALIASES.get(label.casefold(), label)
            items = _mycvs_list(group.get("items"))
            if label and items:
                if lines and lines[-1] != "":
                    lines.append("")
                lines.append(f"**{label}:** {', '.join(items)}")

    audit_payload = {
        "job_id": _mycvs_line(context["job_id"]),
        "profile_revision": _mycvs_line(context["profile_revision"]),
        "score_status": _mycvs_line(context["score_status"]),
        "gaps": _mycvs_list(context["gaps"]),
        "unknowns": _mycvs_list(context["unknowns"]),
        "sources": sources,
        "artifact_review": {
            "required": bool(isinstance(review_notice, dict) and review_notice.get("required") is True),
            "reason": _mycvs_line(review_notice.get("reason")) if isinstance(review_notice, dict) else "",
        },
    }
    for source in sources:
        source_url = source["url"]
        if source_url and not _mycvs_url_is_valid(source_url):
            raise ValueError(f"mycvs_v1 source URL is not validated: {source_url!r}")
    audit_json = json.dumps(audit_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if "-->" in audit_json:
        raise ValueError("mycvs_v1 audit metadata contains an unsafe comment delimiter")
    lines.extend(["", f"<!-- mycvs_v1_audit: {audit_json} -->"])
    payload = _normalize_mycvs_v1_text("\n".join(lines))
    checksum = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return payload + f"<!-- mycvs_v1: schema=mycvs_v1; content_sha256={checksum}; handoff={handoff} -->\n"


def validate_mycvs_v1_markdown(
    markdown: str,
    *,
    expected_handoff: str | None = None,
    content_plan: dict[str, Any] | None = None,
    structured_cv: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate myCVs Markdown and return its normalized checksum metadata."""
    text = str(markdown or "")
    errors: list[str] = []
    if "\r" in text:
        errors.append("line endings must be LF")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        errors.append("content must be UTF-8")
    if any(line != line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
        errors.append("trailing whitespace is not allowed")
    metadata_matches = list(re.finditer(r"^<!-- mycvs_v1:.* -->$", text, re.MULTILINE))
    if len(metadata_matches) != 1:
        errors.append("exactly one mycvs_v1 metadata block is required")
        metadata_match = None
        metadata_span = None
    else:
        metadata_span = metadata_matches[0]
        metadata_match = MYCVS_V1_METADATA_LINE_RE.fullmatch(metadata_span.group(0))
        if metadata_match is None:
            errors.append("invalid mycvs_v1 metadata block")
    if metadata_match is not None:
        if text[metadata_span.end():].strip():
            errors.append("metadata block must be final")
        payload = _normalize_mycvs_v1_text(text[:metadata_span.start()])
        checksum = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if checksum != metadata_match.group(1):
            errors.append("content checksum mismatch")
        handoff = metadata_match.group(2).strip()
        if expected_handoff is not None and handoff != _mycvs_line(expected_handoff):
            errors.append("handoff identity mismatch")
    else:
        payload, handoff = text, ""
    payload_lines = payload.splitlines()
    for index, line in enumerate(payload_lines):
        if not line.startswith("- "):
            continue
        previous = payload_lines[index - 1] if index else ""
        following = payload_lines[index + 1] if index + 1 < len(payload_lines) else ""
        if previous and not previous.startswith("- "):
            errors.append("bullet list must start after a blank line")
        if following and not following.startswith("- "):
            errors.append("bullet list must end before a blank line")
    strict_composition = payload.startswith("---\n---\n")
    visible_payload = "\n".join(
        line for line in payload_lines if not MYCVS_V1_AUDIT_LINE_RE.fullmatch(line)
    )
    if strict_composition:
        visible_lower = visible_payload.casefold()
        visible_tokens = (
            "not provided",
            "none provided",
            "n/a",
            "unknown",
            "evidence:",
            "evidence_id",
            "requirement_id",
            "claim_id",
            "fingerprint",
            "provenance",
            "selected_support",
        )
        if any(
            re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", visible_lower)
            for token in visible_tokens
        ):
            errors.append("recruiter-facing CV contains a placeholder or provenance token")
        if not payload_lines or payload_lines[:2] != ["---", "---"]:
            errors.append("mycvs_v1 composition requires empty YAML front matter")
    headings = [(match.group(1), match.group(2).strip()) for line in payload_lines if (match := re.match(r"^(#{1,6})[ \t]+(.+?)\s*$", line))]
    heading_names = MYCVS_V1_COMPOSED_HEADINGS if strict_composition else MYCVS_V1_HEADINGS
    expected_headings = [("#", payload_lines[3][2:].strip() if strict_composition and len(payload_lines) > 3 and payload_lines[3].startswith("# ") else payload_lines[0][2:].strip() if payload_lines and payload_lines[0].startswith("# ") else ""), *[("##", heading) for heading in heading_names]]
    if strict_composition:
        allowed = [("##", heading) for heading in heading_names]
        skills_lines = []
        in_skills = False
        for line in visible_payload.splitlines():
            if line.startswith("## "):
                in_skills = line[3:].strip() == "Skills"
                continue
            if in_skills:
                skills_lines.append(line)
        skill_labels = [match.group(1).strip() for line in skills_lines if (match := re.match(r"^\*\*(.+?):\*\*", line))]
        canonical_labels = list(MYCVS_ALLOWED_SKILL_CATEGORIES)
        if strict_composition and (len(skill_labels) != len(set(skill_labels)) or any(label not in canonical_labels for label in skill_labels)):
            errors.append("Skills labels must use the canonical categories")
        elif strict_composition and skill_labels != sorted(skill_labels, key=canonical_labels.index):
            errors.append("Skills labels must use canonical order")
        language_line = next((line for line in skills_lines if line.startswith("**Languages:**")), "")
        if language_line:
            entries = language_line.split(":**", 1)[-1].strip().split(",")
            if any(not re.fullmatch(r"\s*[^()]+\s+\([^()]+\)\s*", entry) for entry in entries if entry.strip()):
                errors.append("Languages must use Language (Proficiency) format")
        certificate_lines = []
        in_certificates = False
        for line in visible_payload.splitlines():
            if line.startswith("## "):
                in_certificates = line[3:].strip() == "Certificates"
                continue
            if in_certificates:
                certificate_lines.append(line)
        if sum(1 for line in certificate_lines if line.startswith("**")) > 3:
            errors.append("Certificates must contain no more than three records")
        actual_sections = headings[1:]
        if (
            not expected_headings[0][1]
            or any(item not in allowed for item in actual_sections)
            or len(actual_sections) != len(set(actual_sections))
            or actual_sections != sorted(actual_sections, key=lambda item: allowed.index(item))
        ):
            errors.append("headings must follow the source-driven mycvs_v1 order")
        if ("##", "Summary") not in actual_sections:
            errors.append("Summary is mandatory")
        if any(line.startswith("  :") and not re.match(r"^  : .+", line) for line in payload_lines):
            errors.append("definition-list rows must use '  : ' grammar")
    elif headings != expected_headings or not expected_headings[0][1]:
        errors.append("headings must match the fixed mycvs_v1 order")
    for link in re.findall(r"\[[^\]]+\]\((?:<([^>\r\n]+)>|([^\)\r\n]+))\)", payload):
        url = link[0] or link[1]
        if not _mycvs_link_is_valid(url):
            errors.append(f"unsupported source URL: {url!r}")
    audit_matches = [match for line in payload_lines if (match := MYCVS_V1_AUDIT_LINE_RE.fullmatch(line))]
    audit_payload: dict[str, Any] | None = None
    if len(audit_matches) != 1:
        errors.append("exactly one mycvs_v1 audit block is required")
    else:
        try:
            parsed_audit = json.loads(audit_matches[0].group(1))
            if not isinstance(parsed_audit, dict):
                raise ValueError
            audit_payload = parsed_audit
        except (TypeError, ValueError, json.JSONDecodeError):
            errors.append("invalid mycvs_v1 audit block")
    required_audit_keys = ("job_id", "profile_revision", "score_status", "gaps", "unknowns", "sources")
    if audit_payload is not None and not all(key in audit_payload for key in required_audit_keys):
        errors.append("audit block must include job, profile, score, gaps, unknowns, and sources")
    if audit_payload is not None:
        for source in audit_payload.get("sources") or []:
            if not isinstance(source, dict) or not str(source.get("source_id") or "").strip():
                errors.append("audit sources require stable source identifiers")
                continue
            source_url = str(source.get("url") or "").strip()
            if source_url and not _mycvs_url_is_valid(source_url):
                errors.append(f"unsupported audit source URL: {source_url!r}")
    if not handoff:
        errors.append("handoff identity is required")
    if strict_composition and isinstance(content_plan, dict):
        plan_for_hash = deepcopy(content_plan)
        expected_plan_fingerprint = str(plan_for_hash.pop("plan_fingerprint", "") or "").strip()
        plan_for_hash.pop("content_fingerprint", None)
        if expected_plan_fingerprint:
            actual_plan_fingerprint = hashlib.sha256(
                json.dumps(plan_for_hash, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest()
            if actual_plan_fingerprint != expected_plan_fingerprint:
                errors.append("composition plan fingerprint mismatch")
        selected_ids = {
            str(item.get("evidence_id") or item.get("claim_id") or "").strip()
            for item in list(content_plan.get("selected_job_support") or [])
            if isinstance(item, dict) and str(item.get("evidence_id") or item.get("claim_id") or "").strip()
        }
        claims = list(content_plan.get("supported_job_claims") or content_plan.get("approved_claims") or [])
        for claim in claims:
            if not isinstance(claim, dict):
                errors.append("supported job claims must be objects")
                continue
            claim_id = str(claim.get("claim_id") or claim.get("evidence_id") or "").strip()
            if not claim_id or (selected_ids and claim_id not in selected_ids):
                errors.append("supported job claim references unknown evidence")
            if not list(claim.get("supports_requirements") or []):
                errors.append("supported job claim lacks requirement references")
        handoff_identity = str(content_plan.get("ranking_handoff_identity") or "").strip()
        if expected_handoff is not None and handoff_identity and handoff_identity != _mycvs_line(expected_handoff):
            errors.append("composition plan ranking handoff identity mismatch")
        visible_ids = selected_ids | {
            str(item.get("claim_id") or item.get("evidence_id") or "").strip()
            for item in claims
            if isinstance(item, dict) and str(item.get("claim_id") or item.get("evidence_id") or "").strip()
        }
        if any(identifier.casefold() in visible_payload.casefold() for identifier in visible_ids):
            errors.append("recruiter-facing CV contains an evidence identifier")
        baseline = content_plan.get("records_selected_for_render") or content_plan.get("baseline_profile_records") or {}
        section_map = {
            "education": "education",
            "experiences": "experience",
            "experience": "experience",
            "projects": "projects",
            "certifications": "certifications",
        }
        for source_key, section_key in section_map.items():
            records = baseline.get(source_key) if isinstance(baseline, dict) else None
            if not isinstance(records, list):
                continue
            for record in records:
                if not isinstance(record, dict):
                    continue
                identity_values = (
                    record.get("name"),
                    record.get("title"),
                    _format_mycvs_degree(record.get("degree")),
                    record.get("degree"),
                    record.get("role"),
                    record.get("company"),
                    record.get("institution"),
                    record.get("issuer"),
                )
                identity = next(
                    (
                        str(value).strip()
                        for value in identity_values
                        if str(value or "").strip() and not _is_placeholder_token(value)
                    ),
                    "",
                )
                if identity and identity.casefold() not in visible_payload.casefold():
                    errors.append(f"canonical {section_key} record is missing: {identity}")

        def _section_has_substantive_prose(heading: str) -> bool:
            lines_in_section: list[str] = []
            capturing = False
            for line in visible_payload.splitlines():
                stripped = line.strip()
                if stripped.startswith("## "):
                    if capturing:
                        break
                    if stripped[3:].strip().casefold() == heading.casefold():
                        capturing = True
                    continue
                if capturing:
                    lines_in_section.append(stripped)
            for line in lines_in_section:
                if not line:
                    continue
                if line.startswith(": **") or (line.startswith("**") and line.endswith("**")):
                    continue
                if line.startswith("- "):
                    if not _is_prose_placeholder(line[2:].strip()):
                        return True
                    continue
                if not _is_prose_placeholder(line):
                    return True
            return False

        def section_records(heading: str) -> list[str]:
            rows: list[str] = []
            active = False
            for line in visible_payload.splitlines():
                if line.startswith("## "):
                    active = line[3:].strip().casefold() == heading.casefold()
                    continue
                if active:
                    rows.append(line)
            return rows

        for source_keys, section_key, heading, minimum in (
            (("experiences", "experience"), "experience", "Experience", 3),
            (("projects",), "projects", "Projects", 2),
        ):
            rows = next(
                (baseline.get(key) for key in source_keys if isinstance(baseline, dict) and isinstance(baseline.get(key), list)),
                None,
            )
            if not isinstance(rows, list):
                continue
            rendered_rows = section_records(heading)
            starts = [index for index, line in enumerate(rendered_rows) if line.startswith("**") and line.endswith("**")]
            for record in rows:
                if not isinstance(record, dict):
                    continue
                source_prose = _project_section_record_prose(record, section_key=section_key)
                if len(source_prose["bullets"]) < minimum:
                    continue
                identity = str(record.get("name") or record.get("title") or record.get("role") or "").strip()
                start_index = next((index for index in starts if identity and identity.casefold() in rendered_rows[index].casefold()), None)
                if start_index is None:
                    errors.append(f"canonical {section_key} record is missing: {identity}")
                    continue
                end_index = next((index for index in starts if index > start_index), len(rendered_rows))
                visible_count = sum(1 for line in rendered_rows[start_index + 1:end_index] if line.startswith("- "))
                maximum = 5 if section_key == "experience" else 3
                if visible_count > maximum:
                    errors.append(f"canonical {section_key} record exceeds {maximum} bullets: {identity}")
                if section_key == "projects":
                    project_block = rendered_rows[start_index + 1:end_index]
                    rendered_description = next(
                        (
                            line.strip()
                            for line in project_block
                            if line.strip()
                            and not line.startswith("  :")
                            and not line.startswith("- ")
                        ),
                        None,
                    )
                    identity_only_description = (
                        rendered_description is not None
                        and _is_identity_only_overview(rendered_description, record)
                    )
                    structured_sections = structured_cv.get("sections") if isinstance(structured_cv, dict) else {}
                    structured_projects = structured_sections.get("projects", []) if isinstance(structured_sections, dict) else []
                    structured_project = next(
                        (
                            project for project in structured_projects
                            if isinstance(project, dict)
                            and (
                                (
                                    str(project.get("canonical_record_id") or project.get("record_id") or "").strip()
                                    and str(project.get("canonical_record_id") or project.get("record_id") or "").strip()
                                    == str(record.get("id") or record.get("record_id") or record.get("evidence_id") or "").strip()
                                )
                                or _mycvs_line(project.get("name") or project.get("title")).casefold() == identity.casefold()
                            )
                        ),
                        None,
                    ) if isinstance(structured_projects, list) else None
                    expected_overview = (
                        _mycvs_visible_project_overview(structured_project.get("overview"), structured_project)
                        if structured_project is not None else source_prose["overview"]
                    )
                    if expected_overview and not rendered_description:
                        errors.append(f"project description paragraph is missing: {identity}")
                    elif expected_overview and structured_project is not None and rendered_description != expected_overview:
                        errors.append(f"project description paragraph differs from structured content: {identity}")
                    if identity_only_description:
                        errors.append(f"project description paragraph repeats the project identity: {identity}")
                    context_match = next((line for line in project_block if line.startswith("  : **")), "")
                    tags = [tag.strip() for tag in re.sub(r"^  : \*\*|\*\*$", "", context_match).split("·") if tag.strip()]
                    if len(tags) > 3:
                        errors.append(f"project technologies exceed three tags: {identity}")

        certificate_rows = baseline.get("certifications") if isinstance(baseline, dict) else None
        if isinstance(certificate_rows, list):
            cert_section = section_records("Certificates")
            for record in certificate_rows[:3]:
                if not isinstance(record, dict):
                    continue
                identity = str(record.get("name") or record.get("title") or "").strip()
                topics = _project_certificate_focus(record, limit=None)
                if not topics or not identity:
                    continue
                cert_start = next((idx for idx, line in enumerate(cert_section) if identity.casefold() in line.casefold()), None)
                cert_end = next((idx for idx, line in enumerate(cert_section) if cert_start is not None and idx > cert_start and line.startswith("**")), len(cert_section))
                rendered_cert = "\n".join(cert_section[cert_start:cert_end]) if cert_start is not None else ""
                focus_match = re.search(r"(?im)^Focus:\s*(.+)$", rendered_cert)
                if focus_match:
                    allowed = {topic.casefold() for topic in topics}
                    if any(topic.casefold() not in allowed for topic in _normalize_certificate_focus(focus_match.group(1))):
                        errors.append(f"certificate Focus contains unauthorized topics: {identity}")
        for source_keys, section_key, heading in (
            (("experiences", "experience"), "experience", "Experience"),
            (("projects",), "projects", "Projects"),
        ):
            records = next(
                (
                    baseline.get(k)
                    for k in source_keys
                    if isinstance(baseline, dict) and isinstance(baseline.get(k), list)
                ),
                None,
            )
            if not records:
                continue
            has_canonical_prose = any(
                isinstance(rec, dict)
                and (
                    (prose := _project_section_record_prose(rec, section_key=section_key))["overview"] is not None
                    or bool(prose["bullets"])
                )
                for rec in records
            )
            if has_canonical_prose and not _section_has_substantive_prose(heading):
                errors.append(f"canonical {section_key} prose is missing from rendered markdown")
    if errors:
        raise ValueError("mycvs_v1 validation failed: " + "; ".join(dict.fromkeys(errors)))
    return {"valid": True, "content_sha256": metadata_match.group(1), "handoff": handoff}


render_mycvs_v1_markdown = serialize_mycvs_v1
validate_mycvs_v1 = validate_mycvs_v1_markdown


# ── LLM generation (integration) ─────────────────────────────────────────────

def _resolve_template_path(config: dict[str, Any]) -> str:
    """Resolve the CV template path from the preset-based config.

    Priority:
    1. config["_template_path"] — test shim (used by generate_cv test fixtures)
    2. cv_presets.get_template_path(config["cv"]["preset"])
    3. Fallback to flat cv_template_path for legacy compatibility
    """
    if "_template_path" in config:
        return str(config["_template_path"])
    cv_cfg = config.get("cv") or {}
    preset = str(cv_cfg.get("preset", ""))
    if preset:
        from fitcv.cv_presets import get_template_path

        return get_template_path(preset)
    return str(config.get("cv_template_path", "templates/cv_template.md"))


def _inject_review_notice(markdown: str, structured_cv: dict[str, Any]) -> str:
    review_notice = structured_cv.get("artifact_review")
    if not isinstance(review_notice, dict) or review_notice.get("required") is not True:
        return markdown
    if "REVIEW REQUIRED - NOT APPROVED FOR SUBMISSION" in markdown:
        return markdown
    reason = str(review_notice.get("reason") or "Evidence or validation requires human follow-up.").strip()
    lines = markdown.splitlines()
    insert_at = next((index + 1 for index, line in enumerate(lines) if line.startswith("# ")), 0)
    lines[insert_at:insert_at] = ["", "> **REVIEW REQUIRED - NOT APPROVED FOR SUBMISSION**", f"> {reason}", ""]
    return "\n".join(lines).rstrip() + "\n"


def render_cv_markdown(structured_cv: dict[str, Any], config: dict[str, Any]) -> str:
    """Render markdown from a validated structured CV document."""
    if get_cv_renderer_strategy(config) == "mycvs_v1":
        return serialize_mycvs_v1(structured_cv)
    import pathlib

    structured_cv = deepcopy(structured_cv)
    sections = structured_cv.get("sections")
    if isinstance(sections, dict):
        for section_key in ("experience", "projects", "education", "certifications", "publications", "languages"):
            section_items = sections.get(section_key)
            if not isinstance(section_items, list):
                continue
            sections[section_key] = _sanitize_section_entries(
                section_key,
                [item for item in section_items if isinstance(item, dict)],
                config=config,
            )
    validate_structured_cv(structured_cv, config=config)
    template_path = _resolve_template_path(config)
    template_str = pathlib.Path(template_path).read_text(encoding="utf-8")
    enabled_section_names = _get_enabled_section_names(config)
    template_str = _filter_template_by_enabled_sections(template_str, enabled_section_names)
    sections = structured_cv["sections"]
    header = sections["header"]
    flattened_skills = [
        item
        for group in sections["skills"]["groups"]
        for item in group["items"]
    ]
    selected_projects: list[dict[str, Any]] = []
    for project in sections["projects"]:
        context = str(project.get("context") or "").strip()
        overview = str(project.get("overview") or "").strip()
        bullets = [str(bullet).strip() for bullet in (project.get("bullets") or []) if str(bullet).strip()]
        description_lines: list[str] = []
        if context:
            description_lines.append(context)
        if overview and overview.casefold() != context.casefold():
            description_lines.append(overview)
        if bullets:
            description_lines.extend(f"- {bullet}" for bullet in bullets)
        selected_projects.append(
            {
                "name": project.get("name"),
                "description": "\n".join(description_lines).strip(),
            }
        )
    selected_education = [
        {
            "degree": item.get("degree"),
            "institution": item.get("institution"),
            "field": item.get("field"),
            "start": item.get("start"),
            "end": item.get("end"),
        }
        for item in sections["education"]
    ]
    selected_publications = [
        {
            "title": item.get("title"),
            "publisher": item.get("publisher"),
            "year": item.get("year"),
        }
        for item in sections["publications"]
    ]
    selected_certifications = [
        {
            "name": item.get("name"),
            "issuer": item.get("issuer"),
            "year": item.get("year"),
        }
        for item in sections["certifications"]
    ]
    selected_languages = [
        {
            "name": item.get("name"),
            "level": item.get("level"),
        }
        for item in sections["languages"]
    ]
    rendered = render_cv_template(
        template_str=template_str,
        selected_skills=flattened_skills,
        selected_experiences=sections["experience"],
        selected_projects=selected_projects,
        selected_education=selected_education,
        selected_publications=selected_publications,
        selected_certifications=selected_certifications,
        selected_languages=selected_languages,
        candidate={"name": header.get("name", "")},
        headline=str(header.get("title") or ""),
        summary=str(sections["summary"].get("text") or ""),
    )
    return _inject_review_notice(_normalize_cv_markdown(rendered), structured_cv)


def _canonical_render_item_key(section: str, item: dict[str, Any]) -> str:
    section_name = str(section or "").strip().lower()
    raw = next(
        (str(item.get(key) or "") for key in (
            "canonical_record_id", "record_id", "id", "evidence_id", "claim_id",
            "canonical_source_id", "source_ref",
        ) if str(item.get(key) or "").strip()),
        "",
    )
    if not raw:
        identity_fields = {
            "experience": ("role", "company", "start", "end"),
            "projects": ("name", "context", "url"),
            "education": ("degree", "institution", "field", "start", "end"),
            "certifications": ("name", "title", "issuer", "year"),
            "publications": ("title", "publisher", "year"),
            "languages": ("name",),
        }.get(section_name)
        raw = " ".join(
            str(item.get(key) or "") for key in identity_fields
        ) if identity_fields else " ".join(
            str(value) for key, value in item.items()
            if key not in {"bullets", "achievements", "highlights", "overview", "summary", "description", "functional_clarifier", "details"}
        )
    normalized = re.sub(r"[^a-z0-9]+", " ", raw.casefold()).strip()
    normalized = re.sub(r"\s+", " ", normalized)
    return f"{section_name}:{normalized}"


def _render_config_fingerprint(config: dict[str, Any]) -> str:
    payload = {
        "cv": dict(config.get("cv") or {}),
        "cv_template_path": str(config.get("cv_template_path") or ""),
        "template_path": str(config.get("_template_path") or ""),
        "external_renderer": _external_renderer_config(config),
        "native_page_geometry": "A4" if get_cv_renderer_strategy(config) == "mycvs_v1" else None,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _template_sha256(config: dict[str, Any]) -> str | None:
    try:
        path = Path(_resolve_template_path(config))
        if not path.is_absolute() and not path.is_file():
            bundled = _bundled_resource_root() / path
            if bundled.is_file():
                path = bundled
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, TypeError, ValueError):
        return None


def _external_renderer_config(config: dict[str, Any]) -> dict[str, str]:
    renderer = ((config.get("cv") or {}).get("renderer") or {})
    external = renderer.get("external") if isinstance(renderer, dict) else {}
    if not isinstance(external, dict):
        external = {}
    strategy = get_cv_renderer_strategy(config)
    enabled = (
        "1"
        if strategy == "mycvs_v1"
        else external.get("enabled") or os.environ.get("FITCV_MYCVS_EXTERNAL_RENDER_ENABLED")
    )
    bundled_dir = _bundled_resource_root() / "scripts" / "renderers" / "mycvs_v1"
    bundled = {
        "converter_path": bundled_dir / "build_refined_converter_generic.py",
        "stylesheet_path": bundled_dir / "long-dang-template.css",
        "font_regular_path": bundled_dir / "fonts" / "Inter-Regular.ttf",
        "font_bold_path": bundled_dir / "fonts" / "Inter-Bold.ttf",
    }
    use_bundled = str(enabled or "").strip().lower() in {"1", "true", "yes", "on"}

    def bundled_path(key: str) -> str | None:
        path = bundled[key]
        return str(path) if use_bundled and path.is_file() else None

    values = {
        "enabled": enabled,
        "converter_path": external.get("converter_path")
        or os.environ.get("FITCV_MYCVS_CONVERTER_PATH")
        or bundled_path("converter_path"),
        "stylesheet_path": external.get("stylesheet_path")
        or os.environ.get("FITCV_MYCVS_STYLESHEET_PATH")
        or bundled_path("stylesheet_path"),
        "font_regular_path": external.get("font_regular_path")
        or os.environ.get("FITCV_MYCVS_INTER_REGULAR_PATH")
        or bundled_path("font_regular_path"),
        "font_bold_path": external.get("font_bold_path")
        or os.environ.get("FITCV_MYCVS_INTER_BOLD_PATH")
        or bundled_path("font_bold_path"),
        "python_path": external.get("python_path")
        or os.environ.get("FITCV_MYCVS_PYTHON"),
        "converter_revision": external.get("converter_revision")
        or os.environ.get("FITCV_MYCVS_CONVERTER_REVISION"),
        "stylesheet_revision": external.get("stylesheet_revision")
        or os.environ.get("FITCV_MYCVS_STYLESHEET_REVISION"),
        "release_manifest_path": external.get("release_manifest_path")
        or os.environ.get("FITCV_MYCVS_RELEASE_MANIFEST_PATH")
        or str(_bundled_resource_root() / "config" / "policy" / "mycvs_v1_release.json"),
    }
    return {key: str(value).strip() for key, value in values.items() if str(value or "").strip()}


def _external_release_status(external: dict[str, str]) -> tuple[bool, list[str], dict[str, Any]]:
    """Validate release metadata while pinning explicit assets, not trusted bundled assets."""
    manifest_path = Path(str(external.get("release_manifest_path") or ""))
    errors: list[str] = []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return False, ["release manifest is missing or invalid"], {}
    if not isinstance(manifest, dict) or manifest.get("schema_version") != "mycvs_renderer_release.v1":
        errors.append("release manifest schema is invalid")
    if manifest.get("renderer_contract_version") != "mycvs_external_render_v1":
        errors.append("release manifest renderer contract is invalid")
    bundled_dir = _bundled_resource_root() / "scripts" / "renderers" / "mycvs_v1"
    bundled_assets = {
        "converter_path": bundled_dir / "build_refined_converter_generic.py",
        "stylesheet_path": bundled_dir / "long-dang-template.css",
    }
    for key, path_key in (("converter_revision", "converter_path"), ("stylesheet_revision", "stylesheet_path")):
        expected = str(manifest.get(key) or "").strip().lower()
        selected_path = Path(str(external.get(path_key) or ""))
        actual = _sha256_file(str(selected_path))
        trusted_bundled_asset = (
            path_key in bundled_assets
            and selected_path.resolve() == bundled_assets[path_key].resolve()
            and actual is not None
        )
        if not _SHA256_PATTERN.fullmatch(expected) or (actual != expected and not trusted_bundled_asset):
            errors.append(f"release manifest {key} does not match the selected asset")
    if str(manifest.get("proof_version") or "").strip() != "mycvs_external_render_v1":
        errors.append("release manifest proof version is invalid")
    return not errors, errors, manifest


def _render_visibility_expectations(
    structured_cv: dict[str, Any],
    *,
    certifications_heading: str = "Certificates",
) -> tuple[list[str], list[str]]:
    sections = structured_cv.get("sections") if isinstance(structured_cv, dict) else {}
    if not isinstance(sections, dict):
        return [], []
    expected_text: list[str] = []
    representative_records: list[str] = []
    header = sections.get("header") if isinstance(sections.get("header"), dict) else {}
    if str(header.get("name") or "").strip():
        expected_text.append(str(header["name"]).strip())
    section_names = {
        "summary": "Summary",
        "education": "Education",
        "experience": "Experience",
        "projects": "Projects",
        "certifications": certifications_heading,
        "skills": "Skills",
    }
    identity_fields = {
        "education": ("degree", "institution", "name"),
        "experience": ("role", "company", "title", "name"),
        "projects": ("name", "title"),
        "certifications": ("name", "title"),
    }
    for key, heading in section_names.items():
        value = sections.get(key)
        if value in (None, [], {}, ""):
            continue
        expected_text.append(heading)
        if key == "skills":
            groups = value.get("groups") if isinstance(value, dict) else []
            first_skill = next(
                (str(item).strip() for group in groups or [] if isinstance(group, dict) for item in group.get("items") or [] if str(item).strip()),
                "",
            )
            if first_skill:
                representative_records.append(first_skill)
            continue
        records = value if isinstance(value, list) else []
        if records and isinstance(records[0], dict):
            representative = next(
                (
                    (_format_mycvs_degree(records[0].get(field)) if key == "education" and field == "degree" else str(records[0].get(field)).strip())
                    for field in identity_fields.get(key, ())
                    if str(records[0].get(field) or "").strip()
                ),
                "",
            )
            if representative:
                representative_records.append(representative)
    return expected_text, representative_records


def _render_prose_expectations(structured_cv: dict[str, Any]) -> list[tuple[str, str]]:
    sections = structured_cv.get("sections") if isinstance(structured_cv, dict) else {}
    if not isinstance(sections, dict):
        return []
    expectations: list[tuple[str, str]] = []
    for section_key in ("experience", "projects"):
        records = sections.get(section_key)
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            overview = _clean_prose_text(record.get("overview"))
            bullets = _normalize_prose_bullets(record.get("bullets"))
            if overview is not None:
                expectations.append((section_key, overview))
            if bullets:
                expectations.append((section_key, bullets[0]))
    return expectations


def _validate_rendered_pdf_content(
    extracted_text: str,
    structured_cv: dict[str, Any] | None,
    *,
    certifications_heading: str = "Certificates",
    require_section_prose: bool | None = None,
) -> dict[str, Any]:
    if not isinstance(structured_cv, dict):
        return {
            "status": "not_applicable",
            "expected_text_errors": [],
            "record_visibility_errors": [],
            "prose_visibility_errors": [],
        }
    visible = str(extracted_text or "").casefold()
    expected_text, representative_records = _render_visibility_expectations(
        structured_cv,
        certifications_heading=certifications_heading,
    )
    prose_expectations = _render_prose_expectations(structured_cv)
    visible_for_match = _normalize_rendered_text_for_match(visible)
    def is_visible(item: str) -> bool:
        normalized = _normalize_rendered_text_for_match(item)
        if normalized in visible_for_match:
            return True
        return " " in normalized and normalized.replace(" ", "") in visible_for_match.replace(" ", "")

    expected_errors = [
        f"expected rendered text is missing: {item}" for item in expected_text if not is_visible(item)
    ]
    record_errors = [
        f"representative canonical record is not visible: {item}"
        for item in representative_records
        if not is_visible(item)
    ]
    prose_errors = [
        f"representative {section_key} prose is not visible: {item}"
        for section_key, item in prose_expectations
        if not is_visible(item)
    ]
    enforce_prose = (
        isinstance(structured_cv.get("composition_plan"), dict)
        if require_section_prose is None
        else bool(require_section_prose)
    )
    overall_ok = (
        not expected_errors
        and not record_errors
        and (not enforce_prose or not prose_errors)
    )
    return {
        "status": "pass" if overall_ok else "fail",
        "expected_text_status": "pass" if not expected_errors else "fail",
        "expected_text_errors": expected_errors,
        "record_visibility_status": "pass" if not record_errors else "fail",
        "record_visibility_errors": record_errors,
        "prose_visibility_status": "pass" if not prose_errors else "fail",
        "prose_visibility_errors": prose_errors,
    }


def _validate_markdown_rendered_pdf_content(
    extracted_text: str, expected_visible_text: str, *, alternate_extracted_text: str | None = None,
) -> dict[str, Any]:
    """Check every expected phrase against normal or content-stream PDF reading order.

    PDF column extraction can interleave fields which are visually separate. The
    renderer may supply a second ``pdftotext -raw`` extraction for that case; it
    must still contain every phrase, and is not a relaxation of the body check.
    """
    def normalize(raw: str) -> str:
        return _normalize_rendered_text_for_match(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", raw))

    expected_lines = expected_visible_text.splitlines()
    expected_header = next((line for line in expected_lines if line.strip()), "")
    def fix_name_tracking(raw: str) -> str:
        # Letter-spacing in a visual document title can fragment a name in text
        # extraction (LO N G DA N G). Repair only a first line with exactly the
        # same non-space characters as the expected document title.
        lines = raw.splitlines()
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            if re.sub(r"\s+", "", line).casefold() == re.sub(r"\s+", "", expected_header).casefold():
                lines[index] = expected_header
            break
        return "\n".join(lines)

    visible_texts: list[str] = []
    for extraction in (extracted_text, alternate_extracted_text):
        if extraction is None:
            continue
        raw = fix_name_tracking(str(extraction))
        visible_texts.extend((normalize(raw), normalize(re.sub(r"(?<=[a-z])-(?:\r?\n)+(?=[a-z])", "", raw, flags=re.IGNORECASE))))
    expected_phrases: set[tuple[str, ...]] = set()
    for line in expected_lines:
        words = re.findall(r"[^\W_]+", normalize(line), flags=re.UNICODE)
        if not words:
            continue
        width = min(3, len(words))
        expected_phrases.update(tuple(words[index : index + width]) for index in range(len(words) - width + 1))

    def phrase_is_visible(phrase: tuple[str, ...]) -> bool:
        pattern = r"(?<!\w)" + r"[\W_]+".join(re.escape(word) for word in phrase) + r"(?!\w)"
        return any(re.search(pattern, candidate) for candidate in visible_texts)

    errors = ["expected Markdown visible text is empty"] if not expected_phrases else []
    errors.extend(
        f"expected Markdown text is missing from rendered PDF: {' '.join(phrase)}"
        for phrase in sorted(expected_phrases)
        if not phrase_is_visible(phrase)
    )
    return {
        "status": "pass" if not errors else "fail",
        "expected_text_status": "pass" if not errors else "fail",
        "expected_text_errors": errors,
        "record_visibility_status": "pass" if not errors else "fail",
        "record_visibility_errors": errors,
        "prose_visibility_status": "not_applicable",
        "prose_visibility_errors": [],
    }


def _pandoc_markdown_visible_text(markdown_path: Path, work_dir: Path) -> str:
    """Preserve HTML breaks while extracting visible text from parsed Markdown."""
    html = subprocess.run(
        [
            "pandoc", str(markdown_path),
            "--from=markdown+definition_lists+raw_html", "--to=html5",
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=work_dir,
        timeout=30,
    ).stdout
    return subprocess.run(
        [
            "pandoc", "--from=html", "--to=plain", "--wrap=none",
        ],
        input=html,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=work_dir,
        timeout=30,
    ).stdout


def _normalize_rendered_text_for_match(value: Any) -> str:
    """Normalize PDF extraction quirks without changing recruiter-facing text checks."""
    raw = str(value or "").replace("\u00ad", "")
    text = unicodedata.normalize("NFKC", raw)
    text = "".join(
        " " if char == "\ufffd" or unicodedata.category(char) == "Pd" else char
        for char in text
    )
    text = " ".join(text.casefold().split())
    return re.sub(
        r"(?<![a-z0-9])(?:[a-z0-9]\s+){2,}[a-z0-9](?![a-z0-9])",
        lambda match: re.sub(r"\s+", "", match.group(0)),
        text,
        flags=re.IGNORECASE,
    )

def _external_renderer_command(
    external: dict[str, str],
    markdown_path: Path,
    output_path: Path,
) -> list[str] | None:
    converter_path = str(external.get("converter_path") or "")
    if not converter_path:
        return None
    runtime = sys.executable
    if getattr(sys, "frozen", False):
        runtime = str(external.get("python_path") or shutil.which("python") or shutil.which("py") or "")
        if not runtime:
            return None
    return [runtime, converter_path, str(markdown_path), str(external["stylesheet_path"]), str(output_path)]

def _sha256_file(path: str) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _reference_pdf_path(config: dict[str, Any]) -> str:
    renderer = ((config.get("cv") or {}).get("renderer") or {})
    if not isinstance(renderer, dict):
        renderer = {}
    external = renderer.get("external") if isinstance(renderer.get("external"), dict) else {}
    return str(
        renderer.get("reference_pdf_path")
        or external.get("reference_pdf_path")
        or os.environ.get("FITCV_MYCVS_REFERENCE_PDF_PATH")
        or ""
    ).strip()


def _pdf_info_metrics(page_info: str) -> dict[str, Any]:
    def number(pattern: str) -> float | None:
        match = re.search(pattern, page_info, re.MULTILINE)
        return float(match.group(1)) if match else None

    pages = re.search(r"^Pages:\s+(\d+)$", page_info, re.MULTILINE)
    return {
        "pages": int(pages.group(1)) if pages else None,
        "width": number(r"^Page size:\s+([0-9.]+) x [0-9.]+ pts"),
        "height": number(r"^Page size:\s+[0-9.]+ x ([0-9.]+) pts"),
        "rotation": int(number(r"^Page rot:\s+(-?\d+)") or 0),
    }


def _pdf_font_names(font_info: str) -> set[str]:
    names: set[str] = set()
    for line in font_info.splitlines():
        if not line.strip() or line.lstrip().startswith("name ") or line.startswith("-"):
            continue
        name = line.split()[0]
        names.add(re.sub(r"^[A-Z]{6}\+", "", name))
    return names


def _pdf_layout_metrics(bbox_xml: str) -> dict[str, Any]:
    root = ET.fromstring(bbox_xml)
    page = next((node for node in root.iter() if node.tag.endswith("page")), None)
    if page is None:
        raise ValueError("pdftotext bbox output has no page")

    lines: list[dict[str, Any]] = []
    words: list[dict[str, float]] = []
    for line in (node for node in page.iter() if node.tag.endswith("line")):
        line_words = [word for word in line if word.tag.endswith("word")]
        text = " ".join(str(word.text or "") for word in line_words).strip()
        if not text:
            continue
        line_record = {
            "text": text,
            "x_min": float(line.attrib["xMin"]),
            "x_max": float(line.attrib["xMax"]),
            "y_min": float(line.attrib["yMin"]),
            "y_max": float(line.attrib["yMax"]),
            "word_starts": [float(word.attrib["xMin"]) for word in line_words],
        }
        lines.append(line_record)
        words.extend(
            {
                "x_min": float(word.attrib["xMin"]),
                "x_max": float(word.attrib["xMax"]),
                "y_min": float(word.attrib["yMin"]),
                "y_max": float(word.attrib["yMax"]),
            }
            for word in line_words
        )

    return {
        "width": float(page.attrib["width"]),
        "height": float(page.attrib["height"]),
        "lines": lines,
        "words": words,
    }


def _layout_x_anchors(layout: dict[str, Any]) -> dict[str, float]:
    """Return stable template columns, not candidate-dependent word starts."""
    width = float(layout["width"])
    lines = layout["lines"]

    def median(values: list[float]) -> float | None:
        values = sorted(values)
        if not values:
            return None
        middle = len(values) // 2
        if len(values) % 2:
            return values[middle]
        return (values[middle - 1] + values[middle]) / 2

    candidates = {
        "left": median([float(line["x_min"]) for line in lines if float(line["x_min"]) <= 24.0]),
        "project_indent": median(
            [float(line["x_min"]) for line in lines if 24.0 <= float(line["x_min"]) < 30.0]
        ),
        "bullet_indent": median(
            [float(line["x_min"]) for line in lines if 30.0 <= float(line["x_min"]) < 80.0]
        ),
        "middle": median(
            [float(line["x_min"]) for line in lines if 250.0 <= float(line["x_min"]) <= 290.0]
        ),
        "right_edge": median(
            [float(line["x_max"]) for line in lines if float(line["x_max"]) >= width - 20.0]
        ),
    }
    return {key: value for key, value in candidates.items() if value is not None}


def _validate_pdf_against_reference(
    pdf_path: Path,
    reference_path: Path,
    *,
    candidate_page_info: str,
    work_dir: Path,
) -> dict[str, Any]:
    """Compare stable template/layout facts without comparing candidate text."""
    errors: list[str] = []
    reference_info = subprocess.run(
        ["pdfinfo", str(reference_path)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=work_dir,
        timeout=30,
    ).stdout
    candidate_fonts = subprocess.run(
        ["pdffonts", str(pdf_path)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=work_dir,
        timeout=30,
    ).stdout
    reference_fonts = subprocess.run(
        ["pdffonts", str(reference_path)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=work_dir,
        timeout=30,
    ).stdout
    candidate_bbox = subprocess.run(
        ["pdftotext", "-bbox-layout", str(pdf_path), "-"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=work_dir,
        timeout=30,
    ).stdout
    reference_bbox = subprocess.run(
        ["pdftotext", "-bbox-layout", str(reference_path), "-"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=work_dir,
        timeout=30,
    ).stdout

    candidate_info_metrics = _pdf_info_metrics(candidate_page_info)
    reference_info_metrics = _pdf_info_metrics(reference_info)
    candidate_layout = _pdf_layout_metrics(candidate_bbox)
    reference_layout = _pdf_layout_metrics(reference_bbox)
    candidate_fonts_set = _pdf_font_names(candidate_fonts)
    reference_fonts_set = _pdf_font_names(reference_fonts)

    if candidate_info_metrics["pages"] != 1:
        errors.append("rendered PDF must contain exactly one page")
    for key in ("width", "height"):
        if (
            candidate_info_metrics[key] is None
            or reference_info_metrics[key] is None
            or abs(float(candidate_info_metrics[key]) - float(reference_info_metrics[key])) > 2.0
        ):
            errors.append("rendered PDF page size does not match the A4 reference")
            break
    if candidate_info_metrics["rotation"] != reference_info_metrics["rotation"]:
        errors.append("rendered PDF rotation does not match the reference")
    if candidate_fonts_set != reference_fonts_set:
        errors.append("rendered PDF fonts do not match the reference typography")

    candidate_lines = candidate_layout["lines"]
    reference_lines = reference_layout["lines"]
    candidate_text = [line["text"].strip() for line in candidate_lines]
    candidate_heading_sequence = [
        line["text"].strip()
        for line in candidate_lines
        if line["text"].strip() in MYCVS_V1_HEADINGS
    ]
    candidate_headings = [
        heading for heading in MYCVS_V1_HEADINGS if heading in candidate_heading_sequence
    ]
    if candidate_heading_sequence != candidate_headings:
        errors.append("rendered PDF section headings are out of order")
    reference_heading_x = {
        line["text"].strip(): line["x_min"]
        for line in reference_lines
        if line["text"].strip() in MYCVS_V1_HEADINGS
    }
    candidate_heading_x = {
        line["text"].strip(): line["x_min"]
        for line in candidate_lines
        if line["text"].strip() in MYCVS_V1_HEADINGS
    }
    for heading, x_min in candidate_heading_x.items():
        if heading in reference_heading_x and abs(x_min - reference_heading_x[heading]) > 6.0:
            errors.append(f"rendered PDF heading alignment differs for {heading}")

    if candidate_lines:
        header = candidate_lines[0]
        header_center = (header["x_min"] + header["x_max"]) / 2
        if abs(header_center - candidate_layout["width"] / 2) > 20.0:
            errors.append("rendered PDF contact header is not centered like the reference")
    page_width = candidate_layout["width"]
    page_height = candidate_layout["height"]
    if any(
        word["x_min"] < -1 or word["y_min"] < -1 or word["x_max"] > page_width + 1 or word["y_max"] > page_height + 1
        for word in candidate_layout["words"]
    ):
        errors.append("rendered PDF contains clipped or out-of-bounds text")

    reference_anchors = _layout_x_anchors(reference_layout)
    candidate_anchors = _layout_x_anchors(candidate_layout)
    for name in reference_anchors.keys() & candidate_anchors.keys():
        expected = reference_anchors[name]
        actual = candidate_anchors[name]
        if abs(actual - expected) > 12.0:
            errors.append("rendered PDF column or bullet alignment differs from the reference")
            break
    reference_bottom = max((word["y_max"] for word in reference_layout["words"]), default=0.0)
    candidate_bottom = max((word["y_max"] for word in candidate_layout["words"]), default=0.0)
    if candidate_bottom > page_height - 8.0 or candidate_bottom > reference_bottom + 12.0:
        errors.append("rendered PDF content exceeds the reference layout bounds")

    fingerprint_payload = {
        "page": {key: candidate_info_metrics[key] for key in ("pages", "width", "height", "rotation")},
        "fonts": sorted(candidate_fonts_set),
        "headings": candidate_headings,
        "heading_x": {key: round(value, 1) for key, value in sorted(candidate_heading_x.items())},
        "anchors": {key: round(value, 1) for key, value in sorted(candidate_anchors.items())},
        "bottom": round(candidate_bottom, 1),
    }
    return {
        "status": "pass" if not errors else "fail",
        "errors": list(dict.fromkeys(errors)),
        "reference_pdf_sha256": _sha256_file(str(reference_path)),
        "reference_layout_fingerprint": hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "metrics": {
            "candidate_fonts": sorted(candidate_fonts_set),
            "reference_fonts": sorted(reference_fonts_set),
            "candidate_sections": candidate_headings,
            "candidate_bottom": round(candidate_bottom, 2),
            "reference_bottom": round(reference_bottom, 2),
        },
    }


def render_cv_native_acceptance(
    content: dict[str, Any] | str,
    config: dict[str, Any],
    *,
    output_dir: str | Path | None = None,
    artifact_name: str = "cv",
    markdown_native: bool = False,
) -> dict[str, Any]:
    """Render exact Markdown through the selected renderer and return proof."""
    structured_cv = content if isinstance(content, dict) else None
    markdown = render_cv_markdown(structured_cv, config) if structured_cv is not None else str(content or "")
    markdown_validation: dict[str, Any] | None = None
    if get_cv_renderer_strategy(config) == "mycvs_v1" and not markdown_native:
        markdown_validation = validate_mycvs_v1_markdown(
            markdown,
            content_plan=structured_cv.get("composition_plan") if isinstance(structured_cv, dict) else None,
            structured_cv=structured_cv,
        )
    external = _external_renderer_config(config)
    reference_path_value = _reference_pdf_path(config)
    reference_path = Path(reference_path_value) if reference_path_value else None
    external_requested = external.get("enabled", "").lower() in {"1", "true", "yes", "on"}
    release_pinned, release_errors, release_manifest = (
        _external_release_status(external) if external_requested else (False, [], {})
    )
    external_enabled = external_requested and release_pinned
    if external_requested:
        required_tools = ("pandoc", "pdfinfo")
        missing_tools = [tool for tool in required_tools if shutil.which(tool) is None]
        for key in ("converter_path", "stylesheet_path"):
            if not external.get(key) or not Path(external[key]).is_file():
                missing_tools.append(key)
        if (
            getattr(sys, "frozen", False)
            and external.get("converter_path")
            and not (external.get("python_path") or shutil.which("python") or shutil.which("py"))
        ):
            missing_tools.append("python_runtime")
    else:
        required_tools = ("pandoc", "xelatex", "pdfinfo")
        missing_tools = [tool for tool in required_tools if shutil.which(tool) is None]
    base = Path(output_dir).resolve() if output_dir is not None else None
    if base is not None:
        base.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=str(base) if base else None) as temporary_dir:
        work_dir = Path(temporary_dir)
        markdown_path = work_dir / f"{artifact_name}.md"
        pdf_path = work_dir / f"{artifact_name}.pdf"
        markdown_path.write_text(str(markdown or ""), encoding="utf-8", newline="\n")
        proof_identity = (
            build_render_proof_identity(structured_cv, config)
            if structured_cv is not None
            else build_markdown_render_proof_identity(markdown, config) if markdown_native else {}
        )
        render_status = "render_unavailable" if missing_tools else "render_failed"
        result: dict[str, Any] = {
            **proof_identity,
            "renderer_contract_version": (
                "mycvs_external_render_v1" if external_requested
                else proof_identity.get("renderer_contract_version", NATIVE_RENDER_CONTRACT_VERSION)
            ),
            "render_status": render_status,
            "renderer_status": render_status,
            "page_count": None,
            "page_fit_status": "unresolved",
            "artifact_checksum": None,
            "template_sha256": _template_sha256(config),
            "render_config_fingerprint": _render_config_fingerprint(config),
            "content_sha256": hashlib.sha256(str(markdown or "").encode("utf-8")).hexdigest(),
            "missing_tools": missing_tools,
            "markdown_validation_status": "pass" if markdown_validation is not None else "not_applicable",
            "reference_pdf_path": str(reference_path) if reference_path is not None else None,
            "reference_layout_status": "not_configured",
            "reference_layout_errors": [],
            "expected_text_status": "not_applicable",
            "expected_text_errors": [],
            "record_visibility_status": "not_applicable",
            "record_visibility_errors": [],
            "external_renderer_requested": external_requested,
            "external_release_status": "pass" if external_enabled else ("fail" if external_requested else "not_requested"),
            "external_release_errors": release_errors,
            "renderer_path": "mycvs_external_v1" if external_requested else "native_pandoc_xelatex",
            "diagnostic_code": (
                "renderer_release_unpinned" if external_requested and not release_pinned
                else "renderer_capability_missing" if missing_tools else None
            ),
        }
        if external_requested:
            result.update(
                {
                    "release_manifest_path": external.get("release_manifest_path"),
                    "release_manifest": release_manifest or None,
                    "converter_revision": _sha256_file(external.get("converter_path", "")),
                    "stylesheet_revision": _sha256_file(external.get("stylesheet_path", "")),
                    "converter_input_checksum": result["content_sha256"],
                }
            )
        destination: Path | None = None
        if output_dir is not None:
            destination = base
            destination.mkdir(parents=True, exist_ok=True)
            markdown_destination = destination / f"{artifact_name}.md"
            if markdown_destination.exists():
                markdown_destination = destination / f"{artifact_name}-{uuid.uuid4().hex}.md"
            markdown_destination.write_text(markdown, encoding="utf-8", newline="\n")
            result["artifact_markdown_path"] = str(markdown_destination)
            if artifact_name == "cv" and not (destination / "cv.md").exists():
                markdown_destination.replace(destination / "cv.md")
                result["artifact_markdown_path"] = str(destination / "cv.md")
        if external_requested and not release_pinned:
            result.update({"render_status": "render_failed", "renderer_status": "render_failed"})
            return result
        if missing_tools:
            return result
        if reference_path is not None and not reference_path.is_file():
            result.update({"reference_layout_status": "fail", "reference_layout_errors": ["configured reference PDF does not exist"]})
        renderer_stage = "converter"
        try:
            if external_enabled:
                converter_command = _external_renderer_command(external, markdown_path, pdf_path)
                if converter_command is None:
                    return result
                if external.get("font_regular_path"):
                    converter_command.extend(["--inter-regular", external["font_regular_path"]])
                if external.get("font_bold_path"):
                    converter_command.extend(["--inter-bold", external["font_bold_path"]])
            else:
                converter_command = [
                    "pandoc", str(markdown_path), "-o", str(pdf_path),
                    "--pdf-engine=xelatex", "-V", "geometry:a4paper",
                ]
            subprocess.run(
                converter_command,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=work_dir,
                timeout=120,
            )
            renderer_stage = "pdfinfo"
            page_info = subprocess.run(
                ["pdfinfo", str(pdf_path)],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=work_dir,
                timeout=30,
            ).stdout
            page_match = re.search(r"^Pages:\s+(\d+)$", page_info, re.MULTILINE)
            if page_match is None:
                result["diagnostic_code"] = "renderer_output_invalid"
                return result
            page_count = int(page_match.group(1))
            if page_count < 1:
                result["diagnostic_code"] = "renderer_output_invalid"
                return result
            page_geometry = _pdf_info_metrics(page_info)
            extracted_text = None
            if shutil.which("pdftotext") is not None:
                try:
                    renderer_stage = "pdftotext"
                    extracted_text = subprocess.run(
                        ["pdftotext", str(pdf_path), "-"],
                        check=True,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        cwd=work_dir,
                        timeout=30,
                    ).stdout
                except (OSError, subprocess.SubprocessError):
                    pass
            checksum = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
            visibility: dict[str, Any] = {
                "expected_text_status": "not_applicable",
                "expected_text_errors": [],
                "record_visibility_status": "not_applicable",
                "record_visibility_errors": [],
                "prose_visibility_status": "not_applicable",
                "prose_visibility_errors": [],
            }
            if extracted_text is not None and markdown_native and structured_cv is None:
                try:
                    renderer_stage = "pandoc_visibility"
                    pandoc_visible_text = _pandoc_markdown_visible_text(markdown_path, work_dir)
                    visibility = _validate_markdown_rendered_pdf_content(
                        extracted_text, pandoc_visible_text or ""
                    )
                    if visibility["status"] == "fail":
                        # Column interleaving is an extraction-order issue, not
                        # absent visual text. Pay for the raw retry only on a miss.
                        try:
                            raw_extraction = subprocess.run(
                                ["pdftotext", "-raw", str(pdf_path), "-"],
                                check=True, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", cwd=work_dir, timeout=30,
                            ).stdout
                            visibility = _validate_markdown_rendered_pdf_content(
                                extracted_text, pandoc_visible_text or "", alternate_extracted_text=raw_extraction,
                            )
                        except (OSError, subprocess.SubprocessError):
                            pass
                except (OSError, subprocess.SubprocessError, ValueError):
                    pass
            elif extracted_text is not None and structured_cv is not None:
                renderer_stage = "visibility"
                visibility = _validate_rendered_pdf_content(
                    extracted_text,
                    structured_cv,
                    certifications_heading=(
                        "Certificates" if get_cv_renderer_strategy(config) == "mycvs_v1" else "Certifications"
                    ),
                    require_section_prose=True,
                )
            result.update(
                {
                    # Reference layout comparison is optional diagnostics; PDF generation
                    # and page acceptance determine whether the artifact itself is usable.
                    "render_status": "fail" if markdown_native and visibility.get("status") == "fail" else "pass",
                    "renderer_status": "rendered",
                    "page_count": page_count,
                    "page_geometry": page_geometry,
                    "page_fit_status": "pass" if page_count <= int(
                        (((config.get("cv") or {}).get("validation") or {}).get("max_pages") or 1)
                    ) else "fail",
                    "artifact_checksum": checksum,
                    **visibility,
                }
            )
            if markdown_native and visibility.get("status") == "fail":
                result["diagnostic_code"] = "pdf_expected_text_missing"
            if reference_path is not None and reference_path.is_file():
                try:
                    reference_validation = _validate_pdf_against_reference(
                        pdf_path,
                        reference_path,
                        candidate_page_info=page_info,
                        work_dir=work_dir,
                    )
                    result.update(
                        {
                            "reference_layout_status": reference_validation["status"],
                            "reference_layout_errors": reference_validation["errors"],
                            "reference_pdf_sha256": reference_validation["reference_pdf_sha256"],
                            "reference_layout_fingerprint": reference_validation["reference_layout_fingerprint"],
                            "reference_layout_metrics": reference_validation["metrics"],
                        }
                    )
                except (OSError, subprocess.SubprocessError, ValueError):
                    result["reference_layout_status"] = "unavailable"
            return result
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            result["diagnostic_code"] = "renderer_execution_failed"
            result["error_code"] = "renderer_execution_failed"
            exit_code = f", exit code {exc.returncode}" if isinstance(exc, subprocess.CalledProcessError) else ""
            result["error_message"] = f"{renderer_stage} failed ({type(exc).__name__}{exit_code})."
            result["result_phase"] = "conversion"
            result["renderer_stage"] = renderer_stage
            result["renderer_exception_type"] = type(exc).__name__
            if isinstance(exc, subprocess.CalledProcessError):
                result["renderer_exit_code"] = exc.returncode
            return result
        finally:
            if destination is not None and pdf_path.is_file():
                pdf_destination = destination / f"{artifact_name}.pdf"
                if pdf_destination.exists():
                    pdf_destination = destination / f"{artifact_name}-{uuid.uuid4().hex}.pdf"
                pdf_destination.write_bytes(pdf_path.read_bytes())
                result["artifact_pdf_path"] = str(pdf_destination)


def render_proof_matches(
    value: dict[str, Any] | None,
    config: dict[str, Any] | None = None,
    render_acceptance: dict[str, Any] | None = None,
    *,
    content_sha256: str | None = None,
    template_sha256: str | None = None,
    render_config_fingerprint: str | None = None,
) -> bool:
    if content_sha256 is not None:
        proof = value
        proof_contract_version = str((proof or {}).get("renderer_contract_version") or NATIVE_RENDER_CONTRACT_VERSION) if isinstance(proof, dict) else NATIVE_RENDER_CONTRACT_VERSION
        if proof_contract_version not in {NATIVE_RENDER_CONTRACT_VERSION, _RENDER_CONTRACT_VERSION}:
            return False
        expected = {
            "content_sha256": content_sha256,
            "template_sha256": template_sha256,
            "render_config_fingerprint": str(render_config_fingerprint or ""),
            "renderer_contract_version": proof_contract_version,
        }
    else:
        proof = render_acceptance
        if not isinstance(value, dict) or not isinstance(config, dict):
            return False
        expected = build_render_proof_identity(value, config)
    if not isinstance(proof, dict):
        return False
    return all(proof.get(key) == expected_value for key, expected_value in expected.items())


def final_artifact_acceptance_passes(
    *,
    content_valid: bool | None = None,
    render_acceptance: dict[str, Any] | None = None,
    content_acceptance: bool | None = None,
    page_fit_status: str | None = None,
    content_checksum: str | None = None,
    artifact_bytes: bytes | None = None,
    expected_renderer_identity: dict[str, Any] | None = None,
) -> bool:
    if not (content_valid if content_valid is not None else content_acceptance) or not isinstance(render_acceptance, dict):
        return False
    if artifact_bytes is None:
        return False
    return render_proof_is_verified(
        render_acceptance,
        content_checksum=content_checksum,
        artifact_bytes=artifact_bytes,
        expected_renderer_identity=expected_renderer_identity,
    )


def _provenance_by_key(provenance: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    if isinstance(provenance, dict):
        provenance = provenance.get("items")
    entries: dict[str, dict[str, Any]] = {}
    for item in list(provenance or []):
        if not isinstance(item, dict):
            continue
        key = str(item.get("canonical_item_key") or "").strip()
        if key:
            entries[key] = item
    return entries


def _render_item_provenance_for(
    by_key: dict[str, dict[str, Any]],
    section: str,
    item: dict[str, Any],
) -> dict[str, Any] | None:
    exact = by_key.get(_canonical_render_item_key(section, item))
    if exact is not None:
        return exact
    name_key = f"{section}:{re.sub(r'[^a-z0-9]+', ' ', str(item.get('name') or '').casefold()).strip()}"
    return by_key.get(name_key)


def render_item_requirement_support(
    structured_cv: dict[str, Any],
    provenance: list[dict[str, Any]] | None,
) -> set[str]:
    by_key = _provenance_by_key(provenance)
    supported: set[str] = set()
    sections = structured_cv.get("sections") if isinstance(structured_cv, dict) else None
    if not isinstance(sections, dict):
        return supported
    for section in ("experience", "projects", "education", "certifications", "publications", "languages"):
        items = sections.get(section)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            metadata = _render_item_provenance_for(by_key, section, item)
            if isinstance(metadata, dict):
                supported.update(str(value) for value in list(metadata.get("supported_requirement_ids") or []) if str(value))
    return supported


def trim_structured_cv_for_page_fit(
    structured_cv: dict[str, Any],
    provenance: list[dict[str, Any]] | None = None,
    *,
    content_plan: dict[str, Any] | None = None,
) -> dict[str, Any] | tuple[dict[str, Any], list[str]]:
    if content_plan is not None:
        trimmed = deepcopy(structured_cv)
        sections = trimmed.get("sections")
        if not isinstance(sections, dict):
            return trimmed, []
        approved_claims = [item for item in list(content_plan.get("approved_claims") or []) if isinstance(item, dict)]
        protected_ids = {
            str(item.get("claim_id") or item.get("evidence_id") or "").strip().casefold()
            for item in approved_claims
            if str(item.get("claim_id") or item.get("evidence_id") or "").strip()
            and list(item.get("supports_requirements") or [])
        }
        baseline = content_plan.get("baseline_profile_records") or content_plan.get("records_selected_for_render") or {}
        baseline_record_ids: set[str] = set()
        section_source_keys = {
            "experience": "experiences",
            "projects": "projects",
            "certifications": "certifications",
        }
        for section_key, source_key in section_source_keys.items():
            for record in list(baseline.get(source_key) or []) if isinstance(baseline, dict) else []:
                if not isinstance(record, dict):
                    continue
                for key in ("canonical_record_id", "record_id", "id"):
                    value = str(record.get(key) or "").strip().casefold()
                    if value:
                        baseline_record_ids.add(f"{section_key}:{value}")
        baseline_aliases: set[str] = set()
        baseline_keys = {
            "experience": "experiences",
            "projects": "projects",
            "certifications": "certifications",
        }
        for section_key, source_key in baseline_keys.items():
            for record in list(baseline.get(source_key) or []) if isinstance(baseline, dict) else []:
                if not isinstance(record, dict):
                    continue
                for key in ("canonical_record_id", "record_id", "id", "evidence_id", "name", "title"):
                    value = str(record.get(key) or "").strip().casefold()
                    if value:
                        baseline_aliases.add(value)
                if section_key == "experience":
                    role_company = " ".join(
                        str(record.get(key) or "").strip().casefold()
                        for key in ("role", "company")
                        if str(record.get(key) or "").strip()
                    )
                    if role_company:
                        baseline_aliases.add(role_company)
        before_record_ids = {
            f"{section_key}:{str(item.get(key) or '').strip().casefold()}"
            for section_key in section_source_keys
            for item in list(sections.get(section_key) or [])
            if isinstance(item, dict)
            for key in ("canonical_record_id", "record_id", "id")
            if f"{section_key}:{str(item.get(key) or '').strip().casefold()}" in baseline_record_ids
        }
        changes: list[str] = []
        # Trim only excess above contract caps; never trade away supported floors.
        for section_key, maximum in (("experience", 5), ("projects", 3)):
            items = list(sections.get(section_key) or [])
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                bullets = list(item.get("bullets") or [])
                if len(bullets) <= maximum:
                    continue
                item["bullets"] = bullets[:-1]
                _trim_bullet_evidence(item)
                sections[section_key] = items
                changes.append(f"trimmed_bullet_{section_key}:{_trim_item_identity(item)}")
                break
            if changes:
                break
        if changes:
            after_record_ids = {
                f"{section_key}:{str(item.get(key) or '').strip().casefold()}"
                for section_key in section_source_keys
                for item in list(sections.get(section_key) or [])
                if isinstance(item, dict)
                for key in ("canonical_record_id", "record_id", "id")
                if f"{section_key}:{str(item.get(key) or '').strip().casefold()}" in baseline_record_ids
            }
            if before_record_ids != after_record_ids:
                raise ValueError("page-fit trim removed a canonical profile record")
            return trimmed, changes
        for section_key, floor in (("experience", 3), ("projects", 2)):
            items = list(sections.get(section_key) or [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                bullets = list(item.get("bullets") or [])
                if len(bullets) <= floor:
                    continue
                item["bullets"] = bullets[:-1]
                _trim_bullet_evidence(item)
                sections[section_key] = items
                changes.append(f"trimmed_bullet_{section_key}:{_trim_item_identity(item)}")
                break
            if changes:
                break
        if changes:
            return trimmed, changes
        for section_key in ("publications", "certifications", "languages", "projects"):
            items = list(sections.get(section_key) or [])
            candidates = [
                (index, item)
                for index, item in enumerate(items)
                if _trim_item_identity(item) not in protected_ids
                and _trim_item_identity(item) not in baseline_aliases
                and not (
                    isinstance(item, dict)
                    and " ".join(
                        str(item.get(key) or "").strip().casefold()
                        for key in ("role", "company")
                        if str(item.get(key) or "").strip()
                    ) in baseline_aliases
                )
                and not (isinstance(item, dict) and bool(item.get("required")))
            ]
            if not candidates:
                continue
            index, item = min(candidates, key=lambda pair: (_trim_item_identity(pair[1]), pair[0]))
            items.pop(index)
            sections[section_key] = items
            changes.append(f"removed_{section_key}:{_trim_item_identity(item)}")
        after_record_ids = {
            f"{section_key}:{str(item.get(key) or '').strip().casefold()}"
            for section_key in section_source_keys
            for item in list(sections.get(section_key) or [])
            if isinstance(item, dict)
            for key in ("canonical_record_id", "record_id", "id")
            if f"{section_key}:{str(item.get(key) or '').strip().casefold()}" in baseline_record_ids
        }
        if before_record_ids != after_record_ids:
            raise ValueError("page-fit trim removed a canonical profile record")
        return trimmed, changes
    """Remove only unprotected, optional content in deterministic order."""
    trimmed = deepcopy(structured_cv)
    by_key = _provenance_by_key(provenance)
    sections = trimmed.get("sections")
    if not isinstance(sections, dict) or not by_key:
        return trimmed
    candidates: list[tuple[str, int, int]] = []
    for section in ("experience", "projects", "education", "certifications", "publications", "languages"):
        items = sections.get(section)
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            metadata = _render_item_provenance_for(by_key, section, item)
            if metadata is None or bool(metadata.get("protected", True)):
                continue
            candidates.append((section, index, len(list(item.get("bullets") or []))))
    for section, index, bullet_count in sorted(candidates, key=lambda value: (-value[2], value[0], -value[1])):
        items = sections.get(section)
        if not isinstance(items, list) or index >= len(items):
            continue
        item = items[index]
        if bullet_count > 1:
            item["bullets"] = list(item.get("bullets") or [])[:-1]
            return trimmed
        del items[index]
        return trimmed
    return trimmed


def _execute_cv_generation_runtime(
    jd: dict[str, Any],
    evidence: list[dict[str, Any]],
    gap: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    fit_classification: str,
    evidence_selection_summary: dict[str, Any] | None = None,
    repair_missing_sections: list[str] | None = None,
    content_plan: dict[str, Any] | None = None,
    target_sections: list[str] | None = None,
    authorized_profile: dict[str, Any] | None = None,
    max_output_tokens: int | None = None,
    ranking_cv_handoff: dict[str, Any] | None = None,
    adapter: LlmAdapter | None = None,
    validator: Any | None = None,
    provider_output_capture: Callable[[dict[str, Any]], None] | None = None,
) -> LlmRuntimeResult:
    generation_profile = authorized_profile if authorized_profile is not None else profile
    generation_gap = (
        _project_authorized_gap(gap, evidence)
        if authorized_profile is not None
        else gap
    )
    provider_profile = {
        key: value
        for key, value in generation_profile.items()
        if key not in {"candidate_profile_id", "revision"}
    }
    composition_mode = _is_mycvs_v1_composition_plan(content_plan, config)
    template_path = _resolve_template_path(config)
    template_str = Path(template_path).read_text(encoding="utf-8")
    prompt = build_structured_generation_prompt(
        jd=jd,
        evidence=evidence,
        gap=generation_gap,
        template=template_str,
        profile=provider_profile,
        config=config,
        evidence_selection_summary=evidence_selection_summary,
        repair_missing_sections=repair_missing_sections,
        content_plan=content_plan,
        target_sections=target_sections,
    )
    request = LlmTaskRequest(
        routing_part="cv_generation_structured_write",
        prompt=prompt,
        response_mode="json_schema",
        instructions=(
            "Generate one FitCV structured CV document. Follow the prompt exactly and "
            "return only JSON matching the schema."
        ),
        schema_name="fitcv_structured_cv_document",
        schema=build_live_structured_cv_response_schema(config=config, writer_only=composition_mode),
        schema_strict=False,
        max_output_tokens=max_output_tokens,
    )

    def _parser(response: LlmAdapterResponse) -> dict[str, Any]:
        response_payload = _extract_json_payload(response.raw_text)
        return {
            "provider_output": response_payload,
            "structured_cv": response_payload,
        }

    def _structural_validator(value: dict[str, Any]) -> LlmValidationResult:
        provider_output = value.get("provider_output")
        if not isinstance(provider_output, dict):
            return LlmValidationResult(valid=False, errors=["provider_output missing"], details={})
        if not isinstance(provider_output.get("sections"), dict):
            return LlmValidationResult(valid=False, errors=["provider sections missing"], details={})
        return LlmValidationResult(valid=True, errors=[], details={})

    result = execute_llm_task(
        request,
        parser=_parser,
        validator=validator or _structural_validator,
        adapter=adapter,
        resolved_route=resolve_llm_routing(
            "cv_generation_structured_write", runtime_config=config
        ),
        retry_policy=dict((config.get("runtime_inputs") or {}).get("system_settings_snapshot") or {}),
    )
    if getattr(result, "status", None) == "succeeded" and provider_output_capture is not None:
        value = result.parsed_value if isinstance(result.parsed_value, dict) else {}
        output = value.get("provider_output")
        if isinstance(output, dict):
            provider_output_capture(deepcopy(output))
    return result


def _runtime_value_or_raise(result: LlmRuntimeResult) -> dict[str, Any]:
    if result.status == "succeeded" and isinstance(result.parsed_value, dict):
        value = dict(result.parsed_value)
        value["llm_runtime_evidence"] = project_llm_runtime_evidence(result)
        return value
    message = result.failure.message if result.failure else "LLM runtime failed."
    error = RuntimeError(message)
    setattr(error, "llm_runtime_evidence", project_llm_runtime_evidence(result))
    raise error


def replay_cv_composition(
    *,
    jd: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    content_plan: dict[str, Any] | None,
    provider_output: dict[str, Any] | None,
    fit_classification: str = "unclassified",
    evidence: list[dict[str, Any]] | None = None,
    ranking_cv_handoff: dict[str, Any] | None = None,
    lineage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Replay deterministic composition/rendering without contacting a provider."""
    required = (content_plan, provider_output, lineage)
    if not all(isinstance(value, dict) for value in required):
        return {
            "status": "replay_unavailable",
            "code": "replay_inputs_missing",
            "provider_calls": 0,
        }
    if str(content_plan.get("schema_version") or "") != CV_CONTENT_PLAN_VERSION:
        return {
            "status": "replay_unavailable",
            "code": "content_plan_schema_incompatible",
            "provider_calls": 0,
        }
    if not str(content_plan.get("plan_fingerprint") or "").strip():
        return {
            "status": "replay_unavailable",
            "code": "content_plan_fingerprint_missing",
            "provider_calls": 0,
        }
    effective_lineage = ranking_cv_handoff if isinstance(ranking_cv_handoff, dict) else lineage
    try:
        structured_cv = _normalize_structured_cv(
            provider_output,
            jd=jd,
            evidence=list(evidence or []),
            profile=profile,
            config=config,
            fit_classification=fit_classification,
            ranking_cv_handoff=effective_lineage,
            content_plan=content_plan,
        )
        markdown = render_cv_markdown(structured_cv, config)
    except Exception as exc:
        return {
            "status": "replay_unavailable",
            "code": "local_composition_failed",
            "provider_calls": 0,
            "error_type": type(exc).__name__,
        }
    return {
        "status": "replayed",
        "provider_calls": 0,
        "lineage": deepcopy(effective_lineage),
        "structured_cv": structured_cv,
        "markdown": markdown,
    }


def _compose_runtime_value(
    result: LlmRuntimeResult,
    *,
    jd: dict[str, Any],
    evidence: list[dict[str, Any]],
    gap: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    fit_classification: str,
    ranking_cv_handoff: dict[str, Any] | None,
    content_plan: dict[str, Any] | None,
) -> dict[str, Any]:
    value = _runtime_value_or_raise(result)
    provider_output = value.get("provider_output") or value.get("structured_cv")
    if not isinstance(provider_output, dict):
        raise ValueError("provider_output missing after successful runtime")
    try:
        structured_cv = _normalize_structured_cv(
            provider_output,
            jd=jd,
            evidence=evidence,
            profile=profile,
            config=config,
            fit_classification=fit_classification,
            ranking_cv_handoff=ranking_cv_handoff,
            content_plan=content_plan,
        )
        markdown = render_cv_markdown(structured_cv, config)
    except Exception as exc:
        setattr(exc, "provider_output", deepcopy(provider_output))
        setattr(exc, "llm_runtime_evidence", value.get("llm_runtime_evidence") or [])
        raise
    value["provider_output"] = deepcopy(provider_output)
    value["structured_cv"] = structured_cv
    value["markdown"] = markdown
    return value


def generate_structured_cv(
    jd: dict[str, Any],
    evidence: list[dict[str, Any]],
    gap: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    fit_classification: str,
    evidence_selection_summary: dict[str, Any] | None = None,
    repair_missing_sections: list[str] | None = None,
    content_plan: dict[str, Any] | None = None,
    target_sections: list[str] | None = None,
    authorized_profile: dict[str, Any] | None = None,
    max_output_tokens: int | None = None,
    ranking_cv_handoff: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call the LLM to generate a structured CV document."""
    value = _compose_runtime_value(
        _execute_cv_generation_runtime(
            jd,
            evidence,
            gap,
            profile,
            config,
            fit_classification=fit_classification,
            evidence_selection_summary=evidence_selection_summary,
            repair_missing_sections=repair_missing_sections,
            content_plan=content_plan,
            target_sections=target_sections,
            authorized_profile=authorized_profile,
            max_output_tokens=max_output_tokens,
            ranking_cv_handoff=ranking_cv_handoff,
        ),
        jd=jd,
        evidence=evidence,
        gap=gap,
        profile=profile,
        config=config,
        fit_classification=fit_classification,
        ranking_cv_handoff=ranking_cv_handoff,
        content_plan=content_plan,
    )
    return dict(value["structured_cv"])


def generate_cv(
    jd: dict[str, Any],
    evidence: list[dict[str, Any]],
    gap: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    *,
    fit_classification: str = "unclassified",
    evidence_selection_summary: dict[str, Any] | None = None,
    repair_missing_sections: list[str] | None = None,
    content_plan: dict[str, Any] | None = None,
    target_sections: list[str] | None = None,
    authorized_profile: dict[str, Any] | None = None,
    max_output_tokens: int | None = None,
    ranking_cv_handoff: dict[str, Any] | None = None,
    provider_output_capture: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Generate structured CV content and render markdown from it."""
    return _compose_runtime_value(
        _execute_cv_generation_runtime(
            jd,
            evidence,
            gap,
            profile,
            config,
            fit_classification=fit_classification,
            evidence_selection_summary=evidence_selection_summary,
            repair_missing_sections=repair_missing_sections,
            content_plan=content_plan,
            target_sections=target_sections,
            authorized_profile=authorized_profile,
            max_output_tokens=max_output_tokens,
            ranking_cv_handoff=ranking_cv_handoff,
            provider_output_capture=provider_output_capture,
        ),
        jd=jd,
        evidence=evidence,
        gap=gap,
        profile=profile,
        config=config,
        fit_classification=fit_classification,
        ranking_cv_handoff=ranking_cv_handoff,
        content_plan=content_plan,
    )
