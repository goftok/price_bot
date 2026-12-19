from __future__ import annotations

import json
import logging
import signal
import threading
import time
from dataclasses import replace
from typing import Callable, Optional

from price_bot import __version__
from price_bot.audit import RECHECK_S, format_report, run_audit, watched_searches
from price_bot.config import select
from price_bot.delivery import Alerter, ChatSender
from price_bot.enrich import Enricher
from price_bot.http import HttpClient, RateLimiter, set_host_limit
from price_bot.models import Filters, SearchConfig, Subscription, search_key
from price_bot.export import send_once
from price_bot.nightly import Nightly, next_run, note_start, send_report
from price_bot.settings import Settings, storage_warning
from price_bot.sources import SOURCES
from price_bot.store import PENDING, SENT, Store
from price_bot.telegram import Telegram
from price_bot.watcher import Watcher

log = logging.getLogger("price_bot")

HEARTBEAT_S = 600
PRUNE_S = 6 * 3600
FIRST_AUDIT_DELAY_S = 20 * 60
TWODEHANDS_HOST = "www.2dehands.be"
SITE_HOSTS = {"2dehands": TWODEHANDS_HOST, "autoscout24": "www.autoscout24.com"}
POLL_SHARE = 0.9  # of a site's request budget for polling; the rest: seller lookups, the audit


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(threadName)-14s %(name)s: %(message)s",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def build_subscriptions(settings: Settings, dry_run_ok: bool = False) -> list[tuple[Subscription, SearchConfig]]:
    configs = select(settings.configs)
    out = []
    for cfg in configs:
        if cfg.source not in SOURCES:
            raise ValueError(f"{cfg.name}: unknown source {cfg.source!r}")
        try:
            chat_id = settings.chat_id(cfg.chat_id_env)
        except ValueError:
            if not dry_run_ok:
                raise
            chat_id = f"unset:{cfg.chat_id_env}"
        out.append((Subscription(cfg.name, chat_id, cfg.filters, cfg.distance_label), cfg))
    return out


