from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


def _bool(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None:
        return default
    return value.lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float) -> float:
    value = _env(name)
    return float(value) if value is not None else default


def _clock(value: Optional[str]) -> Optional[str]:
    """ "03:30" -> "03:30"; "off" or "" -> None."""
    if not value or value.lower() in ("off", "no", "0", "false"):
        return None
    hour, _, minute = value.partition(":")
    if not (hour.isdigit() and minute.isdigit() and int(hour) < 24 and int(minute) < 60):
        raise ValueError(f"NIGHTLY_AT must look like 03:30 (or off), not {value!r}")
    return f"{int(hour):02d}:{int(minute):02d}"


def storage_warning(data_dir: Path, env: Optional[dict[str, str]] = None) -> Optional[str]:
    """On Railway the container's own disk is new on every deploy: the database must be on a volume."""
    env = dict(os.environ) if env is None else env
    if not any(env.get(k) for k in ("RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID", "RAILWAY_ENVIRONMENT")):
        return None
    volume = env.get("RAILWAY_VOLUME_MOUNT_PATH")
    lost = (
        "the database is lost on every deploy: listings published during a deploy are skipped, and the "
        "learned request rates and the night report's 24 hours start over"
    )
    if not volume:
        return f"No Railway volume is attached, so {lost}. Attach a volume to this service (see README)."
    data = data_dir.resolve()
    mount = Path(volume).resolve()
    if data != mount and mount not in data.parents:
        return f"DATA_DIR={data_dir} is not on the Railway volume ({volume}), so {lost}. Set DATA_DIR={volume}."
    return None


@dataclass(frozen=True)
class Settings:
    bot_token: Optional[str]
    configs: str
    admin_chat_id: Optional[str]
    report_chat_id: Optional[str]  # the night report (default: ADMIN_CHAT_ID)
    data_dir: Path
    dry_run: bool
    log_level: str
    poll_interval_2dehands: float
    poll_interval_autoscout24: float
    poll_interval_facebook: float
    rate_limit_2dehands: float
    rate_limit_autoscout24: float
    rate_limit_facebook: float
    fb_cookies: Optional[str]
    fb_doc_id: Optional[str]
    speed: float  # percent of the fastest polling (SPEED=50: half the requests)
    nightly_at: Optional[str]  # "03:30" Brussels time; None: no nightly check
    nightly_sample: int  # listings per site whose page is read for the publication time
    nightly_rate: float  # requests per minute per site for the nightly check
    enrich_otomoto: bool
    enrich_seller: bool
    enrich_phone: bool  # AutoScout24: the seller's number from the listing's page
    views_at_send: float  # percent of the 2dehands listings whose views are read right after sending
    audit_interval_min: float
    catchup_window_min: float
    pln_per_eur: Optional[float]

    @classmethod
    def from_env(cls) -> "Settings":
        try:
            from dotenv import load_dotenv

            load_dotenv()
        except ImportError:  # pragma: no cover
            pass
        pln = _env("PLN_PER_EUR")
        return cls(
            bot_token=_env("BOT_TOKEN"),
            configs=_env("CONFIG_TO_USE", "all") or "all",
            admin_chat_id=_env("ADMIN_CHAT_ID"),
            report_chat_id=_env("REPORT_CHAT_ID"),
            # A Railway volume says where it is mounted: used when DATA_DIR is not set.
            data_dir=Path(_env("DATA_DIR") or _env("RAILWAY_VOLUME_MOUNT_PATH") or "data"),
            dry_run=_bool("DRY_RUN", False),
            log_level=(_env("LOG_LEVEL", "INFO") or "INFO").upper(),
            poll_interval_2dehands=_float("POLL_INTERVAL_2DEHANDS", 1.0),
            poll_interval_autoscout24=_float("POLL_INTERVAL_AUTOSCOUT24", 1.0),
            poll_interval_facebook=_float("POLL_INTERVAL_FACEBOOK", 8.0),
            # 2dehands blocks an address above ~140 requests in 5 minutes; AutoScout24 after ~145 at 1/s,
            # then more strictly for a while (23/min ran 13 hours without a 429). Measured December 2026.
            # Facebook blocks much more aggressively: 10 requests/min is a safe default.
            rate_limit_2dehands=_float("RATE_LIMIT_2DEHANDS", 26.0),
            rate_limit_autoscout24=_float("RATE_LIMIT_AUTOSCOUT24", 24.0),
            rate_limit_facebook=_float("RATE_LIMIT_FACEBOOK", 10.0),
            fb_cookies=_env("FB_COOKIES"),
            fb_doc_id=_env("FB_DOC_ID"),
            speed=min(100.0, max(1.0, _float("SPEED", 100.0))),
            nightly_at=_clock(_env("NIGHTLY_AT", "03:30")),
            nightly_sample=int(_float("NIGHTLY_SAMPLE", 100)),
            nightly_rate=_float("NIGHTLY_RATE", 10.0),
            enrich_otomoto=_bool("ENRICH_OTOMOTO", True),
            enrich_seller=_bool("ENRICH_SELLER", True),
            enrich_phone=_bool("ENRICH_PHONE", True),
            views_at_send=min(100.0, max(0.0, _float("VIEWS_AT_SEND", 30.0))),
            audit_interval_min=_float("AUDIT_INTERVAL_MIN", 60.0),
            catchup_window_min=_float("CATCHUP_WINDOW_MIN", 180.0),
            pln_per_eur=float(pln) if pln else None,
        )

    def poll_interval(self, source: str) -> float:
        """Shortest time between two polls (the request budget usually makes it longer)."""
        base = {
            "2dehands": self.poll_interval_2dehands,
            "autoscout24": self.poll_interval_autoscout24,
            "facebook": self.poll_interval_facebook,
        }.get(source, 8.0)
        return base * 100 / self.speed

    def rate_limit(self, source: str) -> float:
        """Requests per minute to the site, for everything together (polls, lookups, the audit)."""
        base = {
            "2dehands": self.rate_limit_2dehands,
            "autoscout24": self.rate_limit_autoscout24,
            "facebook": self.rate_limit_facebook,
        }.get(source, 0.0)
        return base * self.speed / 100

    def chat_id(self, env_name: str) -> str:
        value = _env(env_name)
        if value:
            return value
        if self.dry_run:
            return f"dry-run:{env_name}"
        raise ValueError(f"environment variable {env_name} (Telegram chat id) is not set")
