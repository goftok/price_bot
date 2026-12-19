"""The nightly check: which sent listings are gone, their messages marked, and the report."""

import json
import logging
from datetime import datetime

import pytest

from tests.conftest import FakeHttp, FakeResponse, ScriptedSource, make_listing
from price_bot.enrich import Enrichment
from price_bot.enrich.otomoto import Estimate
from price_bot.enrich.seller import SellerInfo
from price_bot.http import FetchError
from price_bot.messages import CAPTION_LIMIT, build_message
from price_bot.models import Filters, Subscription
from price_bot.nightly import TZ, Nightly, next_run, send_report
from price_bot.sources.autoscout24 import AutoScout24
from price_bot.sources.base import ListingCheck
from price_bot.sources.twodehands import TwoDehands
from price_bot.store import ACTIVE, GONE, MATCHED, RESERVED
from price_bot.textutil import tg_len

CHEAP = Subscription("cheap", "chat-4", Filters(max_price=12000))
NOW = 1_800_000_000.0


# ------------------------------------------------------------------ reading a listing's page


def page(status, text=""):
    return FakeHttp(lambda url: FakeResponse(status=status, text=text))


def test_2dehands_listing_states():
    online = '..."since":"2026-12-09T13:04:21Z",..."isReserved":false...'
    check = TwoDehands(page(200, online)).check_listing("https://www.2dehands.be/v/x/m1")
    assert check == ListingCheck(ACTIVE, datetime.fromisoformat("2026-12-09T13:04:21+00:00").timestamp())
    assert TwoDehands(page(200, online.replace("false", "true"))).check_listing("u").state == RESERVED
    assert TwoDehands(page(410, "Dit zoekertje is helaas verlopen")).check_listing("u") == ListingCheck(GONE)


def test_2dehands_views_and_saves_come_with_the_page():
    stats = '"stats":{"favoritedCount":2,"viewCount":48,"since":"2026-12-12T00:11:44Z"},"isReserved":false'
    check = TwoDehands(page(200, stats)).check_listing("u")
    assert (check.views, check.saves) == (48, 2)


def test_the_report_has_the_views(store):
    site, telegram, nightly = setup_night(store, sample=10)
    site.listings = [make_listing(i, n) for n, i in [(4, "m4"), (3, "m3"), (2, "m2"), (1, "m1")]]
    site.pages = {i: ListingCheck(ACTIVE, NOW - 3600 * 10, views=v, saves=s)
                  for i, v, s in [("m1", 10, 0), ("m2", 40, 1), ("m3", 300, 9), ("m4", 25, 0)]}
    report = nightly.run(now=NOW)
    assert "Views (4 listings looked at, online 10 h on median): median 32, 90% up to 300; saved by someone: 50%" \
        in report
    assert "– 300 views, 9 saves in 10 h: Car m3 https://site/m3" in report
    assert store.checks("fake", ["m3"])["m3"]["views"] == 300


def test_autoscout24_listing_states():
    online = '"status":"Active",..."createdTimestampWithOffset":"2026-12-04T13:03:59.965Z"'
    check = AutoScout24(page(200, online)).check_listing("u")
    assert check.state == ACTIVE and check.published_at == pytest.approx(1796389439.965)
    assert AutoScout24(page(200, online.replace("Active", "Inactive"))).check_listing("u").state == GONE
    assert AutoScout24(page(404)).check_listing("u").state == GONE
    with pytest.raises(FetchError):
        AutoScout24(page(429)).check_listing("u")


# ------------------------------------------------------------------ the night


class Site(ScriptedSource):
    """The search (what is online) plus each listing's own page."""

    def __init__(self):
        super().__init__(monotonic=True)
        self.pages: dict[str, ListingCheck] = {}
        self.looked_at: list[str] = []

    def check_listing(self, url):
        listing_id = url.rsplit("/", 1)[-1]
        self.looked_at.append(listing_id)
        result = self.pages.get(listing_id, ListingCheck(ACTIVE))
        if isinstance(result, Exception):
            raise result
        return result


