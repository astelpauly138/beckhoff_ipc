"""
Scrapes technical data for ALL products in beckhoff_industrial_pcs.json.

Flow per product:
  1. Look up sub_product_ipc_id from Supabase sub_products_ipc
  2. Load the product overview page, collect sub-variant links
  3. For each variant page, extract Technical Data
  4. Upsert into sub_products_variants_ipc (update if exists, insert if not)

Output: all_variants.json  (cumulative results)

Install:
    pip install playwright beautifulsoup4 lxml supabase python-dotenv
    playwright install chromium
"""

import asyncio
import json
import os
import re

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.async_api import async_playwright
from supabase import create_client

load_dotenv()

INPUT_FILE  = "beckhoff_industrial_pcs.json"
OUTPUT_FILE = "all_variants.json"

BASE_URL    = "https://www.beckhoff.com"
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()

COLUMN_MAP = {
    "Control Panels":                        "control_panels",
    "Arm9™/ Arm ® Cortex ®":                "arm_cortex",
    "Intel Atom ® / Intel ® Celeron ® ULV": "intel_atom_celeron",
    "Intel ® Core™":                         "intel_core",
    "AMD Ryzen™":                            "amd_ryzen",
    "Intel ® Xeon ®":                        "intel_xeon",
}


# ── Browser helper ────────────────────────────────────────────────────────────

async def get_html(page, url: str) -> str:
    await page.goto(url, wait_until="networkidle", timeout=60_000)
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
    await page.wait_for_timeout(2_000)
    return await page.content()


def abs_url(href: str) -> str:
    if href.startswith("/"):
        return BASE_URL + href
    return href


# ── Variant link collector ────────────────────────────────────────────────────

def find_variant_links(html: str, overview_url: str) -> list[dict]:
    """
    Collect sub-product links that are direct children of the overview page's
    folder (e.g. .../cp49xx-cp59xx-.../cp49xx-0020.html).
    Excludes anchor links, the overview page itself, and the parent folder.
    """
    soup = BeautifulSoup(html, "lxml")
    # Parent folder = everything up to (not including) the last path segment
    overview_path = overview_url.rstrip("/").rsplit("/", 1)[0]

    seen = set()
    variants = []

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not (href.startswith("/") or href.startswith(BASE_URL)):
            continue
        full = abs_url(href).rstrip("/")
        if "/products/" not in full:
            continue
        if full == overview_url.rstrip("/"):
            continue
        if "tabular-product-overview" in full:
            continue
        if not full.startswith(overview_path):
            continue
        if "#" in full:
            continue
        if full == overview_path:
            continue
        if full in seen:
            continue
        seen.add(full)

        label = re.sub(r'\s+', ' ', a.get_text(separator=" ", strip=True).replace('\xa0', ' ')).strip()
        if label:
            variants.append({"name": label, "url": full})

    return variants


# ── Technical data parser ─────────────────────────────────────────────────────

def clean(text: str) -> str:
    return re.sub(r'\s+', ' ', text.replace('\xa0', ' ')).strip()


def parse_table(table) -> list[dict]:
    rows = []
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th", "td"])
        if len(cells) >= 2:
            key = clean(cells[0].get_text(separator=" "))
            val = clean(cells[1].get_text(separator=" "))
            if key or val:
                rows.append({key: val})
    return rows


def parse_technical_data(html: str) -> list[dict]:
    """
    Find the 'Technical data' Bootstrap tab via data-bs-target and parse its table.
    """
    soup = BeautifulSoup(html, "lxml")
    tab_select = soup.find("div", class_="tab-select")
    if not tab_select:
        return []

    for btn in tab_select.find_all("button", attrs={"data-bs-toggle": "tab"}):
        if "technical data" not in clean(btn.get_text(separator=" ")).lower():
            continue
        pane_id = btn.get("data-bs-target", "").lstrip("#")
        pane = soup.find("div", id=pane_id)
        if not pane:
            continue
        table = pane.find("table")
        if not table:
            continue
        rows = parse_table(table)
        # Drop the header row ("Technical data | <product code> | Options")
        return [r for r in rows if list(r.keys())[0].lower() != "technical data"]

    return []


# ── Supabase helpers ──────────────────────────────────────────────────────────

def get_supabase_client():
    return create_client(SUPABASE_URL, SUPABASE_KEY)


def get_parent_id(client, product: dict) -> str | None:
    """Find the sub_products_ipc.id for this product using its product_code and column."""
    db_col = COLUMN_MAP.get(product["column"])
    if not db_col:
        return None

    # Try matching on the DB column that holds this product code
    resp = (
        client.table("sub_products_ipc")
        .select("id, variant_name, " + db_col)
        .ilike(db_col, f"%{product['product_code']}%")
        .execute()
    )
    if resp.data:
        return resp.data[0]["id"]

    # Fallback: match on variant_name (row_label)
    if product["row_label"]:
        resp = (
            client.table("sub_products_ipc")
            .select("id, variant_name, " + db_col)
            .ilike("variant_name", f"%{product['row_label'][:25]}%")
            .execute()
        )
        if resp.data:
            return resp.data[0]["id"]

    return None


