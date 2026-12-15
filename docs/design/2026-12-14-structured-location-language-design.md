# Structured work locations and language levels, decided in code — design

Status: implemented (2026-12-14). Branch: `feature/structured-location-language`.
`AGENTS.md` and `README.md` are updated with this change.

Privacy: every example in this file, in tests, in commit messages and in the PR is neutral (Lisbon / Portugal,
Munich / Germany, `en C1, de B1, es native`). Never use a real candidate's cities, countries or languages.

## 1. Why

A candidate's location wish ("hybrid only in <CITY>, otherwise fully remote in <COUNTRY>") and language levels
("English B2, ...") existed only as prose in `persona` / `dealbreakers`. The model applied that prose inconsistently:
LinkedIn never reports remote (`remote_status` stays `unverified`), so most non-<CITY> LinkedIn jobs were hard-rejected
as "hybrid outside <CITY>"; "fluent English" was read as C1 for a B2 candidate; most jobs of a few days were
hard-rejected and the user saw silence. Nothing structured said why, so nothing could be re-scored without new LLM
calls.

## 2. Decisions

The model **extracts facts** (work mode, office city, required language levels). **Code decides** against structured
candidate preferences, the same way every time, stores the verdicts and explains them. Changing a preference
re-scores recent jobs from the stored facts, with no LLM call.

**Empty preferences mean today's behaviour, byte-identical**: the same system prompt (pinned by a golden fixture
captured before this change), the same scores, the same alert and digest text (the existing golden fixture
`tests/fixtures/legacy_alert_strings.json` stays unchanged).

### 2.1 Profile fields (snapshot schema 3)

New dataclasses in `src/profile/snapshot.py`:

```python
LANGUAGE_LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2", "native")
UNKNOWN_MODES = ("check", "reject")
ANY_COUNTRY = "any"

@dataclass(frozen=True)
class CandidateLanguage:
    code: str   # ISO 639-1, two lower-case letters
    level: str  # one of LANGUAGE_LEVELS

@dataclass(frozen=True)
class WorkLocations:
    hybrid_onsite_cities: Tuple[str, ...] = ()   # display names as the user typed them
    remote_countries: Tuple[str, ...] = ()       # KNOWN_COUNTRIES keys, or exactly ("any",)
    unknown_mode: str = "check"
    @property
    def is_set(self) -> bool: return bool(self.hybrid_onsite_cities or self.remote_countries)
```

`ProfileFields` gets two fields at the end: `candidate_languages: Tuple[CandidateLanguage, ...] = ()` and
`work_locations: WorkLocations = WorkLocations()`. "Set" means: `candidate_languages` non-empty;
`work_locations.is_set`.

- Dict / YAML shape (inside `profile:`): `candidate_languages: [{code, level}]`,
  `work_locations: {hybrid_onsite_cities: [..], remote_countries: [..], unknown_mode: check}`; strict keys like the
  rest; both optional on input (defaults when missing).
- `SNAPSHOT_SCHEMA = 3`. `upgrade_snapshot_dict` accepts stamps 1, 2 and 3; 1 and 2 get the existing definition-text
  upgrade (unchanged behaviour) and the new fields' defaults; the stamp becomes 3. Older binaries refuse stamp 3
  (existing behaviour for a newer stamp).
- Storage: migration 8 `structured_fit` adds `profile.candidate_languages TEXT NOT NULL DEFAULT '[]'` and
  `profile.work_locations TEXT NOT NULL DEFAULT '{}'` (JSON; `'{}'` decodes to `WorkLocations()`), plus the job
  columns of 2.4. `ProfileStore` encodes / decodes them; a damaged JSON value is a `ProfileCompileError` like any
  unreadable row.
- Validation (`ops.validate_snapshot`): language code `^[a-z]{2}$`, level in `LANGUAGE_LEVELS`, no duplicate code, at
  most 20 languages (`MAX_CANDIDATE_LANGUAGES`); cities 1-80 characters, no control characters, no duplicate by
  `city_key`, at most 20 (`MAX_WORK_CITIES`); countries in `KNOWN_COUNTRIES` or `"any"` alone, no duplicates, at most
  60; `unknown_mode` in `UNKNOWN_MODES`.
