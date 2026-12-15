"""Place helpers: folding, the city alias table, job city / country / display (pure, no network)."""
import ast

import pytest

from src.evaluator import places
from src.evaluator.places import (
    CITIES,
    city_key,
    display_place,
    fold_place,
    job_city,
    job_country,
)
from src.profile.compiler import KNOWN_COUNTRIES, expanded_query_id


# --- fold_place ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("  Lisbon  ", "lisbon"),
        ("MÜNCHEN", "munchen"),
        ("Łódź", "lodz"),
        ("Kraków", "krakow"),
        ("Wrocław", "wroclaw"),
        ("København", "kobenhavn"),
        ("Đakovo", "dakovo"),
        ("Großstadt", "grossstadt"),
        ("Ærø", "aero"),
        ("Œuvre", "oeuvre"),
        ("Diyarbakır", "diyarbakir"),
        ("București", "bucuresti"),
        ("Lisbon (Hybrid)", "lisbon"),
        ("Porto   (on site)  area", "porto area"),
        ("Genève\t\nCity", "geneve city"),
        ("", ""),
    ],
)
def test_fold_place(text, expected):
    assert fold_place(text) == expected


# --- the city table --------------------------------------------------------------------------------


def test_city_table_countries_are_known_countries():
    assert len(CITIES) >= 20
    for name, (country, aliases) in CITIES.items():
        assert country in KNOWN_COUNTRIES, name
        assert isinstance(aliases, tuple)


def test_city_table_folded_names_do_not_collide():
    seen = {}
    for name, (_, aliases) in CITIES.items():
        for spelling in (name,) + aliases:
            key = fold_place(spelling)
            assert seen.setdefault(key, name) == name, spelling


def test_places_does_not_import_the_profile_package():
    tree = ast.parse(open(places.__file__, encoding="utf-8").read())
    imported = [
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    ]
    assert not any((name or "").startswith("src.profile") for name in imported)


# --- city_key --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "a, b",
    [
        ("Kraków", "Cracow"),
        ("Krakow", "KRAKÓW"),
        ("München", "Munich"),
        ("Muenchen", "Munich"),
        ("Wien", "Vienna"),
        ("Łódź", "Lodz"),
        ("Lisboa", "Lisbon"),
        ("Oporto", "Porto"),
        ("Köln", "Cologne"),
        ("Zürich", "Zurich"),
        ("Genf", "Geneva"),
        ("Den Haag", "The Hague"),
        ("Praha", "Prague"),
        ("Kiev", "Kyiv"),
        ("Greater Munich Metropolitan Area", "Munich"),
        ("Lisbon Metropolitan Area", "Lisbon"),
        ("Greater Lisbon", "Lisbon"),
        ("Vienna Area", "Wien"),
        ("Porto Region", "Porto"),
        ("Frankfurt am Main", "Frankfurt"),
        ("Wrocław woj. dolnośląskie", "Wroclaw"),
        ("Łódź województwo łódzkie", "Lodz"),
    ],
)
def test_city_key_folds_aliases_and_suffixes(a, b):
    assert city_key(a) == city_key(b)


def test_city_key_canonical_and_unknown():
    assert city_key("Cracow") == "krakow"
    assert city_key("München") == "munich"
    assert city_key("  Lyon ") == "lyon"
    assert city_key("Coimbra (Hybrid)") == "coimbra"
    assert city_key("Lisbon") != city_key("Porto")
    assert city_key("Pomeranian Voivodeship") == "pomeranian"  # a province alone: the word is removed
    assert city_key("Wrocław woj. dolnośląskie") == "wroclaw"  # a province after the city is cut off


# --- job_city --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "location, expected",
    [
        ("Lisbon, Lisbon, Portugal", "Lisbon"),
        ("München, Bayern, Germany", "München"),
        ("Kraków, Małopolskie, Poland", "Kraków"),
        ("Vienna, Austria", "Vienna"),
        ("Porto (Hybrid), Portugal", "Porto"),
        ("Greater Munich Metropolitan Area", "Munich"),
        ("Lisbon Metropolitan Area", "Lisbon"),
        ("Wrocław, woj. dolnośląskie", "Wrocław"),
        ("Łódź woj. łódzkie", "Łódź"),
        ("Gdańsk, Pomorskie, Poland", "Gdańsk"),
        ("Gdańsk woj. pomorskie", "Gdańsk"),
        ("New York, NY, United States", "New York"),
        ("  Coimbra  ", "Coimbra"),
    ],
)
def test_job_city(location, expected):
    assert job_city(location) == expected


