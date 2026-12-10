"""Self-check: did every listing that should have reached a chat actually reach it?

The audit crawls each search completely (independently of how the watcher finds listings), then
for every listing that appeared while the bot was running and matches a subscription's filters
it checks the delivery outbox.

"Appeared while the bot was running":
* 2dehands (monotonic ids): id above the baseline floor and not newer than the newest listing
  the bot has seen (anything newer is still in flight).
* AutoScout24 (UUIDs, newest first): every listing from the newest one the bot knows down to the
  end of the list. The bot records the whole list when it starts, so a listing it does not know
  went online later (wherever it sits: a lowered price can put it further down).

The bot runs it every ``AUDIT_INTERVAL_MIN`` over "today" and reports to ``ADMIN_CHAT_ID``.
Run it by hand with ``python -m price_bot.audit``: it then crawls "since yesterday" on 2dehands, so
a check in the morning also covers the evening before. ``--history 12`` instead prints the reports
the bot itself made in the last 12 hours, without any request to the sites.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from price_bot.http import FetchError, HttpClient, set_host_limit
from price_bot.models import Listing, Subscription
from price_bot.sources import SOURCES
from price_bot.sources.base import Page, Source, SourceError
from price_bot.store import BASELINE, BELOW_FLOOR, ERROR, FAILED, PENDING, SENT, Store
from price_bot.watcher import LATE_KEY

log = logging.getLogger(__name__)

STUCK_AFTER_S = 15 * 60
TWODEHANDS_HOST = "www.2dehands.be"
CLI_RATE_PER_MIN = 5  # next to the bot's own requests from the same address (2dehands blocks ~20/min)
AUDIT_FAILED = "audit_failed"
STOPPED = "stopped before the re-check"
# The audit shares the sites' rate limits with the watchers, so it crawls slowly (and only uses
# spare capacity where a per-host limit is set).
AUDIT_REQUEST_INTERVAL_S = 2.0
# A listing the watcher has not seen yet can still be on its way (AutoScout24: one that entered the
# list further down is found by the next full read, every few minutes). Before reporting it as
# missed, the bot checks again this much later.
RECHECK_S = 5 * 60
RETRY_PAGE_S = 10
RETRY_BLOCKED_S = 60


@dataclass
class Problem:
    kind: str  # "never_seen" | "pending" | "failed" | "error"
    listing_id: str
    title: str
    url: str
    price: Optional[int]
    detail: str = ""

    def to_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class AuditResult:
    subscription: str
    expected: int = 0
    delivered: int = 0
    in_progress: int = 0  # queued less than STUCK_AFTER_S ago
    late: int = 0  # delivered, but only found by the slow background sweep
    changed: int = 0  # did not match when detected, matches now (e.g. price lowered)
    crawled: int = 0
    window: str = ""
    problems: list[Problem] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None and not self.problems

    def summary(self) -> str:
        if self.error:
            return f"⚠️ {self.subscription}: audit failed: {self.error}"
        icon = "✅" if self.ok else "❌"
        text = f"{icon} {self.subscription}: {self.delivered}/{self.expected} delivered"
        extras = []
        if self.in_progress:
            extras.append(f"{self.in_progress} sending")
        if self.late:
            extras.append(f"{self.late} found late")
        if self.changed:
            extras.append(f"{self.changed} changed after detection")
        if self.problems:
            extras.append(f"{len(self.problems)} problem(s)")
        return text + (f" ({', '.join(extras)})" if extras else "")


@dataclass
class WatchedSearch:
    key: str
    source: str
    query: dict
    subscriptions: list[Subscription]


def crawl(source: Source, queries: list[dict], max_pages: int) -> list[list[Listing]]:
    """Crawl each query completely; returns the listings of each query in site order."""
    results = []
    for query in queries:
        ordered: list[Listing] = []
        ids: set[str] = set()
        for page_no in range(max_pages):
            page = _fetch_page(source, query, page_no)
            for listing in page.listings:
                if listing.id not in ids:
                    ids.add(listing.id)
                    ordered.append(listing)
            if not page.has_more:
                break
        else:
            log.warning("audit: %s has more than %d pages; the oldest results were not checked", source.name, max_pages)
        results.append(ordered)
    return results


def _fetch_page(source: Source, query: dict, page_no: int, attempts: int = 3) -> Page:
    """A page of the crawl. An answer the site got wrong (``SourceError``) is asked again a bit
    later; a block (HTTP 403, usually over within a minute) or a network error a minute later."""
    for attempt in range(1, attempts + 1):
        try:
            return source.fetch_page(query, page_no, audit=True)
        except (SourceError, FetchError) as exc:
            blocked = isinstance(exc, FetchError)
            if attempt == attempts or (blocked and exc.status not in (None, 403) and exc.status < 500):
                raise
            log.info("audit: %s page %d: %s; trying again", source.name, page_no, exc)
            time.sleep(RETRY_BLOCKED_S if blocked else RETRY_PAGE_S)
    raise AssertionError("unreachable")  # pragma: no cover


def audit_search(
    store: Store,
    search: WatchedSearch,
    source: Source,
    now: Optional[float] = None,
    wide: bool = False,
    recheck_s: float = 0,
    wait: Callable[[float], Any] = time.sleep,
    crawled: Optional[list[list[Listing]]] = None,
) -> list[AuditResult]:
    """``recheck_s``: if the watcher has not seen some listings yet, ``wait(recheck_s)`` and check
    those again before reporting them (``wait`` returning true cancels the re-check). ``crawled``:
    the result lists, if already crawled (the nightly check reads them once for both)."""
    checked_at = time.time() if now is None else now
    results = [AuditResult(s.name) for s in search.subscriptions]
    state = store.get_search(search.key)
    if state is None or state.baselined_at is None:
        for r in results:
            r.error = "search has not started yet"
        return results

    seen = store.seen_rows(search.key)
    floor = state.floor_id
    if crawled is None:
        crawled = crawl(source, source.audit_queries(search.query, wide=wide), source.audit_pages)

    if source.monotonic_ids:
        # The whole result list, whatever order the site puts it in: every listing published
        # after the bot started (id above the floor) and not newer than the newest one the bot
        # has seen (newer ones are still in flight).
        newest_seen = max((r["sort_key"] for r in seen.values() if r["sort_key"] is not None), default=None)
        listings: dict[str, Listing] = {}
        for ordered in crawled:
            for item in ordered:
                listings.setdefault(item.id, item)
        candidates = [
            item
            for item in listings.values()
            if item.sort_key is not None
            and (floor is None or item.sort_key > floor)
            and (newest_seen is None or item.sort_key <= newest_seen)
        ]
        keys = [item.sort_key for item in candidates]
        window = f"ids {min(keys)}–{max(keys)}" if keys else "no listings since start"
    else:
        (ordered,) = crawled[:1]

        # Everything from the newest listing the bot knows down (newer ones are still in flight).
        first_seen = next((i for i, item in enumerate(ordered) if item.id in seen), None)
        candidates = ordered[first_seen:] if first_seen is not None else []
        listings = {item.id: item for item in ordered}
        window = f"{len(candidates)} listings from the newest one the bot knows"

    results = _check(store, search, candidates, len(listings), window, checked_at)
    unseen = sum(1 for r in results for p in r.problems if p.kind == "never_seen")
    if unseen and recheck_s > 0:
        log.info(
            "audit: %s: %d listing(s) not seen yet; checking again in %.0f min",
            search.key,
            unseen,
            recheck_s / 60,
        )
        if wait(recheck_s):  # the bot is stopping: the result is not final, report nothing
            for r in results:
                r.error = STOPPED
            return results
        checked_at = time.time() if now is None else now + recheck_s
        results = _check(store, search, candidates, len(listings), window, checked_at)
    return results


def _check(
    store: Store, search: WatchedSearch, candidates: list[Listing], crawled: int, window: str, now: float
) -> list[AuditResult]:
    """Compare the listings that should have been delivered with the outbox."""
    seen = store.seen_rows(search.key)
    results = [AuditResult(s.name) for s in search.subscriptions]
    for result, sub in zip(results, search.subscriptions):
        result.crawled = crawled
        result.window = window
        deliveries = store.deliveries_for(sub.name)
        for listing in candidates:
            row = seen.get(listing.id)
            if row is not None and row["outcome"] in (BASELINE, BELOW_FLOOR):
                continue  # was online before the bot started
            delivery = deliveries.get(listing.id)
            matches_now = sub.filters.check(listing) is None
            if delivery is None and not matches_now:
                continue
            if delivery is not None and delivery["status"] == SENT:
                result.expected += 1
                result.delivered += 1
                if row is not None and LATE_KEY in json.loads(row["detail"] or "{}"):
                    result.late += 1
                continue
            problem = Problem("", listing.id, listing.title, listing.url, listing.price_eur)
            if delivery is not None and delivery["status"] == PENDING:
                result.expected += 1
                if now - delivery["created_at"] < STUCK_AFTER_S:
                    result.in_progress += 1
                    continue
                problem.kind, problem.detail = (
                    "pending",
                    f"queued {int((now - delivery['created_at']) / 60)} min ago; {delivery['last_error'] or ''}",
                )
            elif delivery is not None and delivery["status"] == FAILED:
                result.expected += 1
                problem.kind, problem.detail = "failed", delivery["last_error"] or ""
            elif row is None:
                result.expected += 1
                problem.kind, problem.detail = "never_seen", "the watcher never saw this listing"
            elif row["outcome"] == ERROR:
                result.expected += 1
                problem.kind, problem.detail = "error", json.loads(row["detail"] or "{}").get("error", "")
            else:
                # Seen, but did not match this subscription at the time (e.g. the price was lowered later).
                result.changed += 1
                continue
            result.problems.append(problem)
    return results


def watched_searches(store: Store, subscriptions: dict[str, Subscription]) -> list[WatchedSearch]:
    """Searches in the database whose subscriptions are part of the current config."""
    out = []
    for key, source, query, subs in store.searches():
        active = [subscriptions[s["name"]] for s in subs if s["name"] in subscriptions]
        if active:
            out.append(WatchedSearch(key, source, query, active))
    return out


def run_audit(
    store: Store,
    searches: list[WatchedSearch],
    now: Optional[float] = None,
    wide: bool = False,
    recheck_s: float = 0,
    wait: Callable[[float], Any] = time.sleep,
) -> list[AuditResult]:
    results: list[AuditResult] = []
    for search in searches:
        http = HttpClient(retries=3, min_interval=AUDIT_REQUEST_INTERVAL_S, background=True)
        source = SOURCES[search.source](http)
        try:
            search_results = audit_search(store, search, source, now, wide=wide, recheck_s=recheck_s, wait=wait)
        except Exception as exc:
            log.warning("audit of %s failed: %s", search.key, exc)
            search_results = [AuditResult(s.name, error=f"{type(exc).__name__}: {exc}") for s in search.subscriptions]
        for r in search_results:
            if r.error == STOPPED:
                continue
            problems = [{"kind": AUDIT_FAILED, "detail": r.error}] if r.error else [p.to_dict() for p in r.problems]
            store.record_audit(time.time(), r.subscription, r.expected, r.delivered, problems)
        results.extend(search_results)
    return results


def format_report(results: list[AuditResult], max_problems: int = 10) -> str:
    lines = ["🔎 Audit"]
    for r in results:
        lines.append(r.summary())
        for p in r.problems[:max_problems]:
            lines.append(f"   • {p.kind}: €{p.price} {p.title[:50]} {p.url} {p.detail}".rstrip())
        if len(r.problems) > max_problems:
            lines.append(f"   … and {len(r.problems) - max_problems} more")
    return "\n".join(lines)


def print_history(store: Store, hours: float) -> int:
    """The reports the bot made itself (no requests to the sites), and which of the listings they
    reported are still not delivered now."""
    rows = store.audits_since(time.time() - hours * 3600)
    if not rows:
        print(f"No audit in the last {hours:g} hours. Is this the bot's DATA_DIR, and AUDIT_INTERVAL_MIN > 0?")
        return 1
    reported: dict[tuple[str, str], dict] = {}
    failures = 0
    for row in rows:
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row["ran_at"]))
        problems = json.loads(row["problems_json"] or "[]")
        failed = [p for p in problems if p.get("kind") == AUDIT_FAILED]
        if failed:
            failures += 1
            print(f"{when}  ⚠️ {row['subscription']}: audit failed: {failed[0].get('detail', '')}")
            continue
        icon = "✅" if not problems else "❌"
        extra = f", {len(problems)} not delivered" if problems else ""
        print(f"{when}  {icon} {row['subscription']}: {row['delivered']}/{row['expected']} delivered{extra}")
        for p in problems:
            reported[(row["subscription"], p["listing_id"])] = p
    still = []
    for (sub, listing_id), p in reported.items():
        delivery = store.deliveries_for(sub).get(listing_id)
        if delivery is None or delivery["status"] != SENT:
            still.append(f"  {sub}: {p.get('kind')}: €{p.get('price')} {(p.get('title') or '')[:50]} {p.get('url')}")
    print(
        f"\n{len(rows) - failures} report(s), {failures} failed audit(s); "
        f"{len(reported)} listing(s) reported as not delivered, {len(still)} of them still not delivered now"
    )
    print("\n".join(still))
    return 0 if not still else 1


def main(argv: Optional[list[str]] = None) -> int:
    from price_bot.runner import build_subscriptions
    from price_bot.settings import Settings

    parser = argparse.ArgumentParser(description="Check that every matching listing was delivered.")
    parser.add_argument("--db", help="path to the SQLite database (default: $DATA_DIR/price_bot.sqlite3)")
    parser.add_argument("--all-problems", action="store_true", help="list every problem, not just the first 10")
    parser.add_argument(
        "--today-only", action="store_true", help="2dehands: crawl only 'today' (faster), not 'since yesterday'"
    )
    parser.add_argument(
        "--recheck-min",
        type=float,
        default=RECHECK_S / 60,
        help="if the bot has not seen some listings yet, check them again after this many minutes (0: don't)",
    )
    parser.add_argument(
        "--history",
        type=float,
        metavar="HOURS",
        help="print the reports the bot made itself in the last HOURS hours (no requests to the sites)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    store = Store(args.db or settings.data_dir / "price_bot.sqlite3")
    if args.history is not None:
        return print_history(store, args.history)
    # Gentle: the bot may be polling from the same address.
    set_host_limit(TWODEHANDS_HOST, CLI_RATE_PER_MIN, burst=2)
    subscriptions = {s.name: s for s, _cfg in build_subscriptions(settings, dry_run_ok=True)}
    results = run_audit(
        store, watched_searches(store, subscriptions), wide=not args.today_only, recheck_s=args.recheck_min * 60
    )
    print(format_report(results, max_problems=10**6 if args.all_problems else 10))
    counts = store.delivery_counts()
    if counts:
        print("\nDeliveries by status:")
        for (sub, status), n in sorted(counts.items()):
            print(f"  {sub:24} {status:8} {n}")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
