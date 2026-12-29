"""Conservative, source-wording-preserving language requirement helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

_ALIASES = {
    "german": ("german", "deutsch", "allemand"),
    "english": ("english", "englisch", "anglais"),
    "spanish": ("spanish", "spanisch", "español", "espagnol"),
    "french": ("french", "französisch", "francais", "français"),
    "vietnamese": ("vietnamese", "vietnamesisch", "tiếng việt"),
    "italian": ("italian", "italienisch", "italiano"),
    "mandarin": ("mandarin", "mandarin chinese", "mandarin-chinesisch"),
    "chinese": ("chinese", "chinesisch"),
    "dutch": ("dutch", "niederländisch", "holländisch"),
    "polish": ("polish", "polnisch"),
    "turkish": ("turkish", "türkisch"),
    "portuguese": ("portuguese", "portugiesisch"),
    "russian": ("russian", "russisch"),
    "arabic": ("arabic", "arabisch"),
    "japanese": ("japanese", "japanisch"),
    "korean": ("korean", "koreanisch"),
}
_ALIAS_TO_NAME = {alias: name.capitalize() for name, aliases in _ALIASES.items() for alias in aliases}


def canonical_language_name(value: Any) -> str:
    """Normalize known localized names without merging distinct languages."""
    text = " ".join(str(value or "").split())
    return _ALIAS_TO_NAME.get(text.casefold(), text)


def _language_expression(language: str) -> str:
    aliases = _ALIASES.get(canonical_language_name(language).casefold(), (language,))
    alternatives = "|".join(re.escape(alias) for alias in sorted(aliases, key=len, reverse=True))
    return rf"(?<!\w)(?:{alternatives})(?:kenntnis(?:se[n]?)?|sprachkenntnis(?:se[n]?)?|sprachig\w*|e[rnms]?|er)?(?!\w)"


def _wording(evidence: Any) -> list[str]:
    if isinstance(evidence, str):
        return [evidence]
    if isinstance(evidence, Sequence):
        return [str(item.get("text") or "") if isinstance(item, Mapping) else str(item) for item in evidence]
    return []


_QUALITATIVE_PATTERNS = (
    ("native", r"\b(?:native(?:\s+(?:speaker|level))?|mother\s+tongue|muttersprach\w*)\b"),
    ("business_fluent", r"\b(?:business\s+(?:fluen\w*|proficien\w*)|verhandlungssicher\w*)\b"),
    ("fluent", r"\b(?:fluen\w*|flie[ßs]end\w*|flie[sß]{2}end\w*)\b"),
    ("very_good", r"\b(?:sehr\s+gut\w*|very\s+good|excellent|advanced)\b"),
    ("confident", r"\b(?:sicher\w*|confident\w*|strong(?!\s+advantage)|proficien\w*|professional\w*)\b"),
    ("good", r"\b(?:gut\w*|good)\b"),
    ("basic", r"\b(?:grundkenntnisse|grundlegende?\w*|basiskenntnisse|basic|elementary)\b"),
)
_QUALITATIVE_RANK = {name: 7 - i for i, (name, _) in enumerate(_QUALITATIVE_PATTERNS)}


def language_mentioned(text: str, language: str) -> bool:
    return bool(language and re.search(_language_expression(language), text, re.I))


def _mentioned_languages(text: str) -> set[str]:
    return {name for name in _ALIASES if re.search(_language_expression(name), text, re.I)}


def multiple_languages_mentioned(text: str) -> bool:
    return len(_mentioned_languages(text)) > 1


def _coordinated_language_quote(text: str, language: str) -> bool:
    lang = _language_expression(language)
    connector = r"\s*-?\s*(?:and|or|und|oder|sowie|and\s*/\s*or|und\s*/\s*oder)\s+"
    return any(re.search(rf"{lang}{connector}{other}|{other}{connector}{lang}", text, re.I)
               for name in _mentioned_languages(text) if name != canonical_language_name(language).casefold()
               for other in [_language_expression(name)])


def explicit_language_level(evidence: Any, language: str, level: str) -> bool:
    """Verify a CEFR level is stated for this language, not an unrelated one."""
    lang = _language_expression(language)
    explicit = rf"(?<!\w){re.escape(level)}(?!\w)"
    for quote in _wording(evidence):
        if not (re.search(lang, quote, re.I) and re.search(explicit, quote, re.I)):
            continue
        # Adjacent attestation, e.g. German B2, English at C1 level, Deutschkenntnisse auf C1-Niveau.
        if re.search(rf"{lang}\s*[:(-]?\s*(?:(?:auf|at|mindestens|at\s+least|minimum|level|Niveau)\s+)*{explicit}|{explicit}\s*[- ]?(?:Niveau|level)?\s*(?:in\s+)?{lang}", quote, re.I):
            return True
        if len(_mentioned_languages(quote)) <= 1:
            return True
        levels = {x.casefold() for x in re.findall(r"(?<!\w)[ABC][12](?!\w)", quote, re.I)}
        if len(levels) == 1 and _coordinated_language_quote(quote, language):
            return True
    return False


def qualitative_language_level(evidence: Any, language: str) -> str:
    """Return quoted qualitative proficiency, never invent a CEFR level.

    A single shared qualifier can apply to coordinated languages. Where multiple
    qualifiers occur, use a directly adjacent qualifier or leave it unspecified.
    """
    if not language:
        return "unspecified"
    lang = _language_expression(language)
    levels: list[str] = []
    for quote in _wording(evidence):
        if not re.search(lang, quote, re.I):
            continue
        matches = [(name, pattern) for name, pattern in _QUALITATIVE_PATTERNS if re.search(pattern, quote, re.I)]
        # Prefer specific phrases over their contained generic fallback (very good/good).
        direct = [name for name, pattern in matches if re.search(
            rf"(?:{pattern})[\s\-]*(?:in\s+)?{lang}|{lang}[\s\-:,()]*(?:{pattern})", quote, re.I
        )]
        if direct:
            levels.extend(direct)
        elif matches:
            strongest = matches[0][0]
            # Shared modifier on e.g. 'Fließende Deutsch- und Englischkenntnisse',
            # but not 'Fluent English; German is a plus'.
            shared = len(_mentioned_languages(quote)) <= 1 or _coordinated_language_quote(quote, language)
            if shared and (len(matches) == 1 or (strongest == "very_good" and all(n in {"very_good", "good"} for n, _ in matches))):
                levels.append(strongest)
    return max(levels, key=lambda value: _QUALITATIVE_RANK[value], default="unspecified")


def language_alternative_group(requirements: list[dict[str, Any]]) -> list[tuple[int, ...]]:
    """Identify alternative-language records with one shared, explicit OR quote."""
    groups: dict[tuple[str, str], list[int]] = {}
    for index, requirement in enumerate(requirements):
        for quote in _wording(requirement.get("evidence")):
            groups.setdefault((str(requirement.get("requirement_type")), quote), []).append(index)
    result: list[tuple[int, ...]] = []
    for (_, quote), indices in groups.items():
        indices = sorted(set(indices))
        # Do not flatten a mixed group such as A or B and C into one OR.
        if len(indices) != 2:
            continue
        languages = [_language_expression(str(requirements[index].get("language"))) for index in indices]
        if any(re.search(rf"{left}\s*-?\s*(?:(?:and|und)\s*/\s*)?(?:or|oder)\s+{right}", quote, re.I)
               for left in languages for right in languages if left != right):
            result.append(tuple(indices))
    return result


def school_subject_evidence_only(evidence: Any) -> bool:
    """School marks in English are not a spoken-language requirement."""
    quotes = _wording(evidence)
    return bool(quotes) and all(
        re.search(r"(?:schulisch\w*\s+leistung\w*|schulnot\w*|good\s+school\s+performance|school\s+grades?|grades?\s+in)", quote, re.I)
        and not re.search(r"(?:sprachkenntnisse|deutschkenntnisse|englischkenntnisse|language\s+skills|spoken|written|\b[abc][12]\b)", quote, re.I)
        for quote in quotes
    )


def is_language_skill_fragment(value: str, language_requirements: Sequence[Mapping[str, Any]]) -> bool:
    """Remove language-only fragments when the same fact has a language record.

    Keep technical phrases containing a language name incidentally (e.g. English
    localization tooling); match bare language or explicit proficiency wording.
    """
    text = " ".join(value.split())
    if not language_requirements:
        return False
    if re.fullmatch(r"(?:ihre|deine|your)\s+(?:deutsch|englisch|german|english)", text, re.I):
        return any(language_mentioned(text, str(req.get("language") or "")) for req in language_requirements)
    if text.casefold() in {"schrift", "in schrift", "in wort", "wort und schrift", "written", "spoken"}:
        return any(text.casefold() in q.casefold() for r in language_requirements for q in _wording(r.get("evidence")))
    for requirement in language_requirements:
        language = str(requirement.get("language") or "")
        if not language:
            continue
        lang = _language_expression(language)
        if re.fullmatch(lang, text, re.I):
            return True
        if not re.search(lang, text, re.I):
            continue
        if qualitative_language_level(text, language) != "unspecified" or re.search(
            r"(?:kenntnisse|proficien\w*|fluenc\w*|language\s+skills|\b[abc][12]\b|in\s+wort|written|spoken|oral|sprachkenntnisse)", text, re.I
        ):
            return True
    return False
