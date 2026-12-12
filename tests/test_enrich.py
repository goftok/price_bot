import json

import pytest

from tests.conftest import FakeHttp, FakeResponse, make_listing
from price_bot.enrich import Enricher, Enrichment
from price_bot.enrich import otomoto as oto
from price_bot.enrich.seller import parse_seller

TAXONOMY = {
    "audi": {
        "a3-sportback": "A3 Sportback",
        "a4-allroad": "A4 Allroad",
        "a4-avant": "A4 Avant",
        "a4-limousine": "A4 Limousine",
        "q5": "Q5",
    },
    "bmw": {"seria-3": "Seria 3", "x5": "X5", "seria-1": "Seria 1"},
    "mercedes-benz": {"klasa-b": "Klasa B", "cla": "CLA", "glc": "GLC"},
    "volkswagen": {"golf": "Golf", "golf-plus": "Golf Plus", "polo": "Polo"},
    "citroen": {"c3": "C3", "c3-aircross": "C3 Aircross"},
    "ford": {"fiesta": "Fiesta", "c-max": "C-MAX"},
}


@pytest.mark.parametrize(
    "make,model,group,expected",
    [
        ("audi", "A4", None, ["a4-allroad", "a4-avant", "a4-limousine"]),  # otomoto splits by body style
        ("bmw", "3 Reeks", None, ["seria-3"]),  # 2dehands
        ("bmw", "320", "3 Series", ["seria-3"]),  # AutoScout24 model group
        ("mercedes-benz", "B 180", "B-Class", ["klasa-b"]),
        ("mercedes-benz", "A-Klasse", None, []),  # not in this small taxonomy
        ("volkswagen", "Golf", None, ["golf"]),  # exact match wins over golf-plus
        ("citroen", "C3 Aircross", "C3 Aircross", ["c3-aircross"]),
        ("ford", "Fiësta", None, ["fiesta"]),
        ("ford", "C-Max", None, ["c-max"]),
        ("volkswagen", "Polo GTI", None, ["polo"]),  # trailing words dropped
    ],
)
def test_model_resolution(make, model, group, expected):
    client = oto.Otomoto(http=None)
    client._taxonomy, client._taxonomy_at = TAXONOMY, 1e18
    resolved = client.resolve(make_listing("x", make_slug=make, model=model, model_group=group))
    assert (resolved[1] if resolved else []) == expected


def test_unknown_make_is_not_looked_up():
    client = oto.Otomoto(http=None)
    client._taxonomy, client._taxonomy_at = TAXONOMY, 1e18
    assert client.resolve(make_listing("x", make_slug="bestelwagens-en-lichte-vracht", model="Transit")) is None


@pytest.mark.parametrize(
    "fuel,expected",
    [
        ("Benzine", "petrol"),
        ("Gasoline", "petrol"),
        ("Diesel", "diesel"),
        ("LPG", "petrol-lpg"),
        ("Elektrisch", "electric"),
        ("Electric", "electric"),
        ("Hybride Elektrisch/Benzine", "hybrid"),
        ("Electric/Gasoline", "hybrid"),
        ("Plug-in hybride", "plugin-hybrid"),
        ("CNG", "petrol-cng"),
        ("Waterstof", None),
        (None, None),
    ],
)
def test_fuel_mapping(fuel, expected):
    assert oto.otomoto_fuel(fuel) == expected


def test_parse_taxonomy():
    html = (
        '{"__typename":"OpenForInputFilterState","filterId":"filter_enum_model","conditions":[{"__typename":'
        '"AdvertSearchFilterStateCondition","filterId":"filter_enum_make","value":"audi","type":"IS"}],"values":'
        '[{"id":"a4-avant","name":"A4 Avant"},{"id":"q5","name":"Q5"}]},'
        '{"__typename":"OpenForInputFilterState","filterId":"filter_enum_model","conditions":[{"__typename":'
        '"AdvertSearchFilterStateCondition","filterId":"filter_enum_make","value":"bmw","type":"IS"}],"values":'
        '[{"id":"x5","name":"X5"}]}'
    ).replace('"', '\\"')
    assert oto.parse_taxonomy(html) == {"audi": {"a4-avant": "A4 Avant", "q5": "Q5"}, "bmw": {"x5": "X5"}}