- Normalisation (`ops.normalise_snapshot`): code stripped and lower-cased; level `a1`..`c2` upper-cased, `Native` ->
  `native`; cities whitespace-collapsed; countries through `canonical_country`; `Any` -> `any`; mode stripped and
  lower-cased.
- Ops: `SetField("candidate_languages", tuple_of_CandidateLanguage)` and `SetField("work_locations", WorkLocations)`
  (`_set_field` type-checks these two by type). Undo, restore, history and export / import need nothing else.
- Diff: `candidate_languages: (none) -> en C1, de B1, es native` and
  `work_locations: (none) -> hybrid/on-site: Lisbon, Porto; remote: portugal; unknown: check`
  (formatters in `src/profile/preferences.py`; one line each, no newline).
- The backtest is unaffected.

### 2.2 Shared helpers

`src/profile/preferences.py` (pure):

- `LEVEL_RANK = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}`.
- `LEVEL_WORDS`, the one word-to-level table used everywhere (commands, interview display, translator prompt, rubric):
  `"mother tongue"`, `"first language"`, `"native"` -> native; `"advanced"`, `"proficient"`, `"proficiency"`,
  `"excellent"` -> C1; `"upper intermediate"`, `"upper-intermediate"`, `"very good"`, `"business"`, `"fluent"`,
  `"fluently"` -> B2; `"intermediate"`, `"conversational"` -> B1; `"basic"`, `"elementary"` -> A2; `"beginner"` -> A1.
  Matched case-insensitively on whole words, longest phrase first (so "upper intermediate" is not "intermediate").
- `level_from_text(text) -> Optional[str]`: a CEFR token (`b2`, `B2+`, `C1/C2` takes the first) or a table word.
- `level_table_text() -> str`: the table as one prompt sentence, generated from `LEVEL_WORDS` (so prompt and code
  cannot drift).
- `language_code(text) -> Optional[str]`: a two-letter code, or an English language name from
  `src.evaluator.rubric.LANGUAGE_NAMES` (case-insensitive).
- `parse_candidate_languages(text) -> Tuple[CandidateLanguage, ...]`: items split on `,` `;` newline; each item is a
  language (code or English name) plus a level (CEFR or table word); `none` / `clear` / `-` -> `()`. Problems raise
  `PreferenceError(ValueError)` with a short English message (unknown language, missing level, duplicate).
- `languages_in_text(text) -> Tuple[CandidateLanguage, ...]`: best-effort scan of free text (split on `,` `;` `/`
  newline and ` and `): a piece naming a language and a level gives one pair; the first pair per code wins. Used to
  show mapped levels on the interview confirm step.
- `parse_work_locations(text, current) -> WorkLocations`: sections split on `;` or newline, each `key: values`, values
  comma-separated. Keys: `hybrid`, `onsite`, `on-site`, `office`, `cities` -> cities; `remote` -> countries;
  `unknown` -> mode. `none` as a value empties that part; `remote: any` -> `("any",)`. Countries go through
  `src.bot.countries.resolve_country` (exact or unique prefix; a region such as Europe or an ambiguous / unknown name is
  an error naming it). Sections not given keep the current value; the whole text `none` / `clear` -> `WorkLocations()`.
  Unknown key -> error.
- `format_candidate_languages(langs, names=False)`: `en C1, de B1` or `English C1, German B1`; `(none)` when empty.
- `format_work_locations(wl, display=False)`: `hybrid/on-site: Lisbon; remote: portugal; unknown: check`
  (`display=True` uses country display names: `Portugal`, `any country`); `(none)` when not set.

`src/evaluator/places.py` (pure):

- `fold_place(text)`: case-folded, diacritics removed (NFKD plus `ł→l ø→o đ→d ß→ss æ→ae œ→oe ı→i`), parentheticals
  removed, whitespace collapsed.
