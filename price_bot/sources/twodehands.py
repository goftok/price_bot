"""2dehands.be search API (``/lrp/api/search``).

Facts this adapter relies on (checked against the live API, December 2026):

* ``limit`` is capped at 30 and ``offset`` is rounded down to a multiple of ``limit``, so a request
  returns positions ``[k * limit, (k + 1) * limit)``
* the result list is **not one sorted list**: with ``sortBy=SORT_INDEX&sortOrder=DECREASING`` it is
  several newest-first *runs* one after the other. A run is a fixed part of the listings (the same
  listings head it before and after the daily reset; which attribute decides it is not visible in
  the API), usually led by a block of paid "DAGTOPPER" listings (``priorityProduct != NONE``).
  Observed late in the day: a sparse run on top (~10% of the listings) and the main run starting
  around position 240 (~90%). Every run gets new listings at its own head, so reading only the
  first pages misses most new listings.
* item ids (``m2473215635``) grow with publication time (~14,000 an hour site-wide by day);
  within a run, neighbours out of order differ by a few hundred at most
* ``offeredSince:Vandaag`` ("today") is reset at 00:00 UTC to the listings since midnight Brussels
  time, so a listing stays in "today" for at least an hour; the list then grows to ~1500 listings
* CloudFront answers HTTP 403 ("Request blocked") above roughly 100 requests per 5 minutes from
  one address
* server-side price ranges drop "Bieden" ads (no price), so price filtering stays client-side
* now and then (several times an hour in the busy morning) an answer is missing whole runs: the
  listings stop early (at the end of the small run on top, or none at all) while
  ``totalResultCount`` is as before, or it says "0 results". A moment later the full list is back.
  Such answers are asked again; if they persist, the poll fails and the next poll reads again.
  Only when several polls in a row get them (about a minute) are they believed: that is the daily
  reset. A real last page ends exactly at ``totalResultCount``

How we find every new listing (``TwoDehands.collect``):

1. *Survey*: read the first pages and note where each run starts (an organic listing much newer
   than the two organic listings before it) and its newest listings (*anchors*). Done at
   start-up, after the daily reset and whenever a run cannot be found again.
2. Every poll, for each run: read a window where its newest listing should be (where it was,
   moved down by the new listings found in the runs above), find it, and walk up from it: the
   listings in order above it that we did not know yet are the run's new listings. About one
   request per run.
3. *Sweep*: every few polls read one more page, cycling through the whole list. That finds runs
   that appear later and anything the windows missed (reported as "late"). Every few polls the
   promoted blocks are read too.
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlencode

from price_bot import heuristics
from price_bot.http import FetchError
from price_bot.models import Listing
from price_bot.sources.base import KnownIds, ListingCheck, Page, Scan, Source, SourceError, iso_time
from price_bot.store import ACTIVE, GONE, RESERVED
from price_bot.textutil import slugify, to_int

log = logging.getLogger(__name__)

BASE_URL = "https://www.2dehands.be"
SEARCH_URL = BASE_URL + "/lrp/api/search"
PAGE_SIZE = 30
TODAY, SINCE_YESTERDAY = "offeredSince:Vandaag", "offeredSince:Gisteren"

# Run detection: an organic listing whose id is more than JUMP_IDS (~5 minutes of listings on
# the whole site) above the JUMP_WINDOW organic listings right before it starts a new run. Within
# a run, out-of-order neighbours differ by a few hundred at most.
JUMP_IDS = 1_000
JUMP_WINDOW = 2
ANCHORS = 5  # newest listings remembered per run, to find it again
LOOKAHEAD = 5  # older listings in a row that may sit among a run's newest (went online late)
BOUNDARY_RECHECK = 10  # polls before the end of the run above is looked at again (runs without a block)
# A run that brings few of the new listings (live: the small run on top got 1 of 20, the main run 19)
# is read every QUIET_EVERY polls only: polls cost fewer requests, so the busy run is read more often.
QUIET_SHARE = 0.2  # less than this share of the new listings counted lately ...
QUIET_EVERY = 3  # ... and the run is read every 3rd poll
QUIET_MIN = 10.0  # not before this many new listings were counted (all runs every poll until then)
ACTIVITY_DECAY = 0.99  # per poll: new listings counted over roughly the last 100 polls
HEAD_LEAD = 3  # positions read in front of where a run is expected (deleted listings move it up)
WINDOW_NEED = 16  # positions read around a run head per poll
WINDOW_STEP = 20  # positions per extra request
AFTER_ANCHOR = 8  # positions read past the newest known listing of a run
MIN_LIMIT = 10  # smallest page size we ask for when aligning a request on a run head
SURVEY_PAGES = 15  # the main run starts around page 8 at the end of the day
MAX_RUNS = 6
TRACE_POLLS = 20  # polls remembered, logged when the sweep finds something the runs did not show
# An answer whose listings stop more than this many positions before the end of the list, or with
# this many fewer results than the last one (and over 10% fewer), is asked again: in a few seconds
# the list loses a handful of deleted listings, not more.
SHRINK_SLACK = 5
# A page with this many listings fewer than asked, while the result count says the list goes on, is
# normal: 2dehands counts a listing it does not show (seen all day long on the same spot, e.g. 29 of
# 30 at offset 0). It is used as it is: not asked again, and the list does not end there.
SHORT_OK = 2
RECHECKS = 2
# Still missing listings after the re-asks: the poll fails, and only when this many polls in a row
# (about a minute with the back-off) get such answers are they believed (the daily reset).
BELIEVE_AFTER_POLLS = 3

TRANSMISSIONS = {"automaat": "automatic", "semi-automaat": "automatic", "handgeschakeld": "manual"}


def build_url(query: dict[str, Any], offset: int, limit: int = PAGE_SIZE) -> str:
    params: list[tuple[str, Any]] = []
    for key, value in query.items():
        if isinstance(value, (list, tuple)):
            params.extend((f"{key}[]", v) for v in value)
        elif value is not None:
            params.append((key, value))
    params += [("limit", limit), ("offset", offset)]
    return f"{SEARCH_URL}?{urlencode(params)}"


def widen_date_filter(query: dict[str, Any]) -> dict[str, Any]:
    keys = query.get("attributesByKey")
    if not keys or TODAY not in keys:
        return query
    widened = dict(query)
    widened["attributesByKey"] = [SINCE_YESTERDAY if k == TODAY else k for k in keys]
    return widened


def _transmission(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return TRANSMISSIONS.get(value.strip().lower())


def _image(raw: dict) -> Optional[str]:
    for picture in raw.get("pictures") or []:
        for key in ("extraExtraLargeUrl", "extraLargeUrl", "largeUrl", "mediumUrl"):
            url = picture.get(key)
            if url:
                return "https:" + url if url.startswith("//") else url
    for url in raw.get("imageUrls") or []:
        if url:
            return "https:" + url if url.startswith("//") else url
    return None


def parse_listing(raw: dict, categories: Optional[dict[int, dict]] = None) -> Listing:
    item_id = raw["itemId"]
    numeric = item_id[1:] if item_id[:1].isalpha() else item_id
    attrs = {a.get("key"): a.get("value") for a in raw.get("attributes") or [] if isinstance(a, dict)}
    vip_url = raw.get("vipUrl") or ""
    title = (raw.get("title") or "").strip()
    description = (raw.get("categorySpecificDescription") or raw.get("description") or "").strip()
    text = f"{title}. {description}"

    category = (categories or {}).get(raw.get("categoryId")) or {}
    url_parts = vip_url.split("/")
    make_slug = category.get("key") or (url_parts[3] if len(url_parts) > 3 else None)
    make = category.get("name") or (make_slug.replace("-", " ").title() if make_slug else None)

    price_info = raw.get("priceInfo") or {}
    price_cents = to_int(price_info.get("priceCents"))

    listing = Listing(
        source="2dehands",
        id=item_id,
        url=BASE_URL + vip_url if vip_url.startswith("/") else (vip_url or f"{BASE_URL}/{item_id}"),
        title=title or item_id,
        price_eur=price_cents // 100 if price_cents is not None else None,
        price_type=price_info.get("priceType"),
        make=make,
        make_slug=slugify(make_slug) or None,
        model=attrs.get("model"),
        description=description or None,
        promoted=(raw.get("priorityProduct") or "NONE") != "NONE",
        reserved=bool(raw.get("reserved")),
        sort_key=int(numeric) if numeric.isdigit() else None,
    )

    year = to_int(attrs.get("constructionYear"))
    if year is None:
        guess = heuristics.extract_year_from_ad(text)
        year, listing.year_guessed = (int(guess), True) if guess else (None, False)
    listing.year = year

    mileage = to_int(attrs.get("mileage"))
    if mileage is None:
        guess = heuristics.extract_mileage_from_ad(text)
        mileage, listing.mileage_guessed = (int(guess), True) if guess else (None, False)
    listing.mileage_km = mileage

    listing.fuel = attrs.get("fuel")
    if not listing.fuel:
        guess = heuristics.extract_fuel_type_from_ad(text)
        if guess != "N/A":
            listing.fuel, listing.fuel_guessed = guess, True

    listing.transmission = _transmission(attrs.get("transmission"))
    if not listing.transmission:
        guess = heuristics.extract_gearbox_from_ad(text)
        if guess != "N/A":
            listing.transmission, listing.transmission_guessed = guess, True

    location = raw.get("location") or {}
    listing.city = location.get("cityName")
    listing.country = location.get("countryName")
    lat, lon = location.get("latitude"), location.get("longitude")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
        listing.lat, listing.lon = float(lat), float(lon)

    listing.image_url = _image(raw)
    seller = raw.get("sellerInformation") or {}
    listing.seller_id = str(seller["sellerId"]) if seller.get("sellerId") else None
    listing.seller_name = seller.get("sellerName")
    return listing


def window_for(start: int, need: int = WINDOW_NEED) -> tuple[int, int]:
    """``(offset, limit)`` of one request that covers positions ``start .. start + need - 1`` with as
    few positions in front of ``start`` as possible (offsets are rounded down to a multiple of limit)."""
    best: Optional[tuple[int, int, int]] = None
    for limit in range(PAGE_SIZE, max(need, MIN_LIMIT) - 1, -1):
        offset = start - start % limit
        lead = start - offset
        if limit - lead >= need and (best is None or lead < best[2]):
            best = (offset, limit, lead)
    if best is None:  # pragma: no cover - need > PAGE_SIZE
        return start - start % PAGE_SIZE, PAGE_SIZE
    return best[0], best[1]


@dataclass
class RunHead:
    """Where one run starts, and how to recognise it again."""

    position: int  # absolute position of the run's newest organic listing
    promoted_before: int = 0  # promoted listings right in front of it
    anchors: list[tuple[str, int]] = field(default_factory=list)  # (id, position) of its newest organic listings
    misses: int = 0  # sweeps over this position that did not see a run start
    # The last listing of the run above and the first organic one above it, once checked: no need to
    # look further again while nothing new comes in between.
    boundary: Optional[tuple[str, Optional[str], int]] = None  # (listing, first above it, poll checked)
    last: str = ""  # how the last poll found it, for the trace
    activity: float = 0.0  # new listings lately (decaying), to read quiet runs less often
    read_at_poll: int = 0  # the poll that last read it
    quiet: bool = False  # read every QUIET_EVERY polls


def _organic(item: Listing) -> bool:
    return not item.promoted and item.sort_key is not None


def _anchors(entries: list[tuple[int, Listing]], start: int, newest: Optional[int] = None) -> list[tuple[str, int]]:
    """The newest organic listings of the run starting at ``start`` (up to the next run start).
    ``newest``: the run's newest id (older listings that went online late can sit on top)."""
    anchors: list[tuple[str, int]] = []
    previous: Optional[int] = None
    for position, item in entries:
        if position < start or not _organic(item):
            continue
        assert item.sort_key is not None
        if previous is not None and item.sort_key > max(previous, newest or 0) + JUMP_IDS:
            break  # the next run
        anchors.append((item.id, position))
        previous = item.sort_key
        if len(anchors) >= ANCHORS:
            break
    return anchors


