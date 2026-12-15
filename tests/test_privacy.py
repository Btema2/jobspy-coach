"""Regression guards: tracked files must not contain machine-specific or personal identifiers."""
import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Machine-specific absolute paths / service users that leak the developer's environment.
LEAK_PATTERNS = [
    re.compile(r"/home/[A-Za-z0-9._-]+/"),
    re.compile(r"file:///"),
    re.compile(r"^\s*(User|Group)=(?!<)\S+", re.MULTILINE),
]


def _tracked_text_files():
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("git metadata unavailable")
    out = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    for rel in out:
        if rel == "tests/test_privacy.py":
            continue
        path = ROOT / rel
        if path.suffix in {".py", ".md", ".json", ".toml", ".example", ".txt", ".yml", ".yaml"} or path.name.startswith(".env"):
            if path.exists():
                yield rel, path.read_text(encoding="utf-8", errors="ignore")


def test_tracked_files_have_no_machine_specific_paths_or_users():
    offenders = []
    for rel, text in _tracked_text_files():
        for pat in LEAK_PATTERNS:
            m = pat.search(text)
            if m:
                offenders.append(f"{rel}: {m.group(0).strip()!r}")
    assert not offenders, "Machine-specific identifiers in tracked files:\n" + "\n".join(offenders)


# Lowercase sha256 digests of a home region's and its capital's tokens (both spellings each), so they are not
# spelled out in tracked files: tests, the README and .env.example use neutral places only.
HOME_REGION_DIGESTS = {
    "d488c170e99aa6a388b9bcc660e5156e093ccc193c1458fb4b7731c193497023",
    "16d796e266fedd50b30c8157d04364b347ace9d1c56808c5f992ef34b9fc69f5",
    "9fbaf5bf9f7b720a51130d616c21bb12447b6e3e69bd023638700b05ff2aed5d",
    "dd2eebf09670f97b4af9086aa1993147033fcdc526c9645ec349b2f47eaec164",
}
# The same places in Cyrillic (Ukrainian and Russian): the capital's noun cases and adjective forms, then the
# region's noun and adjective forms, lower case.
HOME_REGION_DIGESTS |= {
    "f4b1d8957f0fba943abdc09a1339e3d802df64d220afda43b96ea1b6ffa2dadc",
    "c18b8d0e3f7e90d71e7cb292453ff9b773fd5e01858885bb4bfb26f165fbc539",
    "cadb9b4432d6fa20a66c6ae6d8d63c977f205b512f247ecc5311e580c1c272e9",
    "2450fb91ede273378facd67ec685a689cd811af0483af5cb689c4f98868919c2",
    "694e3b00da1547e3fe5465af0a84e6c29bf32bbda7aadecda44516d9b09af4f1",
    "67e26deba984786b9a3ebe04eae592a64869692869bfdd3064505208eb598ef5",
    "d678eb330d84d9b382d03a2624f37f65ee06d4ec2db072d0e19653eac85b790c",
    "0d79f17f79e8d6f8031b293c941e41c6501675128e254c99190c2171efc2dd7b",
    "6cd4e59e2b7936527257d2d761d90fc70cd0e113e562865becee9b9c919c740a",
    "d3a024434f494be24358234d76240bd3d80f682ea776087cd9a9da7278e1ede0",
    "4295909ca512256a76fab67b266d255ef4f3a2dcae83d2ac1c20ee6444552012",
    "c833a18b8cdb7f3ebb4541c97f699304de21918d1433787e7e95bb6c2758782c",
    "4e8d143aeb3c5b3fc3c6f81eee271c151d3ed5069a89c5a6629da760273b0404",
    "fe25dc6c06729ef094134227e04650cdcf06d0cd25e5058829ded511d0e0579e",
    "06e9d8b47035926d4c4d831b9bf01a59c993ef0f5c733a6de5caf7361f18b741",
    "14f5bf90d2897235e337d4ddeda4c039b970e362774380718669e82a7d0aae81",
    "326741f9c93b73dd1a6cca49ba387a87f40a5eb17c5063e531bcaa799361f5e6",
    "3c4a98cadf48a12955d8c5424973209c288f6213fb0033a11a221f074784b9ff",
    "5d8c9168b408417680ae868326aed4f95bb33eab8bfaaf607a3f53e31dbfdab0",
    "daec06f46296a693a679915e5876e09f7cedc9ba0370e35d26c31857ebf69e29",
    "0a11ce66e19a721f93e418950f747f9adfda5fc67e41a76e3602bbf7b41dd73f",
    "8ee3bfd78f592237d70cd5f6a12a908e4b042cb8827cd9e9cba0b861d51bbdff",
    "80cd031bad37c67b702512148d94e15ab6f25189d90c521d2c91dc718b7e3a51",
    "de2de5bc2b9c6b36dfb9d3c02871724a5798840c956c887a82c78fee5e5bf391",
    "11b0415c5855b9719755de285b97ad64c5331cfc85e643de6b7242e220ce4e04",
    "543af65a383223d2974fdf99854066c530eb7bbf31af189e3f5d3c1084030098",
    "e2da503b378e6d03fc720cd6397baa0a21b53e546c909a8eb76c8984f07ed044",
    "9dd5a44f3161c8c3c065395b7d6fb1c6b66c143bd9206cbb5d7ecf3d77e316df",
}
# Letters of any script (no digits, no underscore), so a non-Latin spelling is one token too.
_WORD_RE = re.compile(r"[^\W\d_]+")


