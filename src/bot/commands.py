"""Command router of the bot: read, change and safety commands, all through ``src.profile.ops``.

Every change applies immediately (validated, versioned, snapshotted) and is answered with the code-rendered
diff. Every user-supplied or stored term passes through ``esc``; long output is paginated and chunked, so a
reply never exceeds Telegram's limit. ``/setup``, ``/stats`` and ``/test`` are plugged in by the wizard, stats
and probe modules (see ``_register_features``) through ``register`` / ``register_callback`` /
``set_text_handler``.
"""
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, ContextManager, Dict, List, Optional, Sequence, Tuple

from src.bot.chat_llm import ChatLLM
from src.bot.client import TelegramBotClient
from src.bot.countries import CountryMatch, resolve_country
from src.bot.render import PAGE_SIZE, chunk_html, esc, paginate, render_apply
from src.bot.updates import OutgoingMessage, Update
from src.config import Settings
from src.evaluator.scoring import (
    CAUSE_DEALBREAKER,
    CAUSE_LANGUAGE,
    CAUSE_LOCATION,
    CAUSE_TITLE,
    LOCATION_REASONS,
    fit_place,
    stored_reject_cause,
)
from src.filters.rules import CompiledRule, match_title
from src.i18n import t
from src.profile.backtest import backtest_snapshots, render_backtest
from src.profile.compiler import compile_profile
from src.profile.errors import (
    NothingToUndo,
    ProfileCompileError,
    ProfileValidationError,
    VersionConflict,
)
from src.profile.ops import (
    AddMarket,
    AddRole,
    AddRoleTerm,
    AddRule,
    ApplyResult,
    Operation,
    RemoveMarket,
    RemoveRole,
    SetField,
    apply_changes,
    history,
    restore,
    undo,
)
from src.profile.preferences import (
    PreferenceError,
    format_candidate_languages,
    format_work_locations,
    parse_candidate_languages,
    parse_work_locations,
)
from src.profile.requeue import rebucket_evaluated, requeue_prefiltered
from src.profile.snapshot import Market, ProfileSnapshot, Role, RoleTerm, Rule, WorkLocations
from src.profile.store import ProfileStore
from src.storage.db import STALE_PENDING_DAYS, Database, DroppedJob
from src.storage.feedback import FeedbackStore
from src.storage.models import JobPosting

logger = logging.getLogger(__name__)

TRIGGER_STARTED = "started"
REPORT_NOTE = "I will send a short report when it ends."
TRIGGER_BUSY = "running"
TRIGGER_NOT_READY = "not_ready"

MAX_ARGS_CHARS = 500
USER_RULE_REASON = "EXCLUDED_USER_TERM"
DROPPED_LIMIT = 20
NAME_PREVIEW_CHARS = 30
LISTED_ROLE_NAMES = 5
MAX_ERROR_LINES = 8
FIELD_CLIP = 100

# The Re-score offer after a change of languages or work locations (commands and confirmed chat proposals).
RESCORE_CALLBACK = "rq:thresholds"
RESCORE_BUTTON = "Re-score"
RESCORE_OFFER = f"Re-score the jobs of the last {STALE_PENDING_DAYS} days with this setting? No AI calls."

PREFERENCE_NOT_SET = "not set: the model judges this from the persona and dealbreakers"
LANGUAGES_USAGE = "Usage: /languages en C1, de B1, es native (levels A1-C2 or native; none clears)."
LOCATIONS_USAGE = (
    "Usage: /locations hybrid: Lisbon, Porto; remote: Portugal; unknown: check. Hybrid lists the cities for "
    "hybrid or on-site work, remote the countries (or any), unknown says what happens when a posting does not "
    "make it clear (check or reject). A part you leave out stays as it is; none clears everything."
)

REJECTED_DAYS = 7
REJECTED_EXAMPLES = 5
REJECTED_LIMIT = 500  # rows read per query (evaluated rejects, pre-filtered titles)
REJECTED_HINT = "Too strict? See /locations, /languages, /exclusions, or describe the change in a message."
_REJECT_GROUPS = (
    (CAUSE_LOCATION, "Location"),
    (CAUSE_LANGUAGE, "Language"),
    (CAUSE_DEALBREAKER, "Dealbreaker (model)"),
    (CAUSE_TITLE, "Title rule"),
)

# (name, English description) in the order of the spec's command table; also the setMyCommands menu.
COMMANDS: Tuple[Tuple[str, str], ...] = (
    ("help", "List the commands"),
    ("profile", "Show the profile summary"),
    ("roles", "List the roles and their synonyms"),
    ("markets", "List the markets"),
    ("exclusions", "List the exclusion rules"),
    ("preview", "Show the searches the profile runs"),
    ("dropped", "Show the last pre-filtered vacancies"),
    ("rejected", "Show the hard rejects of the last 7 days by cause"),
    ("add_role", "Add a role: /add_role name = synonym, synonym"),
    ("remove_role", "Remove a role: /remove_role name"),
    ("add_market", "Add a market: /add_market country [remote] [remote_only]"),
    ("exclude", "Exclude a title term: /exclude term [prefix]"),
    ("threshold", "Set a threshold: /threshold wow|digest number"),
    ("languages", "Your language levels: /languages en C1, de B1"),
    ("locations", "Where you work: /locations hybrid: city; remote: country"),
    ("pause", "Pause scraping"),
    ("resume", "Resume scraping and start a cycle"),
    ("run_now", "Start a scrape cycle now"),
    ("digest", "Send the jobs waiting for the digest now"),
    ("setup", "Set up the search: a short interview (or /setup guided)"),
    ("ok", "Apply the pending proposal"),
    ("cancel", "Discard the pending proposal"),
    ("undo", "Undo the last change (repeat to toggle)"),
    ("history", "List the stored profile versions"),
    ("restore", "Restore a version: /restore number"),
    ("requeue", "Re-check dropped vacancies: /requeue [thresholds]"),
    ("stats", "Show 7-day search statistics per role"),
    ("test", "Try a role search: /test role"),
    ("feedback", "Your 👍 / 👎 on jobs: /feedback [clear]"),
    ("invite", "Add a person: get a one-time invite code"),
    ("members", "List the people who share this bot"),
    ("remove_member", "Remove a person: /remove_member number"),
)

