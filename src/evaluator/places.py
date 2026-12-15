"""Pure place helpers: fold place names, read the city and country of a job, compare cities.

Used by the location decision (code, not the model) and to display where a job is. Only the standard
library and ``src.bot.countries`` (stdlib-only) are imported: the profile compiler imports the scoring
module, which imports this one, so importing ``src.profile`` here would be an import cycle.
"""
import re
import unicodedata
from typing import Dict, List, Optional, Tuple

from src.bot.countries import COUNTRIES, REGIONS, country_key

# Letters NFKD does not decompose into a base letter plus a combining mark.
_EXTRA_FOLDS = str.maketrans({"ł": "l", "ø": "o", "đ": "d", "ß": "ss", "æ": "ae", "œ": "oe", "ı": "i"})
_PAREN_RE = re.compile(r"\([^()]*\)")
_PAREN_CONTENT_RE = re.compile(r"\(([^()]*)\)")

# Canonical English name -> (country key, other spellings). Country keys are python-jobspy values
# (``KNOWN_COUNTRIES``; a test keeps them in step). Generic European cities only.
CITIES: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "Warsaw": ("poland", ("Warszawa",)),
    "Kraków": ("poland", ("Krakow", "Cracow")),
    "Wrocław": ("poland", ("Wroclaw", "Breslau")),
    "Gdańsk": ("poland", ("Gdansk", "Danzig")),
    "Poznań": ("poland", ("Poznan",)),
    "Łódź": ("poland", ("Lodz",)),
    "Kyiv": ("ukraine", ("Kiev", "Kyiv City")),
    "Lviv": ("ukraine", ("Lvov", "Lwów", "Lemberg")),
    "Prague": ("czech republic", ("Praha",)),
    "Vienna": ("austria", ("Wien",)),
    "Munich": ("germany", ("München", "Muenchen")),
    "Cologne": ("germany", ("Köln", "Koeln")),
    "Frankfurt": ("germany", ("Frankfurt am Main",)),
    "Berlin": ("germany", ()),
    "Hamburg": ("germany", ()),
    "Zurich": ("switzerland", ("Zürich", "Zuerich")),
    "Geneva": ("switzerland", ("Genève", "Genf", "Ginevra")),
    "Brussels": ("belgium", ("Bruxelles", "Brussel")),
    "The Hague": ("netherlands", ("Den Haag", "'s-Gravenhage")),
    "Amsterdam": ("netherlands", ()),
    "Lisbon": ("portugal", ("Lisboa",)),
    "Porto": ("portugal", ("Oporto",)),
    "Madrid": ("spain", ()),
    "Barcelona": ("spain", ()),
    "Paris": ("france", ()),
    "Rome": ("italy", ("Roma",)),
    "Milan": ("italy", ("Milano",)),
    "Copenhagen": ("denmark", ("København", "Kobenhavn")),
    "Bucharest": ("romania", ("București", "Bucuresti")),
    "Athens": ("greece", ("Athina", "Athína")),
    "Dublin": ("ireland", ()),
    "London": ("uk", ()),
}

# Words that make a location segment a region, a remote marker or filler, never a city.
_NON_CITY_WORDS = frozenset({
    "remote", "anywhere", "worldwide", "global", "globally", "international", "wfh", "telecommute",
    "fully", "hybrid", "home", "office", "work", "from", "based", "first", "only", "countries",
    "europe", "european", "eu", "union", "emea", "eea", "dach", "cee", "nordics", "nordic", "benelux",
    "baltics", "balkans", "latam", "apac", "mena", "americas", "america", "asia", "africa", "middle",
    "east", "west", "north", "south", "central", "eastern", "western", "northern", "southern", "region",
})
_REMOTE_WORDS = frozenset({"remote", "anywhere", "worldwide", "wfh", "telecommute"})

