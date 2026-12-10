from __future__ import annotations

import logging
import random
import re
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) " "Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8",
    # No "br": requests can only decode brotli when an extra package is installed.
    "Accept-Encoding": "gzip, deflate",
}
# Not 429: "too many requests" is not retried at once; the caller backs off.
RETRY_STATUSES = {500, 502, 503, 504}
BACKGROUND_RESERVE = 2  # tokens a background client leaves for the watchers
# A site that blocks (429 from AutoScout24, 403 "Request blocked" from 2dehands) gets fewer requests.
# A lone refusal is not enough: some addresses get an isolated 403 from 2dehands now and then at
# any rate (the next request is fine), while a real block persists. So the rate drops when:
BLOCKED = {403, 429}
REPEAT_S = {
    403: 60,  # 2dehands: the block persists (the next request within a minute is refused too)
    429: 15 * 60,  # AutoScout24 says "too many requests": persists, or comes again within 15 minutes
}
SLOW_DOWN = 0.8  # then the rate drops by 20% ...
BLOCK_COOLDOWN_S = 60  # ... once per block (the failed requests of one block count once)
RAISE_EVERY_S = 600  # without a block it rises again every 10 minutes ...
RAISE_STEP = 0.05  # ... by 5% of the configured rate,
HOLD_S = 2 * 3600  # but for 2 hours stays below the rate that was blocked:
HOLD_SHARE = 0.95  # at most 95% of it
MIN_SHARE = 0.25  # never below a quarter of the configured rate


class FetchError(Exception):
    """A request failed after all retries."""

    def __init__(self, message: str, status: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after  # seconds, when the site said how long to wait


class RateLimiter:
    """Token bucket shared by every client that talks to one host, with a rate that adapts.

    ``acquire(reserve=n)`` only takes a token while more than ``n`` are left, so background work
    (the audit) uses the spare capacity and never delays the watchers.

    The configured rate is the most it will use. The limit a site actually enforces is not
    published and differs between addresses (on Railway AutoScout24 blocked at a rate that ran
    fine elsewhere), so when the site blocks (``blocked()``: HTTP 429/403) the rate drops by 20%;
    without blocks it rises slowly again, but for 6 hours stays just below the rate that was
    blocked. It settles just under the address's limit instead of hitting it every few minutes.
    """

    def __init__(self, per_minute: float, burst: int, name: str = "", clock: Callable[[], float] = time.time):
        self.name = name
        self.max_rate = per_minute / 60.0
        self.rate = self.max_rate
        self.capacity = float(burst)
        self.tokens = float(burst)
        self.updated = time.monotonic()
        self.clock = clock  # wall clock for the adaptation (it is saved across restarts)
        self.changed_at = clock()
        self.blocked_at: Optional[float] = None
        self.blocked_rate: Optional[float] = None  # requests per minute when it was last blocked
        self.blocks = 0  # since start: the times it slowed down
        self.refusals = 0  # since start: refused requests (a block can be several)
        self._refused_at: Optional[float] = None
        self.on_change: Optional[Callable[["RateLimiter"], None]] = None
        self._lock = threading.Lock()

    @property
    def per_minute(self) -> float:
        return self.rate * 60.0

    def acquire(self, reserve: int = 0) -> float:
        """Block until a token is available; returns the seconds waited."""
        waited = 0.0
        while True:
            raised = False
            with self._lock:
                raised = self._maybe_raise()
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1 + reserve:
                    self.tokens -= 1
                    taken = True
                else:
                    taken = False
                    wait = max(0.001, (1 + reserve - self.tokens) / self.rate)  # > 0: rounding
            if raised:
                self._changed()
            if taken:
                return waited
            time.sleep(wait)
            waited += wait

    def blocked(self, status: int = 429) -> None:
        """The site refused a request as too many (HTTP 429/403): if it persists or comes again
        (``REPEAT_S``), use fewer from now on."""
        now = self.clock()
        with self._lock:
            self.refusals += 1
            previous, self._refused_at = self._refused_at, now
            lone = previous is None or now - previous > REPEAT_S.get(status, 60)
            if not lone and self.blocked_at is not None and now - self.blocked_at < BLOCK_COOLDOWN_S:
                return  # the same block: slowed down already
            if not lone:
                self.blocks += 1
                self.blocked_rate = self.per_minute
                self.blocked_at = self.changed_at = now
                self.rate = max(self.max_rate * MIN_SHARE, self.rate * SLOW_DOWN)
        if lone:
            log.info(
                "%s refused a request (HTTP %d) at %.1f requests/min; slowing down if it persists or repeats",
                self.name or "site",
                status,
                self.per_minute,
            )
            return
        log.warning(
            "%s blocked requests (HTTP %d) at %.1f requests/min: slowing down to %.1f/min (most %.0f/min)",
            self.name or "site",
            status,
            self.blocked_rate,
            self.per_minute,
            self.max_rate * 60,
        )
        self._changed()

    def _maybe_raise(self) -> bool:
        """Every RAISE_EVERY_S without a block, a step up (lock held)."""
        if self.rate >= self.max_rate:
            return False
        now = self.clock()
        if now - self.changed_at < RAISE_EVERY_S:
            return False
        ceiling = self.max_rate
        if self.blocked_at is not None and self.blocked_rate and now - self.blocked_at < HOLD_S:
            ceiling = min(ceiling, self.blocked_rate / 60.0 * HOLD_SHARE)
        rate = min(ceiling, self.rate + self.max_rate * RAISE_STEP)
        if rate <= self.rate:
            return False  # holding just below the rate that was blocked
        self.rate, self.changed_at = rate, now
        log.info("%s: no block for %.0f min, %.1f requests/min now", self.name or "site", RAISE_EVERY_S / 60,
                 self.per_minute)
        return True

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change(self)
            except Exception:
                log.exception("could not save the rate of %s", self.name)

    # Saved across restarts, so that a redeploy does not start by running into the limit again.
    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "rate": self.per_minute,
                "changed_at": self.changed_at,
                "blocked_at": self.blocked_at,
                "blocked_rate": self.blocked_rate,
            }

    def restore(self, state: dict[str, Any]) -> None:
        with self._lock:
            rate = float(state.get("rate") or 0) / 60.0
            if rate <= 0:
                return
            self.rate = min(self.max_rate, max(self.max_rate * MIN_SHARE, rate))
            self.changed_at = float(state.get("changed_at") or self.clock())
            self.blocked_at = state.get("blocked_at")
            self.blocked_rate = state.get("blocked_rate")


