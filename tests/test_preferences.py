"""Structured preference helpers: level words, language and location parsers, formatters (pure)."""
import pytest

from src.profile.preferences import (
    LEVEL_RANK,
    LEVEL_WORDS,
    PreferenceError,
    format_candidate_languages,
    format_work_locations,
    language_code,
    languages_in_text,
    level_from_text,
    level_table_text,
    parse_candidate_languages,
    parse_work_locations,
)
from src.profile.snapshot import LANGUAGE_LEVELS, CandidateLanguage, WorkLocations


def _langs(*pairs):
    return tuple(CandidateLanguage(code, level) for code, level in pairs)


# --- levels ----------------------------------------------------------------------------------------


def test_level_rank_covers_every_level_in_order():
    assert list(LEVEL_RANK) == list(LANGUAGE_LEVELS)
    assert [LEVEL_RANK[level] for level in LANGUAGE_LEVELS] == [1, 2, 3, 4, 5, 6, 7]


def test_level_words_table():
    table = dict(LEVEL_WORDS)
    assert table == {
        "mother tongue": "native", "first language": "native", "native": "native",
        "advanced": "C1", "proficient": "C1", "proficiency": "C1", "excellent": "C1",
        "upper intermediate": "B2", "upper-intermediate": "B2", "very good": "B2", "business": "B2",
        "fluent": "B2", "fluently": "B2",
        "intermediate": "B1", "conversational": "B1",
        "basic": "A2", "elementary": "A2",
        "beginner": "A1",
    }
    lengths = [len(phrase) for phrase, _ in LEVEL_WORDS]
    assert lengths == sorted(lengths, reverse=True)  # longest phrase first


@pytest.mark.parametrize(
    "text, expected",
    [
        ("b2", "B2"), ("B2+", "B2"), ("C1/C2", "C1"), ("c1 / c2", "C1"), ("level A2", "A2"), ("(C2)", "C2"),
        ("B2-level", "B2"),
        ("Native", "native"), ("native speaker", "native"), ("mother tongue", "native"),
        ("my first language", "native"),
        ("advanced", "C1"), ("Proficient", "C1"), ("full professional proficiency", "C1"),
        ("excellent command", "C1"),
        ("upper intermediate", "B2"), ("Upper-Intermediate", "B2"), ("very good", "B2"),
        ("business level", "B2"), ("fluent", "B2"), ("speaks it fluently", "B2"),
        ("intermediate", "B1"), ("conversational", "B1"),
        ("basic", "A2"), ("elementary", "A2"), ("beginner", "A1"),
        ("fluent (C1)", "C1"),  # a CEFR token wins over a word
        ("", None), ("good", None), ("B", None), ("A3", None), ("B12", None), ("nativeish", None),
        ("intermediates", None), ("non-native", None),
    ],
)
def test_level_from_text(text, expected):
    assert level_from_text(text) == expected


def test_level_table_text_is_one_sentence_built_from_the_table():
    text = level_table_text()
    assert "\n" not in text
    for phrase, level in LEVEL_WORDS:
        assert f'"{phrase}"' in text
    for level in ("native", "C1", "B2", "B1", "A2", "A1"):
        assert f"= {level}" in text
    assert text.index('"beginner"') > text.index('"mother tongue"')  # highest level first


# --- language_code ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("en", "en"), ("EN", "en"), (" de ", "de"), ("German", "de"), ("german", "de"), ("SPANISH", "es"),
        ("Portuguese", "pt"), ("fr", "fr"), ("klingon", None), ("", None), ("eng", None), ("e1", None),
    ],
)
def test_language_code(text, expected):
    assert language_code(text) == expected


# --- parse_candidate_languages ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("en C1, de B1, es native", (("en", "C1"), ("de", "B1"), ("es", "native"))),
        ("English C1; German: B1\nSpanish native speaker", (("en", "C1"), ("de", "B1"), ("es", "native"))),
        ("English fluent", (("en", "B2"),)),
        ("fr B2+", (("fr", "B2"),)),
        ("C1 English", (("en", "C1"),)),
        ("en (C1/C2), German - upper intermediate", (("en", "C1"), ("de", "B2"))),
        ("English level: excellent", (("en", "C1"),)),
        ("  , en C1 ,, ", (("en", "C1"),)),
    ],
)
def test_parse_candidate_languages(text, expected):
    assert parse_candidate_languages(text) == _langs(*expected)


