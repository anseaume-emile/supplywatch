"""TME (Transfer Multisort Elektronik) API v2.

Create a token and secret at developers.tme.eu. The API uses OAuth2 client credentials;
product search returns the TME symbol and catalogue data, and products/data returns stock and prices.
"""

from __future__ import annotations

import time
from urllib.parse import quote

import httpx

from .. import config
from ..db import norm_mpn
from .distributors import _num, _price

BASE = "https://api.tme.eu"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def _flatten(params: dict) -> list[tuple[str, str]]:
    """Encode nested values the way the TME API expects them (PHP-style brackets)."""
    out: list[tuple[str, str]] = []
    for key, value in params.items():
        if isinstance(value, dict):
            for k, v in value.items():
                out.append((f"{key}[{k}]", str(v)))
        elif isinstance(value, (list, tuple)):
            for i, v in enumerate(value):
                out.append((f"{key}[{i}]", str(v)))
        elif value is not None:
            out.append((key, str(value)))
    return out


def _status(statuses) -> str:
    vals = {str(x).upper() for x in statuses or []}
    if "AVAILABLE_WHILE_STOCKS_LAST" in vals:
        return "EOL"
    if vals & {"INVALID", "PRODUCT_BLOCKED", "NOT_IN_OFFER"}:
        return "Discontinued"
    return "Active" if vals else ""


class TME:
    MIN_INTERVAL = 0.25  # be conservative; TME does not publish one simple rate limit for private tokens

    def __init__(self, client: httpx.Client | None = None, sleep=time.sleep):
        self.c = client or httpx.Client(timeout=TIMEOUT)
        self._sleep = sleep
        self._last = 0.0
        self._tok, self._exp = None, 0.0

    @staticmethod
    def enabled() -> bool:
        cfg = config.settings
        return bool(cfg.tme_api_token and cfg.tme_api_secret)

    def _throttle(self):
        wait = self.MIN_INTERVAL - (time.time() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = time.time()

    def _token(self) -> str:
        if self._tok and self._exp > time.time() + 30:
            return self._tok
        cfg = config.settings
        self._throttle()
        r = self.c.post(
            f"{BASE}/auth/token",
            auth=(cfg.tme_api_token, cfg.tme_api_secret),
            data={"grant_type": "client_credentials"},
            headers={"Accept": "application/json"},
        )
        if r.status_code in (401, 403):
            raise RuntimeError(f"TME refused the API credentials ({r.status_code}): {r.text[:200]}")
        r.raise_for_status()
        j = r.json() or {}
        self._tok = j["access_token"]
        self._exp = time.time() + int(j.get("expires_in", 600))
        return self._tok

    def _get(self, path: str, params: dict) -> dict:
        cfg = config.settings
        self._throttle()
        r = self.c.get(
            f"{BASE}/{path}",
            params=_flatten(params),
            headers={
                "Authorization": f"Bearer {self._token()}",
                "Accept": "application/json",
                "Accept-Language": cfg.tme_language,
            },
        )
        if r.status_code in (401, 403):
            raise RuntimeError(f"TME refused the request ({r.status_code}): {r.text[:200]}")
        if r.status_code == 404:
            return {}
        r.raise_for_status()
        return r.json() or {}

    @staticmethod
    def _mpns(product: dict) -> list[str]:
        vals = product.get("manufacturer_symbols") or product.get("manufacturerSymbols") or []
        if isinstance(vals, str):
            vals = [vals]
        one = product.get("manufacturer_symbol") or product.get("manufacturerSymbol")
        return [str(x) for x in ([*vals, one] if one else vals) if x]

    @staticmethod
    def _pick(products: list[dict], mpn: str, mfr: str) -> dict | None:
        key = norm_mpn(mpn)
        exact = [p for p in products if key in {norm_mpn(x) for x in TME._mpns(p)}]
        if not exact:
            exact = [p for p in products if norm_mpn(p.get("symbol", "")) == key]
        if not exact:
            return None
        if mfr:
            first = mfr.lower().split()[0]
            return next(
                (p for p in exact if first in ((p.get("manufacturer") or {}).get("name") or "").lower()),
                None,
            )
        return exact[0]

    @staticmethod
    def _url(symbol: str) -> str:
        cfg = config.settings
        return f"https://www.tme.eu/{cfg.country.lower()}/{cfg.tme_language.lower()}/details/{quote(symbol, safe='')}/"

    def lookup(self, mpn: str, mfr: str = "") -> dict | None:
        cfg = config.settings
        search = self._get(
            "products/search",
            {
                "country": cfg.country.upper(),
                "phrase": mpn,
                "sort": {"property": "ACCURACY", "direction": "desc"},
                "scope": ["products"],
            },
        )
        products = (((search.get("data") or {}).get("products") or {}).get("elements")) or []
        prod = self._pick(products, mpn, mfr)
        if not prod:
            return None
        symbol = prod.get("symbol") or ""
        pdata = {}
        if symbol:
            data = self._get(
                "products/data",
                {
                    "country": cfg.country.upper(),
                    "currency": cfg.currency.upper(),
                    "scope": ["prices", "stock"],
                    "symbols": [symbol],
                },
            )
            elements = (data.get("data") or {}).get("elements") or []
            pdata = elements[0] if elements else {}

        price_data = pdata.get("prices") or {}
        currency = price_data.get("currency") or cfg.currency
        prices = sorted(
            (
                {"qty": _num(p.get("amount")), "price": _price(p.get("price")), "currency": currency}
                for p in price_data.get("elements") or []
                if _price(p.get("price")) is not None
            ),
            key=lambda x: x["qty"] or 0,
        )
        stock = _num(pdata.get("stock_quantity", pdata.get("stockQuantity")))
        manufacturer = (prod.get("manufacturer") or {}).get("name") or ""
        mpns = self._mpns(prod)
        canonical = next((x for x in mpns if norm_mpn(x) == norm_mpn(mpn)), mpns[0] if mpns else mpn)
        return {
            "mpn": canonical,
            "manufacturer": manufacturer,
            "description": prod.get("description") or "",
            "lead_days": None,
            "lifecycle": _status(prod.get("product_status") or prod.get("productStatus") or []),
            "coo": "",
            "rohs": "",
            "reach": "",
            "hts": "",
            "eccn": "",
            "datasheet": "",
            "offers": [
                {
                    "source": "tme",
                    "seller": "TME",
                    "authorized": True,
                    "sku": symbol,
                    "stock": stock,
                    "moq": None,
                    "packaging": "",
                    "lead_days": None,
                    "prices": prices,
                    "url": self._url(symbol) if symbol else "",
                }
            ],
        }

    def lookup_many(self, items: list[tuple[str, str]], log: list) -> dict[str, dict | None]:
        out = {}
        for mpn, mfr in items:
            out[norm_mpn(mpn)] = self.lookup(mpn, mfr)
        log.append(f"tme: found {sum(1 for v in out.values() if v)}/{len(items)}")
        return out