_GREATER_RE = re.compile(r"^greater\s+", re.IGNORECASE)
_AREA_RE = re.compile(r"\s+(?:metropolitan\s+area|area|region)$", re.IGNORECASE)
# A province word after a city ("Wrocław woj. dolnośląskie"): the city is the part before it.
_PROVINCE_AFTER_RE = re.compile(r"\s+(?:woj\.|wojew[oó]dztwo)(?=\s|$)", re.IGNORECASE)
_PROVINCE_WORDS_RE = re.compile(r"(?<!\w)(?:woj\.|wojewodztwo|voivodeship)(?!\w)")
_PROVINCE_ONLY_RE = re.compile(r"^(?:woj\.|wojewodztwo)(?:\s|$)|(?:^|\s)(?:voivodeship|wojewodztwo)$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_REMOTE_ONLY_SUFFIX_RE = re.compile(r"\s*\(\s*remote only\s*\)\s*$", re.IGNORECASE)
# python-jobspy writes US jobs as "City, ST"; only a real state code (the 50 states and DC) makes that form the
# USA, so "Remote, EU", "Lisbon, PT" or "Vienna, AT" are not read as the USA.
US_STATE_CODES = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
    "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
})
US_COUNTRY = "usa"


def fold_place(text: str) -> str:
    """Case-folded, diacritics removed (also ł ø đ ß æ œ ı), parentheticals removed, whitespace collapsed."""
    text = _PAREN_RE.sub(" ", text or "")
    folded = text.casefold().translate(_EXTRA_FOLDS)
    decomposed = unicodedata.normalize("NFKD", folded)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.split())


def _strip_area(folded: str) -> str:
    folded = _GREATER_RE.sub("", folded)
    return _AREA_RE.sub("", folded).strip()


def _drop_province(folded: str) -> str:
    match = _PROVINCE_AFTER_RE.search(folded)
    if match is not None and match.start() > 0:
        return folded[: match.start()].strip()
    return " ".join(_PROVINCE_WORDS_RE.sub(" ", folded).split())


def _alias_index() -> Dict[str, str]:
    index: Dict[str, str] = {}
    for name, (_, aliases) in CITIES.items():
        key = fold_place(name)
        index[key] = key
        for alias in aliases:
            index[fold_place(alias)] = key
    return index


_CITY_INDEX = _alias_index()
_CITY_COUNTRY: Dict[str, str] = {fold_place(name): country for name, (country, _) in CITIES.items()}


def city_key(text: str) -> str:
    """Comparison key of a city: folded, area / region suffixes and province words removed, aliases mapped
    to their canonical city (``Cracow`` and ``Kraków`` give the same key); an unknown city keeps its folded
    name."""
    key = _drop_province(_strip_area(fold_place(text)))
    return _CITY_INDEX.get(key, key)


def _segments(location: Optional[str]) -> List[str]:
    return [part.strip() for part in (location or "").split(",")]


def _is_non_city(folded: str) -> bool:
    tokens = _TOKEN_RE.findall(folded)
    if not tokens:
        return True
    if any(t in _REMOTE_WORDS for t in tokens) or all(t in _NON_CITY_WORDS for t in tokens):
        return True
    return folded in REGIONS or country_key(folded) is not None


def job_city(location: Optional[str]) -> Optional[str]:
    """The city of a job location in display form (its first comma segment), or None when that segment is
    a country, a region, a province or a remote marker."""
    segments = _segments(location)
    if not segments:
        return None
    segment = " ".join(_PAREN_RE.sub(" ", segments[0]).split())
    folded = fold_place(segment)
    if not folded or _is_non_city(folded) or _PROVINCE_ONLY_RE.search(folded):
        return None
    match = _PROVINCE_AFTER_RE.search(segment)
    if match is not None and match.start() > 0:
        segment = segment[: match.start()]
    display = _AREA_RE.sub("", _GREATER_RE.sub("", segment.strip())).strip()
    return display or None


def location_country(location: Optional[str]) -> Optional[str]:
    """The country the location text itself names (no city table, no query): a comma segment (or a
    parenthetical) that is exactly a country name or alias, last segment first; else python-jobspy's US form
    ``"City, ST"`` (exactly two segments, the last a US state code from ``US_STATE_CODES``) -> ``usa``, so
    ``"Dublin, OH"`` is never Ireland."""
    text = location or ""
    segments = [part.strip() for part in _PAREN_RE.sub(" ", text).split(",")]
    candidates = list(reversed(segments))
    candidates.extend(m.strip() for m in _PAREN_CONTENT_RE.findall(text))
    for candidate in candidates:
        if candidate:
            key = country_key(candidate)
            if key is not None:
                return key
    if len(segments) == 2 and segments[0] and segments[1] in US_STATE_CODES:
        return US_COUNTRY
    return None


