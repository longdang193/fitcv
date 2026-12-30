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
    # Accept the exact common transposition in German-language postings
    # (Kenntinsse). Do not fuzzy-match arbitrary words or change source text.
    return rf"(?<!\w)(?:{alternatives})(?:kenntnis(?:se[n]?)?|kenntinsse|sprachkenntnis(?:se[n]?)?|sprachig\w*|e[rnms]?|er)?(?!\w)"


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


def mentioned_language_names(text: str) -> set[str]:
    """Identify explicitly named supported languages as lowercase canonical names."""
    return {name for name in _ALIASES if re.search(_language_expression(name), text, re.I)}


def multiple_languages_mentioned(text: str) -> bool:
    return len(mentioned_language_names(text)) > 1


def _coordinated_language_quote(text: str, language: str) -> bool:
    lang = _language_expression(language)
    connector = r"\s*-?\s*(?:(?:and|or|und|oder|sowie|and\s*/\s*or|und\s*/\s*oder)\s+|&\s*)"
    # A singular predicate belongs to its own language, not the preceding
    # pair's modifier (e.g. Fluent English & German is optional).
    individual_modality = (
        r"\s+(?:is|ist|wäre)\s+(?:not\s+|nicht\s+)?"
        r"(?:optional|required|mandatory|preferred|a\s+plus|an\s+advantage|"
        r"erforderlich|notwendig|zwingend|wünschenswert|von\s+vorteil)\b"
    )
    return any(
        re.search(rf"{lang}{connector}{other}|{other}{connector}{lang}", text, re.I)
        and not re.search(rf"(?:{lang}|{other}){individual_modality}", text, re.I)
        for name in mentioned_language_names(text) if name != canonical_language_name(language).casefold()
        for other in [_language_expression(name)]
    )


def _adjacent_qualifiers(quote: str, language_expression: str, patterns: Sequence[tuple[str, str]]) -> list[str]:
    return [name for name, pattern in patterns if re.search(
        rf"(?:{pattern})[\s\-]*(?:in\s+)?{language_expression}|{language_expression}[\s\-:,()]*(?:{pattern})",
        quote, re.I,
    )]


def explicit_language_level(evidence: Any, language: str, level: str) -> bool:
    """Verify a CEFR level is stated for this language, not an unrelated one."""
    lang = _language_expression(language)
    explicit = rf"(?<!\w){re.escape(level)}(?!\w)"
    for quote in _wording(evidence):
        if not (re.search(lang, quote, re.I) and re.search(explicit, quote, re.I)):
            continue
        # Adjacent attestation, e.g. German B2, English at C1 level, Deutschkenntnisse auf C1-Niveau.
        if re.search(rf"{lang}\s*[:(-]?\s*(?:(?:auf|at|mindestens|mind\.|at\s+least|minimum|level|Niveau)\s+)*{explicit}|{explicit}\s*[- ]?(?:Niveau|level)?\s*(?:in\s+)?{lang}", quote, re.I):
            return True
        if len(mentioned_language_names(quote)) <= 1:
            return True
        levels = {x.casefold() for x in re.findall(r"(?<!\w)[ABC][12](?!\w)", quote, re.I)}
        # A separate adjacent qualitative requirement cannot acquire the
        # peer's explicit CEFR level merely through a conjunction.
        if (len(levels) == 1 and _coordinated_language_quote(quote, language)
                and not _adjacent_qualifiers(quote, lang, _QUALITATIVE_PATTERNS)):
            return True
    return False


# Keep every component of a range on the same quoted language. A lower
# endpoint is a conservative threshold only for an explicit contiguous range
# or choice, not for arbitrary multiple CEFR mentions in a requirement.
_CEFR_TOKEN = r"(?<!\w)[ABC][12](?!\w)"
_CEFR_RANGE = (
    rf"(?:{_CEFR_TOKEN}(?:\s*(?:[/\-\u2013\u2014]|\b(?:to|bis|or|oder)\b)\s*{_CEFR_TOKEN})+"
    rf"|\bbetween\s+{_CEFR_TOKEN}\s+and\s+{_CEFR_TOKEN}|\bzwischen\s+{_CEFR_TOKEN}\s+und\s+{_CEFR_TOKEN})"
)
_CEFR_SEQUENCE = rf"(?:{_CEFR_RANGE}|{_CEFR_TOKEN})"
_CEFR_PREFIX = r"\s*[:(\-]?\s*(?:(?:auf|at|mindestens|mind\.|at\s+least|minimum|level|Niveau)\s+)*"
_CEFR_SUFFIX = r"\s*\)?\s*[- ]?(?:Niveau|level)?\s*(?:in\s+)?"
_CEFR_ORDER = ("a1", "a2", "b1", "b2", "c1", "c2")


