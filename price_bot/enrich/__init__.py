"""Optional extra information for a listing. Never allowed to block or break a delivery."""

from __future__ import annotations

import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import asdict, dataclass, replace
from typing import Callable, Optional

from price_bot.enrich.otomoto import Estimate, Otomoto
from price_bot.enrich.phone import OfferLookup
from price_bot.enrich.seller import SellerInfo, SellerLookup
from price_bot.http import HttpClient
from price_bot.models import Listing

log = logging.getLogger(__name__)

# The message is out before the lookups: what misses the first edit (``budget_s``) is added with a
# second edit when it arrives, if within this time (at busy hours the seller lookup waits for spare
# 2dehands requests; on Railway 262 of ~1400 a day missed 20 s and were dropped).
LATE_LIMIT_S = 5 * 60


@dataclass
class Enrichment:
    otomoto: Optional[Estimate] = None
    seller: Optional[SellerInfo] = None
    phone: Optional[str] = None  # AutoScout24: the seller's number(s), from the listing's page

    def to_dict(self) -> dict:
        return {"otomoto": asdict(self.otomoto) if self.otomoto else None,
                "seller": asdict(self.seller) if self.seller else None,
                "phone": self.phone}

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "Enrichment":
        data = data or {}
        return cls(
            otomoto=Estimate(**data["otomoto"]) if data.get("otomoto") else None,
            seller=SellerInfo(**data["seller"]) if data.get("seller") else None,
            phone=data.get("phone"),
        )


