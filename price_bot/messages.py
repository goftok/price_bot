from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from price_bot.enrich import Enrichment
from price_bot.enrich.otomoto import price_verdict
from price_bot.models import Listing
from price_bot.textutil import escape, haversine_km, tg_len, truncate

# Telegram allows 1024 characters in a photo caption; keep a margin.
CAPTION_LIMIT = 1000
VERSION_TAG = "v6"

SOURCE_LABELS = {"2dehands": "2dehands", "autoscout24": "Autoscout24", "facebook": "Facebook"}
PRICE_TYPES = {
    "MIN_BID": "bieden vanaf",
    "FAST_BID": "bieden",
    "SEE_DESCRIPTION": "zie omschrijving",
    "NOTK": "n.o.t.k.",
    "RESERVED": "gereserveerd",
    "EXCHANGE": "ruilen",
    "FREE": "gratis",
}


@dataclass
class OutgoingMessage:
    html: str
    plain: str
    photo_url: Optional[str] = None
    buttons: list[tuple[str, str]] = field(default_factory=list)


def _guess(value: object, guessed: bool) -> str:
    return f"{value} (regex)" if guessed else str(value)


def _price_line(listing: Listing) -> str:
    kind = PRICE_TYPES.get(listing.price_type or "")
    if listing.price_eur:
        return f"🇧🇪 €{listing.price_eur}" + (f" ({kind})" if kind else "")
    return f"🇧🇪 {kind.capitalize() if kind else 'prijs onbekend'}"


def build_message(
    listing: Listing,
    enrichment: Optional[Enrichment] = None,
    distance_label: Optional[tuple[str, tuple[float, float]]] = None,
    status: Optional[str] = None,
) -> OutgoingMessage:
    """``status``: a line on top, e.g. that the listing is no longer online (the nightly check)."""
    enrichment = enrichment or Enrichment()
    estimate = enrichment.otomoto
    lines: list[tuple[str, bool]] = [(status, True)] if status else []
    lines += [(listing.title, True), (_price_line(listing), False)]

    if estimate:
        lines.append((f"🇵🇱 €{estimate.low_eur}-{estimate.high_eur}", False))
        verdict = price_verdict(listing.price_eur, estimate)
        if verdict:
            lines.append((f"💰 {verdict} {VERSION_TAG}", False))
    if listing.model:
        lines.append((f"🛞 {listing.model}", False))
    if listing.year:
        lines.append((f"📅 {_guess(listing.year, listing.year_guessed)}", False))
    if listing.mileage_km is not None:
        lines.append((f"🛣️ {_guess(f'{listing.mileage_km} km', listing.mileage_guessed)}", False))
    if listing.fuel:
        lines.append((f"⛽ {_guess(listing.fuel, listing.fuel_guessed)}", False))
    if listing.transmission:
        lines.append((f"🚦 {_guess(listing.transmission, listing.transmission_guessed)}", False))
    if listing.power:
        lines.append((f"🐎 {listing.power}", False))

    seller = enrichment.seller
    if listing.source == "2dehands" and seller:
        active = seller.active_for or "N/A"
        rating = f" ★{seller.rating:g}" if seller.rating is not None and seller.reviews else ""
        lines.append((f"📞 {active}, {seller.reviews} reviews{rating}. {listing.seller_name or ''}".rstrip(), False))
    elif listing.source == "2dehands" and listing.seller_name:
        lines.append((f"📞 {listing.seller_name}", False))  # the profile lookup comes later
    if listing.source == "autoscout24" and enrichment.phone:
        lines.append((f"📞 {enrichment.phone}", False))  # from the listing's page, added by the edit

    place = ", ".join(p for p in [" ".join(p for p in [listing.zip, listing.city] if p), listing.country] if p)
    if place:
        lines.append((f"📍 {place}", False))
    if distance_label and listing.lat is not None and listing.lon is not None:
        name, origin = distance_label
        lines.append((f"📍 {name}: {haversine_km(origin, (listing.lat, listing.lon)):.2f} km", False))

    hashtag = (listing.make_slug or "").replace("-", "_")
    tail = [(f"#{hashtag}", False)] if hashtag else []

    if listing.description:
        used = tg_len("\n".join(text for text, _ in lines + tail)) + 1
        prefix = "🗒️ "
        budget = CAPTION_LIMIT - used - tg_len(prefix) - 1
        if budget > 40:
            lines.append((prefix + truncate(" ".join(listing.description.split()), budget), False))
    lines += tail

    # A very long title could still overflow: trim it last.
    plain_len = tg_len("\n".join(text for text, _ in lines))
    if plain_len > CAPTION_LIMIT:
        at = 1 if status else 0
        title = lines[at][0]
        lines[at] = (truncate(title, max(20, tg_len(title) - (plain_len - CAPTION_LIMIT))), True)

    html = "\n".join(f"<b>{escape(text)}</b>" if bold else escape(text) for text, bold in lines)
    plain = "\n".join(text for text, _ in lines)

    buttons = [(SOURCE_LABELS.get(listing.source, listing.source), listing.url)]
    if estimate and estimate.url:
        buttons.append(("Otomoto", estimate.url))
    return OutgoingMessage(html=html, plain=plain, photo_url=listing.image_url, buttons=buttons)
