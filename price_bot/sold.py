"""Sold 2dehands listings and their sellers, as a dataset to study what private sellers look like.

    python -m price_bot.sold LOGS_OR_EXPORTS... [--out sold] [--rate 15] [--marked]

Reads 2dehands listing ids from any of:

- the bot's log ("sent 2dehands m2478382182 → cars_2dehands_4 (Nissan Qashqai) in 0.1s"), with the
  chat, title, send time and views at sending; and the night check's "no longer online" lines;
- a Telegram chat export (Telegram Desktop, JSON), with the message time and whether the bot marked
  the message as no longer online or reserved;
- the bot's history of sent listings, which it sends to the admin chat (``SEND_DATA``, see
  ``price_bot.export``): every listing with its seller and the night check's marks; or its database
  file (``*.sqlite3``);
- any other text with 2dehands links or ids (a list of links, an HTML export).

Then looks at each listing's page now: still online, reserved, or gone (2dehands answers 410 for a
sold, deleted or expired listing and does not say which; within days of publication a car is mostly
sold). For each gone or reserved one, the seller's profile (account age, their other listings by
category) and all their reviews (what they sold and bought, by category).

``--marked``: only the listings that the bot marked "NO LONGER ONLINE" in the chat (or the night
check's log named): the night check looks at the listings sent in the 24 hours before, so these
went away within about a day. Nothing else is read.

Writes, in ``--out``:

- ``sold.jsonl``: one listing per line, with its seller, their listings and reviews;
- ``summary.txt``: one line per listing, the numbers that matter for a private-seller filter, made to
  be read (by a person or by Claude) without the JSON;
- ``cache.sqlite3``: every page read, so that a second run only reads what is new; an interrupted run
  goes on where it stopped.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import re
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

from price_bot.export import rows as export_rows
from price_bot.http import FetchError, HttpClient, set_host_limit
from price_bot.sellers import (
    CAR, UNKNOWN, ListingPage, Profile, ProfileListing, Review, ReviewPage, SellerPages, is_car,
    kind_of_category, seller_signals,
)
from price_bot.store import ACTIVE, GONE, RESERVED, Store
from price_bot.textutil import slugify

log = logging.getLogger("price_bot.sold")

ID_RE = re.compile(r"(?<![\w/])(m\d{9,10})(?!\d)")
URL_ID_RE = re.compile(r"2dehands\.be/[^\s\"'<>]*?(m\d{9,10})(?!\d)")
SENT_RE = re.compile(
    r"^(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)\S*\s.*?sent 2dehands (m\d+) \S+ (\S+) \((.*)\) in [\d.]+s"
)
VIEWS_RE = re.compile(r"2dehands (m\d+): (\d+) views, (\d+) saves when sent \((\d+) s after publication")
NIGHT_RE = re.compile(
    r"^(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)\S*\s.*?nightly 2dehands (m\d+): (no longer online|reserved)"
)
GONE_MARK, RESERVED_MARK = "NO LONGER ONLINE", "RESERVED"
# The night check's line on top of the message: "❌ NO LONGER ONLINE (sold or removed) · 19.12 03:41"
MARK_TIME_RE = re.compile(r"(?:NO LONGER ONLINE|RESERVED)[^·\n]*·\s*(\d\d)\.(\d\d) (\d\d):(\d\d)")
BRUSSELS = ZoneInfo("Europe/Brussels")

LISTING_TTL = 6 * 3600  # an online listing is looked at again after this; a gone one never
SELLER_TTL = 3 * 86400
RESOLVE_PER_SELLER = 5  # review items with an ambiguous category ("BMW"), looked up on their page
BLOCK_PAUSE_S = 120
BLOCK_TRIES = 5


@dataclass
class Seen:
    """What the inputs say about a listing."""

    id: str
    sent_at: Optional[str] = None  # the first time, UTC, "2026-12-18 17:02"
    chats: set[str] = field(default_factory=set)
    title: Optional[str] = None
    views_at_send: Optional[int] = None
    saves_at_send: Optional[int] = None
    sent_after_s: Optional[int] = None  # seconds from publication to the views reading at sending
    marked: Optional[str] = None  # gone | reserved: what the bot or the night check said
    marked_at: Optional[str] = None  # when, UTC
    seller_id: Optional[str] = None  # from the bot's history: in case the page no longer says
    seller_name: Optional[str] = None
    inputs: set[str] = field(default_factory=set)

    def sent(self, at: Optional[str]) -> None:
        if at and (self.sent_at is None or at < self.sent_at):
            self.sent_at = at


# ------------------------------------------------------------------------------------------ inputs


def read_inputs(paths: Iterable[Path]) -> dict[str, Seen]:
    seen: dict[str, Seen] = {}

    def get(listing_id: str, path: Path) -> Seen:
        item = seen.setdefault(listing_id, Seen(listing_id))
        item.inputs.add(path.name)
        return item

    for path in paths:
        if path.suffix in (".sqlite3", ".db"):
            _read_export(export_rows(Store(path)), path, get)
            continue
        if path.name.endswith((".jsonl", ".jsonl.gz")):
            _read_export(_jsonl(path), path, get)
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".json" and _read_telegram(text, path, get):
            continue
        _read_text(text, path, get)
    return seen


def _read_text(text: str, path: Path, get: Callable[[str, Path], Seen]) -> None:
    for line in text.splitlines():
        match = SENT_RE.search(line)
        if match:
            item = get(match.group(2), path)
            item.sent(match.group(1).replace("T", " ")[:16])
            item.chats.add(match.group(3))
            item.title = item.title or match.group(4)
            continue
        match = VIEWS_RE.search(line)
        if match:
            item = get(match.group(1), path)
            item.views_at_send, item.saves_at_send = int(match.group(2)), int(match.group(3))
            item.sent_after_s = int(match.group(4))
            continue
        match = NIGHT_RE.search(line)
        if match:
            item = get(match.group(2), path)
            item.marked = GONE if match.group(3) == "no longer online" else RESERVED
            item.marked_at = match.group(1).replace("T", " ")[:16]
            continue
        for listing_id in set(URL_ID_RE.findall(line)) | set(ID_RE.findall(line)):
            get(listing_id, path)


def _read_telegram(text: str, path: Path, get: Callable[[str, Path], Seen]) -> bool:
    """A Telegram Desktop export (one chat, or "chats": {"list": [...]} for a whole account)."""
    try:
        data = json.loads(text)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    chats = data.get("chats", {}).get("list") if isinstance(data.get("chats"), dict) else [data]
    found = False
    for chat in chats or []:
        if not isinstance(chat, dict) or not isinstance(chat.get("messages"), list):
            continue
        name = str(chat.get("name") or chat.get("id") or path.stem)
        for message in chat["messages"]:
            if not isinstance(message, dict):
                continue
            raw = json.dumps(message, ensure_ascii=False)
            ids = set(URL_ID_RE.findall(raw))
            if not ids:
                continue
            found = True
            body = _flat_text(message.get("text"))
            lines = [line.strip() for line in body.splitlines() if line.strip()]
            mark = GONE if GONE_MARK in body else RESERVED if RESERVED_MARK in body else None
            title = next((line for line in lines if GONE_MARK not in line and RESERVED_MARK not in line), None)
            when = _telegram_time(message)
            marked_at = _mark_time(body, when, message) if mark else None
            for listing_id in ids:
                item = get(listing_id, path)
                item.sent(when)
                item.chats.add(name)
                item.title = item.title or title
                if mark:
                    item.marked, item.marked_at = mark, marked_at or item.marked_at
    return found


def _flat_text(text: Any) -> str:
    if isinstance(text, str):
        return text
    if isinstance(text, list):
        return "".join(part if isinstance(part, str) else str(part.get("text", "")) for part in text
                       if isinstance(part, (str, dict)))
    return ""


def _telegram_time(message: dict) -> Optional[str]:
    unix = message.get("date_unixtime")
    if unix:
        try:
            return datetime.fromtimestamp(int(unix), timezone.utc).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            pass
    date = message.get("date")
    return str(date).replace("T", " ")[:16] if date else None  # the exporting computer's local time


def _mark_time(body: str, sent: Optional[str], message: dict) -> Optional[str]:
    """When the night check marked the message, UTC: from its line ("· 19.12 03:41", Brussels
    time), else from the message's last edit."""
    match = MARK_TIME_RE.search(body)
    if match and sent:
        day, month, hour, minute = (int(g) for g in match.groups())
        year = int(sent[:4]) + (1 if month < int(sent[5:7]) else 0)  # sent in December, marked in January
        try:
            local = datetime(year, month, day, hour, minute, tzinfo=BRUSSELS)
        except ValueError:
            local = None
        if local is not None:
            return local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
    edited = message.get("edited_unixtime")
    try:
        return datetime.fromtimestamp(int(edited), timezone.utc).strftime("%Y-%m-%d %H:%M") if edited else None
    except (TypeError, ValueError):
        return None


