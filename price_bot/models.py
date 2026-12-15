from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Optional

from price_bot.textutil import haversine_km, slugify, strip_surrogates


# Listings per page of the site's own result pages (for the log: on which page a listing was found).
SITE_PAGE_SIZE = {"2dehands": 30, "autoscout24": 20}


@dataclass
class Listing:
    """A marketplace ad normalised across sources."""

    source: str
    id: str
    url: str
    title: str
    price_eur: Optional[int] = None
    price_type: Optional[str] = None
    make: Optional[str] = None
    make_slug: Optional[str] = None
    model: Optional[str] = None
    model_group: Optional[str] = None
    year: Optional[int] = None
    year_guessed: bool = False
    mileage_km: Optional[int] = None
    mileage_guessed: bool = False
    fuel: Optional[str] = None
    fuel_guessed: bool = False
    transmission: Optional[str] = None  # "automatic" | "manual"
    transmission_guessed: bool = False
    power: Optional[str] = None
    city: Optional[str] = None
    zip: Optional[str] = None
    country: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    image_url: Optional[str] = None
    description: Optional[str] = None
    seller_id: Optional[str] = None
    seller_name: Optional[str] = None
    promoted: bool = False
    reserved: bool = False  # 2dehands: the seller marked it reserved ("gereserveerd")
    position: Optional[int] = None  # where it was in the result list when it was found (0 = the top)
    # Monotonic numeric id when the site has one (2dehands); used for ordering and the baseline floor.
    sort_key: Optional[int] = None

    def __post_init__(self) -> None:
        # SQLite and Telegram refuse text that can't be encoded as UTF-8.
        for f in dataclasses.fields(self):
            value = getattr(self, f.name)
            if isinstance(value, str):
                setattr(self, f.name, strip_surrogates(value))

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def found_at(self) -> str:
        """Where it was found, for the log: "position 41, page 2" (pages as the site shows them)."""
        if self.position is None:
            return "position unknown"
        per_page = SITE_PAGE_SIZE.get(self.source, 30)
        return f"position {self.position + 1}, page {self.position // per_page + 1}"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Listing":
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True)
class Filters:
    """Client-side filters. ``None`` means "no restriction".

    A filter on a value the listing does not have (e.g. ``min_year`` while the year is
    unknown) rejects the listing, like the previous bot did.
    """

    min_price: Optional[int] = None
    max_price: Optional[int] = None
    min_year: Optional[int] = None
    max_year: Optional[int] = None
    min_mileage: Optional[int] = None
    max_mileage: Optional[int] = None
    makes: Optional[tuple[str, ...]] = None  # allow-list of make slugs, e.g. ("bmw", "audi")
    excluded_makes: Optional[tuple[str, ...]] = None
    automatic_only: bool = False
    max_distance_km: Optional[float] = None

    @staticmethod
    def price_range(filters: list["Filters"]) -> "Filters":
        """The price range that covers all of them (for one server-side query shared by several)."""
        lows = [f.min_price for f in filters]
        highs = [f.max_price for f in filters]
        return Filters(
            min_price=None if not lows or None in lows else min(lows),  # type: ignore[type-var]
            max_price=None if not highs or None in highs else max(highs),  # type: ignore[type-var]
        )
    distance_origin: Optional[tuple[float, float]] = None

    def check(self, listing: Listing) -> Optional[str]:
        """Return ``None`` when the listing passes, otherwise the reason it was rejected."""
        # Listings without a price ("bieden", "n.o.t.k.") count as 0, as before.
        price = listing.price_eur or 0
        if self.max_price is not None and price > self.max_price:
            return f"price {price} > {self.max_price}"
        if self.min_price is not None and price < self.min_price:
            return f"price {price} < {self.min_price}"

        if self.min_year is not None and (listing.year is None or listing.year < self.min_year):
            return f"year {listing.year} < {self.min_year}"
        if self.max_year is not None and (listing.year is None or listing.year > self.max_year):
            return f"year {listing.year} > {self.max_year}"

        if self.min_mileage is not None and (listing.mileage_km is None or listing.mileage_km < self.min_mileage):
            return f"mileage {listing.mileage_km} < {self.min_mileage}"
        if self.max_mileage is not None and (listing.mileage_km is None or listing.mileage_km > self.max_mileage):
            return f"mileage {listing.mileage_km} > {self.max_mileage}"

        make = listing.make_slug or slugify(listing.make)
        if self.makes is not None and make not in {slugify(m) for m in self.makes}:
            return f"make {make!r} not allowed"
        if self.excluded_makes is not None and make in {slugify(m) for m in self.excluded_makes}:
            return f"make {make!r} excluded"

        if self.automatic_only and listing.transmission != "automatic":
            return f"transmission {listing.transmission}"

        if self.max_distance_km is not None:
            if self.distance_origin is None:
                raise ValueError("max_distance_km requires distance_origin")
            if listing.lat is None or listing.lon is None:
                return "no location"
            distance = haversine_km(self.distance_origin, (listing.lat, listing.lon))
            if distance > self.max_distance_km:
                return f"distance {distance:.0f}km > {self.max_distance_km}"
        return None


@dataclass(frozen=True)
class SearchConfig:
    """One sniper: a search on a site, the filters applied to it and the chat that gets the results."""

    name: str
    source: str  # "2dehands" | "autoscout24"
    chat_id_env: str  # environment variable holding the Telegram chat id
    query: dict[str, Any]
    filters: Filters = field(default_factory=Filters)
    # Shown in the message as "📍 Herent: 12.3 km" when the listing has coordinates.
    distance_label: Optional[tuple[str, tuple[float, float]]] = None


@dataclass(frozen=True)
class Subscription:
    """A SearchConfig resolved at runtime (chat id known)."""

    name: str
    chat_id: str
    filters: Filters
    distance_label: Optional[tuple[str, tuple[float, float]]] = None


def search_key(source: str, query: dict[str, Any]) -> str:
    digest = hashlib.sha1(json.dumps(query, sort_keys=True, default=str).encode()).hexdigest()[:12]
    return f"{source}:{digest}"
