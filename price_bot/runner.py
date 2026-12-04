from __future__ import annotations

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
from price_bot.http import HttpClient, set_host_limit
from price_bot.models import SearchConfig, Subscription, search_key
from price_bot.settings import Settings
from price_bot.sources import SOURCES
from price_bot.store import PENDING, SENT, Store
from price_bot.telegram import Telegram
from price_bot.watcher import Watcher

log = logging.getLogger("price_bot")

HEARTBEAT_S = 600
PRUNE_S = 6 * 3600
FIRST_AUDIT_DELAY_S = 20 * 60
TWODEHANDS_HOST = "www.2dehands.be"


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
        self.enricher = Enricher(self.store, otomoto=settings.enrich_otomoto, seller=settings.enrich_seller)
        if settings.pln_per_eur and self.enricher.otomoto:
            self.enricher.otomoto._fixed_rate = settings.pln_per_eur

        if settings.rate_limit_2dehands > 0:
            # CloudFront blocks an address for minutes above ~100 requests / 5 min.
            set_host_limit(TWODEHANDS_HOST, settings.rate_limit_2dehands, burst=5)

        pairs = self._check_chats(build_subscriptions(settings))
        self.subscriptions = {sub.name: sub for sub, _ in pairs}
        for sub in self.subscriptions.values():
            moved = self.store.retarget_pending(sub.name, sub.chat_id, time.time())
            if moved:
                log.warning("%s: %d pending message(s) moved to chat %s", sub.name, moved, sub.chat_id)

        # Configs that send the same query to the same site share one watcher.
        groups: dict[str, tuple[str, dict, list[Subscription]]] = {}
        for sub, cfg in pairs:
            query = SOURCES[cfg.source].effective_query(cfg.query, cfg.filters)
            key = search_key(cfg.source, query)
            groups.setdefault(key, (cfg.source, query, []))[2].append(sub)

        self.watchers: list[Watcher] = []
        for key, (source_name, query, subs) in groups.items():
            self.store.register_search(key, source_name, query, [{"name": s.name, "chat_id": s.chat_id} for s in subs])
            source = SOURCES[source_name](HttpClient())
            self.watchers.append(
                Watcher(
                    key,
                    source,
                    query,
                    subs,
                    self.store,
                    interval_s=settings.poll_interval(source_name),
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
        names = ", ".join(w.name for w in self.watchers)
        mode = " (DRY RUN: nothing is sent)" if self.settings.dry_run else ""
        log.info("price bot %s started%s: %s", __version__, mode, names)
        self.alerter.notify(
            f"🤖 price bot {__version__} started{mode}\n" + "\n".join(f"• {w.name}" for w in self.watchers)
        )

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
            log.info(
                "♥ %s: %d polls, %d errors, %d new, %d queued (%d found late), %.1f requests/poll, last ok %s",
                w.name,
                s.polls,
                s.errors,
                s.new,
                s.queued,
                s.late,
                pages,
                age,
            )
        counts = self.store.delivery_counts(since=now - 86400)
        for name in self.subscriptions:
            log.info(
                "♥ %s (24h): %d sent, %d pending", name, counts.get((name, SENT), 0), counts.get((name, PENDING), 0)
            )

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
                report = format_report(results)
                log.info("%s", report)
                if not all(r.ok for r in results) or not self.settings.admin_chat_id:
                    self.alerter.notify(report)
                else:
                    self.alerter.notify("\n".join(r.summary() for r in results))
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
