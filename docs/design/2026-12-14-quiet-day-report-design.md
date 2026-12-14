# Never a silent morning: quiet-day report and health alerts — design

Status: implemented (2026-12-14). Branch: `feature/quiet-day-report`.
Builds on `2026-11-18-generic-profile-and-bot-design.md` and `2026-12-08-multi-member-bot-design.md`.
`AGENTS.md` sections 2, 3.C.8, 3.E.4, 3.G.5 and the new 3.H are updated with this change.

## 1. Why

The bot spoke only when a job reached the digest or WOW threshold. On days when every scored job fell below it, the
bot stayed silent, for days in a row if needed. That looks exactly like a bot that has broken down, and from the chat
there was no way to tell the two apart. The user wants to hear something every day: what the bot did, why nothing
qualified, whether the filters are too strict or broken, and to be told when the bot actually is broken.

## 2. Scope

In: a morning message every day (the quiet-day report when nothing is waiting, a health line under a normal digest),
the closest misses with their main drawback, an AI summary of why most jobs missed, a tip chosen by code, downtime
lines, immediate health alerts with recovery lines, `/digest` sending the quiet report when nothing is waiting, a run
log that survives restarts, docs and tests.

Out: a "bot started" message, an external watchdog or uptime check-in, an off switch for the morning message (none
existed before, so none was built), a separate `/health` command, AI-written tips.

## 3. Decisions

- **Heartbeat**: the morning message is the heartbeat. No message by the digest time (plus some slack) means the bot
  is down. No start message, no external watchdog (possible later).
- **Code writes the facts**: every count, the closest misses and the tip come from code. The AI writes only a 2-3
  sentence summary, only when at least 5 jobs scored below the threshold; if it fails, the report goes out without it.
- **Alerts**: once per problem, plus a recovery line when it clears; English (like the run report). After a restart a
  problem that is still there is alerted again (the tracker is in memory).
- **Language**: the quiet report, the health line and the AI summary follow the digest's language (`en` / `uk`).
- **Recipients**: every paired member, like the digest.
- **"No new jobs"** counts postings never seen before (new plus pre-filtered), not re-seen ones.
- **Paused**: the report says so and the tip suggests `/resume`.
- **`/digest`**: with jobs waiting nothing changes; with nothing waiting it sends the quiet report over the same window
  as the next morning message and does not move that window.

## 4. Approaches

- **A. Derive everything from the existing tables** (`scrape_runs`, `jobs`) at digest time, storing only the time of
  the last morning message. No new table, but `scrape_runs` has no cycle boundary (streaks must be guessed from
  timestamps), a paused week leaves the same empty stretch as a dead bot (the downtime line would be wrong), and an AI
  outage is recorded nowhere.
- **B. A run log, one row per daemon cycle** (chosen). Every count, streak and gap is an exact lookup that survives a
  restart, and paused cycles still write a row, so a pause never reads as downtime. Cost: one add-only table and one
  insert per cycle.
- Counting in memory only was dropped: a restart would wipe it and downtime could not be detected at all.

## 5. Storage

Migration 7 (`health_log`, add-only):
- `cycle_log`: start and end time, skip reason (`paused`, `no_profile`, `profile_error`, `db_busy`, `no_queries`),
  calls ok / empty / failed, per-board counts and problem reasons (JSON), new and pre-filtered jobs, evaluated, WOW
  sent, AI state (`ok`, `down`, `no_key`, `idle`), error type name. Rows older than 30 days are pruned on insert.
- `health_state` (key/value): `last_morning_at`.

Every daemon cycle (startup, interval, `/run_now`) writes one row inside the cycle lock; a failure to write is logged
by type name and never breaks the cycle. The CLI `scrape` writes none.

## 6. Morning message

- **Window**: from `last_morning_at` (else the last 24 hours) to now, at most 7 days back. `last_morning_at` moves
  only when the message was delivered, so an undelivered morning is covered by the next one.
- **Jobs waiting**: the normal digest plus one health line (searches and failures, new, dropped, scored, board
  problems, downtime, paused).
- **Nothing waiting**: the quiet-day report: header with the threshold and period (or the count already sent as WOW
  alerts or digests); downtime lines (a stretch longer than 2 scrape intervals between cycles, or `a run may be
  stuck` since the last one); the paused line; searches and up to 3 board problems; new jobs; dropped before scoring
  with the top 3 rules; scored with hard rejects and not-a-core-role counts; the unscored backlog; the 3 closest
  misses (score, title, company, location, first drawback, link); the AI summary; the tip.
- **Tip order** (first match wins): paused, no searches, all failed, no new jobs, title rules dropped half or more,
  nothing scored, not a core role half or more (cap on), hard rejects half or more, best miss within 1.0 of the
  threshold, else roles and profile. Tips name existing commands only.

## 7. AI summary

Input: up to 30 jobs scored below the threshold (score, title, two drawbacks, reasoning cut to 300 characters; angle
brackets defused, control and bidi characters removed) inside a `<scored_jobs>` block. Never the job description,
never the profile. Answer `{"summary": ...}`, validated. It runs through `ChatLLM` with a new kind `summary`
(90 s per attempt, 150 s overall), so the hourly cap and the OpenRouter daily share apply and the scoring budget and
batch breakers are untouched. Prompts and answers are never logged.

## 8. Alerts

After each cycle (and after its run report), `detect_problems` reads the last 8 days of the log:
- every search failed in 2 scraping cycles in a row;
- no new posting for 24 hours of scraping cycles (a pause restarts the count);
- no AI answer in 2 non-idle cycles in a row (the text names the backlog), or no LLM key configured;
- one board failing every call for 24 hours.

While every search fails, the no-new and board problems are suppressed. A state the newest cycle cannot judge (it did
not search, did not call that board, or had nothing to score) is neither alerted nor recovered, so a pause never sends
`Searches work again.` An alert or recovery line is marked only after delivery, so a failed send is retried after the
next cycle.

## 9. Known limits

- The run log starts empty on upgrade: the first mornings cover only the time since the restart, and downtime from
  before the upgrade cannot be seen.
- The 24-hour alerts need a day of history before they can fire.
- A bot that is down cannot report itself; only the missing morning message shows it.
- The alert tracker is in memory, so a restart repeats an alert for a lasting problem.

## 10. Tests

Unit tests for the migration, the run log and window queries, problem detection and the tracker, gap detection, the
window statistics and tip rules, the report and health line in English and Ukrainian, and the AI summary (scripted
fake LLM, no network). Daemon tests cover the run log write, alerts and recovery, the morning quiet report, the
health line under a digest, the window move only on delivery, and `/digest` with nothing waiting. `tests/conftest.py`
stubs the daemon's summary LLM so no test can reach a provider built from a real `.env`.
