#!/usr/bin/env python3
"""
Coinpound rate collector.

Reads each provider's own public page, pulls out the rate it advertises, and
writes rates.json for the app to download. Meant to run once a day.

    python3 collect.py            # writes rates.json next to this file
    python3 collect.py --check    # prints what it found, writes nothing

Rules it follows so a broken page can never put a wrong number in the app:
  * A figure is only accepted if it falls inside that product's plausible range.
  * If a page cannot be read or the pattern no longer matches, the previous
    value is kept with its old "checked" date, so the app shows it as stale.
  * It never tries to get past a site's bot protection. Providers that block
    automated readers (Revolut, PeerBerry) are simply not collected.

Only the standard library is used, so it runs anywhere Python 3 does.
"""

import datetime
import html
import json
import pathlib
import re
import sys
import urllib.request

OUT = pathlib.Path(__file__).with_name("rates.json")
AGENT = "Mozilla/5.0 (compatible; rate-collector; once daily)"

# id: the product id in Catalogue.swift
# field: "rate" (what every customer earns) or "welcomeRate" (new customers only)
# patterns: tried in order against the page's visible text, decimal commas already turned into points
# range: figures outside it are rejected
SOURCES = [
    {
        "id": "neverless", "field": "rate",
        "url": "https://neverless.com/en-eea/invest",
        "patterns": [r"currently returning (\d+\.\d+)%", r"already earning (\d+\.\d+)% AER"],
        "range": (1, 20),
    },
    {
        # After Wise's yearly fee. The same page lists GBP and USD, so the pattern is tied to EUR.
        "id": "wise-interest", "field": "rate",
        "url": "https://wise.com/es/interest/",
        "patterns": [r"(\d+\.\d+) ?% en EUR Después de la comisión anual", r"Abre una cuenta EUR (\d+\.\d+) ?%"],
        "range": (0, 6),
    },
    {
        # Urbanitae's own average for finished equity projects; its loans are listed next to it.
        "id": "urbanitae", "field": "rate",
        "url": "https://urbanitae.com/es/estadisticas/",
        "patterns": [r"proyectos finalizados (\d+(?:\.\d+)?) ?% Plusvalía"],
        "range": (3, 25),
    },
    {
        "id": "mintos", "field": "rate",
        "url": "https://www.mintos.com/en/statistics/",
        "patterns": [r"(\d+\.\d+)% current average interest rate"],
        "range": (3, 20),
    },
    {
        "id": "bondora", "field": "rate",
        "url": "https://goandgrow.eu/en/",
        "patterns": [r"earn(?:ing)? up to (\d+(?:\.\d+)?)%"],
        "range": (2, 12),
    },
    {
        "id": "pibank", "field": "rate",
        "url": "https://www.pibank.es/cuenta-remunerada/",
        "patterns": [r"Cuenta Remunerada Pibank (\d+\.\d+)% TAE", r"Remuneración al (\d+\.\d+)% TAE"],
        "range": (0, 6),
    },
    {
        "id": "raisin-bienvenida", "field": "welcomeRate",
        "url": "https://www.raisin.com/es-es/s/cuenta-bienvenida/",
        "patterns": [r"(\d+\.\d+) ?% TAE durante tres meses", r"Cuenta Bienvenida ofrece un (\d+\.\d+) ?% TAE"],
        "range": (0.5, 8),
    },
    {
        "id": "openbank-remunerada", "field": "welcomeRate",
        "url": "https://www.openbank.es/cuenta-remunerada",
        "patterns": [r"Cuenta Remunerada Openbank\D{0,40}(\d+\.\d+)% TAE"],
        "range": (0.5, 8),
    },
    {
        "id": "myinvestor-remunerada", "field": "welcomeRate",
        "url": "https://myinvestor.es/cuentas-tarjetas/cuentas/",
        "patterns": [r"llévate un (\d+(?:\.\d+)?) ?% TAE", r"Cuenta remunerada al (\d+(?:\.\d+)?) ?%"],
        "range": (0.5, 8),
    },
    {
        "id": "myinvestor-remunerada", "field": "rate",
        "url": "https://myinvestor.es/cuentas-tarjetas/cuentas/",
        "patterns": [r"(\d+(?:\.\d+)?) ?% TAE Si no inviertes"],
        "range": (0, 6),
    },
]


