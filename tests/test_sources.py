import datetime as dt
from urllib.parse import parse_qs, urlparse

import pytest

from tests.conftest import FakeHttp, FakeResponse, load_fixture
from price_bot.models import Filters
from price_bot.sources import autoscout24, twodehands
from price_bot.sources.autoscout24 import AutoScout24
from price_bot.sources.base import SourceError
from price_bot.sources.twodehands import TwoDehands

# ------------------------------------------------------------------ 2dehands


def test_twodehands_build_url_pages_by_30():
    url = twodehands.build_url({"attributesById": ["10898"], "l1CategoryId": "91"}, offset=60)
    qs = parse_qs(urlparse(url).query)
    assert urlparse(url).path == "/lrp/api/search"
    assert qs["attributesById[]"] == ["10898"]
    assert qs["limit"] == ["30"] and qs["offset"] == ["60"]


def test_twodehands_parse_listing_fields():
    page = load_fixture("twodehands_page.json")
    cats = {c["id"]: c for c in page["searchCategoryOptions"]}
    by_id = {raw["itemId"]: twodehands.parse_listing(raw, cats) for raw in page["listings"]}

    promoted = by_id["m2473067290"]
    assert promoted.promoted is True
    assert promoted.sort_key == 2473067290

    bid = by_id["m2473215214"]  # "Bieden" listing without a price
    assert bid.price_type == "FAST_BID" and bid.price_eur == 0
    assert bid.promoted is False

    bmw = by_id["m2473212324"]
    assert bmw.make == "BMW" and bmw.make_slug == "bmw"
    assert bmw.url.startswith("https://www.2dehands.be/v/auto-s/bmw/m2473212324")
    assert bmw.year == 2018 and bmw.year_guessed is False
    assert bmw.mileage_km == 112700
    assert bmw.transmission == "manual"
    assert bmw.image_url.startswith("https://images.2dehands.com/")
    assert bmw.lat and bmw.lon

    van = by_id["m2473210405"]  # vans sit in the cars category without a real make
    assert van.make_slug == "bestelwagens-en-lichte-vracht"


def test_twodehands_parse_guesses_missing_attributes():
    raw = {
        "itemId": "m1",
        "title": "Golf 7 automaat",
        "categorySpecificDescription": "bouwjaar 2016, 145.000 km, diesel",
        "priceInfo": {"priceCents": 990000, "priceType": "FIXED"},
        "vipUrl": "/v/auto-s/volkswagen/m1-golf",
        "attributes": [],
    }
    listing = twodehands.parse_listing(raw)
    assert (listing.year, listing.year_guessed) == (2016, True)
    assert (listing.mileage_km, listing.mileage_guessed) == (145000, True)
    assert (listing.transmission, listing.transmission_guessed) == ("automatic", True)
    assert (listing.fuel, listing.fuel_guessed) == ("Diesel", True)
    assert listing.make_slug == "volkswagen"


def test_twodehands_fetch_page_and_has_more():
    page_json = load_fixture("twodehands_page.json")
    page_json["listings"] = page_json["listings"] * 4  # 36 >= 30 → a full page
    http = FakeHttp(lambda url: FakeResponse(body=page_json))
    source = TwoDehands(http, widen_at_midnight=False)
    page = source.fetch_page({"l1CategoryId": "91"}, 0)
    assert page.has_more is True
    assert page.listings[0].make  # category names picked up from the response
    page_json["maxAllowedPageNumber"] = 1
    assert source.fetch_page({"l1CategoryId": "91"}, 0).has_more is False


def test_twodehands_rejects_unexpected_shape():
    source = TwoDehands(FakeHttp(lambda url: FakeResponse(body={"error": "nope"})))
    with pytest.raises(SourceError):
        source.fetch_page({}, 0)


def test_twodehands_bad_listing_does_not_hide_others():
    page_json = load_fixture("twodehands_page.json")
    page_json["listings"].append({"no": "itemId"})
    source = TwoDehands(FakeHttp(lambda url: FakeResponse(body=page_json)), widen_at_midnight=False)
    page = source.fetch_page({}, 0)
    assert len(page.listings) == len(page_json["listings"]) - 1
    assert page.skipped == ["None"]


@pytest.mark.parametrize(
    "hour,minute,expected",
    [(23, 39, False), (23, 45, True), (0, 10, True), (0, 39, True), (0, 41, False), (12, 0, False)],
)
def test_midnight_window(hour, minute, expected):
    now = dt.datetime(2026, 12, 3, hour, minute, tzinfo=twodehands.BRUSSELS)
    assert twodehands.in_midnight_window(now) is expected


def test_widen_date_filter_only_touches_today():
    query = {"attributesByKey": ["offeredSince:Vandaag", "other:x"]}
    assert twodehands.widen_date_filter(query)["attributesByKey"] == ["offeredSince:Gisteren", "other:x"]
    assert query["attributesByKey"][0] == "offeredSince:Vandaag"  # not mutated
    assert twodehands.widen_date_filter({"a": 1}) == {"a": 1}