def find_heads(entries: list[tuple[int, Listing]], context: Optional[list[int]] = None) -> list[RunHead]:
    """Run starts in position-ordered entries: organic listings much newer than the organic
    listings right before them. ``context``: sort keys of the organic listings just before the
    first entry (``None``: the entries start at the top of the list)."""
    recent = list(context or [])
    heads: list[RunHead] = []
    promoted_streak = 0
    for position, item in entries:
        if not _organic(item):
            promoted_streak += 1
            continue
        assert item.sort_key is not None
        first = context is None and not recent
        if first or (recent and item.sort_key > max(recent[-JUMP_WINDOW:]) + JUMP_IDS):
            heads.append(RunHead(position, promoted_streak))
        recent.append(item.sort_key)
        promoted_streak = 0
    for head in heads:
        head.anchors = _anchors(entries, head.position)
    return heads


@dataclass
class _Poll:
    """Everything one poll has read so far, by absolute position."""

    query: dict[str, Any]
    scan: Scan = field(default_factory=Scan)
    known: Optional[KnownIds] = None
    read: set[int] = field(default_factory=set)  # positions fetched (including unparseable listings)
    entries: dict[int, Listing] = field(default_factory=dict)
    where: dict[str, list[int]] = field(default_factory=dict)
    requests: int = 0
    reads: list[tuple[int, int, int]] = field(default_factory=list)  # (offset, limit, listings) per request
    quiet: list[tuple[int, int]] = field(default_factory=list)  # [lo, hi) of the runs left out of this poll
    _known: dict[str, bool] = field(default_factory=dict)

    def add(self, page: Page) -> None:
        self.read.update(range(page.offset, page.offset + page.raw_count))
        for position, item in zip(page.positions, page.listings):
            self.entries[position] = item
            self.where.setdefault(item.id, []).append(position)

    def position_of(self, listing_id: str, lower: int) -> Optional[int]:
        positions = [p for p in self.where.get(listing_id, []) if p >= lower and self.entries[p].id == listing_id]
        return min(positions) if positions else None

    def is_known(self, item: Listing) -> bool:
        """Whether an earlier poll already recorded this listing."""
        if item.id not in self._known:
            ids = list({it.id for it in self.entries.values() if it.id not in self._known} | {item.id})
            found = self.known(ids) if self.known else set()
            self._known.update({i: i in found for i in ids})
        return self._known[item.id]