@pytest.mark.parametrize(
    "price,low,expected",
    [(5000, 8000, "Super Low"), (5000, 5500, "Low"), (5000, 4000, "High"), (100, 5000, None), (5000, 0, None)],
)
def test_price_verdict(price, low, expected):
    assert oto.price_verdict(price, oto.Estimate(None, low, low + 1000, 3)) == expected


def test_estimate_end_to_end_with_fake_otomoto():
    calls = []

    def handler(url):
        calls.append(url)
        if "listingScreen" in url:
            variables = json.loads(__import__("urllib.parse").parse.unquote(url.split("variables=")[1].split("&")[0]))
            names = [f["name"] for f in variables["filters"]]
            assert names.count("filter_enum_model") == 3
            years = {f["name"]: f["value"] for f in variables["filters"] if "year" in f["name"]}
            assert years == {"filter_float_year:from": "2025", "filter_float_year:to": "2027"}  # no 2025 cap
            edges = [{"node": {"id": str(i)}} for i in range(8)]
            return FakeResponse(
                body={"data": {"advertSearch": {"totalCount": 8, "url": "https://oto/x", "edges": edges}}}
            )
        if "getPriceEvaluationData" in url:
            return FakeResponse(body={"data": {"priceEvaluationSingle": {"lower": 44000, "higher": 52800}}})
        raise AssertionError(url)

    client = oto.Otomoto(FakeHttp(handler), pln_per_eur=4.4)
    client._taxonomy, client._taxonomy_at = TAXONOMY, 1e18
    listing = make_listing("x", make_slug="audi", model="A4", year=2026, mileage_km=20000, fuel="Diesel")
    estimate = client.estimate(listing)
    assert (estimate.low_eur, estimate.high_eur, estimate.samples, estimate.url) == (10000, 12000, 5, "https://oto/x")
    n = len(calls)
    assert client.estimate(listing) == estimate and len(calls) == n  # cached


def test_estimate_errors_do_not_escape_enricher():
    enricher = Enricher(otomoto=True, seller=False, budget_s=5)

    def boom(_):
        raise RuntimeError("otomoto changed")

    enricher.otomoto.estimate = boom
    assert enricher.enrich(make_listing("x")).otomoto is None
    enricher.close()


def test_parse_seller_json():
    html = (
        '...,"seller":{"id":28270684,"periodSinceRegistrationDate":"19 jaar","registrationDate":"2007",'
        '"reviews":[{"numberOfReviews":2,"rating":5,"reviewSystem":"INTERNAL_REVIEWS"}],"name":"Levi"},...'
    )
    info = parse_seller(html)
    assert (info.active_for, info.reviews, info.rating) == ("19 jaar", 2, 5)


def test_parse_seller_fallback_and_missing():
    info = parse_seller('<div class="x"><div>16 jaar actief op 2dehands</div></div>')
    assert (info.active_for, info.reviews) == ("16 jaar", 0)
    assert parse_seller("<html>nothing</html>") is None


def test_a_slow_seller_lookup_is_added_with_a_second_edit():
    import threading
    import time as _time

    from price_bot.enrich import Estimate
    from price_bot.enrich.seller import SellerInfo

    enricher = Enricher(otomoto=True, seller=True, budget_s=0.2)
    estimate = Estimate("https://oto/x", 4000, 5000, 6)
    seller = SellerInfo("3 jaar", 2, 5.0)
    enricher.otomoto.estimate = lambda _listing: estimate
    enricher.seller.get = lambda *_a: (_time.sleep(0.6), seller)[1]  # waits for spare 2dehands requests
    edits, done = [], threading.Event()

    def then(found):
        edits.append(found)
        if len(edits) == 2:
            done.set()

    enricher.enrich_later(make_listing("x", seller_id="42", seller_name="Levi"), then)
    assert done.wait(5)
    assert (edits[0].otomoto, edits[0].seller) == (estimate, None)  # the first edit does not wait for it
    assert (edits[1].otomoto, edits[1].seller) == (estimate, seller)  # the complete one comes last
    enricher.close()


