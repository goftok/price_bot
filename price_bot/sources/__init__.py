from price_bot.sources.autoscout24 import AutoScout24
from price_bot.sources.base import Page, Source, SourceError
from price_bot.sources.facebook import Facebook
from price_bot.sources.twodehands import TwoDehands

SOURCES: dict[str, type[Source]] = {
    TwoDehands.name: TwoDehands,
    AutoScout24.name: AutoScout24,
    Facebook.name: Facebook,
}

__all__ = ["SOURCES", "AutoScout24", "Facebook", "TwoDehands", "Page", "Source", "SourceError"]