MUTATING_COMMANDS = frozenset({
    "/add_role", "/remove_role", "/add_market", "/exclude", "/threshold", "/pause", "/resume", "/run_now",
    "/undo", "/restore", "/requeue", "/setup", "/test", "/ok", "/cancel", "/digest",
    "/invite", "/remove_member", "/languages", "/locations",
})  # and "/feedback clear" (``is_mutating``)

_KIND_ORDER = ("block", "soft", "seniority", "rescue")  # RULE_KINDS is a set: keep the listing stable
_NO_PROFILE = "No profile yet. Send /setup or run jobspy-coach init."
_Handler = Callable[[Update], List[OutgoingMessage]]


@dataclass
class BotContext:
    db_path: Path
    env_path: Path
    settings: Settings
    trigger_cycle: Callable[..., str]  # trigger_cycle(notify=True): report what the cycle did when it ends
    is_cycle_running: Callable[[], bool]
    scraper: Any  # has scrape_board_outcome
    clock: Callable[[], float] = time.time
    # Atomically takes the cycle (and digest) locks for a data-changing command; yields False when one is held.
    cycle_guard: Optional[Callable[[], ContextManager[bool]]] = None
    stop_event: Optional[threading.Event] = None  # set at shutdown; makes waits of worker threads abortable
    chat_llm: Optional[ChatLLM] = None  # the free-text path; None: plain text keeps the help hint
    # /digest: queues a one-off digest job and answers at once (started / busy / not ready); None: not ready.
    trigger_digest: Optional[Callable[[], str]] = None
    # /invite: the authorizer's ``issue_invite`` (a plain code; raises NotPaired / MemberLimitReached).
    issue_invite: Optional[Callable[[], str]] = None
    # A member joined or was removed: the daemon refreshes the fan-out and the alert recipients.
    on_member_change: Optional[Callable[[], None]] = None


def market_from_match(match: CountryMatch, remote: bool, remote_only: bool) -> Market:
    """The market for a resolved country or region (shared by ``/add_market`` and the free-text translator)."""
    return Market(
        name=match.name + (" (remote only)" if remote_only else ""),
        location=match.name,
        countries=(match.country,) if match.country else (),
        remote=remote or remote_only,
        remote_only=remote_only,
        languages=match.languages,
    )


def _reply(text: str) -> List[OutgoingMessage]:
    return [OutgoingMessage(text)]


def _clip(text: str, limit: int = FIELD_CLIP) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _words(text: str) -> str:
    return " ".join(text.split())


def _page_arg(args: str) -> Optional[int]:
    """The page number of a list command (1 without argument); None when the argument is not a number."""
    if not args.strip():
        return 1
    token = args.strip()
    return int(token) if token.isascii() and token.isdigit() and len(token) < 9 else None


def _paged(command: str, lines: Sequence[str], page: int, tail: Sequence[str] = ()) -> str:
    shown, page, pages = paginate(lines, page)
    out = list(shown)
    while out and not out[-1]:  # padding that keeps a group header off the end of a page
        out.pop()
    out.extend(tail if page == pages else ())
    if pages > 1:
        footer = f"page {page}/{pages}"
        out.append(footer + (f", send {command} {page + 1}" if page < pages else ""))
    return "\n".join(out)


def trigger_note(outcome: str) -> str:
    """The sentence that tells the user what a requested cycle start did (shared by /resume and chat)."""
    if outcome == TRIGGER_STARTED:
        return "A cycle starts now. " + REPORT_NOTE
    if outcome == TRIGGER_BUSY:
        return "A cycle is already running; the next one will scrape."
    return "Scraping resumes at the next scheduled cycle."


def _not_applied(messages: Sequence[str]) -> str:
    shown = [esc(m) for m in messages[:MAX_ERROR_LINES]]
    lines = ["Not applied: " + shown[0]] + ["  " + m for m in shown[1:]]
    if len(messages) > MAX_ERROR_LINES:
        lines.append(f"  ... and {len(messages) - MAX_ERROR_LINES} more")
    return "\n".join(lines)


not_applied = _not_applied


def rescore_offer(text: str) -> OutgoingMessage:
    """``text`` (already HTML) followed by the Re-score offer line and its button (``rq:thresholds``)."""
    markup = {"inline_keyboard": [[{"text": RESCORE_BUTTON, "callback_data": RESCORE_CALLBACK}]]}
    return OutgoingMessage(text + "\n" + esc(RESCORE_OFFER), markup)


def preferences_changed(result: ApplyResult) -> bool:
    """A change of the candidate languages or the work locations (worth a re-score of recent jobs)."""
    if result.new is None:
        return False
    old = result.old.fields if result.old is not None else None
    new = result.new.fields
    if old is None:
        return bool(new.candidate_languages) or new.work_locations != WorkLocations()
    return old.candidate_languages != new.candidate_languages or old.work_locations != new.work_locations


