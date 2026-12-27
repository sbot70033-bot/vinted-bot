"""Formats and sends Telegram notifications about Vinted items."""
from __future__ import annotations

import html
import logging
from typing import Any

from . import vinted
from .telegram_api import TelegramAPI, TelegramError

log = logging.getLogger(__name__)


def esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def shorten(text: Any, limit: int) -> str:
    t = str(text or "").strip()
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"


class Notifier:
    def __init__(self, tg: TelegramAPI):
        self.tg = tg

    def send_text(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> Any:
        return self.tg.send_message(chat_id, text, reply_markup=reply_markup)

    def send_item(self, chat_id: int, domain: str, item: dict[str, Any]) -> Any:
        caption = self.format_item(item)
        markup = {"inline_keyboard": [[{"text": "🛍 Otwórz na Vinted", "url": item["url"]}]]}
        photo = item.get("photo")
        if photo:
            try:
                return self.tg.send_photo(chat_id, photo, caption, reply_markup=markup)
            except TelegramError as exc:
                log.debug("sendPhoto failed (%s) — falling back to a text message", exc)
        link = html.escape(item["url"], quote=True)
        text = f"{caption}\n\n<a href=\"{link}\">🛍 Otwórz na Vinted</a>"
        return self.tg.send_message(chat_id, text, reply_markup=markup, disable_preview=False)

    @staticmethod
    def format_item(item: dict[str, Any]) -> str:
        cur = item.get("currency") or "PLN"
        lines = [f'🆕 <b>{esc(shorten(item.get("title"), 150))}</b>', ""]
        price_line = f"💸 <b>{vinted.fmt_money(item.get('price'))} {esc(cur)}</b>"
        total = item.get("total_price")
        price = item.get("price")
        if total is not None and price is not None and abs(float(total) - float(price)) > 0.005:
            price_line += f"  <i>(z opłatą ochrony kupującego: {vinted.fmt_money(total)} {esc(cur)})</i>"
        lines.append(price_line)
        meta: list[str] = []
        if item.get("size"):
            meta.append(f"📏 {esc(item['size'])}")
        if item.get("condition"):
            meta.append(f"🏷 {esc(item['condition'])}")
        if meta:
            lines.append(" · ".join(meta))
        if item.get("brand"):
            lines.append(f"👕 {esc(item['brand'])}")
        return "\n".join(lines)
