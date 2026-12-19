import json

import pytest

from price_bot.sellers import (
    BOUGHT, CAR, CAR_BUYING, OTHER, PART, SOLD, UNKNOWN, ListingPage, kind_of_category, kind_of_name,
    parse_listing_page, parse_profile, parse_reviews, same_item, seller_signals,
)
from price_bot.store import ACTIVE, GONE, RESERVED

NOW = 1_797_700_000.0  # 2026-12-19


def config_page(listing: dict, extra: str = "") -> str:
    return f"<html>{extra}<script>window.__CONFIG__ = {json.dumps({'listing': listing})};</script></html>"


ONLINE = {
    "itemId": "m2478555481",
    "title": "Fiat 500 1.2",
    "priceInfo": {"priceCents": 350000, "priceType": "FIXED"},
    "category": {"id": 111, "name": "Fiat", "fullName": "Fiat", "parentId": 91, "parentName": "Auto's"},
    "seller": {"id": 52395713, "name": "Jajacucu21", "sellerType": "CONSUMER", "location": {"cityName": "Cuesmes"}},
    "stats": {"favoritedCount": 2, "viewCount": 28, "since": "2026-12-19T10:40:30Z"},
    "isReserved": False,
}


def test_an_online_listing_page():
    page = parse_listing_page("m2478555481", 200, config_page(ONLINE), "https://www.2dehands.be/v/auto-s/fiat/x")
    assert (page.state, page.title, page.price_eur, page.kind) == (ACTIVE, "Fiat 500 1.2", 3500.0, CAR)
    assert (page.category, page.top_category, page.top_category_id) == ("Fiat", "Auto's", 91)
    seller = (page.seller_id, page.seller_name, page.seller_type, page.city)
    assert seller == ("52395713", "Jajacucu21", "CONSUMER", "Cuesmes")
    assert (page.views, page.saves, page.published_at) == (28, 2, 1797676830.0)
    reserved = parse_listing_page("m1", 200, config_page({**ONLINE, "isReserved": True}))
    assert reserved.state == RESERVED


def test_a_removed_listing_still_names_its_seller_and_category():
    removed = {
        "itemId": "m2441429553", "title": "3 chaises de bar", "priceInfo": {"priceCents": 1000, "priceType": "FIXED"},
        "category": {"id": 2128, "name": "Barkrukken", "parentId": 504, "parentName": "Huis en Inrichting"},
        "seller": {"id": 52395713, "name": "Jajacucu21", "sellerType": "CONSUMER"}, "location": {"cityName": "Cuesmes"},
    }
    page = parse_listing_page("m2441429553", 410, config_page(removed))
    assert (page.state, page.seller_id, page.kind, page.top_category, page.city) == (
        GONE, "52395713", OTHER, "Huis en Inrichting", "Cuesmes")
    # An older removed page: only the link to the profile
    link = '<a class="ExpiredListingContent-module-sellerName" href="/u/jajacucu21/52395713/">Jajacucu21</a>'
    page = parse_listing_page("m1", 410, config_page({"title": "x"}, extra=link))
    assert (page.state, page.seller_id) == (GONE, "52395713")
    assert parse_listing_page("m1", 404, "").state == UNKNOWN


@pytest.mark.parametrize("name, kind", [
    ("Ford", CAR),
    ("Bestelwagens en Lichte vracht", CAR),
    ("Banden en Velgen", PART),
    ("Auto Inkoop", CAR_BUYING),
    ("Ongevalwagens", CAR),
    ("BMW", "car or motorbike"),
    ("Mobiele telefoons | Apple iPhone", OTHER),
    ("Kasten |Televisiemeubels", OTHER),
    (None, OTHER),
])
def test_review_categories_by_name(name, kind):
    assert kind_of_name(name) == kind


def test_listing_categories_by_id():
    assert kind_of_category(91, 111) == CAR
    assert kind_of_category(48, None) == "car accessory"
    assert kind_of_category(504, 2128) == OTHER


def profile_page(listings, categories, reviews=None, **seller) -> str:
    data = {"props": {
        "seller": {"id": 52395713, "name": "Jajacucu21", "registrationDate": "2024-08-16T15:20:24Z",
                   "periodSinceRegistrationDate": "2 jaar", "reviews": reviews or [],
                   "dsaInformation": {"approved": False},
                   "businessFeatures": [], "brands": [], "workshopServices": [], **seller},
        "pageProps": {"searchRequestAndResponse": {
            "totalResultCount": len(listings),
            "listings": listings,
            "facets": [{"key": "PriceCents"}, {"key": "RelevantCategories", "categories": categories}],
        }},
    }}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'


def item(listing_id, title, top, sub, price=100000):
    return {"itemId": listing_id, "title": title, "l1CategoryId": top, "categoryId": sub,
            "priceInfo": {"priceCents": price}, "vipUrl": f"/v/x/y/{listing_id}-slug"}


CATEGORIES = [
    {"id": 91, "label": "Auto's", "parentId": None},
    {"id": 111, "label": "Fiat", "parentId": 91, "histogramCount": 2},
    {"id": 2600, "label": "Auto-onderdelen", "parentId": None},
    {"id": 2635, "label": "Banden en Velgen", "parentId": 2600, "histogramCount": 1},
    {"id": 504, "label": "Huis en Inrichting", "parentId": None},
    {"id": 1940, "label": "Fauteuils", "parentId": 504, "histogramCount": 3},
]


