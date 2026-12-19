"""Telegram Bot API client that does not lose messages.

* 429 → ``RetryLater(retry_after)``; 5xx / network errors → ``RetryLater``
* photo rejected (Telegram could not fetch/convert it) → sent as a text message instead
* HTML Telegram cannot parse → sent again as plain text
* chat upgraded to a supergroup → ``ChatMigrated(new_id)``
* anything else (bot removed, chat not found, bad token) → ``PermanentError``
"""

from __future__ import annotations

import itertools
import logging
from typing import Any, Optional

import requests

from price_bot.messages import OutgoingMessage
from price_bot.textutil import strip_surrogates

log = logging.getLogger(__name__)

API_URL = "https://api.telegram.org/bot{token}/{method}"

_PARSE_ERRORS = ("can't parse entities", "unsupported start tag", "can't find end tag", "unclosed start tag")
_PHOTO_ERRORS = (
    "wrong file identifier",
    "failed to get http url content",
    "wrong type of the web page content",
    "image_process_failed",
    "photo_invalid_dimensions",
    "wrong remote file",
    "file is too big",
    "photo_ext_invalid",
    "webpage_curl_failed",
    "webpage_media_empty",
    "caption is too long",
    "media",
)


class TelegramError(Exception):
    pass


class RetryLater(TelegramError):
    def __init__(self, seconds: float, description: str, rate_limited: bool = False):
        super().__init__(description)
        self.seconds = seconds
        self.rate_limited = rate_limited


class ChatMigrated(TelegramError):
    def __init__(self, new_chat_id: str, description: str):
        super().__init__(description)
        self.new_chat_id = new_chat_id


class BadRequest(TelegramError):
    @property
    def is_parse_error(self) -> bool:
        return any(e in str(self).lower() for e in _PARSE_ERRORS)

    @property
    def is_photo_error(self) -> bool:
        return any(e in str(self).lower() for e in _PHOTO_ERRORS)


class PermanentError(TelegramError):
    pass


def _clean(value: Any) -> Any:
    """The payload without text Telegram can't decode (see ``strip_surrogates``)."""
    if isinstance(value, str):
        return strip_surrogates(value)
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


