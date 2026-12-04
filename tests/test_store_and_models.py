import pytest

from tests.conftest import make_listing
from price_bot.models import Filters, Listing, search_key
from price_bot.store import FAILED, MATCHED, PENDING, SENT


def test_listing_roundtrip():
    listing = make_listing("m1", 1, year=2010, lat=50.0, lon=4.0)
    assert Listing.from_dict({**listing.to_dict(), "unknown_field": 1}) == listing


@pytest.mark.parametrize(
    "filters,listing_kw,ok",
    [
        (Filters(max_price=12000), {"price": 12000}, True),
        (Filters(max_price=12000), {"price": 12001}, False),
        (Filters(max_price=12000), {"price": None}, True),  # no price ("bieden") counts as 0
        (Filters(min_price=12000), {"price": 0}, False),
        (Filters(min_year=2010), {"year": None}, False),
        (Filters(min_year=2010), {"year": 2010}, True),
        (Filters(max_mileage=150000), {"mileage_km": 150001}, False),
        (Filters(makes=("BMW", "Audi")), {"make_slug": "bmw"}, True),
        (Filters(makes=("audi",)), {"make_slug": "bmw"}, False),
        (Filters(excluded_makes=("Mercedes-Benz",)), {"make_slug": "mercedes-benz"}, False),
        (Filters(automatic_only=True), {"transmission": "manual"}, False),
        (Filters(automatic_only=True), {"transmission": "automatic"}, True),
        (Filters(max_distance_km=50, distance_origin=(50.88, 4.71)), {"lat": 50.85, "lon": 4.35}, True),  # Brussels
        (Filters(max_distance_km=50, distance_origin=(50.88, 4.71)), {"lat": 51.22, "lon": 2.92}, False),  # Ostend
        (Filters(max_distance_km=50, distance_origin=(50.88, 4.71)), {}, False),
    ],
)
def test_filters(filters, listing_kw, ok):
    price = listing_kw.pop("price", 5000)
    assert (filters.check(make_listing("x", price=price, **listing_kw)) is None) is ok


def test_search_key_is_stable_and_order_independent():
    assert search_key("a", {"x": 1, "y": [1]}) == search_key("a", {"y": [1], "x": 1})
    assert search_key("a", {"x": 1}) != search_key("a", {"x": 2})


def test_outbox_lifecycle(store):
    store.register_search("k", "2dehands", {}, [])
    store.record_listing("k", make_listing("m1", 1), 100, MATCHED, {"a": "matched"}, [("a", "c1"), ("b", "c2")])
    store.record_listing("k", make_listing("m2", 2), 101, MATCHED, None, [("a", "c1")])
    # duplicate queueing is ignored
    store.record_listing("k", make_listing("m2", 2), 102, MATCHED, None, [("a", "c1")])

    first = store.next_pending("c1", now=200)
    assert first.listing.id == "m1" and first.subscription == "a"
    store.defer(first.id, next_attempt_at=500, error="429")
    assert store.next_pending("c1", now=200).listing.id == "m2"  # deferred one waits
    assert store.next_pending("c1", now=600).listing.id == "m1"

    store.mark_sent(first.id, 42, 600)
    second = store.next_pending("c1", now=600)
    store.mark_failed(second.id, "bad")
    assert store.next_pending("c1", now=10**9) is None
    rows = store.deliveries_for("a")
    assert rows["m1"]["status"] == SENT and rows["m1"]["message_id"] == 42
    assert rows["m2"]["status"] == FAILED
    assert store.deliveries_for("b")["m1"]["status"] == PENDING
    assert store.pending_chats() == {"c2"}


def test_retry_now_releases_deferred(store):
    store.register_search("k", "x", {}, [])
    store.record_listing("k", make_listing("m1", 1), 100, MATCHED, None, [("a", "c1")])
    d = store.next_pending("c1", now=100)
    store.defer(d.id, next_attempt_at=10**9, error="x")
    assert store.next_pending("c1", now=200) is None
    store.retry_now()
    assert store.next_pending("c1", now=200) is not None


def test_prune_raises_floor_past_forgotten_listings(store):
    store.register_search("k", "2dehands", {}, [])
    store.record_baseline("k", [make_listing("m5", 5)], at=0, floor_id=5)
    store.record_listing("k", make_listing("m9", 9), 10, MATCHED)
    store.record_listing("k", make_listing("m20", 20), 100 * 86400, MATCHED)
    store.prune(now=100 * 86400, seen_days=60)
    assert set(store.seen_rows("k")) == {"m20"}
    assert store.get_search("k").floor_id == 9


def test_kv_cache(store):
    assert store.kv_get("x") is None
    store.kv_set("x", "1")
    assert store.kv_get("x") == "1"
    assert store.kv_get("x", max_age=-1) is None


def test_half_an_emoji_is_dropped_so_the_listing_can_be_stored(store):
    # 2dehands cut a description in the middle of an emoji: JSON "\ud83d" without its other half
    import json

    raw = json.loads('{"title": "Golf \\ud83d", "description": "nette auto \\ud83d\\ude97 \\ude97"}')
    listing = Listing("2dehands", "m1", "https://x/m1", raw["title"], description=raw["description"])
    assert (listing.title, listing.description) == ("Golf ", "nette auto 🚗 ")
    store.register_search("k", "2dehands", {}, [{"name": "s"}])
    store.record_listing("k", listing, 1.0, MATCHED, {"s": "matched"}, [("s", "chat")])
    assert store.next_pending("chat", now=2.0).listing.description == "nette auto 🚗 "


def test_telegram_payload_drops_half_emoji():
    from price_bot.telegram import _clean

    assert _clean({"text": "a\ud83d", "reply_markup": {"inline_keyboard": [[{"text": "\ude97b"}]]}, "n": 1}) == {
        "text": "a",
        "reply_markup": {"inline_keyboard": [[{"text": "b"}]]},
        "n": 1,
    }


def test_pending_messages_follow_a_corrected_chat_id(store):
    from price_bot.store import MATCHED

    store.register_search("k", "2dehands", {}, [{"name": "cheap"}])
    for n in (1, 2):
        store.record_listing("k", make_listing(f"m{n}", n), 1000, MATCHED, {}, [("cheap", "-1867633636")])
    first = store.next_pending("-1867633636", 2000)
    store.mark_sent(first.id, 1, 2000)  # sent before the change: stays where it is
    assert store.retarget_pending("cheap", "-1001867633636", 3000) == 1
    assert store.pending_chats() == {"-1001867633636"}
    moved = store.next_pending("-1001867633636", 3000)
    assert moved.listing.id == "m2" and moved.attempts == 0
