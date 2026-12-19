import json
import logging

import pytest

from price_bot.http import FetchError
from price_bot.sellers import CAR, OTHER, PART, SOLD, ListingPage, Profile, ProfileListing, Review, ReviewPage
from price_bot.sold import Cache, Collector, collect, main, read_inputs, summary_line, write
from price_bot.store import ACTIVE, GONE, RESERVED

LOG = """\
2026-12-18 17:02:51,191 INFO    send-0         price_bot.delivery: sent 2dehands m2478382182 → cars_2dehands_4 (Nissan Qashqai) in 0.1s; found at position 127, page 5
2026-12-18 17:02:51,400 INFO    enrich_0       price_bot.enrich: 2dehands m2478382182: 4 views, 0 saves when sent (9 s after publication; page read 0.2 s after sending; found at position 127, page 5)
2026-12-18 17:03:05,084 INFO    send-0         price_bot.delivery: sent autoscout24 f143fb84-ec15-431c-b0b8-0c0ba6863f39 → cars_autoscout24_1 (Toyota Yaris) in 0.6s
2026-12-18 17:03:58,246 INFO    send-0         price_bot.delivery: sent 2dehands m2478380695 → cars_2dehands_5 (ford transit h3 l3) in 0.1s; found at position 127, page 5
2026-12-18 17:04:44,000 INFO    enrich_3       price_bot.enrich: seller lookup for m2478380001 exceeded 20s; adding it when it arrives
2026-12-19 02:51:32,936 INFO    nightly-2dehands price_bot.nightly: nightly 2dehands m2478380695: no longer online (sold or removed) 10 h after publication: ford transit https://www.2dehands.be/v/auto-s/ford/m2478380695-ford-transit; seller Jan 123
"""  # noqa: E501


def test_the_log_gives_the_listings_with_chat_title_time_and_views(tmp_path):
    path = tmp_path / "app.log"
    path.write_text(LOG)
    seen = read_inputs([path])
    assert set(seen) == {"m2478382182", "m2478380695", "m2478380001"}  # not the AutoScout24 one
    qashqai = seen["m2478382182"]
    assert (qashqai.sent_at, qashqai.title) == ("2026-12-18 17:02", "Nissan Qashqai")
    assert qashqai.chats == {"cars_2dehands_4"}
    assert (qashqai.views_at_send, qashqai.saves_at_send, qashqai.sent_after_s) == (4, 0, 9)
    assert seen["m2478380695"].marked == GONE
    assert seen["m2478380001"].sent_at is None  # only named


def test_a_telegram_export_gives_the_listings_and_the_bot_s_marks(tmp_path):
    export = {"name": "Cars 2dehands", "type": "private_channel", "messages": [
        {"id": 1, "type": "message", "date": "2026-12-18T18:02:51", "date_unixtime": "1797613371",
         "edited_unixtime": "1797650000",
         "text": [{"type": "bold", "text": "❌ NO LONGER ONLINE (sold or removed) · 19.12 03:41"}, "\n",
                  {"type": "bold", "text": "Nissan Qashqai"}, "\n🇧🇪 €4500"],
         "inline_bot_buttons": [[{"type": "url", "text": "2dehands",
                                  "data": "https://www.2dehands.be/v/auto-s/nissan/m2478382182-nissan-qashqai"}]]},
        {"id": 2, "type": "message", "date": "2026-12-18T18:05:00", "text": "no listing here"},
        {"id": 3, "type": "message", "date": "2026-12-18T18:06:00",
         "text": [{"type": "text_link", "text": "Golf",
                   "href": "https://www.2dehands.be/v/auto-s/vw/m2478380002-golf"}]},
    ]}
    path = tmp_path / "result.json"
    path.write_text(json.dumps(export))
    seen = read_inputs([path])
    assert set(seen) == {"m2478382182", "m2478380002"}
    qashqai = seen["m2478382182"]
    assert (qashqai.marked, qashqai.title, qashqai.chats) == (GONE, "Nissan Qashqai", {"Cars 2dehands"})
    assert qashqai.sent_at == "2026-12-18 17:02"  # UTC
    assert qashqai.marked_at == "2026-12-19 02:41"  # the mark says Brussels time
    assert seen["m2478380002"].sent_at == "2026-12-18 18:06"


