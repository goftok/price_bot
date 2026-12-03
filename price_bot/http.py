from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any, Optional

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
RETRY_STATUSES = {429, 500, 502, 503, 504}


class FetchError(Exception):
    """A request failed after all retries."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class HttpClient:
    """Small wrapper around a requests.Session: timeouts, retries with backoff, Retry-After.

    One instance per thread (requests.Session is not guaranteed to be thread-safe).
    """

    def __init__(
        self,
        timeout: tuple[float, float] = (5.0, 20.0),
        retries: int = 2,
        backoff: float = 2.0,
        max_backoff: float = 30.0,
        min_interval: float = 0.0,
    ):
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.max_backoff = max_backoff
        self.min_interval = min_interval
        self._last_request = 0.0
        self._lock = threading.Lock()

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
        for attempt in range(self.retries + 1):
            self._pace()
            try:
                response = self.session.request(method, url, **kwargs)
            except requests.RequestException as exc:
                last_error = FetchError(f"{method} {_short(url)}: {type(exc).__name__}: {exc}")
                delay = self._delay(attempt)
            else:
                if response.status_code in ok_statuses:
                    return response
                last_error = FetchError(f"{method} {_short(url)}: HTTP {response.status_code}", response.status_code)
                if response.status_code not in RETRY_STATUSES:
                    raise last_error
                delay = self._delay(attempt, response.headers.get("Retry-After"))
            if attempt < self.retries:
                log.debug("%s; retrying in %.1fs", last_error, delay)
                time.sleep(delay)
        assert last_error is not None
        raise last_error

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


def _short(url: str, limit: int = 140) -> str:
    return url if len(url) <= limit else url[:limit] + "…"
