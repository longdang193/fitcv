from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from fitcv.cv_workflow.graph import MAX_EDITORIAL_REVISIONS, build_cv_workflow
from fitcv.prompts.renderer import render_prompt


class CvWorkflowTechnicalError(RuntimeError):
    pass


class ValidationVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: str
    corrections: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _prompt_values(state: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    from fitcv.config import get_required_cv_section_names

    return {
        "title": state.get("job_title", ""),
        "description": state.get("job_description", ""),
        "job_title": state.get("job_title", ""),
        "job_description": state.get("job_description", ""),
        "job_review": state.get("job_review", ""),
        "profile": state.get("candidate_profile", {}),
        "candidate_profile": state.get("candidate_profile", {}),
        "cv_markdown": state.get("cv_markdown", ""),
        "current_draft": state.get("cv_markdown", ""),
        "check_errors": state.get("check_errors", []),
        "corrections": state.get("corrections", []),
        "revision_count": state.get("revision_count", 0),
        "required_sections": get_required_cv_section_names(config),
    }


def _invoke_agent(
    prompt_id: str,
    state: dict[str, Any],
    config: dict[str, Any],
    *,
    structured: bool,
    adapter: Any = None,
) -> dict[str, Any]:
    from fitcv.llm_runtime import (
        LlmAdapterResponse,
        LlmTaskRequest,
        LlmValidationResult,
        execute_llm_task,
    )
    from fitcv.runtime_routing import resolve_llm_routing

    rendered = render_prompt(prompt_id, _prompt_values(state, config))
    request = LlmTaskRequest(
        routing_part="cv_generation_structured_write",
        prompt=rendered.text,
        response_mode="json_object" if structured else "text",
        instructions=(
            "Return only a JSON object with verdict, corrections, and warnings."
            if structured
            else "Return only the requested Markdown artifact."
        ),
        max_output_tokens=6000 if structured else 9000,
    )

    def parser(response: LlmAdapterResponse) -> dict[str, Any]:
        if structured:
            value = json.loads(response.raw_text)
            if not isinstance(value, dict):
                raise ValueError("agent response must be a JSON object")
            return value
        return {"text": response.raw_text}

    def validator(value: dict[str, Any]) -> LlmValidationResult:
        if structured:
            try:
                ValidationVerdict.model_validate(value)
            except ValidationError as exc:
                return LlmValidationResult(
                    valid=False,
                    errors=["invalid_verdict_contract"],
                    details={"error_count": len(exc.errors())},
                )
        elif not str(value.get("text") or "").strip():
            return LlmValidationResult(valid=False, errors=["empty_markdown"], details={})
        return LlmValidationResult(valid=True, errors=[], details={})

    result = execute_llm_task(
        request,
        parser=parser,
        validator=validator,
        adapter=adapter,
        resolved_route=resolve_llm_routing(
            "cv_generation_structured_write",
            model_fallback=str(config.get("cv_generation_model") or ""),
            runtime_config=config,
        ),
        retry_policy=dict((config.get("runtime_inputs") or {}).get("system_settings_snapshot") or {}),
    )
    if result.status != "succeeded":
        failure = result.failure
        code = str(getattr(failure, "code", "agent_failed") or "agent_failed")
        raise CvWorkflowTechnicalError(f"{prompt_id}:{code}")
    if not isinstance(result.parsed_value, dict):
        raise CvWorkflowTechnicalError(f"{prompt_id}:invalid_parsed_output")
    return result.parsed_value


def build_runtime_workflow(config: dict[str, Any], *, adapter: Any = None):
    def researcher(state: dict[str, Any]) -> dict[str, Any]:
        try:
            value = _invoke_agent(
                "cv_workflow.research.v1", state, config, structured=False, adapter=adapter
            )
            review = str(value.get("text") or "").strip()
            if not review:
                raise CvWorkflowTechnicalError("cv_workflow.research.v1:empty_output")
            return {"job_review": review, "warnings": list(state.get("warnings") or [])}
        except CvWorkflowTechnicalError:
            description = str(state.get("job_description") or "").strip()
            if not description:
                raise
            return {
                "job_review": "# Job Research\n\n## Original Job Description\n\n" + description,
                "warnings": [*list(state.get("warnings") or []), "optional_job_research_unavailable"],
            }

    def composer(state: dict[str, Any]) -> str:
        value = _invoke_agent(
            "cv_workflow.compose.v1", state, config, structured=False, adapter=adapter
        )
        return str(value.get("text") or "")

    def validator(state: dict[str, Any]) -> dict[str, Any]:
        return _invoke_agent(
            "cv_workflow.validate.v1", state, config, structured=True, adapter=adapter
        )

    return build_cv_workflow(researcher, composer, validator)


def _workflow_fingerprint(job_id: str, description: str, profile: dict[str, Any]) -> str:
    payload = {
        "job_id": job_id,
        "description": description,
        "profile": profile,
        "prompt_ids": ["cv_workflow.research.v1", "cv_workflow.compose.v1", "cv_workflow.validate.v1"],
        "revision_budget": MAX_EDITORIAL_REVISIONS,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def run_cv_workflow(
    *,
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    artifact_dir: str | Path,
    adapter: Any = None,
) -> dict[str, Any]:
    """Run isolated workflow, persisting Markdown and PDF outcome beside its manifest."""
    from fitcv.cv_generator import render_cv_native_acceptance

    destination = Path(artifact_dir)
    destination.mkdir(parents=True, exist_ok=True)
    description = str(
        job.get("job_description")
        or job.get("description")
        or job.get("description_cleaned")
        or job.get("raw_description")
        or ""
    ).strip()
    job_id = str(job.get("run_job_id") or job.get("job_id") or job.get("job_url") or "").strip()
    if not description:
        return {"outcome": "blocked", "reason": "job_description_unavailable"}
    fingerprint = _workflow_fingerprint(job_id, description, profile)
    manifest_path = destination / "workflow.json"
    markdown_path = destination / "cv.md"
    review_path = destination / "job_review.md"
    if manifest_path.exists() and markdown_path.exists() and review_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("input_fingerprint") == fingerprint:
                return {
                    **manifest,
                    "cv_markdown": markdown_path.read_text(encoding="utf-8"),
                    "job_review": review_path.read_text(encoding="utf-8"),
                    "reused": True,
                }
        except (OSError, ValueError, TypeError):
            pass
    state = {
        "job_id": job_id,
        "job_title": str(job.get("title") or job.get("job_title") or ""),
        "job_description": description,
        "candidate_profile": profile,
        "revision_budget": MAX_EDITORIAL_REVISIONS,
        "revision_count": 0,
        "warnings": [],
    }
    try:
        result = build_runtime_workflow(config, adapter=adapter).invoke(state)
    except (CvWorkflowTechnicalError, ValueError, TypeError) as exc:
        manifest = {
            "outcome": "technical_failure",
            "error": str(exc),
            "input_fingerprint": fingerprint,
        }
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest
    job_review = str(result.get("job_review") or "")
    markdown = str(result.get("cv_markdown") or "")
    review_path.write_text(job_review, encoding="utf-8", newline="\n")
    markdown_path.write_text(markdown, encoding="utf-8", newline="\n")
    pdf_status = "not_started"
    render_acceptance: dict[str, Any] = {}
    if result.get("outcome") == "accepted":
        render_acceptance = render_cv_native_acceptance(
            markdown, config, output_dir=destination, artifact_name="cv"
        )
        pdf_status = (
            "accepted"
            if render_acceptance.get("render_status") == "pass"
            and render_acceptance.get("page_fit_status") == "pass"
            else "failed"
        )
    manifest = {
        "outcome": str(result.get("outcome") or "review_required"),
        "input_fingerprint": fingerprint,
        "prompt_ids": ["cv_workflow.research.v1", "cv_workflow.compose.v1", "cv_workflow.validate.v1"],
        "revision_count": int(result.get("revision_count") or 0),
        "verdict": str(result.get("verdict") or ""),
        "check_errors": list(result.get("check_errors") or []),
        "warnings": list(result.get("warnings") or []),
        "cv_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "pdf_status": pdf_status,
        "render_acceptance": render_acceptance,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {**manifest, "cv_markdown": markdown, "job_review": job_review, "reused": False}
