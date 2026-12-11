"""infracircle's open API and MCP server: which bare metal server is best for me, asked of the rows infracircle.dev shows. Open to anyone,
no key and no account, as datacircle's was (the founder, 2026-10-19: "a public MCP that does not even require authentication"). One
process, the standard library alone, reading the site's own servers.json (poc/build.py's out/servers.json, copied into the stack's site/
folder): read again when its file changes, the rows before it answering meanwhile.

    https://infracircle.dev/mcp              the MCP server, Streamable HTTP, stateless (every answer one JSON body)
    https://infracircle.dev/api/v1/servers   the same search as find_servers, its arguments as query parameters
    https://infracircle.dev/api/v1/providers/<name>   a provider's rating, reliability and servers, as get_provider
    https://infracircle.dev/api/v1/openapi.json       the API's OpenAPI 3.1 spec

"Best" is the sheet's own order: Value, what servers with the same CPU cores, RAM and storage usually cost divided by this one's price
(poc/sheet/servers.ext.js prepare(), the same model numbers from servers.json's `value`), the site's recommended filters on by default and
each provider's one best server, as infracircle.dev opens. Nothing here ranks a provider down: a provider we couldn't rate is "Unknown".

    python3 open_api/server.py --rows <site>/servers.json --port 9393   serves on 127.0.0.1
"""

import argparse
import gzip
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

logger = logging.getLogger("open_api")

SITE = "https://infracircle.dev"
VERSION = "1.0.0"
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MOST = 50
FEWEST = 10
MAX_RESULT_CHARS = 200_000  # Claude Code cuts a tool answer over 50,000 characters unless the tool raises it; 50 servers are about 60,000
REGIONS = ("Europe", "North America", "Latin America", "Asia", "Middle East", "Oceania", "Africa")
DISKS = ("NVMe only", "NVMe + other disks", "SSD", "SSD + HDD", "HDD", "Chosen at order", "Not stated")
FAMILIES = ("General purpose", "Compute optimized", "Memory optimized")
ECC = ("ECC, its seller says", "ECC, its CPU requires it")
ARM = re.compile(r"Arm64|aarch64|Ampere|Graviton|\bARM\b", re.I)  # servers.config.json's arch filter
OUT_OF_STOCK = re.compile(r"out of stock|sold ?out|none ready|unavailable|none available|not available", re.I)  # its stock filter
SORTS = ("value", "price")
CLIENT_ARGUMENTS = ("wait_for_previous",)  # what a client adds to every tool's schema by itself (Gemini CLI's), dropped from a call
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

VALUE_SAYS = ("Value: what servers with the same CPU cores, RAM and storage usually cost, divided by this one's price. Above 1: cheaper than "
              "usual. Below 1: costs more than usual.")
RECOMMENDED_SAYS = ("recommended (on unless set false) keeps what infracircle.dev shows by default: providers rated 4 stars or more on 50 "
                    "reviews or more, ECC memory, NVMe disks only, a stated transfer (unlimited or a monthly limit) and transfer speed, and "
                    "a website in English. An argument you give for one of these replaces that part: disk_types, ecc, min_rating, "
                    "min_reviews, unlimited_transfer, english_website.")
INSTRUCTIONS = (
    "Find the best bare metal server for a need. infracircle.dev lists the dedicated servers of thousands of providers with their monthly "
    "price, CPU, cores, RAM, storage, transfer, location, the provider's rating and reliability. Call find_servers with what the user needs "
    f"(cores, RAM, storage, budget, countries or regions, disk type). The best value comes first. {VALUE_SAYS} Each server links its order "
    "page at its provider. Call get_provider for one provider's rating, reviews, uptime promised, outages and cheapest servers. Prices are "
    "per month in US dollars, converted from the provider's own currency, which is given too."
)
SERVER_INFO = {
    "name": "infracircle",
    "title": "infracircle: bare metal server prices",
    "version": VERSION,
    "description": "Find the best bare metal server: prices, specs, locations and provider ratings of dedicated servers from thousands of providers.",
    "websiteUrl": SITE,
    "icons": [{"src": f"{SITE}/apple-touch-icon.png", "mimeType": "image/png", "sizes": ["180x180"]}],
}

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602


def fold(text):
    """Lower case, accents and punctuation gone: "Hetzner Online" finds "hetzner-online" and "Hétzner" the same"""
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


