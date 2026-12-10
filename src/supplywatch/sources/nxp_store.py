"""NXP's public product/store pages.

NXP exposes orderable-part prices and schema.org availability in the public product-page JSON-LD.
The connector uses only product pages allowed by robots.txt, paces requests, and does not use NXP's
blocked search endpoint or attempt to access restricted inventory systems.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from .. import config
from ..db import norm_mpn
from .distributors import _price
from .lcsc import _same_mfr

BASE = "https://www.nxp.com"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
UA = "SupplyWatch/1.0 (internal procurement) python-httpx"


def _graph(html: str) -> list[dict[str, Any]]:
    for m in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("@graph"), list):
            return [x for x in data["@graph"] if isinstance(x, dict)]
        if isinstance(data, dict) and data.get("@type") == "Product":
            return [data]
    return []


def _product(html: str) -> dict[str, Any]:
    return next((x for x in _graph(html) if x.get("@type") == "Product"), {})


def _datasheet(node) -> str:
    if isinstance(node, dict):
        name = str(node.get("name") or "").lower()
        url = str(node.get("url") or "")
        if node.get("@type") == "DigitalDocument" and "data sheet" in name and url:
            return url
        for v in node.values():
            r = _datasheet(v)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _datasheet(v)
            if r:
                return r
    return ""


def _stock(availability: str) -> tuple[int | None, str]:
    state = availability.rsplit("/", 1)[-1]
    if state == "InStock":
        return None, "in stock; exact NXP inventory is not shown on the public page"
    if state == "LimitedAvailability":
        return None, "limited availability; exact NXP inventory is not shown on the public page"
    if state == "OutOfStock":
        return 0, "out of stock"
    if state in ("BackOrder", "PreOrder"):
        return 0, state.replace("Order", " order").lower()
    return None, ""


def _query_part(mpn: str) -> str:
    # NXP's resolver accepts the orderable root but not the reel/version suffix after comma or slash.
    return re.split(r"[/,]", mpn, maxsplit=1)[0]


class NXPStore:
    MIN_INTERVAL = 1.1

    def __init__(self, client: httpx.Client | None = None, sleep=time.sleep):
        self.c = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
        self._sleep = sleep
        self._last = 0.0

    @staticmethod
    def enabled() -> bool:
        return bool(config.settings.nxp_store_scrape_enabled)

    def _get(self, mpn: str) -> httpx.Response:
        wait = self.MIN_INTERVAL - (time.time() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = time.time()
        return self.c.get(f"{BASE}/products/:{_query_part(mpn)}", headers={"User-Agent": UA})

    def lookup(self, mpn: str, mfr: str = "") -> dict | None:
        if mfr and not _same_mfr(mfr, "NXP Semiconductors"):
            return None
        r = self._get(mpn)
        if r.status_code in (400, 404):
            return None
        if r.status_code in (401, 403, 429):
            raise RuntimeError(f"NXP refused or rate-limited the product-page request ({r.status_code})")
        if r.status_code != 200:
            raise RuntimeError(f"NXP HTTP {r.status_code}: {r.text[:200]}")

        product = _product(r.text)
        offers_obj = product.get("offers")
        offers = offers_obj if isinstance(offers_obj, list) else []
        key = norm_mpn(mpn)
        offer_data = next((o for o in offers if isinstance(o, dict) and norm_mpn(str(o.get("sku") or "")) == key), None)
        if not offer_data:
            return None
        currency = offer_data.get("priceCurrency") or "USD"
        price = _price(offer_data.get("price"))
        stock, stock_note = _stock(offer_data.get("availability") or "")
        return {
            "mpn": offer_data.get("sku") or mpn,
            "manufacturer": "NXP Semiconductors",
            "description": product.get("description") or product.get("name") or "",
            "lead_days": None,
            "lifecycle": "",
            "coo": "",
            "rohs": "",
            "reach": "",
            "hts": "",
            "eccn": "",
            "datasheet": _datasheet(product.get("hasPart")),
            "offers": [
                {
                    "source": "nxp",
                    "seller": "NXP Semiconductors",
                    "authorized": True,
                    "seller_country": "",
                    "sku": offer_data.get("sku") or mpn,
                    "stock": stock,
                    "stock_note": stock_note,
                    "moq": 1,
                    "packaging": "",
                    "lead_days": None,
                    "prices": ([{"qty": 1, "price": price, "currency": currency}] if price else []),
                    "url": offer_data.get("url") or str(r.url),
                    "warehouse": "NXP store",
                }
            ],
        }

    def lookup_many(self, items: list[tuple[str, str]], log: list) -> dict[str, dict | None]:
        out = {}
        for mpn, mfr in items:
            out[norm_mpn(mpn)] = self.lookup(mpn, mfr)
        log.append(f"nxp: found {sum(1 for v in out.values() if v)}/{len(items)}")
        return out
