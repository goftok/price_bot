"""2dehands sellers: who offered a listing, what else they offer, and what they sold and bought before.

Three public pages:

- The listing, ``https://www.2dehands.be/<id>``: online (200) or removed (410: sold, deleted or
  expired; 2dehands does not say which). Both pages carry ``window.__CONFIG__ = {"listing": ...}``
  with the title, price, category (and the category above it) and the seller's id and name. A listing
  removed long ago answers 404, with nothing left.
- The seller's profile, ``https://www.2dehands.be/u/<slug>/<id>/``: its ``__NEXT_DATA__`` has
  ``props.seller`` (registration date, review summary, DSA trader status, business features) and
  ``props.pageProps.searchRequestAndResponse``: the first page of the seller's listings, their total,
  and how many are in each category (the "RelevantCategories" facet, which counts all of them).
- The seller's reviews, ``https://www.2dehands.be/experiences/user-reviews/<id>``:
  ``window.__ENV_CONFIG__ = {"reviews": [...]}``, all of them, each with the item's title and category
  name and a direction: ``B2S``, a buyer reviewed this seller (they sold the item), or ``S2B``, a seller
  reviewed them (they bought it). Checked on a removed listing whose page still names its seller.

A review names its category ("Ford", "Banden en Velgen", "Mobiele telefoons | Apple iPhone"), not
its id; ``kind_of_name`` places it with the vehicle categories in ``price_bot.categories``. A few
names are in more than one ("BMW": cars and motorbikes); the item's own page settles those while it
still exists.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from price_bot.categories import SUB, TOP
from price_bot.http import HttpClient
from price_bot.sources.base import iso_time
from price_bot.store import ACTIVE, GONE, RESERVED
from price_bot.textutil import slugify, strip_accents

BASE = "https://www.2dehands.be"
UNKNOWN = "unknown"  # 404: removed long ago
SOLD, BOUGHT = "sold", "bought"

CAR, PART, ACCESSORY, MOTORBIKE, MOPED, CAMPER, CAR_BUYING, OTHER = (
    "car", "car part", "car accessory", "motorbike", "bike or moped", "caravan or camper", "buys cars", "other",
)
KIND_BY_TOP = {91: CAR, 2600: PART, 48: ACCESSORY, 678: MOTORBIKE, 445: MOPED, 289: CAMPER}
# Under "Auto diversen" a few are vehicles, and two are a trader's service ("we buy your car").
KIND_BY_SUB_NAME = {"Ongevalwagens": CAR, "Raceauto's": CAR, "Kitcars": CAR,
                    "Auto Inkoop": CAR_BUYING, "Motoren Inkoop": CAR_BUYING}

_KINDS_BY_NAME: dict[str, set[str]] = {}
for _top, _name in TOP.items():
    _KINDS_BY_NAME.setdefault(_name, set()).add(KIND_BY_TOP[_top])
    for _sub_name in SUB[_top].values():
        _KINDS_BY_NAME.setdefault(_sub_name, set()).add(KIND_BY_SUB_NAME.get(_sub_name, KIND_BY_TOP[_top]))

_SELLER_LINK_RE = re.compile(r'href="/u/([^/"]+)/(\d+)/"')
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def kind_of_category(top_id: Optional[int], sub_id: Optional[int] = None) -> str:
    """For a listing, whose category ids are known."""
    if top_id not in KIND_BY_TOP:
        return OTHER
    sub_name = SUB[top_id].get(sub_id) if sub_id is not None else None
    return KIND_BY_SUB_NAME.get(sub_name or "", KIND_BY_TOP[top_id])


def kind_of_name(category_name: Optional[str]) -> str:
    """For a review, which only names the category: "Ford" -> car, "BMW" -> "car or motorbike".
    A name used both for vehicles and elsewhere ("Spiegels": car mirrors and wall mirrors) counts as
    the vehicle one."""
    if not category_name:
        return OTHER
    kinds = _KINDS_BY_NAME.get(category_name.split("|")[0].strip())
    return " or ".join(sorted(kinds)) if kinds else OTHER


def is_car(kind: Optional[str]) -> bool:
    return bool(kind) and CAR in (kind or "").split(" or ")


_WORD_RE = re.compile(r"[a-z0-9]{2,}")


def _words(title: Optional[str]) -> set[str]:
    return set(_WORD_RE.findall(strip_accents(title or "").lower()))


def same_item(a: Optional[str], b: Optional[str]) -> bool:
    """Two titles for the same thing: most of their words in common ("Opel Corsa 1.3 diesel 2008"
    deleted and put online again as "OPEL CORSA 1.3 DIESEL - 2008")."""
    words_a, words_b = _words(a), _words(b)
    if len(words_a) < 2 or len(words_b) < 2:
        return False
    return len(words_a & words_b) / len(words_a | words_b) >= 0.6


def _embedded(html: str, marker: str) -> Optional[dict]:
    start = html.find(marker)
    if start == -1:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(html, start + len(marker))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _next_data(html: str) -> Optional[dict]:
    match = _NEXT_DATA_RE.search(html)
    if not match:
        return None
    try:
        value = json.loads(match.group(1))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _euros(price: dict[str, Any]) -> Optional[float]:
    cents = price.get("priceCents")
    return round(cents / 100, 2) if isinstance(cents, (int, float)) and cents > 0 else None


def _int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------------------- pages


@dataclass
class ListingPage:
    id: str
    state: str  # active | reserved | gone (410: sold, deleted or expired) | unknown (404)
    url: Optional[str] = None
    title: Optional[str] = None
    price_eur: Optional[float] = None
    price_type: Optional[str] = None
    category: Optional[str] = None
    category_id: Optional[int] = None
    top_category: Optional[str] = None
    top_category_id: Optional[int] = None
    kind: str = OTHER
    seller_id: Optional[str] = None
    seller_name: Optional[str] = None
    seller_type: Optional[str] = None  # "CONSUMER" for a private seller (as they say)
    city: Optional[str] = None
    published_at: Optional[float] = None  # only while online
    views: Optional[int] = None
    saves: Optional[int] = None


def parse_listing_page(listing_id: str, status: int, html: str, url: Optional[str] = None) -> ListingPage:
    if status not in (200, 410):
        return ListingPage(listing_id, UNKNOWN, url)
    data = (_embedded(html, "window.__CONFIG__ = ") or {}).get("listing") or {}
    state = GONE if status == 410 else RESERVED if data.get("isReserved") else ACTIVE
    category = data.get("category") or {}
    seller = data.get("seller") or {}
    stats = data.get("stats") or {}
    price = data.get("priceInfo") or {}
    seller_id = _int(seller.get("id"))
    seller_name = seller.get("name")
    if seller_id is None:  # an older removed page: only the link to the profile
        match = _SELLER_LINK_RE.search(html)
        if match:
            seller_id = int(match.group(2))
    top_id, sub_id, top_name = _int(category.get("parentId")), _int(category.get("id")), category.get("parentName")
    if top_id is None and sub_id is not None:  # listed in a top-level category itself
        top_id, sub_id, top_name = sub_id, None, category.get("name")
    return ListingPage(
        id=listing_id,
        state=state,
        url=url,
        title=data.get("title"),
        price_eur=_euros(price),
        price_type=price.get("priceType"),
        category=category.get("name"),
        category_id=_int(category.get("id")),
        top_category=top_name,
        top_category_id=top_id,
        kind=kind_of_category(top_id, sub_id),
        seller_id=str(seller_id) if seller_id is not None else None,
        seller_name=seller_name,
        seller_type=seller.get("sellerType"),
        city=(data.get("location") or seller.get("location") or {}).get("cityName"),
        published_at=iso_time(stats.get("since")) if stats.get("since") else None,
        views=_int(stats.get("viewCount")),
        saves=_int(stats.get("favoritedCount")),
    )


@dataclass
class ProfileListing:
    id: str
    title: str
    price_eur: Optional[float]
    kind: str
    category_id: Optional[int]
    url: str


@dataclass
class Profile:
    seller_id: str
    name: Optional[str]
    registered: Optional[str]  # ISO date of the account's creation
    active_for: Optional[str]  # "11 jaar", as the site says it
    reviews: int
    rating: Optional[float]
    review_systems: list[str]  # INTERNAL_REVIEWS; a dealer can show external ones too
    dsa_trader: bool  # registered as a trader under the EU Digital Services Act
    business: bool  # business features, brands, workshop services or a franchise dealer badge
    listings_total: int
    listings: list[ProfileListing]  # the first page
    listings_by_kind: dict[str, int]  # all of them, from the category counts
    listings_by_category: dict[str, int]  # "Auto's / Ford": 1


def parse_profile(html: str) -> Optional[Profile]:
    data = _next_data(html)
    props = (data or {}).get("props") or {}
    seller = props.get("seller")
    if not isinstance(seller, dict) or seller.get("id") is None:
        return None
    search = (props.get("pageProps") or {}).get("searchRequestAndResponse") or {}
    listings = []
    for item in search.get("listings") or []:
        if not isinstance(item, dict) or not item.get("itemId"):
            continue
        listings.append(ProfileListing(
            id=item["itemId"],
            title=item.get("title") or "",
            price_eur=_euros(item.get("priceInfo") or {}),
            kind=kind_of_category(_int(item.get("l1CategoryId")), _int(item.get("categoryId"))),
            category_id=_int(item.get("categoryId")),
            url=BASE + item["vipUrl"] if str(item.get("vipUrl", "")).startswith("/") else BASE + "/" + item["itemId"],
        ))
    tops: dict[int, str] = {}
    by_kind: dict[str, int] = {}
    by_category: dict[str, int] = {}
    for facet in search.get("facets") or []:
        if not isinstance(facet, dict) or facet.get("key") != "RelevantCategories":
            continue
        categories = [c for c in facet.get("categories") or [] if isinstance(c, dict)]
        tops = {c["id"]: c.get("label") or "" for c in categories if c.get("parentId") is None and "id" in c}
        for c in categories:
            count = _int(c.get("histogramCount")) or 0
            if c.get("parentId") is None or not count:
                continue
            kind = kind_of_category(_int(c.get("parentId")), _int(c.get("id")))
            by_kind[kind] = by_kind.get(kind, 0) + count
            label = f"{tops.get(c['parentId'], '?')} / {c.get('label')}"
            by_category[label] = by_category.get(label, 0) + count
    if not by_kind and listings:  # no counts: the first page will have to do
        for item in listings:
            by_kind[item.kind] = by_kind.get(item.kind, 0) + 1
    reviews = [r for r in seller.get("reviews") or [] if isinstance(r, dict)]
    return Profile(
        seller_id=str(seller["id"]),
        name=seller.get("name") or seller.get("title"),
        registered=(seller.get("registrationDate") or "")[:10] or None,
        active_for=seller.get("periodSinceRegistrationDate"),
        reviews=sum(_int(r.get("numberOfReviews")) or 0 for r in reviews),
        rating=next((r.get("rating") for r in reviews if r.get("rating") is not None), None),
        review_systems=sorted({str(r.get("reviewSystem")) for r in reviews if r.get("reviewSystem")}),
        dsa_trader=bool((seller.get("dsaInformation") or {}).get("approved")),
        business=bool(seller.get("businessFeatures") or seller.get("brands") or seller.get("workshopServices")
                      or seller.get("showFranchiseDealerIndicator")),
        listings_total=_int(search.get("totalResultCount")) or len(listings),
        listings=listings,
        listings_by_kind=by_kind,
        listings_by_category=by_category,
    )


@dataclass
class Review:
    date: Optional[str]
    role: Optional[str]  # sold | bought: what the reviewed seller did in that deal
    score: Optional[int]
    item_id: Optional[str]
    title: Optional[str]
    category: Optional[str]
    kind: str
    by: Optional[str]  # the other party's nickname
    text: Optional[str] = None


@dataclass
class ReviewPage:
    total: int
    reviews: list[Review] = field(default_factory=list)


def parse_reviews(html: str) -> Optional[ReviewPage]:
    config = _embedded(html, "window.__ENV_CONFIG__ = ")
    if config is None or not isinstance(config.get("reviews"), list):
        return None
    reviews = []
    for r in config["reviews"]:
        if not isinstance(r, dict):
            continue
        item = r.get("advertisement") or {}
        text = r.get("content")
        if isinstance(text, dict):  # older reviews: {"content": "...", "subject": ""}
            text = text.get("content")
        reviews.append(Review(
            date=(r.get("creationDate") or "")[:10] or None,
            role={"B2S": SOLD, "S2B": BOUGHT}.get(r.get("direction") or ""),
            score=_int(r.get("score")),
            item_id=r.get("itemId") or item.get("id"),
            title=(item.get("title") or "").strip() or None,
            category=item.get("categoryName"),
            kind=kind_of_name(item.get("categoryName")) if item.get("categoryName") else UNKNOWN,
            by=(r.get("reviewer") or {}).get("nickname"),
            text=text.strip() or None if isinstance(text, str) else None,
        ))
    summary = config.get("summary") or {}
    return ReviewPage(total=_int(summary.get("numberOfReviews")) or len(reviews), reviews=reviews)


# ---------------------------------------------------------------------------------------- fetching


class SellerPages:
    """Fetches the three pages. ``http`` carries the rate limit."""

    def __init__(self, http: HttpClient):
        self.http = http

    def listing(self, listing_id: str) -> ListingPage:
        response = self.http.get(f"{BASE}/{listing_id}", ok_statuses=(200, 404, 410))
        return parse_listing_page(listing_id, response.status_code, response.text, str(response.url))

    def profile(self, seller_id: str, name: Optional[str] = None) -> Optional[Profile]:
        response = self.http.get(f"{BASE}/u/{slugify(name) or 'verkoper'}/{seller_id}/", ok_statuses=(200, 404, 410))
        return parse_profile(response.text) if response.status_code == 200 else None

    def reviews(self, seller_id: str) -> Optional[ReviewPage]:
        response = self.http.get(f"{BASE}/experiences/user-reviews/{seller_id}", ok_statuses=(200, 404, 410))
        return parse_reviews(response.text) if response.status_code == 200 else None


# ---------------------------------------------------------------------------------------- summary


def same_car(listing: Optional[ListingPage], other: ProfileListing) -> bool:
    """The seller's other listing is this car put online again: (nearly) the same title; or the same
    brand with the same price, or with one title within the other ("Skoda Roomster 1.6 TDI" and
    "Skoda Roomster 1.6 TDI 2013 - ct ok")."""
    if listing is None or other.id == listing.id or other.kind != CAR:
        return False
    if same_item(listing.title, other.title):
        return True
    if listing.category_id is None or listing.category_id != other.category_id:
        return False
    if listing.price_eur and other.price_eur and abs(listing.price_eur - other.price_eur) <= 0.03 * listing.price_eur:
        return True
    words_a, words_b = _words(listing.title), _words(other.title)
    shorter = min(len(words_a), len(words_b))
    return shorter >= 2 and len(words_a & words_b) >= 0.8 * shorter


def seller_signals(profile: Optional[Profile], reviews: Optional[ReviewPage], listing: Optional[ListingPage] = None,
                   now: Optional[float] = None) -> dict[str, Any]:
    """The numbers a private-seller filter would look at. ``listing``: the listing in question.
    Neither it nor the same car put online again (``relisted``) counts among the seller's other car
    listings."""
    out: dict[str, Any] = {}
    if profile is not None:
        cars = profile.listings_by_kind.get(CAR, 0)
        this_listed = listing is not None and any(i.id == listing.id for i in profile.listings if i.kind == CAR)
        relisted = [item.id for item in profile.listings if same_car(listing, item)]
        out.update(
            account_years=_years_since(profile.registered, now),
            listings=profile.listings_total,
            relisted=relisted,
            other_car_listings=max(0, cars - this_listed - len(relisted)),
            part_listings=profile.listings_by_kind.get(PART, 0) + profile.listings_by_kind.get(ACCESSORY, 0),
            buys_cars_listings=profile.listings_by_kind.get(CAR_BUYING, 0),
            reviews=profile.reviews,
            dsa_trader=profile.dsa_trader,
            business=profile.business,
            external_reviews=any(s != "INTERNAL_REVIEWS" for s in profile.review_systems),
        )
    if reviews is not None:
        items = reviews.reviews
        out.update(
            reviews_read=len(items),
            sold=sum(r.role == SOLD for r in items),
            bought=sum(r.role == BOUGHT for r in items),
            cars_sold=sum(r.role == SOLD and is_car(r.kind) for r in items),
            cars_bought=sum(r.role == BOUGHT and is_car(r.kind) for r in items),
            parts_sold=sum(r.role == SOLD and r.kind in (PART, ACCESSORY) for r in items),
            first_review=min((r.date for r in items if r.date), default=None),
        )
    return out


def _years_since(date: Optional[str], now: Optional[float]) -> Optional[float]:
    when = iso_time(date + "T00:00:00Z") if date else None
    if when is None:
        return None
    return round(max(0.0, (now if now is not None else time.time()) - when) / (365.25 * 86400), 1)


def as_dict(value: Any) -> Any:
    return asdict(value) if value is not None else None
