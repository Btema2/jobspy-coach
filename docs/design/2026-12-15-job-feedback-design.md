# Per-job feedback (👍 / 👎) on alerts and digests, learned by the evaluator — design

Status: implemented (2026-12-15). Branch: `feature/job-feedback`.
Builds on `2026-11-18-generic-profile-and-bot-design.md`, `2026-11-19-interview-onboarding-design.md` and
`2026-12-08-multi-member-bot-design.md`. `AGENTS.md` sections 1, 2, 3.C.4, 3.C.8, 3.E.4, 3.G.7, 3.G.8, 3.G.10 and the
new 3.G.11 are updated with this change.

## 1. Why

Users react to alerts the natural way: they reply "not what I am looking for" or "great, more like this". The bot
ignored which message was replied to: the text went to the translator as a profile request with no job context, and
there was no way to rate a job. The only lever was rewriting the profile by hand.

## 2. Scope

In: 👍 / 👎 buttons on every WOW alert and digest item, one-tap reasons after a 👎, replies to an alert or digest
message read as feedback on that job (or item `#N`), bounded feedback examples in the evaluation prompt, profile
proposals drafted from repeated 👎 through the existing proposal flow, `/feedback` and `/feedback clear`, retention,
docs and tests.

Out: feedback changing the profile without Confirm, per-member scoring (the examples are pooled over the members, like
the profile), learning from 👍 beyond the prompt examples, a feedback export, ratings of jobs that were never sent.

## 3. Decisions

- **The job id is in the button** (`fb:<job_id>:up|down`, `fr:<job_id>:<reason>`): a button works on every member's
  copy and after a restart, without the in-memory fan-out map. 64-byte limit: at most 28 bytes in practice.
- **Which message showed which job** is recorded from the `sendMessage` answer (`result.message_id`) for every
  member's copy (`sent_messages`), right after each copy is delivered. A reply is matched by `(chat, message id)` of
  the member's own copy, kept on the update (`source_chat_id` / `source_message_id`) when the shared conversation
  rewrites it to the owner's chat.
- **One verdict per (job, member)**: a new press replaces the old one with its reason and note; the same press again
  changes nothing. Ratings are personal: the markup edit touches only the presser's copy and the press is not echoed
  to the other members.
- **Replies**: one short model call (`ChatLLM` kind `feedback`, 45 s / 75 s, counted against the hourly cap and the
  OpenRouter share) reads `{verdict, reason_code, note}` when a model and the shared chat's LLM consent exist; else, or
  on failure, obvious words decide. Neither -> the bot asks for 👍 / 👎 with the buttons.
- **Evaluation**: up to 8 liked and 8 disliked jobs of the last 60 days go into the `<profile_data>` block as
  examples, with an instruction that they are the user's own reactions, to judge similar postings by, never rules and
  never over the dealbreakers or the WOW rule. Without feedback the prompt is byte-identical.
- **Proposals**: 3 or more 👎 with one reason within 14 days draft one small change through the translator (mode
  `feedback`), shown as a normal pending proposal; at most once per reason per 7 days; Confirm always required.
- **Consent v3**: a reply's note is user text that reaches a model (when read, and later in the scoring prompt), so
  the notice discloses it and chats that acknowledged v2 are asked once more. Without the current consent: word
  fallback only, and the prompt examples carry no notes.

## 4. Storage (migration 9, `job_feedback`)

| Table | Columns | Retention |
|---|---|---|
| `sent_messages` | `chat_id`, `message_id`, `job_id` (FK, cascade), `item_no`, `kind` `wow\|digest`, `sent_at`; PK `(chat_id, message_id, item_no)` | 30 days |
| `job_feedback` | `id`, `job_id` (FK, cascade), `user_id`, `verdict` `up\|down`, `reason_code`, `note` (masked, ≤ 300), `created_at`; UNIQUE `(job_id, user_id)` | 60 days |
| `feedback_asks` | `reason_code` PK, `asked_at` | 7 days |

