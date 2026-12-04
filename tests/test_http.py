import pytest
import requests

from price_bot import http as http_module
from price_bot.http import DEFAULT_HEADERS, FetchError, HttpClient, RateLimiter


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(http_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(http_module.time, "sleep", clock.sleep)
    return clock


def test_rate_limiter_allows_a_burst_then_paces(clock):
    limiter = RateLimiter(per_minute=12, burst=3)  # one token every 5 s
    for _ in range(3):
        assert limiter.acquire() == 0
    assert limiter.acquire() == pytest.approx(5)
    assert limiter.acquire() == pytest.approx(5)


def test_rate_limiter_background_work_leaves_a_reserve(clock):
    limiter = RateLimiter(per_minute=12, burst=3)
    assert limiter.acquire(reserve=2) == 0  # 3 tokens: one may go to background work
    assert limiter.acquire(reserve=2) == pytest.approx(5)  # then it waits until 3 are there again
    assert limiter.acquire() == 0  # the watchers still have their 2
    assert limiter.acquire() == 0


class FakeResponse:
    def __init__(self, status: int, text: str = ""):
        self.status_code = status
        self.text = text
        self.headers: dict[str, str] = {}


def scripted(client: HttpClient, statuses: list[int]) -> list[str]:
    calls: list[str] = []

    def request(method, url, **_kw):
        calls.append(url)
        return FakeResponse(statuses.pop(0))

    client.session.request = request
    return calls


def test_http_client_retries_server_errors(clock):
    client = HttpClient(retries=2)
    calls = scripted(client, [503, 502, 200])
    assert client.get("https://example.com/a").status_code == 200
    assert len(calls) == 3


def test_http_client_does_not_retry_a_block(clock):
    client = HttpClient(retries=2)
    calls = scripted(client, [403, 200])
    with pytest.raises(FetchError) as info:
        client.get("https://example.com/a")
    assert info.value.status == 403 and len(calls) == 1


def test_reset_session_drops_cookies_and_connections():
    client = HttpClient()
    old = client.session
    old.cookies.set("token", "x")
    closed = []
    old.close = lambda: closed.append(True)

    client.reset_session()

    assert client.session is not old and isinstance(client.session, requests.Session)
    assert closed == [True]
    assert not client.session.cookies
    assert all(client.session.headers[k] == v for k, v in DEFAULT_HEADERS.items())