- A small generic alias table `CITIES: Dict[str, Tuple[str, Tuple[str, ...]]]` (canonical English name -> (country
  key, aliases)), 32 European capitals and large cities, e.g. Kraków (Krakow, Cracow), Wrocław (Wroclaw),
  Gdańsk, Łódź (Lodz), Kyiv (Kiev), Lviv, Prague (Praha), Vienna (Wien), Munich (München, Muenchen),
  Cologne (Köln), Frankfurt (Frankfurt am Main), Zurich (Zürich), Geneva (Genève, Genf), Brussels (Bruxelles,
  Brussel), The Hague (Den Haag), Lisbon (Lisboa), Porto (Oporto), Rome (Roma), Milan (Milano), Copenhagen
  (København), Bucharest (București), Athens. Country keys are `KNOWN_COUNTRIES` values.
- `city_key(text) -> str`: `fold_place`, then a leading `greater ` and trailing `metropolitan area` / `area` /
  `region`, and voivodeship words (`voivodeship`, `wojewodztwo`, `woj.`) removed; an alias maps to its canonical key;
  an unknown city compares by its folded name.
- `job_city(location) -> Optional[str]`: the first comma segment of a job location, unless it is a country, a region
  or a remote word (`remote`, `anywhere`, `worldwide`, `europe`, `emea`, ...); display form (suffixes above removed).
- `job_country(location, office_city, source_query) -> Optional[str]`: a `KNOWN_COUNTRIES` key, from (1) a comma
  segment of the location that is a country name or alias (exact match only, `src.bot.countries.country_key`), else
  (2) the city table (office city, then job city), else (3) the source query (`<query id>|<board>`: an expanded id's
  `country=` part, else its `market=` name resolved exactly). A small local parser reads the id (no import of the
  profile compiler: that would be an import cycle).
- `display_place(office_city, location) -> Optional[str]`: office city, else job city, else the country display name.

`src.bot.countries` is stdlib-only and `src/bot/__init__.py` is empty, so importing it from the evaluator and profile
packages creates no cycle; it gets `country_key(text)` (exact name or alias, regions -> None).

### 2.3 Evaluation: the model extracts, it does not judge

`RubricInputs` gets `code_decides_location: bool = False` and `code_decides_languages: bool = False`
(`compile_profile` sets them from `work_locations.is_set` and `bool(candidate_languages)`). With both False the
rendered prompt is byte-identical to today's. Otherwise ("fact mode"):

- The bands name only the aspects the model still judges: WOW "... with compatible {aspects} terms" (the clause is
  dropped when both are decided by code); DIGEST drops "and the required language level is compatible with the
  candidate's languages" when languages are decided; MARGINAL "or a notable {aspects} mismatch" (dropped when both are
  decided); the remote-only hard-reject clause is dropped when location is decided (code covers it).
- A new instruction 7 asks for `work_mode` (`remote | hybrid | onsite | unknown`, from what the description says
  about where the work is done, not from the Location line alone), `office_city` (string or null) and
  `required_languages` (`[{code, level, required, quote}]`, `level` A1..C2 | native | null, `required: false` for
  "nice to have" / "a plus" / "an advantage", `quote` at most 80 characters), with the `level_table_text()` table,
  and tells the model not to judge the decided aspects, not to lower the score and not to set `hard_reject` for them,
  even when the persona or the dealbreakers mention them; dealbreakers still apply to everything else.
- All three facts are always asked in fact mode (so setting the other preference later can be re-decided from stored
  facts); the "do not judge" sentence names only the decided aspects.
- The OUTPUT FORMAT lists the three keys.

Schema (`src/evaluator/schemas.py`), all optional and lenient so old answers parse and a malformed extraction never
fails an evaluation: `work_mode: Optional[...] = None` (a before-validator maps `on-site`, `on site`, `office`,
`in office` -> `onsite`, `fully remote` -> `remote`; any other non-null value -> `unknown`); `office_city:
Optional[str] = None` (non-text or blank -> None, control characters removed, cut to 80); `required_languages:
List[OnErrorOmit[RequiredLanguageFact]] = []` (a non-list -> `[]`; an item whose code cannot be made a two-letter code
is dropped; an English name is mapped to its code; an unknown level -> null; a non-bool `required` -> true; `quote` cut
to 80). Pipeline-set fields (never trusted from the model, always overwritten): `location_verdict`,
`location_reason`, `language_verdict`, `language_checks`, `reject_cause`.

