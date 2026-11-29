#!/usr/bin/env python3
"""Three Companies — a daily public company newsletter, in Japanese.

Three listed companies a day: two that were in the news over the last 30 days
and one wildcard. Each company is its own article, written in Japanese with a
full Korean translation under every paragraph and furigana on the Japanese,
the same reading format as Business Insight.

Three passes, because each one fails differently:

1. Research. Claude with the web search tool picks the companies and gathers
   the last 30 days of news, with dates, figures and URLs. Nothing about a
   price or an event may come from the model's memory.
2. Prices. Yahoo Finance's daily closes give the last close and the 30 day,
   six month and one year changes by arithmetic rather than by search, so the
   numbers in the basic info line are computed, not recalled. If Yahoo does
   not answer for a symbol, the researched figures are used instead.
3. Writing. One call writes all three companies, so they read as one
   edition, and the script splits it into three articles.

Links are verified the way every other generator verifies them: a 🔗 line
survives only if its URL came back from the web search.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import anthropic
import requests

# The workflow runs with this project as the working directory, so the repo root
# is not importable. Python only puts the *script's* directory on sys.path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from shared import industry_hub, audio, furigana, issue as issue_row, llm, plaintext, sources, store  # noqa: E402

SECTION = "stocks"
SERIES = "Three Companies"
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
KST = timezone(timedelta(hours=9))
EDITION = int(os.environ.get("EDITION", "1"))
MODEL = "claude-sonnet-4-6"

# Companies inside this window are not picked again. Titles carry the ticker,
# so the last 30 days of titles are the exclusion list.
REPEAT_WINDOW_DAYS = 30

DIVIDER = "━━━━━━━━━━━━━━━━━━━━━━━━━━"


# ── Pass 1: research ────────────────────────────────────────────────────────
RESEARCH_SYSTEM = """\
You are the research desk for a daily public company newsletter read by senior \
bank executives in Korea. You find facts; someone else writes. Use the web \
search tool for every price, market cap and event. Never rely on memory for \
prices or events: if a search does not confirm something, leave it out.\
"""

# What research hands the writer, for the daily three and a request alike.
JSON_SHAPE = """\
{
  "backdrop": "4 to 6 sentences of macro facts for today with dates and sources",
  "companies": [
    {
      "name": "Company name as it is usually written in English",
      "ticker": "ticker as usually quoted, e.g. NVDA, 005930, 7203",
      "exchange": "e.g. NASDAQ, KRX, TSE, HKEX",
      "yahoo_symbol": "the Yahoo Finance symbol, e.g. NVDA, 005930.KS, 7203.T, 0700.HK",
      "currency": "USD, KRW, JPY ...",
      "role": "hot or wildcard",
      "industry": "the industry in a few words",
      "country": "headquarters country",
      "market_cap": "approximate market cap with currency and a USD figure, with source",
      "valuation": "one valuation or yield figure with source, e.g. forward P/E or dividend yield",
      "price_note": "latest close and date as a source reports it",
      "events": ["YYYY-MM-DD: what happened, with figures, per SOURCE"],
      "industry_notes": "how the sector works and where this company sits in it",
      "why_notes": "implications for markets, policy, the wider economy, and Korea, Japan and Asia where relevant",
      "urls": ["the URLs of the pages the facts above came from"]
    }
  ]
}
"""

RESEARCH_PROMPT = """\
Today is {today} (Korea time). Research today's edition.

First search current market news to understand the macro setting: rates, \
energy, AI capex, US China trade, Asian markets.

Then pick three public companies from any exchange:
1. Two must be "hot" in the last 30 days: a major earnings event, deal, \
regulatory action, contract, index inclusion, sharp price move, or heavy news \
flow. Prefer companies whose news connects to a live macro theme (rates, \
energy, AI capex, US China trade, Asia).
2. The third is a wildcard chosen on judgment, with no criteria.
3. Vary market cap. At most one company above $500 billion. Include at least \
one company below $20 billion unless today's news makes that unreasonable.
4. Rotate sectors and geographies. The three should be in three different \
industries.
5. Do not pick any company covered in the last {window} days:
{recent}