# ------------------------------------------------------------------ AutoScout24: phone and creation time


def test_autoscout24_page_gives_the_phone_and_the_creation_time():
    from price_bot.enrich.phone import normalize, parse_offer

    html = (
        '..."createdTimestampWithOffset":"2026-12-12T03:37:30.250Z",...,"seller":{"type":"Private",'
        '"phones":[{"phoneType":"Private","formattedNumber":"+32 (0) - 483355341","callTo":"+32483355341"},'
        '{"phoneType":"Office","formattedNumber":"+32 (0) - 0472976230","callTo":"+320472976230"}],"dealer":{}}'
    )
    offer = parse_offer(html)
    assert offer.phones == ["+32483355341", "+32472976230"]  # the site's own callTo keeps the trunk 0
    assert offer.created_at == pytest.approx(1797046650.25)
    assert parse_offer('"phones":[],"dealer":{}').phones == []
    assert normalize(None, "+49 170 1234567") == "+491701234567"
    assert normalize("12", None) is None


def test_the_phone_goes_into_the_edit_and_the_creation_time_into_the_store(store):
    from price_bot.enrich.phone import OfferInfo
    from price_bot.messages import build_message

    enricher = Enricher(store, otomoto=False, seller=False, phone=True, budget_s=5)
    enricher.offers.get = lambda url: OfferInfo(["+32483355341"], 1797046650.25)
    listing = make_listing("as-1", source="autoscout24")
    found = enricher.enrich(listing)
    assert found.phone == "+32483355341"
    assert store.checks("autoscout24", ["as-1"])["as-1"]["published_at"] == pytest.approx(1797046650.25)
    assert "📞 +32483355341" in build_message(listing, found).plain
    assert Enrichment.from_dict(found.to_dict()).phone == "+32483355341"
    assert enricher.enrich(make_listing("m1")).phone is None  # 2dehands: no such lookup
    enricher.close()


# ------------------------------------------------------------------ 2dehands: views when sent


def test_views_are_read_right_after_sending_once_per_listing(store):
    import time as _time

    from price_bot.sources.base import ListingCheck
    from price_bot.store import ACTIVE

    enricher = Enricher(store, otomoto=False, seller=False, phone=False, views_share=1.0)
    reads = []

    def page(url):
        reads.append(url)
        return ListingCheck(ACTIVE, 1000.0, views=2, saves=1)

    enricher._views_page.check_listing = page
    listing = make_listing("m1")
    enricher.views_at_send(listing, 1009.0)
    enricher.views_at_send(listing, 1009.5)  # the same listing to a second chat: read once
    enricher.views_at_send(make_listing("as-1", source="autoscout24"), 1009.0)  # 2dehands only
    deadline = _time.time() + 5
    while not store.checks("2dehands", ["m1"]) and _time.time() < deadline:
        _time.sleep(0.01)
    row = store.checks("2dehands", ["m1"])["m1"]
    assert (row["send_views"], row["send_saves"], row["published_at"]) == (2, 1, 1000.0)
    assert reads == [listing.url]
    store.record_check("2dehands", "m1", ACTIVE, 1000.0, 2000.0, views=40, saves=3)  # the night check later
    row = store.checks("2dehands", ["m1"])["m1"]
    assert (row["send_views"], row["views"]) == (2, 40)  # both kept
    enricher.close()


def test_no_views_read_when_the_share_is_zero(store):
    enricher = Enricher(store, otomoto=False, seller=False, phone=False, views_share=0.0)
    assert enricher._views_page is None
    enricher.views_at_send(make_listing("m1"), 1009.0)  # nothing happens
    enricher.close()