### 2.4 The decision (`src/evaluator/scoring.py`, pure)

`ScoringPolicy` gets `candidate_languages: Tuple[CandidateLanguage, ...] = ()` and
`work_locations: WorkLocations = WorkLocations()`; `extracts_facts` = either is set.

Location verdict (only when `work_locations.is_set`), with a reason code for the explanation:

| work mode | condition | verdict | reason |
|---|---|---|---|
| remote | `remote_countries == ("any",)` or the job country is listed | ok | `remote_ok` |
| remote | `remote_countries` empty | mismatch | `remote_not_wanted` |
| remote | job country known, not listed | mismatch | `remote_country_outside` |
| remote | job country unknown | unclear | `remote_country_unknown` |
| hybrid / onsite | `hybrid_onsite_cities` empty | mismatch | `onsite_not_wanted` |
| hybrid / onsite | city (office city, else job city) listed | ok | `city_ok` |
| hybrid / onsite | city known, not listed | mismatch | `city_outside` |
| hybrid / onsite | no city | unclear | `city_unknown` |
| unknown | board-verified remote (`remote_status == "verified"`) | as remote | as remote |
| unknown | job city listed | ok | `unknown_city_ok` |
| unknown | job city not listed | unclear | `unknown_city_outside` |
| unknown | no city | unclear | `unknown_no_city` |

Language verdict (only when `candidate_languages` is set), per required language (`required=false` never counts),
comparing `LEVEL_RANK`: the candidate lacks the language -> `gap`; required level null -> `ok`; candidate rank >=
required -> `ok`; one step below -> `stretch`; two or more -> `gap`. The job's verdict is the worst (`gap` > `stretch`
> `ok`; no required language -> `ok`). Every required language is kept as a `LanguageCheck(code, need, have,
verdict)` for display.

`FitDecision(location, location_reason, language, language_checks, reject, check_location, stretch)`:
`reject` = location mismatch, any gap, or unclear with `unknown_mode == "reject"`; `check_location` = unclear with
`"check"`; `stretch` = language stretch. `decide_fit(facts, *, location, remote_verified, source_query, policy)`
returns None when there are no facts or neither preference is set.

Score effects (constants at the top of `scoring.py`): `final_score(..., fit=None)` keeps today's order and adds, after
the title safety net: `fit.reject` -> `REJECT_CAP`; else `fit.stretch` -> `max(1.0, score - STRETCH_PENALTY)` with
`STRETCH_PENALTY = 1.0`; after rounding, the caps are collected and the lowest wins: the core cap (non-core role) and,
for `check_location` or `stretch`, `FIT_CAP = wow - 0.1` (no WOW). `decide_wow(..., fit=None)` also refuses a fit with
`reject`, `check_location` or `stretch`. With `fit=None` both functions are unchanged.

`reject_cause(*, hard_reject, raw, title_reason, fit) -> Optional[str]`: `title` (title safety net) > `location` >
`language` > `dealbreaker` (model `hard_reject` or raw score <= `REJECT_CAP`); None when the row is not rejected.

Stored per job (migration 8, nullable): `eval_work_mode`, `eval_office_city`, `eval_required_languages` (JSON facts),
`eval_location_verdict`, `eval_location_reason`, `eval_language_verdict`, `eval_language_checks` (JSON
`[{code, need, have, verdict}]`: the failing codes are the entries that are not `ok`), `eval_reject_cause` (always,
also without fact mode). Facts are stored only in fact mode, so `eval_work_mode IS NOT NULL` means "has facts".

### 2.5 Re-scoring without LLM

