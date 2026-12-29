"""Fetch, normalize, and deduplicate jobs from approved sources."""

from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import os
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

# Direct and module-mode CLI invocations must use this checkout's package,
# not a stale editable installation from another FitCV worktree.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fitcv.ingest import validate_job_schema  # noqa: E402
from fitcv.normalize import normalize_job  # noqa: E402
from fitcv.verified_posting_identity import consolidate_verified_postings  # noqa: E402

try:
    import scripts.fetch_workingstudentjobs as workingstudentjobs
except ModuleNotFoundError:
    import fetch_workingstudentjobs as workingstudentjobs


APIFY_API_BASE = "https://api.apify.com/v2"
DEFAULT_APIFY_TIMEOUT_SECS = 300
DEFAULT_APIFY_POLL_TIMEOUT_SECS = 360
SUPPORTED_SOURCES = ("workingstudentjobs", "linkedin", "indeed")
SOURCE_PRIORITY = {source: index for index, source in enumerate(("linkedin", "workingstudentjobs", "indeed"))}
TERMINAL_STATUSES = {"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"}
STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in",
    "is", "it", "of", "on", "or", "that", "the", "this", "to", "with",
}


class FetchError(RuntimeError):
    """Raised when a source cannot produce a safe result."""


def load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def resolve_env(name: str, file_values: dict[str, str]) -> str:
    return os.environ.get(name, file_values.get(name, ""))


def load_source_config(config_dir: Path, source: str) -> dict[str, Any]:
    path = config_dir / f"{source}.json"
    if not path.exists():
        raise FetchError(f"Missing source configuration: {path}")
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise FetchError(f"Invalid source configuration: {path}: {error.msg}") from error
    if not isinstance(config, dict) or config.get("source") != source:
        raise FetchError(f"Source configuration identity mismatch: {path}")
    return config


def load_source_configs(config_dir: Path) -> dict[str, dict[str, Any]]:
    return {source: load_source_config(config_dir, source) for source in SUPPORTED_SOURCES if (config_dir / f"{source}.json").exists()}


def _redact(value: str, token: str) -> str:
    return value.replace(token, "[REDACTED]") if token and len(token) >= 8 else value