`FeedbackStore` (`src/storage/feedback.py`) is the only code touching them. Codes are validated there (no CHECK
constraints, so new codes stay add-only). Pruning runs with the digest's stale sweep (not on a dry run). `rehash`
re-points both job tables of a merged duplicate (`UPDATE OR IGNORE`: the keeper's own rating wins). `bot unpair` and a
new owner pairing clear all three; `/remove_member` deletes that member's ratings and message rows. Removing user text
uses `secure_delete` and a best-effort WAL checkpoint.

## 5. Buttons

- WOW alert: the open-job URL row, then `👍` / `👎` (only for a stored job, so jobs without an id, as in
  `tests/fixtures/legacy_alert_strings.json`, keep the old markup; the text never changes).
- Digest message: one `#N 👍` / `#N 👎` row per item, N = the number the digest text shows.
- After 👎: the reasons `Wrong role`, `Location`, `Language`, `Seniority`, `Requirements too far`,
  `Other (reply with why)` replace that item's row; after a reason or a 👍 the row shows the choice (`👎 · Location ✓`).
- The handler answers the press itself with a toast (`Saved 👍`, `Saved 👎`, `Saved 👎 · Location`); an unchanged 👍
  or reason sends no edit (Telegram answers 400 "message is not modified"). Labels come from `src/i18n.py`; toasts are
  English like every bot reply.

## 6. Replies

- The feedback hook runs before commands and free text. A reply whose `(chat, message id)` is in `sent_messages` is
  feedback, never a profile request; a reply to any other message behaves as before.
- Digest: a leading `#N`, `N.`, `N)`, `N:` or bare `N` picks the item; an explicit number the message does not show
  gets `This message shows #6; reply to the message with #4.`; without one, `Which one? Reply with the number.` (one
  message, in memory for 15 minutes; anything else ends it).
- The text is masked (`mask_all`) before it is stored or sent. A reading done on the worker never overrides a button
  pressed meanwhile; it only adds its note.
- Answer: `Noted: 👎 Wrong role — “not coding”.` (`Noted #2: ...` on a digest).

## 7. Proposals

- The claim is taken when the threshold is reached and released when nothing reached the user (no model, no consent,
  an open interview or question, a pending interview draft, a failure, the queued draft dropped by `/cancel` or
  `/setup`); "nothing to propose" keeps it.
- The translator sees up to 10 examples (titles and masked notes, as data) and the current profile;
  `FEEDBACK_ADDENDUM` asks for one small change (a dealbreaker line or a block / soft title rule; locations or
  languages only when the notes state the wish) and forbids removing roles or markets, thresholds, persona and
  definitions.
- The proposal follows every pending-proposal rule (header `Based on your last N 👎 (<Reason>):` as its own message,
  `pc:` buttons, supersede notice for a pending chat or feedback proposal, label `llm feedback`), except that it never
  replaces a pending interview draft, which could not be drafted again.

## 8. Threads

The poller writes `job_feedback` for presses, replies read without a model and `/feedback clear`; the
`bot-conversation` worker writes it for replies read by the model (the thread rules put chat LLM calls there). Every
write is one statement or one `BEGIN IMMEDIATE` transaction; the weekly claim is one atomic upsert. `sent_messages` is
written by the thread that sends (the cycle thread for WOW alerts, the cron / `/digest` executor thread for digests).
A feedback job that fails on the worker is logged by type name and never resets the conversation.

## 9. Deviations from the request

1. `send_message` keeps returning a bool; a new `deliver()` returns the delivered copies (test doubles of the digest
   path patch `deliver`).
2. The legacy alert fixture needed no change (the buttons need a job id).
3. Consent v3, notes only with consent (section 3).
4. Retention beyond `sent_messages`: 60 days for ratings, 7 days for claims; clearing on unpair, pairing and member
   removal.
5. Two writers of `job_feedback` (section 8).
6. Job titles reach the translator for feedback proposals (bounded, sanitised, as data; Confirm still guards).
7. The proposal header is its own message.
8. Toasts in English, labels from the language tables.
9. Rating presses are not echoed to the other members.
10. "Which one?" lasts one message; a command or file ends it.
11. No verdict without a model: ask with buttons, hold the note in memory for the next press.
12. `/feedback clear` uses its own `fx:` buttons (not a profile change).
13. The weekly claim and its release (section 7).
14. Digest item numbers are the ones the text shows.
15. A feedback proposal never replaces a pending interview draft.
16. `/feedback` makes its re-posted proposal buttons the tracked ones (the poller updates `pending_change.message_id`).
17. "The existing stale sweep" is the digest's stale-expiry step.

## 10. Known limits

- Alerts sent before this version have no buttons and no `sent_messages` rows: a reply to them is free text, as
  before. The same holds for messages older than 30 days (their buttons still save, without a markup edit).
- "Which one?", a held note and a `/feedback clear` confirmation live in memory and are lost on a restart.
- Only Telegram's *Reply* links a message to a job; quoting or forwarding does not.
- The model's note is a short summary in the user's words (at most 12 words), not the full reply.
- The prompt examples and the proposal count are pooled over all members.

## 11. Tests

`tests/test_feedback_store.py` (migration on an existing database, replace vs repeat, examples, claims, prune, clear,
cascade, rehash), `tests/test_feedback_notifier.py` (markup, labels, callback size, recording per member and per copy,
failures), `tests/test_feedback_rubric.py` (identical prompt without feedback, caps, order, sanitising, the 60-day
window, consent for notes, the digest sweep) and `tests/test_feedback_bot.py` (the real poller, router, worker and
stores against fake Telegram and fake LLM transports: presses, replies, proposals, `/feedback`, member removal and the
review fixes).
