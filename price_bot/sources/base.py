from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

from price_bot.http import HttpClient
from price_bot.models import Filters, Listing

log = logging.getLogger(__name__)

# Returns the subset of the given listing ids the bot has already recorded for this search.
KnownIds = Callable[[Iterable[str]], set[str]]


class SourceError(Exception):
    """The site answered, but not with something we understand."""


@dataclass
class ListingCheck:
    """A listing's page, looked at again (the nightly check)."""

    state: str  # store.ACTIVE, store.RESERVED or store.GONE
    published_at: Optional[float] = None  # when it was published (2dehands) or created (AutoScout24)
    views: Optional[int] = None  # 2dehands: how often the listing was looked at ("bekeken")
    saves: Optional[int] = None  # 2dehands: how many saved it ("bewaard")


def iso_time(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass
class Page:
    listings: list[Listing]
    has_more: bool
    total: Optional[int] = None
    raw_count: int = 0
    skipped: list[str] = field(default_factory=list)  # ids we could not parse
    offset: int = 0  # absolute position of the first listing
    positions: list[int] = field(default_factory=list)  # absolute position of each listing (if known)


@dataclass
class Scan:
    """What one poll found."""

    listings: list[Listing] = field(default_factory=list)
    pages: int = 0
    swept: set[str] = field(default_factory=set)  # ids found late: by the background sweep or a deeper read
    stale: set[str] = field(default_factory=set)  # ids to record as already online instead of new (flood guard)

    def add(self, listings: Iterable[Listing]) -> None:
        have = {item.id for item in self.listings}
        for item in listings:
            if item.id not in have:
                have.add(item.id)
                self.listings.append(item)


class Source(ABC):
    """A marketplace search API.

    ``collect`` returns the listings a poll should look at. The default assumes one result list
    ordered newest first: it always scans ``min_pages`` pages, keeps going until a page contains
    organic listings it has already seen (or ``max_pages``), and on deep polls scans
    ``deep_pages`` pages to pick up listings that appeared out of order.
    """

    name: str = ""
    label: str = ""  # button text
    page_size: int = 30
    min_pages: int = 1
    max_pages: int = 10
    deep_pages: int = 3
    deep_every: int = 30  # every n-th poll is deep
    baseline_pages: int = 3
    audit_pages: int = 16
    # Listings regularly go online further down the list (AutoScout24: approved later than they
    # were created), so finding one there is not a sign that the watcher missed it.
    late_is_normal: bool = False
    # The watcher's current share of the site's request budget (requests per minute; it drops when
    # the site blocks), for sources that pace their slower reads by it.
    poll_budget: Optional[Callable[[], Optional[float]]] = None
    monotonic_ids: bool = False  # ids grow with publication time (enables the baseline floor)

    def __init__(self, http: HttpClient):
        self.http = http

    @classmethod
    def effective_query(cls, query: dict[str, Any], filters: Filters) -> dict[str, Any]:
        """The query actually sent to the site for a config (may add server-side filters)."""
        return dict(query)

    def audit_queries(self, query: dict[str, Any], wide: bool = False) -> list[dict[str, Any]]:
        """Queries the audit crawls completely. ``wide``: cover a longer period if the site can."""
        return [dict(query)]

    def check_listing(self, url: str) -> ListingCheck:
        """Whether a listing is still online (its own page; one request)."""
        raise NotImplementedError

    def collect_more(self, query: dict[str, Any], *, known: KnownIds) -> Optional[Scan]:
        """Slower reads that are due after ``collect`` (whatever ``collect`` found is queued first).
        Listings found only here are marked in ``swept`` (found late)."""
        return None

    @abstractmethod
    def fetch_page(self, query: dict[str, Any], page: int, *, audit: bool = False) -> Page:
        """Fetch page ``page`` (0-based) of the search."""

    def baseline(self, query: dict[str, Any]) -> Scan:
        """Everything currently listed, as far as a first start needs to know."""
        scan = Scan()
        for page_no in range(self.baseline_pages):
            page = self.fetch_page(query, page_no)
            scan.pages += 1
            scan.add(page.listings)
            if not page.has_more:
                break
        return scan

    def collect(self, query: dict[str, Any], *, deep: bool, known: KnownIds) -> Scan:
        """Fetch pages newest-first until a page holds organic listings we already know.

        Pages holding only promoted listings never stop the scan: the newest organic listings
        can sit behind several pages of them.
        """
        scan = Scan()
        wanted = max(self.min_pages, self.deep_pages if deep else 0)
        for page_no in range(self.max_pages):
            page = self.fetch_page(query, page_no)
            scan.pages += 1
            scan.add(page.listings)
            if not page.has_more:
                break
            if scan.pages < wanted:
                continue
            organic = [item.id for item in page.listings if not item.promoted]
            if organic and known(organic):
                break
        else:
            if not deep:
                log.warning(
                    "%s: scanned the maximum of %d pages without reaching known listings", self.name, scan.pages
                )
        return scan
