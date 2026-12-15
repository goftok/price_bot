"""2dehands result lists are several newest-first runs back to back. These tests run the real
TwoDehands source and Watcher against a simulated API with that shape."""

import logging
import random
from urllib.parse import parse_qs, urlparse

import pytest

from tests.conftest import FakeHttp, FakeResponse, make_listing
from price_bot.models import Filters, Subscription
from price_bot.http import FetchError
from price_bot.sources import twodehands
from price_bot.sources.base import SourceError
from price_bot.sources.twodehands import TwoDehands, find_heads, window_for
from price_bot.store import MATCHED
from price_bot.watcher import LATE_KEY, Watcher

QUERY = {"attributesByKey": ["offeredSince:Vandaag"], "l1CategoryId": "91"}
ALL = Subscription("all", "chat", Filters())


def raw(number: int, promoted: bool = False) -> dict:
    return {
        "itemId": f"m{number}",
        "title": f"Car {number}",
        "priceInfo": {"priceCents": 500000, "priceType": "FIXED"},
        "priorityProduct": "DAGTOPPER" if promoted else "NONE",
        "vipUrl": f"/v/auto-s/bmw/m{number}-car",
        "categoryId": 96,
        "attributes": [],
        "location": {},
    }


class Promo(int):
    """A promoted listing placed among a run's organic listings (seen live: an old DAGTOPPER between
    the newest listings of the run on top)."""


class Site:
    """The search endpoint: ``offset`` is rounded down to a multiple of ``limit`` (max 30)."""

    def __init__(self, runs: list[tuple[list[int], list[int]]]):
        self.runs = runs  # [(promoted ids, organic ids newest first), ...]
        self.requests: list[tuple[int, int]] = []
        self.promoted_at_publication: set[int] = set()
        self.hidden: set[int] = set()  # counted in the result count but never shown (seen live)

    def items(self) -> list[tuple[int, bool]]:
        out = []
        for promoted, organic in self.runs:
            out += [(n, True) for n in promoted] + [(int(n), isinstance(n, Promo)) for n in organic]
        return out

    def __call__(self, url: str) -> FakeResponse:
        qs = parse_qs(urlparse(url).query)
        limit = min(int(qs["limit"][0]), 30)
        offset = int(qs["offset"][0]) // limit * limit
        self.requests.append((offset, limit))
        items = self.items()
        chunk = [(n, p) for n, p in items[offset : offset + limit] if n not in self.hidden]
        return FakeResponse(body={"listings": [raw(n, p) for n, p in chunk], "totalResultCount": len(items)})

    def publish(self, run: int, number: int) -> None:
        self.runs[run][1].insert(0, number)

    def position(self, number: int) -> int:
        return [n for n, _ in self.items()].index(number)


def make_site(a_organic=40, b_organic=200) -> Site:
    # run A: 5 promoted, organic ids 200_000 down to ~100_000; run B: 6 promoted, organic from 200_001 down
    a = ([10 + i for i in range(5)], [200_000 - i * 2_500 for i in range(a_organic)])
    b = ([20 + i for i in range(6)], [200_001 - i * 500 for i in range(b_organic)])
    return Site([a, b])


def setup(store, site: Site, **source_kw):
    source = TwoDehands(FakeHttp(site))
    source.sweep_every = source_kw.pop("sweep_every", 10_000)
    source.promoted_every = source_kw.pop("promoted_every", 10_000)
    store.register_search("k", "2dehands", QUERY, [{"name": "all"}])
    watcher = Watcher("k", source, QUERY, [ALL], store, deep_every=10_000)
    watcher.poll_once(now=1000)  # baseline
    watcher.stats.polls = 1  # not deep
    return watcher, source


def poll(watcher: Watcher, now: float) -> None:
    """One poll as the watcher's loop runs it: a failed poll is retried by the next one."""
    try:
        watcher.poll_once(now=now)
    except (FetchError, SourceError):
        pass


def sent(store) -> list[str]:
    out = []
    while (d := store.next_pending("chat", now=1e12)) is not None:
        out.append(d.listing.id)
        store.mark_sent(d.id, 1, 0)
    return out


