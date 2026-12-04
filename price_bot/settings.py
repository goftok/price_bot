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


@dataclass(frozen=True)
class Settings:
    bot_token: Optional[str]
    configs: str
    admin_chat_id: Optional[str]
    data_dir: Path
    dry_run: bool
    log_level: str
    poll_interval_2dehands: float
    poll_interval_autoscout24: float
    rate_limit_2dehands: float
    enrich_otomoto: bool
    enrich_seller: bool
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
            data_dir=Path(_env("DATA_DIR", "data") or "data"),
            dry_run=_bool("DRY_RUN", False),
            log_level=(_env("LOG_LEVEL", "INFO") or "INFO").upper(),
            poll_interval_2dehands=_float("POLL_INTERVAL_2DEHANDS", 12.0),
            poll_interval_autoscout24=_float("POLL_INTERVAL_AUTOSCOUT24", 8.0),
            rate_limit_2dehands=_float("RATE_LIMIT_2DEHANDS", 18.0),
            enrich_otomoto=_bool("ENRICH_OTOMOTO", True),
            enrich_seller=_bool("ENRICH_SELLER", True),
            audit_interval_min=_float("AUDIT_INTERVAL_MIN", 60.0),
            catchup_window_min=_float("CATCHUP_WINDOW_MIN", 180.0),
            pln_per_eur=float(pln) if pln else None,
        )

    def poll_interval(self, source: str) -> float:
        return {"2dehands": self.poll_interval_2dehands, "autoscout24": self.poll_interval_autoscout24}.get(source, 8.0)

    def chat_id(self, env_name: str) -> str:
        value = _env(env_name)
        if value:
            return value
        if self.dry_run:
            return f"dry-run:{env_name}"
        raise ValueError(f"environment variable {env_name} (Telegram chat id) is not set")