def _token_digests(text: str) -> set:
    return {hashlib.sha256(t.lower().encode("utf-8")).hexdigest() for t in _WORD_RE.findall(text)}


def test_token_digests_read_words_of_any_script():
    def digest(word: str) -> str:
        return hashlib.sha256(word.encode("utf-8")).hexdigest()

    assert _token_digests("Робота в Лісабоні.") == {digest("робота"), digest("в"), digest("лісабоні")}
    assert _token_digests("Lisbon_2026, PORTO") == {digest("lisbon"), digest("porto")}


def test_env_example_has_neutral_timezone():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "TIMEZONE=UTC" in text
    assert not _token_digests(text) & HOME_REGION_DIGESTS


def test_tests_use_neutral_places():
    offenders = [rel for rel, text in _tracked_text_files()
                 if rel.startswith("tests/") and _token_digests(text) & HOME_REGION_DIGESTS]
    assert not offenders, f"tests name a home region or city (use neutral places): {offenders}"


# Lowercase sha256 digests of real organisation/borough tokens, so the names are not spelled out in tracked files.
FORBIDDEN_TOKEN_DIGESTS = {
    "cbe2275d90e3604c3cf933c9c5601b012644c621843609c8bb39cae40b0ea756",
    "335cd93d3ef7754196551357b1a47d670e9b6d7499d063d545a90c7f99e6086b",
    "e39c6386825bef98a3df9cac493f674d78aa775d442d5f59bbaf735e708c51d4",
    "9fbaf5bf9f7b720a51130d616c21bb12447b6e3e69bd023638700b05ff2aed5d",
}