`rebucket_evaluated` (CLI `requeue --thresholds`, bot `/requeue thresholds` and the new **Re-score** button) re-runs
the decision from the stored facts under the **current** profile, inside the existing 7-day window and status rules
(only `pending` / `dismissed`; never `instant_sent`, `digest_sent`, `expired_dismissed`; never an instant alert). It
updates the score, the bucket, the verdict columns and the reject cause. Rows evaluated before this feature (no stored
facts) are still re-bucketed exactly as before (thresholds, title rules) and counted as `no facts` (when a preference
is set): their location and language are not re-decided. After `/languages` or `/locations` changes (and after a
confirmed chat or interview proposal that changes either field) the reply offers this in one line with a button
`Re-score` (callback `rq:thresholds`).

### 2.6 What the user sees

- **Commands** (mutating, through `ops`, diff + version bump): `/languages en C1, de B1, es native` and
  `/locations hybrid: Lisbon, Porto; remote: Portugal; unknown: check` (partial: `/locations unknown: reject`; `none`
  clears). Without arguments they show the current value and the usage. An unchanged value answers `No change.`
  Both appear in `/profile`, `/help`, the menu and the README Commands table.
- **`/rejected`**: the hard rejects of the last 7 days grouped by cause (location, language, dealbreaker (model),
  title rule; pre-filtered titles count as title rule), each group with its total and up to 5 examples with the
  explanation, then a hint (`/locations`, `/languages`, `/exclusions`, or describe the change in a message). Rows
  from before migration 8 get their cause from their flags (hard reject or raw <= 2 -> dealbreaker, else title).
- **Alert and digest lines** (strings in `src/i18n.py`, `en` and `uk`): only for jobs with stored facts, e.g.
  `📍 Hybrid · Lisbon — in your cities` and `🗣 German C1 required · you B1 (gap)` (at most 3 languages, worst first).
  The wow and digest templates get a `{fit_lines}` placeholder that is empty for every other job.
- **Translator**: ops `set_candidate_languages {languages: [{code, level}]}` and `set_work_locations
  {hybrid_onsite_cities, remote_countries, unknown_mode}` (strict pydantic). The prompt says language levels and
  location / work-mode wishes go into these ops, never into persona or dealbreaker prose, and that a proposal setting
  either also removes such prose from the dealbreakers with `set_text` (shown in full in the diff). The proposal
  shows the mapped levels by name with a hint to correct them with `/languages`.
- **Interview**: the draft header maps the `languages` slot to `set_candidate_languages` and the `markets` slot to
  `set_work_locations` (plus markets for search, as before); the languages confirm step shows the levels read from the
  note (`I read the levels as: English C1, German B1.`).

## 3. Deviations and interpretations (for the PR)

1. Remote jobs: the brief defines `ok` only. A known country outside `remote_countries` is `mismatch`, an unknown
   country `unclear`, and remote while `remote_countries` is empty `mismatch` (remote not wanted).
2. Hybrid / on-site with no city at all is `unclear` (the brief covers a city inside or outside the list only);
   hybrid / on-site while `hybrid_onsite_cities` is empty is `mismatch`.
