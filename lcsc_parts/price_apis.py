from __future__ import annotations

import urllib.parse

from .supplier_parts import FARNELL_STORE, SupplierError, _request

FARNELL_CURRENCY = "GBP"


def _find(node, key: str):
    if isinstance(node, dict):
        if node.get(key):
            return node[key]
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            found = _find(item, key)
            if found:
                return found
    return None


def _checked(result, supplier: str):
    if not isinstance(result, dict):
        raise SupplierError("Unexpected response")
    if result.get("success") is False or result.get("successful") is False:
        message = str(result.get("message") or "request rejected")[:200]
        raise SupplierError(f"{supplier}: {message}")
    return result


def farnell_pricing(number: str, key: str) -> dict:
    url = "https://api.element14.com/catalog/products?" + urllib.parse.urlencode({
        "term": "id:" + number, "storeInfo.id": FARNELL_STORE, "callInfo.apiKey": key,
        "callInfo.responseDataFormat": "JSON", "resultsSettings.responseGroup": "medium",
    })
    for part in _find(_checked(_request(url), "Farnell"), "products") or []:
        if isinstance(part, dict) and str(part.get("sku", "")).casefold() == number.casefold():
            prices = part.get("prices") or []
            if isinstance(prices, dict):
                prices = [prices]
            return {"tiers": [{"quantity": row.get("from"), "price": row.get("cost")}
                              for row in prices if isinstance(row, dict)],
                    "min_order": part.get("translatedMinimumOrderQuality"),
                    "order_multiple": part.get("orderMultiples")}
    return {}
