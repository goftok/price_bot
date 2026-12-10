"""The detection logic: what counts as new, what gets queued, what never gets sent."""

import pytest

from tests.conftest import ScriptedSource, make_listing
from price_bot.models import Filters, Subscription
from price_bot.store import BASELINE, BELOW_FLOOR, ERROR, FILTERED, MATCHED
from price_bot.watcher import Watcher

CHEAP = Subscription("cheap", "chat-4", Filters(max_price=12000))
MID = Subscription("mid", "chat-5", Filters(min_price=12000, max_price=30000))


def make_watcher(store, source, subs=(CHEAP, MID), **kw):
    store.register_search("k", source.name, {}, [{"name": s.name} for s in subs])
    return Watcher("k", source, {}, list(subs), store, **kw)


def pending(store, chat):
    out = []
    while (d := store.next_pending(chat, now=1e12)) is not None:
        out.append(d)
        store.mark_sent(d.id, 1, 0)
    return out


def test_first_poll_is_a_silent_baseline(store):
    source = ScriptedSource([make_listing("m3", 3), make_listing("m2", 2), make_listing("m1", 1)])
    watcher = make_watcher(store, source)
    result = watcher.poll_once(now=1000)
    assert result.baseline
    assert store.get_search("k").floor_id == 3
    assert {r["outcome"] for r in store.seen_rows("k").values()} == {BASELINE}
    assert pending(store, "chat-4") == []


