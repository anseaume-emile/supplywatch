"""OEMSecrets Part Search API.

OEMSecrets is a distributor meta-aggregator: one part lookup can return offers from many
franchised distributors that are not covered by the direct APIs. Create an API key at
oemsecrets.com; the exact request quota depends on the plan.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from .. import config
from ..db import norm_mpn
from .distributors import _num, _price
from .lcsc import _same_mfr

ENDPOINT = "https://oemsecretsapi.com/partsearch"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
MAX_OFFERS = 100


def _int(v) -> int | None:
    n = _num(v)
    return int(n) if n is not None else None


def _distributor(row: dict[str, Any]) -> dict[str, Any]:
    v = row.get("distributor")
    return v if isinstance(v, dict) else {}


def _seller(row: dict[str, Any]) -> str:
    d = _distributor(row)
    return d.get("distributor_common_name") or d.get("distributor_name") or ""


def _authorized(row: dict[str, Any]) -> bool | None:
    v = str(row.get("distributor_authorisation_status") or row.get("distributor_authorization_status") or "").lower()
    if v in ("authorised", "authorized"):
        return True
    if v in ("unauthorised", "unauthorized", "not authorised", "not authorized"):
        return False
    return None


def _price_ladder(row: dict[str, Any]) -> list[dict]:
    """Choose the requested currency ladder, falling back to the source currency or any available ladder."""
    prices_obj = row.get("prices")
    all_prices = prices_obj if isinstance(prices_obj, dict) else {}
    cfgcur = config.settings.currency.upper()
    ladder, currency = [], ""
    for key in (cfgcur, cfgcur.lower()):
        if isinstance(all_prices.get(key), list) and all_prices[key]:
            ladder, currency = all_prices[key], cfgcur
            break
    if not ladder:
        source = str(row.get("source_currency") or "")
        if source and isinstance(all_prices.get(source), list):
            ladder, currency = all_prices[source], source.upper()
    if not ladder:
        for cur, rows in all_prices.items():
            if isinstance(rows, list) and rows:
                ladder, currency = rows, str(cur).upper()
                break
    out = []
    for p in ladder:
        if not isinstance(p, dict):
            continue
        price = _price(p.get("unit_price"))
        if price is None or price <= 0:
            continue
        out.append({"qty": _int(p.get("unit_break")) or 1, "price": price, "currency": currency or cfgcur})
    return sorted(out, key=lambda x: x["qty"])


def _lead_days(row: dict[str, Any]) -> int | None:
    weeks = _num(row.get("lead_time") or row.get("lead_time_weeks"))
    return int(weeks * 7) if weeks else None


def _lifecycle(v) -> str:
    s = str(v or "").strip()
    return "Active" if s.lower() in ("active", "normal", "production") else s


class OEMSecrets:
    MIN_INTERVAL = 1.0  # courteous default; account-specific limits can be much lower

    def __init__(self, client: httpx.Client | None = None, sleep=time.sleep):
        self.c = client or httpx.Client(timeout=TIMEOUT)
        self._sleep = sleep
        self._last = 0.0

    @staticmethod
    def enabled() -> bool:
        return bool(config.settings.oemsecrets_api_key)

    def _get(self, mpn: str) -> dict:
        cfg = config.settings
        wait = self.MIN_INTERVAL - (time.time() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._last = time.time()
        r = self.c.get(
            ENDPOINT,
            params={
                "apiKey": cfg.oemsecrets_api_key,
                "searchTerm": mpn,
                "currency": cfg.currency.upper(),
                "countryCode": cfg.country.upper(),
            },
            headers={"Accept": "application/json"},
        )
        if r.status_code == 401:
            raise RuntimeError("OEMSecrets rejected the API key or the request quota is exhausted (HTTP 401)")
        if r.status_code == 429:
            raise RuntimeError("OEMSecrets rate-limited the request (HTTP 429)")
        if r.status_code == 404:
            return {}
        if r.status_code != 200:
            raise RuntimeError(f"OEMSecrets HTTP {r.status_code}: {r.text[:200]}")
        return r.json() or {}

    @staticmethod
    def _rows(data: dict[str, Any], mpn: str, mfr: str) -> list[dict[str, Any]]:
        key = norm_mpn(mpn)
        rows = [r for r in data.get("stock") or [] if norm_mpn(r.get("part_number", "")) == key]
        if mfr:
            rows = [r for r in rows if _same_mfr(mfr, r.get("manufacturer") or "")]
        rows.sort(key=lambda r: (_authorized(r) is not True, -(_int(r.get("quantity_in_stock")) or 0), _seller(r)))
        return rows

    def lookup(self, mpn: str, mfr: str = "") -> dict | None:
        rows = self._rows(self._get(mpn), mpn, mfr)
        if not rows:
            return None

        offers = []
        seen = set()
        for row in rows:
            seller = _seller(row)
            if not seller:
                continue
            sku = str(row.get("sku") or row.get("source_part_number") or row.get("part_number") or "")
            key = (seller.lower(), sku.lower())
            if key in seen:
                continue
            seen.add(key)
            d = _distributor(row)
            offers.append(
                {
                    "source": "oemsecrets",
                    "seller": seller,
                    "authorized": _authorized(row),
                    "seller_country": d.get("distributor_country") or d.get("distributor_region") or "",
                    "sku": sku,
                    "stock": _int(row.get("quantity_in_stock")),
                    "moq": _int(row.get("moq") or row.get("minimum_order_quantity")),
                    "packaging": row.get("packaging") or "",
                    "lead_days": _lead_days(row),
                    "prices": _price_ladder(row),
                    "url": row.get("buy_now_url") or "",
                }
            )
            if len(offers) >= MAX_OFFERS:
                break

        first = rows[0]
        leads = sorted(x for x in (_lead_days(r) for r in rows) if x)
        rohs = None
        for r in rows:
            comp = r.get("compliance")
            if isinstance(comp, dict) and "rohs" in comp:
                rohs = comp.get("rohs")
                break
        return {
            "mpn": first.get("part_number") or mpn,
            "manufacturer": first.get("manufacturer") or "",
            "description": next((r.get("description") for r in rows if r.get("description")), ""),
            "lead_days": leads[0] if leads else None,
            "lifecycle": _lifecycle(next((r.get("life_cycle") for r in rows if r.get("life_cycle")), "")),
            "coo": "",
            "rohs": ("RoHS compliant" if rohs is True else "Not RoHS compliant" if rohs is False else str(rohs or "")),
            "reach": "",
            "hts": "",
            "eccn": "",
            "datasheet": next((r.get("datasheet_url") for r in rows if r.get("datasheet_url")), ""),
            "offers": offers,
        }

    def lookup_many(self, items: list[tuple[str, str]], log: list) -> dict[str, dict | None]:
        out = {}
        for mpn, mfr in items:
            out[norm_mpn(mpn)] = self.lookup(mpn, mfr)
        log.append(f"oemsecrets: found {sum(1 for v in out.values() if v)}/{len(items)}")
        return out