class FakeTelegram:
    def __init__(self):
        self.edits = []
        self.texts = []

    def edit_listing(self, chat_id, message_id, message):
        self.edits.append((chat_id, message_id, message))

    def send_text(self, chat_id, text, html=False):
        self.texts.append((chat_id, text))


def setup_night(store, ids=("m1", "m2", "m3", "m4"), sample=0):
    store.register_search("k", "fake", {}, [{"name": "cheap"}])
    store.record_baseline("k", [make_listing("m0", 0)], NOW - 10 * 3600, None)
    for n, listing_id in enumerate(ids, start=1):
        listing = make_listing(listing_id, n, seller_id=f"s-{listing_id}", seller_name=f"seller-{listing_id}")
        listing.url = f"https://site/{listing_id}"
        store.record_listing("k", listing, NOW - 3600 + n, MATCHED, {}, [("cheap", "chat-4")])
        delivery = store.next_pending("chat-4", NOW)
        store.mark_sent(delivery.id, 100 + n, NOW - 3600 + n + 2)
    site = Site()
    telegram = FakeTelegram()
    nightly = Nightly(store, {"cheap": CHEAP}, telegram, sample=sample, sources=lambda name: site, sleep=lambda s: None)
    return site, telegram, nightly


def marks(store):
    return {r["listing_id"]: r["marked"] for r in store.sent_since(0)}


def test_gone_and_reserved_listings_are_marked_and_only_missing_ones_are_looked_at(store):
    site, telegram, nightly = setup_night(store)
    site.listings = [make_listing(i, n) for n, i in [(4, "m4"), (3, "m3"), (1, "m1")]]  # m2 is not online
    site.pages = {"m2": ListingCheck(GONE)}
    report = nightly.run(now=NOW)
    assert site.looked_at == ["m2"]  # the others are in the list: online, no request
    assert marks(store) == {"m1": None, "m2": GONE, "m3": None, "m4": None}
    (chat, message_id, message), = telegram.edits
    assert (chat, message_id) == ("chat-4", 102) and message.plain.startswith("❌ NO LONGER ONLINE")
    assert "No longer online: 1 of 4 sent (25%)" in report and "messages marked: 1" in report


def test_each_listing_that_went_away_is_logged_with_its_seller(store, caplog):
    site, telegram, nightly = setup_night(store)
    store.record_send_views("fake", "m2", 5, 1, NOW - 4 * 3600, NOW - 3600)
    site.listings = [make_listing(i, n) for n, i in [(4, "m4"), (3, "m3"), (1, "m1")]]
    site.pages = {"m2": ListingCheck(GONE)}
    with caplog.at_level(logging.INFO, logger="price_bot.nightly"):
        nightly.run(now=NOW)
    lines = [r.getMessage() for r in caplog.records if "no longer online (sold" in r.getMessage()]
    assert lines == ["nightly fake m2: no longer online (sold or removed) 4 h after publication; 5 views, 1 saves "
                     "when sent: Car m2 https://site/m2; seller seller-m2 s-m2"]
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="price_bot.nightly"):
        nightly.run(now=NOW + 60)  # already marked: not again
    assert not [r for r in caplog.records if "no longer online (sold" in r.getMessage()]


def test_a_reserved_listing_is_marked_and_unmarked_when_it_is_available_again(store):
    site, telegram, nightly = setup_night(store)
    site.listings = [make_listing(i, n) for n, i in [(4, "m4"), (3, "m3"), (2, "m2")]]
    site.listings.append(make_listing("m1", 1, reserved=True))  # reserved listings stay in the list
    nightly.run(now=NOW)
    assert site.looked_at == []  # the list says so, no page request
    assert marks(store)["m1"] == RESERVED and telegram.edits[-1][2].plain.startswith("⏸️ RESERVED")
    assert "reserved: 1" in nightly.run(now=NOW + 300)
    assert len(telegram.edits) == 1  # marked once
    site.listings[-1] = make_listing("m1", 1)
    nightly.run(now=NOW + 600)
    assert marks(store)["m1"] is None and not telegram.edits[-1][2].plain.startswith("⏸️")


