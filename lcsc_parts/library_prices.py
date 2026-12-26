from __future__ import annotations

import http.client
import json
import re
import time
from decimal import Decimal
import urllib.parse
from .lcsc_web import lcsc_data
from .price_apis import FARNELL_CURRENCY, farnell_pricing
from .supplier_parts import farnell_number, DigiKeyClient, SupplierError, _request, mouser_number

PRICE_SUPPLIERS = ("LCSC", "JLCPCB", "Mouser", "DigiKey", "Farnell")


def parse_price(value) -> float:
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    text = re.sub(r"[^0-9.,-]", "", str(value)).strip(".,")
    last_dot, last_comma = text.rfind("."), text.rfind(",")
    decimal = "." if last_dot > last_comma else ","
    if (last_dot < 0 or last_comma < 0) and text.count(decimal) > 1:
        return float(text.replace(decimal, ""))
    thousands = "," if decimal == "." else "."
    return float(text.replace(thousands, "").replace(decimal, "."))


def _tiers(rows, quantity_key, price_key):
    tiers = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            qty = int(row[quantity_key])
            price = parse_price(row[price_key])
            if qty > 0 and 0 <= price < float("inf"):
                tiers.append({"quantity": qty, "price": price})
        except (KeyError, ValueError, TypeError):
            continue
    return sorted(tiers, key=lambda t: t["quantity"])


def _result(tiers, currency: str) -> dict:
    cleaned = _tiers(tiers, "quantity", "price")
    if not cleaned:
        raise SupplierError("No price returned")
    return {"currency": currency, "tiers": cleaned}


