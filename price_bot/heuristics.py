"""Best-effort extraction of car facts from free text (title + description).

Used when a listing does not carry a structured attribute (2dehands sellers often
leave fields empty). Results are flagged as guesses in the Telegram message.
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Optional

# --------------------------------------------------------------------------- year

MIN_YEAR = 1980
_YEAR_RE = re.compile(r"\b(19[8-9]\d|20[0-9]\d)\b")


def extract_year_from_ad(text: str) -> Optional[str]:
    max_year = _dt.date.today().year + 1
    for match in _YEAR_RE.findall(text or ""):
        year = int(match)
        if MIN_YEAR <= year <= max_year:
            return str(year)
    return None


# ------------------------------------------------------------------------ mileage

_KM_SUFFIX = r"(?:km|kms|kilometers|kilometres|k m)?"
_MILEAGE_MAIN_RE = re.compile(r"\b(?:\d{1,3}[.,])?\d{1,3}[.,]?\d{3}\s*" + _KM_SUFFIX + r"\b", re.IGNORECASE)
_MILEAGE_SPACED_RE = re.compile(r"\b\d{1,3}\s\d{3}\s*" + _KM_SUFFIX + r"\b", re.IGNORECASE)
_NON_DIGIT_RE = re.compile(r"[^\d]")


def _mileage_using(regex: re.Pattern, text: str) -> Optional[str]:
    for match in regex.findall(text):
        digits = _NON_DIGIT_RE.sub("", match)
        if digits and 10_000 <= int(digits) <= 999_999:
            return str(int(digits))
    return None


def extract_mileage_from_ad(text: str) -> Optional[str]:
    text = text or ""
    return _mileage_using(_MILEAGE_MAIN_RE, text) or _mileage_using(_MILEAGE_SPACED_RE, text)


# ------------------------------------------------------------------------ gearbox

_MANUAL = [
    "handgeschakeld",
    "handgeschakelde",
    "manueel",
    "manual",
    "manuell",
    "manuale",
    "boîte manuelle",
    "schaltgetriebe",
    "mécanique",
]
_AUTOMATIC = [
    "automaat",
    "automat",
    "automatic",
    "automatik",
    "automatico",
    "boîte automatique",
    "automatique",
    "automatische",
    "automatisch",
]
# words that make "automatic" refer to something other than the gearbox
_EXCLUSIONS = [
    "phare",
    "phares",
    "essuie",
    "essuie-glace",
    "lumière",
    "lichten",
    "airconditioning",
    "vergrendelsysteem",
    "laser",
    "lasers",
    "inklapbare",
    "spiegels",
    "anti",
    "feux",
    "light",
    "lights",
    "wiper",
    "airco",
]


def _alternation(words: list[str]) -> str:
    return r"\b(?:" + "|".join(words) + r")\b"


_MANUAL_RE = re.compile(_alternation(_MANUAL))
_AUTOMATIC_RE = re.compile(_alternation(_AUTOMATIC))
_EXCLUDED_AUTOMATIC_RE = re.compile(
    rf"{_alternation(_EXCLUSIONS)}\s+{_alternation(_AUTOMATIC)}"
    rf"|{_alternation(_AUTOMATIC)}\s+{_alternation(_EXCLUSIONS)}"
)


def extract_gearbox_from_ad(text: str) -> str:
    """Return "automatic", "manual" or "N/A"."""
    text = (text or "").lower()
    if _AUTOMATIC_RE.search(text) and not _EXCLUDED_AUTOMATIC_RE.search(text):
        return "automatic"
    if _MANUAL_RE.search(text):
        return "manual"
    return "N/A"


# --------------------------------------------------------------------------- fuel

_PETROL = ["petrol", "gasoline", "gas", "essence", "benzine", "benzin", "benzina", "gti", "tce", "fsi", "tfsi", "tsi"]
_DIESEL = ["diesel", "gtd", "tdi", "dci", "cdti", "hdi", "cddi", "d4d"]
_HYBRID = ["hybrid", "hybride"]

_PETROL_RE = re.compile(_alternation(_PETROL))
_DIESEL_RE = re.compile(_alternation(_DIESEL))
_HYBRID_RE = re.compile(_alternation(_HYBRID))


def extract_fuel_type_from_ad(text: str) -> str:
    """Return "Hybrid", "Diesel", "Benzine" or "N/A"."""
    text = (text or "").lower()
    if _HYBRID_RE.search(text):
        return "Hybrid"
    if _DIESEL_RE.search(text):
        return "Diesel"
    if _PETROL_RE.search(text):
        return "Benzine"
    return "N/A"
