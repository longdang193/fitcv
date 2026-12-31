from __future__ import annotations

import hashlib
import html
import json
import re
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from fitcv.cv_workflow.checks import check_markdown, check_template_markdown
from fitcv.cv_workflow.proof_packet import MAX_CV_PROMPT_BYTES, compact_cv_profile, compact_json, cv_prompt_proof_packet, index_profile_evidence_refs
from fitcv.cv_workflow.graph import (
    DEFAULT_MAX_ROUNDS,
    CvCompositionRejected,
    _strings,
    build_cv_workflow,
    cv_workflow_acceptance_passes,
)
from fitcv.cv_workflow.template import TEMPLATE_CONTRACT_VERSION, CvSourceCatalog, CvTemplateContent, render_cv_template
from fitcv.prompts.loader import load_prompt_template
from fitcv.prompts.registry import get_prompt_definition
from fitcv.prompts.renderer import render_prompt


_STRUCTURED_COMPOSE_PROMPT = "cv_workflow.compose.v3"
_STRUCTURED_VALIDATOR_PROMPT = "cv_workflow.validate.v2"
_CV_SOURCE_SELECTION_SCHEMA = json.dumps(CvTemplateContent.model_json_schema(), ensure_ascii=False)
_FIXED_PROFILE_KEYS = frozenset({
    "name", "contact", "email", "phone", "location", "linkedin", "github", "website", "portfolio", "languages",
})


def _uses_template_contract(config: dict[str, Any]) -> bool:
    from fitcv.config import get_cv_renderer_strategy

    return get_cv_renderer_strategy(config) == "mycvs_v1"


def _workflow_prompt_ids(config: dict[str, Any]) -> list[str]:
    return [
        "cv_workflow.research.v1",
        _STRUCTURED_COMPOSE_PROMPT if _uses_template_contract(config) else "cv_workflow.compose.v1",
        _STRUCTURED_VALIDATOR_PROMPT if _uses_template_contract(config) else "cv_workflow.validate.v1",
    ]


class CvWorkflowTechnicalError(RuntimeError):
    pass


class CvProofPacketTooLarge(CvWorkflowTechnicalError):
    def __init__(self, prompt_id: str, prompt_bytes: int, limit_bytes: int):
        super().__init__(f"{prompt_id}:proof_packet_too_large")
        self.facts = {
            "prompt_id": prompt_id,
            "prompt_bytes": prompt_bytes,
            "limit_bytes": limit_bytes,
        }


def _has_usable_cv_content(markdown: str) -> bool:
    return bool(re.sub(r"<!--.*?(?:-->|$)", "", markdown, flags=re.DOTALL).strip())


def read_optional_pdf_artifact(path_value: str | Path | None) -> bytes | None:
    if not path_value:
        return None
    try:
        return Path(path_value).read_bytes()
    except (OSError, TypeError, ValueError):
        return None


def _max_rounds(config: dict[str, Any]) -> int:
    value = ((config.get("cv") or {}).get("workflow") or {}).get("max_rounds", DEFAULT_MAX_ROUNDS)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("cv.workflow.max_rounds must be a positive integer")
    return value


class ValidationVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore")

    verdict: Literal["PASS", "REVISE", "REVIEW_REQUIRED"]
    corrections: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    application_requirements: list[str] = Field(default_factory=list)

    @field_validator("verdict", mode="before")
    @classmethod
    def normalize_verdict(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("corrections", "warnings", "application_requirements", mode="before")
    @classmethod
    def normalize_feedback_list(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, (list, tuple, str)):
            raise ValueError("feedback field must be a list or string")
        return _strings(value)

    @model_validator(mode="after")
    def require_revision_corrections(self) -> "ValidationVerdict":
        if self.verdict == "REVISE" and not self.corrections:
            raise ValueError("REVISE requires at least one correction")
        return self


def _cv_prompt_resource_files(config: dict[str, Any]) -> dict[str, str]:
    return {
        "cv_checklist": "mycvs_v1_checklist.md",
        "cv_template": "mycvs_v2_reference.md" if _uses_template_contract(config) else "mycvs_v1_reference.md",
    }


def _shared_cv_prompt_resources(config: dict[str, Any] | None = None) -> dict[str, str]:
    template_dir = Path(__file__).resolve().parents[1] / "prompts" / "templates"
    return {
        name: load_prompt_template(template_dir / filename)
        for name, filename in _cv_prompt_resource_files(config or {}).items()
    }


def _prompt_values(
    state: dict[str, Any], config: dict[str, Any], prompt_resources: dict[str, str] | None = None
) -> dict[str, Any]:
    from fitcv.validator import resolve_effective_cv_section_names

    state_sections = state.get("required_sections")
    candidate_profile = (
        state.get("candidate_profile")
        if isinstance(state.get("candidate_profile"), dict)
        else None
    )
    required_sections = (
        state_sections if isinstance(state_sections, list)
        else resolve_effective_cv_section_names(config, candidate_profile)
    )
    evidence, selection_summary, requirement_context = cv_prompt_proof_packet(
        state.get("selected_evidence", []), state.get("evidence_selection_summary", {}),
        state.get("requirement_context", {}),
    )
    current_corrections = set(_strings(state.get("corrections")))
    values = {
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
        "prior_revision_guardrails": [
            item for item in _strings(state.get("revision_guardrails"))
            if item not in current_corrections
        ],
        "revision_count": state.get("revision_count", 0),
        "required_sections": required_sections,
        "selected_evidence": compact_json(evidence),
        "evidence_selection_summary": compact_json(selection_summary),
        "requirement_context": compact_json(requirement_context),
        "job_source_url": state.get("job_source_url", ""),
        "job_source_label": state.get("job_source_label", ""),
    }
    values.update(prompt_resources or _shared_cv_prompt_resources(config))
    return values


def _invoke_agent(
    prompt_id: str,
    state: dict[str, Any],
    config: dict[str, Any],
    *,
    structured: bool,
    prompt_resources: dict[str, str] | None = None,
    adapter: Any = None,
    checkpointer: Any = None,
    transport_pool: Any = None,
    cancellation_callback: Callable[[], None] | None = None,
    source_catalog: CvSourceCatalog | None = None,
    runtime_observations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from fitcv.llm_runtime import (
        LlmAdapterResponse,
        LlmTaskRequest,
        LlmValidationResult,
        execute_llm_task,
        project_llm_runtime_evidence,
    )
    from fitcv.runtime_routing import resolve_llm_routing

    if cancellation_callback is not None:
        cancellation_callback()
    template_composer = prompt_id == _STRUCTURED_COMPOSE_PROMPT
    # The researcher only consumes the JD and source label. Do not pack the
    # large candidate profile and proof just to render a JD-only prompt.
    if prompt_id == "cv_workflow.research.v1":
        values = {
            "title": state.get("job_title", ""),
            "description": state.get("job_description", ""),
            "job_source_url": state.get("job_source_url", ""),
            "job_source_label": state.get("job_source_label", ""),
        }
    else:
        values = _prompt_values(state, config, prompt_resources)
    contract = CvTemplateContent if template_composer else ValidationVerdict if structured else None
    if template_composer:
        values["cv_content_schema"] = _CV_SOURCE_SELECTION_SCHEMA
        profile = {key: value for key, value in values["candidate_profile"].items() if key not in _FIXED_PROFILE_KEYS}
        source_catalog = source_catalog if source_catalog is not None else CvSourceCatalog(profile, config)
        values["candidate_profile"] = compact_json(index_profile_evidence_refs(compact_cv_profile(source_catalog.prompt_profile(profile))))
        values["section_policy"] = json.dumps(source_catalog.section_policy())
        # Keep the draft body even when Summary is disabled; never echo contact
        # details or either form of the independently rendered languages block.
        draft = str(values["current_draft"])
        first_section = re.search(r"(?m)^## ", draft)
        body = draft[first_section.start():] if first_section else ""
        body = re.sub(r"(?ms)^## Languages\n.*\Z", "", body)
        values["current_draft"] = re.sub(r"(?m)^\*\*Languages:\*\* .*$", "", body).strip()
        instructions = "Return only one JSON object conforming to the Response JSON schema."
    elif structured:
        if prompt_id == _STRUCTURED_VALIDATOR_PROMPT:
            profile = values["candidate_profile"]
            source_catalog = source_catalog if source_catalog is not None else CvSourceCatalog(profile, config)
            values["candidate_profile"] = compact_json(index_profile_evidence_refs(compact_cv_profile(profile)))
            values["section_policy"] = json.dumps({
                **source_catalog.section_policy(),
                "rendered_language_labels": source_catalog.rendered_language_labels(profile),
            }, ensure_ascii=False)
        instructions = "Return only a JSON object with verdict, corrections, warnings, and application_requirements."
    else:
        instructions = "Return only the requested Markdown artifact."
    rendered = render_prompt(prompt_id, values)
    prompt_bytes = len(rendered.text.encode("utf-8"))
    if prompt_bytes > MAX_CV_PROMPT_BYTES:
        raise CvProofPacketTooLarge(prompt_id, prompt_bytes, MAX_CV_PROMPT_BYTES)
    request = LlmTaskRequest(
        routing_part="cv_generation_structured_write",
        prompt=rendered.text,
        response_mode="json_object" if contract is not None else "text",
        instructions=instructions,
        max_output_tokens=6000 if contract is ValidationVerdict else 9000,
    )

    def parser(response: LlmAdapterResponse) -> dict[str, Any]:
        if contract is not None:
            value = json.loads(response.raw_text)
            if not isinstance(value, dict):
                raise ValueError("agent response must be a JSON object")
            return value
        return {"text": response.raw_text}

    def validator(value: dict[str, Any]) -> LlmValidationResult:
        if contract is not None:
            try:
                parsed = contract.model_validate(value)
            except ValidationError as exc:
                return LlmValidationResult(
                    valid=False,
                    errors=["invalid_cv_template_content" if template_composer else "invalid_verdict_contract"],
                    details={"error_count": len(exc.errors())},
                    retryable=not template_composer,
                )
            if isinstance(parsed, CvTemplateContent) and source_catalog is not None:
                errors = source_catalog.selection_errors(parsed)
                if "summary" not in source_catalog.disabled and not any(
                    char.isalpha() for char in (parsed.summary or "")
                ):
                    errors.append("missing_cv_summary")
                if errors:
                    # Content errors need a revised prompt, not a transport retry.
                    return LlmValidationResult(valid=False, errors=errors, details={}, retryable=False)
        elif not str(value.get("text") or "").strip():
            return LlmValidationResult(valid=False, errors=["empty_markdown"], details={})
        return LlmValidationResult(valid=True, errors=[], details={})

    execute_kwargs: dict[str, Any] = {
        "parser": parser,
        "validator": validator,
        "adapter": adapter,
        "resolved_route": resolve_llm_routing(
            "cv_generation_structured_write",
            model_fallback=str(config.get("cv_generation_model") or ""),
            runtime_config=config,
        ),
        "retry_policy": dict((config.get("runtime_inputs") or {}).get("system_settings_snapshot") or {}),
        "transport_pool": transport_pool,
    }
    if cancellation_callback is not None:
        execute_kwargs["cancellation_callback"] = cancellation_callback
    result = execute_llm_task(request, **execute_kwargs)
    if runtime_observations is not None:
        runtime_observations.append({
            "contract_version": "llm_runtime_observation_v1",
            "scope_key": str(state.get("job_id") or ""),
            "invocation_index": len(runtime_observations) + 1,
            "prompt_id": prompt_id,
            "revision_count": state.get("revision_count", 0),
            "evidence": project_llm_runtime_evidence(result),
        })
    if cancellation_callback is not None:
        cancellation_callback()
    if result.status != "succeeded":
        failure = result.failure
        code = str(getattr(failure, "code", "agent_failed") or "agent_failed")
        if template_composer and code == "parse_error":
            # The transport retry budget has been exhausted, but malformed JSON
            # is a correctable composition failure. Spend only a remaining
            # workflow round with explicit feedback; never validate raw output.
            raise CvCompositionRejected(f"{prompt_id}:{code}", ["invalid_cv_template_json"])
        if template_composer and result.validation is not None:
            # Expose only stage-owned codes, never a model-supplied reference or source text.
            errors = list(result.validation.errors)
            if any(error.startswith("unknown_cv_source_ref:") for error in errors):
                code = "unknown_cv_source_ref"
            elif "missing_cv_summary" in errors:
                code = "missing_cv_summary"
            elif "invalid_cv_template_content" in errors:
                code = "invalid_cv_template_content"
            if code in {"unknown_cv_source_ref", "missing_cv_summary", "invalid_cv_template_content"}:
                raise CvCompositionRejected(f"{prompt_id}:{code}", errors)
        raise CvWorkflowTechnicalError(f"{prompt_id}:{code}")
    if not isinstance(result.parsed_value, dict):
        raise CvWorkflowTechnicalError(f"{prompt_id}:invalid_parsed_output")
    if contract is not None:
        return contract.model_validate(result.parsed_value).model_dump()
    return result.parsed_value


def _read_checkpoint_metadata(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_stage_checkpoint(destination: Path, fingerprint: str) -> dict[str, Any]:
    checkpoint = _read_checkpoint_metadata(destination / "workflow_stages.json")
    if checkpoint.get("input_fingerprint") != fingerprint:
        return {}

    outputs: dict[str, Any] = {}
    for stage, filename in (("researcher", "job_review.md"), ("composer", "cv.md")):
        record = checkpoint.get(stage)
        if not isinstance(record, dict):
            break
        try:
            content = (destination / filename).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            break
        if stage == "composer":
            if "\n\n<!--\nFITCV VALIDATION REPORT\n" in content:
                content = content.rsplit("\n\n<!--\nFITCV VALIDATION REPORT\n", 1)[0].rstrip()
            elif content.endswith("\n"):
                # The structured myCVs final artifact adds one newline to the draft.
                content = content.removesuffix("\n")
            rounds = record.get("revision_count")
            if type(rounds) is not int or rounds < 1:
                break
        if not content.strip() or hashlib.sha256(content.encode("utf-8")).hexdigest() != record.get("sha256"):
            break
        outputs[stage] = {**record, "content": content}
    outputs["validator"] = checkpoint.get("validator") or {}
    outputs["_attempt_id"] = str(checkpoint.get("attempt_id") or "")
    return outputs


def _matching_validator_result(
    checkpoint: Any, markdown: str, revision_count: int,
) -> dict[str, Any] | None:
    if (
        not isinstance(checkpoint, dict)
        or checkpoint.get("draft_sha256") != hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        or type(checkpoint.get("revision_count")) is not int
        or checkpoint["revision_count"] != revision_count
    ):
        return None
    try:
        return ValidationVerdict.model_validate(checkpoint.get("result")).model_dump()
    except ValidationError:
        return None


def _persist_stage_checkpoint(
    destination: Path, fingerprint: str, stage: str, content: str, metadata: dict[str, Any],
    attempt_id: str,
) -> None:
    filename = "job_review.md" if stage == "researcher" else "cv.md"
    path = destination / filename
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    temporary.replace(path)
    checkpoint_path = destination / "workflow_stages.json"
    checkpoint = _read_checkpoint_metadata(checkpoint_path)
    if checkpoint.get("input_fingerprint") != fingerprint:
        checkpoint = {"input_fingerprint": fingerprint}
    checkpoint[stage] = {
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        **metadata,
    }
    checkpoint["attempt_id"] = attempt_id
    _write_json_atomic(checkpoint_path, checkpoint)


def _persist_validator_checkpoint(
    destination: Path, fingerprint: str, markdown: str, revision_count: int, result: dict[str, Any]
) -> None:
    checkpoint_path = destination / "workflow_stages.json"
    checkpoint = _read_checkpoint_metadata(checkpoint_path)
    if checkpoint.get("input_fingerprint") != fingerprint:
        return
    checkpoint["validator"] = {
        "draft_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "revision_count": revision_count,
        "result": result,
    }
    _write_json_atomic(checkpoint_path, checkpoint)

def _persist_round_draft(
    destination: Path, fingerprint: str, attempt_id: str, round_number: int, content: str
) -> Path:
    from fitcv_cp.run_artifact_contracts import record_cv_workflow_draft

    return record_cv_workflow_draft(
        destination / "drafts" / fingerprint / attempt_id,
        fingerprint,
        attempt_id,
        round_number,
        content,
    )

def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _append_validator_feedback(markdown: str, result: dict[str, Any]) -> str:
    outcome = str(result.get("outcome") or "").strip().lower()
    verdict = str(result.get("verdict") or "").strip().upper()
    revision_count = result.get("revision_count")
    revision_budget = result.get("revision_budget")
    termination_reason = str(result.get("termination_reason") or "").strip()
    if not termination_reason:
        if outcome == "accepted":
            termination_reason = "validator_pass"
        elif outcome == "not_validated":
            termination_reason = "validator_technical_failure"
        elif verdict == "REVIEW_REQUIRED":
            termination_reason = "validator_review_required"
        elif (
            outcome == "review_required"
            and isinstance(revision_count, int)
            and not isinstance(revision_count, bool)
            and isinstance(revision_budget, int)
            and not isinstance(revision_budget, bool)
            and revision_count >= revision_budget
        ):
            termination_reason = "budget_exhausted"
    if not any((outcome, verdict, termination_reason, result.get("corrections"), result.get("warnings"), result.get("check_errors"))):
        return markdown

    def safe_line(value: Any) -> str:
        return html.escape(" ".join(str(value).splitlines()), quote=False).replace("--", "&#45;&#45;")

    lines = ["FITCV VALIDATION REPORT"]
    if outcome:
        lines.append(f"Status: {safe_line(outcome.replace('_', ' ').upper())}")
    if verdict:
        lines.append(f"Validator verdict: {safe_line(verdict)}")
    if isinstance(revision_count, int) and not isinstance(revision_count, bool):
        rounds = f"{revision_count}/{revision_budget}" if isinstance(revision_budget, int) and not isinstance(revision_budget, bool) else str(revision_count)
        lines.append(f"Generation rounds: {safe_line(rounds)}")
    if termination_reason:
        lines.append(f"Termination reason: {safe_line(termination_reason.replace('_', ' '))}")
    for label, key in (("Unresolved issues", "check_errors"), ("Suggested corrections", "corrections"), ("Warnings", "warnings")):
        items = result.get(key)
        if isinstance(items, str):
            items = [items]
        if isinstance(items, (list, tuple)):
            safe_items = [safe_line(item) for item in items if str(item).strip()]
            if safe_items:
                lines.extend((f"{label}:", *(f"- {item}" for item in safe_items)))
    return f"{markdown.rstrip()}\n\n<!--\n" + "\n".join(lines) + "\n-->\n"


def compact_overlong_summary(markdown: str) -> str:
    """Apply a few meaning-preserving grammatical contractions, or do nothing.

    This is not a truncator or a substitute for the independent Validator. All
    other sections remain byte-identical; if these lexical contractions do not
    meet the hard word budget, keep the exact original for normal revision.
    Only the canonical renderer's single plain-text summary is eligible.
    """
    match = re.search(r"(?m)^## Summary\n\n([^\n]+)(?=\n\n(?:## |\Z)|\Z)", markdown)
    if match is None or markdown.count("\n## Summary\n") != 1:
        return markdown
    original = match[1]
    if len(original.split()) <= 50 or any(char in original for char in ('"', "\u201c", "\u201d", "\u201e", "`", "\\")):
        return markdown
    condensed = re.sub(
        r"^((?:M\.\s*Sc\.|B\.\s*Sc\.) student in [^,;.!?]+?) with experience in\b",
        r"\1, experienced in", original,
    )
    condensed = re.sub(
        r"(\bwith (?:\d+|one|two|three|four|five|six|seven|eight|nine|ten) years) of "
        r"((?:[A-Za-z-]+ ){0,6}experience)\b",
        r"\1' \2", condensed,
    )
    # The aspiration remains explicit; the preceding clause already names the
    # strengths to which this conventional anaphoric phrase refers.
    condensed = condensed.replace("; seeks to contribute these strengths to ", "; seeks to contribute to ")
    condensed = re.sub(r"\bin order to\b", "to", condensed)
    # A trailing transfer statement can be compacted without deleting a
    # factual claim. Require the previous sentence to explicitly describe
    # analysis and the destination to be a simple title, not a clause.
    tail = re.search(r", bringing relevant analytical experience to "
                     r"([A-Z][A-Za-z-]*(?: [A-Z][A-Za-z-]*){0,7})\.$", condensed)
    if tail and re.search(r"\b(?:analysis|analytical)\b", condensed[:tail.start()]):
        condensed = condensed[:tail.start()] + "; transferable to " + tail[1] + "."
    if len(condensed.split()) > 50 or condensed == original:
        return markdown
    return markdown[:match.start(1)] + condensed + markdown[match.end(1):]


def build_runtime_workflow(
    config: dict[str, Any], *, adapter: Any = None, artifact_dir: Path | None = None,
    input_fingerprint: str = "", attempt_id: str = "", checkpointer: Any = None,
    transport_pool: Any = None,
    cancellation_callback: Callable[[], None] | None = None,
    validator_checkpoint: dict[str, Any] | None = None,
    source_catalog: CvSourceCatalog | None = None,
    runtime_observations: list[dict[str, Any]] | None = None,
):
    from fitcv.llm_runtime import get_llm_transport_pool

    transport_pool = transport_pool or get_llm_transport_pool()
    prompt_resources = _shared_cv_prompt_resources(config)
    use_template = _uses_template_contract(config)
    invoke_cancel_kwargs = (
        {"cancellation_callback": cancellation_callback}
        if cancellation_callback is not None
        else {}
    )

    observation_kwargs = {"runtime_observations": runtime_observations} if runtime_observations is not None else {}

    def researcher(state: dict[str, Any]) -> dict[str, Any]:
        if cancellation_callback is not None:
            cancellation_callback()
        try:
            value = _invoke_agent(
                "cv_workflow.research.v1", state, config, structured=False,
                prompt_resources=prompt_resources,
                adapter=adapter,
                transport_pool=transport_pool,
                **invoke_cancel_kwargs,
                **observation_kwargs,
            )
            if cancellation_callback is not None:
                cancellation_callback()
            review = str(value.get("text") or "").strip()
            if not review:
                raise CvWorkflowTechnicalError("cv_workflow.research.v1:empty_output")
            warnings = list(state.get("warnings") or [])
            if artifact_dir is not None:
                _persist_stage_checkpoint(artifact_dir, input_fingerprint, "researcher", review, {"warnings": warnings}, attempt_id)
            return {"job_review": review, "warnings": warnings}
        except CvWorkflowTechnicalError:
            if cancellation_callback is not None:
                cancellation_callback()
            description = str(state.get("job_description") or "").strip()
            if not description:
                raise
            review = "# Job Research\n\n## Original Job Description\n\n" + description
            warnings = [*list(state.get("warnings") or []), "optional_job_research_unavailable"]
            if artifact_dir is not None:
                _persist_stage_checkpoint(artifact_dir, input_fingerprint, "researcher", review, {"warnings": warnings}, attempt_id)
            return {"job_review": review, "warnings": warnings}

    def composer(state: dict[str, Any]) -> str:
        if cancellation_callback is not None:
            cancellation_callback()
        profile = state.get("candidate_profile") or {}
        catalog = (source_catalog if source_catalog is not None else CvSourceCatalog(profile, config)) if use_template else None
        value = _invoke_agent(
            _STRUCTURED_COMPOSE_PROMPT if use_template else "cv_workflow.compose.v1",
            state, config, structured=use_template,
            prompt_resources=prompt_resources,
            source_catalog=catalog,
            adapter=adapter,
            transport_pool=transport_pool,
            **invoke_cancel_kwargs,
            **observation_kwargs,
        )
        if cancellation_callback is not None:
            cancellation_callback()
        if use_template:
            try:
                markdown = render_cv_template(
                    CvTemplateContent.model_validate(value), profile, catalog=catalog,
                ).strip()
                markdown = compact_overlong_summary(markdown)
            except ValueError as exc:
                # Validation errors include input excerpts by default; don't expose candidate data in the manifest.
                raise CvWorkflowTechnicalError(f"{_STRUCTURED_COMPOSE_PROMPT}:template_content_invalid") from exc
        else:
            markdown = str(value.get("text") or "").strip()
        if artifact_dir is not None and markdown:
            _persist_round_draft(
                artifact_dir, input_fingerprint, attempt_id,
                int(state.get("revision_count") or 0), markdown
            )
            _persist_stage_checkpoint(
                artifact_dir, input_fingerprint, "composer", markdown,
                {
                    "revision_count": int(state.get("revision_count") or 0),
                    "revision_guardrails": _strings(state.get("revision_guardrails")),
                },
                attempt_id,
            )
        return markdown

    def validator(state: dict[str, Any]) -> dict[str, Any]:
        if cancellation_callback is not None:
            cancellation_callback()
        if validator_checkpoint is not None:
            cached = _matching_validator_result(
                validator_checkpoint, str(state.get("cv_markdown") or ""), int(state.get("revision_count") or 0)
            )
            if cached is not None:
                return cached
        result = _invoke_agent(
            _STRUCTURED_VALIDATOR_PROMPT if use_template else "cv_workflow.validate.v1",
            state, config, structured=True,
            prompt_resources=prompt_resources,
            source_catalog=source_catalog,
            adapter=adapter,
            transport_pool=transport_pool,
            **invoke_cancel_kwargs,
            **observation_kwargs,
        )
        if cancellation_callback is not None:
            cancellation_callback()
        if not use_template and str(result.get("verdict") or "").strip().upper() == "PASS":
            result = {**result, "corrections": []}
        if artifact_dir is not None:
            _persist_validator_checkpoint(
                artifact_dir, input_fingerprint, str(state.get("cv_markdown") or ""),
                int(state.get("revision_count") or 0), result,
            )
        return result

    return build_cv_workflow(
        researcher, composer, validator, checkpointer=checkpointer,
        markdown_check=check_template_markdown if use_template else None,
        require_clean_markdown_for_validator=use_template,
        stop_on_unchanged_draft=use_template,
    )


def cv_workflow_contract_fingerprints(config: dict[str, Any]) -> dict[str, str]:
    """Version actual workflow prompts, template and validation for both reuse layers."""
    prompt_dir = Path(__file__).resolve().parents[1] / "prompts" / "templates"
    prompt_ids = _workflow_prompt_ids(config)
    prompt_hashes = {
        prompt_id: hashlib.sha256(get_prompt_definition(prompt_id).template_path.read_bytes()).hexdigest()
        for prompt_id in prompt_ids
    }
    if _uses_template_contract(config):
        prompt_hashes["template_contract"] = TEMPLATE_CONTRACT_VERSION
    prompt_hashes.update({
        name: hashlib.sha256((prompt_dir / filename).read_bytes()).hexdigest()
        for name, filename in _cv_prompt_resource_files(config).items()
    })
    prompt_hashes["verification_contract"] = "cv_workflow_verification_v5_revision_convergence"
    return prompt_hashes


def _workflow_fingerprint(
    job_id: str,
    description: str,
    profile: dict[str, Any],
    *,
    selected_evidence: list[dict[str, Any]],
    evidence_selection_summary: dict[str, Any],
    requirement_context: dict[str, Any],
    config: dict[str, Any],
    job_title: str,
    source_url: str,
    source_label: str,
) -> str:
    prompt_hashes = cv_workflow_contract_fingerprints(config)
    payload = {
        "job_id": job_id,
        "job_title": job_title,
        "source_url": source_url,
        "source_label": source_label,
        "description": description,
        "profile": profile,
        "selected_evidence": selected_evidence,
        "evidence_selection_summary": evidence_selection_summary,
        "requirement_context": requirement_context,
        "config": config,
        "prompt_ids": _workflow_prompt_ids(config),
        "prompt_hashes": prompt_hashes,
        "revision_budget": _max_rounds(config),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()

def run_cv_workflow(
    *,
    job: dict[str, Any],
    profile: dict[str, Any],
    config: dict[str, Any],
    selected_evidence: list[dict[str, Any]] | None = None,
    evidence_selection_summary: dict[str, Any] | None = None,
    requirement_context: dict[str, Any] | None = None,
    artifact_dir: str | Path,
    adapter: Any = None,
    checkpointer: Any = None,
    force_regenerate: bool = False,
    transport_pool: Any = None,
    cancellation_callback: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Run isolated workflow, persisting Markdown and PDF outcome beside its manifest."""
    from fitcv.cv_generator import render_cv_native_acceptance

    cancelled_exc: BaseException | None = None

    def _check_cancelled() -> None:
        nonlocal cancelled_exc
        if cancellation_callback is None:
            return
        try:
            cancellation_callback()
        except BaseException as exc:
            cancelled_exc = exc
            raise

    def _is_cancellation_error(exc: BaseException) -> bool:
        return (cancelled_exc is not None and exc is cancelled_exc) or (
            type(exc).__name__ == "PipelineCancelled"
        )

    _check_cancelled()
    destination = Path(artifact_dir).resolve()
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
    use_template = _uses_template_contract(config)
    from fitcv.validator import resolve_effective_cv_section_names

    source_catalog = CvSourceCatalog(profile, config) if use_template else None
    required_sections = resolve_effective_cv_section_names(config, profile)
    if source_catalog is not None:
        required_sections = source_catalog.applicable_headings(required_sections)
    template_metadata = {"template_contract": TEMPLATE_CONTRACT_VERSION} if use_template else {}
    fingerprint = _workflow_fingerprint(
        job_id, description, profile,
        selected_evidence=list(selected_evidence or []),
        evidence_selection_summary=dict(evidence_selection_summary or {}),
        requirement_context=dict(requirement_context or {}),
        config=config,
        job_title=str(job.get("title") or job.get("job_title") or ""),
        source_url=str(job.get("job_url") or job.get("url") or ""),
        source_label=str(job.get("source_label") or job.get("source") or "job description"),
    )
    manifest_path = destination / "workflow.json"
    markdown_path = destination / "cv.md"
    review_path = destination / "job_review.md"
    previous_manifest: dict[str, Any] = {}
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            previous_manifest = value
    except (OSError, ValueError, TypeError):
        pass

    def pdf_proof_valid(render: dict[str, Any], markdown: str, expected_sha256: str) -> bool:
        from fitcv_cp.run_artifact_contracts import verify_render_proof

        pdf_path_value = str(render.get("artifact_pdf_path") or "").strip()
        if not pdf_path_value:
            return False
        pdf_path = Path(pdf_path_value)
        if not pdf_path.is_absolute():
            pdf_path = destination / pdf_path
        try:
            resolved_path = pdf_path.resolve()
            resolved_path.relative_to(destination.resolve())
            pdf_bytes = resolved_path.read_bytes()
        except (OSError, ValueError):
            return False
        checksum = hashlib.sha256(pdf_bytes).hexdigest()
        return (
            pdf_bytes.startswith(b"%PDF-")
            and checksum == expected_sha256
            and verify_render_proof(
                render,
                content_checksum=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                artifact_bytes=pdf_bytes,
            ).verified
        )

    def render_markdown(markdown: str) -> tuple[str, dict[str, Any], str]:
        _check_cancelled()
        if use_template:
            errors = check_template_markdown(markdown, required_sections)
            if errors:
                return "failed", {"render_status": "failed", "error_code": "cv_template_contract_failed", "check_errors": errors}, ""
        try:
            render = render_cv_native_acceptance(
                markdown, config, output_dir=destination, artifact_name="cv", markdown_native=True
            )
        except (OSError, ValueError, TypeError) as exc:
            if _is_cancellation_error(exc):
                raise
            return "failed", {"render_status": "failed", "error_type": type(exc).__name__}, ""
        pdf_path_value = str(render.get("artifact_pdf_path") or "").strip()
        pdf_path = Path(pdf_path_value) if pdf_path_value else Path()
        if pdf_path_value and not pdf_path.is_absolute():
            pdf_path = destination / pdf_path
        try:
            pdf_bytes = pdf_path.read_bytes() if pdf_path_value else b""
        except OSError:
            pdf_bytes = b""
        pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest() if pdf_bytes else ""
        accepted = bool(pdf_sha256) and pdf_proof_valid(render, markdown, pdf_sha256)
        return ("accepted" if accepted else "failed"), render, pdf_sha256
    if not force_regenerate and manifest_path.exists() and markdown_path.exists() and review_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            markdown = markdown_path.read_text(encoding="utf-8")
            job_review = review_path.read_text(encoding="utf-8")
            integrity_ok = (
                _has_usable_cv_content(markdown)
                and bool(job_review.strip())
                and manifest.get("cv_sha256") == hashlib.sha256(markdown.encode("utf-8")).hexdigest()
                and (not use_template or manifest.get("outcome") != "accepted"
                     or manifest.get("validated_cv_sha256") == manifest.get("cv_sha256"))
                and manifest.get("job_review_sha256") == hashlib.sha256(job_review.encode("utf-8")).hexdigest()
            )
            retry_technical_validation = (
                manifest.get("outcome") == "not_validated"
                and manifest.get("termination_reason") == "validator_technical_failure"
                and manifest.get("pdf_status") != "pending"
                and bool(manifest.get("error"))
            )
            # A completed technical failure is retryable on the next explicit
            # workflow invocation, from the independently checksum-verified
            # composer checkpoint. A pending render still resumes rendering.
            if manifest.get("input_fingerprint") == fingerprint and integrity_ok and not retry_technical_validation:
                if manifest.get("outcome") in {"accepted", "review_required", "not_validated"}:
                    render = dict(manifest.get("render_acceptance") or {})
                    if manifest.get("pdf_status") == "accepted" and pdf_proof_valid(
                        render, markdown, str(manifest.get("pdf_sha256") or "")
                    ):
                        return {**manifest, "cv_markdown": markdown, "job_review": job_review, "reused": True}
                    manifest.update({"pdf_status": "pending", "pdf_sha256": "", "render_acceptance": {}})
                    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                    pdf_status, render, pdf_sha256 = render_markdown(markdown)
                    manifest.update({"pdf_status": pdf_status, "pdf_sha256": pdf_sha256, "render_acceptance": render})
                    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                    _check_cancelled()
                    return {**manifest, "cv_markdown": markdown, "job_review": job_review, "reused": True}
        except (OSError, ValueError, TypeError) as exc:
            if _is_cancellation_error(exc):
                raise
            pass
    cached_stages = _read_stage_checkpoint(destination, fingerprint)
    attempt_id = "" if force_regenerate else str(cached_stages.get("_attempt_id") or "")
    attempt_id = attempt_id or uuid4().hex
    if force_regenerate:
        cached_stages.pop("composer", None)
    state = {
        "job_id": job_id,
        "resume_from": "validator" if {"researcher", "composer"}.issubset(cached_stages) else "composer" if "researcher" in cached_stages else "researcher",
        "job_title": str(job.get("title") or job.get("job_title") or ""),
        "job_description": description,
        "candidate_profile": profile,
        "selected_evidence": list(selected_evidence or []),
        "evidence_selection_summary": dict(evidence_selection_summary or {}),
        "requirement_context": dict(requirement_context or {}),
        "job_source_url": str(job.get("job_url") or job.get("url") or ""),
        "job_source_label": str(job.get("source_label") or job.get("source") or "job description"),
        "revision_budget": _max_rounds(config),
        "revision_count": 0,
        "warnings": list((cached_stages.get("researcher") or {}).get("warnings") or []),
        "research_warnings": list((cached_stages.get("researcher") or {}).get("warnings") or []),
        "required_sections": required_sections,
    }
    if "researcher" in cached_stages:
        state["job_review"] = cached_stages["researcher"]["content"]
    if "composer" in cached_stages:
        state["cv_markdown"] = cached_stages["composer"]["content"]
        state["revision_count"] = int(cached_stages["composer"].get("revision_count") or 0)
        state["revision_guardrails"] = _strings(cached_stages["composer"].get("revision_guardrails"))
        _persist_round_draft(
            destination, fingerprint, attempt_id, state["revision_count"], state["cv_markdown"]
        )
    from fitcv.llm_runtime import get_llm_transport_pool

    transport_pool = transport_pool or get_llm_transport_pool()
    try:
        runtime_observations: list[dict[str, Any]] = []
        workflow_kwargs: dict[str, Any] = {
            "adapter": adapter,
            "runtime_observations": runtime_observations,
            "artifact_dir": destination,
            "input_fingerprint": fingerprint,
            "attempt_id": attempt_id,
            "checkpointer": checkpointer,
            "transport_pool": transport_pool,
        }
        if cancellation_callback is not None:
            workflow_kwargs["cancellation_callback"] = _check_cancelled
        if source_catalog is not None:
            workflow_kwargs["source_catalog"] = source_catalog
        if state["resume_from"] == "validator" and cached_stages.get("validator"):
            workflow_kwargs["validator_checkpoint"] = cached_stages["validator"]
        graph = build_runtime_workflow(config, **workflow_kwargs)
        result = graph.invoke(state, config={"configurable": {"thread_id": fingerprint}})
        if (
            result.get("composition_error")
            and previous_manifest.get("input_fingerprint") == fingerprint
            and previous_manifest.get("outcome") == "accepted"
        ):
            # Reuse the same checksum-verified preservation path as a failed
            # regeneration. Exhausted repair must not replace an accepted CV.
            raise CvWorkflowTechnicalError(str(result["composition_error"]))
    except (CvWorkflowTechnicalError, ValueError, TypeError) as exc:
        if _is_cancellation_error(exc):
            raise
        _check_cancelled()
        latest_stages = _read_stage_checkpoint(destination, fingerprint)
        markdown = ""
        if previous_manifest.get("input_fingerprint") == fingerprint:
            try:
                disk_markdown = markdown_path.read_text(encoding="utf-8")
                disk_checksum = hashlib.sha256(disk_markdown.encode("utf-8")).hexdigest()
                if (
                    _has_usable_cv_content(disk_markdown)
                    and previous_manifest.get("cv_sha256") == disk_checksum
                ):
                    markdown = disk_markdown
            except OSError:
                pass
        if not markdown.strip():
            composer_stage = latest_stages.get("composer")
            if isinstance(composer_stage, dict):
                markdown = str(composer_stage.get("content") or "")
        researcher_stage = latest_stages.get("researcher")
        job_review = str(researcher_stage.get("content") or "") if isinstance(researcher_stage, dict) else ""
        checksum = hashlib.sha256(markdown.encode("utf-8")).hexdigest() if _has_usable_cv_content(markdown) else ""
        if (
            checksum
            and previous_manifest.get("input_fingerprint") == fingerprint
            and checksum == previous_manifest.get("cv_sha256")
            and previous_manifest.get("outcome") in {"accepted", "review_required", "not_validated"}
            and (not use_template or previous_manifest.get("outcome") != "accepted"
                 or previous_manifest.get("validated_cv_sha256") == checksum)
        ):
            # Keep the retained artifact's identity and original telemetry intact.
            # The current invocation still consumed provider resources before
            # failing; preserve and return those observations separately.
            manifest = {
                **previous_manifest,
                "last_attempt_id": attempt_id,
                "last_attempt_error": str(exc),
                "last_attempt_llm_runtime_observations": runtime_observations,
                "reused": False,
            }
            manifest.pop("last_attempt_error_code", None)
            manifest.pop("last_attempt_error_facts", None)
            if isinstance(exc, CvProofPacketTooLarge):
                manifest.update({
                    "last_attempt_error_code": "proof_packet_too_large",
                    "last_attempt_error_facts": exc.facts,
                })
            if manifest.get("pdf_status") not in {"accepted", "generated"}:
                manifest.update({"pdf_status": "pending", "pdf_sha256": "", "render_acceptance": {}})
                manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                pdf_status, render_acceptance, pdf_sha256 = render_markdown(markdown)
                manifest.update({"pdf_status": pdf_status, "pdf_sha256": pdf_sha256, "render_acceptance": render_acceptance})
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            return {
                **manifest,
                "cv_markdown": markdown,
                "llm_runtime_observations": runtime_observations,
                "prior_artifact_retained": True,
                "reused": False,
            }
        pdf_status = "not_started"
        pdf_sha256 = ""
        render_acceptance_failed: dict[str, Any] = {}
        if checksum:
            stages = latest_stages.get("composer") or {}
            revision_count = int(stages.get("revision_count") or 0)
            validator_result = _matching_validator_result(latest_stages.get("validator"), markdown, revision_count)
            if validator_result is not None:
                checker = check_template_markdown if use_template else check_markdown
                check_errors = checker(markdown, required_sections)
                verdict = str(validator_result.get("verdict") or "").strip().upper()
                corrections = list(validator_result.get("corrections") or [])
                accepted = cv_workflow_acceptance_passes(check_errors, verdict, corrections)
                retained_outcome = (
                    "accepted" if accepted
                    else "review_required" if check_errors or verdict in {"REVIEW_REQUIRED", "REVISE"} or corrections
                    else "not_validated"
                )
                retained_feedback = {
                    **validator_result,
                    "outcome": retained_outcome,
                    "check_errors": check_errors,
                    "revision_count": revision_count,
                    "revision_budget": _max_rounds(config),
                    "termination_reason": "composer_technical_failure",
                }
            else:
                retained_outcome = "not_validated"
                retained_feedback = {
                    "outcome": retained_outcome,
                    "revision_count": revision_count,
                    "revision_budget": _max_rounds(config),
                    "termination_reason": "validator_technical_failure" if "validat" in str(exc).casefold() else "workflow_technical_failure",
                }
            markdown = markdown.rstrip() + "\n" if use_template else _append_validator_feedback(markdown, retained_feedback)
            checksum = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
            markdown_path.write_text(markdown, encoding="utf-8", newline="\n")
            manifest = {
                **template_metadata,
                "outcome": retained_outcome,
                "termination_reason": retained_feedback["termination_reason"],
                "input_fingerprint": fingerprint,
                "attempt_id": attempt_id,
                "cv_sha256": checksum,
                **({"validated_cv_sha256": checksum} if retained_outcome == "accepted" else {}),
                "revision_count": revision_count,
                "revision_budget": _max_rounds(config),
                "pdf_status": "pending",
                "pdf_sha256": "",
                "render_acceptance": {},
                "job_review_sha256": hashlib.sha256(job_review.encode("utf-8")).hexdigest() if job_review else "",
            }
            if job_review:
                review_path.write_text(job_review, encoding="utf-8", newline="\n")
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            pdf_status, render_acceptance_failed, pdf_sha256 = render_markdown(markdown)
        manifest = {
            **template_metadata,
            "outcome": retained_outcome if checksum else "generation_failed",
            "termination_reason": retained_feedback["termination_reason"] if checksum else "workflow_technical_failure",
            "error": str(exc),
            **({"error_code": "proof_packet_too_large", "error_facts": exc.facts}
               if isinstance(exc, CvProofPacketTooLarge) else {}),
            "input_fingerprint": fingerprint,
            "attempt_id": attempt_id,
            "cv_sha256": checksum,
            "job_review_sha256": hashlib.sha256(job_review.encode("utf-8")).hexdigest() if job_review else "",
            **({"validated_cv_sha256": checksum} if checksum and retained_outcome == "accepted" else {}),
            "llm_runtime_observations": runtime_observations,
            "revision_count": int((latest_stages.get("composer") or {}).get("revision_count") or 0),
            "revision_budget": _max_rounds(config),
            "pdf_status": pdf_status,
            "pdf_sha256": pdf_sha256,
            "render_acceptance": render_acceptance_failed,
        }
        if checksum:
            manifest["cv_markdown"] = markdown
            if use_template:
                manifest["check_errors"] = check_template_markdown(markdown, required_sections)
                manifest["verdict"] = retained_feedback.get("verdict", "")
                manifest["warnings"] = list(retained_feedback.get("warnings") or [])
                manifest["final_corrections"] = list(retained_feedback.get("corrections") or [])
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest
    job_review = str(result.get("job_review") or "")
    composed_markdown = str(result.get("cv_markdown") or "")
    usable = _has_usable_cv_content(composed_markdown)
    markdown = ""
    if usable:
        markdown = composed_markdown.rstrip() + "\n" if use_template else _append_validator_feedback(composed_markdown, result)
    outcome = str(result.get("outcome") or "review_required")
    draft_checksum = hashlib.sha256(composed_markdown.encode("utf-8")).hexdigest() if usable else ""
    final_checksum = hashlib.sha256(markdown.encode("utf-8")).hexdigest() if usable else ""
    if use_template and outcome == "accepted" and result.get("validated_draft_sha256") != draft_checksum:
        # Never publish a PASS carried over from a different draft, including a
        # checkpoint or an unexpectedly changed final composer output.
        outcome = "not_validated"
        result = {**result, "verdict": "", "termination_reason": "validator_draft_checksum_mismatch"}
    verdict = str(result.get("verdict") or "").strip().upper()
    revision_count = int(result.get("revision_count") or 0)
    revision_budget = int(result.get("revision_budget") or _max_rounds(config))
    termination_reason = (
        "validator_pass" if outcome == "accepted"
        else "validator_review_required" if verdict == "REVIEW_REQUIRED"
        else str(result["termination_reason"]) if result.get("termination_reason")
        else "budget_exhausted" if outcome == "review_required" and revision_count >= revision_budget
        else "review_required"
    )
    if result.get("outcome") == "review_required" and markdown:
        corrections = [
            "".join(char if char in "\t\n" or ord(char) >= 32 else " " for char in str(item)).strip()
            for item in result.get("corrections") or []
        ]
        _write_json_atomic(
            destination / "drafts" / fingerprint / attempt_id / "terminal.json",
            {
                "input_fingerprint": fingerprint,
                "round": int(result.get("revision_count") or 0),
                "draft_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
                "outcome": "review_required",
                "verdict": str(result.get("verdict") or ""),
                "corrections": corrections,
                "warnings": list(result.get("warnings") or []),
            },
        )
    if job_review:
        review_path.write_text(job_review, encoding="utf-8", newline="\n")
    if usable:
        markdown_path.write_text(markdown, encoding="utf-8", newline="\n")
    pdf_status = "not_started"
    pdf_sha256 = ""
    render_acceptance: dict[str, Any] = {}
    manifest = {
        **template_metadata,
        "outcome": outcome if usable else "generation_failed",
        "termination_reason": termination_reason,
        "input_fingerprint": fingerprint,
        "attempt_id": attempt_id,
        "prompt_ids": _workflow_prompt_ids(config),
        "revision_count": revision_count,
        "revision_budget": revision_budget,
        "verdict": str(result.get("verdict") or ""),
        "check_errors": list(result.get("check_errors") or []),
        "warnings": list(result.get("warnings") or []),
        "research_warnings": list(result.get("research_warnings") or []),
        "validator_warnings": list(result.get("validator_warnings") or []),
        "application_requirements": list(result.get("application_requirements") or []),
        "cv_generation_trace": {"trace_schema_version": "cv_workflow_trace_v1", "workflow_steps": list(result.get("workflow_steps") or [])},
        "llm_runtime_observations": runtime_observations,
        "final_corrections": list(result.get("corrections") or []),
        "cv_sha256": final_checksum,
        **({"validated_cv_sha256": final_checksum} if use_template and outcome == "accepted" else {}),
        "job_review_sha256": hashlib.sha256(job_review.encode("utf-8")).hexdigest() if job_review else "",
        "pdf_status": "pending" if usable else "failed",
        "pdf_sha256": "",
        "render_acceptance": {},
    }
    if composition_error := result.get("composition_error"):
        manifest["error"] = str(composition_error)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if outcome in {"accepted", "review_required", "not_validated"} and usable:
        pdf_status, render_acceptance, pdf_sha256 = render_markdown(markdown)
        manifest.update({"pdf_status": pdf_status, "pdf_sha256": pdf_sha256, "render_acceptance": render_acceptance})
    result_payload = {**manifest, "cv_markdown": markdown, "job_review": job_review, "reused": False}
    # Markdown is canonical; a PDF outcome manifest update is optional. Preserve a
    # previously valid manifest if its atomic replacement fails.
    try:
        _write_json_atomic(manifest_path, manifest)
    except OSError:
        pass
    _check_cancelled()
    return result_payload