def _direct_cefr_spans(text: str, language: str) -> set[tuple[int, int]]:
    lang = _language_expression(language)
    return {
        match.span("levels")
        for pattern in (
            rf"{lang}{_CEFR_PREFIX}(?P<levels>{_CEFR_SEQUENCE})",
            rf"(?P<levels>{_CEFR_SEQUENCE}){_CEFR_SUFFIX}{lang}",
        )
        for match in re.finditer(pattern, text, re.I)
    }


def attested_cefr_range_levels(evidence: Any, language: str) -> tuple[str, ...] | None:
    """Return a directly-attached CEFR range's exact attested endpoints.

    Insist on a contiguous range in a quote. Additional levels must either
    belong uniquely to another language in that quote, or be absent. Separate,
    possibly contradictory requirements are not flattened into a minimum.
    """
    if not language:
        return None
    target_name = canonical_language_name(language).casefold()
    quotes = list(dict.fromkeys(_wording(evidence)))
    if not any(re.search(_CEFR_RANGE, quote, re.I) for quote in quotes):
        return None
    ranges: set[tuple[str, ...]] = set()
    for quote in quotes:
        if not language_mentioned(quote, language):
            continue
        tokens = list(re.finditer(_CEFR_TOKEN, quote, re.I))
        if not tokens:
            continue
        if re.search(r"\b(?:not|no|kein\w*|nicht|ohne)\b", quote, re.I):
            return None
        target_spans = _direct_cefr_spans(quote, language)
        other_spans = {
            span
            for other in mentioned_language_names(quote) - {target_name}
            for span in _direct_cefr_spans(quote, other)
        }
        range_spans = {
            span for span in target_spans
            if re.fullmatch(_CEFR_RANGE, quote[slice(*span)], re.I)
        }
        if not range_spans:
            if target_spans or any(
                not any(start <= token.start() and token.end() <= end for start, end in other_spans)
                for token in tokens
            ):
                return None
            continue
        if len(range_spans) != 1 or target_spans != range_spans:
            return None
        start, end = next(iter(range_spans))
        if any(start < other_end and other_start < end for other_start, other_end in other_spans):
            return None
        if any(
            not (start <= token.start() and token.end() <= end)
            and not any(left <= token.start() and token.end() <= right for left, right in other_spans)
            for token in tokens
        ):
            return None
        levels = [match.group(0).casefold() for match in tokens if start <= match.start() and match.end() <= end]
        if len(set(levels)) < 2:
            return None
        ranges.add(tuple(sorted(set(levels), key=_CEFR_ORDER.index)))
    return next(iter(ranges)) if len(ranges) == 1 else None


def attested_cefr_range_minimum(evidence: Any, language: str) -> str | None:
    levels = attested_cefr_range_levels(evidence, language)
    return levels[0] if levels else None


def attested_cefr_range_is_preferred(evidence: Any, language: str) -> bool:
    """Require optional wording directly attached to the quoted language range."""
    if attested_cefr_range_minimum(evidence, language) is None:
        return False
    lang = _language_expression(language)
    range_phrase = (
        rf"(?:{lang}{_CEFR_PREFIX}{_CEFR_RANGE}\s*\)?(?:\s*[- ]?\s*(?:Niveau|level))?"
        rf"|{_CEFR_RANGE}{_CEFR_SUFFIX}{lang})"
    )
    preferred = (r"\b(?:preferred|optional|advantageous|nice[ -]to[ -]have|a\s+plus|an\s+advantage|"
                 r"von\s+vorteil|w[uü]nschenswert|ideally|idealerweise)\b")
    mandatory = (r"\b(?:required|mandatory|essential|compulsory|must|must[ -]have|"
                 r"erforderlich|zwingend|voraussetzung|notwendig|unabdingbar)\b")
    clauses = [
        clause for quote in _wording(evidence)
        for clause in re.split(r"[;\n]|\.(?:\s+|$)", quote)
        if language_mentioned(clause, language)
    ]
    return bool(clauses) and all(
        len(mentioned_language_names(clause)) <= 1
        and not re.search(mandatory, clause, re.I)
        and re.search(
            rf"{preferred}\s*[:\-]?\s*{range_phrase}"
            rf"|{range_phrase}\s*[,:(\-]?\s*(?:(?:is|are|ist|sind|would be|wäre)\s+)?{preferred}",
            clause, re.I,
        )
        for clause in clauses
    )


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
        direct = _adjacent_qualifiers(quote, lang, matches)
        if direct:
            levels.extend(direct)
        elif matches:
            strongest = matches[0][0]
            # Shared modifier on e.g. 'Fließende Deutsch- und Englischkenntnisse',
            # but not 'Fluent English; German is a plus'.
            # A directly attached CEFR level scopes this member separately.
            # Do not import the peer's qualitative modifier into that fact.
            shared = len(mentioned_language_names(quote)) <= 1 or (
                _coordinated_language_quote(quote, language) and not _direct_cefr_spans(quote, language)
            )
            if shared and (len(matches) == 1 or (strongest == "very_good" and all(n in {"very_good", "good"} for n, _ in matches))):
                levels.append(strongest)
    return max(levels, key=lambda value: _QUALITATIVE_RANK[value], default="unspecified")