# ------------------------------------------------------------------ helpers


def test_find_heads_spots_each_run():
    site = make_site()
    entries = [(i, make_listing(f"m{n}", n, promoted=p)) for i, (n, p) in enumerate(site.items())]
    heads = find_heads(entries)
    assert [h.position for h in heads] == [5, 5 + 40 + 6]
    assert [h.promoted_before for h in heads] == [5, 6]


def test_find_heads_ignores_small_disorder_and_a_single_misplaced_old_listing():
    ids = [100_000, 99_000, 99_300, 98_000, 50_000, 97_000, 96_000]  # 99_300: small swap; 50_000: misplaced
    entries = [(i, make_listing(f"m{n}", n)) for i, n in enumerate(ids)]
    assert [h.position for h in find_heads(entries)] == [0]


def test_find_heads_after_the_daily_reset():
    # Real list shortly after midnight: a short run whose newest listing is barely older than the
    # next run's newest one (ids relative to 2_473_220_000).
    run_a = [4325, 3487, 3150, 2817, 2116, -1313, 1184]  # negative: promoted
    run_b = [4674, 4254, 4197, 3620, 3564, 3494]
    entries = [
        (i, make_listing(f"m{abs(n)}", 2_473_220_000 + abs(n), promoted=n < 0)) for i, n in enumerate(run_a + run_b)
    ]
    heads = find_heads(entries)
    assert [h.position for h in heads] == [0, 7]
    assert [a for a, _ in heads[0].anchors] == ["m4325", "m3487", "m3150", "m2817", "m2116"]
    assert heads[1].anchors[0] == ("m4674", 7)


@pytest.mark.parametrize("start,need", [(0, 16), (25, 16), (241, 16), (204, 20), (999, 20), (7, 11)])
def test_window_for_covers_the_range_with_an_aligned_request(start, need):
    offset, limit = window_for(start, need)
    assert offset % limit == 0 and offset <= start and offset + limit >= start + need and limit <= 30
    assert start - offset <= 9


# ------------------------------------------------------------------ polling


def test_baseline_covers_both_runs(store):
    site = make_site()
    watcher, source = setup(store, site)
    assert store.get_search("k").floor_id == 200_001  # the newest listing of run B, on "page 1+"
    state = next(iter(source._states.values()))
    assert [h.position for h in state.heads] == [5, 51]


def test_new_listings_at_every_run_head_are_found(store):
    site = make_site()
    watcher, _ = setup(store, site)
    site.requests.clear()
    site.publish(1, 200_100)  # run B gets most new listings
    site.publish(0, 200_200)
    site.publish(1, 200_300)
    watcher.poll_once(now=1010)
    assert sorted(sent(store)) == ["m200100", "m200200", "m200300"]
    assert len(site.requests) <= 3  # one window per run (+1 if a window had to move)


def test_quiet_poll_costs_one_request_per_run(store):
    site = make_site()
    watcher, _ = setup(store, site)
    site.requests.clear()
    watcher.poll_once(now=1010)
    assert len(site.requests) == 2


def test_run_head_moves_down_when_the_run_above_grows(store):
    site = make_site()
    watcher, source = setup(store, site)
    for n in range(25):  # 25 new listings in run A push run B 25 positions down
        site.publish(0, 300_000 + n)
    site.publish(1, 300_100)
    watcher.poll_once(now=1010)
    got = sent(store)
    assert "m300100" in got and len(got) == 26
    state = next(iter(source._states.values()))
    assert state.heads[1].position == site.position(300_100)


def test_run_head_moves_up_when_the_run_above_shrinks(store):
    site = make_site()
    watcher, source = setup(store, site)
    del site.runs[0][1][-20:]  # 20 old listings of run A expire
    site.publish(1, 300_100)
    watcher.poll_once(now=1010)
    assert sent(store) == ["m300100"]
    state = next(iter(source._states.values()))
    assert state.heads[1].position == site.position(300_100)