class Sheet:
    """servers.json's rows, each with what the page works out of it once loaded (servers.ext.js prepare())"""

    def __init__(self, data, read_at):
        self.read_at = read_at
        self.countries = data.get("countries") or {}
        self.by_name = {fold(name): code for code, (name, _) in self.countries.items()} | {fold(code): code for code in self.countries}
        reviews, languages = data.get("reviews") or {}, data.get("languages") or {}
        reliability, reliability_files = data.get("reliability") or {}, data.get("reliability_files") or {}
        model = data.get("value") or {}
        self.providers = {}
        self.rows = []
        for raw in data.get("rows") or []:
            provider = raw.get("provider")
            if not provider or not isinstance(raw.get("usd"), (int, float)) or raw["usd"] <= 0:
                continue
            review = reviews.get(provider) or {}
            rel = (reliability_files.get(raw["rel_file"]) if raw.get("rel_file") else reliability.get(provider)) or {}
            rated = not raw.get("shady") and bool(review.get("count"))
            row = {
                "raw": raw,
                "rating": round(review["rating"], 1) if rated and review.get("rating") is not None else None,
                "reviews": review.get("count") or 0,
                "unknown": bool(raw.get("shady")),
                "english": (languages.get(provider) or {}).get("english", "Unknown"),
                "uptime": rel.get("p"),
                "outages": rel.get("o"),
                "outage_minutes": rel.get("d"),
                "arch": "Arm64" if ARM.search(raw.get("cpu") or "") else "x86-64",
                "available": not OUT_OF_STOCK.search(raw.get("stock") or ""),
                "cc": [code for code in raw.get("cc") or [] if code in self.countries],
                "words": fold(f"{provider} {raw.get('plan', '')} {raw.get('cpu', '')}"),
            }
            row["regions"] = sorted({self.countries[code][1] for code in row["cc"]})
            row["fair"], row["value"] = self.value(raw=raw, model=model)
            self.rows.append(row)
            self.providers.setdefault(fold(provider), {"name": provider, "rows": []})["rows"].append(row)

    @staticmethod
    def value(*, raw, model):
        """servers.ext.js prepare(): k x cores^c x RAM^r x (SSD GB + w x HDD GB)^s, x its NVMe factor where its storage names NVMe"""
        cores, ram, storage = raw.get("cores"), raw.get("ram_gb"), raw.get("storage_gb")
        if not (cores and ram and storage and model.get("k")):
            return None, None
        hdd = raw.get("hdd_gb") or 0
        counted = storage - hdd * (1 - model.get("hdd", 1))
        if counted <= 0:
            return None, None
        fair = model["k"] * cores ** model["cores"] * ram ** model["ram"] * counted ** model["storage"]
        if re.search("NVMe", raw.get("storage") or "", re.I):
            fair *= model.get("nvme", 1)
        return round(fair, 2), round(fair / raw["usd"], 4)

    def country(self, value):
        return self.by_name.get(fold(value))


class Rows:
    """The sheet as last read, read again in a thread of its own when its file's time changes, never while a call waits"""

    def __init__(self, path):
        self.path, self.sheet, self.mtime, self.lock = path, None, None, threading.Lock()

    def get(self):
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError:
            return self.sheet
        if mtime != self.mtime and self.lock.acquire(blocking=False):
            first = self.sheet is None
            self.mtime = mtime
            thread = threading.Thread(target=self.read, args=(mtime,), daemon=True)
            thread.start()
            if first:
                thread.join()
        return self.sheet

    def read(self, mtime):
        try:
            started = time.time()
            with open(self.path, "rb") as file:
                data = json.loads(file.read())
            self.sheet = Sheet(data, read_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime)))
            logger.info("read %s: %d servers in %.1f s", self.path, len(self.sheet.rows), time.time() - started)
        except (OSError, ValueError) as error:
            self.mtime = None  # tried again at the next call
            logger.warning("couldn't read %s: %s", self.path, error)
        finally:
            self.lock.release()


