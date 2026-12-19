"""Once a night (``NIGHTLY_AT``, Brussels time, when hardly anything is published):

* which listings sent in the last 24 hours are no longer online (sold, removed) or reserved; their
  messages get a line on top saying so;
* a report to ``ADMIN_CHAT_ID``: how fast listings reached the chat after they were published, how
  complete the day was (every matching listing still online today or since yesterday, checked
  against what was sent, with links to anything lost), what is gone, and how the bot ran.

Few requests: each search's result list is read once (it also serves the completeness audit); a
sent listing that is still in it is online, and on 2dehands the list also says whether it is
reserved. Only listings missing from it get their own page checked, plus a sample for the
publication times, which only the listing's page has.

Run it now with ``python -m price_bot.nightly`` (``--no-edit``: do not edit messages); it then reads
at 5 requests a minute per site, so that it can run next to the bot.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from price_bot.audit import (
    CLI_RATE_PER_MIN,
    RECHECK_S,
    AuditResult,
    WatchedSearch,
    audit_search,
    crawl,
    watched_searches,
)
from price_bot.enrich import Enrichment
from price_bot.http import FetchError, HttpClient, RateLimiter, set_host_limit
from price_bot.messages import build_message
from price_bot.models import Listing, Subscription
from price_bot.sources import SOURCES
from price_bot.sources.base import Source
from price_bot.store import ACTIVE, FAILED, GONE, PENDING, RESERVED, SENT, Store
from price_bot.telegram import RetryLater, Telegram, TelegramError
from price_bot.watcher import LATE_KEY

log = logging.getLogger(__name__)

TZ = ZoneInfo("Europe/Brussels")
LOOKBACK_S = 24 * 3600
STATUS_LINES = {GONE: "❌ NO LONGER ONLINE (sold or removed)", RESERVED: "⏸️ RESERVED"}
EDIT_GAP_S = 3.1  # between two message edits: Telegram allows ~20 messages a minute in one group
# Inside the bot the check takes this share of a site's current request rate (at most NIGHTLY_RATE):
# the watchers poll a little slower for the ~40 minutes it takes, when hardly anything is published.
# With only what they left over it took over 5 hours on Railway.
NIGHT_SHARE = 0.4
SLOW_S = 60  # sent later than this after publication: listed in the report (the slowest few)
# How a listing that should have reached the chat went missing, for the report.
PROBLEMS = {
    "never_seen": "never seen by the bot",
    "pending": "still waiting to be sent",
    "failed": "sending failed",
    "error": "could not be checked",
}
SITE_NAMES = {"2dehands": "2dehands", "autoscout24": "AutoScout24"}


def next_run(at: str, now: Optional[float] = None) -> float:
    """The next time it is ``at`` ("03:30") in Brussels."""
    hour, minute = (int(x) for x in at.split(":"))
    current = datetime.fromtimestamp(time.time() if now is None else now, TZ)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target = (target + timedelta(days=1)).replace(hour=hour, minute=minute)
    return target.timestamp()


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")


def _secs(value: float) -> str:
    if value < 100:
        return f"{value:.0f} s" if value >= 10 else f"{value:.1f} s"
    if value < 5400:
        return f"{value / 60:.0f} min"
    return f"{value / 3600:.1f} h"


def _spread(values: list[float]) -> str:
    """median, mean and 90th percentile."""
    v = sorted(values)
    p90 = v[min(len(v) - 1, int(0.9 * len(v)))]
    return f"median {_secs(statistics.median(v))}, mean {_secs(statistics.mean(v))}, 90% within {_secs(p90)}"


@dataclass
class SearchNight:
    """What the nightly check found for one search."""

    search: WatchedSearch
    audit: list[AuditResult] = field(default_factory=list)
    crawled: int = 0
    sent: Counter = field(default_factory=Counter)  # per subscription
    listings: int = 0
    gone: int = 0
    reserved: int = 0
    marked: int = 0
    checked: int = 0
    check_errors: int = 0
    stopped: Optional[str] = None  # why the checks stopped early (blocked)
    published_to_sent: list[float] = field(default_factory=list)
    published_to_sent_further_down: list[float] = field(default_factory=list)
    found_to_sent: list[float] = field(default_factory=list)
    during_restart: int = 0  # published while the bot was (re)starting: sent when it was back
    slowest: list[tuple[float, str, str]] = field(default_factory=list)  # (lag, title, url)
    views: list[tuple[int, int, float, str, str]] = field(default_factory=list)  # views, saves, hours, title, url
    # 2dehands: views when the bot sent it, (views, seconds from publication to that read, title, url)
    send_views: list[tuple[int, Optional[float], str, str]] = field(default_factory=list)
    late: int = 0
    error: Optional[str] = None


class Nightly:
    def __init__(
        self,
        store: Store,
        subscriptions: dict[str, Subscription],
        telegram: Optional[Telegram],
        *,
        sample: int = 100,
        rate_per_min: float = 10.0,
        watchers: list = (),  # type: ignore[assignment]
        senders: list = (),  # type: ignore[assignment]
        limiters: Optional[dict[str, RateLimiter]] = None,
        started_at: Optional[float] = None,
        sources: Optional[Callable[[str], Source]] = None,
        sleep: Callable[[float], Any] = time.sleep,
        wait: Optional[Callable[[float], Any]] = None,
    ):
        self.store = store
        self.subscriptions = subscriptions
        self.telegram = telegram
        self.sample = sample
        self.rate_per_min = rate_per_min
        self.watchers = list(watchers)
        self.senders = list(senders)
        self.limiters = limiters or {}
        self.started_at = started_at
        self.sources = sources or self._source
        self.sleep = sleep
        self.wait = wait or sleep  # before re-checking listings the bot has not seen yet; true: stop
        self._last: dict[str, dict] = {}  # watcher stats (and site blocks) at the last report
        self._edit_lock = threading.Lock()  # both sites edit messages in the same chats
        self._last_at: Optional[float] = None

    def _source(self, name: str) -> Source:
        limiter = self.limiters.get(name)
        if limiter is None:  # on its own (the CLI): slowly, with what is left
            return SOURCES[name](HttpClient(min_interval=60 / self.rate_per_min, retries=2, background=True))
        rate = min(self.rate_per_min, NIGHT_SHARE * limiter.per_minute)
        return SOURCES[name](HttpClient(min_interval=60 / rate, retries=2))

    # ----------------------------------------------------------------- the night

    def run(self, now: Optional[float] = None, edit: bool = True) -> str:
        now = time.time() if now is None else now
        since = now - LOOKBACK_S
        nights = [SearchNight(search) for search in watched_searches(self.store, self.subscriptions)]

        def check(night: SearchNight) -> None:
            try:
                self._check(night, now, since, edit)
            except Exception as exc:  # one site failing must not cost the other its report
                log.exception("nightly check of %s failed", night.search.key)
                night.error = f"{type(exc).__name__}: {exc}"

        # The sites side by side (each has its own request limit).
        threads = [threading.Thread(target=check, args=(n,), name=f"nightly-{n.search.source}") for n in nights]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        report = self.report(nights, now)
        self._snapshot(now)
        return report

    def _check(self, night: SearchNight, now: float, since: float, edit: bool) -> None:
        search = night.search
        source = self.sources(search.source)
        crawled = crawl(source, source.audit_queries(search.query, wide=True), source.audit_pages)
        online = {item.id for listings in crawled for item in listings}
        reserved = {item.id for listings in crawled for item in listings if item.reserved}  # 2dehands says so
        night.crawled = len(online)
        # A listing the bot has not seen yet may be on its way (it just went online): look again
        # 5 minutes later (in the database, no requests) before calling it lost.
        night.audit = audit_search(
            self.store, search, source, now, wide=True, crawled=crawled, recheck_s=RECHECK_S, wait=self.wait
        )

        names = {s.name for s in search.subscriptions}
        rows = [r for r in self.store.sent_since(since) if r["subscription"] in names]
        by_listing: dict[str, list] = defaultdict(list)
        for row in rows:
            by_listing[row["listing_id"]].append(row)
            night.sent[row["subscription"]] += 1
        night.listings = len(by_listing)
        seen = self.store.seen_rows(search.key)
        known = self.store.checks(source.name, by_listing)

        # Which pages to look at: missing from the list (gone?), and a sample for the publication time.
        look = [i for i in by_listing if i not in online]
        timeless = [i for i in by_listing if i not in look and not (known.get(i) and known[i]["published_at"])]
        look += random.sample(timeless, min(self.sample, len(timeless)))
        log.info("nightly %s: %d listings online, %d sent in 24 h, looking at %d of their pages",
                 search.key, len(online), len(by_listing), len(look))
        states: dict[str, str] = {i: RESERVED if i in reserved else ACTIVE for i in by_listing if i in online}
        for listing_id in look:
            url = json.loads(by_listing[listing_id][0]["listing_json"]).get("url")
            try:
                result = source.check_listing(url)
            except FetchError as exc:
                if exc.status in (403, 429):  # blocked: stop for tonight, the watchers need the budget
                    night.stopped = f"HTTP {exc.status} after {night.checked} pages"
                    break
                night.check_errors += 1
                continue
            except Exception as exc:
                log.warning("nightly: could not check %s: %r", url, exc)
                night.check_errors += 1
                continue
            night.checked += 1
            if listing_id not in online:  # for one in the list, the list is newer than the sample
                states[listing_id] = result.state
            checked_at = time.time()
            self.store.record_check(
                source.name, listing_id, result.state, result.published_at, checked_at, result.views, result.saves
            )
            if result.views is not None:
                listing = json.loads(by_listing[listing_id][0]["listing_json"])
                hours = max(0.0, now - result.published_at) / 3600 if result.published_at else 0.0
                night.views.append((result.views, result.saves or 0, hours, listing.get("title") or listing_id, url))
                log.info("nightly %s %s: %d views, %d saves after %.0f h: %s %s", source.name, listing_id,
                         result.views, result.saves or 0, hours, (listing.get("title") or "")[:50], url)

        # Mark the messages (or take the mark off a listing that is no longer reserved).
        known = self.store.checks(source.name, by_listing)
        for listing_id, deliveries in by_listing.items():
            state = states.get(listing_id)
            if state is None:
                continue  # missing from the list but its page could not be checked: leave it
            night.gone += state == GONE
            night.reserved += state == RESERVED
            wanted = state if state in STATUS_LINES else None
            if wanted and any(row["marked"] != wanted for row in deliveries):
                _log_change(source.name, listing_id, wanted, deliveries[0], known.get(listing_id), now)
            for row in deliveries:
                if row["marked"] == wanted or row["message_id"] is None:
                    continue
                if edit and not self._edit(row, wanted):
                    continue
                self.store.set_marked(row["id"], wanted)
                night.marked += 1

        log.info("nightly %s: %d no longer online, %d reserved, %d messages marked%s",
                 search.key, night.gone, night.reserved, night.marked,
                 f" (page checks stopped: {night.stopped})" if night.stopped else "")

        # How fast: publication (2dehands) or creation (AutoScout24) -> sent, and found -> sent.
        starts = [float(x) for x in json.loads(self.store.kv_get("starts") or "[]")]
        for listing_id, deliveries in by_listing.items():
            sent_at = min(r["sent_at"] for r in deliveries)
            check = known.get(listing_id)
            if check is not None and check["send_views"] is not None:
                listing = json.loads(deliveries[0]["listing_json"])
                after = check["send_read_at"] - check["published_at"] if check["published_at"] else None
                night.send_views.append(
                    (check["send_views"], after, listing.get("title") or listing_id, listing.get("url") or "")
                )
            row = seen.get(listing_id)
            further_down = bool(row and LATE_KEY in (row["detail"] or ""))
            night.late += further_down
            if row:
                night.found_to_sent.append(max(0.0, sent_at - row["first_seen_at"]))
            published = known.get(listing_id)
            if published and published["published_at"]:
                lag = max(0.0, sent_at - published["published_at"])
                if any(published["published_at"] < start <= sent_at for start in starts):
                    night.during_restart += 1  # the bot was not running: not its speed
                elif further_down:
                    night.published_to_sent_further_down.append(lag)
                else:
                    night.published_to_sent.append(lag)
                    if lag > SLOW_S:
                        listing = json.loads(deliveries[0]["listing_json"])
                        night.slowest.append((lag, listing.get("title") or listing_id, listing.get("url") or ""))

    def _edit(self, row, state: Optional[str]) -> bool:
        if self.telegram is None:
            return False
        listing = Listing.from_dict(json.loads(row["listing_json"]))
        sub = self.subscriptions.get(row["subscription"])
        details = Enrichment.from_dict(json.loads(row["details_json"])) if row["details_json"] else None
        status = f"{STATUS_LINES[state]} · {_clock(time.time())}" if state else None
        message = build_message(listing, details, sub.distance_label if sub else None, status=status)
        with self._edit_lock:
            for _ in range(3):
                try:
                    self.telegram.edit_listing(row["chat_id"], row["message_id"], message)
                    self.sleep(EDIT_GAP_S)
                    return True
                except RetryLater as exc:
                    self.sleep(min(exc.seconds, 60))
                except TelegramError as exc:
                    log.warning("nightly: could not mark %s in %s: %s", listing.id, row["chat_id"], exc)
                    return False
            return False

    # ----------------------------------------------------------------- the report

    def report(self, nights: list[SearchNight], now: float) -> str:
        lines = [f"🌙 Night report {_clock(now)} (last 24 hours)"]
        for night in nights:
            lines += [""] + self._site_lines(night)
        lines += [""] + self._bot_lines(now)
        return "\n".join(lines)

    def _site_lines(self, night: SearchNight) -> list[str]:
        search = night.search
        site = SITE_NAMES.get(search.source, search.source)
        names = ", ".join(s.name for s in search.subscriptions)
        out = [f"{site} ({names})"]
        if night.error:
            return out + [f"• ⚠️ check failed: {night.error}"]
        total = sum(night.sent.values())
        out.append(f"• Sent: {total}" + (f" ({', '.join(f'{k} {v}' for k, v in sorted(night.sent.items()))})"
                                         if len(night.sent) > 1 else ""))
        what = "Published" if search.source == "2dehands" else "Created"
        if night.published_to_sent:
            v = night.published_to_sent
            within = " · ".join(f"{s} s {sum(x <= s for x in v) / len(v) * 100:.0f}%" for s in (10, 15, 30, 60))
            note = "; the site shows a listing ~30 s after it is created" if search.source == "autoscout24" else ""
            out.append(f"• {what} → in the chat: {_spread(v)} ({len(v)} listings looked at{note})")
            out.append(f"   within {within}")
            for lag, title, url in sorted(night.slowest, reverse=True)[:3]:
                out.append(f"   – slow: {_secs(lag)} {title[:40]} {url}")
        if night.send_views:
            counts = [v[0] for v in night.send_views]
            share = {label: sum(1 for c in counts if test(c)) / len(counts) * 100 for label, test in
                     (("0", lambda c: c == 0), ("1", lambda c: c == 1), ("2-4", lambda c: 2 <= c <= 4),
                      ("5+", lambda c: c >= 5))}
            afters = [v[1] for v in night.send_views if v[1] is not None]
            when = f"; read {statistics.median(afters):.0f} s after publication on median" if afters else ""
            out.append(f"• Views when we sent it ({len(counts)} listings{when}): "
                       + " · ".join(f"{k} views {v:.0f}%" for k, v in share.items())
                       + f"; median {statistics.median(counts):.0f}, mean {statistics.mean(counts):.1f}")
            for views, after, title, url in sorted(night.send_views, key=lambda v: -v[0])[:3]:
                if views >= 5:
                    at = f" {_secs(after)} after publication" if after is not None else ""
                    out.append(f"   – {views} views already{at}: {title[:40]} {url}")
        if night.during_restart:
            out.append(f"• {night.during_restart} published while the bot was restarting (sent when it was back): "
                       f"not counted above")
        if night.published_to_sent_further_down:
            late = night.published_to_sent_further_down
            if search.source == "autoscout24":  # created long before they went online: not the bot's speed
                out.append(f"• {len(late)} went online further down the list, typically hours after they were "
                           f"created (approval, or the dealer published later): not counted above")
            else:
                out.append(f"• Went online further down the list ({len(late)}): "
                           f"{what.lower()} → in the chat {_spread(late)}")
        if night.found_to_sent:
            out.append(f"• Found → in the chat: {_spread(night.found_to_sent)}")
        if night.late:
            out.append(f"• Found further down the list, not on top: {night.late} of {night.listings}")
        for result in night.audit:
            if result.error:
                out.append(f"• {result.subscription}: completeness check failed: {result.error}")
                continue
            share = result.delivered / result.expected * 100 if result.expected else 100.0
            icon = "✅" if result.ok else "❌"
            extra = f", {len(result.problems)} not delivered" if result.problems else ""
            out.append(f"• {icon} {result.subscription}: {result.delivered}/{result.expected} of the matching "
                       f"listings online since yesterday delivered ({share:.1f}%{extra})")
            for problem in result.problems[:10]:
                why = PROBLEMS.get(problem.kind, problem.kind)
                if problem.kind in ("failed", "error", "pending") and problem.detail:
                    why += f" ({problem.detail[:80]})"
                out.append(f"   – {why}: €{problem.price} {problem.title[:40]} {problem.url}")
            if len(result.problems) > 10:
                out.append(f"   – … and {len(result.problems) - 10} more")
        if night.views:
            views = sorted(v[0] for v in night.views)
            hours = statistics.median(v[2] for v in night.views)
            saved = sum(1 for v in night.views if v[1]) / len(night.views) * 100
            p90 = views[min(len(views) - 1, int(0.9 * len(views)))]
            out.append(f"• Views ({len(views)} listings looked at, online {hours:.0f} h on median): median "
                       f"{statistics.median(views):.0f}, 90% up to {p90}; saved by someone: {saved:.0f}%")
            for v, saves, h, title, url in sorted(night.views, reverse=True)[:3]:
                out.append(f"   – {v} views, {saves} saves in {h:.0f} h: {title[:40]} {url}")
        if night.listings:
            out.append(f"• No longer online: {night.gone} of {night.listings} sent "
                       f"({night.gone / night.listings * 100:.0f}%), reserved: {night.reserved}; "
                       f"messages marked: {night.marked}")
        if night.stopped or night.check_errors:
            out.append(f"• Page checks: {night.checked}"
                       + (f", stopped: {night.stopped}" if night.stopped else "")
                       + (f", {night.check_errors} failed" if night.check_errors else ""))
        return out

    def _bot_lines(self, now: float) -> list[str]:
        out = ["Bot"]
        if self.started_at:
            starts = [float(x) for x in json.loads(self.store.kv_get("starts") or "[]") if float(x) > now - LOOKBACK_S]
            restarts = max(0, len(starts) - 1) if starts else 0
            out.append(f"• Running since {_clock(self.started_at)}"
                       + (f", {restarts} restart(s) in 24 h" if restarts else ", no restarts in 24 h"))
        since = self._last_at or self.started_at
        for watcher in self.watchers:
            st = watcher.stats
            last = self._last.get(watcher.key, {})
            polls = st.polls - last.get("polls", 0)
            requests = st.requests - last.get("requests", 0)
            kinds = st.error_kinds - Counter(last.get("error_kinds", {}))
            span = (now - since) if since else None
            every = f", every {span / polls:.1f} s" if span and polls else ""
            per_poll = f", {requests / polls:.1f} requests each" if polls else ""
            errors = ", ".join(f"{k} ×{v}" for k, v in kinds.most_common()) or "none"
            out.append(f"• {watcher.name}: {polls} polls{every}{per_poll}; errors: {errors}")
        for site, limiter in self.limiters.items():
            last = self._last.get(f"blocks:{site}", {})
            blocks = limiter.blocks - last.get("blocks", 0)
            refused = limiter.refusals - last.get("refusals", 0)
            line = (f"• {SITE_NAMES.get(site, site)} requests: {limiter.per_minute:.1f} a minute "
                    f"(most {limiter.max_rate * 60:.0f}); refused by the site: {refused}")
            if blocks:
                line += f", slowed down {blocks}× (each time 20%)"
            elif limiter.per_minute < limiter.max_rate * 60:
                line += " (slowed down earlier)"
            out.append(line)
        counts = self.store.delivery_counts(since=now - LOOKBACK_S)
        sent = sum(v for (_, s), v in counts.items() if s == SENT)
        failed = sum(v for (_, s), v in counts.items() if s == FAILED)
        pending = sum(v for (_, s), v in counts.items() if s == PENDING)
        telegram_errors = sum(getattr(s, "errors", 0) for s in self.senders)
        out.append(f"• Telegram: {sent} sent, {failed} failed, {pending} waiting"
                   + (f"; {telegram_errors} retries since start" if telegram_errors else ""))
        return out

    def _snapshot(self, now: float) -> None:
        self._last = {
            w.key: {"polls": w.stats.polls, "requests": w.stats.requests, "error_kinds": dict(w.stats.error_kinds)}
            for w in self.watchers
        }
        self._last.update(
            {f"blocks:{site}": {"blocks": lim.blocks, "refusals": lim.refusals} for site, lim in self.limiters.items()}
        )
        self._last_at = now


def _log_change(source: str, listing_id: str, state: str, delivery, check, now: float) -> None:
    """One line per listing that went away or was reserved, with its seller: the logs then name
    every sold listing (``python -m price_bot.sold`` reads them)."""
    listing = json.loads(delivery["listing_json"])
    what = "no longer online (sold or removed)" if state == GONE else "reserved"
    if check is not None and check["published_at"]:
        what += f" {max(0.0, now - check['published_at']) / 3600:.0f} h after publication"
    if check is not None and check["send_views"] is not None:
        what += f"; {check['send_views']} views, {check['send_saves'] or 0} saves when sent"
    log.info("nightly %s %s: %s: %s %s; seller %s %s", source, listing_id, what, (listing.get("title") or "")[:60],
             listing.get("url") or "", listing.get("seller_name") or "?", listing.get("seller_id") or "?")


def note_start(store: Store, at: float) -> None:
    """Remember when the bot started (the report counts restarts)."""
    starts = [float(x) for x in json.loads(store.kv_get("starts") or "[]") if float(x) > at - 7 * 86400]
    store.kv_set("starts", json.dumps(starts + [at]))


def send_report(telegram: Optional[Telegram], chat_id: Optional[str], text: str) -> None:
    """To the admin chat, in parts if it is long (Telegram: 4096 characters)."""
    log.info("%s", text)
    if not telegram or not chat_id:
        return
    part: list[str] = []
    for line in text.split("\n"):
        if sum(len(x) + 1 for x in part) + len(line) > 3900:
            telegram.send_text(chat_id, "\n".join(part))
            part = []
        part.append(line)
    if part:
        telegram.send_text(chat_id, "\n".join(part))


def main(argv: Optional[list[str]] = None) -> int:
    from price_bot.runner import SITE_HOSTS, build_subscriptions
    from price_bot.settings import Settings

    parser = argparse.ArgumentParser(description="Run the nightly check and report now.")
    parser.add_argument("--no-edit", action="store_true", help="do not edit the sent messages")
    parser.add_argument("--no-send", action="store_true", help="print the report, do not send it")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    store = Store(settings.data_dir / "price_bot.sqlite3")
    for host in SITE_HOSTS.values():  # gentle: the bot may be polling from the same address
        set_host_limit(host, CLI_RATE_PER_MIN, burst=2)
    telegram = None
    if settings.bot_token or settings.dry_run:
        telegram = Telegram(settings.bot_token, dry_run=settings.dry_run)
    subscriptions = {s.name: s for s, _cfg in build_subscriptions(settings, dry_run_ok=True)}
    nightly = Nightly(
        store, subscriptions, telegram, sample=settings.nightly_sample, rate_per_min=settings.nightly_rate
    )
    report = nightly.run(edit=not args.no_edit)
    print(report)
    if not args.no_send:
        send_report(telegram, settings.report_chat_id or settings.admin_chat_id, report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