def test_burst_of_new_listings_is_read_until_known_ones(store):
    site = make_site()
    watcher, _ = setup(store, site)
    for n in range(70):  # more than two windows of new listings in run B
        site.publish(1, 300_000 + n)
    watcher.poll_once(now=1010)
    assert len(sent(store)) == 70


def test_daily_rollover_resurveys(store):
    site = make_site(a_organic=60, b_organic=300)
    watcher, source = setup(store, site)
    # "today" rolls over: only the newest listings stay, both runs shrink a lot
    site.runs[0] = (site.runs[0][0], site.runs[0][1][:3])
    site.runs[1] = (site.runs[1][0], site.runs[1][1][:10])
    site.publish(1, 300_100)
    site.publish(0, 300_200)
    for i in range(twodehands.BELIEVE_AFTER_POLLS):  # a drop that persists is believed after a few polls
        poll(watcher, now=1010 + i)
    assert sorted(sent(store)) == ["m300100", "m300200"]
    state = next(iter(source._states.values()))
    assert [h.position for h in state.heads] == [5, site.position(300_100)]


@pytest.mark.parametrize("run", [0, 1])
def test_an_old_promoted_listing_among_the_newest_does_not_hide_the_listings_above_it(store, run):
    site = make_site()
    watcher, source = setup(store, site)
    site.runs[run][1].insert(0, Promo(150))  # old id, between the newest listings
    watcher.poll_once(now=1010)
    for n in range(12):
        site.publish(run, 300_000 + n)
        watcher.poll_once(now=1020 + n)
    assert sorted(sent(store)) == [f"m{300_000 + n}" for n in range(12)]
    state = next(iter(source._states.values()))
    assert [h.position for h in state.heads][run] == site.position(300_011)  # the run's head is its newest listing


@pytest.mark.parametrize("run", [0, 1])
def test_a_known_listing_that_moves_into_the_run_does_not_stop_it(store, run):
    """Seen live: a listing first seen while promoted (or out of order) later sits among the newest
    of its run. It is known but not one of the run's anchors; the run's new listings come above it."""
    site = make_site()
    watcher, source = setup(store, site, promoted_every=1)
    site.runs[run][0].insert(0, 300_000)  # promoted right away
    watcher.poll_once(now=1010)
    assert sent(store) == ["m300000"]
    site.runs[run][0].remove(300_000)  # the promotion ends: now among the run's newest
    site.publish(run, 300_000)
    watcher.poll_once(now=1020)
    for n in range(1, 9):
        site.publish(run, 300_000 + n)
        watcher.poll_once(now=1020 + n)
    assert sorted(sent(store)) == [f"m{300_000 + n}" for n in range(1, 9)]
    state = next(iter(source._states.values()))
    assert [h.position for h in state.heads][run] == site.position(300_008)
    rows = store.seen_rows("k")
    assert not any(LATE_KEY in (rows[f"m{300_000 + n}"]["detail"] or "") for n in range(1, 9))


@pytest.mark.parametrize("where", ["top of the list", "run B's head"])
def test_a_listing_counted_but_never_shown_costs_nothing(store, caplog, where):
    """Seen live all day: pages one short on the same spot (29 of 30 at offset 0, 27 of 28 near the
    main run's head); asking again does not help."""
    caplog.set_level(logging.INFO)
    site = make_site()
    watcher, source = setup(store, site)
    site.hidden.add(10 if where == "top of the list" else site.runs[1][1][2])
    for n in range(6):
        site.publish(n % 2, 300_000 + n)
        watcher.poll_once(now=1010 + n)  # raises if the bot doubts the answer
    assert sorted(sent(store)) == [f"m{300_000 + n}" for n in range(6)]
    assert "asking again" not in caplog.text and "surveying" not in caplog.text


