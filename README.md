# Price Bot

Telegram sniper for new car listings on **2dehands.be** and **AutoScout24** (Belgium, private
sellers). Every new listing that matches a search is posted to a Telegram chat with a price
comparison against **otomoto.pl** (Poland).

## How it works

```
 watcher (one per search)          SQLite (data/price_bot.sqlite3)          sender (one per chat)
 ────────────────────────          ───────────────────────────────          ─────────────────────
 poll the newest listings      ──▶  seen: every listing ever returned   ──▶  send to Telegram at once,
 new id? match filters?            deliveries: outbox (pending/sent)        retry until it confirms;
                                                                            then add otomoto + seller
                                                                            info by editing the message
 audit (hourly): crawls the whole result list and checks that every matching listing was delivered
```

* **Fast.** Each site's request budget is used for polling as often as it allows (2dehands about
  every 6–7 s, AutoScout24 about every 6 s, the whole AutoScout24 list every 20 s). A new listing
  is sent the moment it is found; the Otomoto price comparison and the seller info are looked up
  afterwards and added to the message by editing it.
* **Nothing is lost.** A matching listing is written to the outbox in the same transaction that
  marks it as seen. Telegram outages, 429 rate limits and crashes only delay a message: it stays
  `pending` and is retried (also after a restart). Photos Telegram can't fetch fall back to a text
  message, and HTML Telegram can't parse falls back to plain text.
* **New = never seen before.** The bot keeps every listing id a search has returned. It doesn't
  rely on "id greater than the last id", which dropped listings that appear out of order. The
  first start records what is online as a baseline and sends nothing.
* **No gaps.** Each poll reads until it reaches listings it already knows, so a slow poll or a
  burst of listings can't skip anything. Listings don't always appear at the top: AutoScout24
  sorts by creation date, so a listing that goes online after review (on a weekday morning about
  40% of them) or whose price is lowered into the range shows up further down. On AutoScout24 the
  bot records the whole list when it starts and reads the whole list again every 20 s (3 requests
  of 400); on 2dehands a background sweep cycles through the whole result list. After a
  restart the bot catches up on what it missed, as long as the downtime was shorter than
  `CATCHUP_WINDOW_MIN`.
* **2dehands is several lists in one.** Sorted by date, its result list is really several
  newest-first lists one after the other (one small at the top, the main one starting around
  page 8 late in the day), and each gets new listings at its own start. The old bot only read the
  top, so it missed most listings. The bot now finds where each list starts and reads there, about
  one request per list per poll (see `price_bot/sources/twodehands.py`). Now and then 2dehands
  answers with lists missing (the listings stop early, or "0 results") and a moment later
  everything is back, so such an answer is asked again before the bot believes it.
* **Rate limits.** 2dehands blocks an address (HTTP 403) above ~140 requests in 5 minutes.
  AutoScout24 answered 429 after ~145 requests at one a second and then limited the address more
  strictly for a while; 23 a minute ran for 13 hours without one. All requests to a site go
  through one limiter (`RATE_LIMIT_2DEHANDS`, `RATE_LIMIT_AUTOSCOUT24`: 26 and 24 a minute by
  default); 90% of it is for polling, the rest for the seller lookups and the audit. `SPEED=50`
  halves all requests. If a site blocks the bot anyway (e.g. because other traffic shares the
  outgoing address), the bot backs off, tries again at least once a minute and carries on where it
  stopped: listings published during the block are sent when it ends.
* **Self-check.** Every `AUDIT_INTERVAL_MIN` the bot crawls each search completely, independently
  of the watcher, and reports to `ADMIN_CHAT_ID`, e.g. `✅ cars_2dehands_4: 154/154 delivered`, or
  lists every matching listing that didn't reach the chat. Listings that only the background sweep
  found are counted as "found late".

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
| `SPEED` | `100` | percent of the fastest polling; `50` = half the requests |
| `RATE_LIMIT_2DEHANDS` | `26` | requests per minute to 2dehands, everything together (polls use 90%) |
| `RATE_LIMIT_AUTOSCOUT24` | `24` | the same for AutoScout24 |
| `POLL_INTERVAL_2DEHANDS` | `1` | shortest time between polls in seconds (the budget usually decides) |
| `POLL_INTERVAL_AUTOSCOUT24` | `1` | the same for AutoScout24 |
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

The bot checks itself every `AUDIT_INTERVAL_MIN` (default 60): it crawls each search completely,
independently of how it found the listings, and compares every matching listing with what was
delivered. The report goes to `ADMIN_CHAT_ID`, e.g. `✅ cars_2dehands_4: 415/415 delivered`, or
lists each listing that did not reach the chat (`never_seen`, `pending`, `failed`, `error`) with
its link. A listing the bot has not seen yet is checked again 5 minutes later before it is
reported, since the bot may still be finding it.

In the morning, print the night's reports (no requests to the sites, so it is instant and safe
next to the running bot):

```shell
poetry run python -m price_bot.audit --history 12    # uses the same .env / DATA_DIR as the bot
```

It lists every report of the last 12 hours, then the listings any of them reported as not
delivered and which of those are still not delivered now (exit code 1 if any).

To check again from scratch, run it without `--history`: it crawls the sites itself (on 2dehands
"since yesterday", so the evening before is covered too; `--today-only` for a quicker run). It
reads slowly (5 requests a minute) so that, next to the bot, 2dehands does not block the address.

## Tests

```shell
poetry run pytest            # offline unit tests
poetry run pytest -m live    # quick checks against the real sites/APIs
```