def _read_export(items: Iterable[dict], path: Path, get: Callable[[str, Path], Seen]) -> None:
    """The bot's history of sent listings (``python -m price_bot.export``, or its database)."""
    for row in items:
        if not isinstance(row, dict) or row.get("source") != "2dehands" or not row.get("id"):
            continue
        item = get(row["id"], path)
        item.sent((row.get("sent_at") or "")[:16] or None)
        if row.get("chat"):
            item.chats.add(row["chat"])
        item.title = item.title or row.get("title")
        if row.get("views_at_send") is not None:
            item.views_at_send, item.saves_at_send = row["views_at_send"], row.get("saves_at_send")
        if row.get("marked") in (GONE, RESERVED):
            item.marked = row["marked"]
            item.marked_at = (row.get("marked_at") or "")[:16] or item.marked_at
        item.seller_id = item.seller_id or row.get("seller_id")
        item.seller_name = item.seller_name or row.get("seller_name")


def _jsonl(path: Path) -> Iterator[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


# ------------------------------------------------------------------------------------------ cache


class Cache:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS pages (key TEXT PRIMARY KEY, at REAL, data TEXT)")

    def get(self, key: str, ttl: Optional[float], now: float) -> Optional[Any]:
        row = self.db.execute("SELECT at, data FROM pages WHERE key = ?", (key,)).fetchone()
        if row is None or (ttl is not None and now - row[0] > ttl):
            return None
        return json.loads(row[1])

    def put(self, key: str, value: Any, now: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO pages VALUES (?, ?, ?)", (key, now, json.dumps(value)))
        self.db.commit()


def _listing(data: dict) -> ListingPage:
    return ListingPage(**data)


def _profile(data: Optional[dict]) -> Optional[Profile]:
    if data is None:
        return None
    data = dict(data)
    data["listings"] = [ProfileListing(**item) for item in data["listings"]]
    return Profile(**data)


def _reviews(data: Optional[dict]) -> Optional[ReviewPage]:
    if data is None:
        return None
    return ReviewPage(total=data["total"], reviews=[Review(**r) for r in data["reviews"]])


# ------------------------------------------------------------------------------------------ the run


class Stopped(Exception):
    """2dehands keeps refusing: stop, keep what we have (the next run goes on from the cache)."""


class Collector:
    """Reads the pages, through the cache. A refusal (403, 429) is waited out a few times; after that
    ``Stopped``. Any other failure leaves that page out of this run (and uncached: the next run tries
    again)."""

    def __init__(self, pages: SellerPages, cache: Cache, pause_s: float = BLOCK_PAUSE_S,
                 clock: Callable[[], float] = time.time):
        self.pages = pages
        self.cache = cache
        self.pause_s = pause_s
        self.clock = clock
        self.fetched = 0
        self.failed = 0

    def _read(self, fetch: Callable[[], Any]) -> Any:
        for attempt in range(BLOCK_TRIES):
            try:
                value = fetch()
                self.fetched += 1
                return value
            except FetchError as exc:
                if exc.status not in (403, 429):
                    raise
                if attempt == BLOCK_TRIES - 1:
                    raise Stopped(str(exc)) from exc
                log.warning("2dehands refused (HTTP %s); waiting %.0f s", exc.status, self.pause_s)
                time.sleep(self.pause_s)

    def listing(self, listing_id: str) -> Optional[ListingPage]:
        key = f"listing:{listing_id}"
        hit = self.cache.get(key, None, self.clock())
        if hit is not None:
            page = _listing(hit["value"])
            # Gone stays gone; an online one may be gone by now: look again after a while.
            if page.state not in (ACTIVE, RESERVED) or self.clock() - (hit.get("at") or 0) < LISTING_TTL:
                return page
        try:
            page = self._read(lambda: self.pages.listing(listing_id))
        except FetchError as exc:
            log.warning("%s: %s", listing_id, exc)
            self.failed += 1
            return None
        self.cache.put(key, {"value": asdict(page), "at": self.clock()}, self.clock())
        return page

    def _seller_page(self, key: str, fetch: Callable[[], Any]) -> Optional[dict]:
        hit = self.cache.get(key, SELLER_TTL, self.clock())
        if hit is not None:
            return hit["value"]
        try:
            value = self._read(fetch)
        except FetchError as exc:
            log.warning("%s: %s", key, exc)
            self.failed += 1
            return None
        data = asdict(value) if value is not None else None
        self.cache.put(key, {"value": data}, self.clock())
        return data

    def profile(self, seller_id: str, name: Optional[str]) -> Optional[Profile]:
        return _profile(self._seller_page(f"profile:{seller_id}", lambda: self.pages.profile(seller_id, name)))

    def reviews(self, seller_id: str) -> Optional[ReviewPage]:
        return _reviews(self._seller_page(f"reviews:{seller_id}", lambda: self.pages.reviews(seller_id)))

    def resolve(self, reviews: ReviewPage) -> None:
        """Ambiguous review categories ("BMW": a car or a motorbike): the item's page says, while it exists."""
        done = 0
        for review in reviews.reviews:
            if " or " not in review.kind or not review.item_id or done >= RESOLVE_PER_SELLER:
                continue
            done += 1
            page = self.listing(review.item_id)
            if page is not None and page.state != UNKNOWN and page.top_category_id is not None:
                review.kind = kind_of_category(page.top_category_id, page.category_id)


def collect(seen: dict[str, Seen], collector: Collector, *, everything: bool = False, marked: bool = False,
            limit: Optional[int] = None, progress: Callable[[str], None] = lambda s: None,
            ) -> tuple[list[dict], Optional[str]]:
    """Returns the records (gone and reserved listings; every one with ``everything``; with
    ``marked``, the ones the bot marked no longer online, whatever their page says now) and why the
    run stopped early, if it did."""
    ids = sorted((i for i in seen if not marked or seen[i].marked == GONE), key=lambda i: int(i[1:]), reverse=True)
    ids = ids[:limit]
    listings: dict[str, ListingPage] = {}
    stopped = None
    try:
        for n, listing_id in enumerate(ids, 1):
            page = collector.listing(listing_id)
            if page is not None and page.seller_id is None and seen[listing_id].seller_id:
                page = replace(page, seller_id=seen[listing_id].seller_id, seller_name=seen[listing_id].seller_name)
            if page is not None:
                listings[listing_id] = page
            if n % 25 == 0 or n == len(ids):
                states = Counter(p.state for p in listings.values())
                progress(f"listings {n}/{len(ids)}: " + ", ".join(f"{k} {v}" for k, v in sorted(states.items())))
    except Stopped as exc:
        stopped = f"stopped at the listings: {exc}"

    chosen = [p for p in listings.values() if everything or marked or p.state in (GONE, RESERVED)]
    sellers = sorted({p.seller_id for p in chosen if p.seller_id})
    profiles: dict[str, Optional[Profile]] = {}
    reviews: dict[str, Optional[ReviewPage]] = {}
    names = {p.seller_id: p.seller_name for p in chosen}
    if stopped is None:
        try:
            for n, seller_id in enumerate(sellers, 1):
                profiles[seller_id] = collector.profile(seller_id, names.get(seller_id))
                reviews[seller_id] = page = collector.reviews(seller_id)
                if page is not None:
                    collector.resolve(page)
                if n % 10 == 0 or n == len(sellers):
                    progress(f"sellers {n}/{len(sellers)}")
        except Stopped as exc:
            stopped = f"stopped at the sellers: {exc}"

    records = []
    for page in chosen:
        seller = page.seller_id or ""
        records.append(record(page, seen[page.id], profiles.get(seller), reviews.get(seller)))
    return records, stopped


def _hours(start: Optional[str], end: Optional[str]) -> Optional[float]:
    if not start or not end:
        return None
    try:
        a, b = (datetime.strptime(x, "%Y-%m-%d %H:%M") for x in (start, end))
    except ValueError:
        return None
    return round((b - a).total_seconds() / 3600, 1)


def record(page: ListingPage, seen: Seen, profile: Optional[Profile], reviews: Optional[ReviewPage]) -> dict:
    out: dict[str, Any] = {
        "id": page.id,
        "url": page.url,
        "state": page.state,
        "marked_by_bot": seen.marked,
        "title": page.title or seen.title,
        "price_eur": page.price_eur,
        "price_type": page.price_type,
        "category": " / ".join(c for c in (page.top_category, page.category) if c) or None,
        "kind": page.kind,
        "city": page.city,
        "sent_at": seen.sent_at,
        "marked_at": seen.marked_at,
        "hours_sent_to_marked": _hours(seen.sent_at, seen.marked_at),
        "chats": sorted(seen.chats),
        "views_at_send": seen.views_at_send,
        "saves_at_send": seen.saves_at_send,
        "views_now": page.views,
        "saves_now": page.saves,
        "seller": {
            "id": page.seller_id,
            "name": page.seller_name,
            "type": page.seller_type,
            "url": f"https://www.2dehands.be/u/{slugify(page.seller_name) or 'verkoper'}/{page.seller_id}/"
            if page.seller_id else None,
        },
    }
    if profile is not None:
        out["seller"].update(
            registered=profile.registered, active_for=profile.active_for, reviews=profile.reviews,
            rating=profile.rating, dsa_trader=profile.dsa_trader, business=profile.business,
            review_systems=profile.review_systems,
        )
        out["seller_listings"] = {
            "total": profile.listings_total,
            "by_kind": profile.listings_by_kind,
            "by_category": profile.listings_by_category,
            "first_page": [
                {"title": i.title, "price_eur": i.price_eur, "kind": i.kind, "url": i.url}
                for i in profile.listings if i.id != page.id
            ],
        }
    if reviews is not None:
        out["reviews"] = [
            {"date": r.date, "role": r.role, "kind": r.kind, "category": r.category, "title": r.title,
             "score": r.score, "item_id": r.item_id}
            for r in reviews.reviews
        ]
    if not page.title and seen.title:
        page = replace(page, title=seen.title)
    out["signals"] = seller_signals(profile, reviews, page)
    return out


# ------------------------------------------------------------------------------------------ output


SUMMARY_HEAD = """\
Sold (or removed) 2dehands listings and their sellers. One line per listing:
  id | state now (gone: sold, deleted or expired; reserved; active) | title, price
  | when the bot sent it (UTC), views then; when the night check marked it gone
  | seller: name, account age, what they call themselves (CONSUMER = private), DSA = registered trader
  | listings now: how many, other cars among them, parts and accessories
  | reviews: total; sold N (cars among them), bought N (cars among them); first review
  | cars sold/bought by title, the seller's other car listings
"""


def summary_line(r: dict) -> str:
    s = r.get("signals") or {}
    seller = r["seller"]
    price = f"€{r['price_eur']:g}" if r.get("price_eur") else (r.get("price_type") or "").lower() or "no price"
    sent = f"sent {r['sent_at']}" if r.get("sent_at") else "sent ?"
    if r.get("views_at_send") is not None:
        sent += f" ({r['views_at_send']} views)"
    if r.get("marked_at"):
        hours = r.get("hours_sent_to_marked")
        sent += f", marked gone {r['marked_at']}" + (f" ({hours:g} h later)" if hours is not None else "")
    who = f"{seller.get('name') or '?'} ({seller.get('id') or '?'})"
    if s.get("account_years") is not None:
        who += f", {s['account_years']:g} y"
    if seller.get("type"):
        who += f", {seller['type']}"
    if s.get("dsa_trader") or s.get("business") or s.get("external_reviews"):
        flags = (("DSA trader", s.get("dsa_trader")), ("business", s.get("business")),
                 ("external reviews", s.get("external_reviews")))
        who += ", " + "/".join(name for name, on in flags if on)
    state = r["state"]
    if s.get("relisted"):
        state += " but the same car is online again as " + ", ".join(s["relisted"])
    title = " ".join((r.get("title") or "").split())[:60]
    parts = [r["id"], state, f"{title} {price}", sent, "seller " + who]
    if "listings" in s:
        extra = f", buys-cars ads {s['buys_cars_listings']}" if s.get("buys_cars_listings") else ""
        parts.append(f"listings {s['listings']}: other cars {s['other_car_listings']}, "
                     f"parts {s['part_listings']}{extra}")
    if "reviews_read" in s:
        parts.append(f"reviews {s['reviews_read']}: sold {s['sold']} ({s['cars_sold']} cars), "
                     f"bought {s['bought']} ({s['cars_bought']} cars), since {s.get('first_review') or '-'}")
    cars = [f"{x['role']} {x['date']} {' '.join((x['title'] or '').split())[:50]}"
            for x in r.get("reviews", []) if is_car(x["kind"])]
    relisted = set(s.get("relisted") or [])
    other_cars = [x["title"] for x in (r.get("seller_listings") or {}).get("first_page", [])
                  if x["kind"] == CAR and x["url"].rsplit("/", 1)[-1].split("-")[0] not in relisted]
    if cars:
        parts.append("car deals: " + "; ".join(cars[:6]) + (" …" if len(cars) > 6 else ""))
    if other_cars:
        more = " …" if len(other_cars) > 6 else ""
        parts.append("other car ads: " + "; ".join(" ".join(t.split())[:40] for t in other_cars[:6]) + more)
    return " | ".join(parts)


def totals(records: list[dict]) -> list[str]:
    with_seller = [r for r in records if "listings" in (r.get("signals") or {}) and "reviews_read" in r["signals"]]
    relisted = [r for r in with_seller if r["signals"].get("relisted")]
    with_seller = [r for r in with_seller if not r["signals"].get("relisted")]
    states = ", ".join(f"{k} {v}" for k, v in sorted(Counter(r["state"] for r in records).items()))
    lines = [f"\n{len(records)} listings ({states}); {len(relisted)} of them online again (the same car, a new "
             f"listing: not sold); of the other {len(with_seller)}, with their seller's profile and reviews:"]
    if not with_seller:
        return lines

    def share(test: Callable[[dict], bool]) -> str:
        n = sum(1 for r in with_seller if test(r["signals"]))
        return f"{n} ({100 * n / len(with_seller):.0f}%)"

    lines += [
        f"  seller has no other car listing: {share(lambda s: s['other_car_listings'] == 0)}",
        f"  no car sold before (reviews): {share(lambda s: s['cars_sold'] == 0)}",
        f"  at most 1 car sold before: {share(lambda s: s['cars_sold'] <= 1)}",
        f"  2+ cars sold or bought before: {share(lambda s: s['cars_sold'] + s['cars_bought'] >= 2)}",
        f"  no other car listing and at most 1 car sold: "
        f"{share(lambda s: s['other_car_listings'] == 0 and s['cars_sold'] <= 1)}",
        f"  registered trader (DSA) or business features: {share(lambda s: s.get('dsa_trader') or s.get('business'))}",
        f"  account younger than 1 year: {share(lambda s: (s.get('account_years') or 0) < 1)}",
    ]
    return lines


def write(records: list[dict], out: Path, stopped: Optional[str]) -> None:
    records = sorted(records, key=lambda r: r.get("sent_at") or "", reverse=True)
    with open(out / "sold.jsonl", "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    lines = [SUMMARY_HEAD] + [summary_line(r) for r in records] + totals(records)
    if stopped:
        lines.append(f"\nNot complete: {stopped}. Run the same command again later to go on.")
    (out / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m price_bot.sold", description=__doc__.split("\n\n")[0])
    parser.add_argument("inputs", nargs="+", type=Path,
                        help="bot logs, Telegram exports (JSON), bot databases, link lists")
    parser.add_argument("--out", type=Path, default=Path("sold"), help="output folder (default: sold)")
    parser.add_argument("--rate", type=float, default=15, help="requests a minute to 2dehands (default 15)")
    parser.add_argument("--all", action="store_true", help="also listings still online, with their sellers")
    parser.add_argument("--marked", action="store_true",
                        help="only the listings the bot marked NO LONGER ONLINE (gone within about a day)")
    parser.add_argument("--limit", type=int, help="only the N newest listings")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stderr)

    missing = [p for p in args.inputs if not p.exists()]
    if missing:
        parser.error("not found: " + ", ".join(map(str, missing)))
    seen = read_inputs(args.inputs)
    log.info("%d 2dehands listings in %d input(s)", len(seen), len(args.inputs))
    if not seen:
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    set_host_limit("www.2dehands.be", args.rate, burst=2)
    collector = Collector(SellerPages(HttpClient()), Cache(args.out / "cache.sqlite3"))
    if args.marked:
        log.info("%d of them marked no longer online by the bot", sum(s.marked == GONE for s in seen.values()))
    records, stopped = collect(seen, collector, everything=args.all, marked=args.marked, limit=args.limit,
                               progress=log.info)
    write(records, args.out, stopped)
    log.info("%d listings written to %s (%d pages read now)%s", len(records), args.out / "summary.txt",
             collector.fetched, f"; {stopped}" if stopped else "")
    return 0 if stopped is None else 2


if __name__ == "__main__":
    sys.exit(main())