# The tools' arguments: one schema each, read by the MCP tools, the API's query parameters and the OpenAPI spec alike
STRING_LIST = {"type": "array", "items": {"type": "string"}}
FIND_ARGUMENTS = {
    "min_cores": {"type": "integer", "minimum": 1, "description": "Fewest physical CPU cores. 1 core is 2 vCPUs most of the time."},
    "max_cores": {"type": "integer", "minimum": 1, "description": "Most physical CPU cores."},
    "min_ram_gb": {"type": "number", "minimum": 0, "description": "Least RAM, in GB."},
    "min_storage_gb": {"type": "number", "minimum": 0, "description": "Least storage, all disks added up, in GB."},
    "max_price_usd": {"type": "number", "minimum": 0, "description": "Highest price a month, in US dollars."},
    "countries": {**STRING_LIST, "description": "Countries the server may be in, by name or ISO code (\"DE\", \"Germany\"). Any when left out."},
    "regions": {"type": "array", "items": {"type": "string", "enum": list(REGIONS)}, "description": "Regions the server may be in. Any when left out."},
    "disk_types": {"type": "array", "items": {"type": "string", "enum": list(DISKS)}, "description": "Disk types to keep. NVMe only when left out and recommended is on; any when recommended is false."},
    "ecc": {"type": "boolean", "description": "true: ECC memory only. false: any memory. Left out: ECC only when recommended is on."},
    "arch": {"type": "string", "enum": ["x86-64", "Arm64"], "description": "CPU architecture. Any when left out."},
    "cpu": {"type": "string", "description": "Words that must all appear in the CPU's name, as \"EPYC\" or \"Xeon Gold\"."},
    "family": {"type": "string", "enum": list(FAMILIES), "description": "AWS's family by RAM per vCPU: Compute optimized under 4 GB, General purpose 4 to 8 GB, Memory optimized more."},
    "min_port_gbps": {"type": "number", "minimum": 0, "description": "Least network speed, in Gbps."},
    "unlimited_transfer": {"type": "boolean", "description": "true: no monthly transfer limit only."},
    "min_rating": {"type": "number", "minimum": 0, "maximum": 5, "description": "Least rating of the provider, out of 5 stars. 0 keeps providers we have no rating of too."},
    "min_reviews": {"type": "integer", "minimum": 0, "description": "Fewest reviews the provider's rating stands on."},
    "english_website": {"type": "boolean", "description": "true: providers whose website is in English only."},
    "new_only": {"type": "boolean", "description": "true: no refurbished servers (as a server auction sells them)."},
    "in_stock": {"type": "boolean", "description": "true, the default: servers out of stock left out."},
    "providers": {**STRING_LIST, "description": "Providers to keep, by name, ignoring case. Any when left out."},
    "recommended": {"type": "boolean", "description": RECOMMENDED_SAYS},
    "one_per_provider": {"type": "boolean", "description": "true, the default: each provider's one best server only, so a provider listing the same server in many places shows once."},
    "sort": {"type": "string", "enum": list(SORTS), "description": "value, the default: the best value first. price: the cheapest first."},
    "limit": {"type": "integer", "minimum": 1, "maximum": MOST, "description": f"How many servers to give, 1 to {MOST}. {FEWEST} when left out."},
    "offset": {"type": "integer", "minimum": 0, "description": "How many found servers to skip first, for the next page."},
}
PROVIDER_ARGUMENTS = {
    "name": {"type": "string", "description": "The provider's name, as find_servers gives it, ignoring case."},
    "limit": {"type": "integer", "minimum": 1, "maximum": MOST, "description": f"How many of its servers to give, the best value first. {FEWEST} when left out."},
}
SERVER = {
    "type": "object",
    "properties": {
        "provider": {"type": "string"}, "plan": {"type": "string"}, "cpu": {"type": ["string", "null"]},
        "cores": {"type": ["integer", "null"]}, "vcpus": {"type": ["integer", "null"]}, "ram_gb": {"type": ["number", "null"]},
        "ram_type": {"type": "string"}, "storage": {"type": "string"}, "storage_gb": {"type": ["number", "null"]}, "disk_type": {"type": "string"},
        "transfer": {"type": "string"}, "transfer_tb": {"type": ["number", "null"]}, "port_gbps": {"type": ["number", "null"]},
        "location": {"type": "string"}, "countries": {"type": "array", "items": {"type": "string"}},
        "price_usd_month": {"type": "number"}, "price": {"type": "number"}, "currency": {"type": "string"},
        "setup_fee_usd": {"type": ["number", "null"]}, "stock": {"type": ["string", "null"]}, "refurbished": {"type": "boolean"},
        "value": {"type": ["number", "null"], "description": VALUE_SAYS},
        "usual_price_usd": {"type": ["number", "null"], "description": "What servers with the same CPU cores, RAM and storage usually cost a month."},
        "provider_rating": {"type": ["number", "null"], "description": "Out of 5 stars, averaged over review sites. null: no reviews, or a provider we couldn't confirm."},
        "provider_reviews": {"type": "integer"},
        "uptime_promised_pct": {"type": ["number", "null"]}, "outages_90_days": {"type": ["integer", "null"]},
        "order_page": {"type": ["string", "null"], "description": "The server's page at its provider."},
        "price_read_on": {"type": ["string", "null"]},
    },
}
FIND_ANSWER = {
    "type": "object",
    "properties": {
        "total": {"type": "integer", "description": "How many servers match, on every page of them."},
        "offset": {"type": "integer"},
        "filters": {"type": "object", "description": "Every filter that applied, recommended's included."},
        "servers": {"type": "array", "items": SERVER},
        "sheet": {"type": "string", "description": "infracircle.dev, where every server is listed."},
        "read_at": {"type": "string", "description": "When the prices were last read into infracircle.dev (UTC)."},
    },
    "required": ["total", "offset", "servers"],
}
PROVIDER_ANSWER = {
    "type": "object",
    "properties": {
        "provider": {"type": "string"}, "rating": {"type": ["number", "null"]}, "reviews": {"type": "integer"},
        "rating_unknown": {"type": "boolean", "description": "true: a provider whose reputation we couldn't confirm, whatever its stars."},
        "website_in_english": {"type": "string"}, "uptime_promised_pct": {"type": ["number", "null"]},
        "outages_90_days": {"type": ["integer", "null"]}, "outage_minutes_90_days": {"type": ["number", "null"]},
        "servers_listed": {"type": "integer"}, "servers_in_stock": {"type": "integer"},
        "countries": {"type": "array", "items": {"type": "string"}}, "cheapest_usd_month": {"type": ["number", "null"]},
        "servers": {"type": "array", "items": SERVER, "description": "Its servers in stock, the best value first."},
    },
}


