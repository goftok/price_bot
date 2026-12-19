import gzip
import json

from tests.conftest import make_listing
from price_bot.export import rows, send_once, write
from price_bot.sold import read_inputs
from price_bot.store import GONE, MATCHED
from price_bot.telegram import Telegram

SENT = 1_797_613_371.0  # 2026-12-18 17:02:51 UTC
NIGHT = SENT + 9 * 3600 + 38 * 60  # 2026-12-19 02:41:xx


def sent(store, listing_id, n, chat="cars_2dehands_4"):
    listing = make_listing(listing_id, n, seller_id=f"6100{n}", seller_name=f"Seller {n}", title=f"Car {n}")
    listing.url = f"https://www.2dehands.be/v/auto-s/x/{listing_id}-car"
    store.record_listing("k", listing, SENT + n, MATCHED, {}, [(chat, "chat-4")])
    delivery = store.next_pending("chat-4", SENT + n)
    store.mark_sent(delivery.id, 100 + n, SENT + n)
    return delivery


def history(store):
    store.register_search("k", "2dehands", {}, [{"name": "cars_2dehands_4"}])
    gone = sent(store, "m2478382182", 1)
    sent(store, "m2478382183", 2)
    store.set_marked(gone.id, GONE)
    store.record_check("2dehands", "m2478382182", GONE, None, NIGHT)
    store.record_send_views("2dehands", "m2478382183", 4, 1, SENT - 9, SENT + 3)


def test_the_history_has_every_sent_listing_with_its_seller_and_marks(store):
    history(store)
    gone, online = list(rows(store, batch=1))  # one at a time: the paging works
    assert (gone["id"], gone["seller_id"], gone["seller_name"], gone["chat"]) == (
        "m2478382182", "61001", "Seller 1", "cars_2dehands_4")
    assert (gone["sent_at"], gone["marked"]) == ("2026-12-18 17:02:52", GONE)
    assert gone["marked_at"] == "2026-12-19 02:40:51"  # the night check that found it gone
    assert (online["marked"], online["marked_at"]) == (None, None)
    assert (online["views_at_send"], online["saves_at_send"]) == (4, 1)


class FakeTelegram:
    def __init__(self):
        self.files = []

    def send_document(self, chat_id, filename, data, caption=""):
        self.files.append((chat_id, filename, data, caption))
        return 1


def test_send_data_sends_the_file_once_per_value(store, tmp_path):
    history(store)
    telegram = FakeTelegram()
    assert send_once(store, telegram, "admin", "1", tmp_path)
    (chat, name, data, caption), = telegram.files
    assert chat == "admin" and name.endswith(".jsonl.gz")
    assert caption.startswith("📦 2 sent listings, 1 of them marked no longer online")
    assert [json.loads(line)["id"] for line in gzip.decompress(data).decode().splitlines()] == [
        "m2478382182", "m2478382183"]
    assert not send_once(store, telegram, "admin", "1", tmp_path)  # restarts don't send it again
    assert send_once(store, telegram, "admin", "2", tmp_path)  # another value does
    assert not send_once(store, telegram, None, "3", tmp_path)  # nowhere to send it
    assert len(telegram.files) == 2


def test_the_sold_script_reads_the_history_and_the_database(store, tmp_path):
    history(store)
    path = tmp_path / "sent-listings.jsonl.gz"
    assert write(store, path) == (2, 1)
    for source in (path, store.path):
        seen = read_inputs([source])
        gone = seen["m2478382182"]
        assert (gone.marked, gone.marked_at, gone.sent_at) == (GONE, "2026-12-19 02:40", "2026-12-18 17:02")
        assert (gone.seller_id, gone.chats, gone.title) == ("61001", {"cars_2dehands_4"}, "Car 1")
        assert seen["m2478382183"].views_at_send == 4


class FakeSession:
    def __init__(self):
        self.calls = []

    def post(self, url, data=None, files=None, timeout=None, json=None):
        self.calls.append((url.rsplit("/", 1)[-1], data, files))

        class Response:
            @staticmethod
            def json():
                return {"ok": True, "result": {"message_id": 7}}
        return Response()


def test_telegram_sends_a_file():
    telegram = Telegram("token")
    telegram.session = FakeSession()
    assert telegram.send_document("admin", "x.jsonl.gz", b"data", "caption") == 7
    (method, data, files), = telegram.session.calls
    assert method == "sendDocument" and data == {"chat_id": "admin", "caption": "caption"}
    assert files == {"document": ("x.jsonl.gz", b"data")}
