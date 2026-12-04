from tests.conftest import make_listing
from price_bot.delivery import MAX_ATTEMPTS, Alerter, ChatSender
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
