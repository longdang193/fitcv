"""Deterministic myCVs presentation of plain, evidence-backed Composer content."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

TEMPLATE_CONTRACT_VERSION = "mycvs-structured-v1.2"

RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Content(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Education(_Content):
    degree: RequiredText
    institution: str = ""
    location: str = ""
    date_range: str = ""
    thesis: str = ""
    subjects: list[RequiredText] = Field(default_factory=list)
    gpa: str = ""


class _Experience(_Content):
    title: RequiredText
    clarifier: str = ""
    company: str = ""
    location: str = ""
    date_range: str = ""
    context: str = ""
    bullets: list[RequiredText] = Field(default_factory=list)


class _Project(_Content):
    name: RequiredText
    date_range: str = ""
    keywords: list[RequiredText] = Field(default_factory=list)
    problem: str = ""
    bullets: list[RequiredText] = Field(default_factory=list)


class _Certificate(_Content):
    name: RequiredText
    issuer: str = ""
    date: str = ""
    focus: str = ""


class _Skills(_Content):
    business: list[RequiredText] = Field(default_factory=list)
    programming: list[RequiredText] = Field(default_factory=list)
    tools: list[RequiredText] = Field(default_factory=list)


class CvTemplateContent(_Content):
    """The Composer's editable fields only; it cannot set identity, URLs or languages."""

    summary: RequiredText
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


def _project_or_certificate(
    name: str, records: Sequence[Mapping[str, Any]]
) -> tuple[str, str]:
    identity = _line(name).casefold()
    matched = [
        record for record in records if identity == _line(record.get("name") or record.get("title")).casefold()
    ]
    if len(matched) != 1:
        return name, ""
    record = matched[0]
    return _line(record.get("name") or record.get("title")), _web_url(record.get("url"))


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


def render_cv_template(content: CvTemplateContent, profile: Mapping[str, Any]) -> str:
    """Write the canonical artifact from typed content and trusted profile facts."""
    name = _profile_value(profile, "name")
    if not name:
        raise ValueError("the candidate profile must supply a name")
    blocks = [f"# {_plain(name)}", *_contact_blocks(profile), "## Summary", _plain(content.summary)]

    def section(heading: str, rows: list[str]) -> None:
        if rows:
            blocks.extend([f"## {heading}", *rows])

    education: list[str] = []
    for item in content.education:
        degree = re.sub(r"^master of science\b", "M. Sc.", _line(item.degree), flags=re.IGNORECASE)
        subjects = _items(item.subjects, 5)
        education.append(_entry(
            _plain(degree), _location(item.institution, item.location), _plain(item.date_range),
            paragraphs=(
                f"Thesis: {_plain(item.thesis)}" if _line(item.thesis) else "",
                f"Relevant subjects: {', '.join(subjects)}" if subjects else "",
                f"GPA: {_plain(item.gpa)}" if _line(item.gpa) else "",
            ),
        ))
    section("Education", education)

    experience: list[str] = []
    for item in content.experience[:2]:
        title = _plain(item.title)
        if _line(item.clarifier):
            title += f" — {_plain(item.clarifier)}"
        experience.append(_entry(
            title, _location(item.company, item.location), _plain(item.date_range),
            paragraphs=(_plain(item.context),), bullets=item.bullets,
        ))
    section("Experience", experience)

    projects: list[str] = []
    for item in content.projects[:3]:
        title, url = _project_or_certificate(item.name, _profile_records(profile, "projects"))
        projects.append(_entry(
            f'{_icon("tabler:brand-github")}: {_link(title, url)}' if url else _plain(title),
            ", ".join(_items(item.keywords, 3)), _plain(item.date_range),
            paragraphs=(_plain(item.problem),), bullets=item.bullets,
        ))
    section("Projects", projects)

    certificates: list[str] = []
    sources = _profile_records(profile, "certifications") or _profile_records(profile, "certificates")
    for item in content.certificates[:3]:
        title, url = _project_or_certificate(item.name, sources)
        certificates.append(_entry(
            _link(title, url) if url else _plain(title), _plain(item.issuer), _plain(item.date),
            paragraphs=(f"Focus: {_plain(item.focus)}" if _line(item.focus) else "",),
        ))
    section("Certificates", certificates)

    section("Skills", [
        f"**{label}:** {', '.join(items)}"
        for label, items in (
            ("Business / Domain Knowledge", _items(content.skills.business)),
            ("Programming", _items(content.skills.programming)),
            ("Tools & Frameworks", _items(content.skills.tools)),
            ("Languages", _languages(profile)),
        )
        if items
    ])
    return "\n\n".join(blocks) + "\n"