def test_a_listing_missing_from_the_list_but_reserved_on_its_page_is_marked_reserved(store):
    site, telegram, nightly = setup_night(store)
    site.listings = [make_listing(i, n) for n, i in [(4, "m4"), (3, "m3"), (2, "m2")]]
    site.pages = {"m1": ListingCheck(RESERVED)}
    nightly.run(now=NOW)
    assert site.looked_at == ["m1"] and marks(store)["m1"] == RESERVED


def test_the_message_keeps_the_price_comparison_when_it_is_marked(store):
    site, telegram, nightly = setup_night(store, ids=("m1",))
    details = Enrichment(otomoto=Estimate("https://otomoto/x", 4000, 5000, 6), seller=SellerInfo("3 jaar", 2, 5.0))
    store.set_details("cheap", "m1", details.to_dict())
    site.listings = []
    site.pages = {"m1": ListingCheck(GONE)}
    nightly.run(now=NOW)
    message = telegram.edits[0][2]
    assert "🇵🇱 €4000-5000" in message.plain and [b[0] for b in message.buttons] == ["2dehands", "Otomoto"]


def test_publication_times_give_the_speed(store):
    site, telegram, nightly = setup_night(store, sample=10)
    site.listings = [make_listing(i, n) for n, i in [(4, "m4"), (3, "m3"), (2, "m2"), (1, "m1")]]
    sent = {r["listing_id"]: r["sent_at"] for r in store.sent_since(0)}
    site.pages = {i: ListingCheck(ACTIVE, sent[i] - lag) for i, lag in zip(sent, [8, 12, 14, 40])}
    report = nightly.run(now=NOW)
    assert sorted(site.looked_at) == ["m1", "m2", "m3", "m4"]  # the sample
    assert "in the chat: median 13 s, mean 18 s, 90% within 40 s (4 listings looked at)" in report
    assert "within 10 s 25% · 15 s 75% · 30 s 75% · 60 s 100%" in report
    site.looked_at.clear()
    nightly.run(now=NOW + 600)
    assert site.looked_at == []  # publication times are known now


def test_listings_published_during_a_restart_are_apart_and_the_slowest_are_listed(store):
    from price_bot.nightly import note_start

    site, telegram, nightly = setup_night(store, sample=10)
    site.listings = [make_listing(i, n) for n, i in [(4, "m4"), (3, "m3"), (2, "m2"), (1, "m1")]]
    sent = {r["listing_id"]: r["sent_at"] for r in store.sent_since(0)}
    site.pages = {i: ListingCheck(ACTIVE, sent[i] - lag) for i, lag in zip(sent, [8, 12, 95, 400])}
    note_start(store, sent["m4"] - 0.5)  # m4 was published before the bot (re)started, sent after it
    report = nightly.run(now=NOW)
    assert "(3 listings looked at)" in report
    assert "1 published while the bot was restarting (sent when it was back): not counted above" in report
    assert "– slow: 95 s Car m3 https://site/m3" in report and "Car m4" not in report


def test_a_block_stops_the_page_checks_for_the_night(store):
    site, telegram, nightly = setup_night(store)
    site.listings = []
    site.pages = {"m1": FetchError("HTTP 403", 403)}
    report = nightly.run(now=NOW)
    assert site.looked_at == ["m1"] and telegram.edits == [] and "stopped: HTTP 403 after 0 pages" in report
    assert set(marks(store).values()) == {None}


