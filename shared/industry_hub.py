"""Each Three Companies article's page on the Industry Hub.

The Industry Hub (industry.heechangkang.org, the economy-hub repo) has a page
for about 11,000 listed companies at /industry/companies/<id>, with the
company's sector and industry. `find` looks a company up there through the
site's own public API; `add` puts one it does not list into economy-hub's
data/newsletter-companies.json, which the site merges into its company list,
so the page exists once that commit deploys.

`add` needs ECONOMY_HUB_TOKEN, a GitHub token that can write to economy-hub's
contents; without it a missing company is reported and skipped. Everything
here is non-fatal to the newsletter: an article without its hub line is still
an article.
"""

from __future__ import annotations

import base64
import json
import os
import re
from functools import lru_cache
from typing import Any

import requests

from . import llm

SITE = "https://industry.heechangkang.org"
REPO = "xparadigms/economy-hub"
DATA_PATH = "data/newsletter-companies.json"
MODEL = "claude-haiku-5-5"
HEADERS = {"User-Agent": "TheBrief/1.0 (+https://newsletter.heechangkang.org)"}


def company_id(symbol: str) -> str:
    """The hub's page id for a symbol (companyId in economy-hub's markets.ts)."""
    return re.sub(r"[^a-z0-9-]+", "-", symbol.lower())


def page_url(company: dict[str, Any]) -> str:
    return f"{SITE}/industry/companies/{company['id']}"


@lru_cache(maxsize=1)
def _index() -> list[list[str]]:
    """Every company on the hub: [id, name, symbol, flag, industry name]."""
    resp = requests.get(f"{SITE}/api/v1/search", headers=HEADERS, timeout=60)
    resp.raise_for_status()
    return resp.json()


def _norm(name: str) -> str:
    name = re.sub(r"\(.*?\)", " ", name.lower())
    name = re.sub(
        r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|holdings?|group|"
        r"sa|ag|nv|se|kk|the|class [a-z])\b\.?",
        " ",
        name,
    )
    return re.sub(r"[^a-z0-9]+", " ", name).strip()


def _details(cid: str) -> dict[str, Any] | None:
    resp = requests.get(f"{SITE}/api/v1/companies/{cid}", headers=HEADERS, timeout=60)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    c = resp.json().get("company") or {}
    return {
        "id": c.get("id") or cid,
        "symbol": c.get("symbol"),
        "name": c.get("name"),
        "sector": c.get("sectorName") or "Unclassified",
        "industry": c.get("industryName") or "Unclassified",
    }


def find(name: str, symbols: list[str]) -> dict[str, Any] | None:
    """The company's hub entry — {id, symbol, name, sector, industry} — by any
    of its symbols (NVDA, 9988.HK, 9988), then by name; None when absent."""
    index = _index()
    wanted = {s.upper() for s in symbols if s}
    wanted |= {s.split(".")[0] for s in wanted}
    for cid, _, symbol, *_ in index:
        if symbol.upper() in wanted:
            found = _details(cid)
            if found:
                return found
    key = _norm(name)
    if not key:
        return None
    for cid, hub_name, *_ in index:
        if _norm(hub_name) == key:
            return _details(cid)
    # The hub often keeps the short name: "Toyota" for "Toyota Motor". The
    # longest hub name whose words begin ours, so "Alibaba Health" does not
    # land on "Alibaba" while a longer "Alibaba Health ..." exists.
    words = key.split()
    # Ours the start of a longer hub name, when ours is specific enough
    # (two words or more): "Alibaba Health" → "Alibaba Health Information ...".
    if len(words) >= 2:
        for cid, hub_name, *_ in index:
            if _norm(hub_name).split()[: len(words)] == words:
                return _details(cid)
    best = None
    for cid, hub_name, *_ in index:
        hub = _norm(hub_name).split()
        # A one-word hub name only for a short name of ours: "Toyota" for
        # "Toyota Motor", never "SBI" (Holdings) for "SBI Sumishin Net Bank".
        if len(hub) == 1 and len(words) > 2:
            continue
        if hub and words[: len(hub)] == hub and (best is None or len(hub) > best[0]):
            best = (len(hub), cid)
    return _details(best[1]) if best else None


# ── Adding a company the hub does not list ─────────────────────────────────
def _gh(method: str, path: str, **kw: Any) -> requests.Response:
    token = os.environ["ECONOMY_HUB_TOKEN"]
    return requests.request(
        method,
        f"https://api.github.com/repos/{REPO}/{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=60,
        **kw,
    )


def _repo_json(path: str) -> tuple[Any, str]:
    resp = _gh("GET", f"contents/{path}")
    resp.raise_for_status()
    body = resp.json()
    return json.loads(base64.b64decode(body["content"])), body["sha"]


