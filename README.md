# Price Bot

Telegram sniper for new car listings on **2dehands.be** and **AutoScout24** (Belgium, private
sellers). Every new listing that matches a search is posted to a Telegram chat with a price
comparison against **otomoto.pl** (Poland).

## How it works

```
 watcher (one per search)          SQLite (data/price_bot.sqlite3)          sender (one per chat)
 ────────────────────────          ───────────────────────────────          ─────────────────────
 poll newest pages every ~8s  ──▶  seen: every listing ever returned   ──▶  enrich (otomoto, seller)
 new id? match filters?            deliveries: outbox (pending/sent)        send to Telegram, retry
                                                                            until Telegram confirms
 audit (hourly): re-crawls the sites deeply and checks that every matching listing was delivered
```

* **Nothing is lost.** A matching listing is written to the outbox in the same transaction that
  marks it as seen. Telegram outages, 429 rate limits and crashes only delay a message: it stays
  `pending` and is retried (also after a restart). Photos Telegram can't fetch fall back to a text
  message, and HTML Telegram can't parse falls back to plain text.
* **New = never seen before.** The bot keeps every listing id a search has returned. It doesn't
  rely on "id greater than the last id", which dropped listings that appear out of order. The
  first start records what is online as a baseline and sends nothing.
* **No gaps.** Each poll scans pages until it reaches listings it already knows, so a slow
  poll or a burst of listings can't skip anything. Every ~30th poll scans deeper for late
  arrivals. After a restart the bot catches up on what it missed, as long as the downtime was
  shorter than `CATCHUP_WINDOW_MIN`.
* **Self-check.** Every `AUDIT_INTERVAL_MIN` the bot crawls each search far deeper than the
  watcher and reports to `ADMIN_CHAT_ID`, e.g. `✅ cars_2dehands_4: 154/154 delivered`, or lists
  every matching listing that didn't reach the chat.

## Setup

Requires Python 3.12+ and Poetry.

```shell
poetry install
cp .env.example .env   # then fill in the values
poetry run python main.py
```

### Environment variables

| Variable | Default | |
|---|---|---|
| `BOT_TOKEN` | – | Telegram bot token (required unless `DRY_RUN=1`) |
| `CHAT_ID4`, `CHAT_ID5` | – | chats used by the configs in `price_bot/config.py` |
| `CONFIG_TO_USE` | `all` | `all`, one config name, or a comma-separated list |
| `ADMIN_CHAT_ID` | – | where alerts and audit reports go (optional, recommended) |
| `DATA_DIR` | `data` | where the SQLite database lives; **must be persistent** (Railway volume) |
| `DRY_RUN` | `0` | `1` = log messages instead of sending them |
| `POLL_INTERVAL_2DEHANDS` / `POLL_INTERVAL_AUTOSCOUT24` | `8` | seconds between polls |
| `AUDIT_INTERVAL_MIN` | `60` | self-check interval, `0` disables it |
| `CATCHUP_WINDOW_MIN` | `180` | after longer downtime the bot re-baselines instead of sending a backlog |
| `ENRICH_OTOMOTO` / `ENRICH_SELLER` | `1` | otomoto price comparison / 2dehands seller info |
| `PLN_PER_EUR` | live NBP rate | fixed exchange rate override |
| `LOG_LEVEL` | `INFO` | |

## Deploying on Railway

Run **one service** with `CONFIG_TO_USE=all`. The two 2dehands configs then share one poller, so
there are half the requests and one database. Running one service per config (as before) still
works.

Attach a **volume** and set `DATA_DIR` to its mount path (e.g. `/data`). Without a volume the
database is wiped on every deploy. The bot then re-baselines and doesn't flood the chat, but
listings published while the deploy was running are skipped.

## Searches

Edit `price_bot/config.py`. Each `SearchConfig` has a `source` (`2dehands` or `autoscout24`),
the site query, `Filters` (price, year, mileage, makes, automatic only, distance) and the env
variable holding the chat id.

## Checking that everything was delivered

```shell
poetry run python -m price_bot.audit      # uses the same .env / DATA_DIR as the bot
```

It prints, per config, how many matching listings appeared since the bot started and how many
were delivered, and lists any that weren't (`never_seen`, `pending`, `failed`) with links. The
exit code is non-zero if something was missed. The same report is sent to `ADMIN_CHAT_ID`
every hour.

## Tests

```shell
poetry run pytest            # offline unit tests
poetry run pytest -m live    # quick checks against the real sites/APIs
```
