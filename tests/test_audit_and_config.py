import time

import pytest

from tests.conftest import ScriptedSource, make_listing
from price_bot import config
from price_bot.audit import audit_search, format_report, WatchedSearch
from price_bot.models import Filters, Subscription, search_key
from price_bot.sources import SOURCES
from price_bot.store import ERROR
from price_bot.watcher import Watcher

CHEAP = Subscription("cheap", "c4", Filters(max_price=12000))


def run_bot(store, source, rounds):
    """Run the watcher over successive snapshots of the site and mark everything queued as sent."""
    store.register_search("k", source.name, {}, [{"name": "cheap"}])
    watcher = Watcher("k", source, {}, [CHEAP], store)
    for i, listings in enumerate(rounds):
        source.listings = listings
        watcher.stats.polls = 1
        watcher.poll_once(now=1000 + i)
    while (d := store.next_pending("c4", 10**12)) is not None:
        store.mark_sent(d.id, 1, 0)


def test_audit_all_delivered(store):
    base = [make_listing("m2", 2), make_listing("m1", 1)]
    source = ScriptedSource()
    run_bot(store, source, [base, [make_listing("m3", 3)] + base])
    (result,) = audit_search(store, WatchedSearch("k", "fake", {}, [CHEAP]), source, now=2000)
    assert (result.expected, result.delivered, result.problems) == (1, 1, [])
    assert "✅ cheap: 1/1 delivered" in format_report([result])


def test_audit_finds_listing_the_watcher_never_saw(store):
    base = [make_listing("m2", 2), make_listing("m1", 1)]
    source = ScriptedSource()
    run_bot(store, source, [base, [make_listing("m5", 5)] + base])
    # m4 was online for a moment the watcher did not look (e.g. deleted+restored); the audit sees it now
    source.listings = [make_listing("m5", 5), make_listing("m4", 4), make_listing("m3", 3, price=50000)] + base
    (result,) = audit_search(store, WatchedSearch("k", "fake", {}, [CHEAP]), source, now=2000)
    assert result.expected == 2 and result.delivered == 1
    assert [(p.kind, p.listing_id) for p in result.problems] == [("never_seen", "m4")]  # m3 does not match: ignored
    assert "❌" in format_report([result])


def test_audit_reports_a_listing_that_could_not_be_processed(store):
    base = [make_listing("m2", 2), make_listing("m1", 1)]
    source = ScriptedSource()
    run_bot(store, source, [base])
    bare = make_listing("m3", 3)
    store.record_listing("k", bare, 1001, ERROR, {"error": "ValueError: boom"})
    source.listings = [make_listing("m4", 4), bare] + base
    (result,) = audit_search(store, WatchedSearch("k", "fake", {}, [CHEAP]), source, now=2000)
    assert [(p.kind, p.listing_id, p.detail) for p in result.problems] == [("error", "m3", "ValueError: boom")]


def test_audit_ignores_listings_newer_than_the_bot_has_seen(store):
    base = [make_listing("m2", 2), make_listing("m1", 1)]
    source = ScriptedSource()
    run_bot(store, source, [base])
    source.listings = [make_listing("m9", 9)] + base  # appeared after the last poll
    (result,) = audit_search(store, WatchedSearch("k", "fake", {}, [CHEAP]), source, now=2000)
    assert result.expected == 0 and result.ok


def test_audit_for_uuid_sources_uses_site_order(store):
    source = ScriptedSource(monotonic=False)
    base = [make_listing("b"), make_listing("a")]
    run_bot(store, source, [base, [make_listing("c")] + base])
    source.listings = [make_listing("new"), make_listing("x"), make_listing("c"), make_listing("lost")] + base
    (result,) = audit_search(store, WatchedSearch("k", "fake", {}, [CHEAP]), source, now=2000)
    # "new" and "x" are above the first listing the bot knows → still in flight, not judged.
    # "lost" sits between a listing the bot sent and the listings from before it started → missed.
    assert result.delivered == 1 and [p.listing_id for p in result.problems] == ["lost"]