def upsert_variant(client, parent_id: str, sub_variant_name: str, technical_data: list) -> str:
    """Insert or update a row in sub_products_variants_ipc. Returns 'inserted'/'updated'/'error'."""
    existing = (
        client.table("sub_products_variants_ipc")
        .select("id")
        .eq("sub_product_ipc_id", parent_id)
        .eq("sub_variant_name", sub_variant_name)
        .execute()
    )
    row = {
        "sub_product_ipc_id": parent_id,
        "sub_variant_name":   sub_variant_name,
        "technical_data":     technical_data,
    }
    try:
        if existing.data:
            client.table("sub_products_variants_ipc").update(row).eq("id", existing.data[0]["id"]).execute()
            return "updated"
        else:
            client.table("sub_products_variants_ipc").insert(row).execute()
            return "inserted"
    except Exception as exc:
        print(f"      DB ERROR: {exc}")
        return "error"


# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    # Load all products
    with open(INPUT_FILE, encoding="utf-8") as f:
        data = json.load(f)
    products = data["table_data"]
    print(f"Loaded {len(products)} products from {INPUT_FILE}\n")

    supabase = get_supabase_client()

    # Deduplicate by product_url so we don't scrape the same page twice
    seen_urls: set[str] = set()

    results = []
    total_inserted = total_updated = total_skipped = total_no_parent = 0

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

        for idx, product in enumerate(products, 1):
            code = product["product_code"]
            url  = product["product_url"]
            print(f"[{idx}/{len(products)}] {code}  ({product['column']})")

            # ── Supabase: find parent id ──────────────────────────────────────
            try:
                parent_id = get_parent_id(supabase, product)
            except Exception as exc:
                print(f"  ERROR querying Supabase: {exc}")
                print(f"  Continuing without DB parent_id...")
                parent_id = None

            if not parent_id:
                print(f"  SKIP — no matching row in sub_products_ipc")
                total_no_parent += 1
                results.append({**product, "sub_product_ipc_id": None, "variants": []})
                continue
            print(f"  sub_product_ipc_id = {parent_id}")

            # ── Deduplicate overview URLs ─────────────────────────────────────
            if url in seen_urls:
                print(f"  SKIP — URL already processed")
                total_skipped += 1
                results.append({**product, "sub_product_ipc_id": parent_id, "variants": [], "note": "duplicate url"})
                continue
            seen_urls.add(url)

            # ── Scrape overview page ──────────────────────────────────────────
            try:
                overview_html = await get_html(page, url)
            except Exception as exc:
                print(f"  ERROR loading overview: {exc}")
                results.append({**product, "sub_product_ipc_id": parent_id, "variants": [], "note": str(exc)})
                continue

            variant_links = find_variant_links(overview_html, url)

            # If the overview page itself has technical data tabs, treat it as its own variant
            direct_tech = parse_technical_data(overview_html)
            if direct_tech and not variant_links:
                variant_links = [{"name": code, "url": url}]

            print(f"  {len(variant_links)} variant(s) found")

            product_variants = []

            for v in variant_links:
                # If the variant URL is the same as the overview, reuse already-fetched HTML
                if v["url"].rstrip("/") == url.rstrip("/"):
                    tech = direct_tech
                else:
                    try:
                        vhtml = await get_html(page, v["url"])
                        tech  = parse_technical_data(vhtml)
                    except Exception as exc:
                        print(f"    ERROR loading variant {v['url']}: {exc}")
                        tech = []

                if not tech:
                    print(f"    SKIP (no tech data): {v['name']}")
                    total_skipped += 1
                    continue

                status = upsert_variant(supabase, parent_id, v["name"], tech)
                print(f"    {status.upper()}: {v['name']}  ({len(tech)} rows)")

                if status == "inserted":
                    total_inserted += 1
                elif status == "updated":
                    total_updated += 1

                product_variants.append({
                    "sub_variant_name":   v["name"],
                    "variant_url":        v["url"],
                    "technical_data":     tech,
                    "sub_product_ipc_id": parent_id,
                })

            results.append({**product, "sub_product_ipc_id": parent_id, "variants": product_variants})

        await browser.close()

    # Save combined JSON
    output = {
        "source":        INPUT_FILE,
        "total_products": len(products),
        "products":      results,
    }
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"\n{'='*60}")
    print(f"Done.")
    print(f"  Inserted : {total_inserted}")
    print(f"  Updated  : {total_updated}")
    print(f"  Skipped  : {total_skipped}")
    print(f"  No parent: {total_no_parent}")
    print(f"  Output   : {OUTPUT_FILE}")


if __name__ == "__main__":
    asyncio.run(main())
