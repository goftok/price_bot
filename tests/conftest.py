from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from price_bot.http import FetchError
from price_bot.models import Listing
from price_bot.sources.base import Page, Source
from price_bot.sources.twodehands import TwoDehands
from price_bot.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _no_recheck_pause(monkeypatch):
    monkeypatch.setattr(TwoDehands, "recheck_pause", 0)


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def pytest_configure(config):
    config.addinivalue_line("markers", "live: talks to the real websites (run with: pytest -m live)")


def pytest_collection_modifyitems(config, items):
    if "live" in (config.getoption("-m") or ""):
        return
    skip = pytest.mark.skip(reason="live test; run with -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


class FakeResponse:
    def __init__(self, status: int = 200, body: Any = None, text: Optional[str] = None, headers=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeHttp:
    """Stands in for HttpClient: routes URLs to handlers and records calls."""

    def __init__(self, handler: Callable[[str], FakeResponse]):
        self.handler = handler
        self.calls: list[str] = []
        self.resets = 0

    def reset_session(self) -> None:
        self.resets += 1

    def get(self, url: str, ok_statuses=(200,), **_kw) -> FakeResponse:
        self.calls.append(url)
        response = self.handler(url)
        if response.status_code not in ok_statuses:
            raise FetchError(f"HTTP {response.status_code}", response.status_code)
        return response

    def get_json(self, url: str, **kw) -> Any:
        return self.get(url, **kw).json()


def make_listing(
    id: str,
    sort_key: Optional[int] = None,
    price: Optional[int] = 5000,
    promoted: bool = False,
    source: str = "2dehands",
    **kw,
) -> Listing:
    return Listing(
        source=source,
        id=id,
        url=f"https://example.test/{id}",
        title=kw.pop("title", f"Car {id}"),
        price_eur=price,
        promoted=promoted,
        sort_key=sort_key,
        make_slug=kw.pop("make_slug", "bmw"),
        **kw,
    )


class ScriptedSource(Source):
    """A source whose pages are whatever the test puts in ``self.pages`` (newest first)."""

    name = "fake"
    page_size = 3
    min_pages = 1
    max_pages = 5
    deep_pages = 2
    baseline_pages = 2
    audit_pages = 5

    def __init__(self, listings: Optional[list[Listing]] = None, monotonic: bool = True):
        super().__init__(http=None)
        self.listings = listings or []
        self.monotonic_ids = monotonic
        self.fetched: list[int] = []

    def fetch_page(self, query, page: int, *, audit: bool = False) -> Page:
        self.fetched.append(page)
        size = 100 if audit else self.page_size
        chunk = self.listings[page * size : (page + 1) * size]
        return Page(listings=list(chunk), has_more=(page + 1) * size < len(self.listings))


@pytest.fixture
def store(tmp_path) -> Store:
    s = Store(tmp_path / "test.sqlite3")
    yield s
    s.close()