CLASSIFY_PROMPT = """\
Classify this listed company for a stock-market site. Answer with one JSON \
object and nothing else:
{{"sector": "<sector slug>", "industry": "<industry slug of that sector>", \
"exchange": "<exchange slug, or \\"other\\">", "iso2": "<headquarters country, ISO 3166 alpha-2>", \
"country": "<headquarters country name in English>", "mcap_usd": <market cap in US dollars, a number>}}

Company: {name}
Ticker: {symbol}
Exchange: {exchange}
Country: {country}
Industry as described: {industry}
Market cap as researched: {mcap}

Sectors and their industries (slugs):
{taxonomy}

Exchanges (slugs): {exchanges}
"""


def add(company: dict[str, Any], price: float | None) -> dict[str, Any] | None:
    """Put a company into economy-hub's newsletter list; its hub entry, or None
    when it cannot be added (no token, or the classification failed)."""
    if not os.environ.get("ECONOMY_HUB_TOKEN"):
        print(f"  ⚠ {company.get('name')} is not on the Industry Hub, and ECONOMY_HUB_TOKEN is not set to add it")
        return None
    symbol = (company.get("yahoo_symbol") or company.get("ticker") or "").upper()
    if not symbol:
        return None
    sectors, _ = _repo_json("data/industries.json")
    exchanges, _ = _repo_json("data/exchanges.json")
    taxonomy = "\n".join(
        f"- {s['slug']}: " + ", ".join(i["slug"] for i in s["industries"]) for s in sectors
    )
    reply = llm.complete(
        model=MODEL,
        system="You classify listed companies. Reply with JSON only.",
        user=CLASSIFY_PROMPT.format(
            name=company.get("name"), symbol=symbol, exchange=company.get("exchange"),
            country=company.get("country"), industry=company.get("industry"),
            mcap=company.get("market_cap"), taxonomy=taxonomy,
            exchanges=", ".join(e["slug"] for e in exchanges),
        ),
        max_tokens=400,
        label="hub classify",
    )
    m = re.search(r"\{.*\}", reply, re.S)
    if not m:
        print(f"  ⚠ hub classification was not JSON: {reply[:200]!r}")
        return None
    c = json.loads(m.group(0))
    sector = next((s for s in sectors if s["slug"] == c.get("sector")), None)
    industry = next((i for i in (sector or {}).get("industries", []) if i["slug"] == c.get("industry")), None)
    if not sector or not industry:
        print(f"  ⚠ hub classification outside the taxonomy: {c}")
        return None
    exchange = c.get("exchange") if any(e["slug"] == c.get("exchange") for e in exchanges) else "other"
    slug = re.sub(r"[^a-z0-9]+", "-", (company.get("name") or symbol).lower()).strip("-")
    row = [
        symbol, slug, company.get("name") or symbol, c.get("country") or company.get("country") or "",
        (c.get("iso2") or "").upper(), sector["slug"], industry["slug"], exchange,
        None, float(c.get("mcap_usd") or 0), price, 0, None, None,
    ]

    # Read, append and write in one go; a conflicting write retries once.
    for _ in range(2):
        data, sha = _repo_json(DATA_PATH)
        if any(r[0] == symbol for r in data["companies"]):
            break
        data["companies"].append(row)
        resp = _gh("PUT", f"contents/{DATA_PATH}", json={
            "message": f"Add {company.get('name')} ({symbol}), from The Brief's Three Companies",
            "content": base64.b64encode((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()).decode(),
            "sha": sha,
        })
        if resp.status_code in (200, 201):
            print(f"  ✓ Added {company.get('name')} ({symbol}) to the Industry Hub: {sector['name']} · {industry['name']}")
            break
        if resp.status_code != 409:
            resp.raise_for_status()
    return {
        "id": company_id(symbol), "symbol": symbol, "name": company.get("name"),
        "sector": sector["name"], "industry": industry["name"],
    }


def entry(company: dict[str, Any], price: float | None = None) -> dict[str, Any] | None:
    """The company's hub entry, adding it to the hub first if it is missing."""
    try:
        symbols = [company.get("yahoo_symbol") or "", company.get("ticker") or ""]
        return find(company.get("name") or "", symbols) or add(company, price)
    except Exception as e:  # noqa: BLE001
        print(f"  ⚠ Industry Hub lookup failed (non-fatal): {e}")
        return None


# ── What the article carries ───────────────────────────────────────────────
SECTOR_MARK = "🏭"
LINK_MARK = "🏢"
HEADING = "【セクター・業種】(섹터·업종)"


def label(hub: dict[str, Any]) -> str:
    """"Materials · Gold & precious metals" — the cover line and the closing card."""
    return f"{hub['sector']} · {hub['industry']}"


def closing_lines(hub: dict[str, Any]) -> list[str]:
    """The article's last card: sector and industry, then the page as a button."""
    return [HEADING, f"{SECTOR_MARK} {label(hub)}", f"{LINK_MARK} {page_url(hub)}"]