def _order_count(value):
    try:
        return max(1, int(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return 1


def _with_order_limits(price, minimum=None, multiple=None):
    price["min_order"] = _order_count(minimum)
    price["order_multiple"] = _order_count(multiple)
    return price


def lcsc_price(pid: str) -> dict:
    product, tiers = lcsc_data(pid)
    return _with_order_limits(_result(tiers, "USD"), product.get("minBuyNumber"), product.get("split"))


def jlcpcb_price(pid: str) -> dict:
    if not re.fullmatch(r"C\d{1,10}", pid):
        raise ValueError("Invalid JLCPCB part number")
    result = _request("https://cart.jlcpcb.com/shoppingCart/smtGood/getComponentDetail?" +
                      urllib.parse.urlencode({"componentCode": pid}))
    part = result.get("data") if isinstance(result, dict) else None
    if not isinstance(part, dict) or str(part.get("componentCode", "")).upper() != pid:
        raise SupplierError("JLCPCB part not found")
    if part.get("componentStatus") == "no":
        raise SupplierError("JLCPCB part is not listed")
    tiers = _tiers(part.get("prices"), "startNumber", "productPrice")
    if not tiers:
        raise SupplierError("No JLCPCB price returned")
    return _with_order_limits(
        {"currency": "USD", "tiers": tiers, "library_type": part.get("componentLibraryType", "")},
        part.get("minPurchaseNum"))


def farnell_price(number: str, settings) -> dict:
    data = farnell_pricing(number, settings.farnell_api_key)
    return _with_order_limits(_result(data.get("tiers"), FARNELL_CURRENCY),
                              data.get("min_order"), data.get("order_multiple"))


def mouser_price(number: str, key: str) -> dict:
    url = "https://api.mouser.com/api/v1/search/partnumber?" + urllib.parse.urlencode({"apiKey": key})
    body = json.dumps({"SearchByPartRequest": {"mouserPartNumber": number, "partSearchOptions": "None"}}).encode()
    result = _request(url, data=body, headers={"Content-Type": "application/json"})
    if not isinstance(result, dict) or result.get("Errors"):
        raise SupplierError("Mouser price request failed")
    for part in (result.get("SearchResults") or {}).get("Parts") or []:
        if str(part.get("MouserPartNumber", "")).casefold() == number.casefold():
            breaks = part.get("PriceBreaks") or []
            currencies = {str(b.get("Currency")).upper() for b in breaks if b.get("Currency")}
            if len(currencies) > 1:
                raise SupplierError("Inconsistent Mouser currencies")
            normalized = [{**b, "unit": b.get("RawPrice") if b.get("RawPrice") is not None else b.get("Price")}
                          for b in breaks if isinstance(b, dict)]
            tiers = _tiers(normalized, "Quantity", "unit")
            if tiers:
                return _with_order_limits({"currency": next(iter(currencies), "USD"), "tiers": tiers},
                                          part.get("Min"), part.get("Mult"))
    raise SupplierError("No matching Mouser price")


def digikey_price(number: str, client) -> dict:
    headers = client.headers()
    body = json.dumps({"Keywords": number, "Limit": 50}).encode()
    result = _request("https://api.digikey.com/products/v4/search/keyword", data=body, headers=headers)
    for product in (result.get("ExactMatches") or []) + (result.get("Products") or []):
        for variant in product.get("ProductVariations") or []:
            if str(variant.get("DigiKeyProductNumber", "")).casefold() == number.casefold():
                tiers = _tiers(variant.get("StandardPricing") or variant.get("MyPricing"), "BreakQuantity", "UnitPrice")
                if tiers:
                    return _with_order_limits({"currency": "USD", "tiers": tiers},
                                              variant.get("MinimumOrderQuantity"))
    raise SupplierError("No matching DigiKey price")


def _identity(pid: str, props: dict) -> tuple[str, str]:
    mpn, maker = props.get("mpn", "").strip(), props.get("manufacturer", "").strip()
    if not (mpn and maker):
        try:
            product = lcsc_data(pid)[0]
            mpn = mpn or str(product.get("productModel") or "").strip()
            maker = maker or str(product.get("brandNameEn") or "").strip()
        except ValueError:
            pass
    return mpn, maker


def _providers(settings, client, mpn: str, maker: str) -> tuple:
    return (
        ("Mouser", "mouser part number", settings.mouser_enabled and bool(settings.mouser_api_key),
         lambda: mouser_number(mpn, maker, settings.mouser_api_key),
         lambda number: mouser_price(number, settings.mouser_api_key)),
        ("DigiKey", "digikey part number", settings.digikey_enabled and bool(settings.digikey_client_id and settings.digikey_client_secret),
         lambda: client.number(mpn, maker), lambda number: digikey_price(number, client)),
        ("Farnell", "farnell part number", settings.farnell_enabled and bool(settings.farnell_api_key),
         lambda: farnell_number(mpn, maker, settings.farnell_api_key),
         lambda number: farnell_price(number, settings)),
    )


def _price_job(provider, props, entry, linked, part_errors, part_checks, errors, pid, mpn, maker):
    supplier, prop, enabled, resolve, fetch_price = provider
    number = props.get(prop, "").strip() or linked.get(supplier, "")
    if not enabled:
        part_errors[supplier] = "Disabled or API settings missing"
        if supplier in entry:
            entry[supplier]["stale"] = True
        return None
    part_checks[supplier] = time.strftime("%Y-%m-%d %H:%M:%S")
    if not number and mpn and maker:
        try:
            number = resolve()
        except (SupplierError, ValueError, TypeError, AttributeError) as exc:
            part_errors[supplier] = str(exc) if isinstance(exc, SupplierError) else "Lookup failed"
    if not number:
        part_errors.setdefault(supplier, "No exact match" if mpn and maker else "Manufacturer or MPN missing")
        errors.append(f"{pid}: {supplier}: {part_errors[supplier]}")
        if supplier in entry:
            entry[supplier]["stale"] = True
        return None
    linked[supplier] = number
    return lambda: fetch_price(number)


def _fetch_prices(pid, jobs, entry, part_errors, part_checks, errors, cancelled) -> None:
    for supplier, fetch in jobs:
        if cancelled():
            break
        try:
            checked = time.strftime("%Y-%m-%d %H:%M:%S")
            part_checks[supplier] = checked
            price = fetch()
            price["updated"] = checked
            price["stale"] = False
            entry[supplier] = price
        except (ValueError, TypeError, KeyError, AttributeError, SupplierError, OSError,
                http.client.HTTPException) as exc:
            if supplier in entry:
                entry[supplier]["stale"] = True
            part_errors[supplier] = str(exc) if isinstance(exc, (SupplierError, ValueError)) else "Price unavailable"
            errors.append(f"{pid}: {supplier}: {part_errors[supplier]}")


def update_prices(rows, settings, state, cancelled, progress):
    client = DigiKeyClient(settings.digikey_client_id, settings.digikey_client_secret)
    errors = []
    prices = state.setdefault("prices", {})
    numbers = state.setdefault("numbers", {})
    failures = state.setdefault("price_errors", {})
    checks = state.setdefault("price_checks", {})
    seen = set()
    for row in rows:
        if cancelled():
            break
        pid = row["id"]
        if pid in seen:
            continue
        seen.add(pid)
        entry = prices.setdefault(pid, {})
        props = row["properties"]
        linked = numbers.setdefault(pid, {})
        part_errors = failures[pid] = {}
        part_checks = checks.setdefault(pid, {})
        mpn, maker = _identity(pid, props)
        jobs = [("LCSC", lambda code=pid: lcsc_price(code)),
                ("JLCPCB", lambda code=pid: jlcpcb_price(code))]
        for provider in _providers(settings, client, mpn, maker):
            if cancelled():
                break
            job = _price_job(provider, props, entry, linked, part_errors, part_checks, errors,
                             pid, mpn, maker)
            if job:
                jobs.append((provider[0], job))
        _fetch_prices(pid, jobs, entry, part_errors, part_checks, errors, cancelled)
        progress(pid)
    return errors


def unit_price_at(tiers, quantity):
    eligible = [t for t in tiers if t.get("quantity", 0) > 0 and t["quantity"] <= quantity]
    return max(eligible, key=lambda t: t["quantity"])["price"] if eligible else None


def purchase_quote(price, quantity):
    tiers = price.get("tiers", [])
    valid = [t for t in tiers if t.get("quantity", 0) > 0]
    if not valid:
        return None, None
    first = min(t["quantity"] for t in valid)
    minimum = max(first, _order_count(price.get("min_order")))
    multiple = _order_count(price.get("order_multiple"))
    order = max(quantity, minimum)
    order = ((order + multiple - 1) // multiple) * multiple
    return unit_price_at(valid, order), order


def last_check(row, supplier):
    checks = row.get("price_checks", {})
    price = row.get("prices", {}).get(supplier, {})
    return checks.get(supplier) or (price.get("updated") if not price.get("stale") else None) or "—"


def money(value, currency):
    return "—" if value is None else f"{value:,.6f}".rstrip("0").rstrip(".") + f" {currency}"


def basket_totals(rows):
    result = {}
    for supplier in PRICE_SUPPLIERS:
        totals, unavailable, adjusted = {}, 0, 0
        for row in rows:
            quantity = row.get("quantity", 1)
            price = row.get("prices", {}).get(supplier, {})
            unit, order = purchase_quote(price, quantity)
            currency = price.get("currency")
            if unit is None or not currency or price.get("stale"):
                unavailable += 1
                continue
            totals[currency] = totals.get(currency, Decimal(0)) + Decimal(str(unit)) * order
            adjusted += int(order != quantity)
        result[supplier] = {"totals": totals, "unavailable": unavailable, "adjusted": adjusted}
    return result


def price_line(pid: str, entry: dict, quantity: int = 1) -> str:
    found = []
    for supplier in PRICE_SUPPLIERS:
        price = entry.get(supplier)
        if price and not price.get("stale"):
            unit, order = purchase_quote(price, quantity)
            if unit is not None:
                suffix = f" (buy {order})" if order != quantity else ""
                found.append(f"{supplier} {money(unit, price.get('currency', ''))}{suffix}")
    return f"{pid} price per piece: " + (", ".join(found) if found else "not available")
