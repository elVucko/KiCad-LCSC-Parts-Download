from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import rate_limit

from .project_libs import _parse, _q, _tokenize


class SupplierError(RuntimeError):
    pass


class LimitError(Exception):
    def __init__(self, wait: float, daily: bool = False):
        super().__init__("rate limit")
        self.wait, self.daily = wait, daily


def _error_detail(exc) -> str:
    try:
        body = json.loads(exc.read(4000).decode("utf-8", "replace"))
    except (OSError, ValueError, http.client.HTTPException):
        return ""
    if not isinstance(body, dict):
        return ""
    for key in ("detail", "ErrorDetails", "error_description", "ErrorMessage", "error", "title"):
        if isinstance(body.get(key), str) and body[key].strip():
            return ": " + body[key].strip()[:200]
    return ""


def _send(url, *, data=None, headers=None):
    headers = {"Accept": "application/json", "User-Agent": "lcsc-for-kicad", **(headers or {})}
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (429, 430):
            raise LimitError(rate_limit.retry_after(exc.headers), daily=exc.code == 430) from None
        raise SupplierError(f"HTTP {exc.code}{_error_detail(exc)}") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise SupplierError("Request failed") from None


_SUFFIXES = {"inc", "corp", "corporation", "co", "ltd", "tech", "technology", "technologies",
             "electronics", "semiconductor", "semiconductors"}
_ALIASES = {"ti": "texasinstruments", "st": "stmicroelectronics", "adi": "analogdevices",
            "onsemi": "on"}


def _request(url, data=None, headers=None):
    host = rate_limit.host_of(url)
    for attempt in (1, 2):
        if not rate_limit.wait_turn(host):
            raise SupplierError("Request limit reached, try again later")
        try:
            return _send(url, data=data, headers=headers)
        except LimitError as exc:
            if exc.daily or exc.wait > rate_limit.MAX_RETRY_WAIT or attempt == 2:
                rate_limit.block(host, max(exc.wait, 3600 if exc.daily else exc.wait))
                raise SupplierError("Request limit reached, try again later") from None
            time.sleep(exc.wait)


def _brands(name) -> set[str]:
    found = set()
    for part in re.split(r"[()]", str(name or "").casefold()):
        words = re.findall(r"[a-z0-9]+", part)
        while len(words) > 1 and words[-1] in _SUFFIXES:
            words.pop()
        key = "".join(words)
        if key:
            found.add(_ALIASES.get(key, key))
    return found


def _matches(part, mpn, found_brand, manufacturer):
    return (isinstance(part, str) and part.strip().casefold() == mpn.casefold()
            and bool(_brands(found_brand) & _brands(manufacturer)))


def _pack_rank(value):
    name = str(value or "").casefold()
    if "cut tape" in name:
        return 0
    if "tray" in name or "tube" in name or "bulk" in name:
        return 1
    return 3 if "reel" in name else 2


def mouser_number(mpn: str, manufacturer: str, key: str) -> str:
    url = "https://api.mouser.com/api/v1/search/partnumber?" + urllib.parse.urlencode({"apiKey": key})
    body = json.dumps({"SearchByPartRequest": {
        "mouserPartNumber": mpn, "partSearchOptions": "None"
    }}).encode("utf-8")
    result = _request(url, data=body, headers={"Content-Type": "application/json"})
    if not isinstance(result, dict) or result.get("Errors"):
        raise SupplierError("Mouser rejected the request")
    parts = (result.get("SearchResults") or {}).get("Parts") or []
    matches = [p for p in parts if isinstance(p, dict)
               and _matches(p.get("ManufacturerPartNumber"), mpn, p.get("Manufacturer"), manufacturer)
               and p.get("MouserPartNumber")]
    matches.sort(key=lambda p: (_pack_rank(p.get("Packaging")), str(p["MouserPartNumber"])))
    return str(matches[0]["MouserPartNumber"]).strip() if matches else ""