def get_tools():
    return [
        {
            "name": "find_servers",
            "title": "Find bare metal servers",
            "description": (
                "Find the best bare metal servers for a need, among the dedicated servers of thousands of providers. Give what the user "
                "needs: cores, RAM, storage, a budget a month, countries or regions, disk types. Every argument is optional. The best value "
                f"comes first ({VALUE_SAYS}), or the cheapest with sort price. {RECOMMENDED_SAYS} Each provider shows once, its best server, "
                "unless one_per_provider is false. Each server gives its price a month in US dollars and in its own currency, its specs, "
                "its provider's rating and reliability, and its order page. If nothing matches, total is 0: loosen a filter, or set "
                "recommended false. Free, read-only, no key."
            ),
            "inputSchema": {"type": "object", "properties": FIND_ARGUMENTS, "additionalProperties": False},
            "outputSchema": FIND_ANSWER,
            "annotations": {"title": "Find bare metal servers", **READ_ONLY},
            "_meta": {"anthropic/maxResultSizeChars": MAX_RESULT_CHARS},
        },
        {
            "name": "get_provider",
            "title": "Get a server provider",
            "description": (
                "One bare metal server provider: its rating out of 5 stars and how many reviews it stands on, the uptime its SLA "
                "promises, its outages in the last 90 days, whether its website is in English, where its servers are, and its servers in "
                "stock, the best value first. Free, read-only, no key."
            ),
            "inputSchema": {"type": "object", "properties": PROVIDER_ARGUMENTS, "required": ["name"], "additionalProperties": False},
            "outputSchema": PROVIDER_ANSWER,
            "annotations": {"title": "Get a server provider", **READ_ONLY},
            "_meta": {"anthropic/maxResultSizeChars": MAX_RESULT_CHARS},
        },
    ]


class Refused(ValueError):
    pass