_limiters: dict[str, RateLimiter] = {}
_limiters_lock = threading.Lock()


def set_host_limit(host: str, per_minute: float, burst: int) -> RateLimiter:
    """Limit the request rate to ``host`` across every HttpClient of this process."""
    with _limiters_lock:
        _limiters[host] = limiter = RateLimiter(per_minute, burst, name=host)
    return limiter


def host_limiter(host: Optional[str]) -> Optional[RateLimiter]:
    return _limiters.get(host or "")


class HttpClient:
    """Small wrapper around a requests.Session: timeouts, retries with backoff, Retry-After,
    and the process-wide per-host rate limits set with ``set_host_limit``.

    One instance per thread (requests.Session is not guaranteed to be thread-safe).
    ``background=True`` marks low-priority traffic: it only uses spare rate-limit capacity.
    """

    def __init__(
        self,
        timeout: tuple[float, float] = (5.0, 20.0),
        retries: int = 2,
        backoff: float = 2.0,
        max_backoff: float = 30.0,
        min_interval: float = 0.0,
        background: bool = False,
    ):
        self.session = self._new_session()
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.max_backoff = max_backoff
        self.min_interval = min_interval
        self.reserve = BACKGROUND_RESERVE if background else 0
        self._last_request = 0.0
        self._lock = threading.Lock()
        self.requests = 0  # sent so far (retries included)

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            wait = self._last_request + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    def get(self, url: str, *, ok_statuses: tuple[int, ...] = (200,), **kwargs: Any) -> requests.Response:
        """GET with retries. Returns the response when its status is in ``ok_statuses``."""
        return self.request("GET", url, ok_statuses=ok_statuses, **kwargs)

    def request(
        self, method: str, url: str, *, ok_statuses: tuple[int, ...] = (200,), **kwargs: Any
    ) -> requests.Response:
        kwargs.setdefault("timeout", self.timeout)
        last_error: Optional[FetchError] = None
        limiter = host_limiter(urlsplit(url).hostname)
        for attempt in range(self.retries + 1):
            self._pace()
            if limiter is not None:
                limiter.acquire(self.reserve)
            self.requests += 1
            try:
                response = self.session.request(method, url, **kwargs)
            except requests.RequestException as exc:
                last_error = FetchError(f"{method} {_short(url)}: {type(exc).__name__}: {exc}")
                delay = self._delay(attempt)
            else:
                if response.status_code in ok_statuses:
                    return response
                last_error = FetchError(
                    f"{method} {_short(url)}: HTTP {response.status_code}{_reason(response)}",
                    response.status_code,
                    _seconds(response.headers.get("Retry-After")),
                )
                if response.status_code in BLOCKED and limiter is not None:
                    limiter.blocked(response.status_code)
                if response.status_code not in RETRY_STATUSES:
                    raise last_error
                delay = self._delay(attempt, response.headers.get("Retry-After"))
            if attempt < self.retries:
                log.debug("%s; retrying in %.1fs", last_error, delay)
                time.sleep(delay)
        assert last_error is not None
        raise last_error

    def reset_session(self) -> None:
        """Start over with a new session: no cookies and no open connections.

        Blocks can be tied to either. Behind a proxy with several outgoing addresses, a new
        connection can also leave from another address than the blocked one.
        """
        old, self.session = self.session, self._new_session()
        old.close()

    @staticmethod
    def _new_session() -> requests.Session:
        session = requests.Session()
        session.headers.update(DEFAULT_HEADERS)
        return session

    def get_json(self, url: str, **kwargs: Any) -> Any:
        response = self.get(url, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise FetchError(f"GET {_short(url)}: invalid JSON ({exc})", response.status_code) from exc

    def _delay(self, attempt: int, retry_after: Optional[str] = None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), self.max_backoff * 4)
            except ValueError:
                pass
        base = min(self.backoff * (2**attempt), self.max_backoff)
        return base * random.uniform(0.75, 1.25)


_TAGS_RE = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.IGNORECASE | re.DOTALL)
_SPACES_RE = re.compile(r"\s+")


def _seconds(value: Optional[str]) -> Optional[float]:
    """A Retry-After header in seconds (the HTTP-date form is not used by these sites)."""
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _short(url: str, limit: int = 160) -> str:
    """Shorten a URL but keep its end, where the page/offset parameters are."""
    return url if len(url) <= limit else url[: limit - 50] + "…" + url[-49:]


def _reason(response: Any, limit: int = 80) -> str:
    """A few words from an error page, e.g. CloudFront's "Request blocked"."""
    try:
        text = _SPACES_RE.sub(" ", _TAGS_RE.sub(" ", response.text or "")).strip()
    except Exception:
        return ""
    return f" ({text[:limit]})" if text else ""
