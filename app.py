"""
Beckhoff IPC Tabular Product Overview Scraper
Scrapes https://www.beckhoff.com/ar-ae/products/ipc/tabular-product-overview/
Uses Playwright for JS-rendered content + BeautifulSoup for parsing.

Install dependencies:
    pip install playwright beautifulsoup4 lxml
    playwright install chromium
"""

import json
import asyncio
import re
from playwright.async_api import async_playwright
from bs4 import BeautifulSoup

BASE_URL = "https://www.beckhoff.com"
TABULAR_OVERVIEW_URL = "https://www.beckhoff.com/ar-ae/products/ipc/tabular-product-overview/"
OUTPUT_FILE = "beckhoff_industrial_pcs.json"


# ─── Browser helper ───────────────────────────────────────────────────────────

async def get_page_html(page, url: str) -> str:
    """Navigate to URL, accept cookies if present, return rendered HTML."""
    await page.goto(url, wait_until="networkidle", timeout=60000)
    # Accept cookie banner if it appears
    for sel in [
        "#CybotCookiebotDialogBodyButtonAccept",
        "button:has-text('Accept all')",
        "button:has-text('Accept')",
    ]:
        try:
            btn = page.locator(sel)
            if await btn.count() > 0 and await btn.first.is_visible():
                await btn.first.click()
                await page.wait_for_timeout(800)
                break
        except Exception:
            pass
    # Extra settle time for JS-rendered tables
    await page.wait_for_timeout(2000)
    return await page.content()


# ─── Table parser ─────────────────────────────────────────────────────────────

def cell_text(cell) -> str:
    """Clean text from a BS4 tag."""
    return re.sub(r'\s+', ' ', cell.get_text(separator=" ", strip=True).replace('\xa0', ' ')).strip()


def cell_link(cell) -> str | None:
    """Return absolute href from first <a> inside a cell, or None."""
    a = cell.find("a", href=True)
    if not a:
        return None
    href = a["href"]
    if href.startswith("/"):
        return BASE_URL + href
    return href if href.startswith("http") else None


def parse_tabular_overview(html: str) -> list[dict]:
    """
    Parse the Beckhoff IPC tabular product overview table.

    Table structure:
      • Full-width colspan row  → section header  (e.g. "Industrial PCs")
      • Row with multiple cols  → column headers  (e.g. "Control Panels", "Arm9™…")
      • Data rows               → row_label + product codes per column

    Returns a flat list of dicts, one entry per non-empty product-code cell:
        {
            "section":     "Industrial PCs",
            "row_label":   "Next multi-touch built-in devices",
            "column":      "Control Panels",
            "product_code":"CP49xx",
            "product_url": "https://…",
            "badge":       "New"          # if present, else ""
        }
    """
    soup = BeautifulSoup(html, "lxml")

    # Find the main product table — it's the largest table on the page
    tables = soup.find_all("table")
    if not tables:
        print("  ⚠ No <table> elements found in the page HTML.")
        return []

    main_table = max(tables, key=lambda t: len(t.find_all("tr")))
    rows = main_table.find_all("tr")
    print(f"  Found main table with {len(rows)} rows.")

    results = []
    current_section = ""
    column_headers: list[str] = []

    for tr in rows:
        cells = tr.find_all(["th", "td"])
        if not cells:
            continue

        # ── Section header row: single cell with a large colspan ──────────
        # Detect by: only 1 non-empty cell, or first cell colspan >= 4
        colspan = int(cells[0].get("colspan", 1))
        if colspan >= 4 or (len(cells) == 1 and len(cell_text(cells[0])) > 2):
            txt = cell_text(cells[0])
            if txt:
                current_section = txt
                column_headers = []   # reset columns for new section
            continue

        texts = [cell_text(c) for c in cells]

        # ── Column-header row: all cells are text, no product-code pattern ──
        # Heuristic: first cell is empty/short AND rest don't look like codes
        is_header_row = (
            len(texts) >= 2
            and not any(re.match(r'^[A-Z]{1,3}\d', t) for t in texts)
            and any(t for t in texts[1:])   # at least one non-empty header
        )
        if is_header_row and not current_section:
            # Haven't seen a section header yet — this could be the very first
            # header row before any section label; store it and continue.
            column_headers = texts
            continue
        if is_header_row and not any(re.match(r'^[A-Z]{1,3}\d', t) for t in texts[1:]):
            column_headers = texts
            continue

        # ── Data row ──────────────────────────────────────────────────────
        if not column_headers or len(texts) < 2:
            # Still no headers seen; treat first non-trivial multi-cell row as headers
            if len(texts) >= 2 and not any(re.match(r'^[A-Z]{1,3}\d', t) for t in texts):
                column_headers = texts
            continue

        row_label = texts[0]

        for col_idx, cell in enumerate(cells[1:], start=1):
            col_name = column_headers[col_idx] if col_idx < len(column_headers) else f"col{col_idx}"
            code_text = cell_text(cell)
            if not code_text:
                continue

            # Split comma-separated codes within one cell (e.g. "CP6900, CP6906")
            raw_codes = [c.strip() for c in re.split(r'[,\n]+', code_text) if c.strip()]

            # Badge words to strip from codes
            badge_words = {"New", "Discontinued", "End of life", "End Of Life"}

            for raw in raw_codes:
                # Extract badge if present
                badge = ""
                for bw in badge_words:
                    if bw.lower() in raw.lower():
                        badge = bw
                        raw = re.sub(re.escape(bw), "", raw, flags=re.IGNORECASE).strip()

                code = raw.strip()
                if not code:
                    continue

                # Only keep entries that look like product codes
                if not re.match(r'^[A-Z]{1,4}[\dX]', code):
                    continue

                url = cell_link(cell) or ""

                results.append({
                    "section":      current_section,
                    "row_label":    row_label,
                    "column":       col_name,
                    "product_code": code,
                    "product_url":  url,
                    "badge":        badge,
                })

    return results


# ─── Main ─────────────────────────────────────────────────────────────────────

async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = await context.new_page()

        print(f"Fetching: {TABULAR_OVERVIEW_URL}")
        html = await get_page_html(page, TABULAR_OVERVIEW_URL)
        await browser.close()

    print("Parsing tabular overview …")
    rows = parse_tabular_overview(html)
    print(f"  Extracted {len(rows)} product entries.")

    output = {
        "source_url": TABULAR_OVERVIEW_URL,
        "total_entries": len(rows),
        "table_data": rows,
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"\n✅  Done! Output saved to: {OUTPUT_FILE}")
    print("\n── Preview (first 5 entries) ──────────────────────────────────")
    preview = {**output, "table_data": output["table_data"][:5]}
    print(json.dumps(preview, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