def languages_value(snapshot: Optional[ProfileSnapshot]) -> str:
    langs = snapshot.fields.candidate_languages if snapshot is not None else ()
    return format_candidate_languages(langs, names=True) if langs else PREFERENCE_NOT_SET


def locations_value(snapshot: Optional[ProfileSnapshot]) -> str:
    wl = snapshot.fields.work_locations if snapshot is not None else WorkLocations()
    if wl.is_set:
        return format_work_locations(wl, display=True)
    default = WorkLocations().unknown_mode
    return PREFERENCE_NOT_SET + ("" if wl.unknown_mode == default else f"; unknown: {wl.unknown_mode}")


class CommandRouter:
    def __init__(self, ctx: BotContext, *, client: TelegramBotClient):
        self._ctx = ctx
        self.client = client
        self._db = Database(ctx.db_path)
        self._store = ProfileStore(self._db)
        self._handlers: Dict[str, _Handler] = {}
        self._callbacks: List[Tuple[str, _Handler]] = []
        self._text_handler: Optional[Callable[[Update], Optional[List[OutgoingMessage]]]] = None
        self.feedback: Any = None  # the FeedbackService (replies to alerts, the 👍 / 👎 buttons, /feedback)
        self._bot_username: Optional[str] = None
        for name, handler in (
            ("help", self._help), ("start", self._help), ("profile", self._profile), ("roles", self._roles),
            ("markets", self._markets), ("exclusions", self._exclusions), ("preview", self._preview),
            ("dropped", self._dropped), ("add_role", self._add_role), ("remove_role", self._remove_role),
            ("add_market", self._add_market), ("exclude", self._exclude), ("threshold", self._threshold),
            ("pause", self._pause), ("resume", self._resume), ("run_now", self._run_now),
            ("digest", self._digest),
            ("undo", self._undo), ("history", self._history), ("restore", self._restore),
            ("requeue", self._requeue), ("rejected", self._rejected),
            ("languages", self._languages), ("locations", self._locations),
            ("invite", self._invite), ("members", self._members), ("remove_member", self._remove_member),
        ):
            self.register(name, handler)
        self.register_callback("rq:", self._rescore_button)
        self._register_features()

    def _register_features(self) -> None:
        """Plug in /setup, /stats, /test and free text (their modules import this one, hence the local imports)."""
        from src.bot.conversation import ConversationService
        from src.bot.probe import ProbeRunner
        from src.bot.state import BotStateStore
        from src.bot.stats import stats_command
        from src.bot.wizard import SetupWizard

        wizard = SetupWizard(BotStateStore(self._db), self._store, clock=self._ctx.clock)
        self.register_callback("wz:", wizard.on_callback)
        # Free text: the wizard answers first (inside ``on_text``), then bare words, then the language model.
        self.conversation = ConversationService(self._ctx, self.client, wizard, clock=self._ctx.clock)
        self.register("setup", self.conversation.start_setup)  # the interview or the wizard
        self.register("ok", self.conversation.on_ok)
        self.register("cancel", self.conversation.on_cancel)
        self.register_callback("pc:", self.conversation.on_callback)
        self.register_callback("cs:", self.conversation.on_callback)
        self.register_callback("rt:", self.conversation.on_callback)
        self.register_callback("iv:", self.conversation.on_callback)
        self.register_callback("cv:", self.conversation.on_callback)
        self.set_text_handler(self.conversation.on_text)
        from src.bot.feedback import CLEAR_PREFIX, FeedbackService
        from src.notifier.templates import FEEDBACK_PREFIX, REASON_PREFIX

        self.feedback = FeedbackService(self._ctx, self.client, self.conversation, clock=self._ctx.clock)
        for prefix in (FEEDBACK_PREFIX, REASON_PREFIX, CLEAR_PREFIX):
            self.register_callback(prefix, self.feedback.on_callback)
        self.register("feedback", self.feedback.command)
        self.register("stats", lambda update: stats_command(self._db, self._store, self._ctx.settings, update.args))
        self.register("test", ProbeRunner(self._ctx, self.client, clock=self._ctx.clock).request)

    # --- registration -------------------------------------------------------------------

    def register(self, command: str, handler: _Handler) -> None:
        self._handlers["/" + command.lstrip("/").lower()] = handler

    def register_callback(self, prefix: str, handler: _Handler) -> None:
        self._callbacks.append((prefix, handler))

    def set_text_handler(self, handler: Callable[[Update], Optional[List[OutgoingMessage]]]) -> None:
        self._text_handler = handler

    # --- dispatch -----------------------------------------------------------------------

    def is_mutating(self, update: Update) -> bool:
        # Staleness (15 minutes) applies to commands only. Wizard callbacks and free text are protected
        # otherwise: every button carries the wizard nonce, the wizard expires after 30 idle minutes and an
        # apply is bound to the profile version it started from (and clears the wizard first, so a replayed
        # button finds nothing). A callback's date is that of the button message, so the check would misfire.
        if update.kind == "message" and update.command == "/feedback":
            return update.args.strip().lower() == "clear"  # /feedback alone only reads
        return update.kind == "message" and update.command in MUTATING_COMMANDS

    def answers_callback(self, update: Update) -> bool:
        """Buttons whose handler answers the press itself (the poller then does not answer it first)."""
        return self.feedback is not None and self.feedback.answers_callback(update)

    def personal_callback(self, update: Update) -> bool:
        """Presses that concern the presser only (a 👍 / 👎 rating): not shown to the other members."""
        return self.feedback is not None and self.feedback.personal_callback(update)

    def handle(self, update: Update) -> List[OutgoingMessage]:
        try:
            messages = self._dispatch(update)
        except ProfileValidationError as exc:
            messages = _reply(_not_applied(exc.messages))
        except VersionConflict:
            messages = _reply("The profile changed at the same time; send the command again.")
        except ProfileCompileError as exc:
            messages = _reply("The stored profile cannot be compiled: " + esc(str(exc)))
        return self._chunked(messages)

    @staticmethod
    def _chunked(messages: Sequence[OutgoingMessage]) -> List[OutgoingMessage]:
        out: List[OutgoingMessage] = []
        for message in messages:
            pieces = chunk_html(message.text)
            if len(pieces) <= 1:
                out.append(message)
                continue
            for index, piece in enumerate(pieces):
                out.append(OutgoingMessage(
                    piece,
                    message.reply_markup if index == len(pieces) - 1 else None,
                    message.edit_message_id if index == 0 else None,
                ))
        return out

    def _dispatch(self, update: Update) -> List[OutgoingMessage]:
        if update.kind == "callback":
            for prefix, handler in self._callbacks:
                if update.text.startswith(prefix):
                    return handler(update)
            return _reply("This button is no longer active.")
        if update.kind != "message":
            return []
        if self.feedback is not None:  # a reply to an alert or digest message is feedback on that job
            result = self.feedback.on_message(update)  # (a command or a file ends a "Which one?" question)
            if result is not None:
                return result
        if update.command is not None:
            if len(update.args) > MAX_ARGS_CHARS:
                return _reply("That is too long.")
            handler = self._handlers.get(update.command)
            if handler is None:
                return _reply("Unknown command. Send /help.")
            return handler(update)
        if self._text_handler is not None:
            result = self._text_handler(update)
            if result is not None:
                return result
        return _reply("Send /help to see what I can do.")

    # --- helpers ------------------------------------------------------------------------

    def _snapshot(self) -> Optional[ProfileSnapshot]:
        return self._store.read_snapshot()

    def _compiled(self, snapshot: ProfileSnapshot):
        return compile_profile(snapshot, scrape_interval_hours=self._ctx.settings.scrape_interval_hours)

    def _apply(self, ops: Sequence[Operation], label: str) -> ApplyResult:
        return apply_changes(self._store, list(ops), label=_clip(label, 80))

    def _applied(self, result: ApplyResult, extra: Sequence[str] = ()) -> List[OutgoingMessage]:
        return _reply(render_apply(result, extra))

    # --- read commands ------------------------------------------------------------------

    def _help(self, update: Update) -> List[OutgoingMessage]:
        return _reply("\n".join(f"/{name} - {esc(description)}" for name, description in COMMANDS))

    def _profile(self, update: Update) -> List[OutgoingMessage]:
        snapshot = self._snapshot()
        if snapshot is None:
            return _reply(_NO_PROFILE)
        compiled = self._compiled(snapshot)
        f = snapshot.fields
        user_rules = sum(1 for r in snapshot.rules if r.source != "seed")
        names = [esc(_clip(r.name, NAME_PREVIEW_CHARS)) for r in snapshot.roles[:LISTED_ROLE_NAMES]]
        more = len(snapshot.roles) - LISTED_ROLE_NAMES
        role_line = f"Roles: {len(snapshot.roles)}"
        if names:
            role_line += " (" + ", ".join(names) + (f", +{more} more" if more > 0 else "") + ")"
        lines = [
            f"<b>Profile v{snapshot.version}</b> ({'paused' if f.paused else 'running'})",
            f"Thresholds: WOW {f.wow_threshold:g}, digest {f.digest_threshold:g}",
            f"Output language: {esc(f.output_language or '(unset)')}",
            f"Target level: {esc(f.target_level or '(unset)')}",
            "Languages: " + esc(format_candidate_languages(f.candidate_languages, names=True)
                                if f.candidate_languages else "(unset)"),
            "Locations: " + esc(format_work_locations(f.work_locations, display=True)
                                if f.work_locations.is_set else "(unset)"),
            f"{role_line}, markets: {len(snapshot.markets)}, pinned queries: {len(snapshot.pinned_queries)}, "
            f"user rules: {user_rules}",
            f"Persona: {len(f.persona)} characters",
            f"Calls per cycle: {compiled.estimate.total_calls} of {f.max_calls_per_cycle} max",
        ]
        return _reply("\n".join(lines))

    def _roles(self, update: Update) -> List[OutgoingMessage]:
        page = _page_arg(update.args)
        if page is None:
            return _reply("Usage: /roles [page]")
        snapshot = self._snapshot()
        if snapshot is None:
            return _reply(_NO_PROFILE)
        if not snapshot.roles:
            return _reply("No roles yet. Add one with /add_role.")
        return _reply(_paged("/roles", [self._role_line(r) for r in snapshot.roles], page))

    @staticmethod
    def _role_line(role: Role) -> str:
        terms = ", ".join(esc(t.term) + (f" [{esc(t.language)}]" if t.language else "") for t in role.terms)
        state = "enabled" if role.enabled else "disabled"
        return f"{esc(role.name)} [{state}]: {terms or '(no synonyms)'}"

    def _markets(self, update: Update) -> List[OutgoingMessage]:
        page = _page_arg(update.args)
        if page is None:
            return _reply("Usage: /markets [page]")
        snapshot = self._snapshot()
        if snapshot is None:
            return _reply(_NO_PROFILE)
        if not snapshot.markets:
            return _reply("No markets yet. Add one with /add_market.")
        lines = []
        for m in snapshot.markets:
            remote = "remote only" if m.remote_only else "remote" if m.remote else "not remote"
            lines.append(
                f"{esc(m.name)}: {esc(m.location)}; "
                f"{esc(', '.join(m.countries)) if m.countries else 'no country'}; {remote}; "
                f"{esc(', '.join(m.languages)) if m.languages else 'no languages'}; "
                f"{'enabled' if m.enabled else 'disabled'}"
            )
        return _reply(_paged("/markets", lines, page))

    def _exclusions(self, update: Update) -> List[OutgoingMessage]:
        page = _page_arg(update.args)
        if page is None:
            return _reply("Usage: /exclusions [page]")
        snapshot = self._snapshot()
        if snapshot is None:
            return _reply(_NO_PROFILE)
        lines: List[str] = []
        kinds = list(_KIND_ORDER) + sorted({r.kind for r in snapshot.rules} - set(_KIND_ORDER))
        for kind in kinds:
            rules = [r for r in snapshot.rules if r.kind == kind and r.source != "seed"]
            if rules:
                if len(lines) % PAGE_SIZE == PAGE_SIZE - 1:
                    lines.append("")  # a header alone at the end of a page moves to the next one
                lines.append(f"<b>{esc(kind)}:</b>")
                lines.extend(f"  {esc(r.term)} ({esc(r.match_mode)})" for r in rules)
        seeds = sum(1 for r in snapshot.rules if r.source == "seed")
        tail = [f"{seeds} built-in legacy patterns"] if seeds else []
        if not lines and not tail:
            return _reply("No exclusion rules. Add one with /exclude.")
        return _reply(_paged("/exclusions", lines, page, tail))

    def _preview(self, update: Update) -> List[OutgoingMessage]:
        page = _page_arg(update.args)
        if page is None:
            return _reply("Usage: /preview [page]")
        snapshot = self._snapshot()
        if snapshot is None:
            return _reply(_NO_PROFILE)
        compiled = self._compiled(snapshot)
        lines = [f"{esc(q.query_id)}: {esc(', '.join(q.site_names))}" for q in compiled.queries]
        estimate = compiled.estimate
        tail = [
            f"Calls per cycle: {estimate.total_calls} (LinkedIn calls: {estimate.linkedin_calls}), "
            f"about {estimate.duration_seconds / 60:.0f} min, cap {snapshot.fields.max_calls_per_cycle}"
        ]
        tail.extend("Warning: " + esc(w) for w in compiled.warnings)
        if not lines:
            return _reply("No searches yet: add a role and a market.\n" + "\n".join(tail))
        return _reply(_paged("/preview", lines, page, tail))

    def _dropped(self, update: Update) -> List[OutgoingMessage]:
        jobs = self._db.get_recent_prefiltered(DROPPED_LIMIT)
        if not jobs:
            return _reply("Nothing has been pre-filtered yet.")
        return _reply("\n".join(
            f"{esc(_clip(j.title))} - {esc(_clip(j.company, 60))} ({esc(j.site)}): {esc(_clip(j.reason or '-', 160))}"
            for j in jobs
        ))

    def _rejected(self, update: Update) -> List[OutgoingMessage]:
        """The hard rejects of the last 7 days grouped by cause, each with its total and a few examples."""
        rejects = self._db.get_recent_rejects(REJECTED_DAYS, REJECTED_LIMIT)
        dropped = self._db.get_recent_prefiltered(REJECTED_LIMIT, days=REJECTED_DAYS)
        rules = self._title_rules()
        groups: Dict[str, List[Tuple[str, str, str]]] = {cause: [] for cause, _ in _REJECT_GROUPS}
        counts: Dict[str, int] = {cause: 0 for cause, _ in _REJECT_GROUPS}

        def add(cause: str, title: str, company: str, explain: Callable[[], str]) -> None:
            counts[cause] += 1
            if len(groups[cause]) < REJECTED_EXAMPLES:
                groups[cause].append((title, company, explain()))

        for job in rejects:
            cause = stored_reject_cause(job)
            if cause in groups:
                add(cause, job.title, job.company, lambda job=job, cause=cause: _reject_reason(job, cause, rules))
        for row in dropped:
            if row.rule_key:
                add(CAUSE_TITLE, row.title, row.company, lambda row=row: _dropped_reason(row))
        if not any(counts.values()):
            return _reply(f"No hard rejects in the last {REJECTED_DAYS} days.")
        lines: List[str] = []
        for cause, name in _REJECT_GROUPS:
            if not counts[cause]:
                continue
            lines.append(f"<b>{name}</b> ({counts[cause]}):")
            lines.extend(
                f"  - {esc(_clip(title or '(no title)', 60))} — {esc(_clip(company or '-', 40))}: "
                f"{esc(_clip(reason, 80))}"
                for title, company, reason in groups[cause]
            )
        if len(rejects) >= REJECTED_LIMIT or len(dropped) >= REJECTED_LIMIT:
            lines.append(f"Only the newest {REJECTED_LIMIT} of each kind were counted.")
        lines.append(REJECTED_HINT)
        return _reply("\n".join(lines))

    def _title_rules(self) -> Tuple[CompiledRule, ...]:
        """The current title rules (to name the rule behind an evaluated title reject); none when the profile
        is missing or cannot be compiled."""
        snapshot = self._snapshot()
        if snapshot is None:
            return ()
        try:
            return tuple(self._compiled(snapshot).scoring.rules or ())
        except ProfileCompileError:
            return ()

    # --- change commands ----------------------------------------------------------------

    def _add_role(self, update: Update) -> List[OutgoingMessage]:
        name_part, _, synonym_part = update.args.partition("=")
        name = _words(name_part)
        if not name:
            return _reply("Usage: /add_role name [= synonym, synonym]")
        synonyms: List[str] = []
        for raw in synonym_part.split(","):
            synonym = _words(raw)
            if synonym and synonym.casefold() not in {s.casefold() for s in synonyms}:
                synonyms.append(synonym)
        snapshot = self._snapshot()
        existing = next(
            (r for r in (snapshot.roles if snapshot else ()) if r.name.strip().casefold() == name.casefold()),
            None,
        )
        if existing is None:
            ops: List[Operation] = [AddRole(name, tuple(RoleTerm(s, None) for s in synonyms))]
        else:
            present = {existing.name.casefold()} | {t.term.strip().casefold() for t in existing.terms}
            new_terms = [s for s in synonyms if s.casefold() not in present]
            if not new_terms:
                return _reply(f"Role {esc(existing.name)} already exists.")
            ops = [AddRoleTerm(existing.name, s) for s in new_terms]
        return self._applied(self._apply(ops, f"add role {name}"))

    def _remove_role(self, update: Update) -> List[OutgoingMessage]:
        name = _words(update.args)
        if not name:
            return _reply("Usage: /remove_role name")
        return self._applied(self._apply([RemoveRole(name)], f"remove role {name}"))

    def _add_market(self, update: Update) -> List[OutgoingMessage]:
        tokens = update.args.split()
        remote = remote_only = False
        while tokens and tokens[-1].lower() in ("remote", "remote_only"):
            if tokens.pop().lower() == "remote":
                remote = True
            else:
                remote_only = True
        text = " ".join(tokens)
        if not text:
            return _reply("Usage: /add_market country [remote] [remote_only]")
        resolution = resolve_country(text)
        if resolution.match is None:
            if resolution.options:
                return _reply("Which one did you mean? " + ", ".join(esc(o.name) for o in resolution.options))
            return _reply(f"Unknown country '{esc(_clip(text, 60))}'. Try the English name, e.g. Germany.")
        match = resolution.match
        market = market_from_match(match, remote, remote_only)
        name = market.name
        snapshot = self._snapshot()
        ops: List[Operation] = []
        if snapshot is not None and any(m.name.strip().casefold() == name.casefold() for m in snapshot.markets):
            ops.append(RemoveMarket(name))
        ops.append(AddMarket(market))
        return self._applied(self._apply(ops, f"add market {name}"))

    def _exclude(self, update: Update) -> List[OutgoingMessage]:
        tokens = update.args.split()
        mode = "exact"
        if len(tokens) > 1 and tokens[-1].lower() == "prefix":
            tokens.pop()
            mode = "prefix"
        term = " ".join(tokens)
        if not term:
            return _reply("Usage: /exclude term [prefix]")
        result = self._apply(
            [AddRule(Rule("block", term, mode, USER_RULE_REASON, "user"))], f"exclude {term}"
        )
        extra: List[str] = []
        if result.new is not None:
            backtest = backtest_snapshots(self._db, result.old, result.new)
            if backtest is not None:
                extra = render_backtest(backtest)
        return self._applied(result, extra)

    def _threshold(self, update: Update) -> List[OutgoingMessage]:
        usage = _reply("Usage: /threshold wow|digest number")
        parts = update.args.split()
        if len(parts) != 2 or parts[0].lower() not in ("wow", "digest"):
            return usage
        try:
            value = float(parts[1].replace(",", "."))
        except ValueError:
            return usage
        which = parts[0].lower()
        return self._applied(self._apply([SetField(f"{which}_threshold", value)], f"{which} threshold {value:g}"))

    def _languages(self, update: Update) -> List[OutgoingMessage]:
        snapshot = self._snapshot()
        if not update.args.strip():
            return _reply(f"Languages: {esc(languages_value(snapshot))}\n{esc(LANGUAGES_USAGE)}")
        try:
            parsed = parse_candidate_languages(update.args)
        except PreferenceError as exc:
            return _reply(_not_applied([str(exc)]))
        current = snapshot.fields.candidate_languages if snapshot is not None else ()
        if parsed == current:
            return _reply("No change.")
        result = self._apply([SetField("candidate_languages", parsed)], "set languages")
        return [rescore_offer(render_apply(result))]

    def _locations(self, update: Update) -> List[OutgoingMessage]:
        snapshot = self._snapshot()
        if not update.args.strip():
            return _reply(f"Locations: {esc(locations_value(snapshot))}\n{esc(LOCATIONS_USAGE)}")
        current = snapshot.fields.work_locations if snapshot is not None else WorkLocations()
        try:
            parsed = parse_work_locations(update.args, current)
        except PreferenceError as exc:
            return _reply(_not_applied([str(exc)]))
        if parsed == current:
            return _reply("No change.")
        result = self._apply([SetField("work_locations", parsed)], "set locations")
        return [rescore_offer(render_apply(result))]

    def _pause(self, update: Update) -> List[OutgoingMessage]:
        snapshot = self._snapshot()
        if snapshot is not None and snapshot.fields.paused:
            return _reply("Scraping is already paused.")
        return self._applied(self._apply([SetField("paused", True)], "pause"))

    def _resume(self, update: Update) -> List[OutgoingMessage]:
        snapshot = self._snapshot()
        if snapshot is not None and not snapshot.fields.paused:
            return _reply("Scraping is not paused. Send /run_now to start a cycle.")
        result = self._apply([SetField("paused", False)], "resume")
        try:
            outcome = self._ctx.trigger_cycle(notify=True)
        except Exception as exc:  # the profile is already changed: the reply must still be sent
            logger.warning("trigger_cycle failed: %s", type(exc).__name__)
            outcome = TRIGGER_NOT_READY
        return self._applied(result, [trigger_note(outcome)])

    def _run_now(self, update: Update) -> List[OutgoingMessage]:
        outcome = self._ctx.trigger_cycle(notify=True)
        if outcome == TRIGGER_STARTED:
            snapshot = self._snapshot()
            if snapshot is not None and snapshot.fields.paused:
                return _reply(
                    "Profile is paused: the cycle runs evaluation and digest only, no scraping. "
                    "Send /resume to scrape. " + REPORT_NOTE
                )
            return _reply("Cycle started. " + REPORT_NOTE)
        if outcome == TRIGGER_BUSY:
            return _reply("A cycle is already running; try again when it has finished.")
        return _reply("The scheduler is not ready yet.")

    def _digest(self, update: Update) -> List[OutgoingMessage]:
        """Queue the digest on the scheduler; never waits for (or takes) the digest lock on the poller thread."""
        trigger = self._ctx.trigger_digest
        if trigger is None:
            outcome = TRIGGER_NOT_READY
        else:
            try:
                outcome = trigger()
            except Exception as exc:
                logger.warning("trigger_digest failed: %s", type(exc).__name__)
                outcome = TRIGGER_NOT_READY
        if outcome == TRIGGER_STARTED:
            return _reply("Starting the digest...")
        if outcome == TRIGGER_BUSY:
            return _reply("A digest is already running.")
        return _reply("The daemon is not ready yet, try again in a minute.")

    # --- members ------------------------------------------------------------------------

    def _member_state(self):
        from src.bot.state import BotStateStore  # state imports nothing from here; kept local like the features

        return BotStateStore(self._db)

    def _bot_name(self) -> Optional[str]:
        """The bot's username for a start link (asked once; None when Telegram does not answer)."""
        if self._bot_username is None:
            try:
                me = self.client.get_me()
            except Exception as exc:
                logger.debug("getMe failed: %s", type(exc).__name__)
                return None
            username = me.get("username") if isinstance(me, dict) else None
            if isinstance(username, str) and username.replace("_", "").isalnum() and username.isascii():
                self._bot_username = username
        return self._bot_username

    def _invite(self, update: Update) -> List[OutgoingMessage]:
        from src.bot.auth import MAX_MEMBERS, MemberLimitReached, NotPaired, format_code, normalise_code

        if self._ctx.issue_invite is None:
            return _reply("Inviting is not available here; run jobspy-coach bot invite instead.")
        try:
            code = self._ctx.issue_invite()
        except MemberLimitReached:
            return _reply(f"This bot already has {MAX_MEMBERS} members. Remove one with /remove_member first.")
        except NotPaired:
            return _reply("Pair first with jobspy-coach init.")
        shown = format_code(code)
        lines = [f"Invite code: <code>{shown}</code> (valid for 15 minutes, single use)."]
        username = self._bot_name()
        if username:
            lines.append(
                f"The new person opens https://t.me/{username}?start={normalise_code(code)} and presses Start, "
                f"or sends /start {shown} to the bot in a private chat."
            )
        else:
            lines.append(f"The new person sends /start {shown} to this bot in a private chat.")
        lines.append("They share this profile and see everything the bot sends here.")
        return _reply("\n".join(lines))

    @staticmethod
    def _member_name(name: Optional[str]) -> str:
        return esc(name) if name else "(no name)"

    def _members(self, update: Update) -> List[OutgoingMessage]:
        from src.bot.auth import MAX_MEMBERS

        members = self._member_state().list_members()
        lines = [f"Members ({len(members)} of {MAX_MEMBERS}):"]
        for number, member in enumerate(members, 1):
            since = "owner" if member.owner else "since " + self._stamp(member.added_at or "")[:10]
            lines.append(f"{number}. {self._member_name(member.name)} ({since})")
        lines.append("Add someone with /invite; remove someone with /remove_member number.")
        return _reply("\n".join(lines))

    def _remove_member(self, update: Update) -> List[OutgoingMessage]:
        token = update.args.strip()
        if not (token.isascii() and token.isdigit()) or len(token) > 3 or int(token) < 1:
            return _reply("Usage: /remove_member number (see /members)")
        number = int(token)
        state = self._member_state()
        members = state.list_members()
        if number > len(members):
            return _reply(f"There is no member {number}. See /members.")
        member = members[number - 1]
        if member.owner:
            return _reply(
                f"Member {number} is the owner: the shared conversation and the alerts belong to that chat. "
                "To start over, run jobspy-coach bot unpair on the computer that runs the bot."
            )
        if not state.remove_member(member.user_id):
            return _reply(f"There is no member {number}. See /members.")
        logger.info("member removed (now %d members)", len(members) - 1)
        try:  # their ratings and notes go with them, and their copies of alerts are no longer looked up
            feedback = FeedbackStore(self._db)
            feedback.clear_user(member.user_id)
            feedback.delete_chat(member.chat_id)
        except Exception as exc:
            logger.warning("removing a member's feedback failed: %s", type(exc).__name__)
        if self._ctx.on_member_change is not None:
            try:
                self._ctx.on_member_change()
            except Exception as exc:
                logger.warning("member change hook failed: %s", type(exc).__name__)
        try:
            self.client.send_message(member.chat_id, "You were removed from this bot by the other members.")
        except Exception as exc:
            logger.debug("removal notice failed: %s", type(exc).__name__)
        return _reply(f"Removed {self._member_name(member.name)}. They no longer receive messages from this bot.")

    # --- safety commands ----------------------------------------------------------------

    def _undo(self, update: Update) -> List[OutgoingMessage]:
        try:
            result = undo(self._store)
        except NothingToUndo as exc:
            return _reply("Nothing to undo: " + esc(str(exc)))
        return self._applied(result)

    def _history(self, update: Update) -> List[OutgoingMessage]:
        versions = history(self._store)
        if not versions:
            return _reply("No versions stored yet.")
        return _reply("\n".join(
            f"v{v.version}  {self._stamp(v.created_at)}  {esc(_clip(v.label, 80))}" for v in versions
        ))

    @staticmethod
    def _stamp(created_at: str) -> str:
        try:
            return datetime.fromisoformat(created_at).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return esc(created_at[:16])

    def _restore(self, update: Update) -> List[OutgoingMessage]:
        token = update.args.strip()
        if not (token.isascii() and token.isdigit()) or len(token) > 9:
            return _reply("Usage: /restore number (see /history)")
        return self._applied(restore(self._store, int(token)))

    def _requeue(self, update: Update) -> List[OutgoingMessage]:
        argument = update.args.strip().lower()
        if argument not in ("", "thresholds"):
            return _reply("Usage: /requeue [thresholds]")
        return self._guarded_requeue(argument, "A cycle is running; send /requeue when it has finished.")

    def _rescore_button(self, update: Update) -> List[OutgoingMessage]:
        """The Re-score button: exactly ``/requeue thresholds`` (same guard, same result line)."""
        if update.text != RESCORE_CALLBACK:
            return _reply("This button is no longer active.")
        return self._guarded_requeue("thresholds", "A cycle is running; press Re-score again when it has finished.")

    def _guarded_requeue(self, argument: str, busy_text: str) -> List[OutgoingMessage]:
        busy = _reply(busy_text)
        guard = self._ctx.cycle_guard
        if guard is None:  # no daemon behind the router (tests): the best available check
            if self._ctx.is_cycle_running():
                return busy
            return self._requeue_now(argument)
        with guard() as acquired:  # the lock is held while the writes run, so no cycle can start meanwhile
            return self._requeue_now(argument) if acquired else busy

    def _requeue_now(self, argument: str) -> List[OutgoingMessage]:
        snapshot = self._snapshot()
        if snapshot is None:
            return _reply(_NO_PROFILE)
        compiled = self._compiled(snapshot)
        if argument == "thresholds":
            rebucket = rebucket_evaluated(self._db, compiled.scoring)
            head = (
                f"checked: {rebucket.checked}, changed: {rebucket.changed}, "
                f"skipped (missing stored fields): {rebucket.skipped_missing}, to digest: {rebucket.to_digest}, "
                f"to dismissed: {rebucket.to_dismissed}, too old: {rebucket.too_old}, "
                f"no facts (location/language not re-decided): {rebucket.no_facts}, "
                f"explanations updated: {rebucket.details_updated}"
            )
            samples = rebucket.samples
        else:
            revived = requeue_prefiltered(self._db, compiled.rules)
            head = (
                f"checked: {revived.checked}, requeued: {revived.requeued}, "
                f"still dropped: {revived.still_dropped}, too old: {revived.too_old}"
            )
            samples = revived.samples
        lines = [esc(head)] + [f"  - {esc(_clip(title))}" for title in samples]
        return _reply("\n".join(lines))