# Daily prices of the index funds, so the app can show how each one moved on its last trading day.
# Funds are priced once a day, after the markets close, so there is nothing fresher to read.
# Yahoo Finance has no official API: this is the chart data its own pages load, and it can change.
PRICES = [
    {"id": "fidelity-msci-world", "symbol": "0P0001CLDK.F"},   # Fidelity MSCI World Index EUR P Acc
    {"id": "ishares-developed", "symbol": "0P0001AINF.F"},     # iShares Developed World Index (IE) D Acc EUR
]
# A fund of a thousand companies does not move more than this in a day; a bigger figure is a data error.
LARGEST_DAILY_MOVE = 15


def read_price(symbol: str):
    """The latest daily price and how far it moved from the one before, in percent."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1mo&interval=1d"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read())["chart"]["result"][0]
        closes = result["indicators"]["quote"][0]["close"]
        days = [(stamp, close) for stamp, close in zip(result["timestamp"], closes) if close]
    except Exception as error:  # network trouble, a changed format, an unknown symbol
        return None, f"could not read the price ({error})"
    if len(days) < 2:
        return None, "fewer than two daily prices"
    (_, before), (stamp, last) = days[-2], days[-1]
    change = (last / before - 1) * 100
    if abs(change) > LARGEST_DAILY_MOVE:
        return None, f"a move of {change:.1f}% in a day is not plausible"
    date = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).date().isoformat()
    return {"price": round(last, 4), "change": round(change, 3), "priceDate": date}, None


def visible_text(page: str) -> str:
    """The page as a reader sees it: no scripts, styles or tags, single spaces, decimal points."""
    page = re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", page, flags=re.S | re.I)
    page = html.unescape(re.sub(r"<[^>]+>", " ", page))
    page = re.sub(r"\s+", " ", page)
    return re.sub(r"(\d),(\d)", r"\1.\2", page)


def fetch(url: str, cache: dict) -> str:
    if url not in cache:
        request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Accept-Language": "es-ES,es;q=0.9,en;q=0.8"})
        with urllib.request.urlopen(request, timeout=30) as response:
            cache[url] = visible_text(response.read().decode("utf-8", errors="ignore"))
    return cache[url]


def read(source: dict, cache: dict):
    """Returns (value, None) or (None, reason)."""
    try:
        text = fetch(source["url"], cache)
    except Exception as error:  # network trouble, blocks, timeouts
        return None, f"could not open page ({error})"
    for pattern in source["patterns"]:
        match = re.search(pattern, text, flags=re.I)
        if match:
            value = float(match.group(1))
            low, high = source["range"]
            if low <= value <= high:
                return value, None
            return None, f"{value} is outside the plausible range {low} to {high}"
    return None, "the page no longer contains the expected wording"


def main() -> int:
    check_only = "--check" in sys.argv
    today = datetime.date.today().isoformat()
    previous = {}
    if OUT.exists():
        previous = json.loads(OUT.read_text()).get("products", {})

    products = {key: dict(value) for key, value in previous.items()}
    cache, failures = {}, 0

    for source in SOURCES:
        value, problem = read(source, cache)
        label = f'{source["id"]}.{source["field"]}'
        if value is None:
            failures += 1
            print(f"KEPT   {label:38} {problem}")
            continue
        entry = products.setdefault(source["id"], {})
        entry[source["field"]] = value
        entry["checked"] = today
        entry["source"] = source["url"]
        print(f"OK     {label:38} {value}")

    for fund in PRICES:
        quote, problem = read_price(fund["symbol"])
        label = f'{fund["id"]}.price'
        if quote is None:
            print(f"KEPT   {label:38} {problem}")
            continue
        products.setdefault(fund["id"], {}).update(quote)
        print(f"OK     {label:38} {quote['price']} ({quote['change']:+.2f}% on {quote['priceDate']})")

    feed = {
        "updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "products": dict(sorted(products.items())),
    }
    if not check_only:
        OUT.write_text(json.dumps(feed, indent=2, ensure_ascii=False) + "\n")
        print(f"\nWrote {OUT} ({len(products)} products, {failures} kept from before)")
    # Succeed as long as something was read; a total failure usually means no network.
    return 0 if failures < len(SOURCES) else 1


if __name__ == "__main__":
    sys.exit(main())
