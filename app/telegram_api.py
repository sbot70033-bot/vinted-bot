"""Minimal Telegram Bot API client (long polling + send helpers), plain HTTP, no SDK."""
from __future__ import annotations

import json
import threading
import time
from typing import Any

import requests


class TelegramError(Exception):
    def __init__(self, code: int | None = None, description: str = "", retry_after: float | None = None):
        super().__init__(f"Telegram error {code}: {description}")
        self.code = code
        self.description = description or ""
        self.retry_after = retry_after


class TelegramAPI:
    def __init__(self, token: str, api_base: str = "https://api.telegram.org"):
        self.token = token
        self.base = f"{api_base}/bot{token}"
        self._http = requests.Session()
        self._send_lock = threading.Lock()
        self._last_send = 0.0

    # -- low level
    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 35) -> Any:
        data = dict(params or {})
        for k, v in list(data.items()):
            if isinstance(v, (dict, list)):
                data[k] = json.dumps(v, ensure_ascii=False)
        for attempt in range(3):
            try:
                r = self._http.post(f"{self.base}/{method}", data=data, timeout=timeout)
            except requests.RequestException as exc:
                raise TelegramError(None, f"network: {exc.__class__.__name__}: {exc}") from exc
            try:
                payload = r.json()
            except ValueError as exc:
                raise TelegramError(r.status_code, r.text[:200]) from exc
            if payload.get("ok"):
                return payload.get("result")
            code = payload.get("error_code")
            desc = str(payload.get("description") or "")
            retry = (payload.get("parameters") or {}).get("retry_after")
            if code == 429 and retry and attempt < 2:
                time.sleep(float(retry) + 0.5)
                continue
            raise TelegramError(code, desc, float(retry) if retry else None)
        raise TelegramError(None, "unreachable")

    def _pace(self) -> None:
        """Keep outgoing messages comfortably below Telegram's ~30 msg/s global limit."""
        with self._send_lock:
            now = time.monotonic()
            wait = self._last_send + 0.12 - now
            if wait > 0:
                time.sleep(wait)
            self._last_send = time.monotonic()

    # -- updates
    def get_updates(self, offset: int, timeout: int = 25) -> list[dict[str, Any]]:
        res = self.call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]},
            timeout=timeout + 15,
        )
        return res or []

    # -- sending
    def send_message(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None, disable_preview: bool = True) -> Any:
        self._pace()
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": bool(disable_preview)},
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendMessage", params)

    def send_photo(self, chat_id: int, photo: str, caption: str, reply_markup: dict[str, Any] | None = None) -> Any:
        self._pace()
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "photo": photo,
            "caption": caption[:1024],
            "parse_mode": "HTML",
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendPhoto", params)

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> Any:
        self._pace()
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        try:
            return self.call("editMessageText", params)
        except TelegramError as exc:
            if "message is not modified" in exc.description:
                return None
            raise

    def answer_callback_query(self, callback_query_id: str, text: str | None = None, show_alert: bool = False) -> None:
        params: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            params["text"] = text[:200]
        if show_alert:
            params["show_alert"] = True
        try:
            self.call("answerCallbackQuery", params)
        except TelegramError:
            pass