@pytest.mark.parametrize("run", [0, 1])
def test_a_listing_that_went_online_late_among_the_newest_does_not_stop_the_run(store, run):
    """Seen live: m2475358704 (15 minutes older) sat above the main run's newest listing; the bot
    took it for the end of the run above and read nothing above it for 4 minutes."""
    site = make_site()
    watcher, source = setup(store, site)
    site.publish(run, 300_000)
    watcher.poll_once(now=1010)
    site.publish(run, 296_000)  # went online late: 4,000 ids (~15 min) older than the run's newest
    watcher.poll_once(now=1015)
    for n in range(1, 11):
        site.publish(run, 300_000 + n)
        watcher.poll_once(now=1020 + n)
    assert sorted(sent(store)) == sorted(["m296000"] + [f"m{300_000 + n}" for n in range(11)])
    state = next(iter(source._states.values()))
    assert [h.position for h in state.heads][run] == site.position(300_010)
    rows = store.seen_rows("k")
    assert not any(LATE_KEY in (rows[f"m{300_000 + n}"]["detail"] or "") for n in range(11))


def test_new_listing_with_paid_promotion_is_found_by_the_promoted_window(store):
    site = make_site()
    watcher, source = setup(store, site, promoted_every=2)
    site.runs[1][0].insert(3, 300_000)  # bought a DAGTOPPER while publishing: never organic
    watcher.poll_once(now=1010)  # poll 1: windows start just before the heads
    watcher.poll_once(now=1020)  # poll 2: windows include the promoted blocks
    assert sent(store) == ["m300000"]


def test_sweep_finds_listings_the_windows_cannot_see_and_flags_them_late(store):
    site = make_site(a_organic=10, b_organic=80)
    watcher, source = setup(store, site, sweep_every=1)
    site.runs[1][1].insert(60, 300_000)  # a new listing sorted deep into run B
    for i in range(5):
        watcher.poll_once(now=1010 + i)
    assert sent(store) == ["m300000"]
    row = store.seen_rows("k")["m300000"]
    assert row["outcome"] == MATCHED and LATE_KEY in row["detail"]


def test_sweep_discovers_a_run_the_survey_did_not_reach(store, monkeypatch):
    monkeypatch.setattr(twodehands, "SURVEY_PAGES", 2)
    a = ([1, 2], [200_000 - i * 2_500 for i in range(70)])  # run B starts beyond the first 2 pages
    b = ([3], [400_000 - i * 500 for i in range(20)])
    site = Site([a, b])
    watcher, source = setup(store, site, sweep_every=1)
    for i in range(4):
        watcher.poll_once(now=1010 + i)
    state = next(iter(source._states.values()))
    assert [h.position for h in state.heads] == [2, 73]
    site.publish(1, 400_100)
    watcher.poll_once(now=1100)
    assert "m400100" in sent(store)


def test_older_listings_beyond_the_first_survey_are_not_new(store, monkeypatch, caplog):
    """Seen on the first start: the survey reads 15 of ~50 pages; the sweep then finds the listings
    beyond them, which were online before the bot started."""
    monkeypatch.setattr(twodehands, "SURVEY_PAGES", 2)
    site = make_site(a_organic=10, b_organic=200)
    watcher, source = setup(store, site, sweep_every=1)
    new = [watcher.poll_once(now=1010 + i).new for i in range(8)]
    assert sum(new) == 0 and sent(store) == []
    assert "the sweep found new listings" not in caplog.text
    site.publish(1, 300_000)
    assert watcher.poll_once(now=1100).new == 1 and sent(store) == ["m300000"]


def test_sweep_starts_over_when_the_list_got_shorter(store):
    site = make_site(a_organic=10, b_organic=80)
    watcher, source = setup(store, site, sweep_every=1)
    state = next(iter(source._states.values()))
    state.sweep_page = 5  # beyond the end of the list now
    watcher.poll_once(now=1010)
    assert state.sweep_page == 0
    watcher.poll_once(now=1020)
    assert state.sweep_page == 1