def request_json(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")[:300]
        raise FetchError(_redact(f"Apify HTTP {error.code}: {body}", token)) from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise FetchError(_redact(f"Apify request failed: {error}", token)) from error


def _data(value: Any) -> Any:
    if isinstance(value, dict) and "data" in value:
        return value["data"]
    return value


def _emit_progress(progress: Callable[[str], None] | None, message: str) -> None:
    if progress is not None:
        progress(message)


def run_apify_actor(
    actor_id: str,
    input_payload: dict[str, Any],
    token: str,
    *,
    timeout_secs: int = DEFAULT_APIFY_TIMEOUT_SECS,
    poll_timeout_secs: int = DEFAULT_APIFY_POLL_TIMEOUT_SECS,
    poll_interval_secs: float = 2.0,
    max_items: int | None = None,
    request: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    if request is None:
        request = request_json
    _emit_progress(progress, f"starting actor {actor_id} (actor timeout={timeout_secs}s, client poll timeout={poll_timeout_secs}s)")
    actor_path = actor_id.replace("/", "~")
    query = {"timeout": str(timeout_secs), "format": "json"}
    if max_items:
        query["maxItems"] = str(max_items)
    start_url = f"{APIFY_API_BASE}/acts/{actor_path}/runs?{urlencode(query)}"
    started = _data(request("POST", start_url, token, payload=input_payload, timeout=30.0))
    if not isinstance(started, dict) or not started.get("id"):
        raise FetchError("Apify start response did not include a run id")
    run_id = str(started["id"])
    status = str(started.get("status") or "RUNNING")
    _emit_progress(progress, f"actor {actor_id} started run {run_id} status={status}")
    deadline = time.monotonic() + poll_timeout_secs
    run = started
    poll_count = 0
    last_reported_status = status
    while status not in TERMINAL_STATUSES:
        now = time.monotonic()
        if now >= deadline:
            request("PUT", f"{APIFY_API_BASE}/actor-runs/{quote(run_id, safe='~')}/abort", token, timeout=30.0)
            raise FetchError(f"Apify run {run_id} exceeded client deadline")
        sleep(max(0.0, min(poll_interval_secs, deadline - now)))
        run = _data(request("GET", f"{APIFY_API_BASE}/actor-runs/{quote(run_id, safe='~')}", token, timeout=30.0))
        if not isinstance(run, dict):
            raise FetchError(f"Apify run {run_id} returned malformed status")
        status = str(run.get("status") or "")
        poll_count += 1
        if status != last_reported_status or poll_count % 15 == 0:
            elapsed = int(poll_count * poll_interval_secs)
            _emit_progress(progress, f"actor {actor_id} run {run_id} status={status} elapsed~{elapsed}s")
            last_reported_status = status
    if status not in {"SUCCEEDED", "TIMED-OUT"}:
        raise FetchError(f"Apify actor {actor_id} run {run_id} ended with status {status}")
    dataset_id = str(run.get("defaultDatasetId") or "")
    if not dataset_id:
        if status == "TIMED-OUT":
            raise FetchError(
                f"Apify actor {actor_id} run {run_id} ended with status TIMED-OUT "
                f"(actor timeout={timeout_secs}s; no partial dataset was available; "
                "increase --run-timeout or reduce source input)"
            )
        raise FetchError(f"Apify run {run_id} succeeded without a default dataset")
    _emit_progress(progress, f"fetching dataset {dataset_id} for actor {actor_id}")
    dataset = _data(request("GET", f"{APIFY_API_BASE}/datasets/{quote(dataset_id, safe='~')}/items?format=json&clean=true", token, timeout=30.0))
    if not isinstance(dataset, list) or not all(isinstance(item, dict) for item in dataset):
        raise FetchError(f"Apify dataset {dataset_id} returned malformed items")
    if status == "TIMED-OUT":
        if not dataset:
            raise FetchError(
                f"Apify actor {actor_id} run {run_id} ended with status TIMED-OUT "
                f"(actor timeout={timeout_secs}s; partial dataset {dataset_id} was empty; "
                "increase --run-timeout or reduce source input)"
            )
        _emit_progress(progress, f"warning: actor {actor_id} timed out; salvaging {len(dataset)} partial items")
    _emit_progress(progress, f"dataset {dataset_id} returned {len(dataset)} items for actor {actor_id}")
    return {"runId": run_id, "datasetId": dataset_id, "items": dataset, "status": status, "partial": status != "SUCCEEDED"}


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _html_to_text(value: str) -> str:
    text = re.sub(r"(?is)<br\s*/?>", "\n", value)
    text = re.sub(r"(?is)</(?:p|div|li|h[1-6])\s*>", "\n", text)
    text = re.sub(r"(?is)<li\b[^>]*>", "• ", text)
    text = re.sub(r"(?is)<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _description_status(description: str, source_description: str) -> str:
    normalized = description.strip()
    if source_description == "api_structured_summary":
        return "fallback_summary"
    if not normalized:
        return "missing"
    if normalized.casefold() in {"description not available", "n/a", "not available", "apply now"}:
        return "partial"
    if len(normalized) < 80:
        return "partial"
    return "full"


def _location_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, dict):
        return ""
    parts = [value.get("city"), value.get("admin1Name"), value.get("region"), value.get("countryName"), value.get("country")]
    return ", ".join(_text(part) for part in parts if _text(part))


def _company_details(value: Any) -> tuple[str, str]:
    if isinstance(value, dict):
        return _text(value.get("name") or value.get("companyName")), _text(value.get("url") or value.get("companyUrl"))
    return _text(value), ""


def _date_value(raw: dict[str, Any]) -> str:
    return _text(raw.get("publishedAt") or raw.get("datePublished") or raw.get("datePosted"))[:10]


def _canonical_record(
    raw: dict[str, Any],
    *,
    source: str,
    source_job_id: str,
    job_url: str,
    apply_url: str,
    title: str,
    company_name: str,
    company_url: str,
    location: str,
    description: str,
    source_description: str,
    contract_type: str = "",
    experience_level: str = "",
    run_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record = {
        "id": source_job_id,
        "jobUrl": job_url,
        "title": title,
        "companyName": company_name,
        "companyUrl": company_url,
        "location": location,
        "postedTime": _text(raw.get("postedTime") or raw.get("dateOnIndeed") or raw.get("datePosted")),
        "publishedAt": _date_value(raw),
        "description": description,
        "contractType": contract_type,
        "experienceLevel": experience_level,
        "workType": _text(raw.get("workType")),
        "sector": _text(raw.get("sector")),
        "applyType": _text(raw.get("applyType")) or "EXTERNAL",
        "applyUrl": apply_url,
        "source": source,
        "sourceJobId": source_job_id,
        "sourceDescription": source_description,
        "descriptionStatus": _description_status(description, source_description),
        "sourceRecord": raw,
    }
    if isinstance(raw.get("descriptionHtml"), str):
        record["descriptionHtml"] = raw["descriptionHtml"]
    if run_meta:
        record["sourceRunId"] = _text(run_meta.get("runId"))
        record["sourceDatasetId"] = _text(run_meta.get("datasetId"))
    return record


def linkedin_to_fitcv_record(raw: dict[str, Any], run_meta: dict[str, Any] | None) -> dict[str, Any]:
    description = _text(raw.get("description"))
    source_description = "description"
    if not description and _text(raw.get("descriptionHtml")):
        description = _html_to_text(_text(raw["descriptionHtml"]))
        source_description = "descriptionHtml"
    company_name, company_url = _company_details(raw.get("employer"))
    company_name = _text(raw.get("companyName")) or company_name
    company_url = _text(raw.get("companyUrl")) or company_url
    source_job_id = _text(raw.get("id") or raw.get("jobId") or raw.get("jobUrl"))
    return _canonical_record(
        raw,
        source="linkedin",
        source_job_id=source_job_id,
        job_url=_text(raw.get("jobUrl") or raw.get("url")),
        apply_url=_text(raw.get("applyUrl") or raw.get("applicationUrl")),
        title=_text(raw.get("title")),
        company_name=company_name,
        company_url=company_url,
        location=_location_text(raw.get("location")),
        description=description,
        source_description=source_description,
        contract_type=_text(raw.get("contractType")),
        experience_level=_text(raw.get("experienceLevel")),
        run_meta=run_meta,
    )


def indeed_to_fitcv_record(raw: dict[str, Any], run_meta: dict[str, Any] | None) -> dict[str, Any]:
    description_value = raw.get("description")
    description = _text(description_value.get("text")) if isinstance(description_value, dict) else _text(description_value)
    company_name, company_url = _company_details(raw.get("employer"))
    source_job_id = _text(raw.get("key") or raw.get("refNum") or raw.get("id") or raw.get("url"))
    job_types = raw.get("jobTypes")
    if isinstance(job_types, dict):
        contract_type = ", ".join(_text(value) for value in job_types.values() if _text(value))
    elif isinstance(job_types, list):
        contract_type = ", ".join(_text(value) for value in job_types if _text(value))
    else:
        contract_type = _text(job_types)
    return _canonical_record(
        raw,
        source="indeed",
        source_job_id=source_job_id,
        job_url=_text(raw.get("url")),
        apply_url=_text(raw.get("jobUrl") or raw.get("url")),
        title=_text(raw.get("title")),
        company_name=company_name,
        company_url=company_url,
        location=_location_text(raw.get("location")),
        description=description,
        source_description="description",
        contract_type=contract_type,
        run_meta=run_meta,
    )


def _workingstudent_args(request: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        ref=_text(request.get("ref") or "fitcv"),
        page_size=int(request.get("pageSize") or 100),
        city=request.get("city"),
        field=request.get("field"),
        job_type=request.get("type"),
        language=request.get("language"),
        remote=request.get("remote"),
        since=request.get("since"),
    )


def fetch_workingstudentjobs_source(config: dict[str, Any], max_records: int = 0) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    request_config = config.get("request") or config.get("input") or {}
    details = config.get("details") if isinstance(config.get("details"), dict) else {}
    max_jobs = int(request_config.get("maxJobs") or 0)
    if max_records:
        max_jobs = min(max_jobs or max_records, max_records)
    args = _workingstudent_args(request_config)
    jobs = workingstudentjobs.fetch_all_jobs(
        workingstudentjobs.build_api_url(args),
        float(details.get("timeout") or 30),
        max_jobs=max_jobs,
    )
    records: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    delay = float(details.get("delay") or 0)
    for index, job in enumerate(jobs):
        page_record = None
        try:
            page_url = _text(job.get("url"))
            if page_url:
                page_html = workingstudentjobs._request_bytes(page_url, float(details.get("timeout") or 30)).decode("utf-8", errors="replace")
                page_record = workingstudentjobs.extract_job_posting_json_ld(page_html)
            if not page_record or not _text(page_record.get("description")):
                raise FetchError("missing full description")
        except (FetchError, RuntimeError):
            failures.append({"sourceJobId": _text(job.get("id") or job.get("url")), "reason": "missing_full_description"})
            if index < len(jobs) - 1 and delay:
                time.sleep(delay)
            continue
        record = workingstudentjobs.job_to_fitcv_record(job, page_record)
        record["descriptionStatus"] = "full"
        records.append(record)
        if index < len(jobs) - 1 and delay:
            time.sleep(delay)
    return records[:max_records] if max_records else records, failures


def _source_run_specs(config: dict[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    common_run = config.get("run") if isinstance(config.get("run"), dict) else {}
    configured_runs = config.get("runs")
    if configured_runs is not None:
        if not isinstance(configured_runs, list) or not configured_runs:
            raise FetchError("Source configuration runs must be a non-empty list")
        specs: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for index, configured in enumerate(configured_runs, 1):
            if not isinstance(configured, dict) or not isinstance(configured.get("input"), dict):
                raise FetchError(f"Source configuration run {index} must contain an input object")
            name = _text(configured.get("name")) or f"run-{index}"
            run_config = {**common_run}
            if isinstance(configured.get("run"), dict):
                run_config.update(configured["run"])
            specs.append((name, copy.deepcopy(configured["input"]), run_config))
        return specs
    if not isinstance(config.get("input"), dict):
        raise FetchError("Source configuration must contain an input object or non-empty runs list")
    return [("default", copy.deepcopy(config["input"]), dict(common_run))]


def _smoke_input(input_payload: dict[str, Any], source: str, max_records: int) -> dict[str, Any]:
    bounded = copy.deepcopy(input_payload)
    if not max_records:
        return bounded
    if source == "linkedin":
        if "rows" in bounded:
            bounded["rows"] = min(int(bounded.get("rows") or max_records), max_records)
            for key in ("titles", "locations"):
                values = bounded.get(key)
                if isinstance(values, list) and values:
                    bounded[key] = values[:1]
        return bounded
    if source == "indeed":
        bounded["limit"] = min(int(bounded.get("limit") or max_records), max_records)
    return bounded


def fetch_sources(
    configs: dict[str, dict[str, Any]],
    sources: list[str],
    token: str,
    *,
    max_records_per_source: int = 0,
    run_timeout_secs: int = 0,
    poll_timeout_secs: int = 0,
    request: Callable[..., Any] | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], dict[str, dict[str, Any]]]:
    if request is None:
        request = request_json
    records: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    runs: dict[str, dict[str, Any]] = {}
    for source in sources:
        if source not in SUPPORTED_SOURCES:
            raise FetchError(f"Unsupported source: {source}")
        if source not in configs:
            raise FetchError(f"Missing source configuration: {source}")
        config = copy.deepcopy(configs[source])
        run_specs = _source_run_specs(config) if source != "workingstudentjobs" else [("default", config, {})]
        _emit_progress(progress, f"source {source}: starting runs={len(run_specs)}")
        if source == "workingstudentjobs":
            source_records, source_failures = fetch_workingstudentjobs_source(config, max_records_per_source)
            records.extend(source_records)
            failures.extend(source_failures)
            _emit_progress(progress, f"source {source}: completed records={len(source_records)} failures={len(source_failures)}")
            continue
        if not token:
            raise FetchError("APIFY_API_TOKEN is required for Apify sources")
        source_record_count = 0
        for run_index, (run_name, input_payload, run_config) in enumerate(run_specs, 1):
            remaining_limit = max_records_per_source - source_record_count if max_records_per_source else 0
            if max_records_per_source and remaining_limit <= 0:
                _emit_progress(progress, f"source {source} run {run_index}/{len(run_specs)} {run_name}: skipped combined source limit")
                break
            _emit_progress(progress, f"source {source} run {run_index}/{len(run_specs)} {run_name}: starting")
            configured_timeout = run_config.get("timeoutSecs")
            actor_timeout_secs = run_timeout_secs or (int(configured_timeout) if configured_timeout else DEFAULT_APIFY_TIMEOUT_SECS)
            configured_poll_timeout = run_config.get("pollTimeoutSecs")
            actor_poll_timeout_secs = poll_timeout_secs or (int(configured_poll_timeout) if configured_poll_timeout else DEFAULT_APIFY_POLL_TIMEOUT_SECS)
            configured_max_items = run_config.get("maxItems")
            run_max_items = int(configured_max_items) if configured_max_items else None
            if remaining_limit:
                run_max_items = min(run_max_items or remaining_limit, remaining_limit)
            result = run_apify_actor(
                _text(config.get("actor")),
                _smoke_input(input_payload, source, remaining_limit),
                token,
                timeout_secs=actor_timeout_secs,
                poll_timeout_secs=actor_poll_timeout_secs,
                poll_interval_secs=float(run_config.get("pollIntervalSecs") or 2),
                max_items=run_max_items,
                request=request,
                progress=progress,
            )
            run_key = source if len(run_specs) == 1 and run_name == "default" else f"{source}/{run_name}"
            runs[run_key] = {
                "runId": result["runId"],
                "datasetId": result["datasetId"],
                "started": 1,
                "status": result.get("status", "SUCCEEDED"),
                "partial": bool(result.get("partial", False)),
            }
            mapper = linkedin_to_fitcv_record if source == "linkedin" else indeed_to_fitcv_record
            mapped = [mapper(item, result) for item in result["items"] if isinstance(item, dict)]
            incomplete = [record for record in mapped if record["descriptionStatus"] != "full"]
            failures.extend({"sourceJobId": record["sourceJobId"], "reason": "incomplete_description"} for record in incomplete)
            full_records = [record for record in mapped if record["descriptionStatus"] == "full"]
            if remaining_limit:
                full_records = full_records[:remaining_limit]
            records.extend(full_records)
            source_record_count += len(full_records)
            _emit_progress(
                progress,
                f"source {source} run {run_index}/{len(run_specs)} {run_name}: completed raw_items={len(result['items'])} "
                f"full_records={len(full_records)} failures={len(incomplete)} "
                f"status={result.get('status', 'SUCCEEDED')} partial={bool(result.get('partial', False))}",
            )
    return records, failures, runs


def _normalized_url(value: Any) -> str:
    raw = _text(value)
    if not raw:
        return ""
    parts = urlsplit(raw)
    return urlunsplit((parts.scheme.casefold(), parts.netloc.casefold(), parts.path.rstrip("/"), parts.query, ""))


def record_identity(record: dict[str, Any]) -> str:
    source = _text(record.get("source")) or "unknown"
    source_job_id = _text(record.get("sourceJobId")) or _normalized_url(record.get("jobUrl"))
    return f"{source}:{source_job_id}"


def description_tokens(description: str) -> set[str]:
    tokens = re.findall(r"[^\W_]+", _html_to_text(description).casefold(), flags=re.UNICODE)
    return {token for token in tokens if len(token) >= 2 and token not in STOPWORDS}


def description_intersection_rate(left: str, right: str) -> float:
    left_tokens = description_tokens(left)
    right_tokens = description_tokens(right)
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / min(len(left_tokens), len(right_tokens))


def _published_sort_value(record: dict[str, Any]) -> tuple[int, int]:
    value = _text(record.get("publishedAt"))
    if not value:
        return (1, 0)
    try:
        return (0, datetime.fromisoformat(value[:10]).toordinal())
    except ValueError:
        return (1, 0)


def _record_sort_key(record: dict[str, Any]) -> tuple[Any, ...]:
    missing_date, ordinal = _published_sort_value(record)
    return (
        0 if record.get("descriptionStatus") == "full" else 1,
        SOURCE_PRIORITY.get(_text(record.get("source")), len(SOURCE_PRIORITY)),
        missing_date,
        -ordinal,
        _text(record.get("sourceJobId")),
        _normalized_url(record.get("jobUrl")),
    )


def deduplicate_records(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Use the same conservative posting proof as pipeline normalization.

    An unordered token-overlap percentage is useful for diagnostics, not for
    dropping a vacancy: it can hide changed requirements, employer or location,
    or distinct requisition IDs. Keep uncertain candidates as separate records.
    """
    ordered = sorted(records, key=_record_sort_key)
    kept_indices: list[int] = []
    excluded: list[dict[str, Any]] = []
    exact_seen: dict[str, int] = {}
    normalized = [normalize_job(record) for record in ordered]
    for index, record in enumerate(ordered):
        exact_keys = [record_identity(record)]
        url = _normalized_url(record.get("jobUrl"))
        if url:
            exact_keys.append(f"url:{url}")
        duplicate = next((exact_seen[key] for key in exact_keys if key in exact_seen), None)
        if duplicate is not None:
            excluded.append({
                "duplicateOf": record_identity(ordered[duplicate]), "similarity": 1.0,
                "source": record.get("source"), "sourceJobId": record.get("sourceJobId"),
                "jobUrl": record.get("jobUrl"), "reason": "exact_identity",
            })
            donor_count = normalized[index].get("applications_count_lower_bound")
            survivor_count = normalized[duplicate].get("applications_count_lower_bound")
            if isinstance(donor_count, int) and (survivor_count is None or donor_count > survivor_count):
                normalized[duplicate]["applications_count_lower_bound"] = donor_count
                normalized[duplicate]["applications_count_bound_source_url"] = normalized[index].get("job_url")
                normalized[duplicate]["applications_count"] = normalized[index].get("applications_count")
            continue
        kept_indices.append(index)
        for key in exact_keys:
            exact_seen[key] = index

    # Synthetic index stays local to the normalized copy and never enters
    # published job records. Exact and near-copy lineage is retained in report.
    indexed_jobs = [(i, {**normalized[i], "_fetch_index": i}) for i in kept_indices]
    survivors, duplicate_rows = consolidate_verified_postings(indexed_jobs)
    by_url = {job.get("job_url"): job for job in survivors}
    normalized_by_url: dict[str, dict[str, Any]] = {}
    for job in normalized:
        url = _text(job.get("job_url"))
        bound = job.get("applications_count_lower_bound")
        current = normalized_by_url.get(url)
        current_bound = current.get("applications_count_lower_bound") if current else None
        if current is None or (isinstance(bound, int) and (current_bound is None or bound > current_bound)):
            normalized_by_url[url] = job
    replacements = {
        record_identity(ordered[d["input_index"]]): record_identity(ordered[by_url[d["duplicate_of_job_url"]]["_fetch_index"]])
        for d in duplicate_rows
    }
    for entry in excluded:
        entry["duplicateOf"] = replacements.get(entry["duplicateOf"], entry["duplicateOf"])
    for duplicate in duplicate_rows:
        index = duplicate["input_index"]
        record = ordered[index]
        retained = by_url[duplicate["duplicate_of_job_url"]]
        winner = ordered[retained["_fetch_index"]]
        excluded.append({
            "duplicateOf": record_identity(winner),
            "similarity": description_intersection_rate(_text(record.get("description")), _text(winner.get("description"))),
            "source": record.get("source"), "sourceJobId": record.get("sourceJobId"),
            "jobUrl": record.get("jobUrl"), "reason": duplicate["dedupe_match_kind"],
            "matchingTarget": duplicate.get("dedupe_matching_target"),
            **({"workplaceSourceQuote": duplicate["dedupe_workplace_source_quote"]}
               if duplicate.get("dedupe_workplace_source_quote") else {}),
        })

    kept: list[dict[str, Any]] = []
    for job in survivors:
        record = dict(ordered[job["_fetch_index"]])
        donor_url = job.get("applications_count_bound_source_url")
        donor = normalized_by_url.get(donor_url)
        if donor is not None and donor.get("applications_count") is not None:
            # Preserve the source's observed count instead of losing it when
            # publishing only one representative for downstream filtering.
            record["applicationsCount"] = donor["applications_count"]
            record["applications_count_bound_source_url"] = donor_url
        if not record.get("companyName") and job.get("company_name_attribution"):
            record["companyName"] = job["company_name"]
            record["company_name_attribution"] = job["company_name_attribution"]
        if job.get("dedupe_workplace_source_quote"):
            record["dedupe_workplace_source_quote"] = job["dedupe_workplace_source_quote"]
        kept.append(record)
    return kept, excluded


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            handle.write(content)
            temporary = Path(handle.name)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_outputs(output: Path, report_path: Path, records: list[dict[str, Any]], excluded: list[dict[str, Any]], runs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    output_text = json.dumps(records, ensure_ascii=False, indent=2) + "\n"
    run_id = uuid.uuid4().hex
    report = {
        "runId": run_id,
        "outputSha256": hashlib.sha256(output_text.encode("utf-8")).hexdigest(),
        "retained": [record_identity(record) for record in records],
        "excluded": excluded,
        "sourceRuns": runs,
    }
    report_text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    _atomic_write(output, output_text)
    _atomic_write(report_path, report_text)
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("all", *SUPPORTED_SOURCES), default="all")
    parser.add_argument("--config-dir", type=Path, default=Path("config/job_sources"))
    parser.add_argument("--output", type=Path, default=Path("data/jobs.json"))
    parser.add_argument("--dedupe-report", type=Path, default=Path("data/jobs.dedupe.json"))
    parser.add_argument("--max-records-per-source", type=int, default=0)
    parser.add_argument("--run-timeout", type=int, default=0, help="override configured Apify actor timeout in seconds")
    parser.add_argument("--poll-timeout", type=int, default=0, help="override configured Apify client poll timeout in seconds")
    return parser


def _console_progress(message: str) -> None:
    print(f"progress: {message}", flush=True)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.max_records_per_source < 0 or args.run_timeout < 0 or args.poll_timeout < 0:
        raise SystemExit("record and timeout limits must be non-negative")
    env_values = load_env_file(Path(".env"))
    token = resolve_env("APIFY_API_TOKEN", env_values)
    selected = list(SUPPORTED_SOURCES) if args.source == "all" else [args.source]
    try:
        _console_progress(f"loading source configurations from {args.config_dir}")
        configs = load_source_configs(args.config_dir)
        records, failures, runs = fetch_sources(
            configs,
            selected,
            token,
            max_records_per_source=args.max_records_per_source,
            run_timeout_secs=args.run_timeout,
            poll_timeout_secs=args.poll_timeout,
            progress=_console_progress,
        )
        if failures:
            print(f"warning: excluded {len(failures)} incomplete source records", file=sys.stderr)
        _console_progress(f"validating {len(records)} normalized records")
        invalid = [(record_identity(record), validate_job_schema(record)) for record in records if validate_job_schema(record)]
        if invalid:
            raise FetchError(f"normalized output failed FitCV schema validation: {invalid[0][0]}")
        _console_progress(f"deduplicating {len(records)} normalized records")
        kept, excluded = deduplicate_records(records)
        _console_progress(f"writing {len(kept)} retained jobs and {len(excluded)} dedupe exclusions")
        write_outputs(args.output, args.dedupe_report, kept, excluded, runs)
    except FetchError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(f"wrote {len(kept)} jobs to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