class DigiKeyClient:
    def __init__(self, client_id: str, secret: str):
        self.client_id = client_id
        self.secret = secret
        self.token = ""
        self.expires = 0.0

    def headers(self) -> dict:
        if not self.token or time.monotonic() >= self.expires:
            body = urllib.parse.urlencode({"client_id": self.client_id, "client_secret": self.secret,
                                           "grant_type": "client_credentials"}).encode("utf-8")
            try:
                result = _request("https://api.digikey.com/v1/oauth2/token", data=body,
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
            except SupplierError as exc:
                raise SupplierError(f"sign-in: {exc}") from None
            self.token = result.get("access_token", "") if isinstance(result, dict) else ""
            if not self.token:
                raise SupplierError("DigiKey did not return a token")
            self.expires = time.monotonic() + max(1, int(result.get("expires_in", 600)) - 30)
        return {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.token, "X-DIGIKEY-Client-Id": self.client_id,
            "X-DIGIKEY-Locale-Site": "US", "X-DIGIKEY-Locale-Language": "en",
            "X-DIGIKEY-Locale-Currency": "USD",
        }

    def number(self, mpn: str, manufacturer: str) -> str:
        body = json.dumps({"Keywords": mpn, "Limit": 50}).encode("utf-8")
        result = _request("https://api.digikey.com/products/v4/search/keyword", data=body, headers=self.headers())
        if not isinstance(result, dict):
            raise SupplierError("Unexpected response")
        products = (result.get("ExactMatches") or []) + (result.get("Products") or [])
        variants = [v for product in products if isinstance(product, dict)
                    and _matches(product.get("ManufacturerProductNumber"), mpn,
                                 (product.get("Manufacturer") or {}).get("Name"), manufacturer)
                    for v in product.get("ProductVariations") or []
                    if isinstance(v, dict) and v.get("DigiKeyProductNumber")]
        variants.sort(key=lambda v: (_pack_rank((v.get("PackageType") or {}).get("Name")),
                                     str(v["DigiKeyProductNumber"])))
        return str(variants[0]["DigiKeyProductNumber"]).strip() if variants else ""


FARNELL_STORE = "uk.farnell.com"


def farnell_number(mpn: str, manufacturer: str, key: str) -> str:
    url = "https://api.element14.com/catalog/products?" + urllib.parse.urlencode({
        "term": "manuPartNum:" + mpn, "storeInfo.id": FARNELL_STORE, "callInfo.apiKey": key,
        "callInfo.responseDataFormat": "JSON", "resultsSettings.numberOfResults": 20,
        "resultsSettings.responseGroup": "medium",
    })
    result = _request(url)
    if not isinstance(result, dict):
        raise SupplierError("Unexpected response")
    found = result.get("manufacturerPartNumberSearchReturn") or {}
    matches = [p for p in found.get("products") or [] if isinstance(p, dict) and p.get("sku")
               and _matches(p.get("translatedManufacturerPartNumber"), mpn,
                            p.get("brandName"), manufacturer)]
    matches.sort(key=lambda p: str(p["sku"]))
    return str(matches[0]["sku"]).strip() if matches else ""


def providers(settings) -> list[tuple[str, object]]:
    active = []
    if settings.mouser_enabled and settings.mouser_api_key:
        active.append(("Mouser Part Number",
                       lambda mpn, mfr: mouser_number(mpn, mfr, settings.mouser_api_key)))
    if settings.digikey_enabled and settings.digikey_client_id and settings.digikey_client_secret:
        client = DigiKeyClient(settings.digikey_client_id, settings.digikey_client_secret)
        active.append(("DigiKey Part Number", client.number))
    if settings.farnell_enabled and settings.farnell_api_key:
        active.append(("Farnell Part Number",
                       lambda mpn, mfr: farnell_number(mpn, mfr, settings.farnell_api_key)))
    return active


def _symbols(text):
    depth = 0
    start = None
    for kind, _, pos in _tokenize(text):
        if kind == "open":
            if depth == 1:
                start = pos
            depth += 1
        elif kind == "close":
            depth -= 1
            if depth == 1 and start is not None:
                node = _parse(_tokenize(text[start:pos + 1]))
                if isinstance(node, list) and node and node[0] == "symbol":
                    yield start, pos + 1, node
                start = None


def _properties(node):
    return {p[1].casefold(): p[2] for p in node
            if isinstance(p, list) and len(p) >= 3 and p[0] == "property"}


def enrich_symbols(path: Path, ids: list[str], active: list, log, cancelled=lambda: False) -> None:
    if not active or not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    version = re.search(r"\(version\s+(\d+)\)", text[:512])
    version = int(version.group(1)) if version else 20211014
    edits = []
    wanted = set(ids)
    for start, end, node in _symbols(text):
        if cancelled():
            return
        props = _properties(node)
        pid = (props.get("lcsc part") or props.get("lcsc") or "").upper()
        if pid not in wanted:
            continue
        mpn, manufacturer = props.get("mpn", "").strip(), props.get("manufacturer", "").strip()
        if not mpn or not manufacturer:
            log(f"{pid}: missing manufacturer or MPN; distributor lookup skipped.", "warn")
            continue
        fields = {}
        lookups = [(name, find) for name, find in active if not props.get(name.casefold())]
        for name, lookup in lookups:
            if cancelled():
                return
            try:
                number = lookup(mpn, manufacturer)
                if number:
                    fields[name] = number
                else:
                    log(f"{pid}: no exact {name} match.", "warn")
            except (SupplierError, ValueError, TypeError, AttributeError) as exc:
                message = str(exc) if isinstance(exc, SupplierError) else "Unexpected response"
                log(f"{pid}: {name} lookup failed ({message}).", "warn")
        block = text[start:end]
        additions = []
        used = {int(c[1]) for p in node if isinstance(p, list) and p and p[0] == "property"
                for c in p if isinstance(c, list) and len(c) > 1 and c[0] == "id" and str(c[1]).isdigit()}
        next_id = max(used | {9}) + 1
        for name, number in fields.items():
            if name.casefold() in props:
                pattern = r'(\(property\s+"' + re.escape(name) + r'"\s+)""'
                block = re.sub(pattern, lambda m: m.group(1) + _q(number), block, count=1, flags=re.I)
            else:
                suffix = ("(hide yes) (effects (font (size 1.27 1.27)))" if version >= 20251024
                          else "(effects (font (size 1.27 1.27)) hide)")
                id_field = f" (id {next_id})" if version < 20220914 else ""
                next_id += 1
                additions.append(f"\n    (property {_q(name)} {_q(number)}{id_field} (at 0 0 0) {suffix})")
        if additions:
            block = block[:-1] + "".join(additions) + "\n  )"
        if block != text[start:end]:
            edits.append((start, end, block))
    if edits:
        for start, end, block in reversed(edits):
            text = text[:start] + block + text[end:]
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
        log(f"Added distributor fields to {len(edits)} symbol(s).", "ok")