def test_twodehands_audit_queries_add_price_bands():
    source = TwoDehands(None)
    queries = source.audit_queries(
        {"attributesByKey": ["offeredSince:Vandaag"]},
        [Filters(max_price=12000), Filters(min_price=12000, max_price=30000)],
    )
    assert queries[0]["attributesByKey"] == ["offeredSince:Gisteren"]
    assert queries[1]["attributeRanges"] == ["PriceCents:null:1200000"]
    assert queries[2]["attributeRanges"] == ["PriceCents:1200000:3000000"]


# ---------------------------------------------------------------- AutoScout24

SEARCH_HTML = (
    '<html><script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":%s},"buildId":"%s"}</script></html>'
)


def test_autoscout_parse_listing():
    raw = load_fixture("autoscout24_lst.json")["pageProps"]["listings"][2]
    listing = autoscout24.parse_listing(raw)
    assert listing.make == "Mercedes-Benz" and listing.make_slug == "mercedes-benz"
    assert listing.model == "B 180" and listing.model_group == "B-Class"
    assert listing.title.startswith("Mercedes-Benz B 180")
    assert listing.price_eur == 2850
    assert listing.year == 2012 and listing.mileage_km == 34000
    assert listing.transmission == "automatic"
    assert listing.url.startswith("https://www.autoscout24.com/offers/")
    assert listing.image_url.endswith("/1280x960.jpg")  # not webp
    assert listing.promoted is False


def test_autoscout_effective_query_filters_price_on_server():
    q = AutoScout24.effective_query({"sort": "age"}, Filters(min_price=12000, max_price=30000))
    assert q == {"sort": "age", "pricefrom": "12000", "priceto": "30000"}
    assert AutoScout24.effective_query({"sort": "age"}, Filters()) == {"sort": "age"}


def test_autoscout_build_id_extraction():
    assert (
        autoscout24.extract_build_id('..."buildId":"as24-search-funnel_main-20261203181847",...')
        == "as24-search-funnel_main-20261203181847"
    )
    with pytest.raises(SourceError):
        autoscout24.extract_build_id("<html></html>")


def test_autoscout_refreshes_build_id_on_404():
    props = load_fixture("autoscout24_lst.json")
    build = {"id": "old"}

    def handler(url):
        if url.startswith(autoscout24.SEARCH_PAGE_URL):
            build["id"] = "new"
            return FakeResponse(text=SEARCH_HTML % ("{}", "new"))
        if "/_next/data/new/" in url:
            return FakeResponse(body=props)
        return FakeResponse(status=404, text="gone")

    http = FakeHttp(handler)
    source = AutoScout24(http)
    source._build_id = "old"
    page = source.fetch_page({"sort": "age"}, 0)
    assert len(page.listings) == 4
    assert page.has_more is False  # 4 < page size
    assert any("/_next/data/old/" in c for c in http.calls)
    qs = parse_qs(urlparse(http.calls[-1]).query)
    assert qs["page"] == ["1"] and qs["size"] == ["20"]


def test_autoscout_falls_back_to_html_page():
    props = load_fixture("autoscout24_lst.json")["pageProps"]
    import json

    def handler(url):
        if "/_next/data/" in url:
            return FakeResponse(status=500, text="boom")
        return FakeResponse(text=SEARCH_HTML % (json.dumps(props), "bid-1"))

    source = AutoScout24(FakeHttp(handler))
    page = source.fetch_page({"sort": "age"}, 0)
    assert [item.make for item in page.listings] == ["Suzuki", "Volkswagen", "Mercedes-Benz", "Chevrolet"]


def test_twodehands_detects_daily_reset_and_widens():
    page_json = load_fixture("twodehands_page.json")
    seen_queries = []

    def handler(url):
        seen_queries.append(parse_qs(urlparse(url).query)["attributesByKey[]"][0])
        body = dict(page_json)
        body["totalResultCount"] = 1500 if len(seen_queries) == 1 else 40  # the "today" list resets
        return FakeResponse(body=body)

    source = TwoDehands(FakeHttp(handler), widen_at_midnight=False)
    query = {"attributesByKey": ["offeredSince:Vandaag"]}
    source.fetch_page(query, 0)
    source.fetch_page(query, 0)  # drop 1500 → 40 detected: re-fetched with "since yesterday"
    source.fetch_page(query, 0)  # and it stays widened for a while
    assert seen_queries == [
        "offeredSince:Vandaag",
        "offeredSince:Vandaag",
        "offeredSince:Gisteren",
        "offeredSince:Gisteren",
    ]
    source.fetch_page(query, 0, audit=True)  # audits are never altered
    assert seen_queries[-1] == "offeredSince:Vandaag"
