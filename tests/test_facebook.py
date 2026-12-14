"""Facebook Marketplace source: parsing, cookie handling, and fetch_page."""

from __future__ import annotations

import json
from typing import Any, Optional

import pytest

from price_bot.http import FetchError
from price_bot.sources.base import SourceError
from price_bot.sources.facebook import (
    Facebook,
    _extract_make,
    _parse_price,
    extract_fb_dtsg,
    parse_cookies,
    parse_listing,
)


# ------------------------------------------------------------------------------- fixtures

SAMPLE_LISTING_NODE = {
    "__typename": "MarketplaceFeedListingStoryObject",
    "listing": {
        "id": "9876543210",
        "marketplace_listing_title": "BMW 320d 2019 - 85000 km - Diesel - Automatic",
        "listing_price": {"formatted_amount": "€8,500", "amount": "8500", "currency": "EUR"},
        "primary_listing_photo": {"image": {"uri": "https://scontent.fbru1-1.fna.fbcdn.net/v/photo.jpg"}},
        "location": {
            "reverse_geocode": {"city_page": {"display_name": "Brussels"}},
            "latitude": 50.8503,
            "longitude": 4.3517,
        },
        "marketplace_listing_seller": {"id": "seller999", "name": "Jan Peeters"},
        "is_pending": False,
        "is_live": True,
    },
}

SAMPLE_GRAPHQL_RESPONSE = {
    "data": {
        "marketplace_search": {
            "feed_units": {
                "edges": [
                    {"node": SAMPLE_LISTING_NODE},
                    {
                        "node": {
                            "__typename": "MarketplaceFeedListingStoryObject",
                            "listing": {
                                "id": "1111111111",
                                "marketplace_listing_title": "Peugeot 208 2020",
                                "listing_price": {"formatted_amount": "€6.900", "amount": "6900"},
                                "primary_listing_photo": {"image": {"uri": "https://example.com/photo2.jpg"}},
                                "location": {
                                    "reverse_geocode": {"city_page": {"display_name": "Leuven"}},
                                    "latitude": 50.8798,
                                    "longitude": 4.7005,
                                },
                                "marketplace_listing_seller": {"id": "seller888", "name": "Marie Dupont"},
                                "is_pending": True,
                            },
                        }
                    },
                    # Sponsored node — should be skipped
                    {"node": {"__typename": "MarketplaceFeedSponsoredStoryObject", "id": "ad-1"}},
                ],
                "page_info": {"has_next_page": True, "end_cursor": "cursor_abc123"},
            }
        }
    }
}

SAMPLE_FB_DTSG_HTML = """
<html><head><script>
requireLazy(["DTSGInitialData"],[],{"token":"AQxLZB1ktest123"});
</script></head><body></body></html>
"""

SAMPLE_FB_DTSG_HTML_ALT = """
<html><head><script>
"DTSGInitialData":{"token":"AQxLZalttoken456"}
</script></head><body></body></html>
"""

SAMPLE_FB_DTSG_HTML_FORM = """
<html><body><form>
<input type="hidden" name="fb_dtsg" value="AQxLZformtoken789">
</form></body></html>
"""


# --------------------------------------------------------------------------- cookie parsing


class TestParseCookies:
    def test_json_array(self):
        raw = json.dumps([
            {"name": "c_user", "value": "12345"},
            {"name": "xs", "value": "abc:def"},
        ])
        assert parse_cookies(raw) == {"c_user": "12345", "xs": "abc:def"}

    def test_semicolon_format(self):
        assert parse_cookies("c_user=12345; xs=abc:def") == {"c_user": "12345", "xs": "abc:def"}

    def test_empty(self):
        assert parse_cookies("") == {}
        assert parse_cookies("  ") == {}

    def test_invalid_json(self):
        with pytest.raises(SourceError, match="not valid JSON"):
            parse_cookies("[invalid")

    def test_mixed_entries(self):
        raw = json.dumps([
            {"name": "c_user", "value": "12345"},
            {"bad": "entry"},  # no "name" key
            "not a dict",
        ])
        assert parse_cookies(raw) == {"c_user": "12345"}


# -------------------------------------------------------------------------- fb_dtsg extraction