def _language_or_connects(quote: str, left: str, right: str) -> bool:
    # Qualifiers may precede or follow a named language. A CEFR slash
    # inside a qualifier is not a connector between two languages.
    typed_left = rf"(?:{_CEFR_PREFIX}{_CEFR_SEQUENCE}\s*\)?)?"
    typed_right = rf"(?:{_CEFR_SEQUENCE}{_CEFR_SUFFIX})?"
    return bool(re.search(
        rf"{left}{typed_left}\s*-?\s*(?:(?:and|und)\s*/\s*)?(?:or|oder)\s+{typed_right}{right}",
        quote, re.I,
    ))


def _language_has_only_alternative_witnesses(evidence: Any, language: str, peer: str | None = None) -> bool:
    """A whole language record is optional only when all its witnesses say so.

    A literal OR connector is insufficient if that language occurs elsewhere
    in the same quote, or another quote establishes it independently. Do not
    collapse such a record with the peer or suppress its confirmed gap.
    """
    target = canonical_language_name(language).casefold()
    if not target:
        return False
    lang = _language_expression(language)
    witnessed = False
    for quote in dict.fromkeys(_wording(evidence)):
        mentions = len(re.findall(lang, quote, re.I))
        if not mentions:
            continue
        witnessed = True
        if mentions != 1:
            return False
        if peer is not None:
            # The entire record must belong to this same two-language choice.
            if len(mentioned_language_names(quote)) > 2:
                return False
            peers = [_language_expression(peer)]
        else:
            peers = [_language_expression(name) for name in mentioned_language_names(quote) - {target}]
        if not any(_language_or_connects(quote, lang, other) or _language_or_connects(quote, other, lang)
                   for other in peers):
            return False
    return witnessed


def has_language_alternative(evidence: Any, language: str) -> bool:
    """Identify a language only attested as a disjunction, even with an omitted peer."""
    return _language_has_only_alternative_witnesses(evidence, language)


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
        left, right = (str(requirements[index].get("language") or "") for index in indices)
        if not left or not right or canonical_language_name(left).casefold() == canonical_language_name(right).casefold():
            continue
        if (
            _language_has_only_alternative_witnesses(requirements[indices[0]].get("evidence"), left, right)
            and _language_has_only_alternative_witnesses(requirements[indices[1]].get("evidence"), right, left)
        ):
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


# Only remove known language/proficiency grammar. Residual content words
# (e.g. Python, localization, customer support) are deliberately not accepted.
_LANGUAGE_SCOPE_WORDS = frozenset("""
    a an the you your have has possess demonstrate command of in on at as
    with and und sowie also speak speaking written spoken oral writing reading
    read write fluency language languages skills skill knowledge ability
    required requirement mandatory proficiency level minimum least
    du deine deinen deiner dein dich sie ihre ihren ihrer ihr
    sprichst sprechen beherrschst beherrschen verfügst verfügen über
    kenntnisse kenntnissen sprachkenntnisse sprachkenntnissen
    gute sehr auf niveau mindestens erforderlich vorausgesetzt
    wort schrift mündlich schriftlich und sowie in mit
""".split())


def language_only_requirement_wording(text: str, language: str, *, allow_coordinated: bool = False) -> bool:
    """Identify unambiguous single-language proficiency wording, not mixed skills."""
    if not language_mentioned(text, language) or (not allow_coordinated and multiple_languages_mentioned(text)):
        return False
    # A directly attached CEFR range may itself use "or", "to", or
    # "oder"; remove only that attested range before inspecting other scope.
    names = mentioned_language_names(text) | {language} if allow_coordinated else {language}
    range_spans = {span for name in names if attested_cefr_range_levels(text, name)
                   for span in _direct_cefr_spans(text, name)
                   if re.fullmatch(_CEFR_RANGE, text[slice(*span)], re.I)}
    remainder = text
    for a, b in sorted(range_spans, reverse=True):
        remainder = remainder[:a] + " " * (b - a) + remainder[b:]
    # Keep other alternatives and explicit exclusions outside this adapter.
    if re.search(r"\b(?:or|oder|not|no|without|kein\w*|nicht|ohne)\b", remainder, re.I):
        return False
    for name in names:
        remainder = re.sub(_language_expression(name), " ", remainder, flags=re.I)
    for _, pattern in _QUALITATIVE_PATTERNS:
        remainder = re.sub(pattern, " ", remainder, flags=re.I)
    remainder = re.sub(r"\bmind\.\s*(?=[ABC][12]\b)", "mindestens ", remainder, flags=re.I)
    remainder = re.sub(_CEFR_TOKEN, " ", remainder, flags=re.I)
    words = set(re.findall(r"[^\W_]+", remainder.casefold()))
    return words <= (_LANGUAGE_SCOPE_WORDS | {"hast", "hat", "verf\u00fcgen", "verf\u00fcgst", "zudem", "full", "working", "both"} if allow_coordinated else _LANGUAGE_SCOPE_WORDS)
