"""The bot's history of sent listings, as a file.

The Bot API can't read a chat's history, but the bot keeps everything it sent in its database: each
listing (with its seller), when and to which chat it went, and whether the night check marked it
no longer online (sold or removed) or reserved, and when. One JSON object per line, gzipped::

    {"source": "2dehands", "id": "m2478382182", "url": "...", "title": "Nissan Qashqai",
     "price_eur": 4500, "seller_id": "61624017", "seller_name": "Jan", "chat": "cars_2dehands_4",
     "sent_at": "2026-12-18 17:02:51", "marked": "gone", "marked_at": "2026-12-19 02:41:12", ...}

Times are UTC. ``python -m price_bot.sold`` reads it.

On Railway, set ``SEND_DATA`` to any value: at its next start the bot sends the file to
``ADMIN_CHAT_ID`` (or ``REPORT_CHAT_ID``), once for that value (another value sends it again).
Or, where the database is: ``python -m price_bot.export [--out FILE] [--send]``.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from price_bot.store import GONE, RESERVED, Store

log = logging.getLogger(__name__)

KV_KEY = "send_data"
LIMIT_BYTES = 49 * 1024 * 1024  # the Bot API takes files up to 50 MB


def _utc(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if ts else None


def rows(store: Store, batch: int = 2000) -> Iterator[dict[str, Any]]:
    """Every sent delivery, oldest first, with what the checks found."""
    after = 0
    while True:
        page = store.sent_page(after, batch)
        if not page:
            return
        after = page[-1]["id"]
        checks: dict[tuple[str, str], Any] = {}
        for source in {r["source"] for r in page}:
            ids = [r["listing_id"] for r in page if r["source"] == source]
            for listing_id, check in store.checks(source, ids).items():
                checks[(source, listing_id)] = check
        for row in page:
            yield _row(row, checks.get((row["source"], row["listing_id"])))


def _row(row, check) -> dict[str, Any]:
    listing = json.loads(row["listing_json"])
    details = json.loads(row["details_json"]) if row["details_json"] else {}
    seller = (details or {}).get("seller") or {}
    marked = row["marked"]
    marked_at = None
    if check is not None and marked in (GONE, RESERVED) and check["state"] == marked:
        marked_at = _utc(check["checked_at"])  # the night check that found it so
    return {
        "source": row["source"],
        "id": row["listing_id"],
        "url": listing.get("url"),
        "title": listing.get("title"),
        "price_eur": listing.get("price_eur"),
        "price_type": listing.get("price_type"),
        "make": listing.get("make_slug"),
        "model": listing.get("model"),
        "year": listing.get("year"),
        "mileage_km": listing.get("mileage_km"),
        "city": listing.get("city"),
        "seller_id": listing.get("seller_id"),
        "seller_name": listing.get("seller_name"),
        "seller_at_send": {k: seller.get(k) for k in ("active_for", "reviews", "rating")} if seller else None,
        "chat": row["subscription"],
        "sent_at": _utc(row["sent_at"]),
        "marked": marked,
        "marked_at": marked_at,
        "published_at": _utc(check["published_at"]) if check is not None else None,
        "views_at_send": check["send_views"] if check is not None else None,
        "saves_at_send": check["send_saves"] if check is not None else None,
    }


def write(store: Store, path: Path) -> tuple[int, int]:
    """Writes the file; returns how many listings and how many of them marked no longer online."""
    count = gone = 0
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for item in rows(store):
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
            count += 1
            gone += item["marked"] == GONE
    return count, gone


def send(store: Store, telegram, chat_id: str, folder: Path, now: Optional[float] = None) -> Path:
    stamp = datetime.fromtimestamp(now or time.time(), timezone.utc).strftime("%Y%m%d-%H%M")
    path = folder / f"sent-listings-{stamp}.jsonl.gz"
    count, gone = write(store, path)
    size = path.stat().st_size
    if size > LIMIT_BYTES:
        raise ValueError(f"{path.name} is {size / 1e6:.0f} MB, more than Telegram takes")
    telegram.send_document(chat_id, path.name, path.read_bytes(),
                           f"📦 {count} sent listings, {gone} of them marked no longer online "
                           f"(python -m price_bot.sold {path.name} --marked)")
    log.info("sent %s (%d listings, %d marked no longer online, %.1f MB) to %s", path.name, count, gone,
             size / 1e6, chat_id)
    return path


def send_once(store: Store, telegram, chat_id: Optional[str], value: Optional[str], folder: Path) -> bool:
    """For SEND_DATA: send the file if this value has not been sent yet."""
    if not value or store.kv_get(KV_KEY) == value:
        return False
    if not chat_id:
        log.warning("SEND_DATA is set but there is no ADMIN_CHAT_ID or REPORT_CHAT_ID to send the file to")
        return False
    try:
        send(store, telegram, chat_id, folder)
    except Exception as exc:  # the bot goes on; the next start tries again
        log.warning("SEND_DATA: could not send the history of sent listings: %s", exc)
        return False
    store.kv_set(KV_KEY, value)
    return True


def main(argv: Optional[list[str]] = None) -> int:
    from price_bot.settings import Settings
    from price_bot.telegram import Telegram

    parser = argparse.ArgumentParser(prog="python -m price_bot.export", description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, help="the file to write (default: in DATA_DIR)")
    parser.add_argument("--send", action="store_true", help="send it to ADMIN_CHAT_ID (or REPORT_CHAT_ID)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stderr)
    settings = Settings.from_env()
    store = Store(settings.data_dir / "price_bot.sqlite3")
    if args.send:
        chat_id = settings.admin_chat_id or settings.report_chat_id
        if not chat_id:
            parser.error("--send needs ADMIN_CHAT_ID or REPORT_CHAT_ID")
        send(store, Telegram(settings.bot_token, dry_run=settings.dry_run), chat_id, settings.data_dir)
        return 0
    path = args.out or settings.data_dir / "sent-listings.jsonl.gz"
    count, gone = write(store, path)
    log.info("%s: %d sent listings, %d of them marked no longer online", path, count, gone)
    return 0


if __name__ == "__main__":
    sys.exit(main())