class TestExtractFbDtsg:
    def test_requirelazy_format(self):
        assert extract_fb_dtsg(SAMPLE_FB_DTSG_HTML) == "AQxLZB1ktest123"

    def test_initial_data_format(self):
        assert extract_fb_dtsg(SAMPLE_FB_DTSG_HTML_ALT) == "AQxLZalttoken456"

    def test_form_format(self):
        assert extract_fb_dtsg(SAMPLE_FB_DTSG_HTML_FORM) == "AQxLZformtoken789"

    def test_missing_raises(self):
        with pytest.raises(SourceError, match="could not find fb_dtsg"):
            extract_fb_dtsg("<html><body>no token here</body></html>")


# ---------------------------------------------------------------------------- make extraction


class TestExtractMake:
    def test_bmw(self):
        assert _extract_make("BMW 320d 2019") == "Bmw"

    def test_peugeot(self):
        assert _extract_make("Peugeot 208 2020 essence") == "Peugeot"

    def test_vw_normalises(self):
        assert _extract_make("VW Golf 7 2018") == "Volkswagen"

    def test_citroen_accent(self):
        assert _extract_make("Citroen C3 2021") == "Citroën"

    def test_land_rover(self):
        assert _extract_make("Land Rover Discovery 2017") == "Land Rover"

    def test_no_make(self):
        assert _extract_make("Voiture occasion 2019") is None


# ---------------------------------------------------------------------------- price parsing


class TestParsePrice:
    def test_amount_field(self):
        assert _parse_price({"amount": "8500"}) == 8500

    def test_formatted_amount(self):
        assert _parse_price({"formatted_amount": "€8,500"}) == 8500

    def test_european_format(self):
        assert _parse_price({"formatted_amount": "€8.500"}) == 8500

    def test_no_price(self):
        assert _parse_price({}) is None

    def test_free(self):
        assert _parse_price({"formatted_amount": "Free"}) is None


# ------------------------------------------------------------------------- listing parsing


class TestParseListing:
    def test_basic_fields(self):
        listing = parse_listing(SAMPLE_LISTING_NODE)
        assert listing.source == "facebook"
        assert listing.id == "9876543210"
        assert listing.title == "BMW 320d 2019 - 85000 km - Diesel - Automatic"
        assert listing.price_eur == 8500
        assert listing.url == "https://www.facebook.com/marketplace/item/9876543210/"

    def test_location(self):
        listing = parse_listing(SAMPLE_LISTING_NODE)
        assert listing.city == "Brussels"
        assert listing.country == "BE"
        assert listing.lat == pytest.approx(50.8503)
        assert listing.lon == pytest.approx(4.3517)

    def test_image_and_seller(self):
        listing = parse_listing(SAMPLE_LISTING_NODE)
        assert listing.image_url == "https://scontent.fbru1-1.fna.fbcdn.net/v/photo.jpg"
        assert listing.seller_id == "seller999"
        assert listing.seller_name == "Jan Peeters"

    def test_make_extracted(self):
        listing = parse_listing(SAMPLE_LISTING_NODE)
        assert listing.make == "Bmw"
        assert listing.make_slug == "bmw"

    def test_heuristics_year(self):
        listing = parse_listing(SAMPLE_LISTING_NODE)
        assert listing.year == 2019
        assert listing.year_guessed is True

    def test_heuristics_mileage(self):
        listing = parse_listing(SAMPLE_LISTING_NODE)
        assert listing.mileage_km == 85000
        assert listing.mileage_guessed is True

    def test_heuristics_fuel(self):
        listing = parse_listing(SAMPLE_LISTING_NODE)
        assert listing.fuel == "Diesel"
        assert listing.fuel_guessed is True

    def test_heuristics_gearbox(self):
        listing = parse_listing(SAMPLE_LISTING_NODE)
        assert listing.transmission == "automatic"
        assert listing.transmission_guessed is True

    def test_pending_is_reserved(self):
        node = {
            "__typename": "MarketplaceFeedListingStoryObject",
            "listing": {
                "id": "1111111111",
                "marketplace_listing_title": "Peugeot 208 2020",
                "listing_price": {"amount": "6900"},
                "is_pending": True,
            },
        }
        listing = parse_listing(node)
        assert listing.reserved is True

    def test_missing_optional_fields(self):
        """A listing with minimal data should still parse."""
        node = {"listing": {"id": "minimal-1", "marketplace_listing_title": "Some car"}}
        listing = parse_listing(node)
        assert listing.id == "minimal-1"
        assert listing.title == "Some car"
        assert listing.price_eur is None
        assert listing.city is None
        assert listing.image_url is None