@dataclass
class _State:
    heads: list[RunHead] = field(default_factory=list)
    surveyed: bool = False
    total: Optional[int] = None
    polls: int = 0
    sweep_page: int = 0
    sweep_context: Optional[list[int]] = None
    rolled_over: bool = False
    floor: Optional[int] = None  # newest id of the first survey: older listings were online before
    last_poll: Optional["_Poll"] = None  # what this poll read, for the sweep that follows it
    trace: deque = field(default_factory=lambda: deque(maxlen=TRACE_POLLS))  # what the last polls did


class TrackingLost(Exception):
    """A run could not be found again; the list is surveyed again."""


class TwoDehands(Source):
    name = "2dehands"
    label = "2dehands"
    page_size = PAGE_SIZE
    max_pages = 6  # extra requests per run to find it again when it moved further than expected
    deep_pages = 3  # pages read past the newest known listing of each run on deep polls
    baseline_pages = SURVEY_PAGES
    audit_pages = 120  # the whole "since yesterday" list fits
    monotonic_ids = True
    # Polls come every ~6-7 s, so these stay as frequent in time as they were at 12 s.
    sweep_every = 5  # polls between two sweep pages
    promoted_every = 15  # polls between two reads of the promoted blocks in front of each run
    deep_every = 60  # polls between two reads past each run's newest known listings
    recheck_pause = 1.0  # seconds before asking again after an answer that is missing listings

    def __init__(self, http):
        super().__init__(http)
        self.categories: dict[int, dict] = {}
        self._states: dict[str, _State] = {}
        self._pool = ThreadPoolExecutor(max_workers=MAX_RUNS, thread_name_prefix="2dehands")
        self._totals: dict[str, int] = {}  # result count of the last answer, per query
        self._doubted: dict[str, int] = {}  # polls in a row that ended on an answer missing listings
        self._doubtful: set[str] = set()  # queries that got such an answer in the current poll

    def audit_queries(self, query: dict[str, Any], wide: bool = False) -> list[dict[str, Any]]:
        return [widen_date_filter(query) if wide else dict(query)]

    def check_listing(self, url: str) -> ListingCheck:
        """A removed listing (sold, deleted or expired: 2dehands does not tell which) answers 410 with
        "Dit zoekertje is helaas verlopen". An online one has its publication time ("since") and
        whether the seller marked it reserved ("isReserved") in the page."""
        response = self.http.get(url, ok_statuses=(200, 404, 410))
        if response.status_code != 200:
            return ListingCheck(GONE)
        since = re.search(r'"since"\s*:\s*"([^"]+)"', response.text)
        reserved = re.search(r'"isReserved"\s*:\s*true', response.text)
        # Next to "since": "stats":{"favoritedCount":0,"viewCount":48,"since":"…"} (the search has neither)
        views = re.search(r'"viewCount"\s*:\s*(\d+)', response.text)
        saves = re.search(r'"favoritedCount"\s*:\s*(\d+)', response.text)
        return ListingCheck(
            RESERVED if reserved else ACTIVE,
            iso_time(since.group(1) if since else None),
            views=int(views.group(1)) if views else None,
            saves=int(saves.group(1)) if saves else None,
        )

    # ------------------------------------------------------------------ requests

    def fetch_page(self, query: dict[str, Any], page: int, *, audit: bool = False) -> Page:
        return self._fetch(query, page * PAGE_SIZE, PAGE_SIZE)

    def _fetch(self, query: dict[str, Any], offset: int, limit: int) -> Page:
        key = self._key(query)
        expected = self._totals.get(key)
        page = self._fetch_once(query, offset, limit)
        settled = self._doubted.get(key, 0) >= BELIEVE_AFTER_POLLS  # the same for a while: not a blip
        for attempt in range(1, 0 if settled else RECHECKS + 1):
            if not self._partial(page, offset, limit, expected):
                break
            # Now and then 2dehands leaves out whole runs, and a moment later everything is back.
            # Ask again before believing that the list got shorter.
            log.info(
                "2dehands: answer at offset %d has %d listing(s) of %s result(s) (expected about %s); asking again",
                offset,
                page.raw_count,
                page.total,
                expected,
            )
            if self.recheck_pause > 0:
                time.sleep(self.recheck_pause * attempt)  # such answers can come two in a row
            again = self._fetch_once(query, offset, limit)
            if (again.total or 0) >= (page.total or 0):
                page = again
        if self._partial(page, offset, limit, expected):
            self._doubtful.add(key)
            polls = self._doubted.get(key, 0) + 1
            if polls < BELIEVE_AFTER_POLLS:
                # Don't believe it yet: the list would seem to end here (or to have been reset), and
                # the runs below would be lost. The poll fails and the next one reads again.
                self._doubted[key] = polls
                raise SourceError(
                    f"2dehands keeps answering with listings missing (offset {offset}: {page.raw_count} listing(s), "
                    f"{page.total} results, expected about {expected}); reading again on the next poll"
                )
            log.info("2dehands: the same answer for %d polls (e.g. the daily reset of 'today'); believing it", polls)
        if page.total is not None:
            self._totals[key] = page.total
        return page

    @classmethod
    def _partial(cls, page: Page, offset: int, limit: int, expected: Optional[int]) -> bool:
        """Whether an answer looks like it is missing listings."""
        if page.raw_count == 0 and not page.total:
            return True  # "0 results"
        if expected is not None and page.total is not None:
            if page.total < expected - max(SHRINK_SLACK, expected // 10):
                return True  # far fewer results than a moment ago
        return cls._stops_early(page, offset, limit, page.total if page.total is not None else expected)

    @staticmethod
    def _stops_early(page: Page, offset: int, limit: int, total: Optional[int]) -> bool:
        """The listings stop although the list goes on (a real last page ends at the result count;
        one or two missing is a listing counted but not shown)."""
        return (
            total is not None
            and page.raw_count < limit - SHORT_OK
            and offset + page.raw_count < total - SHRINK_SLACK
        )

    def _fetch_once(self, query: dict[str, Any], offset: int, limit: int) -> Page:
        url = build_url(query, offset=offset, limit=limit)
        try:
            data = self.http.get_json(url)
        except FetchError as exc:
            if exc.status == 403:
                # Blocked. Start over with new cookies and connections in case the block is tied to them.
                self.http.reset_session()
            raise
        if not isinstance(data, dict) or not isinstance(data.get("listings"), list):
            keys = list(data)[:10] if isinstance(data, dict) else type(data).__name__
            raise SourceError(f"2dehands: unexpected response shape ({keys})")
        if data.get("hasErrors"):
            log.warning("2dehands reports hasErrors=true for %s", url)
        return self._to_page(data, offset, limit)

    def _to_page(self, data: dict, offset: int, limit: int) -> Page:
        for option in data.get("searchCategoryOptions") or []:
            if isinstance(option, dict) and option.get("id") is not None:
                self.categories[option["id"]] = option

        listings, positions, skipped = [], [], []
        for index, raw in enumerate(data["listings"]):
            try:
                listing = parse_listing(raw, self.categories)
                listing.position = offset + index
                listings.append(listing)
                positions.append(offset + index)
            except Exception as exc:  # one odd listing must not hide the others
                skipped.append(str(raw.get("itemId")) if isinstance(raw, dict) else "?")
                log.warning("2dehands: could not parse listing %s: %r", skipped[-1], exc)

        total = to_int(data.get("totalResultCount"))
        max_page = to_int(data.get("maxAllowedPageNumber"))
        if total is not None:
            # The result count decides: a page a few short (listings counted but not shown) is not the end.
            has_more = bool(data["listings"]) and offset + limit < total
        else:
            has_more = len(data["listings"]) >= max(1, limit - SHORT_OK)
        if max_page is not None and limit == PAGE_SIZE:
            has_more = has_more and offset // limit + 1 < max_page
        return Page(
            listings=listings,
            has_more=has_more,
            total=total,
            raw_count=len(data["listings"]),
            skipped=skipped,
            offset=offset,
            positions=positions,
        )

    def _get(self, poll: _Poll, state: _State, offset: int, limit: int) -> Page:
        return self._apply(poll, state, self._fetch(poll.query, offset, limit), offset, limit)

    def _apply(self, poll: _Poll, state: _State, page: Page, offset: int, limit: int) -> Page:
        poll.reads.append((offset, limit, page.raw_count))
        poll.requests += 1
        poll.scan.pages += 1
        poll.scan.add(page.listings)
        poll.add(page)
        if page.total is not None:
            if state.total and state.total >= 100 and page.total < state.total * 0.5:
                state.rolled_over = True
            state.total = page.total
        goes_on = page.total is not None and offset + page.raw_count < page.total - SHRINK_SLACK
        if page.raw_count < limit and not goes_on:  # the list ends here
            end = offset + page.raw_count
            state.total = end if state.total is None else min(state.total, end)
        elif page.raw_count < limit:
            poll.read.update(range(offset, offset + limit))  # what is there was read (one not shown)
        return page

    def _cover(self, poll: _Poll, state: _State, start: int, end: int) -> None:
        """Make sure positions ``start .. end - 1`` (as far as the list goes) were read this poll."""
        start = max(start, 0)
        while True:
            stop = end if state.total is None else min(end, state.total)
            missing = next((p for p in range(start, stop) if p not in poll.read), None)
            if missing is None:
                return
            offset, limit = window_for(missing, min(stop - missing, WINDOW_STEP))
            self._get(poll, state, offset, limit)
            if missing not in poll.read:
                return  # the list got shorter

    # ------------------------------------------------------------------ polling

    @staticmethod
    def _key(query: dict[str, Any]) -> str:
        return repr(sorted(query.items()))

    def _state(self, query: dict[str, Any]) -> _State:
        return self._states.setdefault(self._key(query), _State())

    def baseline(self, query: dict[str, Any]) -> Scan:
        poll = _Poll(query)
        self._survey(poll, self._state(query))
        return poll.scan

    def collect(self, query: dict[str, Any], *, deep: bool, known: KnownIds) -> Scan:
        state = self._state(query)
        state.polls += 1
        poll = _Poll(query, known=known)
        key = self._key(query)
        self._doubtful.discard(key)
        try:
            if not state.surveyed or not state.heads:  # no runs: the last survey saw an empty list
                self._survey(poll, state)
            else:
                try:
                    self._follow_heads(poll, state, deep=deep)
                except TrackingLost as exc:
                    log.warning("2dehands: %s; surveying the result list again", exc)
                    self._survey(poll, state)
        except Exception as exc:
            if not isinstance(exc, (FetchError, SourceError)):
                state.surveyed = False  # whatever went wrong, start from a fresh survey next time
            self._record(poll, state, f"failed: {type(exc).__name__}")
            raise
        self._record(poll, state, f"{len(poll.scan.listings)} listings")
        state.last_poll = poll
        if key not in self._doubtful:
            self._doubted.pop(key, None)  # a poll with only good answers
        return poll.scan

    def collect_more(self, query: dict[str, Any], *, known: KnownIds) -> Optional[Scan]:
        """The background sweep (every ``sweep_every`` polls), after what the poll found is queued."""
        state = self._state(query)
        poll, state.last_poll = state.last_poll, None
        if poll is None or not state.surveyed or state.polls % self.sweep_every:
            return None
        poll.scan, poll.known, reads = Scan(), known, len(poll.reads)
        try:
            self._sweep(poll, state)
        except Exception as exc:
            if not isinstance(exc, (FetchError, SourceError)):
                state.surveyed = False
            raise
        if state.trace and len(poll.reads) > reads:
            state.trace[-1] += " + sweep " + " ".join(f"{o}+{n}/{lim}" for o, lim, n in poll.reads[reads:])
        return poll.scan

    def _survey(self, poll: _Poll, state: _State) -> None:
        poll.read.clear()
        poll.entries.clear()
        poll.where.clear()
        for page_no in range(SURVEY_PAGES):
            page = self._get(poll, state, page_no * PAGE_SIZE, PAGE_SIZE)
            if not page.has_more:
                break
        entries = sorted(poll.entries.items())
        state.heads = find_heads(entries)[:MAX_RUNS]
        if state.floor is None:
            state.floor = max((item.sort_key for _, item in entries if _organic(item)), default=None)
        # the sweep goes on with the pages the survey did not read
        state.sweep_context = None
        self._sweep_continues(state, entries, page_no + 1 if page.has_more else 0)
        state.surveyed = True
        state.rolled_over = False
        log.info(
            "2dehands: %s result(s), runs start at %s",
            state.total,
            ", ".join(f"{h.position} (after {h.promoted_before} promoted)" for h in state.heads) or "-",
        )

    def _quiet_runs(self, state: _State, deep: bool) -> set[int]:
        """The runs (by index) to leave out of this poll: they bring few of the new listings."""
        heads = state.heads
        total = sum(h.activity for h in heads)
        busiest = max(range(len(heads)), key=lambda i: heads[i].activity) if heads else -1
        quiet = set()
        for i, head in enumerate(heads):
            is_quiet = len(heads) > 1 and i != busiest and total >= QUIET_MIN and head.activity < QUIET_SHARE * total
            if is_quiet != head.quiet:
                head.quiet = is_quiet
                log.info(
                    "2dehands: the run at position %d brings %s of the new listings lately; reading it %s",
                    head.position,
                    f"{head.activity / total:.0%}" if total else "none",
                    f"every {QUIET_EVERY}rd poll" if is_quiet else "every poll",
                )
            if is_quiet and not deep and state.polls % QUIET_EVERY:
                quiet.add(i)
        return quiet

    def _follow_heads(self, poll: _Poll, state: _State, *, deep: bool) -> None:
        read_promoted = state.polls % self.promoted_every == 0
        skip = self._quiet_runs(state, deep)
        self._prefetch(poll, state, skip)
        lower, shift = 0, 0
        kept: list[RunHead] = []
        for index, head in enumerate(state.heads):
            above = {listing_id for listing_id, _ in kept[-1].anchors} if kept else set()
            if index in skip:  # read on a later poll; what it got meanwhile is found then
                head.last = "not read (quiet)"
                following = state.heads[index + 1].position if index + 1 < len(state.heads) else None
                lo = max(lower, head.position - HEAD_LEAD)
                poll.quiet.append((lo, following if following is not None else lo + WINDOW_NEED))
                kept.append(head)
                lower = head.position + 1
                continue
            before = shift
            shift = self._follow(poll, state, head, lower, shift, above, deep=deep, read_promoted=read_promoted)
            head.activity = head.activity * ACTIVITY_DECAY ** (state.polls - head.read_at_poll) + max(0, shift - before)
            head.read_at_poll = state.polls
            if state.rolled_over:
                raise TrackingLost(f"'today' rolled over ({state.total} results left)")
            if kept and head.position <= kept[-1].position:
                log.info("2dehands: the run at position %d is part of the run above; following that one", head.position)
                continue  # it merged with the run above
            kept.append(head)
            lower = head.position + 1
        state.heads = kept

    def _prefetch(self, poll: _Poll, state: _State, skip: frozenset[int] | set[int] = frozenset()) -> None:
        """Read where every run's newest listing should be, all at once: one round trip, not one
        per run. (Usually enough; if a run moved further, following it reads more.)"""
        windows, lower = [], 0
        for index, head in enumerate(state.heads):
            window = window_for(max(lower, head.position - HEAD_LEAD), WINDOW_NEED)  # the window _follow reads
            if window not in windows and index not in skip:
                windows.append(window)
            lower = head.position + 1
        if len(windows) < 2:
            return
        pages = list(self._pool.map(lambda w: self._fetch(poll.query, *w), windows))
        for (offset, limit), page in zip(windows, pages):
            self._apply(poll, state, page, offset, limit)

    def _follow(
        self,
        poll: _Poll,
        state: _State,
        head: RunHead,
        lower: int,
        shift: int,
        above: set[str],
        *,
        deep: bool,
        read_promoted: bool,
    ) -> int:
        """Find one run again and read its new listings. Returns how far it moved down. ``above``:
        the newest listings of the run above."""
        # 1. Find the run's newest listing from the last poll. It is where it was, moved down by
        #    the new listings above it (``shift``), give or take a few deleted listings.
        expected = max(lower, head.position + shift)
        lo = max(lower, expected - HEAD_LEAD)
        hi = lo + WINDOW_NEED
        self._cover(poll, state, lo, hi)
        found = self._find_anchor(poll, head, lower)
        attempts = 0
        while found is None:
            if attempts >= self.max_pages:
                raise TrackingLost(
                    f"could not find the run at position {head.position} again{self._read_so_far(poll, state)}"
                )
            attempts += 1
            can_down = state.total is None or hi < state.total
            can_up = lo > lower
            if not (can_down or can_up):
                raise TrackingLost(f"the run at position {head.position} is gone{self._read_so_far(poll, state)}")
            # New listings at the bottom of what we read: a burst, keep reading down. Otherwise
            # alternate: listings deleted above the run move it up, new ones move it down.
            down = can_down and (not can_up or self._new_at_end(poll, lo, hi) or attempts % 2 == 0)
            if down:
                self._cover(poll, state, hi, hi + WINDOW_STEP)
                hi += WINDOW_STEP
            else:
                self._cover(poll, state, max(lower, lo - WINDOW_STEP), lo)
                lo = max(lower, lo - WINDOW_STEP)
            found = self._find_anchor(poll, head, lower)
        anchor, anchor_before = found

        # 2. Walk up from it to the newest listing of the run, i.e. to the end of the run above. A
        #    run starts right after its block of promoted listings; new listings, and older ones that
        #    went online late (moderation; several at once), show up just below that block. So for a
        #    run with a promoted block, older listings before the block are part of the run (at most
        #    LOOKAHEAD in a row: a longer stretch is the run above after all); past the block comes
        #    the run above. For a run without a block, much older listings mark the run above, unless
        #    one of the next few is not (late ones), and the newest of the run above mean it is all
        #    one run. Listings we already know are part of the run too.
        top, below = anchor, poll.entries[anchor].sort_key or 0
        position = anchor - 1
        promoted_streak, crossed_block = 0, False
        late, top_before_late = 0, top
        stop = "top of the list"
        while position >= lower:
            if position not in poll.read:
                if promoted_streak:
                    stop = f"promoted block, unread at {position}"
                    break  # the promoted block in front of the run: not worth a request
                self._cover(poll, state, max(lower, position - WINDOW_STEP + 1), position + 1)
                if position not in poll.read:
                    stop = f"unread at {position}"
                    break
            item = poll.entries.get(position)
            position -= 1
            if item is None or item.sort_key is None:
                continue
            if item.promoted:
                # The block in front of the run, or now and then an old one among its newest
                # listings: look past it, as far as this poll has read.
                promoted_streak += 1
                continue
            # A single promoted listing among the newest is not the run's block (20-37 of them live).
            crossed_block = crossed_block or promoted_streak >= min(2, max(1, head.promoted_before))
            promoted_streak = 0
            if item.sort_key < below - JUMP_IDS:
                if head.promoted_before and not crossed_block and late < LOOKAHEAD:
                    if not late:
                        top_before_late = top
                    late, top = late + 1, position + 1  # went online late: still this run
                    continue
                if late:
                    top = top_before_late  # a longer stretch of older listings: the run above after all
                if head.promoted_before or crossed_block:
                    stop = f"older {item.id} at {position + 1}"
                    break  # the run above
                if (
                    head.boundary
                    and head.boundary[:2] == (item.id, self._organic_above(poll, position, lower))
                    and state.polls - head.boundary[2] < BOUNDARY_RECHECK
                ):
                    stop = f"end of the run above {item.id} at {position + 1}"
                    break
                verdict = self._run_goes_on(poll, state, position, lower, below, above)
                if verdict == "on":
                    continue  # one that went online late, among the newest: the run goes on above it
                if verdict == "joins":
                    # Past the late ones come the newest listings of the run above: it is all one run.
                    stop, top = f"part of the run above (past {item.id} at {position + 1})", lower - 1
                    break
                stop = f"older {item.id} at {position + 1}"
                head.boundary = (item.id, self._organic_above(poll, position, lower), state.polls)
                break  # much older: the end of the run above
            late = 0
            if item.id in above:
                if not crossed_block:
                    # Straight into the newest listings of the run above, with no promoted block or
                    # older listings in between: it is all one run (late ones made it look like two).
                    stop, top = f"part of the run above (reached {item.id} at {position + 1})", lower - 1
                else:
                    stop = f"run above {item.id} at {position + 1}"
                break  # a short run above that is all newer than this one
            top, below = position + 1, max(below, item.sort_key)
        head.last = f"{poll.entries[anchor].id}@{anchor} up to {top}, stopped: {stop}"

        # 3. The promoted block in front of the run (now and then: new listings that were
        #    promoted right away can be there), and a few positions past the anchor (listings
        #    that showed up slightly out of order). Deep polls read further.
        if read_promoted:
            self._cover(poll, state, max(lower, top - head.promoted_before - 1), top)
            promoted, position = 0, top - 1
            while position >= lower and position in poll.read:
                item = poll.entries.get(position)
                if item is None or not item.promoted:
                    break
                promoted, position = promoted + 1, position - 1
            head.promoted_before = promoted
        self._cover(poll, state, top, anchor + AFTER_ANCHOR + (self.deep_pages * PAGE_SIZE if deep else 0))

        head.position = top
        end = top
        while end in poll.read:
            end += 1
        head.anchors = _anchors(self._entries(poll, top, end), top, below) or head.anchors
        return anchor - anchor_before

    @staticmethod
    def _record(poll: _Poll, state: _State, outcome: str) -> None:
        heads = " | ".join(f"{h.position}: {h.last}" for h in state.heads) or "-"
        reads = " ".join(f"{o}+{n}/{lim}" for o, lim, n in poll.reads)
        state.trace.append(f"poll {state.polls}: {outcome}; runs {heads}; read {reads}")

    @staticmethod
    def _log_trace(state: _State) -> None:
        log.warning("2dehands: the last polls:\n  %s", "\n  ".join(state.trace))

    @staticmethod
    def _read_so_far(poll: _Poll, state: _State) -> str:
        """For the log: what this poll saw, e.g. a short or empty page (to tell a real change
        of the list from a bad answer)."""
        return f" (read {len(poll.read)} positions, {len(poll.entries)} listings; the list has {state.total} results)"

    @staticmethod
    def _organic_above(poll: _Poll, position: int, lower: int) -> Optional[str]:
        """Id of the first organic listing at or above ``position``, as far as this poll read."""
        while position >= lower and position in poll.read:
            item = poll.entries.get(position)
            if item is not None and _organic(item):
                return item.id
            position -= 1
        return None

    def _run_goes_on(self, poll: _Poll, state: _State, position: int, lower: int, below: int, above: set[str]) -> str:
        """Above older listings at ``position``: "on" if one of the next few organic listings (as far
        as this poll read) is not much older than the run's newest so far (the older ones went online
        late; seen live: ~15 min, and moderation approves several at once); "joins" if that listing is
        one of the newest of the run above (so it is one run); "end" if they are all older (the end of
        the run above)."""
        organic = 0
        while position >= lower and organic < LOOKAHEAD:
            if position not in poll.read:  # read on (once per older listing: see RunHead.boundary)
                self._cover(poll, state, max(lower, position - WINDOW_STEP + 1), position + 1)
                if position not in poll.read:
                    break
            item = poll.entries.get(position)
            position -= 1
            if item is None or item.sort_key is None or item.promoted:
                continue
            if item.sort_key >= below - JUMP_IDS:
                return "joins" if item.id in above else "on"
            if item.id in above:
                return "end"  # a short run above, all of it older
            organic += 1
        return "end"

    @staticmethod
    def _find_anchor(poll: _Poll, head: RunHead, lower: int) -> Optional[tuple[int, int]]:
        """(position now, position at the last poll) of the newest anchor of the run we can see."""
        for listing_id, before in head.anchors:
            position = poll.position_of(listing_id, lower)
            if position is not None:
                return position, before
        return None

    @staticmethod
    def _new_at_end(poll: _Poll, lo: int, hi: int) -> bool:
        tail = [poll.entries[p] for p in range(max(lo, hi - 5), hi) if p in poll.entries]
        organic = [item for item in tail if _organic(item)]
        return bool(organic) and not any(poll.is_known(item) for item in organic)

    def _sweep(self, poll: _Poll, state: _State) -> None:
        """Read the next page of the whole list: finds new runs and anything the windows missed."""
        page_no = state.sweep_page
        offset = page_no * PAGE_SIZE
        have = {item.id for item in poll.scan.listings}
        # This poll read every position of the list (a short list, e.g. just after the daily reset of
        # "today"): a run found now was read anyway, only which run is which changed.
        whole = state.total is not None and all(p in poll.read for p in range(state.total))
        end = offset + PAGE_SIZE if state.total is None else min(offset + PAGE_SIZE, state.total)
        if all(p in poll.read for p in range(offset, end)):
            has_more = state.total is None or offset + PAGE_SIZE < state.total
        else:
            has_more = self._get(poll, state, offset, PAGE_SIZE).has_more
        entries = self._entries(poll, offset, offset + PAGE_SIZE)
        if not entries:  # past the end of the list (it got shorter): start over
            self._sweep_continues(state, [], 0)
            return

        found = find_heads(entries, None if page_no == 0 else (state.sweep_context or []))
        for head in found:
            if all(abs(head.position - h.position) > HEAD_LEAD for h in state.heads) and len(state.heads) < MAX_RUNS:
                if self._organic_before(entries, head.position) < JUMP_WINDOW and not self._confirm(poll, state, head):
                    continue
                if whole:
                    log.info("2dehands: following a run starting at position %d (the whole list of %d was read)",
                             head.position, state.total)
                else:
                    log.warning("2dehands: sweep found a run starting at position %d; following it", head.position)
                    self._log_trace(state)
                state.heads = sorted(state.heads + [head], key=lambda h: h.position)
        swept = [item for item in poll.scan.listings if item.id not in have]
        # At the top of a run this poll left out (quiet): its own next read would have found it.
        swept = [
            item for item in swept
            if not any(lo <= (poll.position_of(item.id, 0) or -1) < hi for lo, hi in poll.quiet)
        ]
        poll.scan.swept.update(item.id for item in swept)
        # Listings older than the first survey were online before (the survey reads the first pages
        # only): not missed.
        missed = [
            f"{item.id}@{poll.position_of(item.id, 0)}"
            for item in swept
            if _organic(item) and (item.sort_key or 0) > (state.floor or 0) and not poll.is_known(item)
        ]
        if missed and not found:
            log.warning("2dehands: the sweep found new listings the runs did not show: %s", ", ".join(missed))
            self._log_trace(state)

        # Runs we follow that this page should show but does not: maybe they ended.
        for head in list(state.heads[1:]):
            if self._organic_before(entries, head.position) >= JUMP_WINDOW and head.position <= entries[-1][0]:
                if any(abs(f.position - head.position) <= HEAD_LEAD for f in found):
                    head.misses = 0
                else:
                    head.misses += 1
                    if head.misses >= 3:
                        log.warning("2dehands: no run starts near position %d any more; dropping it", head.position)
                        state.heads.remove(head)
        self._sweep_continues(state, entries, page_no + 1 if has_more else 0)

    @staticmethod
    def _entries(poll: _Poll, start: int, end: int) -> list[tuple[int, Listing]]:
        return [(p, poll.entries[p]) for p in range(max(start, 0), end) if p in poll.entries]

    def _confirm(self, poll: _Poll, state: _State, head: RunHead) -> bool:
        """Whether a run start found at the top of a sweep page (judged against the page before,
        read some polls ago) is still one against the listings right before it now."""
        item = poll.entries[head.position]
        start = head.position
        keys: list[int] = []
        for _ in range(3):
            keys = [it.sort_key for _, it in self._entries(poll, start, head.position) if _organic(it) and it.sort_key]
            if len(keys) >= JUMP_WINDOW or start <= 0:
                break
            self._cover(poll, state, start - WINDOW_STEP, start)
            start = max(0, start - WINDOW_STEP)
        else:
            keys = [it.sort_key for _, it in self._entries(poll, start, head.position) if _organic(it) and it.sort_key]
        return not keys or (item.sort_key or 0) > max(keys[-JUMP_WINDOW:]) + JUMP_IDS

    @staticmethod
    def _organic_before(entries: list[tuple[int, Listing]], position: int) -> int:
        return sum(1 for p, item in entries if p < position and _organic(item))

    @staticmethod
    def _sweep_continues(state: _State, entries: list[tuple[int, Listing]], next_page: int) -> None:
        keys = [item.sort_key for _, item in entries if _organic(item) and item.sort_key is not None]
        state.sweep_context = ((state.sweep_context or []) + keys)[-JUMP_WINDOW:] if next_page else None
        state.sweep_page = next_page


__all__ = [
    "TwoDehands",
    "parse_listing",
    "build_url",
    "widen_date_filter",
    "window_for",
    "find_heads",
    "FetchError",
]
