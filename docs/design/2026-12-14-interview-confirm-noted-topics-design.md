# Interview accuracy: confirm noted topics instead of skipping them — design

Status: implemented (2026-12-14). Branch: `feature/interview-confirm-noted-topics`.
Amends `2026-11-19-interview-onboarding-design.md` (turn loop steps 3 and 4, the CV section).
`AGENTS.md` sections 3.C.8 and 3.G.9 are updated with this change.

## 1. Why

In a live test the interview never asked the languages question. A roles answer had said "... in English"; the turn
call listed `languages` in `covers`, so the slot became `filled` with no text of its own and the question was skipped.
"In English" was not the candidate's full set of working languages, and the draft only saw
`(covered by other answers)`. The same mechanism skipped every topic a CV touched, although a CV shows past jobs and
places, not necessarily what the candidate wants now. A third gap: follow-ups were asked as soon as they were decided,
so three of them used the 8-question cap and left the last topic (bonus) out.

## 2. Decisions

1. **A covered topic is never skipped.** A new status `noted` means "another answer or the CV said something about
   this topic". Its turn is a **confirm step** that shows what was noted and checks what the topic needs:
   `Your working languages: I noted “in English”.` / `Is that every language you can work in, with how well you speak
   each? Send ok if it is right, or correct or complete it.` Every topic therefore costs exactly one question; coverage
   only makes that question quicker to answer. Rejected: a list of topics that may never be skipped (languages,
   level). Any topic can be partly covered; a uniform rule is easier to explain and to test.
2. **Notes are kept apart from answers.** `InterviewState.notes` (per slot, at most 1,000 characters) holds the quoted
   words and the CV facts; `facts` holds only what the user wrote for the topic. The draft block labels them
   (`Noted:` / `Answer:`, an unconfirmed note is marked) and says the answer wins where they differ, so a correction
   such as "Netherlands only" after a CV note "worked in: Poland" is read as a correction.
3. **The model must quote.** `TurnReply.covers` is now `{topic: exact words}`. Code keeps a topic only when the quote
   is part of the answer (case, spacing and surrounding quote marks ignored), so the over-claiming seen in the earlier
   live probe (a topic the answer never mentioned) can no longer mark anything. The older list shape is accepted and
   counts nothing (the topics are simply asked).
4. **Bare words on a confirm step.** `ok`/`yes`/... keep the note and fill the topic (no `Which ones?`); `no`/`n`/`nope`
   mean "not right": the note is dropped and the full question follows as the topic's one follow-up; `none`/`skip`/`-`
   skip the topic and keep the note; anything else is the user's answer, stored beside the note.
5. **Follow-ups never crowd out a topic.** A follow-up is offered only while
   `asked_count + open topics other than this one < 8`. With 6 topics that leaves room for 2 follow-ups, which the
   earliest topics (roles, markets: the ones the search depends on most) take.
6. **Better questions and prompts.** The markets question asks for remote, hybrid or on-site; the languages question
   asks how well each language is spoken. The turn prompt asks a follow-up also when the answer leaves out part of what
   the question asks. The extract prompt asks for what the CV states as the past (past job titles, places worked, each
   language with its level). The draft block tells the model where each topic goes (languages into the persona and the
   synonym languages, never the output language; bonus into `bonus_criteria`).

## 3. Limits and compatibility

- Size: 6 x (2,000 answer + 1,000 note) characters plus labels is about 19,700 characters, under
  `MAX_DRAFT_FACTS_CHARS` (20,000) and the translator's 20,480; a test pins it.
- No migration: `noted` and `notes` live in the `conversation.context` JSON. A context stored before this change reads
  with no notes; its `filled` slots without facts still render as `(covered by other answers)`.
- Privacy is unchanged: notes are masked like answers, stored only in the interview context (24 hours), dropped with
  it, and never logged (the turn log line has counts only).
- Short answers (fewer than 4 words and under 40 characters) still get no turn call, so "English, German" is taken
  without levels; the languages question now asks for them up front instead.
