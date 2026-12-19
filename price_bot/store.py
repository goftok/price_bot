"""Persistent state (SQLite).

* ``searches``   – one row per watched search: baseline time, id floor, last successful poll.
* ``seen``       – every listing a search has ever returned, and what happened to it.
* ``deliveries`` – the outbox. A matching listing is written here in the same transaction
                   that marks it seen, so it is never lost: if Telegram is down or the
                   process dies, it is sent on the next attempt / after restart.
* ``audits``     – results of the self-check that re-crawls the sites.
* ``kv``         – small caches (otomoto taxonomy, exchange rate).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from price_bot.models import Listing

SCHEMA = """
CREATE TABLE IF NOT EXISTS searches (
    key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    query_json TEXT NOT NULL,
    subscriptions_json TEXT NOT NULL,
    baselined_at REAL,
    floor_id INTEGER,
    last_ok_at REAL
);
CREATE TABLE IF NOT EXISTS seen (
    search_key TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    first_seen_at REAL NOT NULL,
    sort_key INTEGER,
    promoted INTEGER NOT NULL DEFAULT 0,
    price_eur INTEGER,
    title TEXT,
    url TEXT,
    outcome TEXT NOT NULL,
    detail TEXT,
    PRIMARY KEY (search_key, listing_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    source TEXT NOT NULL,
    listing_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    created_at REAL NOT NULL,
    sent_at REAL,
    message_id INTEGER,
    last_error TEXT,
    UNIQUE (subscription, listing_id)
);
CREATE INDEX IF NOT EXISTS deliveries_queue ON deliveries (status, chat_id, next_attempt_at);
CREATE TABLE IF NOT EXISTS audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at REAL NOT NULL,
    subscription TEXT NOT NULL,
    expected INTEGER NOT NULL,
    delivered INTEGER NOT NULL,
    problems_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS listing_checks (
    source TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    state TEXT NOT NULL,
    published_at REAL,
    checked_at REAL NOT NULL,
    PRIMARY KEY (source, listing_id)
);
"""
# Columns added after the first release (existing databases get them at start).
COLUMNS = [
    ("deliveries", "details_json", "TEXT"),  # what the lookups found (Otomoto, seller), to rebuild the message
    ("deliveries", "marked", "TEXT"),  # the listing state shown in the message (reserved, gone)
    ("listing_checks", "views", "INTEGER"),  # 2dehands: views and saves when it was looked at
    ("listing_checks", "saves", "INTEGER"),
    ("listing_checks", "send_views", "INTEGER"),  # 2dehands: views and saves right after it was sent
    ("listing_checks", "send_saves", "INTEGER"),
    ("listing_checks", "send_read_at", "REAL"),  # when that page was read
]

# listing_checks.state values (the nightly check)
ACTIVE, RESERVED, GONE = "active", "reserved", "gone"

# seen.outcome values
BASELINE = "baseline"  # present when the bot (re)started: never sent
BELOW_FLOOR = "below_floor"  # older than the baseline (2dehands id floor): never sent
MATCHED = "matched"  # matched at least one subscription: queued for delivery
FILTERED = "filtered"  # matched no subscription
ERROR = "error"  # could not be processed (see seen.detail); the audit reports it

PENDING, SENT, FAILED = "pending", "sent", "failed"


@dataclass
class SearchState:
    key: str
    source: str
    query: dict
    baselined_at: Optional[float]
    floor_id: Optional[int]
    last_ok_at: Optional[float]


@dataclass
class Delivery:
    id: int
    subscription: str
    chat_id: str
    listing: Listing
    attempts: int
    created_at: float


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._queued = threading.Condition()  # signalled when a delivery is queued
        self._queue_version = 0
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            for table, column, kind in COLUMNS:
                existing = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
                if column not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    # ------------------------------------------------------------------ searches

    def register_search(self, key: str, source: str, query: dict, subscriptions: list[dict]) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO searches (key, source, query_json, subscriptions_json) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET query_json=excluded.query_json, "
                "subscriptions_json=excluded.subscriptions_json",
                (key, source, json.dumps(query, sort_keys=True), json.dumps(subscriptions, sort_keys=True)),
            )

    def get_search(self, key: str) -> Optional[SearchState]:
        rows = self._query("SELECT * FROM searches WHERE key = ?", (key,))
        if not rows:
            return None
        r = rows[0]
        return SearchState(
            r["key"], r["source"], json.loads(r["query_json"]), r["baselined_at"], r["floor_id"], r["last_ok_at"]
        )

    def searches(self) -> list[tuple[str, str, dict, list[dict]]]:
        """(key, source, query, subscriptions) of every registered search."""
        return [
            (r["key"], r["source"], json.loads(r["query_json"]), json.loads(r["subscriptions_json"]))
            for r in self._query("SELECT * FROM searches")
        ]

    def take_over(self, key: str, old_keys: list[str]) -> int:
        """A search that replaces others (its query changed): it knows what they saw, continues from
        their last poll (catch-up instead of a new baseline), and they are no longer watched.
        Returns how many listings it took over."""
        if not old_keys:
            return 0
        marks = ",".join("?" * len(old_keys))
        with self._tx() as c:
            state = c.execute("SELECT baselined_at FROM searches WHERE key = ?", (key,)).fetchone()
            taken = 0
            if state is not None and state["baselined_at"] is None:
                taken = c.execute(
                    "INSERT OR IGNORE INTO seen (search_key, listing_id, first_seen_at, sort_key, promoted, price_eur, "
                    f"title, url, outcome, detail) SELECT ?, listing_id, first_seen_at, sort_key, promoted, price_eur, "
                    f"title, url, outcome, detail FROM seen WHERE search_key IN ({marks})",
                    (key, *old_keys),
                ).rowcount
                old = c.execute(
                    f"SELECT MIN(baselined_at) AS b, MIN(last_ok_at) AS ok, MAX(floor_id) AS floor FROM searches "
                    f"WHERE key IN ({marks}) AND baselined_at IS NOT NULL",
                    old_keys,
                ).fetchone()
                if old["b"] is not None:
                    c.execute(
                        "UPDATE searches SET baselined_at = ?, last_ok_at = ?, floor_id = ? WHERE key = ?",
                        (old["b"], old["ok"], old["floor"], key),
                    )
            c.execute(f"UPDATE searches SET subscriptions_json = '[]' WHERE key IN ({marks})", old_keys)
            return taken

    def touch_ok(self, key: str, at: float) -> None:
        with self._tx() as c:
            c.execute("UPDATE searches SET last_ok_at = ? WHERE key = ?", (at, key))

    # ---------------------------------------------------------------------- seen

    def seen_ids(self, key: str, listing_ids: Iterable[str]) -> set[str]:
        ids = list(dict.fromkeys(listing_ids))
        found: set[str] = set()
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            rows = self._query(
                f"SELECT listing_id FROM seen WHERE search_key = ? AND listing_id IN ({marks})", [key, *chunk]
            )
            found.update(r["listing_id"] for r in rows)
        return found

    def record_baseline(self, key: str, listings: list[Listing], at: float, floor_id: Optional[int]) -> None:
        """Mark everything currently listed as seen without sending it."""
        with self._tx() as c:
            c.executemany(
                "INSERT OR IGNORE INTO seen (search_key, listing_id, first_seen_at, sort_key, promoted, price_eur, "
                "title, url, outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        key,
                        item.id,
                        at,
                        item.sort_key,
                        int(item.promoted),
                        item.price_eur,
                        item.title,
                        item.url,
                        BASELINE,
                    )
                    for item in listings
                ],
            )
            c.execute(
                "UPDATE searches SET baselined_at = ?, last_ok_at = ?, "
                "floor_id = CASE WHEN ? IS NULL THEN floor_id ELSE MAX(COALESCE(floor_id, 0), ?) END WHERE key = ?",
                (at, at, floor_id, floor_id, key),
            )

    def record_listing(
        self,
        key: str,
        listing: Listing,
        at: float,
        outcome: str,
        detail: Optional[dict[str, str]] = None,
        deliveries: Iterable[tuple[str, str]] = (),
    ) -> None:
        """Mark a listing seen and queue its deliveries in one transaction."""
        listing_json = json.dumps(listing.to_dict(), ensure_ascii=False)
        with self._tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO seen (search_key, listing_id, first_seen_at, sort_key, promoted, price_eur, "
                "title, url, outcome, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key,
                    listing.id,
                    at,
                    listing.sort_key,
                    int(listing.promoted),
                    listing.price_eur,
                    listing.title,
                    listing.url,
                    outcome,
                    json.dumps(detail, ensure_ascii=False) if detail else None,
                ),
            )
            for subscription, chat_id in deliveries:
                c.execute(
                    "INSERT OR IGNORE INTO deliveries (subscription, chat_id, listing_id, source, listing_json, "
                    "status, "
                    "next_attempt_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (subscription, str(chat_id), listing.id, listing.source, listing_json, PENDING, at, at),
                )
        if deliveries:
            with self._queued:
                self._queue_version += 1
                self._queued.notify_all()

    @property
    def queue_version(self) -> int:
        """Changes whenever a delivery is queued (see ``wait_for_queue``)."""
        return self._queue_version

    def wait_for_queue(self, version: int, timeout: float) -> None:
        """Wait until a delivery is queued after ``version`` was read, at most ``timeout`` seconds."""
        with self._queued:
            self._queued.wait_for(lambda: self._queue_version != version, timeout)

    def seen_rows(self, key: str) -> dict[str, sqlite3.Row]:
        return {r["listing_id"]: r for r in self._query("SELECT * FROM seen WHERE search_key = ?", (key,))}

    # ---------------------------------------------------------------- deliveries

    def next_pending(self, chat_id: str, now: float) -> Optional[Delivery]:
        rows = self._query(
            "SELECT * FROM deliveries WHERE status = ? AND chat_id = ? AND next_attempt_at <= ? "
            "ORDER BY created_at, id LIMIT 1",
            (PENDING, str(chat_id), now),
        )
        if not rows:
            return None
        r = rows[0]
        return Delivery(
            r["id"],
            r["subscription"],
            r["chat_id"],
            Listing.from_dict(json.loads(r["listing_json"])),
            r["attempts"],
            r["created_at"],
        )

    def retarget_pending(self, subscription: str, chat_id: str, now: float) -> int:
        """Send what is still pending for a subscription to its chat as configured now (the chat id
        was changed or corrected). Returns how many messages moved."""
        with self._tx() as c:
            cur = c.execute(
                "UPDATE deliveries SET chat_id = ?, attempts = 0, next_attempt_at = MIN(next_attempt_at, ?) "
                "WHERE subscription = ? AND status = ? AND chat_id != ?",
                (str(chat_id), now, subscription, PENDING, str(chat_id)),
            )
            return cur.rowcount

    def pending_chats(self) -> set[str]:
        return {
            r["chat_id"] for r in self._query("SELECT DISTINCT chat_id FROM deliveries WHERE status = ?", (PENDING,))
        }

    def mark_sent(self, delivery_id: int, message_id: Optional[int], at: float) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE deliveries SET status = ?, sent_at = ?, message_id = ?, attempts = attempts + 1 WHERE id = ?",
                (SENT, at, message_id, delivery_id),
            )

    def defer(self, delivery_id: int, next_attempt_at: float, error: str, count_attempt: bool = True) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE deliveries SET next_attempt_at = ?, last_error = ?, attempts = attempts + ? WHERE id = ?",
                (next_attempt_at, error[:500], 1 if count_attempt else 0, delivery_id),
            )

    def mark_failed(self, delivery_id: int, error: str) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE deliveries SET status = ?, last_error = ?, attempts = attempts + 1 WHERE id = ?",
                (FAILED, error[:500], delivery_id),
            )

    def retry_now(self) -> None:
        """After a restart, retry everything still pending straight away."""
        with self._tx() as c:
            c.execute("UPDATE deliveries SET next_attempt_at = 0 WHERE status = ?", (PENDING,))

    def set_details(self, subscription: str, listing_id: str, details: dict) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE deliveries SET details_json = ? WHERE subscription = ? AND listing_id = ?",
                (json.dumps(details, ensure_ascii=False), subscription, listing_id),
            )

    def set_marked(self, delivery_id: int, marked: Optional[str]) -> None:
        with self._tx() as c:
            c.execute("UPDATE deliveries SET marked = ? WHERE id = ?", (marked, delivery_id))

    def sent_page(self, after_id: int, limit: int = 2000) -> list[sqlite3.Row]:
        """Sent deliveries by id, ``limit`` at a time (for an export of everything)."""
        return self._query("SELECT * FROM deliveries WHERE status = ? AND id > ? ORDER BY id LIMIT ?",
                           (SENT, after_id, limit))

    def sent_since(self, since: float) -> list[sqlite3.Row]:
        """Deliveries sent since then, oldest first."""
        return self._query("SELECT * FROM deliveries WHERE status = ? AND sent_at >= ? ORDER BY sent_at", (SENT, since))

    def record_check(
        self,
        source: str,
        listing_id: str,
        state: str,
        published_at: Optional[float],
        at: float,
        views: Optional[int] = None,
        saves: Optional[int] = None,
    ) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO listing_checks (source, listing_id, state, published_at, checked_at, views, saves) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source, listing_id) DO UPDATE SET state = excluded.state, "
                "checked_at = excluded.checked_at, "
                "published_at = COALESCE(excluded.published_at, listing_checks.published_at), "
                "views = COALESCE(excluded.views, listing_checks.views), "
                "saves = COALESCE(excluded.saves, listing_checks.saves)",
                (source, listing_id, state, published_at, at, views, saves),
            )

    def record_send_views(
        self, source: str, listing_id: str, views: int, saves: int, published_at: Optional[float], at: float
    ) -> None:
        """How often the listing had been looked at when the bot sent it (the first such read counts)."""
        with self._tx() as c:
            c.execute(
                "INSERT INTO listing_checks (source, listing_id, state, published_at, checked_at, send_views, "
                "send_saves, send_read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source, listing_id) DO UPDATE "
                "SET published_at = COALESCE(listing_checks.published_at, excluded.published_at), "
                "send_views = COALESCE(listing_checks.send_views, excluded.send_views), "
                "send_saves = COALESCE(listing_checks.send_saves, excluded.send_saves), "
                "send_read_at = COALESCE(listing_checks.send_read_at, excluded.send_read_at)",
                (source, listing_id, ACTIVE, published_at, at, views, saves, at),
            )

    def checks(self, source: str, listing_ids: Iterable[str]) -> dict[str, sqlite3.Row]:
        ids = list(dict.fromkeys(listing_ids))
        found: dict[str, sqlite3.Row] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for row in self._query(
                f"SELECT * FROM listing_checks WHERE source = ? AND listing_id IN ({marks})", [source, *chunk]
            ):
                found[row["listing_id"]] = row
        return found

    def deliveries_for(self, subscription: str) -> dict[str, sqlite3.Row]:
        rows = self._query("SELECT * FROM deliveries WHERE subscription = ?", (subscription,))
        return {r["listing_id"]: r for r in rows}

    def delivery_counts(self, since: float = 0) -> dict[tuple[str, str], int]:
        rows = self._query(
            "SELECT subscription, status, COUNT(*) AS n FROM deliveries WHERE created_at >= ? "
            "GROUP BY subscription, status",
            (since,),
        )
        return {(r["subscription"], r["status"]): r["n"] for r in rows}

    # ------------------------------------------------------------- audits & misc

    def record_audit(self, at: float, subscription: str, expected: int, delivered: int, problems: list[dict]) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO audits (ran_at, subscription, expected, delivered, problems_json) VALUES (?, ?, ?, ?, ?)",
                (at, subscription, expected, delivered, json.dumps(problems, ensure_ascii=False)),
            )

    def audits_since(self, since: float) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM audits WHERE ran_at >= ? ORDER BY ran_at, id", (since,))

    def kv_get(self, key: str, max_age: Optional[float] = None) -> Optional[str]:
        rows = self._query("SELECT value, updated_at FROM kv WHERE key = ?", (key,))
        if not rows:
            return None
        if max_age is not None and time.time() - rows[0]["updated_at"] > max_age:
            return None
        return rows[0]["value"]

    def kv_set(self, key: str, value: str) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, time.time()),
            )

    def prune(self, now: float, seen_days: float = 60, deliveries_days: float = 60) -> None:
        cutoff = now - seen_days * 86400
        with self._tx() as c:
            # Raise the id floor past whatever we forget, so a forgotten listing is never re-sent.
            c.execute(
                "UPDATE searches SET floor_id = MAX(COALESCE(floor_id, 0), "
                "(SELECT MAX(sort_key) FROM seen WHERE seen.search_key = searches.key AND first_seen_at < ?)) "
                "WHERE floor_id IS NOT NULL AND EXISTS "
                "(SELECT 1 FROM seen WHERE seen.search_key = searches.key AND first_seen_at < ? "
                "AND sort_key IS NOT NULL)",
                (cutoff, cutoff),
            )
            c.execute("DELETE FROM seen WHERE first_seen_at < ?", (cutoff,))
            c.execute(
                "DELETE FROM deliveries WHERE status != ? AND created_at < ?", (PENDING, now - deliveries_days * 86400)
            )
            c.execute("DELETE FROM audits WHERE ran_at < ?", (now - deliveries_days * 86400,))
            c.execute("DELETE FROM listing_checks WHERE checked_at < ?", (now - deliveries_days * 86400,))
