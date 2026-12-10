import pytest

from tests.conftest import load_fixture, make_listing
from price_bot.enrich import Enrichment
from price_bot.enrich.otomoto import Estimate
from price_bot.enrich.seller import SellerInfo
from price_bot.messages import CAPTION_LIMIT, OutgoingMessage, build_message
from price_bot.sources import twodehands
from price_bot.telegram import BadRequest, ChatMigrated, PermanentError, RetryLater, Telegram
from price_bot.textutil import tg_len

HERENT = ("Herent", (50.9093, 4.6774))


def test_message_escapes_html_and_fits_caption():
    page = load_fixture("twodehands_page.json")
    for raw in page["listings"]:
        listing = twodehands.parse_listing(raw)
        listing.description = (listing.description or "") + " <b>&amp; " * 300
        msg = build_message(listing, Enrichment(), HERENT)
        assert tg_len(msg.plain) <= CAPTION_LIMIT
        assert "<b>&amp;" not in msg.html.replace("<b>" + "", "", 1)  # user text never becomes markup
        assert msg.html.startswith("<b>") and msg.buttons[0][0] == "2dehands"


def test_message_content():
    listing = make_listing(
        "m1",
        1,
        price=4500,
        title="Opel Corsa <1.2> & co",
        model="Corsa",
        year=2012,
        year_guessed=True,
        mileage_km=150000,
        fuel="Benzine",
        transmission="manual",
        city="Leuven",
        country="België",
        lat=50.88,
        lon=4.70,
        description="Nette wagen",
        seller_name="Jan",
        price_type="MIN_BID",
    )
    enrichment = Enrichment(
        otomoto=Estimate("https://www.otomoto.pl/x", 6000, 7500, 5), seller=SellerInfo("16 jaar", 2, 5)
    )
    msg = build_message(listing, enrichment, HERENT)
    lines = msg.plain.split("\n")
    assert lines[0] == "Opel Corsa <1.2> & co"
    assert "<b>Opel Corsa &lt;1.2&gt; &amp; co</b>" in msg.html
    assert "🇧🇪 €4500 (bieden vanaf)" in lines
    assert "🇵🇱 €6000-7500" in lines
    assert "💰 Low v6" in lines
    assert "📅 2012 (regex)" in lines
    assert "🛣️ 150000 km" in lines
    assert "📞 16 jaar, 2 reviews ★5. Jan" in lines
    assert any(item.startswith("📍 Herent: ") for item in lines)
    assert lines[-1] == "#bmw"
    assert msg.buttons == [("2dehands", "https://example.test/m1"), ("Otomoto", "https://www.otomoto.pl/x")]


def test_message_for_bid_without_price():
    msg = build_message(make_listing("m1", price=0, price_type="FAST_BID"))
    assert "🇧🇪 Bieden" in msg.plain.split("\n")


# --------------------------------------------------------------------- Telegram


class FakeTelegramSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json, timeout):
        self.calls.append((url.rsplit("/", 1)[-1], json))
        status, body = self.responses.pop(0)

        class R:
            status_code = status

            @staticmethod
            def json():
                return body

        return R()


def client(responses):
    tg = Telegram("TOKEN")
    tg.session = FakeTelegramSession(responses)
    return tg


MSG = OutgoingMessage(html="<b>t</b>", plain="t", photo_url="https://img/x.jpg", buttons=[("2dehands", "https://u")])
OK = (200, {"ok": True, "result": {"message_id": 7}})


def err(code, description, **params):
    return (code, {"ok": False, "error_code": code, "description": description, "parameters": params})


def test_send_photo_with_buttons():
    tg = client([OK])
    assert tg.send_listing("1", MSG) == 7
    method, payload = tg.session.calls[0]
    assert method == "sendPhoto" and payload["parse_mode"] == "HTML" and payload["caption"] == "<b>t</b>"
    assert payload["reply_markup"] == {"inline_keyboard": [[{"text": "2dehands", "url": "https://u"}]]}


def test_photo_rejected_falls_back_to_text():
    tg = client([err(400, "Bad Request: wrong type of the web page content"), OK])
    assert tg.send_listing("1", MSG) == 7
    assert [c[0] for c in tg.session.calls] == ["sendPhoto", "sendMessage"]
    assert tg.session.calls[1][1]["text"] == "<b>t</b>"


