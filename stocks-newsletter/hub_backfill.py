#!/usr/bin/env python3
"""Give already-published Three Companies articles what new ones are written
with: the sector and industry on the cover (the row's summary) and a closing
card with the company's Industry Hub page as a button.

    DATE=2026-11-29 python hub_backfill.py

Idempotent: an article that already ends on the card is only re-summarised.
"""

import os
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from shared import http, industry_hub, plaintext, split, store  # noqa: E402

DIVIDER = "━━━━━━━━━━━━━━━━━━━━━━━━━━"


def main() -> None:
    date = os.environ["DATE"]
    base, key = store._config()
    resp = http.request_with_retry(
        "GET", f"{base}/rest/v1/{store.TABLE}", label="Supabase", headers=store._headers(key),
        params={"select": "run_key,slug,title,blocks", "section": "eq.stocks", "issue_date": f"eq.{date}"},
    )
    resp.raise_for_status()
    rows = resp.json()
    print(f"▸ {len(rows)} Three Companies article(s) on {date}")
    for row in rows:
        title = row["title"]
        # "Agnico Eagle Mines Limited (AEM): Record Gold Prices ..."
        m = re.match(r"^(.*?)\s*\(([^)]*)\)", title)
        name = m.group(1) if m else title.split(":")[0]
        tickers = [t.strip() for t in (m.group(2).split(",") if m else [])]
        hub = industry_hub.entry({"name": name, "ticker": tickers[0] if tickers else "",
                                  "yahoo_symbol": tickers[-1] if tickers else ""})
        if not hub:
            print(f"  ⚠ {name}: not found on the Industry Hub")
            continue
        blocks = row["blocks"]
        has_card = any(
            b.get("type") == "paragraph" and (b.get("text") or "").lstrip().startswith(industry_hub.LINK_MARK)
            for b in blocks
        )
        if not has_card:
            text = "\n".join([DIVIDER, *industry_hub.closing_lines(hub)])
            blocks = blocks + split.to_web(plaintext.to_notion_blocks(text))
        store.patch_issue(row["run_key"], {"blocks": blocks, "summary": industry_hub.label(hub)})
        print(f"  ✓ {name}: {industry_hub.label(hub)} · {industry_hub.page_url(hub)}")
        store.ping_revalidate("stocks", row["slug"])


if __name__ == "__main__":
    main()
