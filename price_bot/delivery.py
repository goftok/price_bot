"""Sends queued listings to Telegram, one worker per chat.

A delivery stays ``pending`` until Telegram confirms it. Rate limits and outages only delay
it; a delivery is marked ``failed`` only after many attempts over many hours (and the admin
chat is told).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from price_bot.enrich import Enricher, Enrichment
from price_bot.messages import OutgoingMessage, build_message
from price_bot.models import Listing, Subscription
from price_bot.store import Delivery, Store
from price_bot.telegram import BadRequest, ChatMigrated, PermanentError, RetryLater, Telegram, TelegramError

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 25  # with the backoff below this is ~10 hours of trying
MAX_BACKOFF_S = 30 * 60


class Alerter:
    """Operational messages for the admin chat (if configured), throttled per topic."""

    def __init__(self, telegram: Optional[Telegram], admin_chat_id: Optional[str], throttle_s: float = 1800):
        self.telegram = telegram
        self.admin_chat_id = admin_chat_id
        self.throttle_s = throttle_s
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def alert(self, topic: str, text: str) -> None:
        log.warning("ALERT %s", text)
        with self._lock:
            if time.time() - self._last.get(topic, 0) < self.throttle_s:
                return
            self._last[topic] = time.time()
        self._send(text)

    def notify(self, text: str) -> None:
        log.info("NOTIFY %s", text)
        self._send(text)

    def _send(self, text: str) -> None:
        if not self.telegram or not self.admin_chat_id:
            return
        try:
            self.telegram.send_text(self.admin_chat_id, text)
        except Exception as exc:
            log.warning("could not send admin message: %s", exc)


class ChatSender:
    def __init__(
        self,
        chat_id: str,
        store: Store,
        telegram: Telegram,
        enricher: Optional[Enricher],
        subscriptions: dict[str, Subscription],
        alerter: Optional[Alerter] = None,
        min_interval_s: float = 1.1,
    ):
        self.chat_id = str(chat_id)  # queue key (what deliveries are stored under)
        self.target_chat_id = str(chat_id)  # where messages go (changes if the group is migrated)
        self.store = store
        self.telegram = telegram
        self.enricher = enricher
        self.subscriptions = subscriptions
        self.alerter = alerter
        self.min_interval_s = min_interval_s
        self.sent = 0
        self.errors = 0
        self.name = f"chat {self.chat_id}"

    def run(self, stop: threading.Event) -> None:
        log.info("delivery worker for %s started", self.name)
        while not stop.is_set():
            try:
                version = self.store.queue_version
                delivery = self.store.next_pending(self.chat_id, time.time())
                if delivery is None:
                    # Wake up as soon as a listing is queued (retries that are due: within 0.5 s).
                    self.store.wait_for_queue(version, 0.5)
                    continue
                pause = self.deliver(delivery)
                stop.wait(pause)
            except Exception:
                log.exception("delivery worker for %s crashed; continuing", self.name)
                stop.wait(5)

    def deliver(self, delivery: Delivery) -> float:
        """Try to send one delivery. Returns how long to pause before the next one.

        The message goes out right away; the price comparison and seller details are looked up
        afterwards and added by editing it, so they never delay it."""
        listing = delivery.listing
        subscription = self.subscriptions.get(delivery.subscription)
        label = subscription.distance_label if subscription else None
        message = build_message(listing, None, label)
        now = time.time()
        try:
            message_id = self.telegram.send_listing(self.target_chat_id, message)
        except RetryLater as exc:
            self.errors += 1
            log.warning("%s: Telegram asks to retry %s in %.0fs (%s)", self.name, listing.id, exc.seconds, exc)
            self.store.defer(delivery.id, now + exc.seconds, str(exc), count_attempt=not exc.rate_limited)
            return exc.seconds if exc.rate_limited else 1.0
        except ChatMigrated as exc:
            self.errors += 1
            old = self.target_chat_id
            self.target_chat_id = exc.new_chat_id
            if self.alerter:
                self.alerter.alert(
                    f"migrated:{old}",
                    f"⚠️ Chat {old} became a supergroup with id {exc.new_chat_id}. "
                    f"Update the chat id environment variable to {exc.new_chat_id}.",
                )
            return 0.0
        except (BadRequest, PermanentError) as exc:
            self.errors += 1
            attempts = delivery.attempts + 1
            error = f"{type(exc).__name__}: {exc}"
            if attempts >= MAX_ATTEMPTS:
                self.store.mark_failed(delivery.id, error)
                log.error("%s: giving up on %s after %d attempts: %s", self.name, listing.url, attempts, error)
                if self.alerter:
                    self.alerter.alert(
                        f"failed:{self.chat_id}", f"❌ Could not deliver {listing.url} to {self.chat_id}: {error}"
                    )
            else:
                backoff = min(30 * 2 ** min(attempts, 10), MAX_BACKOFF_S)
                self.store.defer(delivery.id, now + backoff, error)
                log.warning(
                    "%s: %s failed (%s); attempt %d, retrying in %.0fs", self.name, listing.id, error, attempts, backoff
                )
                if self.alerter and attempts >= 3:
                    self.alerter.alert(
                        f"send:{self.chat_id}", f"⚠️ Telegram keeps rejecting messages for chat {self.chat_id}: {error}"
                    )
            return 1.0

        sent_at = time.time()
        self.store.mark_sent(delivery.id, message_id, sent_at)
        self.sent += 1
        lag = time.time() - delivery.created_at
        log.info(
            "sent %s %s → %s (%s) in %.1fs; found at %s",
            listing.source,
            listing.id,
            delivery.subscription,
            listing.title[:60],
            lag,
            listing.found_at(),
        )
        if self.enricher:
            self.enricher.views_at_send(listing, sent_at)
        if self.enricher and self.enricher.active and message_id is not None:
            chat = self.target_chat_id

            def then(found: Enrichment) -> None:
                self.add_details(chat, message_id, listing, label, message, found, delivery.subscription)

            self.enricher.enrich_later(listing, then)
        return self.min_interval_s

    def add_details(
        self,
        chat_id: str,
        message_id: int,
        listing: Listing,
        label: Optional[tuple[str, tuple[float, float]]],
        sent: OutgoingMessage,
        enrichment: Enrichment,
        subscription: Optional[str] = None,
    ) -> None:
        """Edit a sent listing to add what the lookups found (nothing to add: no edit). What they
        found is kept, so the message can be rebuilt later (the nightly check)."""
        full = build_message(listing, enrichment, label)
        if (full.html, full.buttons) == (sent.html, sent.buttons):
            return
        if subscription:
            self.store.set_details(subscription, listing.id, enrichment.to_dict())
        for _ in range(3):
            try:
                self.telegram.edit_listing(chat_id, message_id, full)
                return
            except RetryLater as exc:
                time.sleep(min(exc.seconds, 60))
            except TelegramError as exc:
                log.warning("%s: could not add the details to %s: %s", self.name, listing.id, exc)
                return
        log.warning("%s: gave up adding the details to %s (rate limited)", self.name, listing.id)