For each company, search for its latest price, market cap and news from the \
last 30 days. Record dates and figures exactly as the sources state them, and \
note which source said what.

Finish with ONLY a JSON object, no prose before or after, in this shape:
{shape}
"""

# The basic search tool, not web_search_20260209. The newer one filters results
# in a code sandbox, and the model used that sandbox to try fetching prices
# itself: with no network there, each attempt hung for three to five minutes
# and a dry run ran past its 30 minute timeout. Prices come from Yahoo below.
# A reader's request from the Stocks page: one company, named by ticker or name.
REQUEST_PROMPT = """\
Today is {today} (Korea time). A reader asked for an article on this company:

    {request}

Identify the listed company they mean. If the text is a ticker, use the \
company that trades under it; if it could be several, pick the most widely \
followed listing. If no public company matches, finish with \
{{"backdrop": "", "companies": []}} and nothing else.

First search current market news to understand the macro setting: rates, \
energy, AI capex, US China trade, Asian markets. Then search for the company's \
latest price, market cap and news from the last 30 days. Record dates and \
figures exactly as the sources state them, and note which source said what.

Finish with ONLY a JSON object, no prose before or after, in the same shape as \
below, with exactly one entry in "companies" and "role" set to "request":
{shape}
"""

WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 12}


def _last_json_object(text: str) -> dict[str, Any] | None:
    """The last top-level JSON object in `text` that has a companies list.

    Search results arrive as text blocks too, and the model sometimes talks
    before the JSON, so the object is found by decoding rather than by slicing.
    """
    decoder = json.JSONDecoder()
    found = None
    i = text.find("{")
    while i != -1:
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict) and "companies" in obj:
            found = obj
        i = text.find("{", end)
    return found


# Research on the subscription runs on Sonnet 5: through Claude Code, Sonnet
# 4.6 cannot hold a multi-turn search session (see llm.claude_code_search).
SUBSCRIPTION_RESEARCH_MODEL = "claude-sonnet-5"


def _validated(text: str, request: str | None) -> dict[str, Any]:
    data = _last_json_object(text)
    if data is None:
        raise RuntimeError(f"research did not end in JSON: {text[-800:]!r}")
    companies = data.get("companies") or []
    expected = 1 if request else 3
    if request and not companies:
        raise RuntimeError(f"no listed company matches {request!r}")
    if len(companies) != expected:
        raise RuntimeError(
            f"research returned {len(companies)} companies, expected {expected}"
        )
    return data


def research(
    today: str, recent: list[str], request: str | None = None
) -> tuple[dict[str, Any], set[str]]:
    """Pick three companies, or look up the requested one, and gather their
    facts. Returns (research, URLs seen).

    On the Claude subscription first when the workflow provides one, then the
    API. A request for a company that does not exist fails on either path the
    same way, so that error is not retried.
    """
    prompt = (
        REQUEST_PROMPT.format(today=today, request=request, shape=JSON_SHAPE)
        if request
        else RESEARCH_PROMPT.format(
            today=today,
            window=REPEAT_WINDOW_DAYS,
            recent="\n".join(f"   - {t}" for t in recent) or "   (none yet)",
            shape=JSON_SHAPE,
        )
    )
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        try:
            text, urls, usage = llm.claude_code_search(
                SUBSCRIPTION_RESEARCH_MODEL, RESEARCH_SYSTEM, prompt
            )
            print(usage.line("research"))
            data = _validated(text, request)
            print(f"  {len(urls)} URLs from search")
            return data, urls
        except llm.ClaudeCodeError as e:
            print(f"  ⚠ subscription research failed, using the API key instead: {e}")
        except RuntimeError as e:
            if request and "no listed company" in str(e):
                raise
            print(f"  ⚠ subscription research unusable, using the API key instead: {e}")
    return _research_api(prompt, request)


def _research_api(prompt: str, request: str | None) -> tuple[dict[str, Any], set[str]]:
    # A hard ceiling per request: without one a stalled stream sat until the
    # job's 30 minute timeout, with nothing in the log to say where.
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=600, max_retries=1)
    started = time.monotonic()
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    urls: set[str] = set()
    text_parts: list[str] = []

    # A server tool loop can stop at pause_turn; sending the turn back as it
    # stands lets it carry on. Bounded so a stuck loop cannot bill forever.
    for _ in range(6):
        with client.messages.stream(
            model=MODEL,
            max_tokens=16000,
            system=RESEARCH_SYSTEM,
            tools=[WEB_SEARCH_TOOL],
            messages=messages,
        ) as stream:
            for event in stream:
                if event.type == "content_block_start":
                    kind = event.content_block.type
                    if kind != "text":
                        print(f"  [{time.monotonic() - started:5.0f}s] {kind}")
            final = stream.get_final_message()
        for block in final.content:
            if block.type == "server_tool_use":
                print(f"    search: {(block.input or {}).get('query', block.input)}")
        u = final.usage
        print(f"  research: {u.input_tokens:,} in, {u.output_tokens:,} out, stop={final.stop_reason}")

        for block in final.content:
            if block.type == "web_search_tool_result" and isinstance(block.content, list):
                urls.update(r.url for r in block.content if getattr(r, "url", None))
            elif block.type == "text":
                text_parts.append(block.text)
                for c in getattr(block, "citations", None) or []:
                    if getattr(c, "url", None):
                        urls.add(c.url)

        if final.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": final.content})

    data = _validated("".join(text_parts), request)
    print(f"  {len(urls)} URLs from search")
    return data, urls


# ── Pass 2: prices ──────────────────────────────────────────────────────────
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=2y&interval=1d"


def _close_on_or_before(series: list[tuple[date, float]], target: date) -> float | None:
    earlier = [c for d, c in series if d <= target]
    return earlier[-1] if earlier else None


def price_facts(symbol: str) -> dict[str, Any] | None:
    """Last close and 30 day / 6 month / 1 year changes from daily closes."""
    try:
        resp = requests.get(
            YAHOO.format(symbol=symbol),
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=20,
        )
        resp.raise_for_status()
        result = resp.json()["chart"]["result"][0]
        closes = result["indicators"]["quote"][0]["close"]
        series = [
            (datetime.fromtimestamp(t, timezone.utc).date(), c)
            for t, c in zip(result["timestamp"], closes)
            if c is not None
        ]
    except Exception as e:  # noqa: BLE001 — the researched figures still stand
        print(f"  ⚠ Yahoo {symbol}: {e}")
        return None
    if len(series) < 30:
        print(f"  ⚠ Yahoo {symbol}: only {len(series)} closes")
        return None

    last_day, last = series[-1]
    year = [c for d, c in series if d > last_day - timedelta(days=365)]

    def change(days: int) -> str | None:
        then = _close_on_or_before(series, last_day - timedelta(days=days))
        return f"{(last / then - 1) * 100:+.0f}%" if then else None

    meta = result.get("meta", {})
    return {
        "symbol": symbol,
        "currency": meta.get("currency"),
        "last_close": round(last, 2),
        "last_close_date": last_day.isoformat(),
        "change_30d": change(30),
        "change_6m": change(182),
        "change_1y": change(365),
        "range_52w": f"{min(year):,.2f} to {max(year):,.2f} (daily closes)",
    }


# ── Pass 3: writing ─────────────────────────────────────────────────────────
WRITE_SYSTEM = """\
You write "Three Companies", a daily public company newsletter in Japanese, for \
senior readers such as bank executives who read Japanese at roughly N2 and \
Korean natively.