def checked(*, schema, arguments):
    """The arguments as the tool takes them, or Refused with what was wrong and what it takes. A null, an empty string and a client's own
    argument are left out, as clients send them for an argument their model left out (datacircle's T-6177, T-7491, T-7017); a list may come
    as one string, "DE,FR" or "DE"; a number as a string, as a query parameter is"""
    if not isinstance(arguments, dict):
        raise Refused("arguments must be an object")
    out = {}
    for key, value in arguments.items():
        if value is None or key in CLIENT_ARGUMENTS or (isinstance(value, str) and not value.strip()):
            continue
        if key not in schema:
            raise Refused(f"unknown argument: {key}; this tool takes: {', '.join(schema)}")
        expected = schema[key]
        kind = expected["type"]
        if kind == "array":
            items = [part.strip() for part in value.split(",")] if isinstance(value, str) else value
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise Refused(f"{key} must be a list of words")
            allowed = expected["items"].get("enum")
            if allowed:
                by_fold = {fold(choice): choice for choice in allowed}
                wrong = [item for item in items if fold(item) not in by_fold]
                if wrong:
                    raise Refused(f"{key} takes: {', '.join(allowed)}; not {', '.join(wrong)}")
                items = [by_fold[fold(item)] for item in items]
            value = [item for item in items if item]
            if not value:
                continue
        elif kind == "boolean":
            if isinstance(value, str) and value.lower() in ("true", "false", "1", "0", "yes", "no"):
                value = value.lower() in ("true", "1", "yes")
            if not isinstance(value, bool):
                raise Refused(f"{key} must be true or false")
        elif kind in ("integer", "number"):
            if isinstance(value, str):
                try:
                    value = float(value)
                except ValueError:
                    raise Refused(f"{key} must be a number") from None
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise Refused(f"{key} must be a number")
            if kind == "integer":
                if value != int(value):
                    raise Refused(f"{key} must be a whole number")
                value = int(value)
            if "minimum" in expected and value < expected["minimum"] or "maximum" in expected and value > expected["maximum"]:
                raise Refused(f"{key} must be {expected['minimum']} or more" + (f" and {expected['maximum']} or less" if "maximum" in expected else ""))
        elif kind == "string":
            if not isinstance(value, str):
                raise Refused(f"{key} must be a string")
            if "enum" in expected:
                by_fold = {fold(choice): choice for choice in expected["enum"]}
                if fold(value) not in by_fold:
                    raise Refused(f"{key} takes: {', '.join(expected['enum'])}")
                value = by_fold[fold(value)]
        out[key] = value
    return out


def filters_of(*, sheet, arguments):
    """Every filter that applies: the arguments given, and recommended's parts none of them replaced"""
    applied = {key: value for key, value in arguments.items() if key in FIND_ARGUMENTS and key not in ("recommended", "one_per_provider", "sort", "limit", "offset")}
    applied.setdefault("in_stock", True)
    if arguments.get("recommended", True):
        applied.setdefault("disk_types", ["NVMe only"])
        applied.setdefault("ecc", True)
        if "min_rating" not in applied:
            applied["min_rating"] = 4
            applied.setdefault("min_reviews", 50)
        applied.setdefault("unlimited_transfer", False)
        applied.setdefault("stated_transfer", True)
        applied.setdefault("stated_port", True)
        applied.setdefault("english_website", True)
    if "countries" in applied:
        codes = []
        for value in applied["countries"]:
            code = sheet.country(value)
            if not code:
                raise Refused(f"countries: no server is in {value!r}; give a country's name or its ISO code (DE, US, ...)")
            codes.append(code)
        applied["countries"] = codes
    return {key: value for key, value in applied.items() if value is not False}


def matches(*, row, filters):
    raw = row["raw"]
    for key, wanted in filters.items():
        if key == "min_cores" and not (raw.get("cores") or 0) >= wanted:
            return False
        if key == "max_cores" and not (raw.get("cores") and raw["cores"] <= wanted):
            return False
        if key == "min_ram_gb" and not (raw.get("ram_gb") or 0) >= wanted:
            return False
        if key == "min_storage_gb" and not (raw.get("storage_gb") or 0) >= wanted:
            return False
        if key == "max_price_usd" and not raw["usd"] <= wanted:
            return False
        if key == "countries" and not set(row["cc"]) & set(wanted):
            return False
        if key == "regions" and not set(row["regions"]) & set(wanted):
            return False
        if key == "disk_types" and raw.get("disk", "Not stated") not in wanted:
            return False
        if key == "ecc" and raw.get("ram_type") not in ECC:
            return False
        if key == "arch" and row["arch"] != wanted:
            return False
        if key == "cpu" and not all(word in fold(raw.get("cpu") or "") for word in fold(wanted).split()):
            return False
        if key == "family" and raw.get("family") != wanted:
            return False
        if key == "min_port_gbps" and not (raw.get("port_gbps") or 0) >= wanted:
            return False
        if key == "unlimited_transfer" and raw.get("transfer") != "Unlimited":
            return False
        if key == "stated_transfer" and raw.get("transfer") not in ("Unlimited", "Monthly limit"):
            return False
        if key == "stated_port" and raw.get("port_gbps") is None:
            return False
        if key == "min_rating" and wanted > 0 and not (row["rating"] is not None and row["rating"] >= wanted):
            return False
        if key == "min_reviews" and not (not row["unknown"] and row["reviews"] >= wanted):
            return False
        if key == "english_website" and row["english"] != "In English":
            return False
        if key == "new_only" and raw.get("auction"):
            return False
        if key == "in_stock" and not row["available"]:
            return False
        if key == "providers" and fold(raw["provider"]) not in {fold(name) for name in wanted}:
            return False
    return True