# -------------------------------------------------------------------- FakeHttp for Facebook


class FakeResponse:
    def __init__(self, status: int = 200, body: Any = None, text: Optional[str] = None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    """Stand-in for requests.Session with a cookie jar."""

    class CookieJar(dict):
        def set(self, name: str, value: str, domain: str = "") -> None:
            self[name] = value

    def __init__(self):
        self.cookies = self.CookieJar()


class FacebookFakeHttp:
    """Stands in for HttpClient: routes GET and POST to handlers."""

    def __init__(
        self,
        graphql_response: Any = None,
        dtsg_html: str = SAMPLE_FB_DTSG_HTML,
        check_response: Optional[FakeResponse] = None,
    ):
        self._graphql_response = graphql_response or SAMPLE_GRAPHQL_RESPONSE
        self._dtsg_html = dtsg_html
        self._check_response = check_response
        self.session = FakeSession()
        self.calls: list[tuple[str, str]] = []
        self.post_data: list[dict] = []
        self.resets = 0

    def request(self, method: str, url: str, *, ok_statuses: tuple[int, ...] = (200,), **kwargs: Any) -> FakeResponse:
        self.calls.append((method, url))
        if method == "POST" and "graphql" in url:
            self.post_data.append(kwargs.get("data", {}))
            return FakeResponse(body=self._graphql_response)
        # Listing check
        if self._check_response is not None:
            resp = self._check_response
            if resp.status_code not in ok_statuses:
                raise FetchError(f"HTTP {resp.status_code}", resp.status_code)
            return resp
        return FakeResponse(text=self._dtsg_html)

    def get(self, url: str, *, ok_statuses: tuple[int, ...] = (200,), **kwargs: Any) -> FakeResponse:
        return self.request("GET", url, ok_statuses=ok_statuses, **kwargs)

    def get_json(self, url: str, **kwargs: Any) -> Any:
        return self.get(url, **kwargs).json()

    def reset_session(self) -> None:
        self.resets += 1


# ----------------------------------------------------------------------- fetch_page tests


class TestFetchPage:
    QUERY = {"latitude": 50.85, "longitude": 4.35, "radius_km": 100}

    def _make_source(self, http: FacebookFakeHttp) -> Facebook:
        source = Facebook.__new__(Facebook)
        source.http = http
        source._fb_dtsg = None
        source._lsd = None
        source._lock = __import__("threading").Lock()
        source._cursors = {}
        source._doc_id = "test-doc-id"
        return source

    def test_first_page(self):
        http = FacebookFakeHttp()
        source = self._make_source(http)
        page = source.fetch_page(self.QUERY, 0)

        # 3 edges, but 1 is sponsored -> 2 listings
        assert len(page.listings) == 2
        assert page.has_more is True
        assert page.listings[0].id == "9876543210"
        assert page.listings[1].id == "1111111111"

    def test_fb_dtsg_extracted(self):
        http = FacebookFakeHttp()
        source = self._make_source(http)
        source.fetch_page(self.QUERY, 0)

        assert source._fb_dtsg == "AQxLZB1ktest123"
        # GET to facebook.com (fb_dtsg) + POST to graphql
        methods = [method for method, _ in http.calls]
        assert methods == ["GET", "POST"]

    def test_fb_dtsg_cached(self):
        http = FacebookFakeHttp()
        source = self._make_source(http)
        source._fb_dtsg = "cached-token"
        source.fetch_page(self.QUERY, 0)

        # Only the POST, no GET to refresh fb_dtsg
        assert len(http.calls) == 1
        assert http.calls[0][0] == "POST"

    def test_cursor_pagination(self):
        http = FacebookFakeHttp()
        source = self._make_source(http)
        page0 = source.fetch_page(self.QUERY, 0)
        assert page0.has_more is True

        # Page 1 should use the cursor from page 0
        source.fetch_page(self.QUERY, 1)
        assert len(http.post_data) == 2
        variables_1 = json.loads(http.post_data[1]["variables"])
        assert variables_1.get("cursor") == "cursor_abc123"

    def test_page_without_cursor_returns_empty(self):
        http = FacebookFakeHttp()
        source = self._make_source(http)
        # Skip page 0, go straight to page 1 — no cursor available
        page = source.fetch_page(self.QUERY, 1)
        assert page.listings == []
        assert page.has_more is False

    def test_graphql_error_raises(self):
        error_response = {
            "errors": [{"message": "Some GraphQL error", "code": 0}],
        }
        http = FacebookFakeHttp(graphql_response=error_response)
        source = self._make_source(http)
        source._fb_dtsg = "valid-token"
        with pytest.raises(SourceError, match="GraphQL error"):
            source.fetch_page(self.QUERY, 0)

    def test_auth_error_clears_dtsg(self):
        error_response = {
            "errors": [{"message": "Login required", "code": 1357001}],
        }
        http = FacebookFakeHttp(graphql_response=error_response)
        source = self._make_source(http)
        source._fb_dtsg = "stale-token"
        with pytest.raises(SourceError, match="authentication error"):
            source.fetch_page(self.QUERY, 0)
        assert source._fb_dtsg is None

    def test_price_filter_in_variables(self):
        http = FacebookFakeHttp()
        source = self._make_source(http)
        query_with_price = {**self.QUERY, "price_min": 100000, "price_max": 1000000}
        source.fetch_page(query_with_price, 0)

        variables = json.loads(http.post_data[0]["variables"])
        browse = variables["params"]["browse_request_params"]
        assert browse["filter_price_lower_bound"] == 100000
        assert browse["filter_price_upper_bound"] == 1000000

    def test_last_page_no_cursor(self):
        response = {
            "data": {
                "marketplace_search": {
                    "feed_units": {
                        "edges": [{"node": SAMPLE_LISTING_NODE}],
                        "page_info": {"has_next_page": False},
                    }
                }
            }
        }
        http = FacebookFakeHttp(graphql_response=response)
        source = self._make_source(http)
        page = source.fetch_page(self.QUERY, 0)
        assert page.has_more is False
        assert len(page.listings) == 1


# --------------------------------------------------------------------- effective_query test


def test_effective_query_adds_price_filters():
    from price_bot.models import Filters

    query = {"latitude": 50.85, "longitude": 4.35}
    filters = Filters(min_price=5000, max_price=10000)
    result = Facebook.effective_query(query, filters)
    assert result["price_min"] == 500000  # 5000 * 100
    assert result["price_max"] == 1000000  # 10000 * 100
    assert result["latitude"] == 50.85  # original keys preserved


def test_effective_query_does_not_overwrite_explicit():
    from price_bot.models import Filters

    query = {"price_min": 999}
    result = Facebook.effective_query(query, Filters(min_price=5000))
    assert result["price_min"] == 999  # not overwritten


# --------------------------------------------------------------------- check_listing tests


class TestCheckListing:
    def _make_source(self, check_response: FakeResponse) -> Facebook:
        http = FacebookFakeHttp(check_response=check_response)
        source = Facebook.__new__(Facebook)
        source.http = http
        source._fb_dtsg = None
        source._lsd = None
        source._lock = __import__("threading").Lock()
        source._cursors = {}
        source._doc_id = "test-doc-id"
        return source

    def test_active(self):
        source = self._make_source(FakeResponse(200, text="<html>listing page</html>"))
        from price_bot.store import ACTIVE

        assert source.check_listing("https://www.facebook.com/marketplace/item/123/").state == ACTIVE

    def test_gone_404(self):
        source = self._make_source(FakeResponse(404))
        from price_bot.store import GONE

        assert source.check_listing("https://www.facebook.com/marketplace/item/123/").state == GONE

    def test_gone_text(self):
        source = self._make_source(FakeResponse(200, text="This listing is no longer available"))
        from price_bot.store import GONE

        assert source.check_listing("https://www.facebook.com/marketplace/item/123/").state == GONE

    def test_reserved_pending(self):
        source = self._make_source(FakeResponse(200, text='"is_pending":true some content'))
        from price_bot.store import RESERVED

        assert source.check_listing("https://www.facebook.com/marketplace/item/123/").state == RESERVED