# --- /rejected explanations ---------------------------------------------------------------------------------


def _location_reason(job: JobPosting) -> str:
    """``On-site · Munich, outside your cities`` (English table, as every bot reply)."""
    reason = job.eval_location_reason
    if reason not in LOCATION_REASONS:
        return "location"
    mode = job.eval_work_mode if job.eval_work_mode in ("remote", "hybrid", "onsite") else "unknown"
    place = fit_place(job)  # the place the decision read
    return f"{t(f'work_mode_{mode}', 'en')}{' · ' + place if place else ''}, {t(f'fit_reason_{reason}', 'en')}"


def _language_reason(job: JobPosting) -> str:
    """The failing checks: ``DE C1, you B1; FR required, you —``."""
    checks = job.eval_language_checks if isinstance(job.eval_language_checks, list) else []
    parts = []
    for check in checks:
        if not isinstance(check, dict) or check.get("verdict") == "ok":
            continue
        code = str(check.get("code") or "?").upper()
        need, have = check.get("need"), check.get("have")
        parts.append(f"{code} {need or 'required'}, you {have or '—'}")
    return "; ".join(parts) or "language"


def _reject_reason(job: JobPosting, cause: str, rules: Sequence[CompiledRule]) -> str:
    if cause == CAUSE_LOCATION:
        return _location_reason(job)
    if cause == CAUSE_LANGUAGE:
        return _language_reason(job)
    if cause == CAUSE_DEALBREAKER:
        cons = [c for c in (job.eval_cons or []) if isinstance(c, str) and c.strip()]
        return cons[0] if cons else (job.eval_reasoning or "no reason stored")
    hit = match_title(job.title, rules) if rules else None
    return hit.reason if hit is not None else "a title rule"


def _dropped_reason(row: DroppedJob) -> str:
    return row.reason or row.rule_key or "a title rule"

