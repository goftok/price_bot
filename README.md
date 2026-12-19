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
  every 4–6 s, AutoScout24 about every 6 s, the whole AutoScout24 list every 20 s). A 2dehands run
  that brings few of the new listings (the small one on top: about 1 in 20) is read every 3rd poll
  only, so the main run is read more often. A new listing
  is sent the moment it is found; the Otomoto price comparison, the 2dehands seller info and the
  AutoScout24 seller's phone number are looked up afterwards and added to the message by editing
  it (what takes longer than 20 s comes with a second edit).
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
  AutoScout24 limits how often the same URL is asked for (HTTP 429): about 25 in a row, then
  roughly 10-12 a minute; different URLs barely count. How strict it is differs between addresses
  (on Railway it blocked at a rate that ran fine elsewhere). All requests to a site go through one
  limiter; `RATE_LIMIT_2DEHANDS` and `RATE_LIMIT_AUTOSCOUT24` (26 and 24 a minute) are the most
  it uses, 90% of it for polling, the rest for the seller lookups and the audit. **When a site
  blocks, the bot slows down by itself**: that site's rate drops by 20%, rises again by 5% after
  every 10 minutes without a block, but for 2 hours stays below the rate that was blocked. It
  settles just under the address's limit instead of running into it every few minutes. A lone
  refusal doesn't count (some addresses get an isolated 403 from 2dehands now and then, whatever
  the rate): a block is one that persists (the next request is refused too) or, for a 429, comes
  again within 15 minutes. The rate it learned is kept across restarts, logged in the heartbeat
  (`site 17.3/24 requests/min (3 refused, 1× slowed down since start)`) and shown in the night
  report. AutoScout24's whole-list read then also happens less often, so the
  top of the list is still polled often. `SPEED=50` halves all requests. During a block the bot
  tries again at least once a minute (or when the site says, `Retry-After`) and carries on where
  it stopped: listings published during the block are sent when it ends.
* **Self-check.** Every `AUDIT_INTERVAL_MIN` the bot crawls each search completely, independently
  of the watcher, and writes the result to the log, e.g. `✅ cars_2dehands_4: 154/154 delivered`,
  or every matching listing that didn't reach the chat (a warning). Listings that only the
  background sweep found are counted as "found late". The chat gets statistics once a day, in the
  night report.
