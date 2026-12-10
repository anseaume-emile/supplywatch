"""Texas Instruments' public web store product pages.

This is not an official TI API. It reads only the public product-page HTML that TI serves to
anonymous visitors, honours TI's robots.txt crawl delay, identifies itself as SupplyWatch, and
does not attempt to bypass the login or bot protection around exact inventory quantities.
"""

from __future__ import annotations

import json
import re
import time
from html import unescape
from typing import Any
from urllib.parse import unquote, urlencode

import httpx

from .. import config
from ..db import norm_mpn
from .distributors import _num, _price
from .lcsc import _same_mfr

BASE = "https://www.ti.com"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def _jsonld(html: str) -> dict[str, Any]:
    for m in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Product":
            return data
    return {}


def _first_tag_text(html: str, tag: str) -> str:
    m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", html, re.S | re.I)
    return re.sub(r"<[^>]+>", " ", unescape(m.group(1))).strip() if m else ""


def _lifecycle(html: str) -> str:
    m = re.search(r"<ti-product-status\b[^>]*>.*?<a\b[^>]*>(.*?)</a>.*?</ti-product-status>", html, re.S | re.I)
    if not m:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", unescape(m.group(1)))).strip()


def _prices(html: str, currency: str, fallback_price) -> list[dict]:
    """Read the first (the orderable part's own) pricing table; additional-carrier tables come later."""
    section = re.search(r'class="[^"]*ti_ocb-pricing-table[\s\S]*?</table>', html, re.I)
    prices = []
    if section:
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", section.group(0), re.S | re.I):
            qtys = re.findall(r'class="js-range"[^>]*data-value="([\d.]+)"', row)
            vals = re.findall(r'class="js-price-item"[^>]*data-value="([\d.]+)"', row)
            if qtys and vals:
                price = _price(vals[-1])
                if price is not None:
                    prices.append({"qty": _num(qtys[0]) or 1, "price": price, "currency": currency})
    if not prices:
        price = _price(fallback_price)
        if price is not None:
            prices.append({"qty": 1, "price": price, "currency": currency})
    # The page repeats the same table for phone and desktop; the first section already has each row once.
    dedup = {(p["qty"], p["price"]): p for p in prices}
    return sorted(dedup.values(), key=lambda x: x["qty"])


def _stock(availability: str) -> tuple[int | None, str]:
    state = availability.rsplit("/", 1)[-1]
    if state == "InStock":
        return None, "in stock; exact TI inventory requires a myTI login"
    if state == "LimitedAvailability":
        return None, "limited availability; exact TI inventory requires a myTI login"
    if state == "OutOfStock":
        return 0, "out of stock"
    if state in ("PreOrder", "BackOrder"):
        return 0, state.replace("Order", " order").lower()
    return None, "availability unknown; log in to myTI to check availability"


class TIStore:
    MIN_INTERVAL = 1.1  # TI robots.txt asks for a one-second crawl delay

    def __init__(self, client: httpx.Client | None = None, sleep=time.sleep):
        self.c = client or httpx.Client(timeout=TIMEOUT, follow_redirects=False)
        self._sleep = sleep
        self._last = 0.0

    @staticmethod
    def enabled() -> bool:
        return bool(config.settings.ti_store_scrape_enabled)

    def _get(self, mpn: str) -> httpx.Response:
        wait = self.MIN_INTERVAL - (time.time() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = time.time()
        url = f"{BASE}/store/ti/en/p/product/"
        params = {"p": mpn}
        headers = {"User-Agent": "SupplyWatch/1.0 (internal procurement; low-volume part lookup)"}
        for _ in range(5):
            r = self.c.get(url, params=params, headers=headers)
            if not r.is_redirect:
                return r
            loc = r.headers.get("location") or ""
            if not loc:
                return r
            url = str(r.url.join(loc))
            params = None
        return r

    def lookup(self, mpn: str, mfr: str = "") -> dict | None:
        if mfr and not _same_mfr(mfr, "Texas Instruments"):
            return None
        r = self._get(mpn)
        if r.status_code == 404:
            if not mfr:
                return None
            # The BOM identifies TI as the manufacturer even when its public store
            # no longer resolves the part. Keep that sourcing route visible without
            # claiming a verified listing, price, or inventory quantity.
            return {
                "mpn": mpn,
                "manufacturer": "Texas Instruments",
                "offers": [
                    {
                        "source": "ti",
                        "seller": "Texas Instruments",
                        "authorized": True,
                        "seller_country": "US",
                        "sku": mpn,
                        "stock": None,
                        "stock_note": "Availability unknown; log in to myTI to check availability.",
                        "prices": [],
                        "url": f"{BASE}/store/ti/en/p/product/?{urlencode({'p': mpn})}",
                    }
                ],
            }
        if r.status_code in (401, 403, 429):
            raise RuntimeError(f"TI refused or rate-limited the product-page request ({r.status_code})")
        if r.status_code != 200:
            raise RuntimeError(f"TI HTTP {r.status_code}: {r.text[:200]}")

        final = str(r.url)
        m = re.search(r"/product/([^/]+)/part-details/([^?#]+)", final)
        if not m:
            return None
        opn = unquote(m.group(2))
        if norm_mpn(opn) != norm_mpn(mpn):
            return None

        html = r.text
        product = _jsonld(html)
        if product.get("mpn") and norm_mpn(product.get("mpn", "")) != norm_mpn(mpn):
            return None
        offers = product.get("offers")
        offer_data = offers if isinstance(offers, dict) else {}
        currency = offer_data.get("priceCurrency") or "USD"
        stock, stock_note = _stock(offer_data.get("availability") or "")
        datasheet = ""
        dm = re.search(r'href="(https://www\.ti\.com/document-viewer/[^"]+)"', html)
        if dm:
            datasheet = unescape(dm.group(1))
        return {
            "mpn": product.get("mpn") or opn,
            "manufacturer": product.get("brand") or "Texas Instruments",
            "description": product.get("description") or _first_tag_text(html, "h1"),
            "lead_days": None,
            "lifecycle": _lifecycle(html),
            "coo": "",
            "rohs": "",
            "reach": "",
            "hts": "",
            "eccn": "",
            "datasheet": datasheet,
            "offers": [
                {
                    "source": "ti",
                    "seller": "Texas Instruments",
                    "authorized": True,
                    "seller_country": "US",
                    "sku": product.get("sku") or opn,
                    "stock": stock,
                    "stock_note": stock_note,
                    "moq": 1,
                    "packaging": "",
                    "lead_days": None,
                    "prices": _prices(html, currency, offer_data.get("price")),
                    "url": final,
                    "warehouse": "TI web store",
                }
            ],
        }

    def lookup_many(self, items: list[tuple[str, str]], log: list) -> dict[str, dict | None]:
        out = {}
        for mpn, mfr in items:
            out[norm_mpn(mpn)] = self.lookup(mpn, mfr)
        log.append(f"ti: found {sum(1 for v in out.values() if v)}/{len(items)}")
        return out