@pytest.mark.parametrize("text", ["none", "None", " clear ", "-", ""])
def test_parse_candidate_languages_clear(text):
    assert parse_candidate_languages(text) == ()


@pytest.mark.parametrize(
    "text, needle",
    [
        ("klingon C1", "klingon"),
        ("English", "level"),
        ("en C1, en B2", "twice"),
        ("English C1, en B1", "twice"),
        ("English and German C1", "one language"),
        ("Fluent nothing here", "language"),
    ],
)
def test_parse_candidate_languages_errors(text, needle):
    with pytest.raises(PreferenceError) as exc:
        parse_candidate_languages(text)
    assert needle in str(exc.value)
    assert isinstance(exc.value, ValueError)


def test_preference_errors_quote_at_most_40_characters_of_input():
    for text in ("x" * 200 + " C1", "English C1, " + "y" * 200, "z" * 200):
        with pytest.raises(PreferenceError) as exc:
            parse_candidate_languages(text)
        assert "x" * 41 not in str(exc.value) and "y" * 41 not in str(exc.value) and "z" * 41 not in str(exc.value)
    with pytest.raises(PreferenceError) as exc:
        parse_work_locations("remote: " + "q" * 200, WorkLocations())
    assert "q" * 41 not in str(exc.value)


# --- languages_in_text -----------------------------------------------------------------------------


def test_languages_in_text_reads_named_languages_with_levels():
    assert languages_in_text("English fluent, German B1, Spanish native") == _langs(
        ("en", "B2"), ("de", "B1"), ("es", "native")
    )


def test_languages_in_text_free_prose():
    text = "I speak English (C1) and German at B1 level; my mother tongue is Spanish."
    assert languages_in_text(text) == _langs(("en", "C1"), ("de", "B1"), ("es", "native"))


def test_languages_in_text_best_effort_rules():
    assert languages_in_text("English C1, English B2") == _langs(("en", "C1"))  # the first pair per code wins
    assert languages_in_text("English, German B1") == _langs(("de", "B1"))  # no level: skipped
    assert languages_in_text("en C1, de: B1") == _langs(("en", "C1"), ("de", "B1"))
    assert languages_in_text("it is basic") == ()  # a stray two-letter word is not a language code
    assert languages_in_text("English or German C1") == ()  # two languages in one piece: unclear
    assert languages_in_text("English C1/German B1") == _langs(("en", "C1"), ("de", "B1"))
    assert languages_in_text("") == ()
    assert languages_in_text("I like hiking") == ()


# --- parse_work_locations --------------------------------------------------------------------------


def test_parse_work_locations_full():
    result = parse_work_locations("hybrid: Lisbon, Porto; remote: Portugal; unknown: check", WorkLocations())
    assert result == WorkLocations(("Lisbon", "Porto"), ("portugal",), "check")


def test_parse_work_locations_partial_keeps_the_rest():
    current = WorkLocations(("Lisbon",), ("portugal",), "check")
    assert parse_work_locations("unknown: reject", current) == WorkLocations(("Lisbon",), ("portugal",), "reject")
    assert parse_work_locations("remote: none", current) == WorkLocations(("Lisbon",), (), "check")
    assert parse_work_locations("hybrid: none", current) == WorkLocations((), ("portugal",), "check")
    assert parse_work_locations("unknown: none", replace_mode(current, "reject")) == current


def replace_mode(wl: WorkLocations, mode: str) -> WorkLocations:
    return WorkLocations(wl.hybrid_onsite_cities, wl.remote_countries, mode)


@pytest.mark.parametrize("text", ["none", "clear", " None ", "(none)"])
def test_parse_work_locations_clear(text):
    assert parse_work_locations(text, WorkLocations(("Lisbon",), ("any",), "reject")) == WorkLocations()