* **Night check.** At 03:30 (Brussels) the bot looks at what it sent in the last 24 hours: a
  listing that is no longer online gets "❌ NO LONGER ONLINE (sold or removed)" on top of its
  message, a reserved one "⏸️ RESERVED", and a report with speed and completeness goes to
  `ADMIN_CHAT_ID` (see [Night report](#night-report)).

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
| `ADMIN_CHAT_ID` | – | where alerts go, e.g. a site failing for 5 min (optional, recommended) |
| `REPORT_CHAT_ID` | `ADMIN_CHAT_ID` | where the night report goes |
| `DATA_DIR` | `data` | where the SQLite database lives; **must be persistent** (Railway volume) |
| `DRY_RUN` | `0` | `1` = log messages instead of sending them |
| `SPEED` | `100` | percent of the fastest polling; `50` = half the requests |
| `RATE_LIMIT_2DEHANDS` | `26` | most requests per minute to 2dehands, everything together (polls use 90%); lower by itself when the site blocks |
| `RATE_LIMIT_AUTOSCOUT24` | `24` | the same for AutoScout24 |
| `POLL_INTERVAL_2DEHANDS` | `1` | shortest time between polls in seconds (the budget usually decides) |
| `POLL_INTERVAL_AUTOSCOUT24` | `1` | the same for AutoScout24 |
| `AUDIT_INTERVAL_MIN` | `60` | self-check interval (log only), `0` disables it |
| `NIGHTLY_AT` | `03:30` | Brussels time of the night check and report, `off` disables it |
| `NIGHTLY_SAMPLE` | `100` | listing pages per site read at night for the publication times |
| `NIGHTLY_RATE` | `10` | most requests per minute per site for the night check (40% of the site's rate) |
| `CATCHUP_WINDOW_MIN` | `180` | after longer downtime the bot re-baselines instead of sending a backlog |
| `ENRICH_OTOMOTO` / `ENRICH_SELLER` | `1` | otomoto price comparison / 2dehands seller info |
| `ENRICH_PHONE` | `1` | AutoScout24: the seller's phone number, added to the message |
| `VIEWS_AT_SEND` | `30` | % of the 2dehands listings whose views are read right after sending (100 = all; each is a request) |
| `SEND_DATA` | – | any value: at the next start the bot sends its history of sent listings (with the sold marks) to `ADMIN_CHAT_ID` as a file, once for that value |
| `PLN_PER_EUR` | live NBP rate | fixed exchange rate override |
| `LOG_LEVEL` | `INFO` | |

## Deploying on Railway

Run **one service** with `CONFIG_TO_USE=all`. The two 2dehands configs then share one poller, so
there are half the requests and one database. Running one service per config (as before) still
works.

**Attach a volume.** Every deploy (a push, a variable change, a restart) starts the bot in a new
container whose own disk is empty. A volume is a disk that stays. Without one the database is
wiped on every deploy: the bot starts from scratch (it doesn't flood the chat, but listings
published while the deploy was running are skipped), the request rates it learned and the night
report's 24 hours start over. The bot warns in `ADMIN_CHAT_ID` at start when it runs on Railway
without a volume.

1. In the project, press ⌘K (or right-click the canvas) and create a volume; pick the bot's service.
2. Mount path: `/data`.
3. Leave `DATA_DIR` unset (the bot uses the volume's path, `RAILWAY_VOLUME_MOUNT_PATH`) or set it
   to `/data`. If it is set to anything else (e.g. `data`), remove it or change it.
4. Redeploy. The start log says `database /data`. The first start on the new volume records the
   current listings as usual; from then on a redeploy catches up on what was published meanwhile
   (up to `CATCHUP_WINDOW_MIN`, 3 hours).

The database stays small (old rows are pruned), so the smallest volume is plenty. With a volume
Railway stops the old deployment before starting the new one, so a deploy has a few seconds of
downtime; the bot catches up after it. Optional: scheduled backups in the service's Backups tab.

## Searches

Edit `price_bot/config.py`. Each `SearchConfig` has a `source` (`2dehands` or `autoscout24`),
the site query, `Filters` (price, year, mileage, makes, automatic only, distance) and the env
variable holding the chat id.

## Checking that everything was delivered

The bot checks itself every `AUDIT_INTERVAL_MIN` (default 60): it crawls each search completely,
independently of how it found the listings, and compares every matching listing with what was
delivered. The report goes to the log (not to the chat, which gets the night report once a day),
e.g. `✅ cars_2dehands_4: 415/415 delivered`, or lists each listing that did not reach the chat
(`never_seen`, `pending`, `failed`, `error`) with its link. A listing the bot has not seen yet is checked again 5 minutes later before it is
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

## Night report

Every night at `NIGHTLY_AT` (03:30 Brussels time, when hardly anything is published) the bot
checks the last 24 hours and sends a report to `REPORT_CHAT_ID` (or `ADMIN_CHAT_ID` if that is not
set). Per site:

* **Sent**: how many listings went to the chats.
* **Published → in the chat** (2dehands) / **Created → in the chat** (AutoScout24): median,
  mean, 90th percentile, and the share that arrived within 10, 15, 30 and 60 s. The publication
  time is only on the listing's own page: for 2dehands up to `NIGHTLY_SAMPLE` pages are read for
  it at night; AutoScout24's page is read anyway for the phone number, which gives the creation
  time of every listing. AutoScout24 shows a listing in its search about 30 s after it was
  created, so its numbers can't get much below that. The slowest (over 60 s) are listed with their
  links; listings published while the bot was restarting are counted apart (the bot was not
  running, so they say nothing about its speed).
* **Found → in the chat**: from the moment the bot saw a listing to the moment Telegram accepted
  the message (normally under a second).
* **Completeness**: every listing that matches a config and was online since yesterday, against
  what was sent, e.g. `✅ cars_2dehands_4: 412/412 of the matching listings online since yesterday
  delivered (100.0%)`. Each one that was lost is listed with its link and why ("never seen by the
  bot", "sending failed (…)", …), for debugging.
* **Views when we sent it** (2dehands): how many people had already opened the listing when the
  bot's message went out, e.g. `0 views 64% · 1 views 18% · 2-4 views 14% · 5+ views 4%`: the
  speed compared with everyone else (a listing can have 15-20 views within 2-3 minutes). The page
  is read right after sending for `VIEWS_AT_SEND` percent of the listings (default 30: each read is
  a request from the polling budget; 100 measures every listing). Each read gets a log line, e.g.
  `2dehands m2476190864: 0 views, 0 saves when sent (9 s after publication; page read 0.6 s after
  sending; found at position 41, page 2)`. Every "sent" line in the log also says where the listing
  was found in the site's result list ("found at position 41, page 2"). The bot's own page reads were not counted as views in a live test.
* **Views** (2dehands): how often the listings were looked at ("bekeken") and saved ("bewaard"),
  from the same pages (the search results don't have it), with the most viewed ones. Every page
  looked at also gets a log line, e.g. `nightly 2dehands m2476122866: 49 views, 0 saves after 9 h`.
* **No longer online**: how many of the sent listings are gone or reserved, and how many
  messages were marked. Each one also gets a log line with its seller, e.g. `nightly 2dehands
  m2478380695: no longer online (sold or removed) 10 h after publication; 4 views, 0 saves when
  sent: ford transit h3 l3 https://www.2dehands.be/…; seller Jan 61624017` (see below).

Then, for the bot: restarts in the last 24 hours, polls, requests and errors per watcher since the
last report, and Telegram sent/failed/waiting.

**Marking sent messages.** A sent listing that is still in the site's result list is online
(on 2dehands the list also says whether it is reserved), which costs no extra requests. Only
listings missing from the list get their page checked. Neither site tells sold from removed:
2dehands answers HTTP 410 "Dit zoekertje is helaas verlopen" for both, AutoScout24 404 or status
"Inactive". Such a message is edited to start with `❌ NO LONGER ONLINE (sold or removed) · 10.12
03:41`; a reserved one with `⏸️ RESERVED`, which comes off again if the listing is available
again. The rest of the message (price comparison, seller) stays as it was. If a site blocks the
check (403/429), it stops for that night and the report says so; the watchers keep their budget.

The night check takes about 40 minutes: about 60 requests for the 2dehands list and 10 for
AutoScout24, plus a few hundred listing pages (on Railway, 300 for 2dehands and 170 for
AutoScout24 in one night). Both sites are checked at once, each with 40% of the site's current
request rate (at most `NIGHTLY_RATE`); the watchers poll a little slower meanwhile, at an hour when
hardly anything is published. Run it now (it uses the same `.env` / `DATA_DIR` as the bot, and
reads at 5 requests a minute per site so that it can run next to the bot; that makes it slower):

```shell
poetry run python -m price_bot.nightly --no-send   # print the report; --no-edit: don't touch messages
```

## Sold listings and their sellers

To learn what private sellers look like (and what resellers who call themselves private look
like), `price_bot.sold` turns the bot's history into a dataset:

```shell
poetry run python -m price_bot.sold app.log result.json --out sold
```

It takes any mix of: the bot's logs (every "sent 2dehands …" line, with the chat, title, time and
views at sending, and the night check's "no longer online" lines), a Telegram chat export
(Telegram Desktop, JSON: the links in the messages and whether the bot marked them), the bot's
database file, or any text with 2dehands links. For each listing it reads the page as it is now:
online, reserved, or gone (2dehands answers 410 for sold, deleted and expired alike; the page still
names the seller and the category). For each gone or reserved one (`--all`: every one) it reads
the seller's profile and all their reviews:

* **the seller**: account age (exact registration date), what they call themselves (`CONSUMER`),
  whether they are a registered trader under the EU Digital Services Act or show business
  features or external reviews;
* **their listings now**: how many, by category (all of them, from the profile's category
  counts), with the first page by title and price: other cars, parts and accessories, "Auto
  Inkoop" (we buy your car) ads;
* **their reviews**: every one, with what they did in that deal (a buyer reviewed them: they
  **sold** it; a seller reviewed them: they **bought** it), the item's title and category, the
  date and the score. A category is placed by its name ("Ford" → car, "Banden en Velgen" → car
  part); a name that is both a car and a motorbike brand ("BMW") is settled from the item's page
  while it still exists.

A gone listing whose car the seller has put online again (a new listing, the same title) is not
sold: it is shown as "online again as m…" and left out of the totals.

**Only what the bot marked sold**: with `--marked`, it takes just the messages the night check
marked `❌ NO LONGER ONLINE` (in a Telegram export, or the night check's log lines), with the time
of the mark. The night check looks at the listings sent in the 24 hours before, so these went away
within about a day. Nothing else is read: about 3 requests per listing, so 1,500 marked listings
take about 4 hours at 20 a minute.

```shell
poetry run python -m price_bot.sold result.json --marked --rate 20 --out sold
```

**The bot's history.** A bot can't read a chat's history, but the bot keeps everything it sent in
its database: each listing with its seller, when and to which chat, and the night check's marks
with their times (kept 60 days). Set `SEND_DATA=1` on Railway: at its next start the bot sends it
to `ADMIN_CHAT_ID` as `sent-listings-….jsonl.gz` (once for that value; `SEND_DATA=2` sends it
again). That file is the best input:

```shell
poetry run python -m price_bot.sold sent-listings-20261219-1830.jsonl.gz --marked --rate 20 --out sold
```

Where the database is, `python -m price_bot.export` writes the same file (`--send`: to the admin
chat). A Telegram Desktop chat export in "Machine-readable JSON" works too (the links are in the
messages' buttons); an HTML export has no marks.

Output in `--out`: `sold.jsonl` (one listing per line with everything above), `summary.txt` (one
line per listing with the numbers that matter for a private-seller filter, and totals such as "no
other car listing and at most 1 car sold"), and `cache.sqlite3`: every page read, so that a second
run only reads what is new and an interrupted run goes on where it stopped. It reads at
`--rate` requests a minute (15); run it from another address than the bot's, or slower. About
three requests per gone listing: 1,000 listings from a day of the bot take about an hour.

## Tests

```shell
poetry run pytest            # offline unit tests
poetry run pytest -m live    # quick checks against the real sites/APIs
```
