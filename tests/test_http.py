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


# ------------------------------------------------------------------ the rate adapts to blocks


class WallClock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def test_a_429_slows_down_when_it_persists_or_repeats_once_per_block():
    wall = WallClock()
    limiter = RateLimiter(per_minute=20, burst=4, name="site", clock=wall)
    limiter.blocked(429)
    assert limiter.per_minute == 20 and limiter.blocks == 0  # a lone refusal: only noted
    wall.now += 4
    limiter.blocked(429)  # the next request is refused too: a block
    assert limiter.per_minute == pytest.approx(16) and limiter.blocks == 1
    wall.now += 30
    limiter.blocked(429)  # still the same block
    assert limiter.per_minute == pytest.approx(16) and limiter.blocks == 1
    wall.now += 10 * 60
    limiter.blocked(429)  # again within 15 minutes: still too fast
    assert limiter.per_minute == pytest.approx(12.8) and limiter.blocks == 2
    wall.now += 30 * 60
    limiter.blocked(429)  # half an hour later, alone: only noted
    assert limiter.per_minute == pytest.approx(12.8) and limiter.refusals == 5


def test_an_isolated_403_now_and_then_does_not_slow_2dehands_down():
    wall = WallClock()
    limiter = RateLimiter(per_minute=26, burst=4, clock=wall)
    for _ in range(4):  # seen live on one address: single 403s minutes apart, the next request fine
        limiter.blocked(403)
        wall.now += 5 * 60
    assert limiter.per_minute == 26
    limiter.blocked(403)
    wall.now += 5
    limiter.blocked(403)  # a real block: it persists
    assert limiter.per_minute == pytest.approx(20.8)


def test_the_rate_never_drops_below_a_quarter():
    wall = WallClock()
    limiter = RateLimiter(per_minute=20, burst=4, clock=wall)
    for _ in range(20):
        limiter.blocked()
        wall.now += 61
    assert limiter.per_minute == pytest.approx(5)


def test_without_blocks_the_rate_rises_but_stays_below_the_blocked_rate_for_hours(clock):
    wall = WallClock()
    limiter = RateLimiter(per_minute=20, burst=4, clock=wall)
    limiter.blocked()
    limiter.blocked()  # a block at 20/min -> 16
    rates = []
    for _ in range(11):  # almost two hours without a block
        wall.now += 601
        limiter.acquire()
        rates.append(round(limiter.per_minute, 2))
    assert rates[:3] == [17, 18, 19] and max(rates) == 19  # 95% of the 20 that was blocked
    wall.now += 3600
    limiter.acquire()
    assert limiter.per_minute == pytest.approx(20)  # hours later it tries the full rate again
    wall.now += 601
    limiter.acquire()
    assert limiter.per_minute == pytest.approx(20)  # never above the configured rate


def test_the_learned_rate_is_saved_and_restored():
    wall = WallClock()
    saved = []
    limiter = RateLimiter(per_minute=24, burst=4, clock=wall)
    limiter.on_change = lambda lim: saved.append(lim.state())
    limiter.blocked()
    limiter.blocked()
    assert saved[-1]["rate"] == pytest.approx(19.2) and saved[-1]["blocked_rate"] == pytest.approx(24)

    again = RateLimiter(per_minute=24, burst=4, clock=wall)
    again.restore(saved[-1])
    assert again.per_minute == pytest.approx(19.2) and again.blocked_rate == pytest.approx(24)
    lower = RateLimiter(per_minute=12, burst=4, clock=wall)  # RATE_LIMIT lowered meanwhile
    lower.restore(saved[-1])
    assert lower.per_minute == pytest.approx(12)


def test_a_429_or_403_slows_the_host_down_and_retry_after_is_kept(clock):
    limiter = http_module.set_host_limit("blocking.test", 30, burst=4)
    client = HttpClient(retries=2)
    calls = []

    def request(method, url, **_kw):
        calls.append(url)
        response = FakeResponse(429)
        response.headers["Retry-After"] = "30"
        return response

    client.session.request = request
    with pytest.raises(FetchError) as info:
        client.get("https://blocking.test/lst")
    assert len(calls) == 1 and info.value.status == 429 and info.value.retry_after == 30
    assert limiter.per_minute == 30 and limiter.refusals == 1  # one refusal: noted
    with pytest.raises(FetchError):
        client.get("https://blocking.test/lst")
    assert limiter.per_minute == pytest.approx(24) and limiter.blocks == 1  # it persists: slower
    http_module._limiters.pop("blocking.test")
