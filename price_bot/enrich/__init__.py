"""Optional extra information for a listing. Never allowed to block or break a delivery."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import asdict, dataclass
from typing import Callable, Optional

from price_bot.enrich.otomoto import Estimate, Otomoto
from price_bot.enrich.seller import SellerInfo, SellerLookup
from price_bot.http import HttpClient
from price_bot.models import Listing

log = logging.getLogger(__name__)


@dataclass
class Enrichment:
    otomoto: Optional[Estimate] = None
    seller: Optional[SellerInfo] = None

    def to_dict(self) -> dict:
        return {"otomoto": asdict(self.otomoto) if self.otomoto else None,
                "seller": asdict(self.seller) if self.seller else None}

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "Enrichment":
        data = data or {}
        return cls(
            otomoto=Estimate(**data["otomoto"]) if data.get("otomoto") else None,
            seller=SellerInfo(**data["seller"]) if data.get("seller") else None,
        )


class Enricher:
    """Runs the lookups in the background with a time budget.

    If a lookup is slow, the message goes out without it rather than late.
    """

    def __init__(self, store=None, otomoto: bool = True, seller: bool = True, budget_s: float = 20.0):
        self.budget_s = budget_s
        self.otomoto = (
            Otomoto(HttpClient(timeout=(4, 8), retries=1, backoff=1, min_interval=0.15), store) if otomoto else None
        )
        # Same site as the 2dehands polls: only uses spare capacity of its request budget.
        seller_http = HttpClient(timeout=(4, 8), retries=1, backoff=1, background=True)
        self.seller = SellerLookup(seller_http) if seller else None
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="enrich")
        self._jobs = ThreadPoolExecutor(max_workers=4, thread_name_prefix="edit")

    @property
    def active(self) -> bool:
        return bool(self.otomoto or self.seller)

    def enrich_later(self, listing: Listing, then: Callable[[Enrichment], None]) -> None:
        """Run the lookups in the background and pass the result on (the message is already out)."""
        self._jobs.submit(self._safe, lambda: then(self.enrich(listing)))

    def warm_up(self) -> None:
        """Load reference data up front so the first listing is not slower."""
        if self.otomoto:
            self._pool.submit(self._safe, self.otomoto.taxonomy)
            self._pool.submit(self._safe, self.otomoto.pln_per_eur)

    def enrich(self, listing: Listing) -> Enrichment:
        started = time.monotonic()
        futures = {}
        if self.otomoto:
            futures["otomoto"] = self._pool.submit(self._safe, self.otomoto.estimate, listing)
        if self.seller and listing.source == "2dehands" and listing.seller_id:
            futures["seller"] = self._pool.submit(self._safe, self.seller.get, listing.seller_id, listing.seller_name)
        result = Enrichment()
        for name, future in futures.items():
            remaining = max(0.0, self.budget_s - (time.monotonic() - started))
            try:
                setattr(result, name, future.result(timeout=remaining))
            except FutureTimeout:
                log.info("%s lookup for %s exceeded %.0fs; sending without it", name, listing.id, self.budget_s)
        return result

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
