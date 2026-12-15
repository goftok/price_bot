from urllib.parse import parse_qs, urlparse

import pytest

from tests.conftest import FakeHttp, FakeResponse, load_fixture
from price_bot.http import FetchError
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


def test_twodehands_parse_reserved():
    page = load_fixture("twodehands_page.json")
    raw = dict(page["listings"][0])
    assert twodehands.parse_listing(raw, {}).reserved is False
    raw["reserved"] = True  # the seller marked it "gereserveerd"; it stays in the results
    assert twodehands.parse_listing(raw, {}).reserved is True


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
    source = TwoDehands(http)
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
    page_json["totalResultCount"] = len(page_json["listings"])  # the fixture is a trimmed page
    source = TwoDehands(FakeHttp(lambda url: FakeResponse(body=page_json)))
    page = source.fetch_page({}, 0)
    assert len(page.listings) == len(page_json["listings"]) - 1
    assert page.skipped == ["None"]


def test_widen_date_filter_only_touches_today():
    query = {"attributesByKey": ["offeredSince:Vandaag", "other:x"]}
    assert twodehands.widen_date_filter(query)["attributesByKey"] == ["offeredSince:Gisteren", "other:x"]
    assert query["attributesByKey"][0] == "offeredSince:Vandaag"  # not mutated
    assert twodehands.widen_date_filter({"a": 1}) == {"a": 1}


def test_twodehands_audit_crawls_today_or_since_yesterday():
    source = TwoDehands(None)
    query = {"attributesByKey": ["offeredSince:Vandaag"]}
    assert source.audit_queries(query) == [query]
    assert source.audit_queries(query, wide=True)[0]["attributesByKey"] == ["offeredSince:Gisteren"]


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


TODAY_QUERY = {"attributesByKey": ["offeredSince:Vandaag"]}


def test_twodehands_403_starts_a_fresh_session():
    http = FakeHttp(lambda url: FakeResponse(status=403, text="<h2>Request blocked.</h2>"))
    source = TwoDehands(http)
    with pytest.raises(FetchError):
        source.fetch_page(TODAY_QUERY, 0)
    assert http.resets == 1


def test_listings_know_where_they_were_found():
    from price_bot.models import Listing

    props = load_fixture("autoscout24_lst.json")
    source = AutoScout24(FakeHttp(lambda url: FakeResponse(body=props)))
    source._build_id = "b"
    page = source.fetch_page({"sort": "age"}, 1)  # the second page of 20
    assert [item.position for item in page.listings] == [20, 21, 22, 23]
    assert page.listings[1].found_at() == "position 22, page 2"

    raw = load_fixture("twodehands_page.json")
    raw["totalResultCount"] = len(raw["listings"])  # a whole list (the fixture is cut short)
    two = TwoDehands(FakeHttp(lambda url: FakeResponse(body=raw)))
    listings = two.fetch_page({"l1CategoryId": "91"}, 0).listings
    assert [item.position for item in listings] == list(range(len(listings)))
    assert listings[3].found_at() == "position 4, page 1"
    assert Listing("2dehands", "m1", "u", "t").found_at() == "position unknown"
    assert Listing.from_dict(listings[3].to_dict()).position == 3  # kept with the stored listing