3. `work_mode=unknown` on a posting the board itself marks remote (`remote_status == verified`) is decided as remote.
4. A required language the candidate lacks is a `gap` even when the posting states no level (the brief's "missing ->
   gap" wins over "level null -> ok").
5. "No WOW" for `stretch` and for `check` is a cap at `wow - 0.1` (and `decide_wow` refuses them); the stretch
   penalty never goes below 1.0.
6. `requeue --thresholds` keeps re-bucketing rows without stored facts by thresholds and title rules (skipping them
   entirely would break threshold re-bucketing for every older row); only their location / language re-decision is
   skipped, and they are counted.
7. In fact mode all three facts are extracted even when only one preference is set.
8. One stored reject cause per row (title > location > language > dealbreaker).
9. `/locations` accepts partial updates; `none` clears.
10. Dealbreaker prose is stripped by the translator; persona prose is kept (it is context, not a reject rule).
11. The quiet-day report is unchanged (its hard-reject count stays the model's flag); `/rejected` is the new view.

Found while implementing:

12. Import cycle: `src/evaluator/__init__` imports the chain, so `rubric.py`, `schemas.py` and `scoring.py` read
    `src.profile.preferences` names at call time (`from src.profile import preferences`); a subprocess test imports
    the modules in every order.
13. A model answer such as `"unknown"`, `"n/a"` or `"none"` for `office_city` is read as no city (otherwise it
    would count as a city outside the list). The office city is read like a job location (`"Lisbon, Portugal"` ->
    Lisbon; `"Remote"` -> no city), falling back to the job's city. For `work_mode=unknown` only the job's own city
    decides, as the table says.
14. A row with stored facts and no stored cause is not a reject: a stretch can push a score to 2.0 or below without
    a reject. The older-row rule of `/rejected` (hard reject or score <= 2.0) applies only to rows without facts.
15. `eval_required_languages` is NULL outside fact mode and `[]` in fact mode with no language;
    `eval_language_checks` is NULL without a language preference.
16. Re-score counts: `changed` / `to digest` / `to dismissed` cover rows whose score or bucket changed; rows whose
    only change is a verdict or the cause (the first re-score after the upgrade fills in older rows' causes) are
    written and counted as `explanations updated`. Counts come from the rows actually written (the status guard can
    skip a row that was alerted meanwhile).
17. `set_work_locations` requires both lists (an omitted list cannot silently clear a value); only `unknown_mode`
    defaults to `check`. A failing `set_work_locations` / `set_candidate_languages` in an interview draft re-asks
    the markets / languages question.
18. City table: 32 generic European cities (a few without aliases, so `job_country` can find a country from the
    city); a lone province segment (`"woj. pomorskie"`) is never a city; `job_country` also reads a parenthetical
    (`"Remote (Portugal)"`).
19. A language item without a stated level has its own template (`German required, level not stated · you B1
    (ok)`); a parse error of `/languages` / `/locations` answers `Not applied: <reason>` like other validation
    replies; `/profile` shows `(unset)` for an empty preference.

Found in the branch review:

20. **Missing extraction.** A fact-mode answer without `work_mode` (a fallback model that ignored instruction 7)
    stores no facts and gets location verdict `unclear` with reason `facts_missing` (when work locations are set):
    capped below WOW and marked check, never rejected, whatever `unknown_mode` says; no language verdict. With only
    languages set it is capped below WOW too. Before, it was stored as a real `unknown` with no languages, so
    `unknown_mode: reject` rejected good jobs and every language check passed. The row stores
    `eval_location_reason = facts_missing` (the verdict only when work locations are set), so a re-score under
    preferences that still extract facts keeps it below WOW (`stored_fit`), and its location and languages count as
    `no facts`. Only an absent `work_mode` key counts as missing: an explicit null or an unreadable value is the
    model saying it does not know, read as `unknown` with the other facts kept.
21. **Country-aware city matching.** A listed city in the table does not match a job whose location names another
    country (`London, Ontario, Canada` is not London), and python-jobspy's US form `City, ST` with a real US state
    code (50 states and DC) is read as the USA (`Dublin, OH` is not Ireland; `Remote, EU` stays unknown).
22. **Translator limits.** Duplicate or over-limit languages, cities and countries are reported by the
    translator (so an interview draft asks the question again) instead of failing validation later; the
    translator schema accepts lists up to twice the profile limits so those checks are reachable.
23. **Alert place.** The place shown is the place the decision read: for hybrid / on-site the city (the office city
    read like a location, else the job city), for an unknown work mode the job city, for a remote decision the
    country; never a remote word from the office city (`fit_place`).
24. **Country of a matched city.** A listed city is checked against the country of the text the city came from
    (`place_city_and_country`): office `"Munich, Germany"` on a job located `"United States"` is Munich.

Known limits: Canadian province codes are not read (`London, ON` names no country, so the city table reads it as
London in the UK); `City, DE` / `IN` / `CA` is read as a US state, as python-jobspy itself does; a bare office city
next to a country-only location ignores that country (office `"London"`, location `"Canada"` matches a listed
London).
