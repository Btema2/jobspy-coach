import logging
import time
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple
import httpx

from src.logging_config import redact_secrets
from src.notifier.templates import digest_markup, format_digest_messages, format_wow_alert
from src.storage.models import JobPosting

logger = logging.getLogger(__name__)

# (chat id, message id) of one delivered copy; the id is None when Telegram's answer did not carry one.
Delivery = Tuple[str, Optional[int]]


class SentLog(Protocol):
    """Where delivered alert and digest messages are remembered (``FeedbackStore.record_sent``)."""

    def record_sent(
        self, chat_id: int, message_id: int, items: Sequence[Tuple[int, int]], kind: str, now: float
    ) -> None: ...


class TelegramNotifier:
    def __init__(
        self,
        token: str,
        chat_id: str,
        timeout: float = 15.0,
        client: Optional[httpx.Client] = None,
    ):
        self.token = token
        self.chat_id = chat_id
        # Further members' chats (the bot's shared conversation): every message also goes to each of them.
        self.extra_chat_ids: List[str] = []
        self.timeout = timeout
        self.api_url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        self._external_client = client is not None
        self._client = client or httpx.Client(timeout=self.timeout)
        # Messages the last ``send_daily_digest`` planned (its chunks); the return value is the delivered count.
        self.last_digest_total = 0
        # Set by the daemon: every delivered copy of an alert or digest message is recorded there, so a reply
        # to it (or a button on it) can be tied to its job. None: nothing is recorded.
        self.sent_log: Optional[SentLog] = None

    @classmethod
    def from_settings(
        cls,
        settings: Optional[Any] = None,
        timeout: float = 15.0,
        client: Optional[httpx.Client] = None,
    ) -> "TelegramNotifier":
        if settings is None:
            from src.config import get_settings

            settings = get_settings()
        return cls(
            token=settings.telegram_bot_token,
            chat_id=settings.telegram_chat_id,
            timeout=timeout,
            client=client,
        )

    def close(self) -> None:
        if not self._external_client and not self._client.is_closed:
            self._client.close()

    def __enter__(self) -> "TelegramNotifier":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _recipients(self) -> List[str]:
        recipients = [str(self.chat_id)]
        for chat in self.extra_chat_ids or ():
            chat = str(chat).strip()
            if chat and chat not in recipients:
                recipients.append(chat)
        return recipients

    def send_message(self, html_text: str, reply_markup: Optional[Dict[str, Any]] = None) -> bool:
        """Send to the alert chat and to every further member; True when at least one of them got it."""
        return bool(self.deliver(html_text, reply_markup))

    def deliver(
        self,
        html_text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        on_copy: Optional[Callable[[Delivery], None]] = None,
    ) -> List[Delivery]:
        """Like ``send_message``, but the copies that were delivered: ``(chat id, message id)`` each.

        ``on_copy`` runs right after each delivered copy, before the next member's is sent, so a reply to the
        first copy finds it recorded even while later copies wait out a 429."""
        if not self.token or not self.chat_id:
            logger.warning("Telegram Bot Token or Chat ID not configured. Skipping notification.")
            return []
        delivered: List[Delivery] = []
        for index, chat in enumerate(self._recipients()):
            ok, message_id = self._send_one(chat, html_text, reply_markup)
            if ok:
                delivered.append((chat, message_id))
                if on_copy is not None:
                    on_copy((chat, message_id))
            elif index > 0:  # the chat id is private: the member's position only
                logger.warning("Telegram notification not delivered to member %d", index + 1)
        return delivered

    def _recorder(
        self, items: Sequence[Tuple[int, int]], kind: str
    ) -> Optional[Callable[[Delivery], None]]:
        """An ``on_copy`` that remembers one delivered copy (best effort: a failure never undoes a delivery and
        is logged by type name); None when nothing is to be recorded."""
        log = self.sent_log
        if log is None or not items:
            return None

        def record(delivery: Delivery) -> None:
            chat, message_id = delivery
            if message_id is None:
                return
            try:
                log.record_sent(int(chat), message_id, items, kind, time.time())
            except Exception as exc:
                logger.warning("Could not record a sent %s message: %s", kind, type(exc).__name__)

        return record

    def _send_one(
        self, chat_id: str, html_text: str, reply_markup: Optional[Dict[str, Any]]
    ) -> Tuple[bool, Optional[int]]:
        """One sendMessage call (with up to two 429 retries): delivered, and the message id Telegram returned."""
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": html_text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup

        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                resp = self._client.post(self.api_url, json=payload)
                if resp.status_code == 429:
                    retry_after = 5
                    try:
                        data = resp.json()
                        if isinstance(data, dict):
                            retry_after = data.get("parameters", {}).get("retry_after", 5)
                    except Exception:
                        pass
                    if "Retry-After" in resp.headers:
                        try:
                            retry_after = int(resp.headers["Retry-After"])
                        except (ValueError, TypeError):
                            pass

                    if attempt < max_retries:
                        logger.warning(
                            f"Telegram rate limited (429). Retrying after {retry_after}s (attempt {attempt + 1}/{max_retries})"
                        )
                        time.sleep(float(retry_after))
                        continue
                    else:
                        logger.error(
                            f"Telegram rate limited (429). Max retries ({max_retries}) exceeded."
                        )
                        return False, None

                resp.raise_for_status()
                return True, _message_id(resp)
            except httpx.HTTPStatusError as e:
                # Never log str(e): httpx embeds the full request URL, which contains the bot token.
                logger.error(f"Telegram HTTP error: status {e.response.status_code}")
                return False, None
            except Exception as e:
                # str(e) may embed the request URL (bot token): always pass it through the shared redactor.
                logger.error(f"Failed to send Telegram notification: {type(e).__name__}: {redact_secrets(str(e))}")
                return False, None
        return False, None

    def send_wow_alert(self, job: JobPosting, lang: Optional[str] = None) -> bool:
        text, markup = format_wow_alert(job, lang=lang)
        record = self._recorder([(1, job.id)] if job.id is not None else [], "wow")
        return bool(self.deliver(text, reply_markup=markup, on_copy=record))

    def send_daily_digest(
        self,
        jobs: List[JobPosting],
        date_str: str,
        update_notice: Optional[str] = None,
        lang: Optional[str] = None,
        health_line: Optional[str] = None,
    ) -> int:
        self.last_digest_total = 0
        if not jobs:
            return 0

        messages = format_digest_messages(
            jobs, date_str=date_str, update_notice=update_notice, lang=lang, health_line=health_line
        )
        self.last_digest_total = len(messages)
        sent_count = 0
        for chunk, shown in messages:
            items = [(item_no, job.id) for item_no, job in shown if job.id is not None]
            record = self._recorder(items, "digest")
            if self.deliver(chunk, reply_markup=digest_markup(items, lang), on_copy=record):
                sent_count += 1
            # Respect 1 msg/sec pacing
            time.sleep(1.0)
        return sent_count


def _message_id(response: Any) -> Optional[int]:
    """``result.message_id`` of a sendMessage answer (None when the body does not carry one)."""
    try:
        body = response.json()
    except Exception:
        return None
    result = body.get("result") if isinstance(body, dict) else None
    message_id = result.get("message_id") if isinstance(result, dict) else None
    return message_id if isinstance(message_id, int) and not isinstance(message_id, bool) else None
