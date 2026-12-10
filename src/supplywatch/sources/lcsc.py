"""LCSC stock and pricing through the public website API.

This is not an officially supported integration: it uses the same JSON endpoints as LCSC's web shop.
It is therefore opt-in, paced conservatively, identifies itself as SupplyWatch, and does not try to bypass
bot protection or access controls. If LCSC blocks or changes the endpoints, the source fails without affecting
the official API sources.
"""

from __future__ import annotations

import re
import time

import httpx

from .. import config
from ..db import norm_mpn
from .distributors import _num, _price

ENDPOINT = "https://wmsc.lcsc.com/ftps/wm"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)

_CURRENCY = {
    "$": "USD",
    "US$": "USD",
    "€": "EUR",
    "£": "GBP",
    "A$": "AUD",
    "C$": "CAD",
    "HK$": "HKD",
    "JP¥": "JPY",
    "S$": "SGD",
}

_ALIASES = {
    "texas": {"ti", "texas", "instruments"},
    "stmicroelectronics": {"st", "stmicro", "stmicroelectronics"},
    "microchip": {"microchip", "atmel"},
    "onsemi": {"on", "onsemi", "fairchild"},
    "analog": {"adi", "analog", "linear"},
    "infineon": {"infineon", "ir"},
}


def _words(v: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (v or "").lower()))


def _same_mfr(wanted: str, got: str) -> bool:
    if not wanted or not got:
        return True
    a, b = _words(wanted), _words(got)
    if a & b:
        return True
    for root, aliases in _ALIASES.items():
        if (root in a or a & aliases) and (root in b or b & aliases):
            return True
    return False


def _htmlish(v) -> str:
    return re.sub(r"<[^>]+>", "", str(v or "")).strip()


def _warehouse(p: dict) -> str:
    places = []
    for key, label in (("stockSz", "Shenzhen"), ("stockJs", "Jiangsu"), ("wmStockHk", "Hong Kong")):
        qty = _num(p.get(key))
        if qty:
            places.append(f"{label} ({qty:,})")
    return " · ".join(places)


class LCSC:
    MIN_INTERVAL = 1.1  # courtesy pacing for an unofficial website endpoint

    def __init__(self, client: httpx.Client | None = None, sleep=time.sleep):
        self.c = client or httpx.Client(timeout=TIMEOUT)
        self._sleep = sleep
        self._last = 0.0

    @staticmethod
    def enabled() -> bool:
        return bool(config.settings.lcsc_scrape_enabled)

    def _post(self, path: str, body: dict) -> dict:
        cfg = config.settings
        wait = self.MIN_INTERVAL - (time.time() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = time.time()
        r = self.c.post(
            ENDPOINT + path,
            json=body,
            headers={
                "Accept": "application/json",
                "Cookie": f"currencyCode={cfg.currency.upper()}",
                "User-Agent": "SupplyWatch/1.0 (internal procurement; low-volume part lookup)",
            },
        )
        if r.status_code in (401, 403, 429):
            raise RuntimeError(
                f"LCSC refused or rate-limited the request ({r.status_code}); leaving the source disabled for this run"
            )
        if r.status_code != 200:
            raise RuntimeError(f"LCSC HTTP {r.status_code}: {r.text[:200]}")
        j = r.json() or {}
        if j.get("code") != 200:
            raise RuntimeError(f"LCSC API error {j.get('code')}: {str(j.get('msg'))[:200]}")
        return j.get("result") or {}

    @staticmethod
    def _exact(products: list[dict], mpn: str) -> list[dict]:
        key = norm_mpn(mpn)
        return [p for p in products if norm_mpn(p.get("productModel", "")) == key]

    @staticmethod
    def _pick(products: list[dict], mpn: str, mfr: str) -> dict | None:
        exact = LCSC._exact(products, mpn)
        if not exact:
            return None
        if mfr:
            hits = [p for p in exact if _same_mfr(mfr, p.get("brandNameEn") or "")]
            # Manufacturer names in the BOM and at LCSC often differ; unlike brokers, however, LCSC also
            # carries look-alike second-source brands, so do not fall back to a different manufacturer.
            return hits[0] if hits else None
        return exact[0]

    def lookup(self, mpn: str, mfr: str = "") -> dict | None:
        result = self._post("/search/v3/global", {"keyword": mpn})
        products = result.get("exactMatchResult") or []
        prod = self._pick(products, mpn, mfr)
        if not prod and not self._exact(products, mpn):
            result = self._post("/search/third", {"keyword": mpn, "currentPage": 1, "pageSize": 10})
            prod = self._pick(result.get("productList") or [], mpn, mfr)
        return self.normalise(prod) if prod else None

    @staticmethod
    def normalise(p: dict) -> dict:
        prices = []
        for x in p.get("productPriceList") or []:
            cur = _CURRENCY.get(str(x.get("currencySymbol") or "").strip(), str(x.get("currencySymbol") or ""))
            price = _price(x.get("currencyPrice", x.get("productPrice")))
            if price is not None:
                prices.append(
                    {"qty": _num(x.get("ladder")), "price": price, "currency": cur or config.settings.currency}
                )
        prices.sort(key=lambda x: x["qty"] or 0)
        code = p.get("productCode") or ""
        notes = []
        if p.get("isPreSale"):
            notes.append("pre-sale")
        if p.get("isNotOverstock"):
            notes.append("not overstocked")
        cycle = str(p.get("productCycle") or "")
        lifecycle = "Active" if cycle.lower() in ("normal", "active") else cycle
        stock = _num(p.get("stockNumber"))
        if stock is None:
            stock = sum(_num(p.get(k)) or 0 for k in ("stockSz", "stockJs", "wmStockHk")) or None
        return {
            "mpn": p.get("productModel") or "",
            "manufacturer": _htmlish(p.get("brandNameEn")),
            "description": _htmlish(p.get("productIntroEn") or p.get("productNameEn")),
            "lead_days": None,
            "lifecycle": lifecycle if lifecycle != "normal" else "Active",
            "coo": "",
            "rohs": "RoHS compliant" if p.get("isRohsCert") or p.get("isEnvironment") else "",
            "reach": "",
            "hts": "",
            "eccn": p.get("eccn") or "",
            "datasheet": p.get("pdfUrl") or "",
            "offers": [
                {
                    "source": "lcsc",
                    "seller": "LCSC",
                    "authorized": None,
                    "seller_country": "CN",
                    "sku": code,
                    "stock": stock,
                    "stock_note": "; ".join(notes),
                    "moq": _num(p.get("minBuyNumber")),
                    "packaging": p.get("productArrange") or p.get("minPacketUnit") or "",
                    "lead_days": None,
                    "prices": prices,
                    "url": p.get("url") or (f"https://www.lcsc.com/product-detail/{code}.html" if code else ""),
                    "warehouse": _warehouse(p),
                }
            ],
        }

    def lookup_many(self, items: list[tuple[str, str]], log: list) -> dict[str, dict | None]:
        out = {}
        for mpn, mfr in items:
            out[norm_mpn(mpn)] = self.lookup(mpn, mfr)
        log.append(f"lcsc: found {sum(1 for v in out.values() if v)}/{len(items)}")
        return out
