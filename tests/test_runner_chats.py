"""Startup: chat ids are checked with Telegram, and pending messages follow the configured chat."""

from tests.conftest import make_listing
from price_bot.runner import Bot
from price_bot.settings import Settings
from price_bot.store import MATCHED, Store
from price_bot.telegram import Telegram

KNOWN = {"-1001867633636", "-1002574788425", "555"}


def fake_resolve(self, chat_id):
    if chat_id in KNOWN:
        return chat_id, None
    candidate = "-100" + chat_id.lstrip("-")
    if candidate in KNOWN:
        return candidate, f"Telegram knows this chat as {candidate}"
    return chat_id, "Telegram says: Bad Request: chat not found"


def settings(tmp_path, monkeypatch, **env):
    monkeypatch.setattr(Telegram, "resolve_chat", fake_resolve)
    sent = []
    monkeypatch.setattr(Telegram, "send_text", lambda self, chat, text, html=False: sent.append((chat, text)))
    values = {"BOT_TOKEN": "T", "CONFIG_TO_USE": "all", "DATA_DIR": str(tmp_path), "DRY_RUN": "0", **env}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return Settings.from_env(), sent


def test_chat_ids_without_the_prefix_are_corrected_and_reported(tmp_path, monkeypatch):
    cfg, sent = settings(tmp_path, monkeypatch, CHAT_ID4="-1867633636", CHAT_ID5="-2574788425", ADMIN_CHAT_ID="555")
    bot = Bot(cfg)
    assert {s.name: s.chat_id for s in bot.subscriptions.values()} == {
        "cars_autoscout24_1": "-1001867633636",
        "cars_autoscout24_2": "-1002574788425",
        "cars_2dehands_4": "-1001867633636",
        "cars_2dehands_5": "-1002574788425",
    }
    assert sorted(s.chat_id for s in bot.senders) == ["-1001867633636", "-1002574788425"]
    ((admin, text),) = sent
    assert admin == "555" and "Set CHAT_ID4=-1001867633636" in text and "Set CHAT_ID5=-1002574788425" in text


def test_messages_queued_for_a_wrong_chat_go_to_the_right_one_after_a_restart(tmp_path, monkeypatch):
    store = Store(tmp_path / "price_bot.sqlite3")
    store.register_search("k", "2dehands", {}, [{"name": "cars_2dehands_4"}])
    store.record_listing("k", make_listing("m1", 1), 1000, MATCHED, {}, [("cars_2dehands_4", "-1867633636")])
    store.close()
    cfg, _ = settings(tmp_path, monkeypatch, CHAT_ID4="-1001867633636", CHAT_ID5="-1002574788425")
    bot = Bot(cfg)
    assert bot.store.pending_chats() == {"-1001867633636"}
    assert "-1867633636" not in {s.chat_id for s in bot.senders}


def test_an_unknown_chat_is_reported_and_kept(tmp_path, monkeypatch, caplog):
    cfg, _ = settings(tmp_path, monkeypatch, CHAT_ID4="-42", CHAT_ID5="-1002574788425")
    bot = Bot(cfg)
    assert bot.subscriptions["cars_2dehands_4"].chat_id == "-42"
    assert "CHAT_ID4=-42: Telegram says: Bad Request: chat not found" in caplog.text


def test_configs_on_the_same_site_and_query_share_one_watcher(tmp_path, monkeypatch):
    cfg, _ = settings(tmp_path, monkeypatch, CHAT_ID4="-1001867633636", CHAT_ID5="-1002574788425")
    bot = Bot(cfg)
    groups = sorted(sorted(s.name for s in w.subscriptions) for w in bot.watchers)
    assert groups == [["cars_2dehands_4", "cars_2dehands_5"], ["cars_autoscout24_1", "cars_autoscout24_2"]]
    autoscout = next(w for w in bot.watchers if w.source.name == "autoscout24")
    assert autoscout.query.get("priceto") == "15000" and "pricefrom" not in autoscout.query