def test_unexpected_error_leads_to_a_new_survey(store, monkeypatch):
    site = make_site()
    watcher, source = setup(store, site)
    state = next(iter(source._states.values()))
    monkeypatch.setattr(source, "_follow_heads", lambda *a, **kw: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        watcher.poll_once(now=1010)
    assert not state.surveyed
    monkeypatch.undo()
    site.publish(1, 300_100)
    watcher.poll_once(now=1020)
    assert state.surveyed and sent(store) == ["m300100"]


BLIPS = ["empty", "no_listings", "top_only", "top_only_counted"]


class Blips:
    """The site, except that the next ``count`` answers are missing listings, as seen on the real
    site: ``empty`` "0 results"; ``no_listings`` no listings, but the usual ``totalResultCount``;
    ``top_only`` only the run on top, with the usual count; ``top_only_counted`` only the run on
    top, counted."""

    def __init__(self, site: Site, kind: str = "empty"):
        self.site, self.kind, self.count = site, kind, 0

    def __call__(self, url: str) -> FakeResponse:
        if not self.count:
            return self.site(url)
        self.count -= 1
        total = len(self.site.items())
        if self.kind == "empty":
            return FakeResponse(body={"listings": [], "totalResultCount": 0})
        if self.kind == "no_listings":
            self.site(url)
            return FakeResponse(body={"listings": [], "totalResultCount": total})
        top = Site(self.site.runs[:1])
        answer = top(url)
        self.site.requests.append(top.requests[-1])
        if self.kind == "top_only":
            answer._body["totalResultCount"] = total
        return answer


def test_an_empty_answer_is_checked_before_it_is_believed(store, caplog):
    site = make_site()
    blips = Blips(site)
    watcher, source = setup(store, site)
    source.http = FakeHttp(blips)
    state = next(iter(source._states.values()))
    site.publish(1, 300_001)
    blips.count = 1
    watcher.poll_once(now=1010)
    assert sent(store) == ["m300001"]
    assert "surveying" not in caplog.text and [h.position for h in state.heads] == [5, 5 + 40 + 6]
    assert len(source.http.calls) == 3  # the empty answer, the same page again, run B's window


@pytest.mark.parametrize("kind", BLIPS[1:])
def test_an_answer_missing_a_run_is_checked_before_it_is_believed(store, caplog, kind):
    site = make_site()
    blips = Blips(site, kind)
    watcher, source = setup(store, site)
    source.http = FakeHttp(blips)
    state = next(iter(source._states.values()))
    caplog.set_level(logging.INFO)
    site.publish(1, 300_001)
    blips.count = 2  # two bad answers in a row
    watcher.poll_once(now=1010)
    assert sent(store) == ["m300001"]
    assert "surveying" not in caplog.text and [h.position for h in state.heads] == [5, 5 + 40 + 6]
    assert "asking again" in caplog.text
    assert LATE_KEY not in (store.seen_rows("k")["m300001"]["detail"] or "")


@pytest.mark.parametrize("kind", BLIPS)
@pytest.mark.parametrize("bad_answers", [1, 2, 3, 4])
def test_an_answer_missing_listings_loses_nothing(store, kind, bad_answers):
    site = make_site()
    blips = Blips(site, kind)
    watcher, source = setup(store, site)
    source.http = FakeHttp(blips)
    site.publish(0, 300_000)
    site.publish(1, 300_001)
    blips.count = bad_answers
    for i in range(3):
        poll(watcher, now=1010 + i)
    site.publish(1, 300_002)
    poll(watcher, now=1020)
    assert sorted(sent(store)) == ["m300000", "m300001", "m300002"]
    state = next(iter(source._states.values()))
    assert [h.position for h in state.heads] == [5, 5 + 41 + 6]
    rows = store.seen_rows("k")
    assert not any(LATE_KEY in (rows[i]["detail"] or "") for i in ["m300000", "m300001", "m300002"])


@pytest.mark.parametrize("kind", ["no_listings", "top_only"])
def test_listings_that_keep_stopping_early_fail_the_poll_but_keep_the_runs(store, caplog, kind):
    site = make_site()
    blips = Blips(site, kind)
    watcher, source = setup(store, site)
    source.http = FakeHttp(blips)
    state = next(iter(source._states.values()))
    heads = [h.position for h in state.heads]
    site.publish(1, 300_001)
    blips.count = 1_000
    for i in range(twodehands.BELIEVE_AFTER_POLLS - 1):
        with pytest.raises(SourceError, match="listings missing"):
            watcher.poll_once(now=1010 + i)
    assert [h.position for h in state.heads] == heads and "surveying" not in caplog.text
    blips.count = 0  # the site is fine again
    poll(watcher, now=1020)
    assert sent(store) == ["m300001"] and LATE_KEY not in (store.seen_rows("k")["m300001"]["detail"] or "")


# ------------------------------------------------------------------ a simulated day


def simulate(store, seed: int, polls: int = 400):
    """Random traffic: new listings in every run (most in the big one), bursts, deleted listings,
    promoted blocks changing, now and then a new listing that is promoted right away or an old
    promoted listing among the newest of a run, a promotion ending (the listing joins its run), a
    listing that went online late among the newest, listings counted but never shown, and answers
    that are missing listings."""
    rng = random.Random(seed)
    promo_rng = random.Random(seed + 1_000)
    clock = start = 2_473_000_000
    # like the real list late in the day: a sparse run on top, the main run, and a small third one
    a = ([clock - 40_000 - i * 977 for i in range(20)], [clock - i * 2_100 for i in range(60)])
    b = ([clock - 50_000 - i * 911 for i in range(30)], [clock - 7 - i * 270 for i in range(300)])
    c = ([], [clock - 13 - i * 4_000 for i in range(30)])
    site = Site([a, b, c])
    watcher, source = setup(store, site, sweep_every=4, promoted_every=10)
    blips = Blips(site)
    source.http = FakeHttp(blips)
    published: list[int] = []
    requests: list[int] = []
    for i in range(polls):
        clock += rng.randint(40, 90)  # ids grow with time on the whole site
        for _ in range(rng.choice([0, 0, 0, 1, 1, 2] + ([12] if rng.random() < 0.02 else []))):
            clock += rng.randint(1, 20)
            run = rng.choices([0, 1, 2], weights=[1, 8, 1])[0]
            if rng.random() < 0.03:
                site.runs[run][0].insert(rng.randint(0, len(site.runs[run][0])), clock)  # promoted right away
                site.promoted_at_publication.add(clock)
            else:
                site.publish(run, clock)
            published.append(clock)
        if rng.random() < 0.3:  # an older listing is deleted (sold)
            run = rng.choice([0, 1, 2])
            organic = site.runs[run][1]
            if len(organic) > 10:
                del organic[rng.randint(5, len(organic) - 1)]
        if rng.random() < 0.05:  # a promoted block changes
            run = rng.choice([0, 1])
            block = site.runs[run][0]
            if block and rng.random() < 0.5:
                block.pop(rng.randrange(len(block)))
            else:
                block.insert(rng.randint(0, len(block)), clock - rng.randint(10_000, 200_000))
        if promo_rng.random() < 0.02:  # an old promoted listing among the newest of a run
            run = promo_rng.choice([0, 1])
            site.runs[run][1].insert(promo_rng.randint(0, 3), Promo(clock - promo_rng.randint(50_000, 300_000)))
        if promo_rng.random() < 0.02 and len(site.hidden) < 2:  # a listing counted but not shown (for a while)
            site.hidden.add(promo_rng.choice([n for n, _ in site.items()[:150]]))
        elif site.hidden and promo_rng.random() < 0.02:
            site.hidden.pop()
        if promo_rng.random() < 0.03 and clock - 6_000 > start:  # one that went online late, among the newest
            run = promo_rng.choice([0, 1])
            late = clock - promo_rng.randint(1_500, 6_000)
            site.runs[run][1].insert(promo_rng.randint(0, 2), late)
            published.append(late)
        if promo_rng.random() < 0.05:  # a promotion bought at publication ends: the listing joins its run
            run = promo_rng.choice([0, 1])
            block, organic = site.runs[run]
            recent = [n for n in block if n > clock - promo_rng.choice([1_000, 20_000])]
            if recent:
                n = promo_rng.choice(recent)
                block.remove(n)
                organic.insert(next((i for i, m in enumerate(organic) if m < n), len(organic)), n)
        if rng.random() < 0.05:
            blips.kind, blips.count = rng.choice(BLIPS), rng.choice([1, 1, 1, 2, 3, 4])
        site.requests.clear()
        poll(watcher, now=1010 + i)
        requests.append(len(site.requests))
    for i in range(80):  # quiet time: the sweep covers the whole list
        poll(watcher, now=5000 + i)
    return site, published, requests


@pytest.mark.parametrize("seed", range(8))
def test_simulated_day_every_listing_is_sent(store, seed):
    site, published, requests = simulate(store, seed)
    still_listed = {n for n, _ in site.items()}
    got = set(sent(store))
    expected = {f"m{n}" for n in published if n in still_listed}
    assert expected <= got
    rows = store.seen_rows("k")
    late = [i for i in expected if LATE_KEY in (rows[i]["detail"] or "")]
    promoted_right_away = {f"m{n}" for n in site.promoted_at_publication}
    assert set(late) <= promoted_right_away  # only listings that were not in a run when published are found late
    # One request per run (3 here, 2 on the real site), the sweep, the promoted blocks, and what this
    # harsh day costs on top (late arrivals, listings counted but not shown, bursts of bad answers).
    assert sum(requests) / len(requests) < 4.2


def test_a_short_list_read_whole_raises_no_sweep_warning(store, caplog):
    # Seen live just after the daily reset of "today": 19 listings, a run of one at position 1, the
    # main run from position 7. The bot lost the run at 7 now and then and the sweep found it again,
    # each time with a warning and the last polls, although every poll read the whole list.
    from price_bot.sources.twodehands import RunHead, _Poll, _State

    site = Site([([10], [200_000]), ([20, 21], [150_000, 149_000]), ([30], [199_000 - i * 10 for i in range(12)])])
    source = TwoDehands(FakeHttp(site))
    state = _State(heads=[RunHead(position=1)], surveyed=True)

    def sweep() -> list[str]:
        caplog.clear()
        poll_ = _Poll(query=QUERY)
        source._get(poll_, state, 0, 30)
        state.heads = [RunHead(position=1)]  # the run at 7 is not followed
        state.sweep_page = 0
        source._sweep(poll_, state)
        return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]

    caplog.set_level(logging.INFO)
    assert sweep() == []  # the whole list was read: nothing was missed
    assert any(h.position == 7 for h in state.heads) and "following a run starting at position 7" in caplog.text

    site.runs[2][1].extend(140_000 - i for i in range(30))  # a long list: the poll read only the top
    assert any("sweep found a run starting at position 7" in w for w in sweep())


