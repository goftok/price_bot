"""AutoScout24 search via the Next.js data endpoint.

``https://www.autoscout24.com/_next/data/<buildId>/lst.json?<search params>`` returns the same
``pageProps`` the search page renders. The build id changes on every AutoScout deploy; we read
it from the search page and refresh it on a 404. If the data endpoint misbehaves we fall back
to parsing ``__NEXT_DATA__`` from the HTML search page.

Facts this adapter relies on (checked against the live API):

* ``sort=age&desc=1`` → newest first; ids are UUIDs (no ordering, no timestamps). The order is by
  creation date, so a listing can enter the result list further down: when it goes online later
  than it was created (listings are reviewed; on a weekday morning about 40% of the new listings
  showed up further down, not on top), or when its price is lowered into the searched range (the
  price filter is server side). The first start therefore records the whole list, and the whole
  list is read again every ``full_read_every_s`` (``size=400``: about 3 requests for ~1100 listings)
* ``size`` goes up to at least 400; AutoScout24 answers 429 above roughly 140 requests in a few
  minutes from one address (``RATE_LIMIT_AUTOSCOUT24``)
* ``pricefrom`` / ``priceto`` filter server side (inclusive) and ``size`` sets the page size
* listing links only resolve on autoscout24.com (``.be`` answers 404 for ``/offers/...``)
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Optional
from urllib.parse import urlencode

from price_bot.http import FetchError
from price_bot.models import Filters, Listing
from price_bot.sources.base import KnownIds, ListingCheck, Page, Scan, Source, SourceError, iso_time
from price_bot.store import ACTIVE, GONE
from price_bot.textutil import slugify, to_int

log = logging.getLogger(__name__)

BASE_URL = "https://www.autoscout24.com"
SEARCH_PAGE_URL = BASE_URL + "/lst"
DATA_URL = BASE_URL + "/_next/data/{build_id}/lst.json"
PAGE_SIZE = 20
AUDIT_PAGE_SIZE = 400  # page size when reading the whole list (baseline, full reads, audit)
# Reading the whole list takes at most this share of the watcher's request budget (at the default
# budget it is read every 20 s; when the budget drops, less often, and the top is still polled often).
FULL_READ_SHARE = 0.45
# More listings than this (and over 10% of the list) showing up at once further down the list means
# the site changed something (a filter ignored, another order), not that they were all just
# published. After hours of downtime a few dozen can be real (listings approved meanwhile).
FLOOD = 20

_BUILD_ID_PATTERNS = [
    re.compile(r'"buildId"\s*:\s*"([^"]+)"'),
    re.compile(r"/_next/static/([^/\"']+)/_buildManifest\.js"),
]
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json"[^>]*>(.*?)</script>', re.S)
_THUMB_RE = re.compile(r"/\d+x\d+\.webp$")


def extract_build_id(html: str) -> str:
    for pattern in _BUILD_ID_PATTERNS:
        match = pattern.search(html)
        if match:
            return match.group(1)
    raise SourceError("autoscout24: could not find the Next.js build id in the search page")


def extract_page_props(html: str) -> dict:
    match = _NEXT_DATA_RE.search(html)
    if not match:
        raise SourceError("autoscout24: search page has no __NEXT_DATA__")
    return json.loads(match.group(1))["props"]["pageProps"]


def _details(raw: dict) -> dict[str, str]:
    return {d.get("iconName"): d.get("data") for d in raw.get("vehicleDetails") or [] if isinstance(d, dict)}


def _transmission(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    value = value.lower()
    if "auto" in value:  # "Automatic", "Semi-automatic"
        return "automatic"
    if "manual" in value:
        return "manual"
    return None


def _image(raw: dict) -> Optional[str]:
    for url in raw.get("images") or []:
        if isinstance(url, str) and url:
            # thumbnails are webp, which Telegram does not reliably accept as a photo URL
            return _THUMB_RE.sub("/1280x960.jpg", url)
    return None


def parse_listing(raw: dict) -> Listing:
    vehicle = raw.get("vehicle") or {}
    tracking = raw.get("tracking") or {}
    details = _details(raw)
    location = raw.get("location") or {}
    seller = raw.get("seller") or {}

    make = vehicle.get("make")
    model = vehicle.get("model")
    version = vehicle.get("modelVersionInput")
    title = " ".join(p for p in [raw.get("title") or " ".join(p for p in [make, model] if p), version] if p).strip()

    price = to_int((raw.get("price") or {}).get("priceRaw"))
    if price is None:
        price = to_int(tracking.get("price"))

    year = None
    first_registration = tracking.get("firstRegistration") or details.get("calendar")
    if first_registration:
        year = to_int(re.split(r"[-/]", str(first_registration))[-1])

    mileage = to_int(tracking.get("mileage"))
    if mileage is None:
        mileage = to_int(vehicle.get("mileageInKm") or details.get("mileage_odometer"))

    url = raw.get("url") or ""
    return Listing(
        source="autoscout24",
        id=str(raw["id"]),
        url=BASE_URL + url if url.startswith("/") else (url or f"{BASE_URL}/offers/{raw['id']}"),
        title=title or str(raw["id"]),
        price_eur=price,
        price_type="FIXED",
        make=make,
        make_slug=slugify(make) or None,
        model=model,
        model_group=vehicle.get("modelGroup"),
        year=year,
        mileage_km=mileage,
        fuel=vehicle.get("fuel") or details.get("gas_pump"),
        transmission=_transmission(vehicle.get("transmission") or details.get("gearbox")),
        power=details.get("speedometer"),
        city=location.get("city"),
        zip=location.get("zip"),
        country=location.get("countryCode"),
        image_url=_image(raw),
        seller_id=str(seller["id"]) if seller.get("id") else None,
        promoted=(raw.get("searchResultType") or "Organic") != "Organic",
    )


class AutoScout24(Source):
    name = "autoscout24"
    label = "Autoscout24"
    page_size = PAGE_SIZE
    min_pages = 1
    max_pages = 10
    audit_pages = 10  # of AUDIT_PAGE_SIZE: the whole list (~1100 listings up to €30k a day)
    late_is_normal = True
    full_read_every_s = 20.0  # the whole list, for listings that go online further down

    def __init__(self, http):
        super().__init__(http)
        self._build_id: Optional[str] = None
        self._lock = threading.Lock()
        self._next_full_read = 0.0  # right away after a start: catches up on what went online meanwhile
    monotonic_ids = False

    @classmethod
    def effective_query(cls, query: dict[str, Any], filters: Filters) -> dict[str, Any]:
        q = dict(query)
        # Filter prices on the server: the newest page then only holds relevant ads.
        if filters.min_price is not None and "pricefrom" not in q:
            q["pricefrom"] = str(filters.min_price)
        if filters.max_price is not None and "priceto" not in q:
            q["priceto"] = str(filters.max_price)
        return q

    def _params(self, query: dict[str, Any], page: int, size: int) -> str:
        params: list[tuple[str, Any]] = []
        for key, value in query.items():
            if key in ("page", "size"):
                continue
            if isinstance(value, (list, tuple)):
                params.extend((key, v) for v in value)
            elif value is not None:
                params.append((key, value))
        params += [("page", page + 1), ("size", size)]
        return urlencode(params)

    def build_id(self, refresh: bool = False) -> str:
        with self._lock:
            if self._build_id is None or refresh:
                html = self.http.get(SEARCH_PAGE_URL + "?atype=C&sort=age&desc=1").text
                new_id = extract_build_id(html)
                if new_id != self._build_id:
                    log.info("autoscout24 build id: %s", new_id)
                self._build_id = new_id
            return self._build_id

    def _page_props(self, params: str) -> dict:
        try:
            try:
                data = self.http.get_json(DATA_URL.format(build_id=self.build_id()) + "?" + params)
            except FetchError as exc:
                if exc.status == 429:
                    self.http.reset_session()  # too many requests: back off (the watcher does), new connection
                    raise
                if exc.status != 404:
                    raise
                # New AutoScout deploy: the old build id is gone.
                data = self.http.get_json(DATA_URL.format(build_id=self.build_id(refresh=True)) + "?" + params)
            props = data.get("pageProps") if isinstance(data, dict) else None
            if not isinstance(props, dict) or "listings" not in props:
                raise SourceError("autoscout24: data endpoint returned no listings")
            return props
        except (FetchError, SourceError) as exc:
            if isinstance(exc, FetchError) and exc.status in (403, 429):
                raise  # rate limited: the HTML page would be one more request too many
            log.warning("autoscout24 data endpoint failed (%s); falling back to the HTML page", exc)
            props = extract_page_props(self.http.get(SEARCH_PAGE_URL + "?" + params).text)
            if not isinstance(props.get("listings"), list):
                raise SourceError("autoscout24: HTML page returned no listings") from exc
            return props

    def check_listing(self, url: str) -> ListingCheck:
        """A removed listing answers 404 or 410, or its page says "status": "Inactive". The page also
        has the time the listing was created (it can go online later, after review)."""
        response = self.http.get(url, ok_statuses=(200, 404, 410))
        if response.status_code != 200:
            return ListingCheck(GONE)
        status = re.search(r'"status"\s*:\s*"(Active|Inactive)"', response.text)
        created = re.search(r'"createdTimestampWithOffset"\s*:\s*"([^"]+)"', response.text)
        state = GONE if status and status.group(1) == "Inactive" else ACTIVE
        return ListingCheck(state, iso_time(created.group(1) if created else None))

    def baseline(self, query: dict[str, Any]) -> Scan:
        scan = Scan()
        self._read_all(query, scan)
        return scan

    def collect(self, query: dict[str, Any], *, deep: bool, known: KnownIds) -> Scan:
        """The newest pages until known listings."""
        return super().collect(query, deep=False, known=known)

    def collect_more(self, query: dict[str, Any], *, known: KnownIds) -> Optional[Scan]:
        """The whole list, every ``full_read_every_s``: listings that went online further down."""
        if time.monotonic() < self._next_full_read:
            return None
        scan = Scan()
        try:
            self._read_all(query, scan)
        finally:
            self._next_full_read = time.monotonic() + self._full_read_period(max(scan.pages, 1))
        ids = [item.id for item in scan.listings]
        new = set(ids) - known(ids)
        scan.swept.update(new)
        if len(new) > max(FLOOD, len(ids) // 10):
            log.warning(
                "autoscout24: %d unknown listings further down the list at once; recording them without sending",
                len(new),
            )
            scan.stale.update(new)
        return scan

    def _full_read_period(self, pages: int) -> float:
        """Every ``full_read_every_s``, but with at most FULL_READ_SHARE of the request budget: when the
        budget drops (the site blocked), the top of the list keeps being polled often."""
        budget = self.poll_budget() if self.poll_budget else None
        if not budget:
            return self.full_read_every_s
        return max(self.full_read_every_s, pages * 60 / (budget * FULL_READ_SHARE))

    def _read_all(self, query: dict[str, Any], scan: Scan) -> None:
        for page_no in range(self.audit_pages):
            page = self.fetch_page(query, page_no, audit=True)
            scan.pages += 1
            scan.add(page.listings)
            if not page.has_more:
                return
        log.warning("autoscout24: the list has more than %d pages; the oldest listings were not read", self.audit_pages)

    def fetch_page(self, query: dict[str, Any], page: int, *, audit: bool = False) -> Page:
        size = AUDIT_PAGE_SIZE if audit else PAGE_SIZE
        props = self._page_props(self._params(query, page, size))
        raw_listings = props.get("listings") or []
        listings, skipped = [], []
        for index, raw in enumerate(raw_listings):
            try:
                listing = parse_listing(raw)
                listing.position = page * size + index
                listings.append(listing)
            except Exception as exc:
                skipped.append(str(raw.get("id")) if isinstance(raw, dict) else "?")
                log.warning("autoscout24: could not parse listing %s: %r", skipped[-1], exc)
        pages = to_int(props.get("numberOfPages"))
        has_more = len(raw_listings) >= size and (pages is None or page + 1 < pages)
        return Page(
            listings=listings,
            has_more=has_more,
            total=to_int(props.get("numberOfResults")),
            raw_count=len(raw_listings),
            skipped=skipped,
        )
