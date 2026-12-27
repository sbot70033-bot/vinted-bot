"""Cookie bootstrap: opens the Vinted homepage in a real installed browser (Chrome/Edge via
Playwright, no browser download needed) so Cloudflare's JS challenge is solved, then returns
the resulting Cookie header for the HTTP client.

Used automatically by VintedClient when Vinted answers with a challenge (HTTP 403)."""
from __future__ import annotations

import logging
import time
from typing import Iterable

from . import config

log = logging.getLogger(__name__)

CHALLENGE_MARKERS = ("please wait", "just a moment", "checking your browser", "enable javascript")


def _looks_like_challenge(title: str, body: str) -> bool:
    t = (title or "").lower()
    b = (body or "")[:4000].lower()
    return any(m in t for m in CHALLENGE_MARKERS) or ("enable javascript and cookies" in b)


def grab_cookies(
    domain: str = "www.vinted.pl",
    headless: bool = True,
    timeout: float = 45.0,
    channels: Iterable[str | None] = ("chrome", "msedge", None),
) -> dict[str, str] | None:
    """Return {"cookie_header": "...", "user_agent": "..."} or None when no browser could pass.

    ``channels`` is tried in order: "chrome"/"msedge" use the browser installed on the system
    (Windows/macOS), ``None`` uses Playwright's own Chromium (installed on Linux servers with
    ``python -m playwright install --with-deps chromium``).
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # playwright not installed
        log.info("Cookie bootstrap unavailable (playwright: %s)", exc)
        return None

    last_error: str | None = None
    with sync_playwright() as p:
        for channel in channels:
            label = channel or "chromium"
            try:
                browser = p.chromium.launch(channel=channel, headless=headless) if channel else p.chromium.launch(headless=headless)
            except Exception as exc:
                last_error = f"{label}: {exc}"
                continue
            try:
                ctx = browser.new_context(
                    locale="pl-PL",
                    user_agent=config.BROWSER_USER_AGENT,
                    viewport={"width": 1366, "height": 800},
                )
                page = ctx.new_page()
                try:
                    page.goto(f"https://{domain}/", wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:
                    last_error = f"{label}: goto failed: {exc}"
                    continue
                deadline = time.time() + timeout
                ok = False
                while time.time() < deadline:
                    try:
                        title = page.title()
                        body = page.content()[:5000]
                    except Exception:
                        title, body = "", ""
                    cookies = {c["name"]: c["value"] for c in ctx.cookies([f"https://{domain}/"])}
                    if "cf_clearance" in cookies and not _looks_like_challenge(title, body):
                        ok = True
                        break
                    page.wait_for_timeout(1500)
                cookies = {c["name"]: c["value"] for c in ctx.cookies([f"https://{domain}/"])}
                if not ok:
                    last_error = f"{label}: challenge not passed (cookies: {sorted(cookies)})"
                    continue
                header = "; ".join(f"{k}={v}" for k, v in cookies.items())
                log.info("Cookie bootstrap OK via %s (%d cookies)", label, len(cookies))
                return {"cookie_header": header, "user_agent": config.BROWSER_USER_AGENT}
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    log.warning("Cookie bootstrap failed: %s", last_error)
    return None