def test_a_merged_search_takes_over_what_the_old_searches_saw(tmp_path, monkeypatch):
    from price_bot.audit import watched_searches

    store = Store(tmp_path / "price_bot.sqlite3")
    old = [("autoscout24:old1", "cars_autoscout24_1", "a"), ("autoscout24:old2", "cars_autoscout24_2", "b")]
    for key, name, listing in old:
        store.register_search(key, "autoscout24", {}, [{"name": name}])
        store.record_baseline(key, [make_listing(listing)], 1000, None)
        store.touch_ok(key, 5000)
    store.close()
    cfg, _ = settings(tmp_path, monkeypatch, CHAT_ID4="-1001867633636", CHAT_ID5="-1002574788425")
    bot = Bot(cfg)
    autoscout = next(w for w in bot.watchers if w.source.name == "autoscout24")
    state = bot.store.get_search(autoscout.key)
    assert state.baselined_at == 1000 and state.last_ok_at == 5000  # catches up instead of a new baseline
    assert bot.store.seen_ids(autoscout.key, ["a", "b", "c"]) == {"a", "b"}
    watched = {s.key for s in watched_searches(bot.store, bot.subscriptions)}
    assert "autoscout24:old1" not in watched and autoscout.key in watched


def test_the_learned_request_rate_survives_a_restart(store):
    from types import SimpleNamespace

    from price_bot.http import RateLimiter

    bot = SimpleNamespace(store=store)
    first = RateLimiter(per_minute=24, burst=4, name="www.autoscout24.com")
    Bot._keep_rate(bot, "autoscout24", first)
    first.blocked()
    first.blocked()  # a block: 24 -> 19.2, saved
    after_restart = RateLimiter(per_minute=24, burst=4)
    Bot._keep_rate(bot, "autoscout24", after_restart)
    assert after_restart.per_minute == first.per_minute < 24
    assert after_restart.blocked_rate == 24


def test_the_night_report_goes_to_report_chat_id(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr("tests.test_runner_chats.KNOWN", KNOWN | {"-1009876543210"})
    cfg, sent = settings(
        tmp_path, monkeypatch, CHAT_ID4="-1001867633636", CHAT_ID5="-1002574788425", ADMIN_CHAT_ID="555",
        REPORT_CHAT_ID="-9876543210",  # without the -100 groups need: checked and corrected like the others
    )
    bot = Bot(cfg)
    assert bot.report_chat_id == "-1009876543210"
    monkeypatch.setattr(bot.nightly, "run", lambda: "🌙 Night report")
    monkeypatch.setattr("price_bot.runner.next_run", lambda at: 0)
    stop = threading.Event()
    waits = []

    def wait(seconds: float) -> bool:  # until 03:30, then a minute after the report: stop there
        waits.append(seconds)
        if len(waits) > 1:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(stop, "wait", wait)
    bot._nightly_loop(stop)
    assert ("-1009876543210", "🌙 Night report") in sent and ("555", "🌙 Night report") not in sent


def test_the_hourly_audit_goes_to_the_log_not_to_the_chat(tmp_path, monkeypatch, caplog):
    import logging
    import threading

    from price_bot.audit import AuditResult, Problem

    cfg, sent = settings(tmp_path, monkeypatch, CHAT_ID4="-1001867633636", CHAT_ID5="-1002574788425",
                         ADMIN_CHAT_ID="555")
    bot = Bot(cfg)
    sent.clear()  # the start-up messages
    missing = AuditResult("cars_2dehands_4", expected=2, delivered=1,
                          problems=[Problem("never_seen", "m9", "Car m9", "https://x/m9", 5000)])
    monkeypatch.setattr("price_bot.runner.run_audit", lambda *a, **k: [missing, AuditResult("cars_2dehands_5")])
    stop = threading.Event()
    waits = []

    def wait(seconds: float) -> bool:  # the first delay, then one audit, then stop
        waits.append(seconds)
        if len(waits) > 1:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(stop, "wait", wait)
    caplog.set_level(logging.INFO)
    bot._audit_loop(stop)
    assert sent == []  # the chat gets the statistics once a day (the night report)
    assert any(r.levelno == logging.WARNING and "cars_2dehands_4" in r.getMessage() for r in caplog.records)


def test_send_data_sends_the_history_of_sent_listings_to_the_admin_chat_once(tmp_path, monkeypatch):
    cfg, _ = settings(tmp_path, monkeypatch, CHAT_ID4="-1001867633636", CHAT_ID5="-1002574788425",
                      ADMIN_CHAT_ID="555", SEND_DATA="1")
    files = []
    monkeypatch.setattr(Telegram, "send_document",
                        lambda self, chat, name, data, caption="": files.append((chat, name)) or 1)
    bot = Bot(cfg)
    bot._send_data().join()
    assert [chat for chat, _ in files] == ["555"] and files[0][1].endswith(".jsonl.gz")
    bot._send_data().join()  # a restart with the same value: not again
    assert len(files) == 1
