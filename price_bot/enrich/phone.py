"""AutoScout24: the seller's phone number and the creation time, from the listing's own page.

The page carries the number in its data (``"seller":{…"phones":[{"formattedNumber": "+32 (0) -
483355341", "callTo": "+32483355341"}]…}``); "show number" on the site only reveals it. One request
per sent listing, after the message is out (it is added by editing the message).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Optional

from price_bot.http import HttpClient
from price_bot.sources.base import iso_time

log = logging.getLogger(__name__)

_CREATED_RE = re.compile(r'"createdTimestampWithOffset"\s*:\s*"([^"]+)"')


@dataclass
class OfferInfo:
    phones: list[str] = field(default_factory=list)
    created_at: Optional[float] = None


def normalize(formatted: Optional[str], call_to: Optional[str]) -> Optional[str]:
    """An international number to dial. "+32 (0) - 0472976230" is +32472976230: the trunk 0 is not
    dialled from abroad (AutoScout24's own callTo keeps it: +320472976230)."""
    if formatted and "(0)" in formatted:
        country, _, rest = formatted.partition("(0)")
        country, rest = re.sub(r"\D", "", country), re.sub(r"\D", "", rest).lstrip("0")
        if country and rest:
            return f"+{country}{rest}"
    number = re.sub(r"[^\d+]", "", call_to or formatted or "")
    return number if len(re.sub(r"\D", "", number)) >= 6 else None


def parse_offer(html: str) -> OfferInfo:
    info = OfferInfo()
    created = _CREATED_RE.search(html)
    info.created_at = iso_time(created.group(1)) if created else None
    start = html.find('"phones":')
    if start == -1:
        return info
    try:
        phones, _ = json.JSONDecoder().raw_decode(html, start + len('"phones":'))
    except ValueError:
        return info
    for phone in phones if isinstance(phones, list) else []:
        if isinstance(phone, dict):
            number = normalize(phone.get("formattedNumber"), phone.get("callTo"))
            if number and number not in info.phones:
                info.phones.append(number)
    return info


class OfferLookup:
    def __init__(self, http: HttpClient):
        self.http = http

    def get(self, url: str) -> Optional[OfferInfo]:
        try:
            return parse_offer(self.http.get(url).text)
        except Exception as exc:
            log.debug("offer page %s: %s", url, exc)
            return None