WRITING RULES
- Clear, direct, professional sentences. State who is doing what and why it \
matters. No vague or metaphorical phrasing.
- No rhetorical contrast constructions such as 「XではなくY」「XというよりY」, or \
their Korean equivalents 「X가 아니라 Y」. Say what the company does.
- Never mention the reader or the audience (no 「銀行幹部にとって」「투자자에게」). \
State the implication itself.
- Every paragraph has at most two sentences. A part that needs more is written \
as several short paragraphs, each followed by its own Korean.
- Never use em dashes, en dashes or hyphens anywhere: no —, –, ―, ‐ or -. \
Write "30 day" and "long term" style compounds without a hyphen, and write \
negative moves in words (約9%下落). The katakana long vowel mark ー is fine.
- Institution and company names are written in English only, exactly as the \
institution writes them in English, in both languages: Bank of Korea, Federal \
Reserve, Bank of Japan, Samsung Electronics. Never add a Japanese or Korean \
name in parentheses.
- Round percentages and mark them approximate: 約12%上昇 / 약 12% 상승.
- Dollar amounts use US stock market notation in BOTH languages: $ and \
K, M, B or T, e.g. $66B, $10.6M, $1.2T, and share prices as $13.59. Never \
億, 兆, 万, 억, 조 or 만 with dollars, and never USD, ドル or 달러 spelled out: \
USD 660億 and 660억 달러 are both wrong, $66B is right. Other dollar and euro \
currencies work the same way with their symbol: A$42B, €3.5B, £1.2B. Korean \
won and Japanese yen amounts may keep their own units (1,360兆ウォン, 1,360조 \
원, 37兆円), but market cap always also gets a $ figure.
- Attribute figures and claims to their sources in plain prose (Reutersによると).
- Never give investment recommendations. No 買い, 売り or target prices of your own.
- Use only facts from the research and price data you are given. Prices are \
approximate closing levels of the most recent trading day.