def best_first(row):
    """The sheet's order: Value, highest first, then the cheaper (servers.config.json's sort); a server with no Value after every one with"""
    return (row["value"] is None, -(row["value"] or 0), row["raw"]["usd"], row["raw"]["provider"], row["raw"].get("plan", ""))


def cheapest_first(row):
    return (row["raw"]["usd"], best_first(row))


def server(row):
    raw = row["raw"]
    return {
        "provider": raw["provider"], "plan": raw.get("plan", ""), "cpu": raw.get("cpu"), "cores": raw.get("cores"), "vcpus": raw.get("vcpu"),
        "ram_gb": raw.get("ram_gb"), "ram_type": raw.get("ram_type", "Not stated"), "storage": raw.get("storage", ""),
        "storage_gb": raw.get("storage_gb"), "disk_type": raw.get("disk", "Not stated"), "transfer": raw.get("transfer", "Not stated"),
        "transfer_tb": raw.get("transfer_tb"), "port_gbps": raw.get("port_gbps"), "location": raw.get("location", ""),
        "countries": row["cc"], "price_usd_month": raw["usd"], "price": raw.get("price"), "currency": raw.get("currency", "USD"),
        "setup_fee_usd": raw.get("setup_usd"), "stock": raw.get("stock"), "refurbished": bool(raw.get("auction")),
        "value": row["value"], "usual_price_usd": row["fair"], "provider_rating": row["rating"], "provider_reviews": row["reviews"],
        "uptime_promised_pct": row["uptime"], "outages_90_days": row["outages"],
        "order_page": raw["url"] if isinstance(raw.get("url"), str) and re.match(r"https?://", raw["url"], re.I) else None,
        "price_read_on": raw.get("day"),
    }


def find_servers(*, sheet, arguments):
    arguments = checked(schema=FIND_ARGUMENTS, arguments=arguments)
    filters = filters_of(sheet=sheet, arguments=arguments)
    found = sorted((row for row in sheet.rows if matches(row=row, filters=filters)), key=best_first)
    if arguments.get("one_per_provider", True):
        seen, kept = set(), []
        for row in found:  # each provider's first in the best order: its highest Value, the cheaper of two equal ones
            if row["raw"]["provider"] not in seen:
                seen.add(row["raw"]["provider"])
                kept.append(row)
        found = kept
    if arguments.get("sort") == "price":
        found.sort(key=cheapest_first)
    offset, limit = arguments.get("offset", 0), arguments.get("limit", FEWEST)
    return {"total": len(found), "offset": offset, "filters": filters, "servers": [server(row) for row in found[offset:offset + limit]],
            "sheet": SITE, "read_at": sheet.read_at}


def get_provider(*, sheet, arguments):
    arguments = checked(schema=PROVIDER_ARGUMENTS, arguments=arguments)
    if "name" not in arguments:
        raise Refused("name is required: the provider's name, as find_servers gives it")
    found = sheet.providers.get(fold(arguments["name"]))
    if not found:
        near = sorted(entry["name"] for key, entry in sheet.providers.items() if fold(arguments["name"]) in key)[:10]
        raise Refused(f"no provider named {arguments['name']!r}" + (f"; did you mean: {', '.join(near)}" if near else ""))
    rows = found["rows"]
    first, stocked = rows[0], sorted((row for row in rows if row["available"]), key=best_first)
    return {
        "provider": found["name"], "rating": first["rating"], "reviews": first["reviews"], "rating_unknown": first["unknown"],
        "website_in_english": first["english"], "uptime_promised_pct": first["uptime"], "outages_90_days": first["outages"],
        "outage_minutes_90_days": first["outage_minutes"], "servers_listed": len(rows), "servers_in_stock": len(stocked),
        "countries": sorted({code for row in rows for code in row["cc"]}),
        "cheapest_usd_month": min((row["raw"]["usd"] for row in stocked), default=None),
        "servers": [server(row) for row in stocked[:arguments.get("limit", FEWEST)]],
        "sheet": SITE, "read_at": sheet.read_at,
    }