def test_new_listings_are_queued_for_matching_subscriptions(store):
    source = ScriptedSource([make_listing("m2", 2), make_listing("m1", 1)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)

    source.listings = [make_listing("m4", 4, price=0), make_listing("m3", 3, price=15000)] + source.listings
    watcher.stats.polls = 1  # not a deep poll
    result = watcher.poll_once(now=1010)
    assert (result.new, result.queued) == (2, 2)
    assert [d.listing.id for d in pending(store, "chat-4")] == ["m4"]  # "bieden" (no price) → cheap chat
    assert [d.listing.id for d in pending(store, "chat-5")] == ["m3"]
    rows = store.seen_rows("k")
    assert rows["m3"]["outcome"] == MATCHED


def test_listing_matching_nothing_is_recorded_as_filtered(store):
    source = ScriptedSource([make_listing("m1", 1)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    source.listings.insert(0, make_listing("m2", 2, price=99000))
    watcher.poll_once(now=1010)
    assert store.seen_rows("k")["m2"]["outcome"] == FILTERED
    assert pending(store, "chat-4") == pending(store, "chat-5") == []


def test_out_of_order_ids_are_not_dropped(store):
    """Regression: the old bot skipped any id <= the highest id seen so far."""
    source = ScriptedSource([make_listing("m10", 10)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    source.listings = [make_listing("m12", 12), make_listing("m10", 10)]
    watcher.poll_once(now=1010)
    # m11 shows up later (e.g. after moderation) below the newest id
    source.listings = [make_listing("m12", 12), make_listing("m11", 11), make_listing("m10", 10)]
    watcher.poll_once(now=1020)
    assert [d.listing.id for d in pending(store, "chat-4")] == ["m12", "m11"]


def test_old_promoted_listings_below_the_floor_are_never_sent(store):
    source = ScriptedSource([make_listing("m10", 10)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    source.listings = [make_listing("m5", 5, promoted=True), make_listing("m10", 10)]
    watcher.poll_once(now=1010)
    assert store.seen_rows("k")["m5"]["outcome"] == BELOW_FLOOR
    assert pending(store, "chat-4") == []


def test_new_promoted_listing_is_sent(store):
    source = ScriptedSource([make_listing("m10", 10)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    source.listings = [make_listing("m11", 11, promoted=True), make_listing("m10", 10)]
    watcher.poll_once(now=1010)
    assert [d.listing.id for d in pending(store, "chat-4")] == ["m11"]


def test_catches_up_over_several_pages(store):
    source = ScriptedSource([make_listing("m1", 1)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    # 10 listings arrived while we were not looking: 4 pages of 3
    source.listings = [make_listing(f"m{i}", i) for i in range(11, 1, -1)] + source.listings
    watcher.stats.polls = 1
    result = watcher.poll_once(now=1010)
    assert result.pages == 4
    sent = [d.listing.id for d in pending(store, "chat-4")]
    assert sent == [f"m{i}" for i in range(2, 12)]  # oldest first


def test_stops_scanning_when_known_listings_are_reached(store):
    source = ScriptedSource([make_listing(f"m{i}", i) for i in range(20, 0, -1)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    source.fetched.clear()
    watcher.stats.polls = 1
    watcher.poll_once(now=1010)
    assert source.fetched == [0]  # min_pages = 1 and page 0 is already known


def test_deep_poll_scans_extra_pages(store):
    source = ScriptedSource([make_listing(f"m{i}", i) for i in range(20, 0, -1)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    source.fetched.clear()
    watcher.stats.polls = 0  # every deep_every-th poll is deep
    watcher.poll_once(now=1010)
    assert source.fetched == [0, 1]


def test_restart_does_not_resend(store):
    source = ScriptedSource([make_listing("m1", 1)])
    make_watcher(store, source).poll_once(now=1000)
    source.listings.insert(0, make_listing("m2", 2))
    make_watcher(store, source).poll_once(now=1010)
    # process restarts: a fresh Watcher on the same database
    make_watcher(store, source).poll_once(now=1020)
    assert [d.listing.id for d in pending(store, "chat-4")] == ["m2"]


def test_long_downtime_rebaselines_instead_of_flooding(store):
    source = ScriptedSource([make_listing("m1", 1)])
    watcher = make_watcher(store, source, catchup_window_s=3600)
    watcher.poll_once(now=1000)
    source.listings = [make_listing(f"m{i}", i) for i in range(9, 1, -1)] + source.listings
    result = watcher.poll_once(now=1000 + 7200)
    assert result.baseline
    assert pending(store, "chat-4") == []
    assert store.get_search("k").floor_id == 9


def test_uuid_source_without_floor(store):
    source = ScriptedSource(
        [make_listing("b", source="autoscout24"), make_listing("a", source="autoscout24")], monotonic=False
    )
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    assert store.get_search("k").floor_id is None
    source.listings = [make_listing("d"), make_listing("c")] + source.listings
    watcher.poll_once(now=1010)
    assert [d.listing.id for d in pending(store, "chat-4")] == ["c", "d"]  # oldest (lowest on the page) first


def test_unregistered_search_raises(store):
    with pytest.raises(RuntimeError):
        Watcher("nope", ScriptedSource(), {}, [CHEAP], store).poll_once()


def test_run_loop_survives_errors(store, monkeypatch):
    import threading

    source = ScriptedSource([make_listing("m1", 1)])
    watcher = make_watcher(store, source, interval_s=0.01)
    calls = {"n": 0}
    stop = threading.Event()

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        stop.set()
        return watcher.__class__.poll_once(watcher)

    monkeypatch.setattr(watcher, "poll_once", flaky)
    monkeypatch.setattr("price_bot.watcher.random.uniform", lambda a, b: 0)
    stop_wait = stop.wait
    monkeypatch.setattr(stop, "wait", lambda t: stop_wait(0))
    watcher.run(stop)
    assert calls["n"] == 2
    assert watcher.stats.errors == 1 and watcher.stats.polls == 1


def test_pages_of_promoted_listings_do_not_stop_the_scan(store):
    old = [make_listing(f"m{i}", i) for i in range(3, 0, -1)]
    source = ScriptedSource(old)
    source.max_pages = 10
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    # five pages of promoted listings (bought today for old ads) in front of a new organic one
    promoted = [make_listing(f"p{i}", 1, promoted=True) for i in range(15)]
    source.listings = promoted + [make_listing("m4", 4)] + old
    watcher.stats.polls = 1
    result = watcher.poll_once(now=1010)
    assert result.pages == 6  # 5 pages of promoted listings, then the page with m4 and the known m3
    assert [d.listing.id for d in pending(store, "chat-4")] == ["m4"]


def test_a_listing_that_cannot_be_stored_does_not_hold_up_the_others(store, monkeypatch):
    source = ScriptedSource([make_listing("m1", 1)])
    watcher = make_watcher(store, source)
    watcher.poll_once(now=1000)
    source.listings = [make_listing("m4", 4), make_listing("m3", 3), make_listing("m2", 2)] + source.listings
    record = store.record_listing

    def flaky(key, listing, *args, **kw):
        if listing.id == "m3" and args[1] != ERROR:
            raise ValueError("cannot store this one")
        return record(key, listing, *args, **kw)

    monkeypatch.setattr(store, "record_listing", flaky)
    alerts = []
    watcher.alerter = type("A", (), {"alert": lambda self, topic, text: alerts.append(text)})()
    for now in (1010, 1020):  # the second poll does not try it again
        result = watcher.poll_once(now=now)
    assert [d.listing.id for d in pending(store, "chat-4")] == ["m2", "m4"]
    row = store.seen_rows("k")["m3"]
    assert row["outcome"] == ERROR and "cannot store this one" in row["detail"]
    assert len(alerts) == 1 and "cannot store this one" in alerts[0]
    assert result.new == 0


def test_polls_as_often_as_the_request_budget_allows(store):
    source = ScriptedSource([make_listing("m1", 1)])
    watcher = make_watcher(store, source, interval_s=1.0, requests_per_min=20)
    assert watcher.next_delay(2) == 6.0  # 2 requests of 20 a minute
    assert watcher.next_delay(5) == 10.5  # averaged: (2 + 5) / 2 requests
    assert make_watcher(store, source, interval_s=4.0).next_delay(9) == 4.0  # no budget: the interval
    assert make_watcher(store, source, interval_s=4.0, requests_per_min=60).next_delay(1) == 4.0


def test_the_poll_pace_follows_the_site_s_current_rate(store):
    budget = [20.0]  # the site blocked: the rate drops, the watcher polls less often
    watcher = make_watcher(store, ScriptedSource([]), interval_s=1.0, requests_per_min=lambda: budget[0])
    assert watcher.next_delay(1) == pytest.approx(3.0)
    budget[0] = 10.0
    assert watcher.next_delay(1) == pytest.approx(6.0)
    assert watcher.source.poll_budget() == 10.0  # the source paces its slower reads by it too
