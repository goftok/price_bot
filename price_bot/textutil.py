from __future__ import annotations

import html
import math
import re
import unicodedata
from typing import Optional

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TAG_RE = re.compile(r"<[^>]+>")
_SURROGATES_RE = re.compile("[\ud800-\udfff]")


def strip_surrogates(value: str) -> str:
    """Drop halves of emoji left by text cut in the middle of one (lone surrogates, e.g. "\\ud83d" in
    JSON): they can't be encoded as UTF-8."""
    return _SURROGATES_RE.sub("", value) if _SURROGATES_RE.search(value) else value


def strip_accents(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def slugify(value: Optional[str]) -> str:
    """Lowercase ASCII slug: "Citroën C3 Aircross" -> "citroen-c3-aircross"."""
    if not value:
        return ""
    value = strip_accents(str(value)).lower().replace("&", " and ")
    return _NON_ALNUM_RE.sub("-", value).strip("-")


def escape(value: object) -> str:
    """Escape text for Telegram's HTML parse mode."""
    return html.escape(str(value), quote=False)


def strip_tags(value: str) -> str:
    return html.unescape(_TAG_RE.sub("", value))


def tg_len(value: str) -> int:
    """Length as Telegram counts it (UTF-16 code units)."""
    return len(value.encode("utf-16-le")) // 2


def truncate(value: str, max_units: int, ellipsis: str = "…") -> str:
    if tg_len(value) <= max_units:
        return value
    if max_units <= tg_len(ellipsis):
        return ""
    budget = max_units - tg_len(ellipsis)
    out = []
    used = 0
    for ch in value:
        units = tg_len(ch)
        if used + units > budget:
            break
        out.append(ch)
        used += units
    return "".join(out).rstrip() + ellipsis


def to_int(value: object) -> Optional[int]:
    """Parse "210,000 km", "2011", 1850.0, "1.234" -> int; None when impossible."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    digits = re.sub(r"[^\d]", "", str(value))
    return int(digits) if digits else None


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(h))
