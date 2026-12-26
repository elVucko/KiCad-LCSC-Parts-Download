from __future__ import annotations

import html
import http.client
import json
import re
import urllib.error
import urllib.request

from . import rate_limit
from .supplier_parts import SupplierError, _request

DETAIL_URL = "https://wmsc.lcsc.com/ftps/wm/product/detail?productCode="


def _page(pid: str) -> str:
    if not re.fullmatch(r"C\d{1,10}", pid):
        raise ValueError("Invalid LCSC number")
    if not rate_limit.wait_turn("www.lcsc.com"):
        raise ValueError("Request limit reached, try again later")
    req = urllib.request.Request(
        f"https://www.lcsc.com/product-detail/{pid}.html",
        headers={"User-Agent": "Mozilla/5.0 (compatible; lcsc-for-kicad)", "Accept": "text/html",
                 "Accept-Language": "en-US,en"})
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise ValueError(f"LCSC returned HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError(f"LCSC is unreachable: {type(exc).__name__}") from None


def _embedded_data(page: str, pid: str) -> dict:
    match = re.search(r'<script\b[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', page, re.S)
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))["props"]["pageProps"]["webData"]
        return data if str(data.get("productCode", "")).upper() == pid else {}
    except (KeyError, TypeError, ValueError, AttributeError):
        return {}


def _table_tiers(page: str, pid: str) -> list:
    text = re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.S | re.I)
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())
    start = re.search(r"Unit Price", text)
    if not start or not re.search(rf"\b{pid}\b", text):
        return []
    tiers = []
    for qty, price in re.findall(r"\b(\d[\d,]*)\+ ?(?:US)?\$ ?(\d[\d,]*(?:\.\d+)?)",
                                 text[start.end():start.end() + 1500]):
        quantity = int(qty.replace(",", ""))
        if tiers and quantity <= tiers[-1]["quantity"]:
            break
        tiers.append({"quantity": quantity, "price": float(price.replace(",", ""))})
    return tiers


def _ladder(data: dict) -> list:
    return [{"quantity": row.get("ladder"), "price": row.get("usdPrice")}
            for row in data.get("productPriceList") or [] if isinstance(row, dict)]


def _detail(pid: str) -> dict:
    if not re.fullmatch(r"C\d{1,10}", pid):
        raise ValueError("Invalid LCSC number")
    result = _request(DETAIL_URL + pid)
    data = result.get("result") if isinstance(result, dict) else None
    if not isinstance(data, dict) or str(data.get("productCode", "")).upper() != pid:
        raise ValueError("LCSC has no details for this part")
    return data


def lcsc_data(pid: str) -> tuple[dict, list]:
    try:
        data = _detail(pid)
        if _ladder(data):
            return data, _ladder(data)
        reason = "no price listed"
    except (SupplierError, ValueError) as exc:
        reason = str(exc)
    try:
        page = _page(pid)
    except ValueError as exc:
        raise ValueError(f"{reason}; {exc}") from None
    data = _embedded_data(page, pid)
    tiers = _ladder(data) or _table_tiers(page, pid)
    if not tiers:
        raise ValueError(f"No LCSC price: {reason}; none on the product page")
    return data, tiers