class Bot:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.stop = threading.Event()
        self.store = Store(settings.data_dir / "price_bot.sqlite3")
        self.telegram = Telegram(settings.bot_token, dry_run=settings.dry_run)
        self.alerter = Alerter(self.telegram, settings.admin_chat_id)
        self.report_chat_id: Optional[str] = None  # checked with Telegram below
        self.enricher = Enricher(
            self.store,
            otomoto=settings.enrich_otomoto,
            seller=settings.enrich_seller,
            phone=settings.enrich_phone,
            views_share=settings.views_at_send / 100,
        )
        if settings.pln_per_eur and self.enricher.otomoto:
            self.enricher.otomoto._fixed_rate = settings.pln_per_eur

        # One limit per site for all requests together; the watchers poll as often as their share of
        # it allows. It is the most the bot uses: when a site blocks, the rate drops and stays below
        # the address's limit (learned, kept across restarts).
        self.limiters: dict[str, RateLimiter] = {}
        for source_name, host in SITE_HOSTS.items():
            if settings.rate_limit(source_name) > 0:
                limiter = set_host_limit(host, settings.rate_limit(source_name), burst=4)
                self._keep_rate(source_name, limiter)
                self.limiters[source_name] = limiter

        pairs = self._check_chats(build_subscriptions(settings))
        self.subscriptions = {sub.name: sub for sub, _ in pairs}
        for sub in self.subscriptions.values():
            moved = self.store.retarget_pending(sub.name, sub.chat_id, time.time())
            if moved:
                log.warning("%s: %d pending message(s) moved to chat %s", sub.name, moved, sub.chat_id)

        # Configs with the same query on the same site share one watcher (one request for all of them).
        # A server-side price filter then covers all their price ranges; each config filters its own.
        groups: dict[tuple[str, str], tuple[str, dict, list[Subscription], list[Filters]]] = {}
        for sub, cfg in pairs:
            group_key = (cfg.source, json.dumps(cfg.query, sort_keys=True))
            group = groups.setdefault(group_key, (cfg.source, cfg.query, [], []))
            group[2].append(sub)
            group[3].append(cfg.filters)

        self.watchers: list[Watcher] = []
        per_site = {name: sum(1 for g in groups.values() if g[0] == name) for name in SITE_HOSTS}
        for source_name, base_query, subs, filters in groups.values():
            query = SOURCES[source_name].effective_query(base_query, Filters.price_range(filters))
            key = search_key(source_name, query)
            self.store.register_search(key, source_name, query, [{"name": s.name, "chat_id": s.chat_id} for s in subs])
            names = {s.name for s in subs}
            replaced = [
                k
                for k, src, _, old_subs in self.store.searches()
                if src == source_name and k != key and names & {s.get("name") for s in old_subs}
            ]
            if replaced:
                taken = self.store.take_over(key, replaced)
                log.info("%s takes over from %s (%d listings already seen)", key, ", ".join(replaced), taken)
            source = SOURCES[source_name](HttpClient())
            self.watchers.append(
                Watcher(
                    key,
                    source,
                    query,
                    subs,
                    self.store,
                    interval_s=settings.poll_interval(source_name),
                    requests_per_min=self._budget(source_name, per_site[source_name]),
                    catchup_window_s=settings.catchup_window_min * 60,
                    alerter=self.alerter,
                )
            )

        chats = sorted({sub.chat_id for sub in self.subscriptions.values()} | self.store.pending_chats())
        self.senders = [
            ChatSender(chat, self.store, self.telegram, self.enricher, self.subscriptions, self.alerter)
            for chat in chats
        ]
        self._threads: dict[str, tuple[threading.Thread, Callable[[threading.Event], None]]] = {}
        self.started_at = time.time()
        self.nightly = Nightly(
            self.store,
            self.subscriptions,
            self.telegram,
            sample=settings.nightly_sample,
            rate_per_min=settings.nightly_rate,
            watchers=self.watchers,
            senders=self.senders,
            limiters=self.limiters,
            wait=self.stop.wait,
            started_at=self.started_at,
        )

    def _keep_rate(self, source_name: str, limiter: RateLimiter) -> None:
        """Start at the rate learned before the restart, and save it when it changes."""
        key = f"rate:{source_name}"
        saved = self.store.kv_get(key)
        if saved:
            limiter.restore(json.loads(saved))
            if limiter.per_minute < limiter.max_rate * 60:
                log.info("%s: %.1f requests/min, as learned before the restart (most %.0f)",
                         source_name, limiter.per_minute, limiter.max_rate * 60)
        limiter.on_change = lambda lim: self.store.kv_set(key, json.dumps(lim.state()))

    def _budget(self, source_name: str, watchers: int) -> Callable[[], float]:
        """A watcher's share of its site's current request rate."""
        limiter = self.limiters.get(source_name)
        if limiter is None:
            return lambda: 0.0
        return lambda: limiter.per_minute * POLL_SHARE / watchers

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self.store.retry_now()
        self.enricher.warm_up()
        for i, watcher in enumerate(self.watchers):
            self._spawn(f"watch-{watcher.source.name}-{i}", watcher.run)
        for i, sender in enumerate(self.senders):
            self._spawn(f"send-{i}", sender.run)
        if self.settings.audit_interval_min > 0:
            self._spawn("audit", self._audit_loop)
        note_start(self.store, self.started_at)
        if self.settings.nightly_at:
            self._spawn("nightly", self._nightly_loop)
        names = ", ".join(w.name for w in self.watchers)
        mode = " (DRY RUN: nothing is sent)" if self.settings.dry_run else ""
        log.info("price bot %s started%s: %s; database %s", __version__, mode, names, self.settings.data_dir)
        self.alerter.notify(
            f"🤖 price bot {__version__} started{mode}\n" + "\n".join(f"• {w.name}" for w in self.watchers)
        )
        warning = storage_warning(self.settings.data_dir)
        if warning:
            log.warning("%s", warning)
            self.alerter.notify(f"⚠️ {warning}")
        if self.settings.nightly_at and not (self.report_chat_id or self.alerter.admin_chat_id):
            log.warning("No REPORT_CHAT_ID or ADMIN_CHAT_ID: the night report only goes to this log")
        self._send_data()

    def _send_data(self) -> Optional[threading.Thread]:
        """SEND_DATA: the history of sent listings as a file to the admin chat, once per value, in the
        background (``price_bot.export``)."""
        if not self.settings.send_data:
            return None
        chat_id = self.alerter.admin_chat_id or self.report_chat_id
        thread = threading.Thread(
            target=send_once, name="send-data", daemon=True,
            args=(self.store, self.telegram, chat_id, self.settings.send_data, self.settings.data_dir),
        )
        thread.start()
        return thread

    def _check_chats(
        self, pairs: list[tuple[Subscription, SearchConfig]]
    ) -> list[tuple[Subscription, SearchConfig]]:
        """Ask Telegram about every chat id before sending anything to it."""
        problems: list[str] = []
        resolved: dict[str, str] = {}

        def check(label: str, chat_id: str) -> str:
            if chat_id not in resolved:
                working, problem = self.telegram.resolve_chat(chat_id)
                resolved[chat_id] = working
                if problem and working != chat_id:
                    problems.append(f"{label}={chat_id}: {problem}; using {working}. Set {label}={working}.")
                elif problem:
                    problems.append(f"{label}={chat_id}: {problem}")
            return resolved[chat_id]

        if self.settings.admin_chat_id:
            self.alerter.admin_chat_id = check("ADMIN_CHAT_ID", self.settings.admin_chat_id)
        if self.settings.report_chat_id:
            self.report_chat_id = check("REPORT_CHAT_ID", self.settings.report_chat_id)
        out = []
        for sub, cfg in pairs:
            out.append((replace(sub, chat_id=check(cfg.chat_id_env, sub.chat_id)), cfg))
        for problem in problems:
            log.error("Telegram chat: %s", problem)
        if problems:
            self.alerter.notify("⚠️ Telegram chats:\n" + "\n".join(problems))
        return out

    def _spawn(self, name: str, target: Callable[[threading.Event], None]) -> None:
        thread = threading.Thread(target=target, args=(self.stop,), name=name, daemon=True)
        thread.start()
        self._threads[name] = (thread, target)

    def run_forever(self) -> None:
        self.start()
        last_heartbeat = last_prune = time.monotonic()
        while not self.stop.wait(5):
            for name, (thread, target) in list(self._threads.items()):
                if not thread.is_alive():  # should not happen: every loop catches its errors
                    log.error("thread %s died; restarting it", name)
                    self._spawn(name, target)
            if time.monotonic() - last_heartbeat >= HEARTBEAT_S:
                last_heartbeat = time.monotonic()
                self.heartbeat()
            if time.monotonic() - last_prune >= PRUNE_S:
                last_prune = time.monotonic()
                self.store.prune(time.time())
        self.shutdown()

    def shutdown(self) -> None:
        log.info("shutting down")
        for thread, _ in self._threads.values():
            thread.join(timeout=10)
        self.enricher.close()
        self.store.close()

    def request_stop(self, *_args) -> None:
        self.stop.set()

    # ------------------------------------------------------------------ reporting

    def heartbeat(self) -> None:
        now = time.time()
        for w in self.watchers:
            s = w.stats
            pages = sum(s.pages) / len(s.pages) if s.pages else 0
            age = f"{now - s.last_ok_at:.0f}s ago" if s.last_ok_at else "never"
            limiter = self.limiters.get(w.source.name)
            rate = f", site {limiter.per_minute:.1f}/{limiter.max_rate * 60:.0f} requests/min" if limiter else ""
            if limiter and limiter.refusals:
                rate += f" ({limiter.refusals} refused, {limiter.blocks}× slowed down since start)"
            log.info(
                "♥ %s: %d polls, %d errors, %d new, %d queued (%d found late), %.1f requests/poll%s, last ok %s",
                w.name,
                s.polls,
                s.errors,
                s.new,
                s.queued,
                s.late,
                pages,
                rate,
                age,
            )
        counts = self.store.delivery_counts(since=now - 86400)
        for name in self.subscriptions:
            log.info(
                "♥ %s (24h): %d sent, %d pending", name, counts.get((name, SENT), 0), counts.get((name, PENDING), 0)
            )

    def _nightly_loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            assert self.settings.nightly_at
            if stop.wait(max(0.0, next_run(self.settings.nightly_at) - time.time())):
                return
            try:
                report = self.nightly.run()
                send_report(self.telegram, self.report_chat_id or self.alerter.admin_chat_id, report)
            except Exception:
                log.exception("nightly check failed")
            stop.wait(60)  # not twice in the same minute

    def _audit_loop(self, stop: threading.Event) -> None:
        if stop.wait(FIRST_AUDIT_DELAY_S):
            return
        while not stop.is_set():
            try:
                results = run_audit(
                    self.store, watched_searches(self.store, self.subscriptions), recheck_s=RECHECK_S, wait=stop.wait
                )
                if stop.is_set():
                    return  # cut short: not a report
                # Only to the log: the chat gets the statistics once a day, in the night report.
                report = format_report(results)
                log.log(logging.INFO if all(r.ok for r in results) else logging.WARNING, "%s", report)
            except Exception:
                log.exception("audit failed")
            stop.wait(self.settings.audit_interval_min * 60)


def main(settings: Optional[Settings] = None) -> None:
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level)
    bot = Bot(settings)
    signal.signal(signal.SIGTERM, bot.request_stop)
    signal.signal(signal.SIGINT, bot.request_stop)
    bot.run_forever()