def test_parse_work_locations_keys_and_separators():
    result = parse_work_locations("office: Munich\nremote: Deutschland, Austria\nunknown: REJECT", WorkLocations())
    assert result == WorkLocations(("Munich",), ("germany", "austria"), "reject")
    for key in ("hybrid", "onsite", "on-site", "office", "cities", "Hybrid/On-site"):
        assert parse_work_locations(f"{key}: Vienna", WorkLocations()).hybrid_onsite_cities == ("Vienna",)
    merged = parse_work_locations("hybrid: Lisbon; office: Porto", WorkLocations())
    assert merged.hybrid_onsite_cities == ("Lisbon", "Porto")
    assert parse_work_locations("hybrid:   Lisbon    Centre ", WorkLocations()).hybrid_onsite_cities == (
        "Lisbon Centre",
    )


@pytest.mark.parametrize("value", ["any", "Any", "any country"])
def test_parse_work_locations_any_country(value):
    assert parse_work_locations(f"remote: {value}", WorkLocations()).remote_countries == ("any",)


def test_parse_work_locations_country_prefix_and_alias():
    assert parse_work_locations("remote: portug, USA", WorkLocations()).remote_countries == ("portugal", "usa")


def test_parse_work_locations_blank_text_changes_nothing():
    current = WorkLocations(("Lisbon",), (), "check")
    assert parse_work_locations("   ", current) == current


@pytest.mark.parametrize(
    "text, needle",
    [
        ("remote: Europe", "Europe"),
        ("remote: united", "united"),
        ("remote: Atlantis", "Atlantis"),
        ("remote: any, Portugal", "any"),
        ("remote: Portugal, portugal", "twice"),
        ("hybrid: Munich, München", "twice"),
        ("hybrid: Lisbon; office: Lisboa", "twice"),
        ("hybrid: none, Lisbon", "none"),
        ("unknown: maybe", "maybe"),
        ("unknown: check, reject", "unknown"),
        ("Lisbon", "Lisbon"),
        ("planet: Mars", "planet"),
        ("remote:", "remote"),
    ],
)
def test_parse_work_locations_errors(text, needle):
    with pytest.raises(PreferenceError) as exc:
        parse_work_locations(text, WorkLocations())
    assert needle in str(exc.value)


# --- formatters ------------------------------------------------------------------------------------


def test_format_candidate_languages():
    langs = _langs(("en", "C1"), ("de", "B1"), ("es", "native"))
    assert format_candidate_languages(langs) == "en C1, de B1, es native"
    assert format_candidate_languages(langs, names=True) == "English C1, German B1, Spanish native"
    assert format_candidate_languages(_langs(("xx", "B2")), names=True) == "xx B2"
    assert format_candidate_languages(()) == "(none)"
    assert format_candidate_languages((), names=True) == "(none)"


def test_format_work_locations():
    wl = WorkLocations(("Lisbon", "Porto"), ("portugal",), "check")
    assert format_work_locations(wl) == "hybrid/on-site: Lisbon, Porto; remote: portugal; unknown: check"
    assert format_work_locations(wl, display=True) == (
        "hybrid/on-site: Lisbon, Porto; remote: Portugal; unknown: check"
    )
    anywhere = WorkLocations((), ("any",), "reject")
    assert format_work_locations(anywhere) == "hybrid/on-site: none; remote: any; unknown: reject"
    assert format_work_locations(anywhere, display=True) == (
        "hybrid/on-site: none; remote: any country; unknown: reject"
    )
    assert format_work_locations(WorkLocations()) == "(none)"
    assert format_work_locations(WorkLocations(), display=True) == "(none)"
    assert format_work_locations(WorkLocations(unknown_mode="reject")) == "(none); unknown: reject"


def test_formatted_work_locations_parse_back():
    for wl in (
        WorkLocations(("Lisbon", "Porto"), ("portugal", "usa"), "check"),
        WorkLocations((), ("any",), "reject"),
        WorkLocations(("Munich",), (), "check"),
    ):
        for display in (False, True):
            assert parse_work_locations(format_work_locations(wl, display=display), WorkLocations()) == wl
