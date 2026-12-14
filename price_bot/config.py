"""The snipers. Each entry sends new listings of one search to one Telegram chat.

``CONFIG_TO_USE`` selects which ones run in this process: a name, a comma-separated list, or
``all``. Running several in one process is cheaper: configs with the same search share a
single poller (the two 2dehands configs differ only in price, so one fetch serves both).

Filters (see ``Filters``): min/max price, year, mileage, makes / excluded_makes,
automatic_only, max_distance_km + distance_origin.
"""

from __future__ import annotations

from price_bot.models import Filters, SearchConfig

HERENT = ("Herent", (50.9093, 4.6774))

# autoscout24.com/lst — newest first, private sellers, Belgium, cars, listed in the last day.
AUTOSCOUT24_QUERY = {
    "adage": "1",
    "atype": "C",
    "custtype": "P",
    "cy": "B",
    "damaged_listing": "exclude",
    "desc": "1",
    "sort": "age",
    "ustate": "N,U",
}

# 2dehands.be — category Auto's (91), private sellers (10898), offered today, newest first.
TWODEHANDS_QUERY = {
    "attributesById": ["10898"],
    "attributesByKey": ["offeredSince:Vandaag"],
    "l1CategoryId": "91",
    "sortBy": "SORT_INDEX",
    "sortOrder": "DECREASING",
}

# facebook.com/marketplace — Belgium, vehicles, newest first, private + dealer.
# Requires FB_COOKIES (session cookies from a logged-in browser).
FACEBOOK_QUERY: dict[str, object] = {
    "latitude": 50.85,
    "longitude": 4.35,
    "radius_km": 100,
    "sort_by": "CREATION_TIME_DESCEND",
}

SEARCHES: list[SearchConfig] = [
    SearchConfig(
        name="cars_autoscout24_1",
        source="autoscout24",
        chat_id_env="CHAT_ID4",
        query=AUTOSCOUT24_QUERY,
        filters=Filters(max_price=10000),
    ),
    SearchConfig(
        name="cars_autoscout24_2",
        source="autoscout24",
        chat_id_env="CHAT_ID5",
        query=AUTOSCOUT24_QUERY,
        filters=Filters(min_price=10000, max_price=15000),
    ),
    SearchConfig(
        name="cars_2dehands_4",
        source="2dehands",
        chat_id_env="CHAT_ID4",
        query=TWODEHANDS_QUERY,
        filters=Filters(max_price=10000),
        distance_label=HERENT,
    ),
    SearchConfig(
        name="cars_2dehands_5",
        source="2dehands",
        chat_id_env="CHAT_ID5",
        query=TWODEHANDS_QUERY,
        filters=Filters(min_price=10000, max_price=15000),
        distance_label=HERENT,
    ),
    SearchConfig(
        name="cars_facebook_1",
        source="facebook",
        chat_id_env="CHAT_ID4",
        query=FACEBOOK_QUERY,
        filters=Filters(max_price=10000),
        distance_label=HERENT,
    ),
    SearchConfig(
        name="cars_facebook_2",
        source="facebook",
        chat_id_env="CHAT_ID5",
        query=FACEBOOK_QUERY,
        filters=Filters(min_price=10000, max_price=15000),
        distance_label=HERENT,
    ),
]


def select(names: str) -> list[SearchConfig]:
    """Configs named in ``CONFIG_TO_USE`` ("all" or "a,b,c")."""
    by_name = {c.name: c for c in SEARCHES}
    if len(by_name) != len(SEARCHES):
        raise ValueError("config names must be unique")
    wanted = [n.strip() for n in (names or "").split(",") if n.strip()]
    if not wanted:
        raise ValueError("CONFIG_TO_USE is empty; use a config name, a comma-separated list or 'all'")
    if wanted == ["all"]:
        return list(SEARCHES)
    unknown = [n for n in wanted if n not in by_name]
    if unknown:
        raise ValueError(f"unknown config(s) {unknown}; available: {sorted(by_name)}")
    return [by_name[n] for n in dict.fromkeys(wanted)]