def test_the_report_has_the_completeness_check(store):
    site, telegram, nightly = setup_night(store, ids=("m1", "m2", "m3"))
    # m9 matches and sits between listings the bot did see, so it was missed (a newer one could still be on its way)
    site.listings = [make_listing("m3", 3), make_listing("m2", 2), make_listing("m9", 2), make_listing("m1", 1)]
    waited = []
    nightly.wait = waited.append  # it looks again 5 minutes later before calling it lost
    report = nightly.run(now=NOW)
    assert waited == [300]
    assert "❌ cheap: 3/4 of the matching listings online since yesterday delivered (75.0%, 1 not delivered)" in report
    assert "never seen by the bot: €5000 Car m9" in report


def test_a_long_report_is_sent_in_parts():
    telegram = FakeTelegram()
    send_report(telegram, "admin", "\n".join(f"line {n} " + "x" * 90 for n in range(100)))
    assert len(telegram.texts) == 3 and all(len(t) <= 4096 for _, t in telegram.texts)


# ------------------------------------------------------------------ when


@pytest.mark.parametrize(
    "now, expected",
    [
        ("2026-12-10 02:00", "2026-12-10 03:30"),
        ("2026-12-10 03:30", "2026-12-11 03:30"),
        ("2026-12-10 23:00", "2026-12-11 03:30"),
        ("2027-03-27 12:00", "2027-03-28 03:30"),  # summer time starts that night
        ("2027-10-30 12:00", "2027-10-31 03:30"),  # and ends
    ],
)
def test_next_run_is_at_half_past_three_in_brussels(now, expected):
    at = datetime.strptime(now, "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp()
    assert datetime.fromtimestamp(next_run("03:30", at), TZ).strftime("%Y-%m-%d %H:%M") == expected


def test_status_line_fits_in_a_caption():
    listing = make_listing("m1", 1)
    listing.description = "word " * 400
    message = build_message(listing, None, None, status="❌ NO LONGER ONLINE (sold or removed) · 10.12 03:41")
    assert message.plain.startswith("❌ NO LONGER ONLINE") and tg_len(message.plain) <= CAPTION_LIMIT


def test_details_round_trip():
    details = Enrichment(otomoto=Estimate("u", 1, 2, 3), seller=SellerInfo("1 jaar", 4, None))
    assert Enrichment.from_dict(json.loads(json.dumps(details.to_dict()))) == details
    assert Enrichment.from_dict(None) == Enrichment()


def test_in_the_bot_the_night_check_takes_a_share_of_the_site_s_rate(store):
    from price_bot.http import RateLimiter

    limiter = RateLimiter(per_minute=12, burst=4)  # AutoScout24 after it slowed down
    nightly = Nightly(store, {}, None, rate_per_min=10, limiters={"autoscout24": limiter})
    source = nightly._source("autoscout24")
    assert source.http.min_interval == pytest.approx(60 / 4.8) and source.http.reserve == 0  # 40% of 12
    nightly = Nightly(store, {}, None, rate_per_min=10, limiters={"2dehands": RateLimiter(per_minute=26, burst=4)})
    assert nightly._source("2dehands").http.min_interval == pytest.approx(6.0)  # at most NIGHTLY_RATE
    alone = Nightly(store, {}, None, rate_per_min=5)  # the CLI next to the bot: slow, with what is left
    assert alone._source("2dehands").http.reserve > 0


def test_the_report_has_the_views_when_sent(store):
    site, telegram, nightly = setup_night(store)
    sent = {r["listing_id"]: r["sent_at"] for r in store.sent_since(0)}
    for listing_id, views in zip(sent, [0, 0, 1, 7]):
        store.record_send_views("fake", listing_id, views, 0, sent[listing_id] - 9, sent[listing_id] + 1)
    site.listings = [make_listing(i, n) for n, i in [(4, "m4"), (3, "m3"), (2, "m2"), (1, "m1")]]
    report = nightly.run(now=NOW)
    assert ("Views when we sent it (4 listings; read 10 s after publication on median): "
            "0 views 50% · 1 views 25% · 2-4 views 0% · 5+ views 25%; median 0, mean 2.0") in report
    assert "– 7 views already 10 s after publication: Car m4 https://site/m4" in report
