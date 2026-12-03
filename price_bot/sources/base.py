from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from price_bot.http import HttpClient
from price_bot.models import Filters, Listing


class SourceError(Exception):
    """The site answered, but not with something we understand."""


@dataclass
class Page:
    listings: list[Listing]
    has_more: bool
    total: Optional[int] = None
    raw_count: int = 0
    skipped: list[str] = field(default_factory=list)  # ids we could not parse


class Source(ABC):
    """A marketplace search API.

    Results must be ordered newest first. The watcher always scans ``min_pages`` pages, keeps
    going until a page contains organic listings it has already seen (or ``max_pages``), and
    every few polls scans ``deep_pages`` pages to pick up listings that appeared out of order.
    """

    name: str = ""
    label: str = ""  # button text
    page_size: int = 30
    min_pages: int = 1
    max_pages: int = 10
    deep_pages: int = 3
    baseline_pages: int = 3
    audit_pages: int = 16
    monotonic_ids: bool = False  # ids grow with publication time (enables the baseline floor)

    def __init__(self, http: HttpClient):
        self.http = http

    @classmethod
    def effective_query(cls, query: dict[str, Any], filters: Filters) -> dict[str, Any]:
        """The query actually sent to the site for a config (may add server-side filters)."""
        return dict(query)

    def audit_queries(self, query: dict[str, Any], filters: list[Filters]) -> list[dict[str, Any]]:
        """Queries crawled by the audit to independently find every listing (union of results)."""
        return [dict(query)]

    @abstractmethod
    def fetch_page(self, query: dict[str, Any], page: int, *, audit: bool = False) -> Page:
        """Fetch page ``page`` (0-based) of the search."""