@pytest.mark.parametrize(
    "location",
    [
        None, "", "   ", "Portugal", "Germany", "Deutschland", "Remote", "remote", "Anywhere", "Worldwide",
        "Europe", "EMEA", "EU", "Remote, Portugal", "Fully remote", "Home office", "North America",
        "woj. pomorskie, Poland", "Pomeranian Voivodeship, Poland", "(Remote)",
    ],
)
def test_job_city_none_for_countries_regions_and_remote(location):
    assert job_city(location) is None


# --- job_country -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "location, expected",
    [
        ("Lisbon, Lisbon, Portugal", "portugal"),
        ("München, Bayern, Germany", "germany"),
        ("Kraków, Małopolskie, Poland", "poland"),
        ("Vienna, Austria", "austria"),
        ("Portugal", "portugal"),
        ("Remote, Portugal", "portugal"),
        ("Remote (Portugal)", "portugal"),
        ("New York, NY, United States", "usa"),
        ("Greater Munich Metropolitan Area", "germany"),  # through the city table
        ("Wrocław, woj. dolnośląskie", "poland"),
        ("Gdańsk, Pomorskie, Poland", "poland"),
        ("Gdańsk woj. pomorskie", "poland"),  # through the city table
        ("Wien", "austria"),
        ("Cracow", "poland"),
        ("Lisboa", "portugal"),
    ],
)
def test_job_country_from_location(location, expected):
    assert job_country(location, None, None) == expected


def test_job_country_prefers_a_country_in_the_location_over_the_city_table():
    # a city table entry never overrides a country the location states
    assert job_country("Porto, Spain", None, None) == "spain"
    assert job_country("London, Ontario, Canada", None, None) == "canada"
    assert job_country("London, Ontario, Canada", "London", None) == "canada"  # nor the office city's entry
    assert job_country("Dublin, OH", "Dublin", None) == "usa"


@pytest.mark.parametrize(
    "location, expected",
    [
        ("Dublin, OH", "usa"),  # python-jobspy's US form "City, ST"
        ("Dublin, OH (Hybrid)", "usa"),
        ("London, UK", "uk"),  # a country named exactly wins over the US form
        ("London, Ontario, Canada", "canada"),
        ("Remote (Portugal)", "portugal"),
        ("Austin, TX", "usa"),
        ("Washington, DC", "usa"),
        # two upper-case letters that are no US state code: not the US form
        ("Remote, EU", None),
        ("Lisbon, PT", None),
        ("Vienna, AT", None),
        ("London, ON", None),
        ("Dublin, oh", None),  # lower case: not the US form
        ("Dublin, Columbus, OH", None),  # three segments: not the US form
        ("Lisbon", None),
        ("OH", None),
        (None, None),
    ],
)
def test_location_country_reads_only_the_location_text(location, expected):
    assert places.location_country(location) == expected


def test_us_state_codes_are_the_50_states_and_dc():
    codes = places.US_STATE_CODES
    assert isinstance(codes, frozenset) and len(codes) == 51
    assert {"OH", "TX", "CA", "NY", "DC", "WY"} <= codes
    assert not {"EU", "PT", "AT", "ON", "UK", "PR"} & codes
    assert all(len(code) == 2 and code.isupper() for code in codes)


def test_a_remote_job_in_a_listed_country_is_not_read_as_the_usa():
    from src.evaluator.scoring import ScoringPolicy, JobFacts, decide_fit
    from src.profile.snapshot import WorkLocations

    policy = ScoringPolicy(system_prompt="P", work_locations=WorkLocations((), ("portugal", "austria"), "check"))
    for location, query in (("Lisbon, PT", None), ("Vienna, AT", None)):
        fit = decide_fit(JobFacts("remote", None), location=location, remote_verified=False,
                         source_query=query, policy=policy)
        assert (fit.location, fit.location_reason) == ("ok", "remote_ok"), location
    remote_eu = decide_fit(JobFacts("remote", None), location="Remote, EU", remote_verified=False,
                           source_query=None, policy=policy)
    assert (remote_eu.location, remote_eu.location_reason) == ("unclear", "remote_country_unknown")


def test_job_country_office_city_before_job_city():
    assert job_country("Remote", "Munich", None) == "germany"
    assert job_country("Lisbon", "München", None) == "germany"
    assert job_country("Remote", "Coimbra", None) is None


def test_job_country_from_the_source_query():
    with_country = expanded_query_id("<ROLE>", "<TERM>", "DACH", "austria") + "|indeed"
    assert job_country("Remote", None, with_country) == "austria"

    market_only = expanded_query_id("<ROLE>", "<TERM>", "Portugal") + "|linkedin"
    assert job_country("Remote", None, market_only) == "portugal"

    remote_only = expanded_query_id("<ROLE>", "<TERM>", "Portugal (remote only)") + "|google"
    assert job_country(None, None, remote_only) == "portugal"

    region = expanded_query_id("<ROLE>", "<TERM>", "Europe") + "|linkedin"
    assert job_country("Remote", None, region) is None