def test_a_profile_counts_every_listing_by_category():
    listings = [item("m3", "Fiat 500 1.2 benzine 2012", 91, 111), item("m2", "Fiat 500 1.2 benzine 2012!", 91, 111),
                item("m1", "Velgen 15 inch", 2600, 2635)]
    summary = [{"numberOfReviews": 3, "rating": 5, "reviewSystem": "INTERNAL_REVIEWS"}]
    profile = parse_profile(profile_page(listings, CATEGORIES, summary))
    assert (profile.seller_id, profile.registered, profile.reviews, profile.rating) == ("52395713", "2024-08-16", 3, 5)
    assert profile.listings_by_kind == {CAR: 2, PART: 1, OTHER: 3}
    assert profile.listings_by_category["Auto's / Fiat"] == 2
    assert [i.url for i in profile.listings][0] == "https://www.2dehands.be/v/x/y/m3-slug"
    assert not profile.dsa_trader and not profile.business
    trader = parse_profile(profile_page([], [], dsaInformation={"approved": True}, brands=["Fiat"]))
    assert trader.dsa_trader and trader.business
    assert parse_profile("<html></html>") is None


REVIEWS = {
    "reviewee": {"id": 27347050},
    "summary": {"numberOfReviews": 3},
    "reviews": [
        {"direction": "B2S", "creationDate": "2026-11-26T09:38:07", "score": 5, "itemId": "m2441429553",
         "reviewer": {"nickname": "Alain"},
         "advertisement": {"id": "m2441429553", "title": "Ford Focus", "categoryName": "Ford"}},
        {"direction": "S2B", "creationDate": "2024-03-03T17:05:24", "score": 4, "itemId": "m2088344779",
         "reviewer": {"nickname": "Cazzie"},
         "advertisement": {"id": "m2088344779", "title": "Velgen", "categoryName": "Banden en Velgen"}},
        {"direction": "B2S", "creationDate": "2018-01-09T10:00:00", "score": 5, "reviewer": {"nickname": "Rog."},
         "content": {"content": "Correct persoon.", "subject": ""}},
    ],
}


def test_reviews_say_what_the_seller_sold_and_bought():
    page = parse_reviews(f"<script>window.__ENV_CONFIG__ = {json.dumps(REVIEWS)};</script>")
    assert page.total == 3
    assert [(r.role, r.kind, r.date, r.by) for r in page.reviews] == [
        (SOLD, CAR, "2026-11-26", "Alain"),
        (BOUGHT, PART, "2024-03-03", "Cazzie"),
        (SOLD, UNKNOWN, "2018-01-09", "Rog."),
    ]
    assert page.reviews[2].text == "Correct persoon."
    assert parse_reviews("<html></html>") is None


def test_same_car_put_online_again():
    assert same_item("OPEL CORSA 1.3 DIESEL AIRCO - 2008 - 75.000KM", "Opel Corsa 1.3 diesel airco 2008 75.000km")
    assert not same_item("Opel Corsa 1.3 diesel 2008", "BMW 320d touring 2015")
    assert not same_item("Golf", "Golf")  # one word says too little


def test_signals_leave_out_the_listing_itself_and_the_same_car_put_online_again():
    listings = [item("m3", "Fiat 500 1.2 benzine 2012", 91, 111), item("m2", "Fiat 500 1.2 benzine 2012!", 91, 111),
                item("m1", "Velgen 15 inch", 2600, 2635)]
    profile = parse_profile(profile_page(listings, CATEGORIES))
    reviews = parse_reviews(f"<script>window.__ENV_CONFIG__ = {json.dumps(REVIEWS)};</script>")
    this = ListingPage("m2", GONE, title="Fiat 500 1.2 benzine 2012", price_eur=1000.0, category_id=111, kind=CAR)
    signals = seller_signals(profile, reviews, this, now=NOW)
    assert signals["relisted"] == ["m3"]
    assert signals["other_car_listings"] == 0  # m2 is this one, m3 the same car again
    assert (signals["cars_sold"], signals["cars_bought"], signals["sold"], signals["bought"]) == (1, 0, 2, 1)
    assert (signals["part_listings"], signals["account_years"], signals["first_review"]) == (1, 2.3, "2018-01-09")
    elsewhere = ListingPage("m9", GONE, title="BMW 320d touring 2015", price_eur=8000.0, category_id=96, kind=CAR)
    assert seller_signals(profile, None, elsewhere, now=NOW)["other_car_listings"] == 2
    # Put online again with other words, but the same brand and price
    reworded = ListingPage("m9", GONE, title="Moet weg: 500 in topstaat", price_eur=990.0, category_id=111, kind=CAR)
    assert sorted(seller_signals(profile, None, reworded, now=NOW)["relisted"]) == ["m2", "m3"]
    shorter = ListingPage("m9", GONE, title="Fiat 500 1.2 benzine", price_eur=None, category_id=111, kind=CAR)
    assert sorted(seller_signals(profile, None, shorter, now=NOW)["relisted"]) == ["m2", "m3"]
    other_brand = ListingPage("m9", GONE, title="Fiat 500 1.2 benzine", price_eur=None, category_id=96, kind=CAR)
    assert sorted(seller_signals(profile, None, other_brand, now=NOW)["relisted"]) == ["m2", "m3"]  # the title alone