def test_config_select():
    assert [c.name for c in config.select("all")] == [c.name for c in config.SEARCHES]
    assert [c.name for c in config.select(" cars_2dehands_4 , cars_autoscout24_2")] == [
        "cars_2dehands_4",
        "cars_autoscout24_2",
    ]
    with pytest.raises(ValueError):
        config.select("cars_nope")
    with pytest.raises(ValueError):
        config.select("")


def test_both_2dehands_configs_share_one_watcher_and_autoscout_do_not():
    keys = {}
    for cfg in config.SEARCHES:
        query = SOURCES[cfg.source].effective_query(cfg.query, cfg.filters)
        keys.setdefault(search_key(cfg.source, query), []).append(cfg.name)
    groups = sorted(sorted(v) for v in keys.values())
    assert groups == [["cars_2dehands_4", "cars_2dehands_5"], ["cars_autoscout24_1"], ["cars_autoscout24_2"]]


def test_settings_chat_ids(monkeypatch):
    from price_bot.settings import Settings

    monkeypatch.setenv("CHAT_ID4", "-100123")
    monkeypatch.delenv("CHAT_ID5", raising=False)
    monkeypatch.setenv("DRY_RUN", "0")
    settings = Settings.from_env()
    assert settings.chat_id("CHAT_ID4") == "-100123"
    with pytest.raises(ValueError):
        settings.chat_id("CHAT_ID5")
    monkeypatch.setenv("DRY_RUN", "1")
    assert Settings.from_env().chat_id("CHAT_ID5") == "dry-run:CHAT_ID5"


@pytest.mark.parametrize("kind", ["wrong answer", "blocked"])
def test_audit_asks_again_for_a_page_the_site_got_wrong(store, monkeypatch, kind):
    from price_bot import audit
    from price_bot.http import FetchError
    from price_bot.sources.base import SourceError

    monkeypatch.setattr(audit, "RETRY_PAGE_S", 0)
    monkeypatch.setattr(audit, "RETRY_BLOCKED_S", 0)
    base = [make_listing("m2", 2), make_listing("m1", 1)]
    source = ScriptedSource()
    run_bot(store, source, [base, [make_listing("m3", 3)] + base])
    real, failures = source.fetch_page, [1, 1]

    def flaky(query, page, *, audit=False):
        if failures:
            failures.pop()
            raise SourceError("listings missing") if kind == "wrong answer" else FetchError("HTTP 403", 403)
        return real(query, page, audit=audit)

    monkeypatch.setattr(source, "fetch_page", flaky)
    (result,) = audit_search(store, WatchedSearch("k", "fake", {}, [CHEAP]), source, now=2000)
    assert result.ok and (result.expected, result.delivered) == (1, 1)


def test_audit_history_lists_reports_and_what_is_still_missing(store, capsys):
    from price_bot.audit import AUDIT_FAILED, print_history

    now = time.time()
    store.record_audit(now - 7200, "cheap", 3, 3, [])
    store.record_audit(now - 3600, "cheap", 0, 0, [{"kind": AUDIT_FAILED, "detail": "FetchError: HTTP 403"}])
    lost = {"kind": "never_seen", "listing_id": "m9", "title": "Lost car", "url": "https://x/m9", "price": 900}
    store.record_audit(now - 60, "cheap", 4, 3, [lost])
    assert print_history(store, hours=3) == 1
    out = capsys.readouterr().out
    assert "✅ cheap: 3/3 delivered" in out and "audit failed: FetchError: HTTP 403" in out
    assert "❌ cheap: 3/4 delivered, 1 not delivered" in out
    assert "1 of them still not delivered now" in out and "https://x/m9" in out


def test_an_audit_cut_short_by_a_stop_is_not_recorded(store):
    from price_bot.audit import run_audit

    source = ScriptedSource(monotonic=False)
    base = [make_listing("b"), make_listing("a")]
    run_bot(store, source, [base, [make_listing("c")] + base])
    source.listings = [make_listing("c"), make_listing("lost")] + base
    searches = [WatchedSearch("k", "fake", {}, [CHEAP])]
    SOURCES["fake"] = lambda http: source
    try:
        results = run_audit(store, searches, now=2000, recheck_s=300, wait=lambda s: True)
    finally:
        del SOURCES["fake"]
    assert results[0].error and store.audits_since(0) == []
