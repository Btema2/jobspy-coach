"""Structured candidate preferences: language levels and work locations (pure helpers).

One word-to-level table (``LEVEL_WORDS``) serves every place that reads a level from text (commands, the
interview, the translator and rubric prompts), so prompt and code cannot drift. The parsers turn short user
text into ``CandidateLanguage`` / ``WorkLocations`` values and raise ``PreferenceError`` with a short English
message (quoting at most 40 characters of the input); the formatters render them on one line.
"""
import functools
import re
from typing import Dict, List, Optional, Tuple

from src.bot.countries import COUNTRIES, resolve_country
from src.evaluator.places import city_key
from src.profile.snapshot import ANY_COUNTRY, UNKNOWN_MODES, CandidateLanguage, WorkLocations

LEVEL_RANK: Dict[str, int] = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}

_LEVEL_WORD_SOURCE: Tuple[Tuple[str, str], ...] = (
    ("mother tongue", "native"), ("first language", "native"), ("native", "native"),
    ("advanced", "C1"), ("proficient", "C1"), ("proficiency", "C1"), ("excellent", "C1"),
    ("upper intermediate", "B2"), ("upper-intermediate", "B2"), ("very good", "B2"), ("business", "B2"),
    ("fluent", "B2"), ("fluently", "B2"),
    ("intermediate", "B1"), ("conversational", "B1"),
    ("basic", "A2"), ("elementary", "A2"),
    ("beginner", "A1"),
)
# Longest phrase first, so "upper intermediate" is never read as "intermediate".
LEVEL_WORDS: Tuple[Tuple[str, str], ...] = tuple(sorted(_LEVEL_WORD_SOURCE, key=lambda pair: -len(pair[0])))

_QUOTE_CHARS = 40
_CEFR_RE = re.compile(r"(?<![a-z0-9])([abc][12])[+-]?(?:\s*/\s*[abc][12][+-]?)*(?![a-z0-9])", re.IGNORECASE)
_WORD_RE = re.compile(
    r"(?<![\w-])(?:"
    + "|".join(r"\s+".join(re.escape(part) for part in phrase.split()) for phrase, _ in LEVEL_WORDS)
    + r")(?![\w-])",
    re.IGNORECASE,
)
_WORD_LEVEL = {phrase: level for phrase, level in LEVEL_WORDS}
_LETTERS_RE = re.compile(r"[^\W\d_]+")
_CODE_RE = re.compile(r"[a-z]{2}")
_ITEM_SPLIT_RE = re.compile(r"[,;\n]")
_PIECE_SPLIT_RE = re.compile(r"[,;/\n]|\s+and\s+", re.IGNORECASE)
_CLEAR_WORDS = frozenset({"none", "clear", "-", "(none)"})

_CITY_KEYS = frozenset({"hybrid", "onsite", "on-site", "office", "cities", "city", "hybrid/on-site", "hybrid/onsite"})
_REMOTE_KEYS = frozenset({"remote"})
_MODE_KEYS = frozenset({"unknown"})
_ANY_WORDS = frozenset({"any", "any country"})


class PreferenceError(ValueError):
    """User text that does not describe languages or work locations; the message is short plain English."""


def _quote(text: str) -> str:
    text = " ".join(text.split())
    if len(text) > _QUOTE_CHARS:
        text = text[: _QUOTE_CHARS - 3] + "..."
    return f"'{text}'"


# --- levels ----------------------------------------------------------------------------------------


def _find_level(text: str) -> Optional[Tuple[str, int, int]]:
    """The level a text states and the span that states it: a CEFR token first, else a table word."""
    match = _CEFR_RE.search(text)
    if match is not None:
        return match.group(1).upper(), match.start(), match.end()
    match = _WORD_RE.search(text)
    if match is not None:
        phrase = " ".join(match.group(0).lower().split())
        return _WORD_LEVEL[phrase], match.start(), match.end()
    return None


def level_from_text(text: str) -> Optional[str]:
    """A level from a CEFR token (``b2``, ``B2+``, ``C1/C2`` takes the first) or a table word."""
    found = _find_level(text or "")
    return found[0] if found is not None else None


def level_table_text() -> str:
    """The word table as one prompt sentence (highest level first)."""
    groups: List[str] = []
    for level in sorted(LEVEL_RANK, key=lambda lvl: -LEVEL_RANK[lvl]):
        phrases = [f'"{phrase}"' for phrase, lvl in LEVEL_WORDS if lvl == level]
        if phrases:
            groups.append(f"{', '.join(phrases)} = {level}")
    return "Read level words as CEFR levels: " + "; ".join(groups) + "."