def test_a_quiet_run_is_read_every_third_poll_and_still_found(store, caplog):
    # Live: 19 of 20 new listings came in the main run, 1 in the small run on top.
    from price_bot.sources.twodehands import QUIET_EVERY

    site = make_site()
    watcher, source = setup(store, site)
    caplog.set_level(logging.INFO)
    number = 300_000
    for n in range(30):  # new listings in run B only
        number += 1
        site.publish(1, number)
        poll(watcher, now=2000 + n * 5)
    assert "reading it every 3rd poll" in caplog.text
    before = len(site.requests)
    for n in range(6):
        number += 1
        site.publish(1, number)
        poll(watcher, now=3000 + n * 5)
    assert len(site.requests) - before <= 6 + 6 // QUIET_EVERY  # run B every poll, run A every 3rd
    site.publish(0, 250_000)  # now one in the quiet run on top
    for n in range(QUIET_EVERY):
        poll(watcher, now=4000 + n * 5)
    rows = store.seen_rows("k")
    assert "m250000" in rows and LATE_KEY not in (rows["m250000"]["detail"] or "")


def test_a_new_listing_carries_its_position_to_the_delivery(store):
    site = make_site()
    watcher, source = setup(store, site)
    site.publish(1, 300_001)
    position = site.position(300_001)
    poll(watcher, now=2000)
    delivery = store.next_pending("chat", now=1e12)
    assert delivery.listing.id == "m300001" and delivery.listing.position == position