@pytest.mark.parametrize("source", [None, "", "Q-1|linkedin", "pinned query|indeed", "role=x|linkedin", "junk"])
def test_job_country_unusable_source_query(source):
    assert job_country("Remote", None, source) is None


def test_job_country_location_wins_over_source_query():
    source = expanded_query_id("<ROLE>", "<TERM>", "Portugal") + "|linkedin"
    assert job_country("Vienna, Austria", None, source) == "austria"


# --- display_place ---------------------------------------------------------------------------------


def test_display_place_hybrid_and_onsite():
    for mode in ("hybrid", "onsite"):
        assert display_place("Porto", "Lisbon, Lisbon, Portugal", mode) == "Porto"
        assert display_place("  ", "Lisbon, Lisbon, Portugal", mode) == "Lisbon"
        assert display_place(None, "Greater Munich Metropolitan Area", mode) == "Munich"
        assert display_place(None, "Portugal", mode) == "Portugal"
        assert display_place(None, "Remote, Deutschland", mode) == "Germany"
        assert display_place(None, "Remote", mode) is None
        assert display_place(None, None, mode) is None


@pytest.mark.parametrize(
    "office_city, location, expected",
    [
        ("Remote", "Porto, Porto, Portugal", "Porto"),  # a remote word is no office city: the job's city shows
        ("Europe", "Porto, Porto, Portugal", "Porto"),
        ("Lisbon, Portugal", "Remote", "Lisbon"),  # read like a job location: its city
        ("Lisbon (Hybrid)", None, "Lisbon"),
        ("Remote", "Remote, Portugal", "Portugal"),
        ("Germany", "Remote", "Germany"),  # no city anywhere: the country the office names
    ],
)
def test_display_place_reads_the_office_city_like_the_decision(office_city, location, expected):
    assert display_place(office_city, location, "hybrid") == expected


@pytest.mark.parametrize(
    "office_city, location, work_mode, source_query, expected",
    [
        # unknown work mode: the decision reads only the job's own city
        ("Hamburg", "Berlin, Germany", "unknown", None, "Berlin"),
        ("Berlin", "Hamburg, Germany", "unknown", None, "Hamburg"),
        ("Berlin", "Germany", "unknown", None, "Germany"),  # no job city: the country the location names
        ("Berlin", "Remote", "unknown", None, None),
        # no facts (an answer without a work mode): the job's city, as for unknown
        (None, "Munich, Bavaria, Germany", None, None, "Munich"),
        (None, "Portugal", None, None, "Portugal"),
        # remote: the country the remote decision read, never the office city
        ("Lisbon", "Remote, Germany", "remote", None, "Germany"),
        ("Lisbon", "Remote", "remote", None, "Portugal"),  # the office city's table country
        (None, "Remote", "remote", "role=x;term=y;market=Austria|linkedin", "Austria"),
        (None, "Remote", "remote", None, None),
    ],
)
def test_display_place_shows_the_place_the_decision_read(office_city, location, work_mode, source_query, expected):
    assert display_place(office_city, location, work_mode, source_query) == expected


@pytest.mark.parametrize(
    "office_city, location, expected",
    [
        ("Munich, Germany", "United States", ("Munich", "germany")),
        ("London", "Dublin, County Dublin, Ireland", ("London", None)),  # the location is about another city
        ("Munich", "Germany", ("Munich", None)),  # a country-only location says nothing about the office city
        ("London", "London, Ontario, Canada", ("London", "canada")),  # same city: the location's country
        ("Dublin", "Dublin, OH", ("Dublin", "usa")),
        ("London, Ontario, Canada", "London, United Kingdom", ("London", "canada")),  # its own country wins
        (None, "London, Ontario, Canada", ("London", "canada")),
        ("Remote", "Vienna, Austria", ("Vienna", "austria")),
        (None, "Austria", (None, None)),
    ],
)
def test_place_city_and_country_reads_the_country_of_the_text_the_city_came_from(office_city, location, expected):
    assert places.place_city_and_country(office_city, location) == expected


def test_place_city_is_the_city_the_decision_reads():
    assert places.place_city("Remote", "Porto, Porto, Portugal") == "Porto"
    assert places.place_city("Munich, Bavaria, Germany", "Lisbon") == "Munich"
    assert places.place_city(None, "Remote") is None