def test_any_text_with_links_or_ids(tmp_path):
    path = tmp_path / "links.txt"
    path.write_text("https://www.2dehands.be/v/auto-s/audi/m2478210344-vente-audi-a1\nm2478185945\nm12 x\n")
    assert set(read_inputs([path])) == {"m2478210344", "m2478185945"}


# ------------------------------------------------------------------------------- the run


def profile(seller_id, listings, by_kind, **kw):
    return Profile(seller_id=seller_id, name=f"S{seller_id}", registered="2015-01-01", active_for="11 jaar",
                   reviews=kw.get("reviews", 0), rating=None, review_systems=[], dsa_trader=kw.get("dsa", False),
                   business=False, listings_total=sum(by_kind.values()), listings=listings, listings_by_kind=by_kind,
                   listings_by_category={})


def car(listing_id, title):
    return ProfileListing(listing_id, title, 3000.0, CAR, 111, f"https://www.2dehands.be/v/auto-s/x/{listing_id}-slug")


class FakePages:
    def __init__(self):
        self.listings = {
            "m2478382182": ListingPage("m2478382182", GONE, "u1", "Nissan Qashqai", 4500.0, "FIXED", "Nissan", 120,
                                       "Auto's", 91, CAR, "1", "Private Pete", "CONSUMER"),
            "m2478380695": ListingPage("m2478380695", GONE, "u2", "ford transit h3 l3", 9000.0, "FIXED", "Ford", 112,
                                       "Auto's", 91, CAR, "2", "Dealer Dirk", "CONSUMER"),
            "m2478380001": ListingPage("m2478380001", ACTIVE, "u3", "Golf", None, None, "Volkswagen", 157, "Auto's", 91,
                                       CAR, "3", "Someone", "CONSUMER"),
        }
        self.profiles = {
            "1": profile("1", [], {OTHER: 4, PART: 1}, reviews=12),
            "2": profile("2", [car("m2478390000", "Renault Kangoo 2015"), car("m2478390001", "Ford Transit Custom")],
                         {CAR: 2}, reviews=30),
        }
        self.reviews_by_seller = {
            "1": ReviewPage(12, [Review("2024-01-02", SOLD, 5, "m1", "Lego", "Speelgoed", OTHER, "x")] * 12),
            "2": ReviewPage(30, [Review("2025-06-01", SOLD, 5, "m2", "Opel Astra", "Opel", CAR, "y")] * 30),
        }
        self.calls = []
        self.refuse = 0

    def listing(self, listing_id):
        self.calls.append(("listing", listing_id))
        if self.refuse:
            self.refuse -= 1
            raise FetchError("GET x: HTTP 403", 403)
        return self.listings.get(listing_id, ListingPage(listing_id, "unknown"))

    def profile(self, seller_id, name=None):
        self.calls.append(("profile", seller_id))
        return self.profiles.get(seller_id)

    def reviews(self, seller_id):
        self.calls.append(("reviews", seller_id))
        return self.reviews_by_seller.get(seller_id)


@pytest.fixture
def run(tmp_path):
    path = tmp_path / "app.log"
    path.write_text(LOG)
    seen = read_inputs([path])
    pages = FakePages()
    collector = Collector(pages, Cache(tmp_path / "cache.sqlite3"), pause_s=0)
    return seen, pages, collector, tmp_path


def test_gone_listings_come_with_their_seller_s_listings_and_reviews(run):
    seen, pages, collector, out = run
    records, stopped = collect(seen, collector)
    assert stopped is None
    by_id = {r["id"]: r for r in records}
    assert set(by_id) == {"m2478382182", "m2478380695"}  # the online Golf is left out
    private, dealer = by_id["m2478382182"]["signals"], by_id["m2478380695"]["signals"]
    assert (private["other_car_listings"], private["cars_sold"]) == (0, 0)
    assert (private["sold"], private["part_listings"]) == (12, 1)
    assert dealer["relisted"] == [] and (dealer["other_car_listings"], dealer["cars_sold"]) == (2, 30)
    assert by_id["m2478382182"]["views_at_send"] == 4 and by_id["m2478380695"]["marked_by_bot"] == GONE

    write(records, out, stopped)
    summary = (out / "summary.txt").read_text()
    assert "m2478382182 | gone | Nissan Qashqai €4500 | sent 2026-12-18 17:02 (4 views) | seller Private Pete (1)" \
        in summary
    assert "other car ads: Renault Kangoo 2015; Ford Transit Custom" in summary
    assert "seller has no other car listing: 1 (50%)" in summary
    lines = (out / "sold.jsonl").read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["reviews"][0]["role"] == SOLD

    # A second run reads nothing that it has: gone listings and sellers (for a few days) come from the cache.
    calls = len(pages.calls)
    collect(seen, collector)
    assert pages.calls[calls:] == []