def _city_country(city: Optional[str]) -> Optional[str]:
    if not city or not city.strip():
        return None
    return _CITY_COUNTRY.get(city_key(city))


def city_matches(city: str, listed: str, country: Optional[str]) -> bool:
    """True when ``listed`` names the job's ``city`` (same ``city_key``). When ``country`` (the country named
    by the text the city came from) is known and the city is in the table with another country, it is a
    different city of the same name (``London, Ontario, Canada`` is not London): no match. A city outside
    the table compares by its name only."""
    if city_key(city) != city_key(listed):
        return False
    table_country = _city_country(listed)
    return country is None or table_country is None or table_country == country


def _query_country(source_query: Optional[str]) -> Optional[str]:
    """The country of an expanded query (``role=..;term=..;market=<name>[;country=<key>]`` + ``|<board>``)."""
    if not source_query:
        return None
    query_id = source_query.rsplit("|", 1)[0]
    if not query_id.startswith("role="):
        return None  # a pinned query id says nothing reliable about the country
    parts: Dict[str, str] = {}
    for part in query_id.split(";"):
        key, sep, value = part.partition("=")
        if not sep:
            return None
        parts.setdefault(key, value)
    country = parts.get("country")
    if country:
        return country_key(country)
    market = parts.get("market")
    if market:
        return country_key(_REMOTE_ONLY_SUFFIX_RE.sub("", market))
    return None


def job_country(
    location: Optional[str], office_city: Optional[str], source_query: Optional[str]
) -> Optional[str]:
    """The job's country key: a country the location names, else the city table (office city, then job
    city), else the query that found the job. None when nothing says it."""
    return (
        location_country(location)
        or _city_country(office_city)
        or _city_country(job_city(location))
        or _query_country(source_query)
    )


def place_city_and_country(
    office_city: Optional[str], location: Optional[str]
) -> Tuple[Optional[str], Optional[str]]:
    """The city the hybrid / on-site decision reads (``place_city``) and the country named by the text that
    city came from, for ``city_matches``.

    An office city uses its own country (``"Munich, Germany"``), else the job location's country only when
    the location names the same city (``"London"`` with ``"London, Ontario, Canada"`` is in Canada); a
    location about another city or only a country says nothing about the office city (``"London"`` with
    ``"Dublin, Ireland"`` has no known country). A city from the job location uses the location's country.
    """
    office = job_city(office_city) if office_city and office_city.strip() else None
    if office:
        country = location_country(office_city)
        if country is None:
            here = job_city(location)
            if here is not None and city_key(here) == city_key(office):
                country = location_country(location)
        return office, country
    city = job_city(location)
    return city, (location_country(location) if city else None)


def place_city(office_city: Optional[str], location: Optional[str]) -> Optional[str]:
    """The city the hybrid / on-site decision reads: the office city read like a job location (a country,
    region or remote word is no city), else the job city."""
    return place_city_and_country(office_city, location)[0]


def display_place(
    office_city: Optional[str],
    location: Optional[str],
    work_mode: Optional[str],
    source_query: Optional[str] = None,
) -> Optional[str]:
    """Where the job is, for display: the place the location decision read for ``work_mode``.

    ``hybrid`` / ``onsite``: the city the decision reads (``place_city``), else the country the location
    (then the office city) names. ``remote``: the country the remote decision reads (``job_country``), never
    an office city. Anything else (``unknown``, or None for a row without facts): the job's own city, else
    the country the location names.
    """
    if work_mode == "remote":
        country = job_country(location, office_city, source_query)
    elif work_mode in ("hybrid", "onsite"):
        city = place_city(office_city, location)
        if city:
            return city
        country = location_country(location) or location_country(office_city)
    else:
        city = job_city(location)
        if city:
            return city
        country = location_country(location)
    return COUNTRIES[country].name if country is not None else None
