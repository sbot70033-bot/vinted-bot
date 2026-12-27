"""Vinted client.

Vinted's storefront is a Next.js application: the catalog page ships its data inside
``self.__next_f.push([1,"..."])`` chunks (the React Server Components "flight" payload).
This module fetches the public catalog page over plain HTTP and parses that payload,
so no private API key, browser or headless engine is needed.

Traffic is paced by a global rate limiter because Vinted answers rapid request bursts
with a JavaScript challenge (HTTP 403).
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

try:  # Chrome-like TLS fingerprint — needed for Vinted's Cloudflare layer
    from curl_cffi import requests as http_client

    _IMPERSONATE = "chrome"
except Exception:  # pragma: no cover - graceful fallback when curl_cffi is missing
    import requests as http_client  # type: ignore

    _IMPERSONATE = None

from . import browser_cookies, config

log = logging.getLogger(__name__)

USER_AGENT = config.BROWSER_USER_AGENT

DOMAINS: dict[str, str] = {
    "PL": "www.vinted.pl",
    "DE": "www.vinted.de",
    "FR": "www.vinted.fr",
    "UK": "www.vinted.co.uk",
    "IT": "www.vinted.it",
    "ES": "www.vinted.es",
    "NL": "www.vinted.nl",
    "BE": "www.vinted.be",
    "AT": "www.vinted.at",
    "CZ": "www.vinted.cz",
    "SK": "www.vinted.sk",
    "LT": "www.vinted.lt",
    "HU": "www.vinted.hu",
    "RO": "www.vinted.ro",
    "SE": "www.vinted.se",
    "DK": "www.vinted.dk",
    "PT": "www.vinted.pt",
    "COM": "www.vinted.com",
}
DOMAIN_LABELS = {v: k for k, v in DOMAINS.items()}
DEFAULT_DOMAIN = "www.vinted.pl"

ORDER_OPTIONS = {
    "newest_first": "najnowsze",
    "relevance": "trafność",
    "price_low_to_high": "cena rosnąco",
    "price_high_to_low": "cena malejąco",
}

# Vinted size ids verified live against www.vinted.pl (206..214 = XS, S, M, L, XL, XXL, XXXL,
# Uniwersalny, Inne). They cover only ONE of Vinted's size taxonomies: a women's-clothing listing
# sized "M" (taxonomy "S/M", "M/L", "EU 38"...) is NOT in id 208 — a live check of
# catalog_ids=4&size_ids=207,208 ("bluza", Kobiety > Ubrania) returned just 2 of 960 items.
# That is why size filtering is done locally on the item's size label by default, and these ids
# are only used through the explicit advanced token "id:NNN".
VINTED_SIZE_IDS = {
    "xs": 206,
    "s": 207,
    "m": 208,
    "l": 209,
    "xl": 210,
    "xxl": 211,
    "2xl": 211,
    "xxxl": 212,
    "3xl": 212,
    "uniwersalny": 213,
    "one size": 213,
    "onesize": 213,
    "inne": 214,
}

CONDITIONS = ["Nowy z metką", "Nowy bez metki", "Bardzo dobry", "Dobry", "Zadowalający", "Nowy z defektem"]


# --------------------------------------------------------------------------- utils
def fold(text: str) -> str:
    """Lowercase + strip Polish diacritics + squeeze spaces."""
    t = (text or "").lower().strip()
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", t)


_FOLDED_CONDITIONS = {fold(c): c for c in CONDITIONS}
_CONDITION_ALIASES = {"nwm": "Nowy z metką", "nbm": "Nowy bez metki", "bd": "Bardzo dobry", "nowy": "Nowy z metką"}


def as_list(value: Any) -> list[Any]:
    """Filters store JSON lists in TEXT columns; accept list, JSON string, or empty."""
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def fmt_money(value: Any) -> str:
    if value is None or value == "":
        return ""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(f - round(f)) < 0.005:
        return str(int(round(f)))
    return ("%.2f" % f).rstrip("0").rstrip(".")


def resolve_sizes(text: str) -> tuple[list[int], list[str]]:
    """Split a user supplied size list into server-side Vinted size ids and sizes matched locally.

    Only explicit ``id:NNN`` tokens become server-side size_ids (see VINTED_SIZE_IDS for verified
    values). Everything else — "M", "S/M", "38", "158" — is matched locally against the size
    label Vinted shows on each item.
    """
    ids: list[int] = []
    raw: list[str] = []
    for token in re.split(r"[,;/]+", text or ""):
        token = token.strip()
        if not token:
            continue
        low = fold(token)
        if low.startswith("id:"):
            digits = re.sub(r"\D", "", token)
            if digits and int(digits) not in ids:
                ids.append(int(digits))
            continue
        if low not in [fold(r) for r in raw]:
            raw.append(token)
    return ids, raw


def item_size_matches(item_size: str, wanted: list[str]) -> bool:
    if not wanted:
        return True
    hay = fold(item_size)
    if not hay:
        return False
    tokens = {t for t in re.split(r"[^0-9a-z.]+", hay) if t}
    for w in wanted:
        wf = fold(w)
        if not wf:
            continue
        if wf == hay or wf in tokens or hay.startswith(wf + " "):
            return True
    return False


def resolve_conditions(text: str) -> list[str]:
    out: list[str] = []
    for token in re.split(r"[,;/]+", text or ""):
        token = token.strip()
        if not token:
            continue
        f = fold(token)
        canon = _FOLDED_CONDITIONS.get(f) or _CONDITION_ALIASES.get(f)
        if canon is None:
            canon = next((c for cf, c in _FOLDED_CONDITIONS.items() if f in cf or cf in f), None)
        if canon is None:
            canon = token
        if canon not in out:
            out.append(canon)
    return out


def condition_matches(item_condition: str, wanted: list[str]) -> bool:
    if not wanted:
        return True
    item = fold(item_condition)
    for w in wanted:
        wf = fold(w)
        if wf and wf in item:
            return True
    return False


def build_search_params(f: dict[str, Any], page: int = 1) -> dict[str, str]:
    """Translate a filter row into Vinted catalog query parameters."""
    params: dict[str, str] = {"order": f.get("order_by") or "newest_first", "page": str(int(page))}
    if f.get("search_text"):
        params["search_text"] = str(f["search_text"])
    if f.get("price_from") is not None:
        params["price_from"] = fmt_money(f["price_from"])
    if f.get("price_to") is not None:
        params["price_to"] = fmt_money(f["price_to"])
    for key in ("size_ids", "catalog_ids", "brand_ids"):
        values = as_list(f.get(key))
        if values:
            params[key] = ",".join(str(int(v)) for v in values)
    if f.get("currency"):
        params["currency"] = str(f["currency"])
    return params


def search_url(domain: str, params: dict[str, str]) -> str:
    clean = {k: v for k, v in params.items() if k != "page"}
    return f"https://{domain}/catalog?{urlencode(clean)}"


def local_match(f: dict[str, Any], item: dict[str, Any]) -> bool:
    """Client-side checks: size label, condition text and a price guard.

    Sizes are matched locally because a Vinted size id only covers one size taxonomy
    (see VINTED_SIZE_IDS). If the user explicitly forced server-side ids (``id:NNN``), Vinted
    already restricted the result set, so the local size check is skipped.
    """
    raw_sizes = as_list(f.get("sizes_raw"))
    server_sizes = as_list(f.get("size_ids"))
    if raw_sizes and not server_sizes and not item_size_matches(item.get("size") or "", raw_sizes):
        return False
    conds = as_list(f.get("conditions"))
    if conds and not condition_matches(item.get("condition") or "", conds):
        return False
    price = item.get("price")
    if price is not None:
        pf, pt = f.get("price_from"), f.get("price_to")
        if pf is not None and price < float(pf) - 1e-9:
            return False
        if pt is not None and price > float(pt) + 1e-9:
            return False
    return True


# --------------------------------------------------------------------------- parsing
_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.S)
_ITEM_FALLBACK_RE = re.compile(r'"productItem":\s*\{')


@dataclass
class SearchResult:
    items: list[dict[str, Any]] = field(default_factory=list)
    pagination: dict[str, Any] = field(default_factory=dict)
    catalogs: list[dict[str, Any]] = field(default_factory=list)


def flight_text(html: str) -> str:
    """Concatenate all RSC flight chunks embedded in the page."""
    parts: list[str] = []
    for m in _PUSH_RE.finditer(html or ""):
        try:
            parts.append(json.loads(m.group(1)))
        except ValueError:
            continue
    return "".join(parts)


def _decode_at(text: str, idx: int) -> Any:
    return json.JSONDecoder().raw_decode(text, idx)[0]


def _amount(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_item(p: dict[str, Any], base: str) -> dict[str, Any] | None:
    item_id = _to_int(p.get("id"))
    if item_id is None:
        return None
    box = p.get("itemBox") or {}
    second = str(box.get("secondLine") or "").strip()
    size, condition = "", second
    if "·" in second:
        left, right = second.split("·", 1)
        size, condition = left.strip(), right.strip()
    url = str(p.get("url") or "")
    if url.startswith("/"):
        url = base + url
    price = p.get("price") or {}
    return {
        "id": item_id,
        "title": str(p.get("title") or "").strip(),
        "url": url,
        "price": _amount(price.get("amount") if isinstance(price, dict) else None),
        "currency": (price.get("currencyCode") if isinstance(price, dict) else None) or "",
        "total_price": _amount((p.get("totalItemPrice") or {}).get("amount") if isinstance(p.get("totalItemPrice"), dict) else None),
        "photo": p.get("thumbnailUrl") or None,
        "brand": str(box.get("firstLine") or "").strip(),
        "size": size,
        "condition": condition,
        "promoted": bool(p.get("isPromoted")),
        "label": str(box.get("accessibilityLabel") or p.get("title") or ""),
    }


def extract_items(text: str, base: str) -> list[dict[str, Any]]:
    raw_items: list[Any] | None = None
    marker = '"items":{"items":'
    i = text.find(marker)
    if i >= 0:
        try:
            arr = _decode_at(text, i + len(marker))
            if isinstance(arr, list):
                raw_items = arr
        except ValueError:
            raw_items = None
    if raw_items is None:
        # Fallback: scan every "productItem":{...} object in the payload.
        raw_items = []
        for m in _ITEM_FALLBACK_RE.finditer(text):
            try:
                raw_items.append({"productItem": _decode_at(text, m.end() - 1)})
            except ValueError:
                continue
    items: list[dict[str, Any]] = []
    seen: set[int] = set()
    for wrapper in raw_items:
        if not isinstance(wrapper, dict):
            continue
        p = wrapper.get("productItem") if isinstance(wrapper.get("productItem"), dict) else wrapper
        if not isinstance(p, dict) or p.get("id") is None:
            continue
        item = _normalize_item(p, base)
        if not item or item["id"] in seen:
            continue
        seen.add(item["id"])
        items.append(item)
    return items


def extract_pagination(text: str) -> dict[str, Any]:
    marker = '"pagination":{'
    i = text.find(marker)
    if i < 0:
        return {}
    try:
        obj = _decode_at(text, i + len(marker) - 1)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def extract_catalogs(text: str) -> list[dict[str, Any]]:
    """Flatten the category tree embedded in the page into {id, title, path, parent_id, depth}."""
    marker = '"catalogTree":['
    i = text.find(marker)
    if i < 0:
        return []
    try:
        tree = _decode_at(text, i + len(marker) - 1)
    except ValueError:
        return []
    out: list[dict[str, Any]] = []
    if not isinstance(tree, list):
        return out

    def walk(nodes: Any, path: list[str], path_ids: list[int]) -> None:
        for n in nodes or []:
            if not isinstance(n, dict):
                continue
            nid = _to_int(n.get("id"))
            if nid is None:
                continue
            title = str(n.get("title") or "").strip()
            full = path + [title]
            out.append(
                {
                    "id": nid,
                    "title": title,
                    "path": " > ".join(full),
                    "parent_id": path_ids[-1] if path_ids else None,
                    "depth": len(full),
                }
            )
            walk(n.get("catalogs"), full, path_ids + [nid])

    walk(tree, [], [])
    return out


def parse_search_html(html: str, domain: str) -> SearchResult:
    text = flight_text(html)
    base = f"https://{domain}"
    return SearchResult(
        items=extract_items(text, base),
        pagination=extract_pagination(text),
        catalogs=extract_catalogs(text),
    )


# --------------------------------------------------------------------------- network
class VintedError(Exception):
    """Failure while talking to Vinted."""


class BlockedError(VintedError):
    """Vinted answered with an anti-bot challenge (HTTP 403/429)."""


class RateLimiter:
    """Process-wide pacing: at most one Vinted request per ``min_gap`` seconds (+ jitter)."""

    def __init__(self, min_gap: float, jitter: float = 0.25):
        self.min_gap = max(0.0, float(min_gap))
        self.jitter = jitter
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next_at:
                time.sleep(self._next_at - now)
            self._next_at = time.monotonic() + self.min_gap + random.uniform(0.0, self.min_gap * self.jitter)


def _session_has_cookies(session: Any) -> bool:
    try:
        if session.cookies.get_dict():
            return True
    except Exception:
        pass
    try:
        return len(session.cookies) > 0
    except Exception:
        return bool(session.headers.get("Cookie"))


class VintedClient:
    """Fetches Vinted catalog pages.

    Defence layers handled here:
    * Cloudflare JS challenge (HTTP 403 ``Cf-Mitigated: challenge``): a real installed browser
      (Chrome/Edge via Playwright, no download) solves it; its cookies + Chrome TLS fingerprint
      (curl_cffi) make the page load like a normal browser visit.
    * The solved cookie header is cached in memory and persisted through ``cookie_store`` so a
      restart does not need a new browser round-trip.
    * Requests are paced by a process-wide RateLimiter.
    """

    def __init__(
        self,
        min_gap: float | None = None,
        cookie: str | None = None,
        proxy: str | None = None,
        timeout: float | None = None,
        cookie_store: Any = None,
        bootstrap: bool | None = None,
    ):
        self.limiter = RateLimiter(config.MIN_REQUEST_GAP if min_gap is None else min_gap)
        self._cookie_env = config.VINTED_COOKIE if cookie is None else cookie
        self._proxy = config.PROXY_URL if proxy is None else proxy
        self._timeout = config.VINTED_TIMEOUT if timeout is None else timeout
        self.cookie_store = cookie_store
        self.bootstrap_enabled = config.BROWSER_BOOTSTRAP if bootstrap is None else bootstrap
        self._sessions: dict[str, Any] = {}
        self._cookies: dict[str, str] = {}
        self._lock = threading.Lock()
        self._boot_lock = threading.Lock()

    # -- cookie state
    def _get_cookie(self, domain: str) -> str | None:
        with self._lock:
            header = self._cookies.get(domain)
        if header:
            return header
        if self.cookie_store is not None:
            try:
                header = self.cookie_store.get_cookie(domain)
            except Exception:
                header = None
            if header:
                with self._lock:
                    self._cookies[domain] = header
                return header
        return self._cookie_env or None

    def _set_cookie(self, domain: str, header: str) -> None:
        with self._lock:
            self._cookies[domain] = header
        if self.cookie_store is not None:
            try:
                self.cookie_store.save_cookie(domain, header)
            except Exception as exc:
                log.warning("Could not persist Vinted cookies: %s", exc)

    def _drop_cookie(self, domain: str) -> None:
        with self._lock:
            self._cookies.pop(domain, None)
        if self.cookie_store is not None:
            try:
                self.cookie_store.clear_cookie(domain)
            except Exception:
                pass

    # -- session handling
    def _build_session(self) -> Any:
        if _IMPERSONATE:
            s = http_client.Session(impersonate=_IMPERSONATE)
        else:
            s = http_client.Session()
        s.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
                "Upgrade-Insecure-Requests": "1",
            }
        )
        if self._proxy:
            s.proxies.update({"http": self._proxy, "https": self._proxy})
        return s

    def reset(self, domain: str | None = None) -> None:
        """Forget sessions (and optionally the cached cookie) for one or all domains."""
        with self._lock:
            if domain is None:
                self._sessions.clear()
            else:
                self._sessions.pop(domain, None)

    def _session(self, domain: str) -> Any:
        with self._lock:
            s = self._sessions.get(domain)
            if s is None:
                s = self._build_session()
                self._sessions[domain] = s
            return s

    def _get(self, session: Any, url: str, params: dict[str, Any] | None = None) -> Any:
        self.limiter.wait()
        try:
            return session.get(url, params=params, timeout=self._timeout)
        except Exception as exc:
            raise VintedError(f"network error: {exc.__class__.__name__}: {exc}") from exc

    # -- Cloudflare challenge handling
    def bootstrap(self, domain: str) -> bool:
        """Solve Cloudflare's challenge in a real browser and cache the resulting cookies."""
        if not self.bootstrap_enabled:
            return False
        with self._boot_lock:
            try:
                res = browser_cookies.grab_cookies(
                    domain,
                    headless=config.BROWSER_HEADLESS,
                    timeout=config.BROWSER_BOOTSTRAP_TIMEOUT,
                )
            except Exception as exc:
                log.warning("Cookie bootstrap crashed: %s", exc)
                return False
            if not res or not res.get("cookie_header"):
                return False
            self._set_cookie(domain, res["cookie_header"])
            self.reset(domain)
            log.info("Cloudflare challenge solved in browser — fresh cookies stored for %s", domain)
            return True

    def _warm_up(self, domain: str, session: Any) -> None:
        """Legacy path (no browser bootstrap): plain GET / to pick up anonymous cookies."""
        r = self._get(session, f"https://{domain}/")
        if r.status_code in (403, 429):
            raise BlockedError(f"Vinted challenge on {domain} (HTTP {r.status_code})")
        if r.status_code >= 400:
            raise VintedError(f"Vinted home page returned HTTP {r.status_code}")

    def search(self, domain: str, params: dict[str, Any]) -> SearchResult:
        # Browser bootstrap for domains that have never had cookies (challenge is already active).
        first = self._get_cookie(domain)
        if not first and self.bootstrap_enabled:
            self.bootstrap(domain)

        for attempt in (1, 2):
            session = self._session(domain)
            header = self._get_cookie(domain)
            if header:
                session.headers["Cookie"] = header
            elif not _session_has_cookies(session):
                self._warm_up(domain, session)

            r = self._get(session, f"https://{domain}/catalog", params=params)
            if r.status_code == 200:
                return parse_search_html(r.text, domain)
            if r.status_code in (403, 429):
                # Stale/missing clearance: drop it, solve the challenge in a browser, retry once.
                self._drop_cookie(domain)
                self.reset(domain)
                if attempt == 1 and self.bootstrap(domain):
                    continue
                raise BlockedError(f"Vinted challenge on {domain} (HTTP {r.status_code})")
            raise VintedError(f"Vinted catalog returned HTTP {r.status_code}")
        raise BlockedError(f"Vinted challenge on {domain}")
