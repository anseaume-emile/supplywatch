"""STMicroelectronics' public eStore product pages.

This is not an official ST API. It reads only orderable product pages served to anonymous visitors,
uses predictable product URLs rather than the robots-disallowed catalogue search, paces requests,
identifies itself as SupplyWatch, and does not attempt to bypass access controls.
"""

from __future__ import annotations

import json
import re
import time
from html import unescape
from typing import Any
from urllib.parse import quote

import httpx

from .. import config
from ..db import norm_mpn
from .distributors import _price
from .lcsc import _same_mfr

BASE = "https://estore.st.com"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def _jsonld(html: str) -> dict[str, Any]:
    for m in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "Product":
                return item
    return {}


def _offer(product: dict[str, Any]) -> dict[str, Any]:
    offers = product.get("offers")
    if isinstance(offers, dict):
        return offers
    if isinstance(offers, list):
        return next((o for o in offers if isinstance(o, dict)), {})
    return {}


def _qty(v) -> int:
    try:
        return max(1, int(float(str(v).replace(",", ""))))
    except (TypeError, ValueError):
        return 1


def _stock(html: str, availability: str) -> tuple[int | None, str]:
    state = availability.rsplit("/", 1)[-1]
    if not state:
        if re.search(r'<div\s+class="stock\s+available"', html, re.I):
            state = "InStock"
        elif re.search(r'<div\s+class="stock\s+unavailable"', html, re.I):
            state = "OutOfStock"
    if state == "InStock":
        return None, "in stock; exact ST inventory is not shown on the public page"
    if state == "LimitedAvailability":
        return None, "limited availability; exact ST inventory is not shown on the public page"
    if state == "OutOfStock":
        return 0, "out of stock"
    if state in ("PreOrder", "BackOrder"):
        return 0, state.replace("Order", " order").lower()
    return None, ""


def _prices(html: str, currency: str, fallback_price) -> list[dict]:
    prices = []
    for m in re.finditer(r"var\s+tierPrices\s*=\s*(\[.*?\]);", html, re.S | re.I):
        try:
            rows = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if rows:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                price = _price(row.get("price") or row.get("website_price"))
                if price is not None and price > 0:
                    prices.append({"qty": _qty(row.get("price_qty")), "price": price, "currency": currency})
            break
    if not prices:
        price = _price(fallback_price)
        if price is not None and price > 0:
            prices.append({"qty": 1, "price": price, "currency": currency})
    dedup = {(p["qty"], p["price"]): p for p in prices}
    return sorted(dedup.values(), key=lambda x: x["qty"])


def _datasheet(html: str) -> str:
    m = re.search(r'href="(https://www\.st\.com/resource/en/datasheet/[^"]+)"', html, re.I)
    return unescape(m.group(1)) if m else ""


class STStore:
    MIN_INTERVAL = 1.1  # conservative pacing for a low-volume internal lookup

    def __init__(self, client: httpx.Client | None = None, sleep=time.sleep):
        self.c = client or httpx.Client(timeout=TIMEOUT)
        self._sleep = sleep
        self._last = 0.0

    @staticmethod
    def enabled() -> bool:
        return bool(config.settings.st_store_scrape_enabled)

    def _get(self, mpn: str) -> httpx.Response:
        wait = self.MIN_INTERVAL - (time.time() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = time.time()
        url = f"{BASE}/en/{quote(mpn.lower(), safe='')}-cpn.html"
        return self.c.get(url, headers={"User-Agent": "SupplyWatch/1.0 (internal procurement; low-volume part lookup)"})

    def lookup(self, mpn: str, mfr: str = "") -> dict | None:
        if mfr and not _same_mfr(mfr, "STMicroelectronics"):
            return None
        r = self._get(mpn)
        if r.status_code == 404:
            return None
        if r.status_code in (401, 403, 429):
            raise RuntimeError(f"ST eStore refused or rate-limited the product-page request ({r.status_code})")
        if r.status_code != 200:
            raise RuntimeError(f"ST eStore HTTP {r.status_code}: {r.text[:200]}")

        product = _jsonld(r.text)
        if norm_mpn(product.get("mpn") or product.get("sku") or "") != norm_mpn(mpn):
            return None
        offer_data = _offer(product)
        currency = offer_data.get("priceCurrency") or "USD"
        brand_obj = product.get("brand")
        brand = brand_obj if isinstance(brand_obj, dict) else {}
        stock, stock_note = _stock(r.text, offer_data.get("availability") or "")
        return {
            "mpn": product.get("mpn") or product.get("sku") or mpn,
            "manufacturer": brand.get("name") or "STMicroelectronics",
            "description": product.get("description") or "",
            "lead_days": None,
            "lifecycle": "",
            "coo": "",
            "rohs": "",
            "reach": "",
            "hts": "",
            "eccn": "",
            "datasheet": _datasheet(r.text),
            "offers": [
                {
                    "source": "st",
                    "seller": "STMicroelectronics",
                    "authorized": True,
                    "seller_country": "",
                    "sku": offer_data.get("sku") or product.get("sku") or mpn,
                    "stock": stock,
                    "stock_note": stock_note,
                    "moq": 1,
                    "packaging": "",
                    "lead_days": None,
                    "prices": _prices(r.text, currency, offer_data.get("price")),
                    "url": offer_data.get("url") or str(r.url),
                    "warehouse": "ST eStore",
                }
            ],
        }

    def lookup_many(self, items: list[tuple[str, str]], log: list) -> dict[str, dict | None]:
        out = {}
        for mpn, mfr in items:
            out[norm_mpn(mpn)] = self.lookup(mpn, mfr)
        log.append(f"st: found {sum(1 for v in out.values() if v)}/{len(items)}")
        return out
