"""Self-check: did every listing that should have reached a chat actually reach it?

The audit crawls each search much deeper than the watcher does (and, for 2dehands, also per
price band because the API stops paging after ~480 results), then for every listing that
appeared while the bot was running and matches a subscription's filters it checks the
delivery outbox.

"Appeared while the bot was running":
* 2dehands (monotonic ids): id above the baseline floor and not newer than the newest listing
  the bot has seen (anything newer is still in flight).
* AutoScout24 (UUIDs, newest first): listings between the first and the last listing the bot
  processed as new, in the site's own order.

Run on demand:  ``python -m price_bot.audit``  (uses the same environment/config as the bot).
The bot also runs it every ``AUDIT_INTERVAL_MIN`` and reports to ``ADMIN_CHAT_ID``.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

from price_bot.http import HttpClient
from price_bot.models import Listing, Subscription
from price_bot.sources import SOURCES
from price_bot.sources.base import Source
from price_bot.store import BASELINE, BELOW_FLOOR, FAILED, PENDING, SENT, Store

log = logging.getLogger(__name__)

STUCK_AFTER_S = 15 * 60


@dataclass
class Problem:
    kind: str  # "never_seen" | "not_queued" | "pending" | "failed"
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


def crawl(source: Source, queries: list[dict], max_pages: int, stop_when_old=None) -> list[list[Listing]]:
    """Crawl each query newest-first; returns the listings of each query in site order."""
    results = []
    for query in queries:
        ordered: list[Listing] = []
        ids: set[str] = set()
        for page_no in range(max_pages):
            page = source.fetch_page(query, page_no, audit=True)
            for listing in page.listings:
                if listing.id not in ids:
                    ids.add(listing.id)
                    ordered.append(listing)
            if not page.has_more or (stop_when_old and stop_when_old(page.listings)):
                break
        results.append(ordered)
    return results


def audit_search(store: Store, search: WatchedSearch, source: Source, now: Optional[float] = None) -> list[AuditResult]:
    now = time.time() if now is None else now
    results = [AuditResult(s.name) for s in search.subscriptions]
    state = store.get_search(search.key)
    if state is None or state.baselined_at is None:
        for r in results:
            r.error = "search has not started yet"
        return results

    seen = store.seen_rows(search.key)
    floor = state.floor_id

    if source.monotonic_ids:
        newest_seen = max((r["sort_key"] for r in seen.values() if r["sort_key"] is not None), default=None)

        def too_old(page_listings: list[Listing]) -> bool:
            organic = [item for item in page_listings if not item.promoted and item.sort_key is not None]
            return bool(organic) and floor is not None and all(item.sort_key <= floor for item in organic)

        crawled = crawl(
            source,
            source.audit_queries(search.query, [s.filters for s in search.subscriptions]),
            source.audit_pages,
            too_old,
        )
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
        (ordered,) = crawl(source, source.audit_queries(search.query, [])[:1], source.audit_pages)

        def outcome(item: Listing) -> Optional[str]:
            return seen[item.id]["outcome"] if item.id in seen else None

        processed = [i for i, item in enumerate(ordered) if outcome(item) not in (None, BASELINE, BELOW_FLOOR)]
        first_seen = next((i for i, item in enumerate(ordered) if item.id in seen), None)
        candidates = []
        if processed and first_seen is not None:
            # Everything from the newest listing the bot knows down to the first listing that was
            # already online when it started (newer ones are still in flight, older ones predate it).
            end = next(
                (i for i in range(processed[-1] + 1, len(ordered)) if outcome(ordered[i]) == BASELINE),
                processed[-1] + 1,
            )
            candidates = ordered[first_seen:end]
        listings = {item.id: item for item in ordered}
        window = f"{len(candidates)} newest listings since start"

    for result, sub in zip(results, search.subscriptions):
        result.crawled = len(listings)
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


def run_audit(store: Store, searches: list[WatchedSearch], now: Optional[float] = None) -> list[AuditResult]:
    results: list[AuditResult] = []
    for search in searches:
        source = SOURCES[search.source](HttpClient(retries=3, min_interval=1.2))
        try:
            search_results = audit_search(store, search, source, now)
        except Exception as exc:
            log.warning("audit of %s failed: %s", search.key, exc)
            search_results = [AuditResult(s.name, error=f"{type(exc).__name__}: {exc}") for s in search.subscriptions]
        for r in search_results:
            if not r.error:
                store.record_audit(
                    time.time(), r.subscription, r.expected, r.delivered, [p.to_dict() for p in r.problems]
                )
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


def main(argv: Optional[list[str]] = None) -> int:
    from price_bot.runner import build_subscriptions
    from price_bot.settings import Settings

    parser = argparse.ArgumentParser(description="Check that every matching listing was delivered.")
    parser.add_argument("--db", help="path to the SQLite database (default: $DATA_DIR/price_bot.sqlite3)")
    parser.add_argument("--all-problems", action="store_true", help="list every problem, not just the first 10")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    store = Store(args.db or settings.data_dir / "price_bot.sqlite3")
    subscriptions = {s.name: s for s, _cfg in build_subscriptions(settings, dry_run_ok=True)}
    results = run_audit(store, watched_searches(store, subscriptions))
    print(format_report(results, max_problems=10**6 if args.all_problems else 10))
    counts = store.delivery_counts()
    if counts:
        print("\nDeliveries by status:")
        for (sub, status), n in sorted(counts.items()):
            print(f"  {sub:24} {status:8} {n}")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
