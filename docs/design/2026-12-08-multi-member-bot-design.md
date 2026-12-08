# Several members share the bot — design

Status: implemented (2026-12-08). Branch: `feature/multi-member-bot`.
Builds on `2026-11-18-generic-profile-and-bot-design.md` and `2026-11-19-interview-onboarding-design.md`.
`AGENTS.md` sections 1, 2, 3.E.4 and 3.G are updated with this change.

## 1. Why

The bot served exactly one paired Telegram account; every other sender was dropped. A typical case: the person
who looks for a job uses the bot, and a relative wants to watch how they use it, see whether the bot fails, and step
in. Both need the same profile and the same conversation, not separate ones.

## 2. Scope

In: up to 5 members (the owner included) per bot, invites from the bot (`/invite`) and the CLI (`bot invite`),
member listing and removal, mirroring of every bot message, echo of what each member sends, alerts and digests to
every member, docs and tests.

Out: separate profiles or job lists per member, roles or read-only members, per-member LLM consent, removing the
owner without `bot unpair`, persisting the message copy map across restarts.

## 3. Decisions

- **Invites**: any member sends `/invite` (or `jobspy-coach bot invite` runs on the machine) and gets a normal
  pairing code (single use, 15 minutes, hash only) plus a `t.me/<bot>?start=<code>` link. While paired, a stranger's
  private `/start <code>` is a pairing attempt only while a code is pending and there is room; otherwise it is dropped
  silently, as before. `/invite` lifts the in-memory lock after 5 wrong codes; every code still allows only 5 guesses.
- **Equal members**: anyone can read and change the profile, answer the interview and confirm a proposal.
- **Files**: an uploaded file is copied to the other members with `copyMessage`, after a `sent this file:` header.
- **Consent**: one shared consent; any member's `Yes` covers the shared chat, and the others see who pressed it. A
  person who joins later is sent the notice text without buttons.

## 4. Design: one logical session and a fan-out client

All conversation state (`pending_change`, `conversation`, `llm_consent`, the wizard in `bot_state`, and the
in-memory buffers of `ConversationService`) is keyed by one chat id, and every bot send goes through one client.
So nothing in the handlers changes:

1. **Session id = the owner's chat id** (the first pairing, `bot_state.paired_*`). After auth, `BotPoller._share`
   stores a changed display name, shows the update to the other members, then rewrites it to the owner's chat id.
   If the members cannot be read there, the update is not handled: it must never run under a member's own chat id,
   which would start a second conversation.
2. **`FanoutClient`** (`src/bot/fanout.py`) wraps `TelegramBotClient` with the same interface. A send to the owner's
   chat goes to the owner first and then to every other member; the owner's message id is the logical id the rest
   of the bot keeps. Edits of a logical id (removing buttons, editing text) reach every copy. `resolve` maps a
   member's copy back to the logical id when a member presses a button. The copy map is in memory (1,000 entries).
3. With one member nothing changes: no echo, and the fan-out is a passthrough.

Echo texts (to the other members only, through the plain client): `<b>@name</b> wrote:` + the escaped text,
`<b>@name</b> pressed “<label>”` (the label comes from the callback's message markup), `<b>@name</b> sent this file:`
+ `copyMessage`. Names are `@username`, else the first and last name, at most 40 characters, never logged.

Debounced free text merges parts only from the same sender, so two members typing at once make two requests.

## 5. Storage

Migration 6 (`bot_members`, add-only): table `bot_members(user_id PK, chat_id UNIQUE, name, added_at)` for the
members besides the owner, and column `bot_state.paired_name` for the owner's display name. `clear_pairing` (used by
`bot unpair`) also deletes every member.

## 6. Alerts

`TelegramNotifier.extra_chat_ids` holds the other members' chats; `send_message` sends to the alert chat and then to
each of them, and counts as delivered when anyone got it (digest and alert marking stay correct). The daemon sets
the list at construction, at bot start and on every member change (`_refresh_recipients`), so the CLI `scrape` and
`digest`, which build a `DaemonService`, reach every member too. `test-telegram` checks the alert chat only.

## 7. Known limits

- After a restart, a press on an old copy resolves to None: the action still works (the callback data binds it),
  but the other copies may keep their now-inactive buttons.
- The owner can only be removed with `bot unpair`, which removes everybody.
- The CLI `bot invite` cannot lift a running daemon's lock; `/invite` in the bot can.

## 8. Tests

Unit tests for the migration, member storage, parsing (`sender_name`, `button_label`), `copy_message`, the fan-out
client, auth (members, invites, limit, lock), the poller (echo, rewrite, joining, failure safety), the commands,
the per-sender debounce, the notifier, the daemon wiring and the CLI; plus an end-to-end test through the real
poller, worker, translator and providers in which one member asks for a change, the proposal reaches both chats,
her Confirm on her own copy applies it once and clears the buttons in both chats, and the other member's later
tap is answered `This proposal is no longer active.`
