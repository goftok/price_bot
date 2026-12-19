# Changelog

All notable changes to the Price Bot project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.0.1](https://github.com/goftok/price_bot/releases/tag/0.0.1) - 03-04.2024

### Added

- Initial release of the Price Bot project.
- Functionality to track changes in prices on Marktplaats.nl and 2dehands.be.
- Feature to send notifications to specified Telegram channels when new ads are detected.
- Basic config implementation for setting up tracking parameters and preferences.

### Known Issues

- 429 errors appear frequently when scraping websites
- For some ads, the price is not detected correctly (e.g. 4.5 instead of 4500)

## [0.0.2](https://github.com/goftok/price_bot/releases/tag/0.0.2) - 27-08.2024

### Added
- Implemented parsing of 2dehands ads into Otomoto search.
- Integrated price comparison between the ad and Otomoto listings.
- Introduced regex-based extraction for the vehicle's year from the title and description.
- Added more unit tests

### Known Issues
- Parameters for determining the suggested price from Otomoto need fine-tuning to improve accuracy.
- Regex logic for extracting the car’s year requires further refinement for cases where the year is not directly available from 2dehands parameters.
## [6.6.0] - 19-12.2026

### Added
- `SEND_DATA`: set it to any value and, at its next start, the bot sends its history of sent
  listings to `ADMIN_CHAT_ID` as a gzipped file (once for that value; another value sends it
  again). Each line: the listing with its seller (id and name), chat, send time, the night check's
  mark (no longer online, reserved) and when, views at sending. A bot can't read a chat's
  history; the bot's database has all of it. `python -m price_bot.export` writes the same file.
- `python -m price_bot.sold` reads that file (and the bot's database): with `--marked`, the
  listings the bot marked sold, with the seller already known.

## [6.5.1] - 19-12.2026

### Added
- `python -m price_bot.sold … --marked`: only the listings the bot marked "❌ NO LONGER ONLINE" in
  the chat (from a Telegram export, or the night check's log lines). The night check looks at the
  listings sent in the 24 hours before, so these went away within about a day. Each one keeps the
  time of the mark (from its line, Brussels time, or else the message's last edit) and the hours
  from sending to the mark. Nothing else is read: about 3 requests per listing.

## [6.5.0] - 19-12.2026

### Added
- `python -m price_bot.sold`: sold 2dehands listings and their sellers, as a dataset for a
  private-seller filter. Reads the bot's logs, Telegram chat exports, the bot's database or any
  text with 2dehands links; looks at each listing now (online, reserved, gone) and, for the gone
  and reserved ones, at the seller's profile (account age, DSA trader, their listings by category:
  other cars, parts) and all their reviews (what they sold and bought, by category). A car the
  seller put online again under a new listing is not counted as sold. Writes `sold.jsonl` and a
  one-line-per-listing `summary.txt`; resumes from its cache.
- The night check logs each listing that went away or was reserved, with its seller and the
  views when it was sent: "nightly 2dehands m…: no longer online (sold or removed) 10 h after
  publication; … seller Jan 61624017".

## [6.4.2] - 15-12.2026

### Added
- The log says where each listing was found in the site's result list: "sent 2dehands m2476196880 →
  cars_2dehands_4 (…) in 0.1s; found at position 41, page 2" (pages as the site shows them: 30
  listings on 2dehands, 20 on AutoScout24), also in the views-at-send line. A listing found deep
  down (by the sweep, or AutoScout24's whole-list read) shows a high page. The position is kept
  with the stored listing.

## [6.4.1] - 14-12.2026

### Changed
- The hourly self-check no longer posts to `ADMIN_CHAT_ID` ("🔎 Audit" every hour): it goes to the
  log only (a warning when something was not delivered). The chat gets the statistics once a day,
  in the night report, which has the same completeness check with links to anything lost. Alerts
  (a site failing for minutes, Telegram rejecting messages, the start message) stay.

## [6.4.0] - 12-12.2026

### Changed
- 2dehands polls cost fewer requests, so the busy part of the list is read more often. Live, 19 of
  20 new listings came in the main run and 1 in the small run on top, yet every poll read both. A
  run that brings under 20% of the new listings lately is read every 3rd poll (every run on the
  deep polls and until 10 new listings were counted); what it gets meanwhile is found on its next
  read, at most two polls later, and not counted as late. Simulated days: 2.77 requests per poll
  instead of 3.75, nothing lost. Live 2.3 → about 1.6: the main run every ~4 s instead of ~6 s.

## [6.3.0] - 12-12.2026

### Added
- AutoScout24: the seller's phone number in the message (📞 +32483355341), added by the edit
  after the message is out. It is in the listing page's data ("show number" only reveals it);
  AutoScout24's own dial string keeps the trunk 0 for some numbers (+320472976230), which is
  removed. The same page gives the creation time of every AutoScout24 listing, so the night report
  no longer reads extra AutoScout24 pages for its speed figures. `ENRICH_PHONE=0` turns it off.
- 2dehands views and saves ("bekeken", "bewaard") in the night report and a log line per listing
  page looked at. They are only on the listing's page, which the night check reads anyway.
- 2dehands views when the bot sent the listing, as a speed comparison with everyone else (a live
  listing had 17 views 103 s after publication): the page is read right after sending for
  `VIEWS_AT_SEND` percent of the listings (default 30), with a log line each and the spread
  (0 / 1 / 2-4 / 5+ views) in the night report. It also gives their exact publication time.
- `REPORT_CHAT_ID`: where the night report goes (default `ADMIN_CHAT_ID`), checked at start like
  the other chat ids.
- The night report lists the slowest listings (over 60 s, with links) and counts listings
  published while the bot was restarting apart from the speed figures.

### Fixed
- From the overnight Railway log: just after 2dehands' daily reset the list is short and every
  poll reads all of it, yet the sweep "found" a run 13 times in 20 minutes, each with a warning
  and a dump of the last polls. Only a run the poll did not read is a warning now.
- AutoScout24 listings that go online further down the list (approved later than they were
  created, about one in six) were a warning each; they are expected and logged as info.
  2dehands' daily reset ("the same answer for 3 polls") is info too.

## [6.2.0] - 10-12.2026

### Added
- Night check (`NIGHTLY_AT`, 03:30 Brussels time; `off` disables it). Sent listings of the last
  24 hours that are no longer online get "❌ NO LONGER ONLINE (sold or removed)" on top of their
  message, reserved ones (2dehands) "⏸️ RESERVED"; the line comes off again if a listing is
  available again. Neither site tells sold from removed: 2dehands answers HTTP 410 "Dit zoekertje
  is helaas verlopen" for both, AutoScout24 404 or status "Inactive".
- Night report to `ADMIN_CHAT_ID`, per site: listings sent; publication (2dehands) or creation
  (AutoScout24) → in the chat as median, mean, 90th percentile and the share within 10/15/30/60 s;
  found → in the chat; how many were found further down the list; completeness: every matching
  listing online since yesterday against what was sent, in %, with a link to each one that was
  lost and why; how many sent listings are gone or reserved. For the bot: restarts, polls and
  requests per watcher, errors by kind, Telegram sent/failed/waiting.
- `python -m price_bot.nightly` runs the check and the report now (`--no-edit`, `--no-send`).
- `NIGHTLY_SAMPLE` (100): listing pages per site read for the publication times, which only the
  listing's own page has. `NIGHTLY_RATE` (10/min): pace of the night check, within the site's
  request budget.

### Fixed
- AutoScout24 answered HTTP 429 every 1-2 minutes on Railway, each time for 30-65 s (about half
  the time blind; 37 failed polls in 20 minutes). It limits how often the same URL is asked for
  (the 429s always hit the top-of-list request, never the whole-list reads), and on Railway more
  strictly than where the budget was measured; after each block the bot came back at full rate.
  The rate limit now adapts: a block (429, or 403 on 2dehands) slows that site down by 20%, it
  rises again slowly without blocks, stays below the rate that was blocked for 2 hours, and is
  kept across restarts. A lone refusal is only counted: a block is one that persists or (429)
  comes again within 15 minutes, since some addresses get an isolated 403 from 2dehands now and
  then at any rate. `RATE_LIMIT_*` is the most it uses. The whole AutoScout24 list is read
  less often when the rate drops, so the top is still polled often. `Retry-After` is honoured.

- A lookup that takes longer than 20 s (at busy hours the 2dehands seller lookup waits for spare
  requests; on Railway 262 of ~1400 a day) was dropped although the message was already out. It is
  now added with a second edit when it arrives (within 5 minutes).

### Changed
- The Otomoto/seller details added to a message are stored, so a later edit keeps them.
- The night check runs both sites at once, each with 40% of the site's request rate: with only
  the requests the watchers left over it took 5 h 20 min on Railway (report at 08:49 instead of
  ~04:10). The AutoScout24 listings that went online hours after they were created are no longer
  averaged into a speed figure.
- The heartbeat shows each site's current request rate and blocks since start.
- On Railway the database goes on the attached volume when `DATA_DIR` is not set
  (`RAILWAY_VOLUME_MOUNT_PATH`), and the bot warns in `ADMIN_CHAT_ID` at start when there is no
  volume or `DATA_DIR` is not on it (the database is then lost on every deploy).

## [6.1.0] - 09-12.2026

Faster: a new listing reaches the chat seconds after it is found, and the sites' request limits
are used as far as they safely allow.

### Changed
- Messages go out the moment a listing is found; the Otomoto price comparison and the seller info
  are looked up afterwards and added by editing the message (they delayed it by 2-14 s).
- Polling as often as each site's request budget allows instead of fixed intervals. Measured:
  2dehands blocks an address above ~140 requests in 5 minutes. Budgets: `RATE_LIMIT_2DEHANDS`
  26/min, `RATE_LIMIT_AUTOSCOUT24` 24/min, 90% for polling, the rest for seller lookups and the
  audit. `SPEED=50` halves all requests.
- The two AutoScout24 configs share one query (EUR 0-30k): one request per poll instead of two;
  the whole list (3 requests of 400) every 20 s. The merged search takes over what the old
  searches saw: no new baseline, nothing skipped.
- What a poll finds is queued before the slower reads (2dehands sweep, AutoScout24 full list);
  2dehands runs are read in parallel; senders wake up as soon as a listing is queued.

### Fixed
- 2dehands: older listings that went online late (moderation) sitting among a run's newest
  stopped the bot from reading the newer listings above them; the sweep found them minutes later
  (seen on Railway: 8 listings 2-4 min late). The bot now walks up to the run's promoted block.
- 2dehands: pages one or two listings short (2dehands counts listings it does not show, often on
  the same spot all day) were asked again twice and failed the poll (43 times in 18 hours on
  Railway). They are used as they are now, and the result count decides whether more pages exist.
- HTTP 429 is no longer retried at once.

## [6.0.0] - 04-12.2026

Complete rewrite as the `price_bot` package.

### Fixed
- 2dehands: most new listings were never seen. Sorted by date, the result list is several
  newest-first lists one after the other (a small one on top, the main one starting around page
  8 late in the day), each getting new listings at its own start; the bot only read the top. It
  now finds where each list starts and follows it (about one request per list per poll), and a
  background sweep cycles through the whole list to find new lists and anything missed.
- 2dehands: HTTP 403 "Request blocked" after a few minutes (CloudFront allows roughly 100
  requests per 5 minutes per address). All requests now go through a shared rate limiter, and
  after a block the bot starts over with a new session (cookies and connections).
- 2dehands: the API returns at most 30 listings per page, but the bot asked for 100 and stopped
  after the first page (28 of those 30 are paid "DAGTOPPER" ads), so it only saw ~2 new listings
  per poll. The offsets 0/100/200 also skipped listings 30–99, 130–199, ...
- 2dehands: listings with an id lower than the highest id seen so far (they do arrive out of
  order) were silently dropped.
- AutoScout24: no baseline, so every restart re-sent the newest page; duplicates whenever any
  field of a listing changed; the 20 newest ads of all prices were fetched and filtered locally.
- AutoScout24: listings that enter the result list further down were never seen. It sorts by
  creation date, so a listing that goes online after review (about 40% of the new listings on a
  weekday morning) or whose price is lowered into the range appears among older ones. The bot now
  records the whole list at start and reads the whole list about once a minute.
- Telegram: messages with `<`, `>` or `&` in the title/description, photos Telegram could not
  fetch, and rate limits (429) made the message fail and the listing was lost.
- Otomoto: model filter returned nothing for models otomoto now splits by body style (A3, A4,
  A6, ...); cars from 2026 raised "Year must be between 1900 and 2025"; unknown fuel types were
  searched as petrol; fixed PLN/EUR rate (now the daily NBP rate).
- 2dehands seller info (account age, reviews) no longer worked after a page redesign.
- A listing whose text was cut in the middle of an emoji could not be stored; since it stayed
  new, every following poll failed on it and nothing else was sent. Such text is now cleaned, and
  a listing that still can't be processed is skipped, reported to `ADMIN_CHAT_ID` and listed by
  the audit, instead of holding up the others.
- 2dehands: an old promoted listing among the newest listings of a list, or a listing already
  seen elsewhere (promoted first, or online late) that joins a list at its top, stopped the bot
  from reading the listings above it; they were only found minutes later by the background sweep
  (both seen live).
- 2dehands now and then (several times an hour in the busy morning) answers with lists missing:
  the listings stop early or are empty while the result count is as before, or it says "0
  results". The bot asks again, and if the answer persists the poll fails and the next one reads
  again; only an answer that persists for about a minute (the daily reset) is believed. Before,
  the bot lost track of the main list and had to survey it again (16 requests).

- Telegram: a chat id without the "-100" that groups and channels need (Telegram Web shows ids
  without it) made every message fail with "chat not found". The bot now checks each chat id at
  start, uses the "-100" form if that is the one Telegram knows, and reports it to `ADMIN_CHAT_ID`.
  Messages queued for a chat id that was then corrected are moved to the corrected chat.

### Added
- Persistent state (SQLite): seen listings, delivery outbox with retries, catch-up after restarts.
- Hourly self-audit that crawls each search completely and reports undelivered listings to
  `ADMIN_CHAT_ID`; `python -m price_bot.audit` to run it on demand, `--history 12` to print the
  bot's own reports of the night (no requests to the sites).
- Alerts to `ADMIN_CHAT_ID` when a site keeps failing or Telegram keeps rejecting messages.
- `CONFIG_TO_USE=all` (or a comma-separated list) runs several configs in one process; configs
  with the same search share one poller.
- `DRY_RUN=1`, live API checks (`pytest -m live`).

### Removed
- cloudscraper, rich, geopy, art, brotli, deep-translator, sqlalchemy dependencies.
