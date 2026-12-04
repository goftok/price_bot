"""Price comparison with otomoto.pl (Poland).

For a listing we search comparable cars on otomoto (same make/model, year ±1, mileage
±30 000 km, same fuel; widened ×2 when fewer than 5 results), take the cheapest few and ask
otomoto's own price evaluation ("lower" – "higher" market range) for each. The averages,
converted to EUR, are shown in the message.

Otomoto moved to per-body-style model ids (e.g. Audi "A4" is now ``a4-avant``,
``a4-limousine``, ...). Model names are therefore resolved against otomoto's model list,
which is read from the search page and cached for a week.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Optional

from price_bot.http import HttpClient
from price_bot.models import Listing
from price_bot.textutil import slugify

log = logging.getLogger(__name__)

GRAPHQL_URL = "https://www.otomoto.pl/graphql"
TAXONOMY_URL = "https://www.otomoto.pl/osobowe"
FX_URL = "https://api.nbp.pl/api/exchangerates/rates/a/eur/?format=json"
LISTING_QUERY_HASH = "882d8ec6a66393b2fa72842a707b38c3f4efbbd63d10edb2f4d40b773c344adf"
EVALUATION_QUERY_HASH = "6b202a11241f7897ee73557e3b5c5fde3c2b0340787539af5c1477b73df4a767"

DEFAULT_PLN_PER_EUR = 4.3
YEAR_RANGE = 1
MILEAGE_RANGE = 30_000
MIN_RESULTS = 5
CHEAPEST_TO_EVALUATE = 5
CACHE_TTL = 12 * 3600
TAXONOMY_TTL = 7 * 86400

MAKE_ALIASES = {
    "vw": "volkswagen",
    "mercedes": "mercedes-benz",
    "ds": "ds-automobiles",
    "lynk-co": "lynk-and-co",
    "alfa": "alfa-romeo",
    "landrover": "land-rover",
    "rolls": "rolls-royce",
}
_SERIES_RE = re.compile(r"^(\d)-(?:reeks|series|serie|er)$")  # BMW "3 Reeks" / "3 Series"
_CLASS_RE = re.compile(r"^([a-z]{1,3})-(?:klasse|class|klasa)$")  # Mercedes "A-Klasse" / "B-Class"


@dataclass
class Estimate:
    url: Optional[str]
    low_eur: int
    high_eur: int
    samples: int


def otomoto_fuel(fuel: Optional[str]) -> Optional[str]:
    f = slugify(fuel)
    if not f:
        return None
    if "plug" in f:
        return "plugin-hybrid"
    if "hybri" in f or f in ("electric-gasoline", "electric-diesel"):
        return "hybrid"
    if "elektr" in f or "electric" in f:
        return "electric"
    if "lpg" in f:
        return "petrol-lpg"
    if "cng" in f:
        return "petrol-cng"
    if "diesel" in f:
        return "diesel"
    if any(w in f for w in ("benzin", "gasoline", "petrol", "essence")):
        return "petrol"
    return None


def model_candidates(*names: Optional[str]) -> list[str]:
    """Slug candidates for a model name, most specific first."""
    out: list[str] = []
    for name in names:
        slug = slugify(name)
        if not slug:
            continue
        slug = _SERIES_RE.sub(r"seria-\1", slug)
        slug = _CLASS_RE.sub(r"klasa-\1", slug)
        parts = slug.split("-")
        for i in range(len(parts), 0, -1):
            candidate = "-".join(parts[:i])
            if candidate not in out:
                out.append(candidate)
    return out


def parse_taxonomy(html: str) -> dict[str, dict[str, str]]:
    """{make: {model_id: label}} from the otomoto search page."""
    text = html.replace('\\"', '"')
    header = re.compile(
        r'"filterId":"filter_enum_model","conditions":\[\{"__typename":"AdvertSearchFilterStateCondition",'
        r'"filterId":"filter_enum_make","value":"([^"]+)"'
    )
    value_re = re.compile(r'"id":"([^"]+)","name":"([^"]+)"')
    matches = list(header.finditer(text))
    taxonomy: dict[str, dict[str, str]] = {}
    for match in matches:
        end = text.find('"OpenForInputFilterState"', match.end())
        block = text[match.end() : end if end != -1 else match.end() + 20_000]
        models = {mid: label for mid, label in value_re.findall(block)}
        if models:
            taxonomy[match.group(1)] = models
    return taxonomy


def resolve_models(models: dict[str, str], candidates: list[str]) -> list[str]:
    by_label = {slugify(label): mid for mid, label in models.items()}
    for i, candidate in enumerate(candidates):
        if candidate in models:
            return [candidate]
        if candidate in by_label:
            return [by_label[candidate]]
        if i == 0:  # only the full name may expand to body-style variants ("a4" -> "a4-avant", ...)
            variants = sorted(m for m in models if m.startswith(candidate + "-"))
            if variants:
                return variants
    return []


class Otomoto:
    def __init__(self, http: HttpClient, store=None, pln_per_eur: Optional[float] = None):
        self.http = http
        self.store = store
        self._fixed_rate = pln_per_eur
        self._taxonomy: Optional[dict[str, dict[str, str]]] = None
        self._taxonomy_at = 0.0
        self._rate: Optional[float] = None
        self._rate_at = 0.0
        self._cache: dict[tuple, tuple[float, Optional[Estimate]]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ reference data

    def taxonomy(self) -> dict[str, dict[str, str]]:
        with self._lock:
            if self._taxonomy is not None and time.time() - self._taxonomy_at < TAXONOMY_TTL:
                return self._taxonomy
            cached = self.store.kv_get("otomoto_taxonomy", max_age=TAXONOMY_TTL) if self.store else None
            if cached:
                self._taxonomy, self._taxonomy_at = json.loads(cached), time.time()
                return self._taxonomy
            try:
                taxonomy = parse_taxonomy(self.http.get(TAXONOMY_URL).text)
                if len(taxonomy) < 20:
                    raise ValueError(f"only {len(taxonomy)} makes found")
                if self.store:
                    self.store.kv_set("otomoto_taxonomy", json.dumps(taxonomy))
                log.info("otomoto model list loaded (%d makes)", len(taxonomy))
            except Exception as exc:
                log.warning("could not load otomoto model list: %s", exc)
                stale = self.store.kv_get("otomoto_taxonomy") if self.store else None
                taxonomy = json.loads(stale) if stale else {}
            self._taxonomy, self._taxonomy_at = taxonomy, time.time()
            return taxonomy

    def pln_per_eur(self) -> float:
        if self._fixed_rate:
            return self._fixed_rate
        with self._lock:
            if self._rate and time.time() - self._rate_at < 86400:
                return self._rate
            try:
                rate = float(self.http.get_json(FX_URL)["rates"][0]["mid"])
                if not 3 < rate < 6:
                    raise ValueError(f"implausible rate {rate}")
            except Exception as exc:
                log.warning("could not fetch PLN/EUR rate (%s); using %.2f", exc, self._rate or DEFAULT_PLN_PER_EUR)
                rate = self._rate or DEFAULT_PLN_PER_EUR
            self._rate, self._rate_at = rate, time.time()
            return rate

    def resolve(self, listing: Listing) -> Optional[tuple[str, list[str]]]:
        make = slugify(listing.make_slug or listing.make)
        make = MAKE_ALIASES.get(make, make)
        if not make:
            return None
        taxonomy = self.taxonomy()
        candidates = model_candidates(listing.model_group, listing.model)
        if not taxonomy:  # degraded mode: trust the slug
            return (make, candidates[:1]) if candidates else None
        if make not in taxonomy:
            return None  # e.g. 2dehands "bestelwagens-en-lichte-vracht" (vans) is not a make
        models = resolve_models(taxonomy[make], candidates)
        return (make, models) if models else None

    # ----------------------------------------------------------------- estimate

    def estimate(self, listing: Listing) -> Optional[Estimate]:
        resolved = self.resolve(listing)
        if not resolved:
            return None
        make, models = resolved
        this_year = dt.date.today().year
        year = listing.year if listing.year and 1950 <= listing.year <= this_year + 1 else None
        mileage = (
            listing.mileage_km if listing.mileage_km is not None and 0 <= listing.mileage_km <= 1_000_000 else None
        )
        fuel = otomoto_fuel(listing.fuel)

        key = (make, tuple(models), year, mileage // 10_000 if mileage is not None else None, fuel)
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < CACHE_TTL:
                return hit[1]

        result = self._estimate(make, models, year, mileage, fuel)
        with self._lock:
            self._cache[key] = (time.time(), result)
            if len(self._cache) > 5000:
                self._cache.clear()
        return result

    def _estimate(self, make: str, models: list[str], year, mileage, fuel) -> Optional[Estimate]:
        search: dict[str, Any] = {}
        for coefficient in (1, 2):
            search = self._search(make, models, year, mileage, fuel, coefficient)
            if (search.get("totalCount") or 0) >= MIN_RESULTS:
                break
        edges = search.get("edges") or []
        if not edges:
            return None

        lows, highs = [], []
        for edge in edges[:CHEAPEST_TO_EVALUATE]:
            advert_id = (edge.get("node") or {}).get("id")
            if not advert_id:
                continue
            evaluation = self._evaluation(advert_id)
            if evaluation and evaluation.get("lower") and evaluation.get("higher"):
                lows.append(evaluation["lower"])
                highs.append(evaluation["higher"])
        if not lows:
            return None
        rate = self.pln_per_eur()
        return Estimate(
            url=search.get("url"),
            low_eur=round(sum(lows) / len(lows) / rate),
            high_eur=round(sum(highs) / len(highs) / rate),
            samples=len(lows),
        )

    def _graphql(self, operation: str, variables: dict, query_hash: str) -> dict:
        extensions = {"persistedQuery": {"sha256Hash": query_hash, "version": 1}}
        url = (
            f"{GRAPHQL_URL}?operationName={operation}"
            f"&variables={urllib.parse.quote(json.dumps(variables))}"
            f"&extensions={urllib.parse.quote(json.dumps(extensions))}"
        )
        data = self.http.get_json(url)
        if not isinstance(data, dict):
            raise ValueError("otomoto: unexpected response")
        if data.get("errors"):
            raise ValueError(f"otomoto {operation}: {json.dumps(data['errors'])[:200]}")
        return data.get("data") or {}

    def _search(self, make, models, year, mileage, fuel, coefficient: int) -> dict:
        filters = [{"name": "filter_enum_make", "value": make}]
        filters += [{"name": "filter_enum_model", "value": m} for m in models]
        if year:
            filters.append({"name": "filter_float_year:from", "value": str(year - YEAR_RANGE * coefficient)})
            filters.append({"name": "filter_float_year:to", "value": str(year + YEAR_RANGE * coefficient)})
        if mileage is not None:
            filters.append(
                {"name": "filter_float_mileage:from", "value": str(max(0, mileage - MILEAGE_RANGE * coefficient))}
            )
            filters.append({"name": "filter_float_mileage:to", "value": str(mileage + MILEAGE_RANGE * coefficient)})
        if fuel:
            filters.append({"name": "filter_enum_fuel_type", "value": fuel})
        filters += [
            {"name": "category_id", "value": "29"},
            {"name": "filter_enum_damaged", "value": "0"},
            {"name": "order", "value": "filter_float_price:asc"},
        ]
        variables = {
            "after": None,
            "experiments": [],
            "filters": filters,
            "includeCepik": False,
            "includeFiltersCounters": False,
            "includeNewPromotedAds": False,
            "includePremiumTopAd": False,
            "includePriceEvaluation": True,
            "includePromotedAds": False,
            "includeRatings": False,
            "includeSortOptions": False,
            "includeSuggestedFilters": False,
            "maxAge": 60,
            "page": 1,
            "parameters": ["make", "model", "year", "mileage", "fuel_type"],
            "promotedInput": {},
            "searchTerms": [],
            "sortBy": "filter_float_price:asc",
        }
        return self._graphql("listingScreen", variables, LISTING_QUERY_HASH).get("advertSearch") or {}

    def _evaluation(self, advert_id: str) -> Optional[dict]:
        try:
            data = self._graphql("getPriceEvaluationData", {"advertDetailsId": advert_id}, EVALUATION_QUERY_HASH)
        except Exception as exc:
            log.debug("otomoto evaluation %s failed: %s", advert_id, exc)
            return None
        return data.get("priceEvaluationSingle")


def price_verdict(belgian_price: Optional[int], estimate: Optional[Estimate]) -> Optional[str]:
    """Same rule as the previous bot: compare with the lower end of the Polish market range."""
    if not belgian_price or belgian_price < 200 or not estimate or not estimate.low_eur:
        return None
    poland = estimate.low_eur
    if (poland > belgian_price * 1.3 and poland - belgian_price * 1.3 > 1000) or poland - belgian_price > 2000:
        return "Super Low"
    if poland > belgian_price:
        return "Low"
    return "High"
