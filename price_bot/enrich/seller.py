"""2dehands seller profile: account age and reviews.

The profile page embeds ``"seller":{"id":...,"periodSinceRegistrationDate":"16 jaar",
"reviews":[{"numberOfReviews":2,"rating":5,...}],...}`` in its Next.js data, which is far more
stable than the CSS classes the old scraper looked for.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional

from price_bot.http import HttpClient
from price_bot.textutil import slugify

log = logging.getLogger(__name__)

PROFILE_URL = "https://www.2dehands.be/u/{slug}/{seller_id}/"
_ACTIVE_RE = re.compile(r">\s*([^<>]{1,30}?)\s+actief op 2dehands\s*<")
CACHE_TTL = 24 * 3600


@dataclass
class SellerInfo:
    active_for: Optional[str]  # "16 jaar"
    reviews: int
    rating: Optional[float]


def parse_seller(html: str) -> Optional[SellerInfo]:
    start = html.find('"seller":{"id":')
    if start != -1:
        try:
            seller, _ = json.JSONDecoder().raw_decode(html, start + len('"seller":'))
        except ValueError:
            seller = None
        if isinstance(seller, dict):
            reviews = [r for r in seller.get("reviews") or [] if isinstance(r, dict)]
            count = sum(int(r.get("numberOfReviews") or 0) for r in reviews)
            rating = next((r.get("rating") for r in reviews if r.get("rating") is not None), None)
            return SellerInfo(seller.get("periodSinceRegistrationDate"), count, rating)
    match = _ACTIVE_RE.search(html)
    if match:
        return SellerInfo(match.group(1).strip(), 0, None)
    return None


class SellerLookup:
    def __init__(self, http: HttpClient):
        self.http = http
        self._cache: dict[str, tuple[float, Optional[SellerInfo]]] = {}
        self._lock = threading.Lock()

    def get(self, seller_id: Optional[str], seller_name: Optional[str]) -> Optional[SellerInfo]:
        if not seller_id:
            return None
        with self._lock:
            hit = self._cache.get(seller_id)
            if hit and time.time() - hit[0] < CACHE_TTL:
                return hit[1]
        url = PROFILE_URL.format(slug=slugify(seller_name) or "verkoper", seller_id=seller_id)
        try:
            info = parse_seller(self.http.get(url).text)
        except Exception as exc:
            log.debug("seller %s lookup failed: %s", seller_id, exc)
            return None  # not cached: try again next time
        with self._lock:
            self._cache[seller_id] = (time.time(), info)
            if len(self._cache) > 5000:
                self._cache.clear()
        return info