def test_unparseable_html_is_resent_as_plain_text():
    tg = client([err(400, "Bad Request: can't parse entities: unsupported start tag"), OK])
    assert tg.send_listing("1", MSG) == 7
    second = tg.session.calls[1][1]
    assert second["caption"] == "t" and "parse_mode" not in second


def test_rate_limit_raises_retry_later():
    tg = client([err(429, "Too Many Requests: retry after 35", retry_after=35)])
    with pytest.raises(RetryLater) as info:
        tg.send_listing("1", MSG)
    assert info.value.seconds == 36 and info.value.rate_limited


def test_server_error_and_network_error_are_retryable():
    tg = client([err(502, "Bad Gateway")])
    with pytest.raises(RetryLater):
        tg.send_listing("1", MSG)

    class Boom:
        def post(self, *a, **k):
            import requests

            raise requests.ConnectionError("down")

    tg.session = Boom()
    with pytest.raises(RetryLater):
        tg.send_listing("1", MSG)


def test_migrated_chat():
    tg = client([err(400, "Bad Request: group chat was upgraded to a supergroup chat", migrate_to_chat_id=-1001)])
    with pytest.raises(ChatMigrated) as info:
        tg.send_listing("1", MSG)
    assert info.value.new_chat_id == "-1001"


def test_kicked_bot_is_permanent():
    tg = client([err(403, "Forbidden: bot was kicked from the group chat")])
    with pytest.raises(PermanentError):
        tg.send_listing("1", MSG)


def test_unknown_bad_request_on_photo_tries_text_then_raises():
    tg = client([err(400, "Bad Request: chat not found"), err(400, "Bad Request: chat not found")])
    with pytest.raises(BadRequest):
        tg.send_listing("1", MSG)


def test_dry_run_sends_nothing():
    tg = Telegram(None, dry_run=True)
    assert tg.send_listing("1", MSG) < 0
    with pytest.raises(ValueError):
        Telegram(None)


CHAT_OK = (200, {"ok": True, "result": {"id": -1001867633636, "type": "supergroup"}})


def test_resolve_chat_keeps_a_good_id():
    tg = client([CHAT_OK])
    assert tg.resolve_chat("-1001867633636") == ("-1001867633636", None)


def test_resolve_chat_adds_the_prefix_telegram_web_leaves_out():
    tg = client([err(400, "Bad Request: chat not found"), CHAT_OK])
    chat, problem = tg.resolve_chat("-1867633636")
    assert chat == "-1001867633636" and "-1001867633636" in problem
    assert [payload["chat_id"] for _, payload in tg.session.calls] == ["-1867633636", "-1001867633636"]


def test_resolve_chat_explains_an_unknown_chat():
    tg = client([err(400, "Bad Request: chat not found"), err(400, "Bad Request: chat not found")])
    chat, problem = tg.resolve_chat("-1867633636")
    assert chat == "-1867633636" and "chat not found" in problem and "member" in problem


def test_resolve_chat_does_not_judge_when_telegram_is_down():
    tg = client([(502, {"ok": False, "error_code": 502, "description": "Bad Gateway"})])
    assert tg.resolve_chat("-1867633636") == ("-1867633636", None)


def test_edit_listing_edits_the_caption_of_a_photo():
    tg = client([OK])
    tg.edit_listing("1", 7, MSG)
    method, payload = tg.session.calls[0]
    assert method == "editMessageCaption" and payload["message_id"] == 7 and payload["caption"] == "<b>t</b>"
    assert payload["reply_markup"]["inline_keyboard"][0][0]["text"] == "2dehands"


def test_edit_listing_falls_back_to_text_when_the_photo_was_refused():
    tg = client([err(400, "Bad Request: there is no caption in the message to edit"), OK])
    tg.edit_listing("1", 7, MSG)
    assert [c[0] for c in tg.session.calls] == ["editMessageCaption", "editMessageText"]


def test_edit_listing_ignores_not_modified():
    tg = client([err(400, "Bad Request: message is not modified")])
    tg.edit_listing("1", 7, MSG)