TOOLS = {"find_servers": find_servers, "get_provider": get_provider}


def call_tool(*, sheet, name, arguments):
    logger.info("tools/call %s %s", name, json.dumps(arguments, ensure_ascii=False)[:500])
    if sheet is None:
        return {"content": [{"type": "text", "text": "the servers aren't read on this server yet: try again in a minute"}], "isError": True}
    try:
        answer = TOOLS[name](sheet=sheet, arguments=arguments)
    except Refused as error:  # the words alone, never JSON, which a client would check against the outputSchema (datacircle's T-7017)
        return {"content": [{"type": "text", "text": str(error)}], "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(answer, ensure_ascii=False)}], "structuredContent": answer, "isError": False}


def error_message(*, message_id, code, text):
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": text}}


def handle_message(*, message, rows):
    """One JSON-RPC message: its answer, or None for a notification or a client's answer (none is ever asked)"""
    if not isinstance(message, dict) or message.get("jsonrpc", "2.0") != "2.0":
        return error_message(message_id=None, code=INVALID_REQUEST, text="not a JSON-RPC 2.0 message")
    if "method" not in message:
        return None if "id" in message and ("result" in message or "error" in message) else error_message(message_id=None, code=INVALID_REQUEST, text="no method")
    if "id" not in message:
        return None
    message_id, method = message["id"], message["method"]
    if not (isinstance(message_id, str) or isinstance(message_id, int) and not isinstance(message_id, bool)) or not isinstance(method, str):
        return error_message(message_id=None, code=INVALID_REQUEST, text="id must be a string or a number, and method a string")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return error_message(message_id=message_id, code=INVALID_PARAMS, text="params must be an object")
    if method == "initialize":
        asked = params.get("protocolVersion", "")
        client = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        logger.info("initialize: %s %s, protocol %s", str(client.get("name", "?"))[:100], str(client.get("version", ""))[:50], str(asked)[:50])
        return {"jsonrpc": "2.0", "id": message_id, "result": {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": message_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": message_id, "result": {"tools": get_tools()}}
    if method == "tools/call":
        name = params.get("name")
        if name not in TOOLS:
            return error_message(message_id=message_id, code=INVALID_PARAMS, text=f"unknown tool: {name}; this server has {' and '.join(TOOLS)}")
        return {"jsonrpc": "2.0", "id": message_id, "result": call_tool(sheet=rows.get(), name=name, arguments=params.get("arguments") or {})}
    return error_message(message_id=message_id, code=METHOD_NOT_FOUND, text=f"method not found: {method}; this server has tools only")


def openapi():
    """The open API's spec, its query parameters FIND_ARGUMENTS' (a list as words joined by commas)"""
    def parameter(name, schema, where="query"):
        plain = {"type": "string"} if schema["type"] == "array" else {key: value for key, value in schema.items() if key != "description"}
        said = schema["description"] + (" Several joined by commas." if schema["type"] == "array" else "")
        return {"name": name, "in": where, "required": where == "path", "description": said, "schema": plain}

    def answer(schema, said):
        return {"200": {"description": said, "content": {"application/json": {"schema": schema}}},
                "400": {"description": "A wrong parameter, the words saying what is wrong.", "content": {"application/json": {"schema": {"type": "object", "properties": {"error": {"type": "string"}}}}}}}

    return {
        "openapi": "3.1.0",
        "info": {"title": "infracircle API", "version": VERSION, "description": f"{SERVER_INFO['description']} Open: no key, no account. {VALUE_SAYS}"},
        "servers": [{"url": f"{SITE}/api/v1"}],
        "externalDocs": {"url": SITE},
        "paths": {
            "/servers": {"get": {
                "operationId": "findServers", "summary": "Find bare metal servers",
                "description": get_tools()[0]["description"],
                "parameters": [parameter(name, schema) for name, schema in FIND_ARGUMENTS.items()],
                "responses": answer(FIND_ANSWER, "The servers found, the best first."),
            }},
            "/providers/{name}": {"get": {
                "operationId": "getProvider", "summary": "Get a server provider",
                "description": get_tools()[1]["description"],
                "parameters": [parameter("name", PROVIDER_ARGUMENTS["name"], where="path"), parameter("limit", PROVIDER_ARGUMENTS["limit"])],
                "responses": answer(PROVIDER_ANSWER, "The provider and its servers in stock.") | {"404": {"description": "No provider of that name."}},
            }},
        },
    }


class Handler(BaseHTTPRequestHandler):
    rows: Rows = None
    server_version = "infracircle"
    sys_version = ""

    def log_message(self, format, *args):
        logger.debug(format, *args)

    def send(self, status, body=b"", content_type="application/json", headers=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        if len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, compresslevel=5)
            headers = [*headers, ("Content-Encoding", "gzip")]
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8" if content_type.startswith(("application/json", "text/")) else content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Robots-Tag", "noindex")  # no page of ours for Google to index: answers to agents and code alone
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_OPTIONS(self):
        self.send(204, headers=[("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                                ("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version, Authorization")])

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path.rstrip("/") or "/"
        if path in ("/mcp", "/sse"):
            if "text/event-stream" in (self.headers.get("Accept") or ""):  # a stream asked of a stateless server: 405, as the transport says
                return self.send(405, {"error": "this server answers POST only"}, headers=[("Allow", "POST")])
            return self.send(308, headers=[("Location", SITE)])  # a person following a listing's link: the site
        if path == "/api/v1":
            return self.send(200, {"name": "infracircle API", "openapi": f"{SITE}/api/v1/openapi.json", "mcp": f"{SITE}/mcp",
                                   "servers": f"{SITE}/api/v1/servers?min_cores=8&min_ram_gb=64&regions=Europe&max_price_usd=150",
                                   "provider": f"{SITE}/api/v1/providers/Hetzner"})
        if path == "/api/v1/openapi.json":
            return self.send(200, openapi())
        sheet = self.rows.get()
        if path.startswith("/api/v1/") and sheet is None:
            return self.send(503, {"error": "the servers aren't read on this server yet: try again in a minute"}, headers=[("Retry-After", "60")])
        query = {key: values[-1] if len(values) == 1 or key not in FIND_ARGUMENTS or FIND_ARGUMENTS[key]["type"] != "array" else ",".join(values)
                 for key, values in parse_qs(url.query).items()}
        try:
            if path == "/api/v1/servers":
                return self.send(200, find_servers(sheet=sheet, arguments=query))
            if path.startswith("/api/v1/providers/"):
                name = unquote(path[len("/api/v1/providers/"):])
                if not sheet.providers.get(fold(name)):
                    return self.send(404, {"error": str(self.refusal(lambda: get_provider(sheet=sheet, arguments={"name": name})))})
                return self.send(200, get_provider(sheet=sheet, arguments={**query, "name": name}))
        except Refused as error:
            return self.send(400, {"error": str(error)})
        self.send(404, {"error": "no such address", "api": f"{SITE}/api/v1"})

    @staticmethod
    def refusal(call):
        try:
            call()
        except Refused as error:
            return error
        return ""

    def do_POST(self):
        path = urlsplit(self.path).path.rstrip("/")
        if path not in ("/mcp", "/sse"):
            return self.send(405, {"error": "use GET"}, headers=[("Allow", "GET")])
        try:  # a Content-Length not a whole number, or below 0, is no body: never a dropped answer nor a thread held by read(-1)
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if size < 0:
            return self.send(400, error_message(message_id=None, code=PARSE_ERROR, text="Content-Length must be a whole number, 0 or more"))
        if size > 1_000_000:
            return self.send(413, error_message(message_id=None, code=INVALID_REQUEST, text="too big"))
        try:
            body = json.loads(self.rfile.read(size) or b"null")
        except (ValueError, UnicodeDecodeError):
            body = None
        if body is None or isinstance(body, (str, int, float, bool)):
            return self.send(400, error_message(message_id=None, code=PARSE_ERROR, text="the body must be a JSON-RPC message"))
        if isinstance(body, list) and not body:
            return self.send(400, error_message(message_id=None, code=INVALID_REQUEST, text="an empty batch"))
        answers = [answer for answer in (handle_message(message=message, rows=self.rows) for message in (body if isinstance(body, list) else [body])) if answer is not None]
        if not answers:
            return self.send(202)
        self.send(200, answers if isinstance(body, list) else answers[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--rows", required=True, help="servers.json, the site's")
    parser.add_argument("--port", type=int, default=9393)
    parser.add_argument("--host", default="127.0.0.1")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    Handler.rows = Rows(options.rows)
    Handler.rows.get()
    httpd = ThreadingHTTPServer((options.host, options.port), Handler)
    httpd.daemon_threads = True
    logger.info("serving on %s:%d", options.host, options.port)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