# --- languages -------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _language_names() -> Dict[str, str]:
    # Imported here, not at module level: the rubric may import this module for ``level_table_text``.
    from src.evaluator.rubric import LANGUAGE_NAMES

    return dict(LANGUAGE_NAMES)


@functools.lru_cache(maxsize=1)
def _codes_by_name() -> Dict[str, str]:
    return {name.casefold(): code for code, name in _language_names().items()}


def language_code(text: str) -> Optional[str]:
    """A two-letter code (any case), or the code of an English language name; else None."""
    folded = (text or "").strip().casefold()
    if _CODE_RE.fullmatch(folded):
        return folded
    return _codes_by_name().get(folded)


def _language_name(code: str) -> str:
    return _language_names().get(code, code)


def _named_languages(text: str) -> List[str]:
    """Distinct codes of the English language names in ``text``, in order."""
    found: List[str] = []
    for word in _LETTERS_RE.findall(text):
        code = _codes_by_name().get(word.casefold())
        if code is not None and code not in found:
            found.append(code)
    return found


def _without(text: str, start: int, end: int) -> str:
    return text[:start] + " " + text[end:]


def _bare_words(text: str) -> List[str]:
    return _LETTERS_RE.findall(text)


def parse_candidate_languages(text: str) -> Tuple[CandidateLanguage, ...]:
    """``en C1, German B1, Spanish native`` -> languages; ``none`` / ``clear`` / ``-`` -> ``()``."""
    if " ".join((text or "").split()).casefold() in _CLEAR_WORDS | {""}:
        return ()
    languages: List[CandidateLanguage] = []
    seen: Dict[str, str] = {}
    for item in _ITEM_SPLIT_RE.split(text):
        if not item.strip():
            continue
        found = _find_level(item)
        if found is None:
            raise PreferenceError(f"no level for {_quote(item)}; use A1-C2 or native (for example en C1)")
        level, start, end = found
        rest = _without(item, start, end)
        words = _bare_words(rest)
        if len(words) == 1:
            code = language_code(words[0])
            if code is None:
                raise PreferenceError(f"unknown language {_quote(words[0])}; use a code such as en or a name")
        else:
            named = _named_languages(rest)
            if not named:
                raise PreferenceError(f"no language found in {_quote(item)}; use a code such as en or a name")
            if len(named) > 1:
                raise PreferenceError(f"name one language per item in {_quote(item)}")
            code = named[0]
        if code in seen:
            raise PreferenceError(f"{_language_name(code)} is listed twice")
        seen[code] = level
        languages.append(CandidateLanguage(code, level))
    return tuple(languages)


def languages_in_text(text: str) -> Tuple[CandidateLanguage, ...]:
    """Best-effort scan of free text: each piece naming one language and a level gives one pair; the first
    pair per language wins. Pieces split on ``,`` ``;`` ``/`` newline and `` and ``."""
    result: List[CandidateLanguage] = []
    seen: set = set()
    for piece in _PIECE_SPLIT_RE.split(text or ""):
        found = _find_level(piece)
        if found is None:
            continue
        level, start, end = found
        rest = _without(piece, start, end)
        named = _named_languages(rest)
        if len(named) == 1:
            code: Optional[str] = named[0]
        elif not named:
            words = _bare_words(rest)
            code = words[0].lower() if len(words) == 1 and words[0].lower() in _language_names() else None
        else:
            code = None  # two languages in one piece: unclear which level belongs to which
        if code is not None and code not in seen:
            seen.add(code)
            result.append(CandidateLanguage(code, level))
    return tuple(result)


def format_candidate_languages(langs: Tuple[CandidateLanguage, ...], names: bool = False) -> str:
    """``en C1, de B1`` (or ``English C1, German B1``); ``(none)`` when empty."""
    if not langs:
        return "(none)"
    return ", ".join(f"{_language_name(lang.code) if names else lang.code} {lang.level}" for lang in langs)


# --- work locations --------------------------------------------------------------------------------


