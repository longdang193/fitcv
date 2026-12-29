"""@meta
name: normalize
type: module
domain: runtime
ownership: feature
capabilities:
  - cv_system.location-language-eligibility
  - cv_system.stage-artifact-diagnostics
responsibility:
  - Module metadata placeholder for src.fitcv.normalize.
inputs:
  - Internal runtime calls and module imports
outputs:
  - Module-level symbols and runtime behavior
lifecycle:
  - status: active
"""

import hashlib
import re
from html.parser import HTMLParser
from typing import Any, Mapping

from fitcv.ingest import build_source_location, snake_case_keys
from fitcv.verified_posting_identity import consolidate_verified_postings, posting_target

# ── whitespace ────────────────────────────────────────────────────────────────

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_whitespace(text: str) -> str:
    """Collapse runs of whitespace (including newlines) to single spaces and strip."""
    return _WHITESPACE_RE.sub(" ", text).strip()


class _DescriptionHTMLParser(HTMLParser):
    """Preserve actual paragraph/list boundaries without inserting inline spaces."""

    _BLOCK_TAGS = frozenset({"br", "p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "tr", "td", "th", "blockquote", "pre", "hr"})
    _SKIP_TAGS = frozenset({"script", "style", "template", "head"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipped: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP_TAGS:
            self._skipped.append(tag)
        elif not self._skipped and tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._skipped:
            if self._skipped[-1] == tag:
                self._skipped.pop()
        elif tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipped:
            self.parts.append(data)

    def text(self) -> str:
        return "\n".join(text for line in "".join(self.parts).splitlines() if (text := normalize_whitespace(line)))


def _nonspace_text(text: str) -> str:
    return _WHITESPACE_RE.sub("", text)


def get_enrichment_source_description(job: Mapping[str, Any]) -> str:
    """Prefer source layout when it preserves the same non-whitespace text.

    Scraped LinkedIn plain text sometimes joins bullet/heading boundaries. Use
    the accompanying HTML only if its visible text agrees character-for-character
    (ignoring whitespace) with the plain description. Never add HTML-only facts.
    """
    description = job.get("description")
    if not isinstance(description, str):
        return str(description or "")
    original = job.get("_enrichment_source_description")
    if isinstance(original, str) and normalize_whitespace(original) == normalize_whitespace(description):
        # Original plain text, or a previously known layout with unchanged tokens.
        description = original
    html = job.get("descriptionHtml") or job.get("description_html")
    if isinstance(html, str) and html and description:
        parser = _DescriptionHTMLParser()
        parser.feed(html)
        parser.close()
        visible = parser.text()
        if visible and _nonspace_text(visible) == _nonspace_text(description):
            return visible
    return description


# ── exact deduplication ───────────────────────────────────────────────────────

def deduplicate_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove exact duplicates by source identity or job_url."""
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    for job in jobs:
        identity = _job_identity(job)
        if identity not in seen:
            seen.add(identity)
            result.append(job)
    return result


def _job_identity(job: dict[str, Any]) -> tuple[str, str]:
    provider = normalize_whitespace(str(job.get("source_provider") or "")).lower()
    source_job_id = normalize_whitespace(str(job.get("source_job_id") or ""))
    if provider and source_job_id:
        return (f"source:{provider}", source_job_id)
    url = _job_url(job)
    if url:
        return ("url", url)
    identity_fields = {
        "provider": provider,
        "source_job_id": source_job_id,
        "company_id": normalize_whitespace(str(job.get("company_id") or "")),
        "title": normalize_whitespace(str(job.get("title") or job.get("job_title") or "")).casefold(),
        "description": normalize_whitespace(str(job.get("description") or "")),
        "location": normalize_whitespace(str(job.get("location") or "")).casefold(),
        "source_location": _material_variant_fields(job),
        "employment": _employment_variant_fields(job),
        "application": _application_variant_fields(job),
    }
    return (
        "content",
        hashlib.sha256(repr(identity_fields).encode("utf-8")).hexdigest(),
    )


def _job_url(job: dict[str, Any]) -> str:
    """Canonical URL key for exact dedupe."""
    return normalize_whitespace(str(job.get("job_url") or ""))


# ── near-duplicate deduplication ─────────────────────────────────────────────

def _description_hash(description: str) -> str:
    """SHA-256 of the raw description string (before whitespace normalisation)."""
    return hashlib.sha256(description.encode("utf-8")).hexdigest()


def deduplicate_near_duplicates(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove near-duplicates while preserving material location variants."""
    seen: set[tuple[str, str, str]] = set()
    result: list[dict[str, Any]] = []
    for job in jobs:
        key = _near_duplicate_key(job)
        if key not in seen:
            seen.add(key)
            result.append(job)
    kept, _ = consolidate_verified_postings(list(enumerate(result)))
    return kept


def _near_duplicate_key(job: dict[str, Any]) -> tuple[str, str, str]:
    """Canonical near-dedupe key used across dedupe flows."""
    return (
        normalize_whitespace(str(job.get("company_id") or job.get("company_name") or "")).casefold(),
        normalize_whitespace(str(job.get("title") or job.get("job_title") or "")).casefold(),
        _description_hash(
            "\0".join(
                [
                    normalize_whitespace(str(job.get("description") or "")),
                    repr(_material_variant_fields(job)),
                    repr(_employment_variant_fields(job)),
                    repr(_application_variant_fields(job)),
                ]
            )
        ),
    )


def _material_variant_fields(job: dict[str, Any]) -> tuple[str, ...]:
    source_location = job.get("source_location")
    if isinstance(source_location, dict):
        location_values = tuple(
            normalize_whitespace(str(source_location.get(key) or "")).casefold()
            for key in ("raw_text", "city_raw", "region_raw", "country_raw", "provider")
        )
    else:
        location_values = ()
    return (
        normalize_whitespace(str(job.get("location") or "")).casefold(),
        *location_values,
    )


def _employment_variant_fields(job: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        normalize_whitespace(str(job.get(key) or "")).casefold()
        for key in ("contract_type", "employment_type", "job_type", "work_type", "experience_level")
    )


def _application_variant_fields(job: dict[str, Any]) -> tuple[str, ...]:
    fields = tuple(
        normalize_whitespace(str(job.get(key) or ""))
        for key in ("apply_url", "apply_type")
    )
    # Without a posting-specific application target, distinct known job URLs
    # can be different requisitions even if their templated descriptions match.
    # Shared-target/mirror consolidation later decides whether they are copies.
    return (*fields, posting_target(job.get("job_url")) or "") if posting_target(job.get("apply_url")) is None else fields


def normalize_batch_with_exclusions(
    jobs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Normalize and deduplicate jobs while tracking rows removed from the run.

    Returns:
        A tuple of:
        - normalized jobs that continue in the pipeline
        - excluded normalized jobs annotated with ``dedupe_reason`` and ``input_index``
    """
    normalized = [normalize_job(job) for job in jobs]

    exact_kept_indices: set[int] = set()
    excluded: list[dict[str, Any]] = []
    seen_identities: set[tuple[str, str]] = set()
    for input_index, job in enumerate(normalized):
        identity = _job_identity(job)
        if identity in seen_identities:
            excluded.append({
                **job,
                "input_index": input_index,
                "dedupe_reason": "duplicate_job_identity",
            })
            continue
        seen_identities.add(identity)
        exact_kept_indices.add(input_index)

    indexed_kept: list[tuple[int, dict[str, Any]]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for input_index, job in enumerate(normalized):
        if input_index not in exact_kept_indices:
            continue
        key = _near_duplicate_key(job)
        if key in seen_keys:
            excluded.append({
                **job,
                "input_index": input_index,
                "dedupe_reason": "near_duplicate_job_posting",
            })
            continue
        seen_keys.add(key)
        indexed_kept.append((input_index, job))

    final_kept, cross_provider_excluded = consolidate_verified_postings(indexed_kept)
    excluded.extend(cross_provider_excluded)
    excluded.sort(key=lambda row: int(row.get("input_index", 0)))
    return final_kept, excluded


# ── applicationsCount parsing ─────────────────────────────────────────────────

# Matches localized count forms like:
# "61 applicants", "Over 200 applicants", "61 Bewerber", "Plus de 40 candidats"
_APPS_COUNT_RE = re.compile(
    r"(?:over|plus\s+de|mehr\s+als|mas\s+de|más\s+de)?\s*(\d+)\s+"
    r"(?:applicants?|bewerber(?:n)?|candidats?|candidatures|candidatos?|postulantes?)",
    re.IGNORECASE,
)
# Matches "Be among the first N applicants" and localized variants → treat as 0
_AMONG_FIRST_RE = re.compile(
    r"(?:be\s+among\s+the\s+first|unter\s+den\s+ersten|parmi\s+les\s+premiers|entre\s+los\s+primeros)",
    re.IGNORECASE,
)


def parse_applications_count(raw: str) -> int | None:
    """Parse a raw applicants string to an integer.

    Returns:
        - Integer count for recognized localized applicant-count phrases
        - 0 for recognized "among first" localized phrases
        - None for empty or unrecognisable strings
    """
    if not raw:
        return None
    if _AMONG_FIRST_RE.search(raw):
        return 0
    match = _APPS_COUNT_RE.search(raw)
    if match:
        return int(match.group(1))
    return None


# A result such as "over 200 applicants" is a strict lower bound, not an
# exact count. Keep the legacy display integer but distinguish eligibility.
_OVER_COUNT_RE = re.compile(r"(?:over|plus\s+de|mehr\s+als|mas\s+de|más\s+de)\s*\d+", re.I)


def parse_applications_count_lower_bound(raw: str) -> int | None:
    count = parse_applications_count(raw)
    if count is None:
        return int(raw) if raw.isdigit() else None
    if count and _OVER_COUNT_RE.search(raw):
        return count + 1
    return count


# ── salary parsing ────────────────────────────────────────────────────────────

# Currency symbol → ISO code
_CURRENCY_SYMBOLS: dict[str, str] = {
    "€": "EUR",
    "$": "USD",
    "£": "GBP",
}

# Matches "€45,000.00/yr" / "$100.00/hr" style salary parts
_SALARY_PART_RE = re.compile(
    r"([€$£])([\d,]+(?:\.\d+)?)/(\w+)"
)


def parse_salary(raw: str) -> dict[str, Any] | None:
    """Parse a raw salary string into a structured dict.

    Args:
        raw: e.g. "€45,000.00/yr - €55,000.00/yr" or ""

    Returns:
        {"min": int, "max": int, "currency": str, "period": str}
        or None if the string is empty or unparseable.
    """
    if not raw:
        return None

    matches = _SALARY_PART_RE.findall(raw)
    if not matches:
        return None

    amounts: list[int] = []
    currencies_seen: set[str] = set()
    periods_seen: set[str] = set()

    for symbol, amount_str, period_raw in matches:
        currency = _CURRENCY_SYMBOLS.get(symbol, symbol)
        period = period_raw.lower()
        currencies_seen.add(currency)
        periods_seen.add(period)
        amounts.append(int(amount_str.replace(",", "").split(".")[0]))

    if not amounts:
        return None
    if len(currencies_seen) != 1 or len(periods_seen) != 1:
        return None

    return {
        "min": min(amounts),
        "max": max(amounts),
        "currency": next(iter(currencies_seen)),
        "period": next(iter(periods_seen)),
    }


# ── per-job normalisation ─────────────────────────────────────────────────────

def _normalize_source_location(value: Any) -> dict[str, str | None]:
    if not isinstance(value, dict):
        return {
            "raw_text": "",
            "city_raw": None,
            "region_raw": None,
            "country_raw": None,
            "provider": None,
        }
    normalized: dict[str, str | None] = {}
    for key in ("raw_text", "city_raw", "region_raw", "country_raw", "provider"):
        raw_value = value.get(key)
        normalized[key] = (
            normalize_whitespace(raw_value)
            if isinstance(raw_value, str)
            else None
        )
    normalized["raw_text"] = normalized["raw_text"] or ""
    return normalized

def normalize_job(job: dict[str, Any]) -> dict[str, Any]:
    """Apply all normalization steps to a single job dict.

    Adds computed fields:
    - `applications_count_int`: parsed integer (or None)
    - `salary_structured`: parsed dict (or None)

    Mutates a copy, does not modify the input.
    """
    result = snake_case_keys(job)
    result["source_location"] = _normalize_source_location(
        result.get("source_location") or build_source_location(job)
    )

    # Whitespace-clean the description (main text field)
    if "description" in result:
        extracted_description = result["description"]
        original = get_enrichment_source_description({
            **result,
            "_enrichment_source_description": job.get("_enrichment_source_description"),
        })
        result["description"] = normalize_whitespace(str(result["description"]))
        # Keep layout available to enrichment without changing the existing
        # normalized description, near-duplicate decisions or raw fingerprint.
        result.pop("_enrichment_source_description", None)
        if isinstance(extracted_description, str) and original != result["description"]:
            result["_enrichment_source_description"] = original

    # Parse numeric fields
    result["applications_count_int"] = parse_applications_count(
        str(result.get("applications_count", ""))
    )
    result["applications_count_lower_bound"] = parse_applications_count_lower_bound(
        str(result.get("applications_count", ""))
    )
    result["salary_structured"] = parse_salary(str(result.get("salary", "")))

    return result


# ── batch normalisation ────────────────────────────────────────────────────────

def normalize_batch(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize and deduplicate a list of raw LinkedIn job dicts.

    Pipeline:
    1. Per-job field normalization
    2. Exact dedupe by job_url
    3. Near-duplicate dedupe by company_id + title + description hash
    """
    deduped, _excluded = normalize_batch_with_exclusions(jobs)
    return deduped