def test_the_same_car_put_online_again_is_not_sold(run):
    seen, pages, collector, out = run
    pages.profiles["2"].listings.append(car("m2478399999", "Ford Transit H3 L3"))
    records, _ = collect(seen, collector)
    record = next(r for r in records if r["id"] == "m2478380695")
    assert record["signals"]["relisted"] == ["m2478399999"]
    assert "gone but the same car is online again as m2478399999" in summary_line(record)


def test_refusals_are_waited_out_then_the_run_stops_and_keeps_what_it_has(run, caplog):
    seen, pages, collector, out = run
    pages.refuse = 2  # twice 403, then fine
    with caplog.at_level(logging.WARNING):
        records, stopped = collect(seen, collector)
    assert stopped is None and len(records) == 2
    assert "2dehands refused (HTTP 403)" in caplog.text

    pages.refuse = 100  # it keeps refusing: stop, with what the cache has
    collector.cache.db.execute("DELETE FROM pages")
    records, stopped = collect(seen, collector)
    assert records == [] and stopped.startswith("stopped at the listings")


def test_the_command_line_needs_its_inputs(tmp_path):
    with pytest.raises(SystemExit):
        main([str(tmp_path / "missing.log")])
    empty = tmp_path / "empty.log"
    empty.write_text("nothing here")
    assert main([str(empty), "--out", str(tmp_path / "out")]) == 1


def test_reserved_listings_are_in_too(run):
    seen, pages, collector, out = run
    pages.listings["m2478380001"].state = RESERVED
    records, _ = collect(seen, collector)
    assert {r["id"] for r in records} == {"m2478382182", "m2478380695", "m2478380001"}


def test_the_mark_time_comes_from_the_mark_line_or_else_the_last_edit():
    from price_bot.sold import _mark_time
    assert _mark_time("❌ NO LONGER ONLINE (sold or removed) · 01.01 03:30\nGolf", "2026-12-31 20:00", {}) \
        == "2027-01-01 02:30"  # into the new year
    assert _mark_time("❌ NO LONGER ONLINE (sold or removed)", "2026-12-18 17:02",
                      {"edited_unixtime": "1797650000"}) == "2026-12-19 03:13"
    assert _mark_time("❌ NO LONGER ONLINE (sold or removed)", None, {}) is None


def test_marked_only_reads_the_listings_the_bot_marked_and_keeps_them_whatever_their_page_says_now(run):
    seen, pages, collector, out = run
    seen["m2478382182"].marked, seen["m2478382182"].marked_at = GONE, "2026-12-19 02:41"
    seen["m2478380001"].marked = GONE
    pages.listings["m2478380001"].state = ACTIVE  # online again
    records, stopped = collect(seen, collector, marked=True)
    assert stopped is None
    assert {r["id"] for r in records} == {"m2478382182", "m2478380695", "m2478380001"}  # m2478380695: the log line
    read = [listing_id for kind, listing_id in pages.calls if kind == "listing"]
    assert sorted(read) == ["m2478380001", "m2478380695", "m2478382182"]
    qashqai = next(r for r in records if r["id"] == "m2478382182")
    assert (qashqai["marked_at"], qashqai["hours_sent_to_marked"]) == ("2026-12-19 02:41", 9.7)
    assert "sent 2026-12-18 17:02 (4 views), marked gone 2026-12-19 02:41 (9.7 h later)" in summary_line(qashqai)

    seen["m2478380695"].marked = None
    records, _ = collect(seen, collector, marked=True)
    assert "m2478380695" not in {r["id"] for r in records}  # gone, but the bot did not mark it
