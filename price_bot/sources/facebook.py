"""Facebook Marketplace search via the internal GraphQL API.

Facebook does not offer a public Marketplace API.  This adapter sends requests to
the same ``/api/graphql/`` endpoint the web client uses, authenticated with session
cookies from a logged-in browser.

The approach is fragile by nature:

* The ``doc_id`` (query hash) changes on every Facebook deploy.  Set ``FB_DOC_ID``
  to the current value; when it stops working, capture a new one from the browser's
  network tab (look for POST requests to ``/api/graphql/`` whose response contains
  ``marketplace_search``).
* Cookies expire (typically after a few months).  When the bot detects expired cookies
  it logs a warning and raises ``SourceError`` so the watcher backs off.
* Facebook blocks aggressively: conservative rate limiting is essential.  The default
  is 10 requests per minute (``RATE_LIMIT_FACEBOOK``).

Query parameters (the ``query`` dict in ``SearchConfig``):

* ``latitude`` / ``longitude`` – search centre (default: Brussels, 50.85 / 4.35)
* ``radius_km`` – search radius in km (default: 100, covers Belgium)
* ``sort_by`` – GraphQL sort key (default: ``CREATION_TIME_DESCEND``)
* ``search_query`` – free-text search term (default: empty)
* ``category_id`` – Facebook Marketplace category id for vehicles (optional)
* ``surface`` – GraphQL surface (default: ``SEARCH``)
* ``search_vertical`` – GraphQL vertical (default: ``C2C``)
* ``price_min`` / ``price_max`` – server-side price filters in euro-cents
  (added automatically by ``effective_query`` from the subscription filters)
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from typing import Any, Optional

from price_bot import heuristics
from price_bot.http import FetchError
from price_bot.models import Filters, Listing
from price_bot.sources.base import KnownIds, ListingCheck, Page, Scan, Source, SourceError
from price_bot.store import ACTIVE, GONE, RESERVED
from price_bot.textutil import slugify, to_int

log = logging.getLogger(__name__)

GRAPHQL_URL = "https://www.facebook.com/api/graphql/"
FB_HOME = "https://www.facebook.com/"
ITEM_URL = "https://www.facebook.com/marketplace/item/{id}/"
PAGE_SIZE = 24

# Default doc_id for marketplace search.  This changes on every Facebook deploy;
# set FB_DOC_ID to the current value when it stops working.
DEFAULT_DOC_ID = "7111939778879383"

# Browser-like headers for Facebook requests.  The shared defaults in http.py put
# ``application/json`` first in Accept, which causes Facebook to return HTTP 400.
# These per-request overrides mimic Chrome 131 on Windows (matching the shared
# User-Agent) without touching the shared defaults that the other sources rely on.
_FB_PAGE_HEADERS: dict[str, str] = {
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Not A(Brand";v="8", "Chromium";v="131", "Google Chrome";v="131"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "sec-fetch-user": "?1",
}
_FB_GRAPHQL_HEADERS: dict[str, str] = {
    "Accept": "*/*",
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://www.facebook.com",
    "Referer": "https://www.facebook.com/",
    "sec-ch-ua": '"Not A(Brand";v="8", "Chromium";v="131", "Google Chrome";v="131"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
    "x-fb-friendly-name": "CometMarketplaceSearchContentContainerQuery",
}

_DTSG_PATTERNS = [
    # requireLazy(["DTSGInitialData"],[],{"token":"…"})  and
    # "DTSGInitialData":{"token":"…"}  — one pattern covers both.
    re.compile(r'"DTSGInitialData"[^{]*\{"token"\s*:\s*"([^"]+)"'),
    re.compile(r'"dtsg"\s*:\s*\{"token"\s*:\s*"([^"]+)"'),
    re.compile(r'name="fb_dtsg"\s+value="([^"]+)"'),
    # require("DTSG")["getToken"]() or similar module patterns.
    re.compile(r'DTSG["\']?\s*\]\s*\.\s*getToken\b[^"]*"([^"]+)"'),
    # Broader fallback: any token-like value (starts with "AQ" or similar) near a DTSG keyword.
    re.compile(r'DTSG[^"]*"(AQ[A-Za-z0-9_-]{10,})'),
]
# Pattern to detect expired cookies: DTSGInitialData with empty payload.
_DTSG_EMPTY_PAYLOAD_RE = re.compile(r'"DTSGInitialData"[^{]*\{\s*\}')
# Pattern to detect DTSGInitData with empty token.
_DTSG_EMPTY_TOKEN_RE = re.compile(r'"DTSGInitData"[^{]*\{"token"\s*:\s*""\s*[,}]')
# Page title that indicates the user is logged out.
_LOGGED_OUT_TITLE_RE = re.compile(r'<title>[^<]*(log\s*in|sign\s*up)[^<]*</title>', re.IGNORECASE)
_LSD_RE = re.compile(r'"LSD"\s*,\s*\[\]\s*,\s*\{"token"\s*:\s*"([^"]+)"')

# Common car makes for best-effort extraction from free-text titles.
_MAKES = [
    "Abarth", "Alfa Romeo", "Aston Martin", "Audi", "BMW", "Bentley", "Cadillac",
    "Chevrolet", "Chrysler", "Citroën", "Citroen", "Cupra", "Dacia", "Daewoo",
    "Daihatsu", "Dodge", "DS", "Ferrari", "Fiat", "Ford", "Genesis", "Honda",
    "Hummer", "Hyundai", "Infiniti", "Isuzu", "Iveco", "Jaguar", "Jeep", "Kia",
    "Lada", "Lamborghini", "Lancia", "Land Rover", "Lexus", "Lincoln", "Lotus",
    "Maserati", "Mazda", "McLaren", "Mercedes", "Mercedes-Benz", "MG", "Mini",
    "Mitsubishi", "Nissan", "Opel", "Peugeot", "Porsche", "Renault", "Rolls-Royce",
    "Rover", "Saab", "Seat", "Skoda", "Smart", "SsangYong", "Subaru", "Suzuki",
    "Tesla", "Toyota", "Volkswagen", "Volvo", "VW",
]
_MAKE_RE = re.compile(
    r"\b(" + "|".join(re.escape(m) for m in sorted(_MAKES, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


# ------------------------------------------------------------------------------- helpers


def parse_cookies(raw: str) -> dict[str, str]:
    """Parse cookies from a JSON array (Cookie-Editor export) or ``name=value; ...`` pairs."""
    raw = raw.strip()
    if not raw:
        return {}
    if raw.startswith("["):
        try:
            cookies = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SourceError(f"facebook: FB_COOKIES is not valid JSON: {exc}") from exc
        return {
            c["name"]: c["value"]
            for c in cookies
            if isinstance(c, dict) and "name" in c and "value" in c
        }
    # Simple ``name=value; name2=value2`` format.
    result: dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            name, _, value = part.partition("=")
            result[name.strip()] = value.strip()
    return result


def extract_fb_dtsg(html: str) -> str:
    """Extract the ``fb_dtsg`` CSRF token from a Facebook page.

    Checks for signs of expired cookies before attempting extraction so the
    caller gets a specific, actionable error message.
    """
    # Detect expired cookies: DTSGInitialData with empty payload {} and a
    # logged-out page title ("Facebook - log in or sign up").
    has_empty_payload = bool(_DTSG_EMPTY_PAYLOAD_RE.search(html))
    has_empty_token = bool(_DTSG_EMPTY_TOKEN_RE.search(html))
    is_logged_out = bool(_LOGGED_OUT_TITLE_RE.search(html))

    if (has_empty_payload and is_logged_out) or has_empty_token:
        raise SourceError(
            "facebook: session cookies have expired — Facebook returned an empty "
            "DTSG token which means you are no longer logged in. "
            "Please update FB_COOKIES with fresh cookies from your browser."
        )

    for pattern in _DTSG_PATTERNS:
        match = pattern.search(html)
        if match:
            return match.group(1)
    raise SourceError(
        "facebook: could not find fb_dtsg in the Facebook page; "
        "cookies may have expired — update FB_COOKIES with a fresh export from your browser"
    )


def _extract_lsd(html: str) -> Optional[str]:
    match = _LSD_RE.search(html)
    return match.group(1) if match else None


def _extract_make(title: str) -> Optional[str]:
    """Best-effort extraction of the car make from the listing title."""
    match = _MAKE_RE.search(title)
    if not match:
        return None
    make = match.group(1)
    if make.upper() == "VW":
        return "Volkswagen"
    if make.lower() == "citroen":
        return "Citroën"
    return make.title() if make.isupper() or make.islower() else make


def _parse_price(raw: dict) -> Optional[int]:
    """Extract price in EUR from a Facebook listing price dict."""
    amount = to_int(raw.get("amount"))
    if amount is not None:
        return amount
    return to_int(raw.get("formatted_amount")) or None


# -------------------------------------------------------------------------- parse listing


def parse_listing(node: dict) -> Listing:
    """Parse one GraphQL feed edge node into a :class:`Listing`."""
    raw = node.get("listing") or node
    listing_id = str(raw.get("id") or node.get("id"))
    title = (raw.get("marketplace_listing_title") or "").strip()
    text = title  # search results carry no description; title is all we have

    price_info = raw.get("listing_price") or {}
    price = _parse_price(price_info)

    location = raw.get("location") or {}
    reverse = location.get("reverse_geocode") or {}
    city_page = reverse.get("city_page") or {}
    city = city_page.get("display_name")
    lat = location.get("latitude")
    lon = location.get("longitude")

    image_info = raw.get("primary_listing_photo") or {}
    image = (image_info.get("image") or {}).get("uri")

    seller_info = raw.get("marketplace_listing_seller") or {}

    make = _extract_make(title)
    make_slug = slugify(make) or None

    listing = Listing(
        source="facebook",
        id=listing_id,
        url=ITEM_URL.format(id=listing_id),
        title=title or listing_id,
        price_eur=price,
        price_type="FIXED",
        make=make,
        make_slug=make_slug,
        city=city,
        country="BE",
        lat=float(lat) if isinstance(lat, (int, float)) and lat else None,
        lon=float(lon) if isinstance(lon, (int, float)) and lon else None,
        image_url=image,
        seller_id=str(seller_info["id"]) if seller_info.get("id") else None,
        seller_name=seller_info.get("name"),
        reserved=bool(raw.get("is_pending")),
    )

    year = heuristics.extract_year_from_ad(text)
    if year:
        listing.year, listing.year_guessed = int(year), True

    mileage = heuristics.extract_mileage_from_ad(text)
    if mileage:
        listing.mileage_km, listing.mileage_guessed = int(mileage), True

    fuel = heuristics.extract_fuel_type_from_ad(text)
    if fuel != "N/A":
        listing.fuel, listing.fuel_guessed = fuel, True

    gearbox = heuristics.extract_gearbox_from_ad(text)
    if gearbox != "N/A":
        listing.transmission, listing.transmission_guessed = gearbox, True

    return listing


# --------------------------------------------------------------------------- source class


class Facebook(Source):
    """Facebook Marketplace vehicle search.

    Uses the internal GraphQL API (``/api/graphql/``) with session cookies from
    a logged-in Facebook account.  The ``doc_id`` changes on every Facebook deploy;
    set ``FB_DOC_ID`` when it stops working.
    """

    name = "facebook"
    label = "Facebook"
    page_size = PAGE_SIZE
    min_pages = 1
    max_pages = 5
    deep_pages = 2
    deep_every = 30
    baseline_pages = 3
    audit_pages = 10

    def __init__(self, http):
        super().__init__(http)
        self._fb_dtsg: Optional[str] = None
        self._lsd: Optional[str] = None
        self._lock = threading.Lock()
        self._cursors: dict[str, Optional[str]] = {}
        self._doc_id = os.getenv("FB_DOC_ID", "")
        self._apply_cookies()
        if not self._doc_id:
            discovered = self._discover_doc_id()
            self._doc_id = discovered or DEFAULT_DOC_ID

    def _apply_cookies(self) -> None:
        """Load cookies from ``FB_COOKIES`` and set them on the HTTP session."""
        raw = os.getenv("FB_COOKIES", "")
        cookies = parse_cookies(raw)
        if not cookies:
            log.warning("facebook: FB_COOKIES is not set; requests will likely fail")
            return
        for name, value in cookies.items():
            self.http.session.cookies.set(name, value, domain=".facebook.com")
        log.info("facebook: loaded %d cookies", len(cookies))

    # Patterns for doc_id auto-discovery from JS bundles.
    _JS_BUNDLE_RE = re.compile(r'src="(https://static\.xx\.fbcdn\.net/rsrc\.php/[^"]+\.js)"')
    _DOC_ID_RE = re.compile(
        r'CometMarketplaceSearchContentContainerQuery'
        r'[^"]{0,200}'   # up to 200 chars between the query name and the doc_id
        r'["\'](?:e\.exports=)?(7\d{15})["\']'
    )
    _DOC_ID_REVERSE_RE = re.compile(
        r'["\'](?:e\.exports=)?(7\d{15})["\']'
        r'[^"]{0,200}'
        r'CometMarketplaceSearchContentContainerQuery'
    )

    def _discover_doc_id(self) -> Optional[str]:
        """Best-effort auto-discovery of the current ``doc_id``.

        Loads the marketplace page, finds JS bundle URLs, fetches a few of
        the largest ones, and scans for a doc_id near the query name.
        Returns the discovered doc_id or ``None``.  Never raises.
        """
        try:
            log.info("facebook: attempting doc_id auto-discovery")
            resp = self.http.get(
                "https://www.facebook.com/marketplace/",
                headers=_FB_PAGE_HEADERS,
            )
            html = resp.text

            # Collect JS bundle URLs.
            bundle_urls = self._JS_BUNDLE_RE.findall(html)
            if not bundle_urls:
                log.debug("facebook: no JS bundles found for doc_id discovery")
                return None

            # Try the last few bundles (usually the largest / app bundles).
            for url in bundle_urls[-3:]:
                try:
                    js_resp = self.http.get(url, headers=_FB_PAGE_HEADERS)
                except Exception:
                    continue
                js_text = js_resp.text
                match = self._DOC_ID_RE.search(js_text) or self._DOC_ID_REVERSE_RE.search(js_text)
                if match:
                    doc_id = match.group(1)
                    log.info("facebook: auto-discovered doc_id=%s", doc_id)
                    return doc_id

            log.debug("facebook: doc_id not found in JS bundles")
            return None
        except Exception as exc:
            log.debug("facebook: doc_id auto-discovery failed: %r", exc)
            return None

    @classmethod
    def effective_query(cls, query: dict[str, Any], filters: Filters) -> dict[str, Any]:
        """Add server-side price filters to the GraphQL variables."""
        q = dict(query)
        if filters.min_price is not None and "price_min" not in q:
            q["price_min"] = filters.min_price * 100  # euro-cents
        if filters.max_price is not None and "price_max" not in q:
            q["price_max"] = filters.max_price * 100
        return q

    # ------------------------------------------------------------- token management

    def _ensure_tokens(self, refresh: bool = False) -> str:
        """Return the ``fb_dtsg`` token, fetching it from a Facebook page if needed."""
        with self._lock:
            if self._fb_dtsg is not None and not refresh:
                return self._fb_dtsg
            log.info("facebook: extracting fb_dtsg token")
            try:
                response = self.http.get(FB_HOME, headers=_FB_PAGE_HEADERS)
            except FetchError as exc:
                raise SourceError(f"facebook: could not load {FB_HOME}: {exc}") from exc

            # Check for signs of being logged out before attempting extraction.
            resp_cookies = {}
            if hasattr(response, "cookies"):
                try:
                    resp_cookies = {c.name: c.value for c in response.cookies}
                except Exception:
                    pass
            has_empty_dtsg = bool(_DTSG_EMPTY_PAYLOAD_RE.search(response.text))
            is_logged_out_page = bool(_LOGGED_OUT_TITLE_RE.search(response.text))

            # If the response explicitly removes c_user or if the page looks
            # logged-out with empty DTSG data, raise a clear error.
            if has_empty_dtsg and is_logged_out_page:
                raise SourceError(
                    "facebook: session expired. Facebook returned a logged-out page "
                    "with empty DTSG data. Please update FB_COOKIES with fresh cookies "
                    "from your browser."
                )

            self._fb_dtsg = extract_fb_dtsg(response.text)
            self._lsd = _extract_lsd(response.text)
            log.info("facebook: fb_dtsg token extracted")
            return self._fb_dtsg

    # ------------------------------------------------------------ GraphQL requests

    def _build_variables(self, query: dict[str, Any], cursor: Optional[str] = None) -> dict:
        latitude = float(query.get("latitude", 50.85))
        longitude = float(query.get("longitude", 4.35))
        radius_km = int(query.get("radius_km", 100))
        sort_by = query.get("sort_by", "CREATION_TIME_DESCEND")
        price_min = int(query.get("price_min", 0))
        price_max = int(query.get("price_max", 214748364700))

        browse: dict[str, Any] = {
            "commerce_enable_local_pickup": True,
            "commerce_enable_shipping": False,
            "commerce_search_and_rp_available": True,
            "commerce_search_and_rp_condition": None,
            "commerce_search_and_rp_ctime_days": None,
            "filter_location_latitude": latitude,
            "filter_location_longitude": longitude,
            "filter_radius_km": radius_km,
            "filter_price_lower_bound": price_min,
            "filter_price_upper_bound": price_max,
            "commerce_search_sort_by": sort_by,
        }
        category = query.get("category_id")
        if category:
            browse["commerce_search_and_rp_category_id"] = [category]

        variables: dict[str, Any] = {
            "count": PAGE_SIZE,
            "params": {
                "bqf": {
                    "callsite": "COMMERCE_MKTPLACE_WWW",
                    "query": query.get("search_query", ""),
                },
                "browse_request_params": browse,
                "custom_request_params": {
                    "surface": query.get("surface", "SEARCH"),
                    "search_vertical": query.get("search_vertical", "C2C"),
                },
            },
        }
        if cursor:
            variables["cursor"] = cursor
        return variables

    def _graphql_request(self, query: dict[str, Any], cursor: Optional[str] = None, retry: bool = False) -> dict:
        """Execute a Marketplace search GraphQL request."""
        fb_dtsg = self._ensure_tokens()
        variables = self._build_variables(query, cursor)

        body: dict[str, str] = {
            "fb_dtsg": fb_dtsg,
            "doc_id": self._doc_id,
            "variables": json.dumps(variables),
            "fb_api_req_friendly_name": "CometMarketplaceSearchContentContainerQuery",
        }
        if self._lsd:
            body["lsd"] = self._lsd

        headers = dict(_FB_GRAPHQL_HEADERS)
        if self._lsd:
            headers["x-fb-lsd"] = self._lsd

        try:
            response = self.http.request("POST", GRAPHQL_URL, data=body, headers=headers)
        except FetchError as exc:
            if exc.status in (401, 403):
                self._fb_dtsg = None
                raise SourceError(
                    f"facebook: request failed with HTTP {exc.status}; "
                    "cookies may have expired — update FB_COOKIES"
                ) from exc
            raise

        try:
            data = response.json()
        except ValueError as exc:
            raise SourceError(f"facebook: invalid JSON in GraphQL response: {exc}") from exc

        if isinstance(data, dict) and "errors" in data:
            errors = data["errors"]
            if isinstance(errors, list) and errors:
                msg = errors[0].get("message", str(errors[0])) if isinstance(errors[0], dict) else str(errors[0])
                if any(isinstance(e, dict) and e.get("code") == 1357001 for e in errors):
                    self._fb_dtsg = None
                    raise SourceError(f"facebook: authentication error — update FB_COOKIES: {msg}")

                # Detect doc_id related errors (field_exception, unknown query, etc.)
                # and attempt a single rediscovery before failing.
                is_doc_id_error = any(
                    isinstance(e, dict) and (
                        "field_exception" in str(e).lower()
                        or "unknown query" in str(e).lower()
                        or e.get("code") in (1, 100, 2)
                    )
                    for e in errors
                )
                if is_doc_id_error and not retry:
                    log.info("facebook: doc_id error detected, attempting rediscovery")
                    new_doc_id = self._discover_doc_id()
                    if new_doc_id and new_doc_id != self._doc_id:
                        self._doc_id = new_doc_id
                        return self._graphql_request(query, cursor=cursor, retry=True)

                raise SourceError(
                    f"facebook: GraphQL error: {msg} — The doc_id is likely outdated. "
                    "To fix: open Facebook Marketplace in your browser -> open DevTools "
                    "-> Network tab -> search for 'graphql' -> find a POST request with "
                    "response containing 'marketplace_search' -> copy the doc_id from "
                    "the request payload -> set it as FB_DOC_ID in your .env file."
                )

        return data

    def _parse_response(self, data: dict) -> tuple[list[Listing], bool, Optional[str], int]:
        """Parse a GraphQL response.  Returns ``(listings, has_more, cursor, raw_count)``."""
        try:
            search = data["data"]["marketplace_search"]
            feed = search["feed_units"]
            edges = feed.get("edges") or []
            page_info = feed.get("page_info") or {}
        except (KeyError, TypeError) as exc:
            raise SourceError(f"facebook: unexpected response structure: {exc}") from exc

        listings: list[Listing] = []
        skipped: list[str] = []
        for edge in edges:
            node = edge.get("node") or {}
            typename = node.get("__typename", "")
            if typename and typename != "MarketplaceFeedListingStoryObject":
                continue
            try:
                listings.append(parse_listing(node))
            except Exception as exc:
                listing_data = node.get("listing") or node
                lid = str(listing_data.get("id", "?"))
                skipped.append(lid)
                log.warning("facebook: could not parse listing %s: %r", lid, exc)

        has_more = bool(page_info.get("has_next_page"))
        cursor = page_info.get("end_cursor") if has_more else None
        return listings, has_more, cursor, len(edges)

    # ----------------------------------------------------------------- Source interface

    def fetch_page(self, query: dict[str, Any], page: int, *, audit: bool = False) -> Page:
        key = repr(sorted(query.items()))
        cursor = None if page == 0 else self._cursors.get(key)
        if page > 0 and cursor is None:
            return Page(listings=[], has_more=False)

        try:
            data = self._graphql_request(query, cursor=cursor)
        except FetchError as exc:
            if exc.status in (401, 403):
                self.http.reset_session()
                self._apply_cookies()
                self._fb_dtsg = None
            raise

        listings, has_more, next_cursor, raw_count = self._parse_response(data)
        self._cursors[key] = next_cursor

        return Page(listings=listings, has_more=has_more, raw_count=raw_count)

    def check_listing(self, url: str) -> ListingCheck:
        """Check whether a listing is still online."""
        try:
            response = self.http.get(url, ok_statuses=(200, 302, 404), headers=_FB_PAGE_HEADERS)
        except FetchError:
            return ListingCheck(GONE)
        if response.status_code != 200:
            return ListingCheck(GONE)
        text = response.text.lower()
        if "this listing is no longer available" in text or "this item is sold" in text:
            return ListingCheck(GONE)
        if '"is_pending":true' in text or '"is_sold":true' in text:
            return ListingCheck(RESERVED)
        return ListingCheck(ACTIVE)
