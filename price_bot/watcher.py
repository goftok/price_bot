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
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Optional, Union

from price_bot.http import FetchError
from price_bot.models import Listing, Subscription
from price_bot.sources.base import Source, SourceError
from price_bot.store import BASELINE, BELOW_FLOOR, ERROR, FILTERED, MATCHED, Store
from price_bot.textutil import strip_surrogates

log = logging.getLogger(__name__)

MIN_GAP_S = 0.3  # between the end of one poll and the start of the next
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
    requests: int = 0
    error_kinds: Counter = field(default_factory=Counter)  # "HTTP 403", "SourceError", ...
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
        requests_per_min: Union[None, float, Callable[[], float]] = None,
    ):
        self.key = key
        self.source = source
        self.query = query
        self.subscriptions = subscriptions
        self.store = store
        self.interval_s = interval_s
        self.deep_every = max(1, deep_every or source.deep_every)
        self.catchup_window_s = catchup_window_s
        # This watcher's share of the site's request budget; a function when the budget adapts (it
        # drops when the site blocks). The source paces its slower reads by it too.
        self._budget = requests_per_min if callable(requests_per_min) else (lambda: requests_per_min)
        source.poll_budget = self.requests_per_min
        self._spent: list[int] = []  # requests of the last polls
        self._clock: Optional[float] = None
        self.alerter = alerter
        self.stats = WatcherStats()
        self.name = f"{source.name}[{', '.join(s.name for s in subscriptions)}]"

    # ---------------------------------------------------------------------- loop

    def run(self, stop: threading.Event) -> None:
        budget = f", {self.requests_per_min():.0f} requests/min" if self.requests_per_min() else ""
        log.info("watching %s (%s%s)", self.name, self.key, budget)
        while not stop.is_set():
            started = time.monotonic()
            sent_before = self._requests_sent()
            try:
                result = self.poll_once()
            except Exception as exc:  # keep polling whatever happens
                self._on_error(exc)
                # Back off quickly (rate limits count blocked requests too), but not for long.
                backoff = max(self.interval_s, 2.0) * 2 ** min(self.stats.consecutive_errors, 6)
                delay = min(backoff, MAX_ERROR_DELAY_S)
                retry_after = getattr(exc, "retry_after", None)  # the site said how long
                if retry_after:
                    delay = max(delay, min(retry_after, 5 * MAX_ERROR_DELAY_S))
            else:
                self._on_success(result)
                sent_after = self._requests_sent()
                spent = sent_after - sent_before if sent_before is not None and sent_after is not None else result.pages
                delay = self.next_delay(spent)
            delay = delay * random.uniform(0.95, 1.05) - (time.monotonic() - started)
            stop.wait(max(MIN_GAP_S, delay))

    def next_delay(self, spent: int) -> float:
        """Time from the start of one poll to the next: as often as the request budget allows (averaged
        over the last polls, so an occasional bigger poll does not stall the next one)."""
        self._spent = (self._spent + [spent])[-20:]
        self.stats.requests += spent
        budget = self.requests_per_min()
        if not budget:
            return self.interval_s
        return max(self.interval_s, sum(self._spent) / len(self._spent) * 60 / budget)

    def requests_per_min(self) -> Optional[float]:
        return self._budget()

    def _requests_sent(self) -> Optional[int]:
        count = getattr(getattr(self.source, "http", None), "requests", None)
        return count if isinstance(count, int) else None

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
        status = getattr(exc, "status", None)
        self.stats.error_kinds[f"HTTP {status}" if status else type(exc).__name__] += 1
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
        self._clock = None if now is None else now  # tests pass a fixed time; live: when it happens
        now = time.time() if now is None else now
        state = self.store.get_search(self.key)
        if state is None:
            raise RuntimeError(f"search {self.key} is not registered")

        if state.baselined_at is None or state.last_ok_at is None or now - state.last_ok_at > self.catchup_window_s:
            return self._baseline(now, previous_ok=state.last_ok_at)

        deep = self.stats.polls % self.deep_every == 0
        scan = self.source.collect(self.query, deep=deep, known=self._known)
        result = PollResult(pages=scan.pages, listings=len(scan.listings))
        self._handle(scan, now, state, result)
        # Slower reads (the background sweep, the whole list) come after: what the quick read found
        # is on its way to the chat first.
        more = self.source.collect_more(self.query, known=self._known)
        if more is not None:
            result.pages += more.pages
            result.listings += len(more.listings)
            self._handle(more, now, state, result)
        self.store.touch_ok(self.key, now)
        return result

    def _handle(self, scan, now: float, state, result: PollResult) -> None:
        """Record what a read found and queue the new listings that match."""
        now = time.time() if self._clock is None else self._clock  # when found, not when the poll began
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
                if self.source.late_is_normal:  # e.g. approved later than it was created: expected
                    log.info("%s: %s %s went online further down the list; found by the full read",
                             self.name, listing.id, listing.title)
                else:
                    log.warning(
                        "%s: %s %s was not at the top of the list, found further down (sent late)",
                        self.name,
                        listing.id,
                        listing.title,
                    )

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