class Enricher:
    """Runs the lookups in the background with a time budget.

    If a lookup is slow, the message goes out without it rather than late.
    """

    def __init__(
        self,
        store=None,
        otomoto: bool = True,
        seller: bool = True,
        phone: bool = True,
        budget_s: float = 20.0,
        views_share: float = 0.0,
    ):
        self.budget_s = budget_s
        self.store = store
        # 2dehands: the listing's page right after it was sent, for a share of the listings: how often
        # it had been looked at before the bot's message (a speed comparison). Normal priority: the
        # read must come right away, or the count includes the views since.
        self.views_share = views_share
        self._views_page = None
        if views_share > 0:
            from price_bot.sources.twodehands import TwoDehands

            self._views_page = TwoDehands(HttpClient(timeout=(4, 8), retries=0))
        self._views_seen: dict[str, float] = {}
        self._views_lock = threading.Lock()
        self.otomoto = (
            Otomoto(HttpClient(timeout=(4, 8), retries=1, backoff=1, min_interval=0.15), store) if otomoto else None
        )
        # Same site as the 2dehands polls: only uses spare capacity of its request budget.
        seller_http = HttpClient(timeout=(4, 8), retries=1, backoff=1, background=True)
        self.seller = SellerLookup(seller_http) if seller else None
        # AutoScout24 listing pages: the phone number (and the creation time). Spare requests only too.
        offer_http = HttpClient(timeout=(4, 8), retries=1, backoff=1, background=True)
        self.offers = OfferLookup(offer_http) if phone else None
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="enrich")
        self._jobs = ThreadPoolExecutor(max_workers=4, thread_name_prefix="edit")

    @property
    def active(self) -> bool:
        return bool(self.otomoto or self.seller or self.offers)

    def enrich_later(self, listing: Listing, then: Callable[[Enrichment], None]) -> None:
        """Run the lookups in the background and pass the result on (the message is already out).
        A lookup that takes longer than ``budget_s`` is passed on again, complete, when it arrives."""

        def job() -> None:
            started = time.monotonic()
            result, pending = self._enrich(listing)
            then(result)
            for name, future in pending.items():
                # After the first edit, so that the complete one is the last.
                future.add_done_callback(lambda f, name=name: self._late(listing, name, f, result, then, started))

        self._jobs.submit(self._safe, job)

    def _late(self, listing: Listing, name: str, future, result: Enrichment, then, started: float) -> None:
        took = time.monotonic() - started
        value = None if future.cancelled() else future.result()
        if value is None:
            return
        if took > LATE_LIMIT_S:
            log.info("%s lookup for %s took %.0fs; the message stays without it", name, listing.id, took)
            return
        log.info("%s lookup for %s arrived after %.0fs; adding it", name, listing.id, took)
        self._jobs.submit(self._safe, then, replace(result, **{name: value}))

    def views_at_send(self, listing: Listing, sent_at: float) -> None:
        """For a share of the 2dehands listings: read the page now and keep its view count."""
        if self._views_page is None or listing.source != "2dehands" or not listing.url:
            return
        with self._views_lock:
            if listing.id in self._views_seen:  # sent to a second chat
                return
            if len(self._views_seen) > 5000:
                self._views_seen.clear()
            self._views_seen[listing.id] = sent_at
        if random.random() >= self.views_share:
            return
        self._pool.submit(self._safe, self._read_views, listing, sent_at)

    def _read_views(self, listing: Listing, sent_at: float) -> None:
        assert self._views_page is not None
        page = self._views_page.check_listing(listing.url)
        read_at = time.time()
        if page.views is None:
            return
        if self.store is not None:
            self.store.record_send_views(listing.source, listing.id, page.views, page.saves or 0, page.published_at,
                                         read_at)
        after = f"{sent_at - page.published_at:.0f} s after publication" if page.published_at else "?"
        log.info("2dehands %s: %d views, %d saves when sent (%s; page read %.1f s after sending; found at %s)",
                 listing.id, page.views, page.saves or 0, after, read_at - sent_at, listing.found_at())

    def warm_up(self) -> None:
        """Load reference data up front so the first listing is not slower."""
        if self.otomoto:
            self._pool.submit(self._safe, self.otomoto.taxonomy)
            self._pool.submit(self._safe, self.otomoto.pln_per_eur)

    def enrich(self, listing: Listing) -> Enrichment:
        return self._enrich(listing)[0]

    def _enrich(self, listing: Listing) -> tuple[Enrichment, dict]:
        """What the lookups found within ``budget_s``, and the lookups still running."""
        started = time.monotonic()
        futures = {}
        if self.otomoto:
            futures["otomoto"] = self._pool.submit(self._safe, self.otomoto.estimate, listing)
        if self.seller and listing.source == "2dehands" and listing.seller_id:
            futures["seller"] = self._pool.submit(self._safe, self.seller.get, listing.seller_id, listing.seller_name)
        if self.offers and listing.source == "autoscout24" and listing.url:
            futures["phone"] = self._pool.submit(self._safe, self._phone, listing)
        result = Enrichment()
        pending = {}
        for name, future in futures.items():
            remaining = max(0.0, self.budget_s - (time.monotonic() - started))
            try:
                setattr(result, name, future.result(timeout=remaining))
            except FutureTimeout:
                log.info("%s lookup for %s exceeded %.0fs; adding it when it arrives", name, listing.id,
                         self.budget_s)
                pending[name] = future
        return result, pending

    def _phone(self, listing: Listing) -> Optional[str]:
        assert self.offers is not None
        offer = self.offers.get(listing.url)
        if offer is None:
            return None
        if offer.created_at and self.store is not None:  # the exact creation time, for the night report
            from price_bot.store import ACTIVE

            self.store.record_check(listing.source, listing.id, ACTIVE, offer.created_at, time.time())
        return ", ".join(offer.phones) or None

    @staticmethod
    def _safe(fn, *args):
        try:
            return fn(*args)
        except Exception as exc:
            log.warning("enrichment %s failed: %r", getattr(fn, "__qualname__", fn), exc)
            return None

    def close(self) -> None:
        self._jobs.shutdown(wait=False, cancel_futures=True)
        self._pool.shutdown(wait=False, cancel_futures=True)