class Telegram:
    def __init__(self, token: Optional[str], dry_run: bool = False, timeout: tuple[float, float] = (5, 30)):
        if not token and not dry_run:
            raise ValueError("BOT_TOKEN is required (or set DRY_RUN=1)")
        self.token = token
        self.dry_run = dry_run
        self.timeout = timeout
        self.session = requests.Session()
        self._fake_ids = itertools.count(1)

    # ---------------------------------------------------------------- low level

    def call(self, method: str, payload: dict[str, Any]) -> Any:
        url = API_URL.format(token=self.token, method=method)
        try:
            response = self.session.post(url, json=_clean(payload), timeout=self.timeout)
        except requests.RequestException as exc:
            raise RetryLater(5, f"network error: {type(exc).__name__}") from None
        try:
            data = response.json()
        except ValueError:
            raise RetryLater(10, f"HTTP {response.status_code} with non-JSON body") from None
        if data.get("ok"):
            return data.get("result")

        code = data.get("error_code") or response.status_code
        description = data.get("description") or f"HTTP {code}"
        params = data.get("parameters") or {}
        if code == 429:
            raise RetryLater(float(params.get("retry_after") or 5) + 1, description, rate_limited=True)
        if params.get("migrate_to_chat_id"):
            raise ChatMigrated(str(params["migrate_to_chat_id"]), description)
        if code >= 500:
            raise RetryLater(10, description)
        if code == 400:
            raise BadRequest(description)
        raise PermanentError(f"{code}: {description}")

    def resolve_chat(self, chat_id: str) -> tuple[str, Optional[str]]:
        """The id under which this bot can reach a chat, and what is wrong with the given one (None:
        nothing). Telegram Web shows group and channel ids without the "-100" that the Bot API needs
        (``-1867633636`` is ``-1001867633636``), so that variant is tried too."""
        if self.dry_run:
            return chat_id, None
        try:
            self.call("getChat", {"chat_id": chat_id})
            return chat_id, None
        except (BadRequest, PermanentError) as exc:
            error = str(exc)
        except TelegramError:
            return chat_id, None  # Telegram unreachable right now: can't tell
        digits = chat_id.lstrip("-")
        if digits.isdigit() and not chat_id.startswith("-100"):
            candidate = f"-100{digits}"
            try:
                self.call("getChat", {"chat_id": candidate})
                return candidate, f"Telegram knows this chat as {candidate}"
            except TelegramError:
                pass
        return chat_id, (
            f"Telegram says: {error}. Is the bot a member of the chat, and is the id right? (Groups and "
            f"channels start with -100; send a message in the chat and look at "
            f"https://api.telegram.org/bot<BOT_TOKEN>/getUpdates)"
        )

    # --------------------------------------------------------------- high level

    def send_text(self, chat_id: str, text: str, html: bool = False) -> Optional[int]:
        if self.dry_run:
            log.info("[dry-run] to %s:\n%s", chat_id, text)
            return -next(self._fake_ids)
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4096],
            "link_preview_options": {"is_disabled": True},
        }
        if html:
            payload["parse_mode"] = "HTML"
        result = self.call("sendMessage", payload)
        return (result or {}).get("message_id")

    def send_document(self, chat_id: str, filename: str, data: bytes, caption: str = "") -> Optional[int]:
        """A file in the chat (the Bot API takes up to 50 MB)."""
        if self.dry_run:
            log.info("[dry-run] file %s (%d bytes) to %s: %s", filename, len(data), chat_id, caption)
            return -next(self._fake_ids)
        url = API_URL.format(token=self.token, method="sendDocument")
        try:
            response = self.session.post(url, data={"chat_id": chat_id, "caption": caption[:1024]},
                                         files={"document": (filename, data)}, timeout=(self.timeout[0], 120))
            result = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise RetryLater(10, f"sending the file failed: {type(exc).__name__}") from None
        if not result.get("ok"):
            raise PermanentError(f"{result.get('error_code')}: {result.get('description')}")
        return (result.get("result") or {}).get("message_id")

    def send_listing(self, chat_id: str, message: OutgoingMessage) -> Optional[int]:
        """Send a listing; returns the Telegram message id."""
        if self.dry_run:
            log.info(
                "[dry-run] to %s (photo=%s, buttons=%s):\n%s",
                chat_id,
                bool(message.photo_url),
                [b[0] for b in message.buttons],
                message.plain,
            )
            return -next(self._fake_ids)

        markup = None
        if message.buttons:
            markup = {"inline_keyboard": [[{"text": text, "url": url} for text, url in message.buttons]]}

        if message.photo_url:
            try:
                return self._send("sendPhoto", chat_id, message, markup, photo=True)
            except BadRequest as exc:
                if not exc.is_photo_error:
                    log.warning("sendPhoto to %s rejected (%s); sending as text", chat_id, exc)
                else:
                    log.info("photo for %s rejected (%s); sending as text", chat_id, exc)
        return self._send("sendMessage", chat_id, message, markup, photo=False)

    def edit_listing(self, chat_id: str, message_id: int, message: OutgoingMessage) -> None:
        """Replace a sent listing's text and buttons (e.g. once the price comparison is known). It
        was sent as a photo with a caption, or as text if Telegram refused the photo."""
        if self.dry_run:
            buttons = [b[0] for b in message.buttons]
            log.info("[dry-run] edit %s in %s (buttons=%s):\n%s", message_id, chat_id, buttons, message.plain)
            return
        markup = {"inline_keyboard": [[{"text": text, "url": url} for text, url in message.buttons]]}

        def payload(caption: bool, text: str, html: bool) -> dict[str, Any]:
            p: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "reply_markup": markup}
            p["caption" if caption else "text"] = text
            if not caption:
                p["link_preview_options"] = {"is_disabled": True}
            if html:
                p["parse_mode"] = "HTML"
            return p

        methods = [("editMessageCaption", True), ("editMessageText", False)]
        if not message.photo_url:
            methods.reverse()
        for method, caption in methods:
            try:
                try:
                    self.call(method, payload(caption, message.html, html=True))
                except BadRequest as exc:
                    if not exc.is_parse_error:
                        raise
                    self.call(method, payload(caption, message.plain, html=False))
                return
            except BadRequest as exc:
                text = str(exc).lower()
                if "not modified" in text:
                    return
                if "no caption" in text or "no text" in text:
                    continue  # sent the other way (a refused photo goes out as text)
                raise

    def _send(self, method: str, chat_id: str, message: OutgoingMessage, markup, photo: bool) -> Optional[int]:
        def payload(text: str, html: bool) -> dict[str, Any]:
            p: dict[str, Any] = {"chat_id": chat_id}
            if photo:
                p.update(photo=message.photo_url, caption=text)
            else:
                p.update(text=text)
            if html:
                p["parse_mode"] = "HTML"
            if markup:
                p["reply_markup"] = markup
            return p

        try:
            result = self.call(method, payload(message.html, html=True))
        except BadRequest as exc:
            if not exc.is_parse_error:
                raise
            log.warning("Telegram could not parse the HTML (%s); sending plain text", exc)
            result = self.call(method, payload(message.plain, html=False))
        return (result or {}).get("message_id")
