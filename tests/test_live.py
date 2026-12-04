"""Checks against the real websites. Not run by default: ``pytest -m live``.

Run these when the bot starts misbehaving: they tell you which site changed its API.
"""

import logging

import pytest

from price_bot.config import AUTOSCOUT24_QUERY, TWODEHANDS_QUERY
from price_bot.enrich.otomoto import Otomoto
from price_bot.enrich.seller import SellerLookup
from price_bot.http import HttpClient
from price_bot.models import Filters
from price_bot.sources import AutoScout24, TwoDehands
from tests.conftest import make_listing

pytestmark = pytest.mark.live


def test_twodehands_search_shape():
    source = TwoDehands(HttpClient())
    first, second = source.fetch_page(TWODEHANDS_QUERY, 0), source.fetch_page(TWODEHANDS_QUERY, 1)
    assert first.raw_count == 30 and first.has_more, "page size is no longer 30"
    assert not first.skipped and not second.skipped
    organic = [item for item in first.listings + second.listings if not item.promoted]
    assert organic, "no organic listings on the first two pages"
    keys = [item.sort_key for item in organic]
    assert sum(a > b for a, b in zip(keys, keys[1:])) >= len(keys) * 0.8, "results are no longer newest first"
    assert all(item.url.startswith("https://www.2dehands.be/v/") for item in organic)
    assert any(item.make and item.make_slug for item in organic)


def test_twodehands_offsets_are_rounded_down_to_the_page_size():
    source = TwoDehands(HttpClient())
    aligned, unaligned = source._fetch(TWODEHANDS_QUERY, 10, 10), source._fetch(TWODEHANDS_QUERY, 17, 10)
    same = sum(a.id == b.id for a, b in zip(aligned.listings, unaligned.listings))
    assert same >= 8, "offset is no longer rounded down to a multiple of limit"


def test_twodehands_runs_can_be_followed(caplog):
    """Survey the list, then poll it like the bot does: every run must be found again."""
    caplog.set_level(logging.INFO)
    source = TwoDehands(HttpClient())
    seen = {item.id for item in source.baseline(TWODEHANDS_QUERY).listings}
    state = next(iter(source._states.values()))
    assert state.heads, "no runs found"
    for _ in range(3):
        scan = source.collect(TWODEHANDS_QUERY, deep=False, known=lambda ids: seen & set(ids))
        seen |= {item.id for item in scan.listings}
        assert scan.pages <= len(state.heads) + 2
    assert "surveying the result list again" not in caplog.text


def test_autoscout24_search_shape():
    source = AutoScout24(HttpClient())
    query = AutoScout24.effective_query(AUTOSCOUT24_QUERY, Filters(max_price=12000))
    page = source.fetch_page(query, 0)
    assert page.raw_count == 20 and not page.skipped
    assert all(
        item.price_eur is not None and item.price_eur <= 12000 for item in page.listings
    ), "server-side price filter ignored"
    assert all(item.url.startswith("https://www.autoscout24.com/offers/") for item in page.listings)
    assert sum(1 for item in page.listings if item.year and item.mileage_km is not None) >= 15


def test_otomoto_estimate():
    client = Otomoto(HttpClient(timeout=(5, 15)))
    assert len(client.taxonomy()) > 100, "otomoto model list could not be parsed"
    estimate = client.estimate(
        make_listing("x", make_slug="volkswagen", model="Golf", year=2015, mileage_km=150000, fuel="Diesel")
    )
    assert estimate and 2000 < estimate.low_eur < estimate.high_eur < 30000
    assert estimate.url.startswith("https://www.otomoto.pl/")
    assert 3.5 < client.pln_per_eur() < 5.5


def test_twodehands_seller_profile():
    info = SellerLookup(HttpClient()).get("28270684", "Levi")
    assert info and info.active_for and info.active_for.endswith(("jaar", "maanden", "maand", "dagen"))
