"""AutoScout24 sorts by creation date, so a listing can enter the result list further down (a price
lowered into the searched range, a listing that went online later than it was created). These
tests run the real AutoScout24 source and Watcher against a simulated data endpoint."""

from urllib.parse import parse_qs, urlparse

import pytest

from tests.conftest import FakeHttp, FakeResponse
from price_bot.audit import WatchedSearch, audit_search
from price_bot.models import Filters, Subscription
from price_bot.sources.autoscout24 import AutoScout24
from price_bot.store import BASELINE, MATCHED
from price_bot.watcher import LATE_KEY, Watcher

MID = Subscription("mid", "chat-5", Filters(min_price=12000, max_price=30000))


def raw(uid: str) -> dict:
    return {
        "id": uid,
        "price": {"priceRaw": 15900},
        "vehicle": {"make": "Audi", "model": "A5", "transmission": "Automatic"},
        "tracking": {"firstRegistration": "04-2018", "mileage": "147000"},
        "url": f"/offers/audi-a5-{uid}",
        "searchResultType": "Organic",
    }


class Site:
    """The ``lst.json`` data endpoint over ``self.ids`` (newest first)."""

    def __init__(self, count: int):
        self.ids = [f"old-{i}" for i in range(count)]
        self.requests: list[tuple[int, int]] = []

    def __call__(self, url: str) -> FakeResponse:
        qs = parse_qs(urlparse(url).query)
        page, size = int(qs["page"][0]) - 1, int(qs["size"][0])
        self.requests.append((page, size))
        chunk = self.ids[page * size : (page + 1) * size]
        pages = -(-len(self.ids) // size)
        props = {"listings": [raw(i) for i in chunk], "numberOfResults": len(self.ids), "numberOfPages": pages}
        return FakeResponse(body={"pageProps": props})


class Alerts:
    def __init__(self):
        self.messages: list[str] = []

    def notify(self, text: str) -> None:
        self.messages.append(text)

    def alert(self, key: str, text: str) -> None:
        self.messages.append(text)


def setup(store, site: Site):
    source = AutoScout24(FakeHttp(site))
    source._build_id = "build"
    store.register_search("k", "autoscout24", {}, [{"name": "mid"}])
    alerts = Alerts()
    watcher = Watcher("k", source, {}, [MID], store, deep_every=30, alerter=alerts)
    watcher.poll_once(now=1000)  # baseline
    return watcher, alerts


def poll(watcher: Watcher, full: bool, now: float) -> None:
    """One poll; ``full``: the whole-list read is due."""
    watcher.source._next_full_read = 0 if full else float("inf")
    watcher.poll_once(now=now)


def sent(store) -> list[str]:
    out = []
    while (d := store.next_pending("chat-5", now=1e12)) is not None:
        out.append(d.listing.id)
        store.mark_sent(d.id, 1, 0)
    return out


def test_first_start_records_the_whole_list(store):
    site = Site(250)
    setup(store, site)
    assert len(store.seen_rows("k")) == 250
    assert site.requests == [(0, 400)]


def test_the_first_poll_after_a_start_reads_the_whole_list(store):
    site = Site(250)
    watcher, _ = setup(store, site)
    site.ids.insert(100, "went-online-meanwhile")
    site.requests.clear()
    watcher.poll_once(now=1010)
    assert sent(store) == ["went-online-meanwhile"] and site.requests == [(0, 20), (0, 400)]


def test_new_listing_on_top_costs_one_request(store):
    site = Site(250)
    watcher, _ = setup(store, site)
    site.ids.insert(0, "new")
    site.requests.clear()
    poll(watcher, full=False, now=1010)
    assert sent(store) == ["new"] and site.requests == [(0, 20)]


def test_listing_entering_further_down_is_found_by_the_next_full_read(store):
    site = Site(250)
    watcher, alerts = setup(store, site)
    site.ids.insert(73, "price-lowered")
    for i in range(3):
        poll(watcher, full=False, now=1010 + i)
    assert sent(store) == []
    poll(watcher, full=True, now=1020)
    assert sent(store) == ["price-lowered"]
    row = store.seen_rows("k")["price-lowered"]
    assert row["outcome"] == MATCHED and LATE_KEY in row["detail"]
    assert alerts.messages == []


def test_many_unknown_listings_further_down_are_not_sent(store):
    site = Site(250)
    watcher, alerts = setup(store, site)
    site.ids[100:100] = [f"odd-{i}" for i in range(30)]  # e.g. the site stopped applying a filter
    site.ids.insert(0, "new")
    poll(watcher, full=True, now=1010)
    assert sent(store) == ["new"]
    rows = store.seen_rows("k")
    assert all(rows[f"odd-{i}"]["outcome"] == BASELINE for i in range(30))
    assert len(alerts.messages) == 1 and "30 unknown listings" in alerts.messages[0]


def test_audit_checks_again_before_reporting_a_listing_as_missed(store):
    site = Site(250)
    watcher, _ = setup(store, site)
    site.ids.insert(0, "top")
    poll(watcher, full=False, now=1010)
    sent(store)
    site.ids.insert(60, "price-lowered")  # after the last deep poll, before the audit
    search = WatchedSearch("k", "autoscout24", {}, [MID])
    audit_source = AutoScout24(FakeHttp(site))
    audit_source._build_id = "build"

    (result,) = audit_search(store, search, audit_source, now=2000)
    assert [p.listing_id for p in result.problems] == ["price-lowered"]

    def wait(seconds: float) -> bool:  # meanwhile the bot's next deep poll finds it
        poll(watcher, full=True, now=2000 + seconds / 2)
        sent(store)
        return False

    (result,) = audit_search(store, search, audit_source, now=2000, recheck_s=300, wait=wait)
    assert result.ok and (result.expected, result.delivered, result.late) == (2, 2, 1)


def test_the_whole_list_is_read_often(store):
    assert AutoScout24.full_read_every_s <= 30


def test_the_whole_list_is_read_less_often_when_the_budget_drops():
    source = AutoScout24(FakeHttp(Site(10)))
    assert source._full_read_period(3) == 20.0  # no budget known
    source.poll_budget = lambda: 21.6  # the default: 24 a minute, 90% for polling
    assert source._full_read_period(3) == 20.0
    source.poll_budget = lambda: 10.0  # after blocks: the 3 requests take at most 45% of it
    assert source._full_read_period(3) == pytest.approx(40.0)


def test_dozens_of_listings_that_went_online_during_a_downtime_are_sent(store):
    site = Site(400)
    watcher, alerts = setup(store, site)
    for n in range(30):  # approved while the bot was down: spread over the list
        site.ids.insert(10 + n * 12, f"approved-{n}")
    poll(watcher, full=True, now=1010)
    assert sorted(sent(store)) == sorted(f"approved-{n}" for n in range(30)) and alerts.messages == []