LANGUAGES
- Japanese: natural business Japanese, です・ます体. Real market vocabulary: \
時価総額, 決算, 受注, 設備投資, 利回り.
- Korean: 평어체. Every Korean sentence ends in the plain declarative form \
(~다 / ~이다 / ~했다), the register Korean newspapers use. Never ~습니다 or ~요.
- Every Japanese paragraph is followed by a FULL Korean translation with the \
same number of sentences, in the same order, carrying every name, number and \
qualifier. A Korean paragraph shorter than its Japanese is a defect.\
"""

WRITE_PROMPT = """\
Write today's edition, {weekday}. Output plain text only, no Markdown.

Use exactly this layout. Lines in CAPITALS followed by a colon are markers the \
script reads; keep them exactly. There is no separate macro backdrop section: \
use the research backdrop only where it explains a company's own story.

{company_order}

=== COMPANY ===
TITLE: Company Name (TICKER): A Short Descriptive Subtitle In Title Case
BASIC:
・[Japanese bullets, one figure per line, each line starting with ・ and \
written as a short です phrase, in this order:]
・終値は $137.10 です（9月25日）
・時価総額は約 $422B です
・過去30日間の変化は約8%下落です
・過去6カ月の変化は約2%下落です
・過去1年の変化は約53%下落です
・52週レンジは $114.99 から $313.00 です
・PER は約21.9倍です [or one other valuation or yield figure; leave this \
line out if there is none]
📝 한국어 번역:
・[the same bullets in Korean, same order, one per line: ・종가는 $137.10이다(9월 25일), ・시가총액은 약 $422B이다]
[Use the PRICE DATA where it is given; otherwise the researched figures. The \
figures above are an example of the form only. Every Japanese bullet keeps its \
です so it reads as Japanese; a bare label like 「終値：$137.10」 does not.]
WHAT:
[Japanese: the single most important event of the last 30 days, with its \
date and figures. ONE paragraph of TWO sentences and 150 characters at most, \
followed by its Korean translation under 📝 한국어 번역: — it is read on one \
story card.]
INDUSTRY:
[Japanese: how the sector works and where this company sits in it. THREE \
sentences and 280 characters at most, in paragraphs of at most TWO sentences \
each, each followed by its Korean translation.]
WHY:
[Japanese: implications for markets, policy, the wider economy, and where \
relevant for Korea, Japan and Asia. THREE sentences and 270 characters at \
most, in paragraphs of at most TWO sentences each, each followed by its \
Korean translation.]
SOURCES:
🔗 [URL from this company's research, copied exactly]
🔗 [one to three lines]

LENGTH: the caps above are hard limits; count before you finish. WHAT, \
INDUSTRY and WHY together come to about 620 to 700 Japanese characters. \
Cut background before cutting figures. The TITLE is English, in Title Case, \
with no hyphens or dashes.

--- RESEARCH ---
{research}

--- PRICE DATA (computed from daily closes) ---
{prices}
"""

_DASHES = str.maketrans({"—": "、", "–": "、", "―": "、", "‐": " ", "‑": " "})
_ASCII_HYPHEN = re.compile(r"(?<=[0-9A-Za-z]) ?- ?(?=[0-9A-Za-z])")


def _no_dashes(line: str, *, japanese: bool) -> str:
    """Enforce the no dash rule the model sometimes forgets. Links are exempt."""
    if line.lstrip().startswith(sources.MARKER):
        return line
    if not japanese:
        line = line.replace(" — ", ", ").replace(" – ", ", ")
    line = line.translate(_DASHES)
    return _ASCII_HYPHEN.sub(" ", line)


THREE_ORDER = "Then three company blocks, in this order: the two hot companies, then the wildcard."
ONE_ORDER = "Then one company block, for the company in the research."


def write_edition(
    data: dict[str, Any], prices: list[dict | None], weekday: str, count: int = 3
) -> str:
    return llm.complete(
        model=MODEL,
        system=WRITE_SYSTEM,
        user=WRITE_PROMPT.format(
            weekday=weekday,
            company_order=THREE_ORDER if count == 3 else ONE_ORDER,
            research=json.dumps(data, ensure_ascii=False, indent=2),
            prices=json.dumps(
                [p for p in prices if p], ensure_ascii=False, indent=2
            ) or "(none: use the researched figures)",
        ),
        max_tokens=20000,
        label="write",
    )


# Hard limits per part, checked after writing: (max sentences, max characters)
# of Japanese. 20% under the first edition, which averaged 240, 460, 490 and
# 460 characters for these four parts. The model reads budgets in the prompt as
# suggestions, so they are measured and sent back instead.
# BASIC is bullets, one figure per line, so its "sentences" are lines.
# Cut by about 30% again on 2026-11-23, with WHAT down to one story card.
LIMITS = {"BASIC": (8, 260), "WHAT": (2, 150), "INDUSTRY": (3, 280), "WHY": (3, 270)}
# And per paragraph, for the prose parts: each Japanese paragraph is one line,
# and a paragraph with its Korean is what a story card shows, so a third
# sentence is what overflows one. BASIC is bullets and has no paragraphs.
PARAGRAPH_SENTENCES = 2
PROSE_PARTS = ("WHAT", "INDUSTRY", "WHY")
BANNED = {
    "ではなく": "a 「XではなくY」 contrast",
    "というより": "a 「XというよりY」 contrast",
    "가 아니라": "a 「X가 아니라 Y」 contrast",
    "이 아니라": "a 「X이 아니라 Y」 contrast",
    "銀行幹部": "a mention of the reader or audience",
    "読者": "a mention of the reader or audience",
}


def _japanese(lines: list[str]) -> list[str]:
    # Not has_japanese_chars alone: a Korean bullet's ・ is in the katakana block.
    return [
        line
        for line in lines
        if furigana.has_japanese_chars(line) and not furigana.has_korean_chars(line)
    ]


def problems(companies: list[tuple[str, dict[str, list[str]]]]) -> list[str]:
    """Every part over its limit, every paragraph over two sentences and every
    banned phrase, as instructions."""
    found = []
    for title, sections in companies:
        name = title.split(":")[0]
        for key, (max_sentences, max_chars) in LIMITS.items():
            ja = _japanese(sections.get(key, []))
            chars = sum(len(line) for line in ja)
            sentences = sum(max(line.count("。"), 1) for line in ja)
            if sentences > max_sentences or chars > max_chars:
                found.append(
                    f"{name}, {key}: {sentences} sentences and {chars} Japanese "
                    f"characters. Cut it to at most {max_sentences} sentences and "
                    f"{max_chars} characters, and cut its Korean to match."
                )
        for key in PROSE_PARTS:
            ja = _japanese(sections.get(key, []))
            long = [line.count("。") for line in ja if line.count("。") > PARAGRAPH_SENTENCES]
            if long:
                found.append(
                    f"{name}, {key}: {len(long)} paragraph(s) of {max(long)} sentences. "
                    f"Split every paragraph into paragraphs of at most "
                    f"{PARAGRAPH_SENTENCES} sentences, each followed by its own "
                    f"📝 한국어 번역: and the Korean of just those sentences."
                )
        text ="\n".join(line for lines in sections.values() for line in lines)
        dollars = sorted(set(m.group(0) for m in _DOLLAR_IN_LOCAL_UNITS.finditer(text)))
        if dollars:
            found.append(
                f"{name}: write every dollar amount as $ with K, M, B or T in both "
                f"languages ($66B, $10.6M, $13.59), never {', '.join(dollars[:4])}."
            )
        for phrase, what in BANNED.items():
            if phrase in text:
                found.append(f"{name}: remove {what} ({phrase}); state the point directly.")
    return found


REVISE_PROMPT = """\
Here is a draft in the required layout, followed by the problems a check found. \
Return the whole draft again in exactly the same layout with every problem \
fixed. Change nothing else: keep the markers, titles, figures, dates, sources \
and 🔗 lines. Every Korean paragraph stays a full translation of the Japanese \
above it.

--- PROBLEMS ---
{problems}

--- DRAFT ---
{draft}
"""


def revise(draft: str, found: list[str]) -> str:
    return llm.complete(
        model=MODEL,
        system=WRITE_SYSTEM,
        user=REVISE_PROMPT.format(problems="\n".join(f"- {p}" for p in found), draft=draft),
        max_tokens=20000,
        label="revise",
    )


# ── Assembly ────────────────────────────────────────────────────────────────
PARTS = [
    ("BASIC", "【基本情報】(기본 정보)"),
    ("WHAT", "【直近30日の動き】(최근 30일의 움직임)"),
    ("INDUSTRY", "【業界の構造】(산업 구조)"),
    ("WHY", "【なぜ重要か】(왜 중요한가)"),
]
_MARKER = re.compile(r"^(BACKDROP|BASIC|WHAT|INDUSTRY|WHY|SOURCES):\s*$")


def _sections(block: str) -> dict[str, list[str]]:
    """Lines under each MARKER: line, keyed by marker."""
    out: dict[str, list[str]] = {}
    key = None
    for raw in block.split("\n"):
        line = raw.strip()
        m = _MARKER.match(line)
        if m:
            key = m.group(1)
            out[key] = []
        elif key and line:
            out[key].append(line)
    return out


# Amounts the two languages must agree on: $66B-style figures, and the 兆/億
# units kept for won and yen. Not followed by a Latin letter, so "$3Bn" or a
# word starting with B is not read as a unit.
_AMOUNT = re.compile(r"([0-9][0-9,.]*)\s*(兆|億|조|억|K|M|B|T)(?![A-Za-z])")
_UNIT = {"兆": "T", "조": "T", "億": "H", "억": "H", "K": "K", "M": "M", "B": "B", "T": "T"}
# Dollars written in Japanese or Korean units, which the edition must not do.
_DOLLAR_IN_LOCAL_UNITS = re.compile(
    r"(?:USD|US\$|\$)\s?[0-9][0-9,.]*\s?(?:兆|億|万|조|억|만)"
    r"|[0-9][0-9,.]*\s?(?:兆|億|万|조|억|만)\s?(?:ドル|달러|米ドル)"
    r"|USD\s?[0-9]"
)


def check_amounts(title: str, sections: dict[str, list[str]]) -> int:
    """Warn where a section's Korean amounts differ from its Japanese.

    Both languages write dollars as $66B and won and yen in the same 兆/億
    units, so the numerals must match. The first edition published USD 965億
    above a correct USD 9,650억; the model had converted the Korean carefully
    and the Japanese carelessly. Logged rather
    than fatal: the run should publish, and the log says what to fix.
    """
    problems = 0

    def amounts(lines: list[str]) -> list[tuple[str, str]]:
        return sorted(
            (n.replace(",", ""), _UNIT[u]) for t in lines for n, u in _AMOUNT.findall(t)
        )

    # Per section rather than per paragraph pair: BASIC is a run of Japanese
    # bullets followed by a run of Korean ones, with no pairing line by line.
    for key, lines in sections.items():
        # Korean first: a Korean bullet's ・ is in the katakana block, so
        # has_japanese_chars alone would count it as Japanese.
        ko = [t for t in lines if furigana.has_korean_chars(t)]
        ja = [t for t in lines if furigana.has_japanese_chars(t) and t not in ko]
        if amounts(ja) != amounts(ko):
            problems += 1
            print(f"  ⚠ {title[:40]} {key}: amounts differ, JA {amounts(ja)} vs KO {amounts(ko)}")
    return problems


def _clean(lines: list[str]) -> list[str]:
    return [
        _no_dashes(line, japanese=furigana.has_japanese_chars(line)) for line in lines
    ]


def split_edition(
    text: str, expected: int = 3
) -> list[tuple[str, dict[str, list[str]]]]:
    """[(title, sections)] from the writer's output."""
    _, *blocks = text.split("=== COMPANY ===")
    companies = []
    for block in blocks:
        m = re.search(r"^TITLE:\s*(.+)$", block, re.M)
        if not m:
            raise RuntimeError(f"company block without a TITLE line: {block[:200]!r}")
        title = _no_dashes(m.group(1).strip(), japanese=False)
        companies.append((title, {k: _clean(v) for k, v in _sections(block).items()}))
    if len(companies) != expected:
        raise RuntimeError(f"writer returned {len(companies)} companies, expected {expected}")
    return companies


def article_text(
    header: str, sections: dict[str, list[str]], hub: dict[str, Any] | None = None
) -> str:
    """One company as the plain-text format plaintext.to_notion_blocks reads,
    ending on its sector and industry and its Industry Hub page when known."""
    lines = [header]
    for key, heading in PARTS:
        lines += [DIVIDER, heading, *sections.get(key, [])]
    links = [line for line in sections.get("SOURCES", []) if line.startswith(sources.MARKER)]
    if links:
        lines += [DIVIDER, "【出典】(출처)", *links]
    if hub:
        lines += [DIVIDER, *industry_hub.closing_lines(hub)]
    return "\n".join(lines)


def research_for(title: str, data: dict[str, Any], i: int) -> int:
    """Which researched company a written article is about: by the ticker in
    its title, then its name, then its position."""
    companies = data["companies"]
    m = re.search(r"\(([^)]+)\)", title)
    tickers = {t.strip().upper() for t in (m.group(1).split(",") if m else [])}
    for k, c in enumerate(companies):
        if {(c.get("ticker") or "").upper(), (c.get("yahoo_symbol") or "").upper()} & tickers:
            return k
    for k, c in enumerate(companies):
        if (c.get("name") or "~").lower().split()[0] in title.lower():
            return k
    return min(i, len(companies) - 1)


# ── Main ────────────────────────────────────────────────────────────────────
def _recent_companies() -> list[str]:
    if not store.configured():
        return []
    # Three articles a day, so a 30 day window is up to ~90 titles.
    return store.recent_titles(SECTION, limit=3 * REPEAT_WINDOW_DAYS)


def run() -> None:
    now = datetime.now(KST)
    today_iso = now.strftime("%Y-%m-%d")
    weekday = now.strftime("%A, %B %-d, %Y")
    # Set when a reader asked for a company from the Stocks page.
    request = (os.environ.get("COMPANY") or "").strip() or None
    headline = (
        f"Three Companies: On Request · {weekday}"
        if request
        else f"Three Companies, Three Industries: {weekday}"
    )
    count = 1 if request else 3
    dry_run = "--dry-run" in sys.argv
    print(f"▸ {headline} (edition {EDITION}{f', request {request!r}' if request else ''})")

    recent = [] if request else _recent_companies()
    print(f"▸ Researching with web search ({len(recent)} recent titles excluded)...")
    data, urls = research(weekday, recent, request)
    for c in data["companies"]:
        print(f"  {c.get('role', '?'):8} {c.get('name')} ({c.get('yahoo_symbol')}) · {c.get('industry')}")

    print("▸ Price history from Yahoo Finance...")
    prices = [price_facts(c.get("yahoo_symbol") or "") for c in data["companies"]]
    for p in prices:
        if p:
            print(f"  {p['symbol']}: {p['last_close']} {p['currency']} on {p['last_close_date']}, "
                  f"30d {p['change_30d']}, 6m {p['change_6m']}, 1y {p['change_1y']}")

    print("▸ Writing...")
    draft = write_edition(data, prices, weekday, count)
    companies = split_edition(draft, count)
    found = problems(companies)
    if found:
        print(f"▸ Revising for {len(found)} problem(s):")
        for p in found:
            print(f"  - {p}")
        try:
            revised = split_edition(revise(draft, found), count)
            left = problems(revised)
            print(f"  {len(left)} left after revision")
            # Keep the revision unless it made things worse; never lose a run
            # to a revision that came back malformed.
            if len(left) <= len(found):
                companies = revised
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ revision failed, keeping the draft: {e}")

    for title, sections in companies:
        check_amounts(title, sections)

    # Each company's page on the Industry Hub, added there if it is missing:
    # its sector and industry go on the cover and the last card.
    print("▸ Industry Hub...")
    hubs: list[dict[str, Any] | None] = []
    for i, (title, _) in enumerate(companies):
        k = research_for(title, data, i)
        p = prices[k] if k < len(prices) else None
        usd = p.get("last_close") if p and p.get("currency") == "USD" else None
        hub = industry_hub.entry(data["companies"][k], usd)
        hubs.append(hub)
        print(f"  {title.split(':')[0]}: " + (f"{industry_hub.label(hub)} · {industry_hub.page_url(hub)}" if hub else "none"))

    articles: list[tuple[int | str, str, str]] = []
    if request:
        # A request has no issue number and no place in the day's three. Its
        # run_key part is the symbol, so asking for the same company twice in a
        # day rewrites that one article instead of adding a second.
        symbol = re.sub(r"[^a-z0-9]", "", (data["companies"][0].get("yahoo_symbol") or "").lower())
        title, sections = companies[0]
        text = sources.attach(article_text(headline, sections, hubs[0]), [
            {"url": u} for u in urls
        ])
        articles.append((f"q{symbol or 'x'}", f"[{SERIES} · On Request] ({title})", text, hubs[0]))
    else:
        number = int(os.environ.get("ISSUE_NUMBER") or 0) or store.next_issue_number(
            SECTION, today_iso, EDITION
        )
        for part, (title, sections) in enumerate(companies, start=1):
            hub = hubs[part - 1]
            text = sources.attach(article_text(f"{headline} · {part}/3", sections, hub), [
                {"url": u} for u in urls
            ], label=f"links {part}/3")
            articles.append((part, f"[{SERIES} #{number} · {part}/3] ({title})", text, hub))

    if dry_run:
        for _, raw_title, text, _ in articles:
            print("\n" + "=" * 60 + f"\n{raw_title}\n" + "=" * 60 + f"\n{text}")
        print("\n(dry run — nothing written)")
        return

    # Stored last to first: the list orders a day by published_at, newest on
    # top, so writing part 1 last puts it first.
    for part, raw_title, text, hub in reversed(articles):
        print(f"▸ {raw_title}")
        blocks = plaintext.to_notion_blocks(text)
        try:
            blocks = furigana.augment(
                blocks, variant="sections", api_key=ANTHROPIC_API_KEY, group_by_story=True
            )
        except Exception as e:  # noqa: BLE001 — publish without furigana rather than not at all
            print(f"  ⚠ Furigana failed (non-fatal): {e}")

        row = issue_row.build_row(
            section=SECTION,
            issue_date=today_iso,
            raw_title=raw_title,
            notion_blocks=blocks,
            source_text=text,
            source_format="plain",
            edition=EDITION,
            part=part,
            # The cover's line under the title: "Materials · Gold & precious metals".
            summary=industry_hub.label(hub) if hub else None,
        )
        try:
            print(f"  ✓ Audio: {audio.attach_audio(row['blocks'], 'ja')} block(s)")
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠ Audio failed (non-fatal): {e}")

        stored = store.upsert_issue(row)
        if stored.get("slug"):
            print(f"  ✓ Stored: {SECTION}/{stored['slug']}")
            store.ping_revalidate(SECTION, stored["slug"])

    for _, raw_title, text, _ in articles:
        print("\n" + "=" * 60 + f"\n{raw_title}\n" + "=" * 60 + f"\n{text}")


if __name__ == "__main__":
    run()
