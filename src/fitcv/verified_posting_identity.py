"""Conservative cross-provider posting consolidation and employer attribution.

Shared posting targets are preferred. A narrowly corroborated cross-provider
exact-copy pair can share a quota while its original provider records remain
in the intake ledger. Distinct known requisitions and locations stay separate.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from typing import Any
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit


_SPACE = re.compile(r"\s+")
# A scraped bulleted list and the same flattened HTML content can differ in
# line breaks, bullet glyphs and an omitted decorative ampersand. Retain all
# letters/digits and other punctuation (e.g. C++ versus C#).
_FORMATTING = re.compile(r"[\s\u2022\u2023\u25cf\u25e6\u2043&]+")
_LOCALE_REQ = re.compile(r"^/(?:[a-z]{2}|global)/[a-z]{2}/jobs?/([0-9]+)(?:/[^/]+)?/?$", re.I)
_POSTING_PATH = re.compile(r"/(?:jobs?|viewjob|detailed-view|job-detail|job-opening|vacanc(?:y|ies)|positions?)/[^/]+", re.I)
_REQ_QUERY_KEYS = {"jk", "jobid", "job_id", "reqid", "req_id", "requisitionid", "positionid", "gh_jid"}
_TRACKING_QUERY_KEYS = {"ref", "trk", "trackingid", "gh_src"}
_BULLET_HEADING_COLON = re.compile(r":(?=\s*[\u2022\u2023\u25cf\u25e6\u2043])")
# Do not match generic company office descriptions or arbitrary city mentions.
_TEAM_SITE = re.compile(
    r"\b(?:teil\s+unseres\s+teams\s+an\s+unserem(?:\s+\w+){0,3}\s+standort\s+in|"
    r"join\s+our\s+team\s+at\s+our(?:\s+\w+){0,3}\s+(?:office|site|location)\s+in)\s+",
    re.I,
)
_CAREER_HOST_PREFIXES = {"jobs", "career", "careers", "karriere"}
_CITY_ALIASES = {"munich": "münchen", "cologne": "köln", "nuremberg": "nürnberg", "frankfurt am main": "frankfurt"}
_COUNTRY_ALIASES = {"deutschland": "de", "germany": "de", "de": "de", "austria": "at", "österreich": "at", "at": "at", "switzerland": "ch", "schweiz": "ch", "ch": "ch", "united states": "us", "usa": "us", "us": "us", "united kingdom": "gb", "uk": "gb", "gb": "gb", "canada": "ca", "france": "fr", "italy": "it", "italia": "it", "nederland": "nl", "netherlands": "nl", "poland": "pl", "spain": "es"}


def _text(value: object) -> str:
    return _SPACE.sub(" ", unicodedata.normalize("NFKC", str(value or ""))).strip()


def _key(value: object) -> str:
    return _text(value).casefold()


def _url(value: object) -> SplitResult | None:
    try:
        parsed = urlsplit(str(value or "").strip())
    except ValueError:
        return None
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return None
    try:
        if parsed.port not in (None, 80 if parsed.scheme.casefold() == "http" else 443):
            return None
    except ValueError:
        return None
    return parsed


def _domain_is(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def posting_target(value: object) -> str | None:
    """Return a posting-specific target key, never a generic careers home page."""
    url = _url(value)
    if url is None:
        return None
    host = url.hostname.casefold()
    path = url.path.rstrip("/")
    query = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=False)]
    if _domain_is(host, "linkedin.com"):
        job_id = re.fullmatch(r"/jobs/view/(?:[^/]*-)?(\d+)", path)
        if job_id:
            return f"linkedin:job:{job_id.group(1)}"
    if _domain_is(host, "indeed.com") and path.casefold() == "/viewjob":
        query_ids = [v for k, v in query if k.casefold() == "jk"]
        if len(query_ids) == 1:
            return f"indeed:job:{query_ids[0]}"
    # Locale aliases sharing the exact same host and numeric requisition path
    # (e.g. /de/de/job/112513/title vs /global/en/job/112513). Do not use an
    # employer name or a number found at arbitrary URL positions as identity.
    locale_req = _LOCALE_REQ.fullmatch(path)
    if locale_req:
        return f"{host}:job:{locale_req.group(1)}"
    target_query = tuple(sorted((k, v) for k, v in query if k.casefold() not in _TRACKING_QUERY_KEYS and not k.casefold().startswith("utm_")))
    if not (_POSTING_PATH.search(path) or any(k.casefold() in _REQ_QUERY_KEYS for k, _ in target_query)):
        return None
    return f"{host}{path}?{urlencode(target_query)}"


def _target_keys(job: Mapping[str, Any]) -> set[str]:
    return {key for field in ("job_url", "apply_url") if (key := posting_target(job.get(field))) is not None}


def _locality(job: Mapping[str, Any]) -> tuple[str, str]:
    source = job.get("source_location")
    source = source if isinstance(source, Mapping) else {}
    raw_parts = [_key(part) for part in str(source.get("raw_text") or job.get("location") or "").split(",") if _key(part)]
    city = _key(source.get("city_raw") or (raw_parts[0] if raw_parts else ""))
    if city.startswith("greater ") and city.endswith(" area"):
        city = city[8:-5].strip()
    city = _CITY_ALIASES.get(city, city)
    country = _key(source.get("country_raw") or (raw_parts[-1] if len(raw_parts) > 1 and raw_parts[-1] in _COUNTRY_ALIASES else ""))
    return city, _COUNTRY_ALIASES.get(country, country)


def _compatible_locality(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    left_city, left_country = _locality(left)
    right_city, right_country = _locality(right)
    return bool(left_city and left_city == right_city and (not left_country or not right_country or left_country == right_country))


def _compatible_mode(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    def mode(row: Mapping[str, Any]) -> str:
        value = _key(row.get("work_type"))
        return {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite", "on-site": "onsite"}.get(value, "")
    a, b = mode(left), mode(right)
    return not a or not b or a == b


def _desc_key(job: Mapping[str, Any]) -> str:
    body = _FORMATTING.sub("", _key(job.get("description")))
    return hashlib.sha256(body.encode("utf-8")).hexdigest() if body else ""


def _company_compatible(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    a, b = _key(left.get("company_name")), _key(right.get("company_name"))
    return not a or not b or a == b


def _representative_score(job: Mapping[str, Any]) -> tuple[bool, str, bool, bool]:
    # Prefer known publication dates first, preventing an undated mirror from
    # bypassing freshness, then identified employer and direct application link.
    date = str(job.get("published_at") or "")[:10]
    date = date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) else ""
    return bool(date), date, bool(_text(job.get("company_name"))), bool(job.get("apply_url"))


def _attributed_employer(job: dict[str, Any], donors: list[dict[str, Any]]) -> None:
    """Fill name only if employer-branded direct host, source quote, and named donor agree."""
    if _text(job.get("company_name")):
        return
    url = _url(job.get("apply_url"))
    if url is None or posting_target(job.get("apply_url")) is None:
        return
    labels = url.hostname.casefold().split(".")
    if len(labels) != 3 or labels[0] not in _CAREER_HOST_PREFIXES:
        return
    employer_label = labels[1]
    if employer_label in {"indeed", "linkedin", "join", "workday", "myworkdayjobs", "greenhouse", "lever", "adzuna", "workingstudentjobs"}:
        return
    body = _text(job.get("description"))
    for donor in donors:
        name = _text(donor.get("company_name"))
        if not name or _key(name) != employer_label or not _compatible_locality(job, donor):
            continue
        # No guessing from domain alone: employer must identify itself in the
        # actual JD, plus named duplicate-title/location source corroboration.
        anchor = re.search(r"\b(?:at|about|über|bei)\s+" + re.escape(name) + r"\b", body, re.I)
        if anchor is None:
            continue
        job["company_name"] = name
        job["company_name_attribution"] = {
            "source": "direct_employer_host_own_source_quote_and_named_provider",
            "source_quote": anchor.group(0),
            "apply_hostname": url.hostname,
            "donor_job_url": donor.get("job_url"),
        }
        return


def _exact_copy_body(job: Mapping[str, Any]) -> str:
    # Normalization can recover block boundaries from matching source HTML.
    # This validated layout repairs joined headings/list items, without
    # treating every whitespace omission ("No SQL" versus "NoSQL") as equal.
    plain = _key(job.get("description"))
    layout = job.get("_enrichment_source_description")
    body = plain
    if isinstance(layout, str):
        blocks = [block for line in layout.splitlines() if (block := _key(line))]
        # Each block's text, including internal word boundaries, must match.
        # The sole permitted difference is a missing space between two
        # recovered blocks. An inline HTML space is not layout evidence.
        offset = 0
        for block in blocks:
            if offset and plain[offset:offset + 1] == " ":
                offset += 1
            if not plain.startswith(block, offset):
                break
            offset += len(block)
        else:
            if blocks and offset == len(plain):
                body = " ".join(blocks)
    return hashlib.sha256(body.encode("utf-8")).hexdigest() if len(_SPACE.sub("", body)) >= 300 else ""


_MATERIAL_METADATA_FIELDS = (
    ("contract_type", "contractType"),
    ("experience_level", "experienceLevel"),
    ("employment_type", "employmentType"),
    ("job_type", "jobType"),
    ("salary",),
)


def _material_metadata_conflicts(left: Mapping[str, Any], right: Mapping[str, Any]) -> list[dict[str, Any]]:
    conflicts = []
    for fields in _MATERIAL_METADATA_FIELDS:
        a = {_key(left.get(field)) for field in fields} - {""}
        b = {_key(right.get(field)) for field in fields} - {""}
        if a and b and len(a | b) > 1:
            conflicts.append({"field": fields[0], "observations": [
                {"job_url": job.get("job_url"), "values": sorted({_text(job.get(field)) for field in fields} - {""})}
                for job in (left, right)
            ]})
    return conflicts


def _compatible_material_metadata(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    # Missing optional metadata is not itself a conflicting observation.
    return not _material_metadata_conflicts(left, right)


def _company_legal_name(job: Mapping[str, Any]) -> str:
    return re.sub(r"\s+(?:gmbh|ag)$", "", _key(job.get("company_name")))


def _same_legal_company(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    a, b = _key(left.get("company_name")), _key(right.get("company_name"))
    shared = _company_legal_name(left)
    return bool(shared and shared == _company_legal_name(right) and (a == b or a == shared or b == shared))


def _exact_copy_locality(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    a_city, a_country = _locality(left)
    b_city, b_country = _locality(right)
    if not a_country or a_country != b_country or not a_city or not b_city:
        return False
    return a_city == b_city or a_city.startswith(b_city + " bei ") or b_city.startswith(a_city + " bei ")


def _direct_posting_target(job: Mapping[str, Any]) -> str | None:
    target = posting_target(job.get("apply_url"))
    if target and not target.startswith(("linkedin:job:", "indeed:job:")):
        return target
    return None


def _exact_copy_target(left: Mapping[str, Any], right: Mapping[str, Any]) -> str | None:
    # One direct posting and one provider-only mirror; never turn two known
    # different requisitions into one just because their descriptions match.
    if {_key(left.get("source_provider")), _key(right.get("source_provider"))} != {"linkedin", "indeed"}:
        return None
    if not _same_legal_company(left, right):
        return None
    if not _exact_copy_locality(left, right) or not _compatible_mode(left, right):
        return None
    a, b = _direct_posting_target(left), _direct_posting_target(right)
    if bool(a) == bool(b):
        return None
    missing = right if a else left
    if _text(missing.get("apply_url")) and posting_target(missing.get("apply_url")) != posting_target(missing.get("job_url")):
        return None
    return a or b


def _exact_copy_pair(left: Mapping[str, Any], right: Mapping[str, Any]) -> str | None:
    if not _compatible_material_metadata(left, right):
        return None
    return _exact_copy_target(left, right)


def _official_requisition_quota_key(job: Mapping[str, Any]) -> str | None:
    """Recognize only known employer-owned posting routes and named employers.

    These identities corroborate a shared quota, not an instruction to merge
    distinct source bodies or resolve their contract and salary observations.
    Never derive an identity from an arbitrary numeric URL suffix.
    """
    url = _url(job.get("apply_url"))
    if url is None or any(
        key.casefold() not in _TRACKING_QUERY_KEYS and not key.casefold().startswith("utm_")
        for key, _ in parse_qsl(url.query, keep_blank_values=False)
    ):
        return None
    host, path = url.hostname.casefold(), url.path.rstrip("/")
    company = _company_legal_name(job)
    if host == "careers.munichre.com" and company in {
        "munich re", "münchener rückversicherungs-gesellschaft",
    }:
        match = re.fullmatch(r"/(?:en/job|de/stellenbeschreibung)/[^/]+/[^/]+/([0-9]+)/([0-9]{6,})", path, re.I)
        if match:
            return f"official-requisition:munich-re:{match.group(1)}:{match.group(2)}"
    if company in {"provinzial konzern", "provinzial holding"}:
        patterns = {
            "karriere-provinzial.de": r"/stellenmarkt/details/job/[^/]+/([0-9]{6,})",
            "karriere.provinzial.com": r"/ProvinzialHolding/job/[^/]+/([0-9]{6,})",
        }
        if host in patterns and (match := re.fullmatch(patterns[host], path, re.I)):
            return f"official-requisition:provinzial:{match.group(1)}"
    return None


def _official_requisition_pairs(jobs: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for job in jobs:
        if key := _official_requisition_quota_key(job):
            buckets[key].append(job)
    pairs = []
    for target, bucket in buckets.items():
        # No transitive bridges or guesses about multiple competing copies.
        if len(bucket) != 2:
            continue
        left, right = sorted(bucket, key=lambda row: str(row.get("job_url") or ""))
        a, b = (_key(job.get("source_provider")) for job in (left, right))
        title = _key(left.get("title") or left.get("job_title"))
        if (not a or not b or a == b or not title
                or title != _key(right.get("title") or right.get("job_title"))
                or not _compatible_locality(left, right) or not _compatible_mode(left, right)):
            continue
        # Both location and country must be positively corroborated here.
        if not _locality(left)[1] or _locality(left)[1] != _locality(right)[1]:
            continue
        pairs.append((target, left, right))
    return pairs


def provisional_posting_conflicts(jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """One-to-one probable copies or corroborated official requisition aliases.

    Do not merge records, decide which observation is true, or change screening.
    Existing exact-copy identity predicates are reused for one shortlist slot.
    """
    buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for job in jobs:
        key = (_company_legal_name(job), _key(job.get("title") or job.get("job_title")), _exact_copy_body(job))
        if all(key):
            buckets[key].append(job)
    by_url = {}
    for pair in buckets.values():
        if len(pair) != 2:
            continue
        left, right = sorted(pair, key=lambda row: str(row.get("job_url") or ""))
        urls = [str(row.get("job_url") or "") for row in (left, right)]
        if not all(urls) or urls[0] == urls[1]:
            continue
        target = _exact_copy_target(left, right)
        if not target:
            continue
        conflicts = _material_metadata_conflicts(left, right)
        if not conflicts:
            continue
        direct = left if _direct_posting_target(left) else right
        group_id = hashlib.sha256("\0".join([target, *urls]).encode("utf-8")).hexdigest()[:20]
        summary = {
            "group_id": f"probable-conflict:{group_id}",
            "status": "possible_duplicate_conflicting_metadata",
            "source_job_urls": urls,
            "direct_posting_url": direct.get("apply_url"),
            "conflicting_fields": conflicts,
        }
        for url in urls:
            by_url[url] = summary
    for target, left, right in _official_requisition_pairs(jobs):
        urls = [str(row.get("job_url") or "") for row in (left, right)]
        if not all(urls) or urls[0] == urls[1] or any(url in by_url for url in urls):
            continue
        conflicts = _material_metadata_conflicts(left, right)
        group_id = hashlib.sha256("\0".join([target, *urls]).encode("utf-8")).hexdigest()[:20]
        summary = {
            "group_id": f"official-requisition:{group_id}",
            "status": "possible_duplicate_conflicting_metadata" if conflicts else "verified_requisition_shared_quota",
            "source_job_urls": urls,
            "direct_posting_url": left.get("apply_url"),
            "direct_posting_urls": [left.get("apply_url"), right.get("apply_url")],
            "matching_requisition": target,
            "conflicting_fields": conflicts,
        }
        for url in urls:
            by_url[url] = summary
    return by_url


def _source_record(job: Mapping[str, Any]) -> Mapping[str, Any]:
    value = job.get("sourceRecord") or job.get("source_record")
    return value if isinstance(value, Mapping) else {}


def _source_geo(job: Mapping[str, Any]) -> tuple[float, float, str] | None:
    # Provider-supplied coordinates are corroboration only, never inferred.
    row = _source_record(job)
    if not _text(row.get("id")) or _text(row.get("id")) != _text(job.get("source_job_id")):
        return None
    place = row.get("location")
    if not isinstance(place, Mapping):
        return None
    city, country = _locality(job)
    if _CITY_ALIASES.get(_key(place.get("city")), _key(place.get("city"))) != city:
        return None
    raw_country = _key(place.get("country_code"))
    if not country or _COUNTRY_ALIASES.get(raw_country, raw_country) != country:
        return None
    state = _key(place.get("state_code"))
    if not state:
        return None
    try:
        lat = float(place["latitude"])
        lon = float(place["longitude"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon, state


def _nearby_source_locations(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    a, b = _source_geo(left), _source_geo(right)
    if a is None or b is None or a[2] != b[2]:
        return False
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    distance = 2 * 6371 * math.asin(min(1.0, math.sqrt(
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )))
    return distance <= 15


def _official_employer_target(job: Mapping[str, Any]) -> str | None:
    target = _direct_posting_target(job)
    url = _url(job.get("apply_url"))
    # Corroborate career host against the provider's recorded employer domain.
    raw = job.get("companyWebsite") or job.get("company_website")
    company = _source_record(job).get("company")
    if not raw and isinstance(company, Mapping):
        raw = company.get("website_domain")
    if not raw:
        return None
    website = _url(raw if "://" in str(raw) else "https://" + str(raw))
    if target and url and website and _domain_is(url.hostname.casefold(), website.hostname.casefold()):
        return target
    return None


def _site_copy_body(job: Mapping[str, Any]) -> str:
    # Preserve word boundaries: stripping all whitespace equates distinct
    # requirements such as "No SQL" and "NoSQL". Normalize only layout
    # whitespace and the decorative colon/spacing around explicit bullets.
    body = _BULLET_HEADING_COLON.sub("", _key(job.get("description")))
    body = re.sub(r"\s*([\u2022\u2023\u25cf\u25e6\u2043])\s*", r" \1 ", body).strip()
    if len(_SPACE.sub("", body)) < 300:
        return ""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _shared_workplace_quote(left: Mapping[str, Any], right: Mapping[str, Any]) -> str | None:
    cities = {_locality(left)[0], _locality(right)[0]}
    if len(cities) != 2 or not all(cities):
        return None
    found: list[str] = []
    for job in (left, right):
        body = _text(job.get("description"))
        anchors = list(_TEAM_SITE.finditer(body))
        if len(anchors) != 1:
            return None
        match = anchors[0]
        city = next((name for name in sorted(cities) if re.match(re.escape(name) + r"(?![\w-])", body[match.end():], re.I)), None)
        if city is None:
            return None
        other = next(iter(cities - {city}))
        other_names = {other} | {name for name, canonical in _CITY_ALIASES.items() if canonical == other}
        # Preserve alternatives and multi-office listings. In this pattern the
        # other city and its known aliases must be absent, even as a non-site mention.
        if any(re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", body, re.I) for name in other_names):
            return None
        suffix = body[match.end() + len(city):]
        # A second location can follow conjunctions and common German
        # alternative markers ("bzw.", "wahlweise"), not just "oder".
        # Leave ordinary prose such as "und gestalte die Zukunft" intact.
        if re.match(
            r"\s*(?:[/,&;(]|(?:[-–—]\s*)?(?:oder|or|and|bzw|beziehungsweise|"
            r"sowie|alternativ|wahlweise|alternatively|also)\b|"
            r"as\s+well\s+as\b|und\s+(?:in|bei|am|auch|alternativ|wahlweise)\b)",
            suffix,
            re.I,
        ) or re.match(r"\s+und\s+[A-ZÄÖÜ]", suffix):
            return None
        found.append(body[match.start():match.end() + len(city)])
    return found[0] if _key(found[0]) == _key(found[1]) else None


def _site_copy_pair(left: Mapping[str, Any], right: Mapping[str, Any]) -> tuple[str, str] | None:
    # Same aggregator, one direct brand-backed requisition and one board
    # mirror. Source coordinates establish the regional label discrepancy,
    # and identical role-specific workplace wording establishes the actual site.
    if {_key(left.get("source_provider")), _key(right.get("source_provider"))} != {"workingstudentjobs"}:
        return None
    if not _same_legal_company(left, right):
        return None
    a_city, a_country = _locality(left)
    b_city, b_country = _locality(right)
    if not a_country or a_country != b_country or not a_city or not b_city or a_city == b_city:
        return None
    if not _compatible_mode(left, right) or not _nearby_source_locations(left, right):
        return None
    if any(_key(left.get(field)) != _key(right.get(field)) for field in ("contract_type", "experience_level")):
        return None
    if not _compatible_material_metadata(left, right):
        return None
    a, b = _official_employer_target(left), _official_employer_target(right)
    if bool(a) == bool(b):
        return None
    mirror = right if a else left
    mirror_target = posting_target(mirror.get("apply_url"))
    if not mirror_target or not mirror_target.startswith(("linkedin:job:", "indeed:job:")):
        return None
    quote = _shared_workplace_quote(left, right)
    return (a or b, quote) if quote else None


def consolidate_verified_postings(
    indexed_jobs: list[tuple[int, dict[str, Any]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return deterministic surviving normalized inputs and duplicate ledger rows."""
    # Copy to avoid changing caller's raw inputs or standalone dedupe contract.
    items = [(i, dict(job)) for i, job in indexed_jobs]
    by_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for _, job in items:
        if _text(job.get("company_name")):
            by_title[_key(job.get("title") or job.get("job_title"))].append(job)
    for _, job in items:
        _attributed_employer(job, by_title.get(_key(job.get("title") or job.get("job_title")), []))

    groups: list[list[tuple[int, dict[str, Any]]]] = []
    # Target/title/body lookups are linear in row and source size. Pairwise
    # checks only occur among postings already sharing verified identity.
    seen: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    target_matches: dict[int, str] = {}
    for index, job in items:
        keys = _target_keys(job)
        title = _key(job.get("title") or job.get("job_title"))
        body = _desc_key(job)
        provider = _key(job.get("source_provider"))
        candidates = sorted({group for target in keys for group in seen.get((target, title, body), [])}) if provider and title and body else []
        selected = None
        for group_index in candidates:
            members = groups[group_index]
            # All members need compatible source metadata; a blank employer
            # cannot bridge two conflicting named employers.
            if not all(_company_compatible(job, member) and _compatible_locality(job, member) and _compatible_mode(job, member) for _, member in members):
                continue
            shared = sorted(keys.intersection(set.intersection(*(_target_keys(member) for _, member in members))))
            providers = {_key(member.get("source_provider")) for _, member in members}
            if not shared or not any(p and p != provider for p in providers):
                continue
            selected = group_index
            target_matches[group_index] = shared[0]
            break
        if selected is None:
            selected = len(groups)
            groups.append([])
        groups[selected].append((index, job))
        if provider and title and body:
            for target in keys:
                group_ids = seen[(target, title, body)]
                if selected not in group_ids:
                    group_ids.append(selected)

    # Second pass only for unambiguous one-to-one, exact-copy singleton pairs.
    # Their shared quota is explicitly provisional, not verified same-ID.
    # Keep both original identities in the ledger and prefer the direct link.
    exact_buckets: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for gi, group in enumerate(groups):
        if len(group) != 1:
            continue
        job = group[0][1]
        key = (_company_legal_name(job), _key(job.get("title") or job.get("job_title")), _exact_copy_body(job))
        if all(key):
            exact_buckets[key].append(gi)
    probable_groups: dict[int, str] = {}
    site_groups: dict[int, tuple[str, str]] = {}
    absorbed: set[int] = set()
    for group_ids in exact_buckets.values():
        if len(group_ids) != 2:
            continue
        a, b = group_ids
        target = _exact_copy_pair(groups[a][0][1], groups[b][0][1])
        if target is None:
            continue
        groups[a].extend(groups[b])
        probable_groups[a] = target
        absorbed.add(b)

    site_buckets: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for gi, group in enumerate(groups):
        if gi in absorbed or len(group) != 1:
            continue
        job = group[0][1]
        key = (_company_legal_name(job), _key(job.get("title") or job.get("job_title")), _site_copy_body(job))
        if all(key):
            site_buckets[key].append(gi)
    for group_ids in site_buckets.values():
        if len(group_ids) != 2:
            continue
        a, b = group_ids
        corroboration = _site_copy_pair(groups[a][0][1], groups[b][0][1])
        if corroboration is None:
            continue
        groups[a].extend(groups[b])
        probable_groups[a] = corroboration[0]
        site_groups[a] = corroboration
        absorbed.add(b)

    kept: list[tuple[int, dict[str, Any]]] = []
    excluded: list[dict[str, Any]] = []
    for group_index, group in enumerate(groups):
        if group_index in absorbed:
            continue
        probable = group_index in probable_groups
        rep_index, rep = max(group, key=lambda member: (bool(probable and _direct_posting_target(member[1])), _representative_score(member[1]), -member[0]))
        # Never lose an observed applicant lower bound by choosing a mirror
        # without counts. The source URL remains explicit for auditability.
        observed = [(j.get("applications_count_lower_bound"), j) for _, j in group if isinstance(j.get("applications_count_lower_bound"), int)]
        if observed:
            lower_bound, donor = max(observed, key=lambda pair: pair[0])
            if lower_bound > (rep.get("applications_count_lower_bound") or -1):
                rep["applications_count_lower_bound"] = lower_bound
                rep["applications_count_bound_source_url"] = donor.get("applications_count_bound_source_url") or donor.get("job_url")
        # A verified common target/body/locality and mutually compatible names
        # prove the same employer even if the dated representative lacks it.
        if len(group) > 1 and not _text(rep.get("company_name")):
            donor = next((member for _, member in group if _text(member.get("company_name"))), None)
            if donor is not None:
                rep["company_name"] = donor["company_name"]
                rep["company_name_attribution"] = {
                    "source": "verified_same_requisition_named_provider",
                    "matching_target": target_matches[group_index],
                    "donor_job_url": donor.get("job_url"),
                }
        if group_index in site_groups:
            rep["dedupe_workplace_source_quote"] = site_groups[group_index][1]
        kept.append((rep_index, rep))
        for index, duplicate in group:
            if index != rep_index:
                excluded.append({
                    **duplicate,
                    "input_index": index,
                    "dedupe_reason": "near_duplicate_job_posting",
                    "dedupe_match_kind": (
                        "corroborated_same_provider_workplace_copy" if group_index in site_groups else
                        "corroborated_cross_provider_exact_copy" if probable else "verified_cross_provider_target"
                    ),
                    **({"dedupe_workplace_source_quote": site_groups[group_index][1]} if group_index in site_groups else {}),
                    "dedupe_matching_target": probable_groups[group_index] if probable else target_matches[group_index],
                    "duplicate_of_job_url": rep.get("job_url"),
                    "duplicate_of_run_job_id": rep.get("run_job_id"),
                })
    kept.sort(key=lambda member: member[0])
    return [job for _, job in kept], sorted(excluded, key=lambda entry: int(entry["input_index"]))
