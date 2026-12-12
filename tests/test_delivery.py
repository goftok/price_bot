from tests.conftest import make_listing
from price_bot.delivery import MAX_ATTEMPTS, Alerter, ChatSender
from price_bot.enrich import Enrichment
from price_bot.enrich.otomoto import Estimate
from price_bot.enrich.seller import SellerInfo
from price_bot.models import Filters, Subscription
from price_bot.store import FAILED, MATCHED, PENDING, SENT
from price_bot.telegram import BadRequest, ChatMigrated, RetryLater


class FakeTelegram:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.sent = []
        self.texts = []

    def send_listing(self, chat_id, message):
        outcome = self.outcomes.pop(0) if self.outcomes else 1
        if isinstance(outcome, Exception):
            raise outcome
        self.sent.append((chat_id, message))
        return outcome

    def send_text(self, chat_id, text, html=False):
        self.texts.append((chat_id, text))

    def edit_listing(self, chat_id, message_id, message):
        outcome = self.edit_outcomes.pop(0) if getattr(self, "edit_outcomes", None) else None
        if isinstance(outcome, Exception):
            raise outcome
        self.edits = getattr(self, "edits", []) + [(chat_id, message_id, message)]


class InstantEnricher:
    """Runs the 'background' lookups right away."""

    active = True

    def __init__(self, enrichment):
        self.enrichment = enrichment
        self.calls = 0

    def enrich_later(self, listing, then):
        self.calls += 1
        then(self.enrichment)

    def views_at_send(self, listing, sent_at):
        pass


def setup(store, outcomes):
    store.register_search("k", "2dehands", {}, [])
    store.record_listing("k", make_listing("m1", 1), 0, MATCHED, None, [("cheap", "c1")])
    telegram = FakeTelegram(outcomes)
    subs = {"cheap": Subscription("cheap", "c1", Filters())}
    alerter = Alerter(telegram, "admin", throttle_s=0)
    return ChatSender("c1", store, telegram, None, subs, alerter), telegram


def status(store):
    return store.deliveries_for("cheap")["m1"]


def test_successful_delivery(store):
    sender, telegram = setup(store, [99])
    sender.deliver(store.next_pending("c1", 10))
    assert status(store)["status"] == SENT and status(store)["message_id"] == 99
    assert telegram.sent[0][0] == "c1"


def test_rate_limit_defers_without_counting_an_attempt(store):
    sender, _ = setup(store, [RetryLater(30, "429", rate_limited=True)])
    pause = sender.deliver(store.next_pending("c1", 10))
    row = status(store)
    assert pause == 30 and row["status"] == PENDING and row["attempts"] == 0 and row["next_attempt_at"] > 10


def test_repeated_rejection_eventually_fails_and_alerts(store):
    sender, telegram = setup(store, [BadRequest("Bad Request: chat not found")] * MAX_ATTEMPTS)
    for _ in range(MAX_ATTEMPTS):
        sender.deliver(store.next_pending("c1", 10**12))
    assert status(store)["status"] == FAILED
    assert any("Could not deliver" in t for _, t in telegram.texts)


def test_migrated_chat_keeps_queue_and_sends_to_new_id(store):
    sender, telegram = setup(store, [ChatMigrated("-100", "upgraded"), 5])
    sender.deliver(store.next_pending("c1", 10))
    sender.deliver(store.next_pending("c1", 10))
    assert telegram.sent[0][0] == "-100"
    assert status(store)["status"] == SENT
    assert any("-100" in t for _, t in telegram.texts)


def test_alerter_throttles():
    telegram = FakeTelegram([])
    alerter = Alerter(telegram, "admin", throttle_s=3600)
    alerter.alert("x", "one")
    alerter.alert("x", "two")
    alerter.alert("y", "three")
    assert [t for _, t in telegram.texts] == ["one", "three"]
    Alerter(telegram, None).alert("z", "nowhere")  # no admin chat: only logged


ESTIMATE = Estimate("https://www.otomoto.pl/x", 4000, 5000, 6)


def test_the_message_goes_out_first_and_the_price_comparison_is_added_after(store):
    sender, telegram = setup(store, [42])
    sender.enricher = InstantEnricher(Enrichment(otomoto=ESTIMATE, seller=SellerInfo("3 jaar", 2, 5.0)))
    sender.deliver(store.next_pending("c1", 10))
    _, first = telegram.sent[0]
    assert "🇵🇱" not in first.plain and [b[0] for b in first.buttons] == ["2dehands"]
    assert status(store)["status"] == SENT
    (chat, message_id, edited), = telegram.edits
    assert (chat, message_id) == ("c1", 42)
    assert "🇵🇱 €4000-5000" in edited.plain and "3 jaar, 2 reviews" in edited.plain
    assert [b[0] for b in edited.buttons] == ["2dehands", "Otomoto"]


def test_nothing_found_means_no_edit(store):
    sender, telegram = setup(store, [42])
    sender.enricher = InstantEnricher(Enrichment())
    sender.deliver(store.next_pending("c1", 10))
    assert telegram.sent and not getattr(telegram, "edits", [])


def test_a_failed_edit_does_not_undo_the_delivery(store, monkeypatch):
    monkeypatch.setattr("price_bot.delivery.time.sleep", lambda s: None)
    sender, telegram = setup(store, [42])
    telegram.edit_outcomes = [
        RetryLater(3, "429", rate_limited=True),
        BadRequest("Bad Request: message to edit not found"),
    ]
    sender.enricher = InstantEnricher(Enrichment(otomoto=ESTIMATE))
    sender.deliver(store.next_pending("c1", 10))
    assert status(store)["status"] == SENT and not getattr(telegram, "edits", [])


def test_a_sender_wakes_up_when_a_listing_is_queued(store):
    import threading
    import time as clock

    sender, telegram = setup(store, [])
    sender.deliver(store.next_pending("c1", 10))  # the listing from setup
    stop = threading.Event()
    worker = threading.Thread(target=sender.run, args=(stop,), daemon=True)
    worker.start()
    clock.sleep(0.2)  # idle, waiting
    queued = clock.monotonic()
    store.record_listing("k", make_listing("m2", 2), clock.time(), MATCHED, None, [("cheap", "c1")])
    while len(telegram.sent) < 2 and clock.monotonic() - queued < 2:
        clock.sleep(0.005)
    stop.set()
    assert len(telegram.sent) == 2 and clock.monotonic() - queued < 0.2
