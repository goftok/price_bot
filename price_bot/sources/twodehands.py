"""2dehands.be search API (``/lrp/api/search``).

Facts this adapter relies on (checked against the live API):

* the page size is capped at 30, whatever ``limit`` says, so we page with offset 0, 30, 60, ...
* with ``sortBy=SORT_INDEX&sortOrder=DECREASING`` organic listings come newest first;
  item ids (``m2473215635``) grow with publication time, but not strictly (small swaps happen)
* paid "DAGTOPPER" listings (``priorityProduct != NONE``) are pinned to the top of the
  first page(s) — page 0 is usually 28 promoted + 2 organic
* ``offeredSince:Vandaag`` ("today") resets at midnight Brussels time, so around midnight we
  temporarily search ``Gisteren`` (since yesterday) to not lose the last ads of the day
* server-side price ranges drop "Bieden" ads (no price), so price filtering stays client-side
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any, Optional
from urllib.parse import urlencode

from price_bot import heuristics
from price_bot.http import FetchError
from price_bot.models import Filters, Listing
from price_bot.sources.base import Page, Source, SourceError
from price_bot.textutil import slugify, to_int

try:
    from zoneinfo import ZoneInfo

    BRUSSELS: Optional[dt.tzinfo] = ZoneInfo("Europe/Brussels")
except Exception:  # pragma: no cover - missing tz database
    BRUSSELS = None

log = logging.getLogger(__name__)

BASE_URL = "https://www.2dehands.be"
SEARCH_URL = BASE_URL + "/lrp/api/search"
PAGE_SIZE = 30
TODAY, SINCE_YESTERDAY = "offeredSince:Vandaag", "offeredSince:Gisteren"
# Brussels local time window in which "today" is widened to "since yesterday".
MIDNIGHT_WINDOW = (dt.time(23, 40), dt.time(0, 40))
RESET_WIDEN_S = 90 * 60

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


def in_midnight_window(now: dt.datetime) -> bool:
    t = now.astimezone(BRUSSELS).time() if BRUSSELS else now.time()
    start, end = MIDNIGHT_WINDOW
    return t >= start or t < end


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


class TwoDehands(Source):
    name = "2dehands"
    label = "2dehands"
    page_size = PAGE_SIZE
    min_pages = 2  # page 0 is mostly promoted listings
    max_pages = 12
    deep_pages = 5
    baseline_pages = 5
    audit_pages = 16  # the API refuses to page further (maxAllowedPageNumber)
    monotonic_ids = True

    def __init__(self, http, widen_at_midnight: bool = True):
        super().__init__(http)
        self.widen_at_midnight = widen_at_midnight
        self.categories: dict[int, dict] = {}
        self._today_total: Optional[int] = None  # last "today" result count, to notice the daily reset
        self._widen_until = 0.0

    def audit_queries(self, query: dict[str, Any], filters: list[Filters]) -> list[dict[str, Any]]:
        base = widen_date_filter(query)
        queries = [base]
        # The API only lets us page through ~480 results, so also crawl the price bands of each
        # subscription separately (server-side price ranges exclude "bieden" ads, which the
        # unfiltered crawl covers).
        for f in filters:
            if f.min_price is None and f.max_price is None:
                continue
            low = f.min_price * 100 if f.min_price is not None else "null"
            high = f.max_price * 100 if f.max_price is not None else "null"
            band = dict(base)
            band["attributeRanges"] = list(base.get("attributeRanges") or []) + [f"PriceCents:{low}:{high}"]
            queries.append(band)
        return queries

    def fetch_page(self, query: dict[str, Any], page: int, *, audit: bool = False) -> Page:
        uses_today = TODAY in (query.get("attributesByKey") or [])
        widen = False
        if uses_today and not audit:
            widen = time.time() < self._widen_until or (
                self.widen_at_midnight and in_midnight_window(dt.datetime.now(dt.timezone.utc))
            )
        data = self._get(widen_date_filter(query) if widen else query, page)

        if uses_today and not audit:
            total = to_int(data.get("totalResultCount"))
            if widen:
                self._today_total = None
            elif page == 0 and total is not None:
                if self._today_total and self._today_total >= 100 and total < self._today_total * 0.5:
                    # "Today" just rolled over: yesterday's last listings vanished from this view.
                    log.warning(
                        "2dehands 'today' results dropped from %d to %d; searching since yesterday for %d min",
                        self._today_total,
                        total,
                        RESET_WIDEN_S // 60,
                    )
                    self._widen_until = time.time() + RESET_WIDEN_S
                    self._today_total = None
                    data = self._get(widen_date_filter(query), page)
                else:
                    self._today_total = total
        return self._to_page(data, page)

    def _get(self, query: dict[str, Any], page: int) -> dict:
        url = build_url(query, offset=page * PAGE_SIZE)
        data = self.http.get_json(url)
        if not isinstance(data, dict) or not isinstance(data.get("listings"), list):
            keys = list(data)[:10] if isinstance(data, dict) else type(data).__name__
            raise SourceError(f"2dehands: unexpected response shape ({keys})")
        if data.get("hasErrors"):
            log.warning("2dehands reports hasErrors=true for %s", url)
        return data

    def _to_page(self, data: dict, page: int) -> Page:
        for option in data.get("searchCategoryOptions") or []:
            if isinstance(option, dict) and option.get("id") is not None:
                self.categories[option["id"]] = option

        listings, skipped = [], []
        for raw in data["listings"]:
            try:
                listings.append(parse_listing(raw, self.categories))
            except Exception as exc:  # one odd listing must not hide the others
                skipped.append(str(raw.get("itemId")) if isinstance(raw, dict) else "?")
                log.warning("2dehands: could not parse listing %s: %r", skipped[-1], exc)

        total = to_int(data.get("totalResultCount"))
        max_page = to_int(data.get("maxAllowedPageNumber"))
        has_more = len(data["listings"]) >= PAGE_SIZE
        if total is not None:
            has_more = has_more and (page + 1) * PAGE_SIZE < total
        if max_page is not None:
            has_more = has_more and page + 1 < max_page
        return Page(listings=listings, has_more=has_more, total=total, raw_count=len(data["listings"]), skipped=skipped)


__all__ = ["TwoDehands", "parse_listing", "build_url", "widen_date_filter", "in_midnight_window", "FetchError"]