def _country(value: str) -> str:
    if value.casefold() in _ANY_WORDS:
        return ANY_COUNTRY
    resolution = resolve_country(value)
    match = resolution.match
    if match is not None:
        if match.country is None:
            raise PreferenceError(f"{match.name} is a region; list its countries or write remote: any")
        return match.country
    if resolution.options:
        names = ", ".join(o.name for o in resolution.options[:5])
        raise PreferenceError(f"{_quote(value)} matches several countries ({names}); write the full name")
    raise PreferenceError(f"unknown country {_quote(value)}")


def _values(key: str, raw: str) -> Optional[List[str]]:
    """The comma-separated values of a section; None when the section says ``none``."""
    values = [" ".join(v.split()) for v in raw.split(",")]
    values = [v for v in values if v]
    if not values:
        raise PreferenceError(f"no value after {_quote(key)}; write none to clear it")
    cleared = [v for v in values if v.casefold() in _CLEAR_WORDS]
    if cleared:
        if len(values) > 1:
            raise PreferenceError(f"none cannot be combined with other values after {_quote(key)}")
        return None
    return values


def parse_work_locations(text: str, current: WorkLocations) -> WorkLocations:
    """``hybrid: Lisbon, Porto; remote: Portugal; unknown: check`` -> ``WorkLocations``.

    Sections split on ``;`` or newline; a part not given keeps its ``current`` value; ``none`` as a value
    empties that part; the whole text ``none`` / ``clear`` clears everything.
    """
    whole = " ".join((text or "").split()).casefold()
    if whole in _CLEAR_WORDS:
        return WorkLocations()
    cities: Optional[List[str]] = None
    countries: Optional[List[str]] = None
    mode: Optional[str] = None
    for section in re.split(r"[;\n]", text or ""):
        if not section.strip():
            continue
        raw_key, sep, raw_values = section.partition(":")
        if not sep:
            raise PreferenceError(
                f"expected 'part: values' in {_quote(section)}, for example hybrid: Lisbon; remote: Portugal"
            )
        key = " ".join(raw_key.split()).casefold()
        if key not in _CITY_KEYS | _REMOTE_KEYS | _MODE_KEYS:
            raise PreferenceError(f"unknown part {_quote(key)}; use hybrid, remote or unknown")
        values = _values(key, raw_values)
        if key in _CITY_KEYS:
            cities = (cities or []) + (values or [])
        elif key in _REMOTE_KEYS:
            countries = (countries or []) + [_country(v) for v in (values or [])]
        else:
            if values is not None and len(values) != 1:
                raise PreferenceError("unknown takes one value: check or reject")
            mode = "check" if values is None else values[0].casefold()
            if mode not in UNKNOWN_MODES:
                raise PreferenceError(f"unknown: {_quote(values[0])} is not check or reject")
    if cities is not None:
        seen_cities: set = set()
        for city in cities:
            key = city_key(city)
            if key in seen_cities:
                raise PreferenceError(f"the city {_quote(city)} is listed twice")
            seen_cities.add(key)
    if countries is not None:
        if ANY_COUNTRY in countries and len(countries) > 1:
            raise PreferenceError("remote: any must be the only value")
        if len(set(countries)) != len(countries):
            duplicate = next(c for c in countries if countries.count(c) > 1)
            raise PreferenceError(f"{_country_name(duplicate)} is listed twice")
    return WorkLocations(
        hybrid_onsite_cities=tuple(cities) if cities is not None else current.hybrid_onsite_cities,
        remote_countries=tuple(countries) if countries is not None else current.remote_countries,
        unknown_mode=mode if mode is not None else current.unknown_mode,
    )


def _country_name(key: str) -> str:
    match = COUNTRIES.get(key)
    return match.name if match is not None else key


def format_work_locations(wl: WorkLocations, display: bool = False) -> str:
    """``hybrid/on-site: Lisbon; remote: portugal; unknown: check`` (``display=True``: country names, ``any
    country``); ``(none)`` when not set (plus the mode when it is not the default)."""
    if not wl.is_set:
        default = WorkLocations().unknown_mode
        return "(none)" if wl.unknown_mode == default else f"(none); unknown: {wl.unknown_mode}"
    cities = ", ".join(wl.hybrid_onsite_cities) or "none"
    if wl.remote_countries == (ANY_COUNTRY,):
        countries = "any country" if display else ANY_COUNTRY
    else:
        countries = ", ".join(_country_name(c) if display else c for c in wl.remote_countries) or "none"
    return f"hybrid/on-site: {cities}; remote: {countries}; unknown: {wl.unknown_mode}"
