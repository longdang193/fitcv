"""Deterministic myCVs presentation of plain, evidence-backed Composer content."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Annotated, Any, TypeVar
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

TEMPLATE_CONTRACT_VERSION = "mycvs-sourced-v1.4"

RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Content(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Selection(_Content):
    source_ref: RequiredText


class _Education(_Selection):
    include_thesis: bool = False
    subjects: list[RequiredText] = Field(default_factory=list)
    include_gpa: bool = False


class _Experience(_Selection):
    clarifier: str = ""
    context: str = ""
    bullets: list[RequiredText] = Field(default_factory=list)


class _Project(_Selection):
    keywords: list[RequiredText] = Field(default_factory=list)
    problem: str = ""
    bullets: list[RequiredText] = Field(default_factory=list)


class _Certificate(_Selection):
    focus: str = ""


class _Skills(_Content):
    business: list[RequiredText] = Field(default_factory=list)
    programming: list[RequiredText] = Field(default_factory=list)
    tools: list[RequiredText] = Field(default_factory=list)


class CvTemplateContent(_Content):
    """The Composer selects existing records and writes only editable narrative."""

    summary: str | None = None
    education: list[_Education] = Field(default_factory=list)
    experience: list[_Experience] = Field(default_factory=list)
    projects: list[_Project] = Field(default_factory=list)
    certificates: list[_Certificate] = Field(default_factory=list)
    skills: _Skills = Field(default_factory=_Skills)


_INLINE_MARKUP = re.compile(r"([\\`*_[\]~|])")
_BLOCK_MARKUP = re.compile(r"^(?:#+(?=\s|$)|-{3,}|[:\-+](?=\s|$)|[0-9]+[.)](?=\s|$))")
_PROFILE_URL_HOST = re.compile(r"^(?:[\w-]+\.)+[\w-]+(?=[:/?#]|$)", re.UNICODE)
_EMAIL = re.compile(r"[^\s<>()\[\]@,;:/]+@[^\s<>()\[\]@,;:/]+")


def _line(value: Any) -> str:
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", value).split()) if isinstance(value, str) else ""


def _plain(value: Any) -> str:
    # Content is text, never an escape hatch for headings, links or raw HTML.
    text = _INLINE_MARKUP.sub(r"\\\1", html.escape(_line(value), quote=False))
    return _BLOCK_MARKUP.sub(lambda match: re.sub(r"([^0-9])", r"\\\1", match[0]), text)


def _items(values: Sequence[str], limit: int | None = None) -> list[str]:
    result: dict[str, str] = {}
    for value in values:
        text = _line(value)
        if text:
            result.setdefault(text.casefold(), _plain(text))
    selected = list(result.values())
    return selected if limit is None else selected[:limit]


def _profile_value(profile: Mapping[str, Any], key: str) -> str:
    contact = profile.get("contact")
    return _line(profile.get(key)) or (_line(contact.get(key)) if isinstance(contact, Mapping) else "")


def _web_url(value: Any, *, allow_bare: bool = False) -> str:
    if not isinstance(value, str) or re.search(r"[\s\x00-\x1f\x7f\\]", value.strip()):
        return ""
    url = value.strip()
    if allow_bare and _PROFILE_URL_HOST.match(url):
        url = f"https://{url}"
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return ""
        # Accessing port also rejects malformed netlocs with an illegal port.
        _ = parts.port
    except ValueError:
        return ""
    # Unsafe characters for an inline Markdown/HTML link destination are encoded.
    return quote(url, safe=":/?#[]@!$&'+,;=%-._~")


def _link(label: str, url: str) -> str:
    return f"[{_plain(label)}]({url})"


def _icon(name: str) -> str:
    return f'<span class="iconify" data-icon="{name}"></span>'


def _contact_blocks(profile: Mapping[str, Any]) -> list[str]:
    primary: list[str] = []
    secondary: list[str] = []
    email = _profile_value(profile, "email")
    if _EMAIL.fullmatch(email):
        primary.append(f'{_icon("tabler:mail")} {_link(email, "mailto:" + quote(email, safe="@.+-_"))}')
    phone = _profile_value(profile, "phone")
    digits = re.sub(r"[^0-9]", "", phone)
    if digits:
        target = ("+" if phone.startswith("+") else "") + digits
        primary.append(f'{_icon("tabler:phone")} {_link(phone, "tel:" + target)}')
    linkedin = _web_url(_profile_value(profile, "linkedin"), allow_bare=True)
    if linkedin:
        label = re.sub(r"^https?://(?:www\.)?", "", linkedin).rstrip("/")
        primary.append(f'{_icon("tabler:brand-linkedin")} {_link(label, linkedin)}')
    portfolio = next((
        url for key in ("github", "portfolio", "website")
        if (url := _web_url(_profile_value(profile, key), allow_bare=True))
    ), "")
    if portfolio:
        label = re.sub(r"^https?://(?:www\.)?", "", portfolio).rstrip("/")
        secondary.append(f'{_icon("tabler:brand-github")} {_link(label, portfolio)}')
    location = _profile_value(profile, "location")
    if location:
        secondary.append(f'{_icon("ic:outline-location-on")} {_plain(location)}')
    return ["\n  : ".join(block) for block in (primary, secondary) if block]


def _profile_records(profile: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    records = profile.get(key)
    if not isinstance(records, (list, tuple)):
        return []
    return [record for record in records if isinstance(record, Mapping)]


# Composer field -> (profile collection aliases, explicit name/title fields, heading)
_SOURCE_SECTIONS = {
    "education": (("education",), ("degree", "credential", "field", "field_of_study"), "Education"),
    "experience": (("experiences", "experience"), ("role", "title", "position"), "Experience"),
    "projects": (("projects",), ("name", "title"), "Projects"),
    "certificates": (("certifications", "certificates"), ("name", "title"), "Certificates"),
}
_SelectionT = TypeVar("_SelectionT", bound=_Selection)


def _first_text(record: Mapping[str, Any], *keys: str) -> str:
    return next((value for key in keys if (value := _line(record.get(key)))), "")


def _record_topics(record: Mapping[str, Any], *, certificate: bool) -> list[str]:
    """Only record-local course/focus facts, never inferred skills or the record title."""
    keys = ("focus_topics", "focus") if certificate else ("subjects", "courses", "coursework", "relevant_subjects")
    values: list[str] = []
    for key in keys:
        raw = record.get(key)
        candidates = raw if isinstance(raw, (list, tuple)) else [raw]
        for candidate in candidates:
            if isinstance(candidate, Mapping):
                candidate = _first_text(candidate, "name", "title", "text")
            if text := _line(candidate):
                values.append(text)
    if certificate:
        detail = _first_text(record, "details", "description")
        if match := re.match(r"^Focus\s*:\s*(.+)$", detail, re.IGNORECASE):
            values.extend(re.split(r"[,;]", match.group(1)))
    for evidence in record.get("evidence") or []:
        if not isinstance(evidence, Mapping) or _line(evidence.get("kind")).casefold() not in {"course", "seminar"}:
            continue
        if text := _first_text(evidence, "title", "text"):
            values.append(text)
    unique = {_line(value).casefold(): _line(value) for value in values if _line(value)}
    return list(unique.values())


def _select_record_topics(requested: Sequence[str], available: Sequence[str], limit: int) -> list[str]:
    lookup = {_line(value).casefold(): value for value in available}
    chosen: list[str] = []
    for value in requested:
        canonical = lookup.get(_line(value).casefold())
        if canonical and canonical not in chosen:
            chosen.append(canonical)
    return _items(chosen, limit)


def _certificate_topics(requested: str, record: Mapping[str, Any]) -> list[str]:
    available = _record_topics(record, certificate=True)
    # First try the exact recorded subject; preserve titles containing conjunctions.
    candidates = [requested] if _line(requested).casefold() in {v.casefold() for v in available} else re.split(r"\s*[,;]\s*|\s+(?:and|und)\s+", requested, flags=re.IGNORECASE)
    return _select_record_topics(candidates, available, 6)


def _neutral_summary(value: Any) -> str:
    # German gendered degree-status nouns are not profile facts. Preserve the
    # rest of the narrative and use neutral course-status language at the start.
    text = _line(value)
    text = re.sub(r"^M\.\s*Sc\.\s*(?:-\s*Student(?:in)?|Studentin)\b", "M.Sc.-Studium", text)
    text = re.sub(r"^Masterstudent(?:in)?\b", "Masterstudium", text)
    text = re.sub(r"^(M\.Sc\.-Studium|Masterstudium)\s+der\b", r"\1 in", text, flags=re.IGNORECASE)
    return text


def _start_key(record: Mapping[str, Any]) -> tuple[int, int, int]:
    value = _source_date(record.get("start")) or _source_date(record.get("start_date")) or _first_text(record, "date_range")
    match = re.match(r"^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?", value)
    return (int(match[1]), int(match[2] or 0), int(match[3] or 0)) if match else (0, 0, 0)


def _source_date(value: Any) -> str:
    if isinstance(value, date):
        return value.isoformat()[:10]
    if type(value) is int and 1900 <= value <= 2200:
        return str(value)
    return _line(value)


def _date_range(record: Mapping[str, Any]) -> str:
    start = _source_date(record.get("start")) or _source_date(record.get("start_date"))
    end = _source_date(record.get("end")) or _source_date(record.get("end_date"))
    return " – ".join(dict.fromkeys(value for value in (start, end) if value)) or _first_text(record, "date_range")


_PROJECT_DATE = r"(?:19|20)[0-9]{2}(?:-(?:0[1-9]|1[0-2])(?:-[0-9]{2})?)?"
_PROJECT_DURATION_DATES = re.compile(
    rf"(?P<start>{_PROJECT_DATE})(?:(?:\s*[-\u2013\u2014]\s*|\s+to\s+)"
    rf"(?P<end>{_PROJECT_DATE}|present))?",
    re.IGNORECASE,
)


def _legacy_project_dates(duration: str) -> str:
    """Keep recorded calendar dates, not elapsed times containing a year-like number."""
    match = _PROJECT_DURATION_DATES.fullmatch(duration)
    if not match:
        return ""
    for value in (match["start"], match["end"]):
        if value and len(value) == 10:
            try:
                date.fromisoformat(value)
            except ValueError:
                return ""
    return duration


class CvSourceCatalog:
    """Profile-local references. Never accept names or URLs from Composer output."""

    def __init__(self, profile: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> None:
        composition = ((config or {}).get("cv") or {}).get("composition") or {}
        setting_keys = {
            "summary": "summary", "education": "education", "experience": "experience",
            "projects": "projects", "certificates": "certifications", "skills": "skills", "languages": "languages",
        }
        self.disabled = {
            section for section, key in setting_keys.items()
            if isinstance(composition.get(key), Mapping) and composition[key].get("enabled") is False
        }
        self.records: dict[str, dict[str, Mapping[str, Any]]] = {}
        for section, (keys, title_keys, _) in _SOURCE_SECTIONS.items():
            if section in self.disabled:
                self.records[section] = {}
                continue
            rows = next((items for key in keys if (items := _profile_records(profile, key))), [])
            # References need only be stable for this profile revision, which is hashed
            # by the workflow. No persisted IDs or migration are needed.
            self.records[section] = {
                f"{section}-{index}": row for index, row in enumerate(rows, 1)
                if _first_text(row, *title_keys)
            }

    def prompt_profile(self, profile: Mapping[str, Any]) -> dict[str, Any]:
        # Emit a single canonical collection with selectable references per enabled section.
        excluded = {key for keys, _, _ in _SOURCE_SECTIONS.values() for key in keys}
        excluded.update(self.disabled.intersection({"skills", "languages"}))
        return {
            **{key: value for key, value in profile.items() if key not in excluded},
            **{
                _SOURCE_SECTIONS[section][0][0]: [
                    {**record, "cv_ref": ref} for ref, record in records.items()
                ]
                for section, records in self.records.items() if section not in self.disabled
            },
        }

    def minimum(self, section: str) -> int:
        return min(2, len(self.records[section]))

    def selection_minimums(self) -> dict[str, int]:
        return {section: self.minimum(section) for section in self.records}

    def section_policy(self) -> dict[str, Any]:
        return {
            "record_minimums": self.selection_minimums(),
            "disabled_sections": sorted(self.disabled),
            "certificate_allowed_focus_topics": [
                {"certificate": self.title("certificates", record),
                 "allowed_topics": _record_topics(record, certificate=True)}
                for record in self.records["certificates"].values()
            ],
        }

    def rendered_language_labels(self, profile: Mapping[str, Any]) -> list[str]:
        """Return the exact policy-owned labels rendered into the language block."""
        return [] if "languages" in self.disabled else _languages(profile)

    def applicable_headings(self, required: list[str]) -> list[str]:
        record_headings = {spec[2] for spec in _SOURCE_SECTIONS.values()}
        required_records = [spec[2] for section, spec in _SOURCE_SECTIONS.items() if self.minimum(section)]
        return [
            *(["Summary"] if "summary" not in self.disabled else []),
            *required_records,
            *(heading for heading in required if heading != "Summary" and heading not in record_headings
              and heading.lower() not in self.disabled),
        ]

    def selection_errors(self, content: CvTemplateContent) -> list[str]:
        return [
            "unknown_cv_source_ref:" + section for section, records in self.records.items()
            if section not in self.disabled and any(item.source_ref not in records for item in getattr(content, section))
        ]

    def selected(
        self, section: str, items: Sequence[_SelectionT], row_type: type[_SelectionT], limit: int | None = None,
    ) -> list[tuple[_SelectionT, Mapping[str, Any]]]:
        if section in self.disabled:
            return []
        records = self.records[section]
        selected: dict[str, tuple[_SelectionT, Mapping[str, Any]]] = {}
        for item in items:
            ref = item.source_ref
            if ref not in records:
                raise ValueError(f"unknown_cv_source_ref:{section}")
            selected.setdefault(ref, (item, records[ref]))
        # Prefer the Composer's chosen order. Fill only missing required rows with
        # actual profile records, without inventing bullets or paying for a rewrite.
        remaining = self.minimum(section) - len(selected)
        if remaining > 0:
            for ref, record in records.items():
                if ref in selected:
                    continue
                selected[ref] = (row_type(source_ref=ref), record)
                remaining -= 1
                if remaining == 0:
                    break
        return list(selected.values())[:limit]

    def title(self, section: str, record: Mapping[str, Any]) -> str:
        return _first_text(record, *_SOURCE_SECTIONS[section][1])


_LANGUAGE_ORDER = {
    "en": 0, "english": 0,
    "de": 1, "german": 1, "deutsch": 1,
    "vi": 2, "vietnamese": 2, "tiếng việt": 2,
}


def _language_order(record: Mapping[str, Any]) -> int:
    locale = _line(record.get("id")).lower().replace("_", "-").split("-", 1)[0]
    name = _line(record.get("name") or record.get("language")).casefold()
    return _LANGUAGE_ORDER.get(locale, _LANGUAGE_ORDER.get(name, 3))


def _languages(profile: Mapping[str, Any]) -> list[str]:
    labels: list[str] = []
    # Defined display vocabulary, applied only to recorded proficiency.
    display_levels = {("english", "c1"): "fluent", ("german", "b1"): "intermediate", ("deutsch", "b1"): "intermediate"}
    for record in sorted(_profile_records(profile, "languages"), key=_language_order):
        name = _line(record.get("name") or record.get("language"))
        if not name:
            continue
        level = _line(record.get("level") or record.get("proficiency"))
        if record.get("native") is True or level.casefold() == "native":
            level = "native"
        if not level:
            skills = {_line(record.get(skill)) for skill in ("read", "write", "speak")}
            if len(skills) == 1:
                level = next(iter(skills))
        level = display_levels.get((name.casefold(), level.casefold()), level)
        if level.casefold() in {"fluent", "intermediate", "native"}:
            level = level.casefold()
        labels.append(f"{name} ({level})" if level else name)
    return _items(labels)


def _entry(title: str, *rows: str, paragraphs: Sequence[str] = (), bullets: Sequence[str] = ()) -> str:
    lines = [f"**{title}**"]
    lines.extend(f"  : **{row}**" for row in rows if row)
    body = [paragraph for paragraph in paragraphs if paragraph]
    if body:
        # Preserve separate education details in the Pandoc/HTML rendering.
        lines.extend(["", "  \n".join(body)])
    selected = _items(bullets, 3)
    if selected:
        lines.extend(["", *(f"- {bullet}" for bullet in selected)])
    return "\n".join(lines)


def _location(organization: str, location: str) -> str:
    return ", ".join(part for value in (organization, location) if (part := _plain(value)))


def render_cv_template(
    content: CvTemplateContent, profile: Mapping[str, Any], *, catalog: CvSourceCatalog | None = None,
) -> str:
    """Write the canonical artifact from typed content and trusted profile facts."""
    name = _profile_value(profile, "name")
    if not name:
        raise ValueError("the candidate profile must supply a name")
    catalog = catalog if catalog is not None else CvSourceCatalog(profile)
    blocks = [f"# {_plain(name)}", *_contact_blocks(profile)]
    if "summary" not in catalog.disabled:
        blocks.extend(["## Summary", _plain(_neutral_summary(content.summary))])

    def section(heading: str, rows: list[str]) -> None:
        if rows:
            blocks.extend([f"## {heading}", *rows])

    education: list[str] = []
    for item, record in catalog.selected("education", content.education, _Education):
        degree = catalog.title("education", record)
        field = _first_text(record, "field", "field_of_study")
        if field and field.casefold() not in degree.casefold():
            degree += f" in {field}"
        degree = re.sub(r"^master of science\b", "M. Sc.", degree, flags=re.IGNORECASE)
        subjects = _select_record_topics(item.subjects, _record_topics(record, certificate=False), 5)
        thesis = _first_text(record, "thesis", "thesis_title") if item.include_thesis else ""
        gpa_value = record.get("gpa")
        gpa = _line(str(gpa_value)) if item.include_gpa and type(gpa_value) in (str, int, float) else ""
        education.append(_entry(
            _plain(degree), _location(_first_text(record, "institution", "university"), _first_text(record, "location")),
            _plain(_date_range(record)),
            paragraphs=(
                f"Thesis: {_plain(thesis)}" if thesis else "",
                f"Relevant subjects: {', '.join(subjects)}" if subjects else "",
                f"GPA: {_plain(gpa)}" if gpa else "",
            ),
        ))
    section("Education", education)

    experience: list[str] = []
    for item, record in sorted(
        catalog.selected("experience", content.experience, _Experience, 2),
        key=lambda pair: _start_key(pair[1]), reverse=True,
    ):
        title = _plain(catalog.title("experience", record))
        experience.append(_entry(
            title, _location(_first_text(record, "company", "organization"), _first_text(record, "location")),
            _plain(_date_range(record)), paragraphs=(_plain(item.context or item.clarifier),), bullets=item.bullets,
        ))
    section("Experience", experience)

    projects: list[str] = []
    for item, record in catalog.selected("projects", content.projects, _Project, 3):
        title = catalog.title("projects", record)
        url = _web_url(record.get("url")) or _web_url(record.get("link"))
        dates = _date_range(record) or _legacy_project_dates(_first_text(record, "duration"))
        projects.append(_entry(
            f'{_icon("tabler:brand-github")}: {_link(title, url)}' if url else _plain(title),
            ", ".join(_items(item.keywords, 3)), _plain(dates),
            paragraphs=(_plain(item.problem),), bullets=item.bullets,
        ))
    section("Projects", projects)

    certificates: list[str] = []
    for item, record in catalog.selected("certificates", content.certificates, _Certificate, 3):
        title = catalog.title("certificates", record)
        url = _web_url(record.get("url") or record.get("credential_url"))
        certificate_date = _source_date(record.get("date")) or _source_date(record.get("year"))
        certificates.append(_entry(
            _link(title, url) if url else _plain(title), _plain(_first_text(record, "issuer")), _plain(certificate_date),
            paragraphs=(f"Focus: {', '.join(topics)}" if (topics := _certificate_topics(item.focus, record)) else "",),
        ))
    section("Certificates", certificates)

    skills = [
        f"**{label}:** {', '.join(items)}"
        for label, items in (
            ("Business / Domain Knowledge", _items(content.skills.business)),
            ("Programming", _items(content.skills.programming)),
            ("Tools & Frameworks", _items(content.skills.tools)),
        )
        if items and "skills" not in catalog.disabled
    ]
    langs = catalog.rendered_language_labels(profile)
    if "skills" in catalog.disabled:
        section("Languages", [", ".join(langs)] if langs else [])
    else:
        if langs:
            skills.append(f"**Languages:** {', '.join(langs)}")
        section("Skills", skills)
    return "\n\n".join(blocks) + "\n"
