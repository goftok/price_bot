"""Polls one search and queues every new matching listing for delivery.

Detection rule: a listing is *new* when this search has never returned its id before
(persistent ``seen`` table). That works for both sites — 2dehands ids are numeric, AutoScout ids
are UUIDs — and, unlike "id greater than the last max id", it does not drop listings that show
up slightly out of order (late moderation, sort-index ties).

* First start (or after being offline longer than ``catchup_window``): *baseline* — everything
  currently listed is recorded as seen and nothing is sent. For sites with monotonic ids the
  highest id becomes a floor: older listings are never sent, even if they surface later
  (promoted ads rotating into view).
* Normal poll: the source collects the newest listings (``Source.collect``: pages newest-first
  until it reaches listings we already know); every listing not seen before is new.
* Every ``deep_every``-th poll is *deep*: the source looks further, for listings that appeared
  late or out of order (AutoScout24: the whole list). The first poll after a start is deep.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from price_bot.http import FetchError
from price_bot.models import Listing, Subscription
from price_bot.sources.base import Source, SourceError
from price_bot.store import BASELINE, BELOW_FLOOR, ERROR, FILTERED, MATCHED, Store
from price_bot.textutil import strip_surrogates

log = logging.getLogger(__name__)

MAX_ERROR_DELAY_S = 60  # a block often ends within a minute or two: look again soon (1 request)
LATE_KEY = "_found_by"  # in a seen row's detail: how a late listing was found


@dataclass
class PollResult:
    pages: int = 0
    listings: int = 0
    new: int = 0
    queued: int = 0
    late: int = 0  # queued listings that only the background sweep found
    baseline: bool = False


@dataclass
class WatcherStats:
    polls: int = 0
    errors: int = 0
    new: int = 0
    queued: int = 0
    late: int = 0
    consecutive_errors: int = 0
    last_error: Optional[str] = None
    last_ok_at: Optional[float] = None
    first_error_at: Optional[float] = None
    pages: list[int] = field(default_factory=list)


class Watcher:
    def __init__(
        self,
        key: str,
        source: Source,
        query: dict,
        subscriptions: list[Subscription],
        store: Store,
        interval_s: float = 8.0,
        deep_every: Optional[int] = None,
        catchup_window_s: float = 3 * 3600,
        alerter=None,
    ):
        self.key = key
        self.source = source
        self.query = query
        self.subscriptions = subscriptions
        self.store = store
        self.interval_s = interval_s
        self.deep_every = max(1, deep_every or source.deep_every)
        self.catchup_window_s = catchup_window_s
        self.alerter = alerter
        self.stats = WatcherStats()
        self.name = f"{source.name}[{', '.join(s.name for s in subscriptions)}]"

    # ---------------------------------------------------------------------- loop

    def run(self, stop: threading.Event) -> None:
        log.info("watching %s every ~%.0fs (%s)", self.name, self.interval_s, self.key)
        while not stop.is_set():
            started = time.monotonic()
            try:
                result = self.poll_once()
            except Exception as exc:  # keep polling whatever happens
                self._on_error(exc)
                # Back off quickly (rate limits count blocked requests too), but not for long.
                delay = min(self.interval_s * (2 ** min(self.stats.consecutive_errors, 6)), MAX_ERROR_DELAY_S)
            else:
                self._on_success(result)
                delay = self.interval_s
            delay = delay * random.uniform(0.85, 1.15) - (time.monotonic() - started)
            stop.wait(max(1.0, delay))

    def _on_success(self, result: PollResult) -> None:
        if self.stats.consecutive_errors:
            down_for = time.time() - (self.stats.first_error_at or time.time())
            log.info("%s recovered after %d failed polls (%.0fs)", self.name, self.stats.consecutive_errors, down_for)
            if self.alerter and down_for > 600:
                self.alerter.notify(f"✅ {self.name} recovered after {down_for / 60:.0f} min of errors")
        self.stats.polls += 1
        self.stats.consecutive_errors = 0
        self.stats.first_error_at = None
        self.stats.last_ok_at = time.time()
        self.stats.new += result.new
        self.stats.queued += result.queued
        self.stats.late += result.late
        self.stats.pages = (self.stats.pages + [result.pages])[-100:]
        if result.new:
            log.info(
                "%s: %d new listing(s), %d queued (%d pages scanned)",
                self.name,
                result.new,
                result.queued,
                result.pages,
            )

    def _on_error(self, exc: Exception) -> None:
        self.stats.errors += 1
        self.stats.consecutive_errors += 1
        self.stats.first_error_at = self.stats.first_error_at or time.time()
        self.stats.last_error = f"{type(exc).__name__}: {exc}"
        expected = isinstance(exc, (FetchError, SourceError))
        log.log(
            logging.WARNING if expected else logging.ERROR,
            "%s poll failed (%d in a row): %s",
            self.name,
            self.stats.consecutive_errors,
            self.stats.last_error,
            exc_info=not expected,
        )
        down_for = time.time() - self.stats.first_error_at
        if self.alerter and down_for > 300:
            self.alerter.alert(
                f"watch-down:{self.key}",
                f"⚠️ {self.name} has been failing for {down_for / 60:.0f} min: {self.stats.last_error}",
            )

    # ---------------------------------------------------------------------- poll

    def poll_once(self, now: Optional[float] = None) -> PollResult:
        now = time.time() if now is None else now
        state = self.store.get_search(self.key)
        if state is None:
            raise RuntimeError(f"search {self.key} is not registered")

        if state.baselined_at is None or state.last_ok_at is None or now - state.last_ok_at > self.catchup_window_s:
            return self._baseline(now, previous_ok=state.last_ok_at)

        deep = self.stats.polls % self.deep_every == 0
        scan = self.source.collect(self.query, deep=deep, known=self._known)
        result = PollResult(pages=scan.pages, listings=len(scan.listings))

        known = self._known(item.id for item in scan.listings)
        fresh = [item for item in scan.listings if item.id not in known]
        # Process oldest first so the chat shows them in publication order.
        if self.source.monotonic_ids:
            fresh.sort(key=lambda item: item.sort_key or 0)
        else:
            fresh.reverse()

        stale = [item for item in fresh if item.id in scan.stale]
        if stale:
            for listing in stale:
                self.store.record_listing(self.key, listing, now, BASELINE)
            log.warning("%s: %d listing(s) recorded as already online, not sent", self.name, len(stale))
            if self.alerter:
                self.alerter.notify(
                    f"⚠️ {self.name}: {len(stale)} unknown listings showed up at once further down the list; "
                    "recorded without sending them (did the site change?)"
                )
        for listing in fresh:
            if listing.id in scan.stale:
                continue
            if state.floor_id is not None and listing.sort_key is not None and listing.sort_key <= state.floor_id:
                self.store.record_listing(self.key, listing, now, BELOW_FLOOR)  # online before the bot started
                continue
            result.new += 1
            late = listing.id in scan.swept
            try:
                queued = self._process(listing, now, state.floor_id, late=late)
            except Exception as exc:
                self._skip(listing, now, exc)
                continue
            result.queued += queued
            if late and queued:
                result.late += 1
                log.warning(
                    "%s: %s %s was not at the top of the list, found further down (sent late)",
                    self.name,
                    listing.id,
                    listing.title,
                )
        self.store.touch_ok(self.key, now)
        return result

    def _known(self, ids) -> set[str]:
        return self.store.seen_ids(self.key, ids)

    def _baseline(self, now: float, previous_ok: Optional[float]) -> PollResult:
        scan = self.source.baseline(self.query)
        listings = scan.listings
        floor = None
        if self.source.monotonic_ids:
            keys = [item.sort_key for item in listings if item.sort_key is not None]
            floor = max(keys) if keys else None
        self.store.record_baseline(self.key, listings, now, floor)
        if previous_ok is None:
            log.info(
                "%s: first run, %d current listings recorded as baseline (floor=%s)", self.name, len(listings), floor
            )
        else:
            gap = (now - previous_ok) / 60
            log.warning(
                "%s: offline for %.0f min (> catch-up window); re-baselined, listings from that gap are skipped",
                self.name,
                gap,
            )
            if self.alerter:
                self.alerter.notify(
                    f"ℹ️ {self.name}: bot was offline for {gap:.0f} min; listings from that time were skipped"
                )
        return PollResult(pages=scan.pages, listings=len(listings), baseline=True)

    def _skip(self, listing: Listing, now: float, exc: Exception) -> None:
        """A listing that can't be processed must not hold up the others: it would fail again on
        every poll. It is recorded as an error, so it is not retried forever and the audit lists it."""
        error = strip_surrogates(f"{type(exc).__name__}: {exc}")[:300]
        log.error("%s: could not process %s (%s): %s", self.name, listing.id, listing.url, error, exc_info=exc)
        if self.alerter:
            self.alerter.alert(f"listing-error:{self.key}", f"⚠️ {self.name}: could not process {listing.url}: {error}")
        try:
            bare = Listing(listing.source, listing.id, listing.url, "", sort_key=listing.sort_key)
            self.store.record_listing(self.key, bare, now, ERROR, {"error": error})
        except Exception:
            log.exception("%s: could not record %s either", self.name, listing.id)

    def _process(self, listing: Listing, now: float, floor: Optional[int], late: bool = False) -> int:
        if floor is not None and listing.sort_key is not None and listing.sort_key <= floor:
            self.store.record_listing(self.key, listing, now, BELOW_FLOOR)
            return 0
        detail: dict[str, str] = {LATE_KEY: "sweep"} if late else {}
        deliveries: list[tuple[str, str]] = []
        for sub in self.subscriptions:
            reason = sub.filters.check(listing)
            detail[sub.name] = reason or "matched"
            if reason is None:
                deliveries.append((sub.name, sub.chat_id))
        self.store.record_listing(self.key, listing, now, MATCHED if deliveries else FILTERED, detail, deliveries)
        log.debug("%s %s %s → %s", self.name, listing.id, listing.title, detail)
        return len(deliveries)
