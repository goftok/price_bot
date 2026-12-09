from __future__ import annotations

import logging
import random
import re
import threading
import time
from typing import Any, Optional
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


class FetchError(Exception):
    """A request failed after all retries."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class RateLimiter:
    """Token bucket shared by every client that talks to one host.

    ``acquire(reserve=n)`` only takes a token while more than ``n`` are left, so background work
    (the audit) uses the spare capacity and never delays the watchers.
    """

    def __init__(self, per_minute: float, burst: int):
        self.rate = per_minute / 60.0
        self.capacity = float(burst)
        self.tokens = float(burst)
        self.updated = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, reserve: int = 0) -> float:
        """Block until a token is available; returns the seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1 + reserve:
                    self.tokens -= 1
                    return waited
                wait = (1 + reserve - self.tokens) / self.rate
            time.sleep(wait)
            waited += wait


_limiters: dict[str, RateLimiter] = {}
_limiters_lock = threading.Lock()


def set_host_limit(host: str, per_minute: float, burst: int) -> None:
    """Limit the request rate to ``host`` across every HttpClient of this process."""
    with _limiters_lock:
        _limiters[host] = RateLimiter(per_minute, burst)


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
                    f"{method} {_short(url)}: HTTP {response.status_code}{_reason(response)}", response.status_code
                )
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