def test_readme_and_dedup_fixtures_carry_no_real_org_or_home_city_examples():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert not _token_digests(readme) & HOME_REGION_DIGESTS, "README.md names a home region or city"
    for rel in ("README.md", "tests/test_dedup.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        tokens = re.findall(r"[A-Za-z]+", text)
        digests = {hashlib.sha256(t.lower().encode("utf-8")).hexdigest() for t in tokens}
        hits = digests & FORBIDDEN_TOKEN_DIGESTS
        assert not hits, f"{rel} contains forbidden tokens (sha256 digests): {sorted(hits)}"


# --- masking of personal data before text goes to an LLM (src/bot/privacy.py) -------------------------

import pytest  # noqa: E402

from src.bot.privacy import (  # noqa: E402
    CONSENT_NOTICE,
    CONSENT_VERSION,
    mask_all,
    mask_links,
    mask_personal_data,
    strip_contact_header,
)


def test_masks_email_and_phones():
    text = "Mail a.b@example.org or call +48 123 456 789, (030) 1234-5678 or 0612345678 today."

    masked, count = mask_personal_data(text)

    assert masked == "Mail [email] or call [phone], [phone] or [phone] today."
    assert count == 4


def test_masks_phone_variants_and_counts_each():
    masked, count = mask_personal_data("x.y+tag@sub.example.co.uk / +1.555.123.4567 / 555-123-4567 / 0049 30 123 456 78")
    assert masked == "[email] / [phone] / [phone] / [phone]"
    assert count == 4


def test_leaves_dates_years_salaries_and_ids():
    text = "2019-2024, 2024-11-18, 120000-150000, EUR 4,500, ISO 9001, <ROLE>2024, v1.2.3, 12:30-14:00"

    masked, count = mask_personal_data(text)

    assert masked == text
    assert count == 0


def test_never_masks_a_run_inside_a_longer_token():
    for text in ("ID0612345678", "0612345678X", "ref_0612345678", "a1234567890123456789"):
        assert mask_personal_data(text) == (text, 0)
    assert mask_personal_data("12345678") == ("12345678", 0)  # 8 digits: too short
    assert mask_personal_data("1234567890123456") == ("1234567890123456", 0)  # 16 digits: too long


@pytest.mark.parametrize("number", [
    "+49 15112345678", "+48 600123456", "030 12345678", "+44 7700 900123", "030/1234567", "0612345678",
    "+48 123 456 789", "(030) 1234-5678", "+1 (555) 123-4567", "555.123.4567", "123456789", "123456789012345",
    "+49 (0) 30 1234567",
])
def test_masks_common_phone_formats(number):
    assert mask_personal_data(f"call {number} now") == ("call [phone] now", 1)


@pytest.mark.parametrize("text", [
    "2024-11-18", "2024-11-18 10:30", "2024-11-18 10:30:00", "10:30", "2019-2024", "120000-150000", "EUR 4,500",
    "18.11.2024 10.30", "18/11/2024", "2019 2020 2021", "12:30-14:00", "ISO 9001", "v1.2.3", "12345678",
    "1234567890123456", "12 34 56",
])
def test_phone_rule_keeps_dates_years_and_salary_ranges(text):
    assert mask_personal_data(f"see {text} ok") == (f"see {text} ok", 0)


def test_phone_over_masking_is_documented_best_effort():
    # Recall over precision: bare reference numbers and IP addresses look like phone numbers.
    assert mask_personal_data("ref 123456789") == ("ref [phone]", 1)
    assert mask_personal_data("host 192.168.100.200") == ("host [phone]", 1)


def test_phone_separators_are_single_characters():
    assert mask_personal_data("+48  600 123 456") == ("+48  [phone]", 1)  # a double space ends the number
    assert mask_personal_data("600,123,456") == ("600,123,456", 0)


def test_empty_and_plain_text_unchanged():
    assert mask_personal_data("") == ("", 0)
    assert mask_personal_data("I want <ROLE> work in <MARKET>.") == ("I want <ROLE> work in <MARKET>.", 0)


def test_consent_version_is_3():
    assert CONSENT_VERSION == 3  # v3 discloses feedback replies (stored 60 days, used in the scoring prompt)


def test_consent_notice_discloses_feedback():
    assert "feedback" in CONSENT_NOTICE and "60 days" in CONSENT_NOTICE
    assert "title and company" in CONSENT_NOTICE and "scores later postings" in CONSENT_NOTICE


def test_consent_notice_names_providers():
    notice = CONSENT_NOTICE
    assert "NVIDIA NIM" in notice and "OpenRouter" in notice
    assert "free" in notice.lower() and "logging" in notice.lower() and "training" in notice.lower()
    assert "names" in notice and "addresses" in notice and "phone numbers" in notice
    assert "e-mail addresses" in notice and "masked" in notice
    assert "stored profile" in notice and "persona" in notice and "not masked" in notice


def test_masking_is_linear_on_hostile_input():
    import time

    hostile = [
        "1-" * 10000 + "a", "a." * 10000, "a@" + "b." * 5000, "(1) " * 5000 + "z", "1/" * 10000 + "a",
        "12 " * 7000 + "x", "1" * 20480, "+" * 20480, "2024-11-18 " * 1800, "(" * 20480, "1 (" * 6000,
        "12.34." * 3400 + "z", "a@b." * 5000,
    ]
    for text in hostile:
        assert len(text) <= 21100
        started = time.monotonic()
        mask_personal_data(text)
        assert time.monotonic() - started < 0.5, text[:12]


def test_notice_mentions_cv_and_local_storage():
    notice = CONSENT_NOTICE
    assert "CV" in notice
    assert "24 hours" in notice and "stored" in notice
    assert "locally" in notice or "local" in notice
    assert "NVIDIA NIM" in notice and "OpenRouter" in notice  # existing sentences kept


def test_mask_links_urls_handles_paths():
    text = (
        "see https://x.y/z?q=1 and www.site.com or @name plus linkedin.com/in/john-doe, "
        "github.com/someone/repo and http://example.com."
    )
    masked = mask_links(text)
    assert masked == "see [link] and [link] or [handle] plus [link], [link] and [link]."


def test_mask_links_leaves_plain_text_and_non_latin_alone():
    for text in (
        "", "I want <ROLE> work in <MARKET>.", "node.js and C++ at 9.5", "name@", "a @ b",
        "Привіт, шукаю роботу в Києві", "我想找一份工作", "Szukam pracy w Łodzi, über mich", "日本語のテキスト。",
    ):
        assert mask_links(text) == text
        assert mask_all(text) == text


def test_mask_links_handles_with_unicode_and_dots():
    assert mask_links("ping @імя_1 now") == "ping [handle] now"
    assert mask_links("ping @first.last now") == "ping [handle] now"
    assert mask_links("end @first.") == "end [handle]."


def test_mask_links_is_linear():
    import time

    hostile = [
        "www." * 25000, "http://" * 14000, "@" * 100000, "@a" * 50000, "a." * 50000, "https://" + "." * 99990,
        "linkedin.com/" * 7000, "a.b." * 25000 + "@", "x@" * 50000, "(" * 100000, "https://a/" + "(" * 99000,
        "github.com" * 10000, "-" * 100000, "a.b/" * 25000, "a." * 50000 + "b/", "a.a." * 25000, "a-" * 50000, "x.yz/" + "(" * 99000,
    ]
    for text in hostile:
        started = time.monotonic()
        mask_links(text)
        mask_all(text)
        assert time.monotonic() - started < 1.0, text[:12]


def test_mask_all_masks_email_phone_and_links():
    text = "Mail jane@example.com, call +48 123 456 789, see https://example.com/me and @jane_doe."
    assert mask_all(text) == "Mail [email], call [phone], see [link] and [handle]."


def test_mask_all_does_not_turn_email_into_handle():
    assert mask_all("write to jane@example.com") == "write to [email]"


def test_strip_contact_header_with_heading():
    text = "JANE DOE\nContact: jane@example.com\n+48 123\n\nSummary\nCareer coach.\nExperience\nWork."
    assert strip_contact_header(text) == "Summary\nCareer coach.\nExperience\nWork."


def test_strip_contact_header_heading_variants():
    for heading in ("EXPERIENCE", "Work Experience:", "Освіта", "Doświadczenie zawodowe", "Berufserfahrung", "Formación", "Compétences"):
        text = f"JANE DOE\n123 Example Street\n{heading}\nbody"
        assert strip_contact_header(text) == f"{heading}\nbody"


def test_strip_contact_header_long_line_is_not_a_heading():
    text = "A\nB\nSummary of everything I did in my long career over many years\nSkills\nx"
    assert strip_contact_header(text) == "Skills\nx"


def test_strip_contact_header_without_heading_drops_six_lines():
    lines = [f"line {i}" for i in range(1, 10)]
    assert strip_contact_header("\n".join(lines)) == "line 7\nline 8\nline 9"


def test_strip_contact_header_without_heading_counts_non_empty_lines():
    text = "\n".join(["a", "", "b", "c", "", "d", "e", "f", "", "g"])
    assert strip_contact_header(text) == "g"


def test_strip_contact_header_only_header_returns_empty():
    assert strip_contact_header("JANE DOE\nexample street\n+48 123") == ""
    assert strip_contact_header("") == ""


def test_uppercase_name_is_header():
    assert strip_contact_header("JANE DOE\nSummary\nHello") == "Summary\nHello"


def test_contact_colon_is_header():
    assert strip_contact_header("Name\nContact:\nx@y.z\nSkills\nPython") == "Skills\nPython"


def test_line_one_is_never_a_heading():
    assert strip_contact_header("Summary\na\nb\nc\nd\ne\nf\ng") == "f\ng"
    assert strip_contact_header("Summary\nname\nEducation\nx") == "Education\nx"


def test_strip_contact_header_keeps_non_latin_body():
    assert strip_contact_header("Імʼя\nКонтакти\nДосвід\nПрацював у Києві") == "Досвід\nПрацював у Києві"


def test_mask_links_is_case_insensitive():
    assert mask_links("HTTP://EXAMPLE.COM and WWW.Site.COM/path and HTTPS://X.Y/Z") == "[link] and [link] and [link]"


def test_mask_links_path_links_without_scheme():
    for link in ("janedoe.io/work", "jane.doe.dev/portfolio", "goo.gl/abc", "tinyurl.com/abc", "lnkd.in/x1", "ow.ly/q", "bit.ly/z"):
        assert mask_links(f"see {link} now") == "see [link] now"
        assert mask_links(f"see {link}.") == "see [link]."


def test_mask_links_keeps_bare_names_and_numbers():
    for text in ("Vue.js", "ASP.NET", "node.js", "I use Vue.js and ASP.NET and node.js daily", "v1.2/3", "9.5/10", "1.2.3/4", "and/or", "CI/CD"):
        assert mask_links(text) == text


def test_mask_all_email_does_not_swallow_a_following_scheme():
    assert mask_all("jane@example.comhttps://x.y/z") == "[email][link]"
    assert mask_all("jane@example.com https://x.y/z") == "[email] [link]"
    assert mask_all("jane@example.com") == "[email]"
    assert mask_all("jane@example.org/path") == "[email]/path"


def test_notice_does_not_overpromise_links():
    assert "http or www" in CONSENT_NOTICE and "with a path" in CONSENT_NOTICE and "profile sites" in CONSENT_NOTICE


@pytest.mark.parametrize("text", [
    "Node.js/TypeScript developer", "ASP.NET/C# engineer", "Next.js/React lead", "Vue.js/Nuxt developer",
    "VB.NET/SQL analyst", "ADO.NET/EF developer", "Express.js/MongoDB backend",
])
def test_tech_names_with_a_slash_are_not_links(text):
    assert mask_all(text) == text


@pytest.mark.parametrize("link", [
    "example.com/path", "linkedin.com/in/someone", "janedoe.io/work", "jane.example.net/cv", "site.org/a",
    "someone.js.org/x",
])
def test_scheme_less_links_are_still_masked(link):
    assert mask_all(f"see {link} now") == "see [link] now"
