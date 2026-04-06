
import json
from supabase import create_client, Client
from dotenv import load_dotenv
import os

load_dotenv()
supabase: Client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY"))

JSON_FILE        = "beckhoff_industrial_pcs.json"
JSON_SECTION     = "Industrial PCs"   # value in the JSON "section" field
DB_SECTION_NAME  = "IPC"              # name in the product_sections table

# ── Column mapping: JSON "column" value → DB column name ─────────────────────
COLUMN_MAP = {
    "Control Panels":                        "control_panels",
    "Arm9™/ Arm ® Cortex ®":                "arm_cortex",
    "Intel Atom ® / Intel ® Celeron ® ULV": "intel_atom_celeron",
    "Intel ® Core™":                         "intel_core",
    "AMD Ryzen™":                            "amd_ryzen",
    "Intel ® Xeon ®":                        "intel_xeon",
}


def load_and_group(path: str) -> dict[str, dict]:

    with open(path, encoding="utf-8") as f:
        data = json.load(f)

    grouped: dict[str, dict] = {}

    for entry in data.get("table_data", []):
        if entry.get("section") != JSON_SECTION:
            continue

        row_label = entry.get("row_label", "")
        col_key   = entry.get("column", "")
        code      = entry.get("product_code", "").strip()

        db_col = COLUMN_MAP.get(col_key)
        if not db_col or not code:
            continue

        if row_label not in grouped:
            grouped[row_label] = {}

        # Append to existing value if multiple codes share the same cell
        existing = grouped[row_label].get(db_col, "")
        if existing:
            grouped[row_label][db_col] = existing + ", " + code
        else:
            grouped[row_label][db_col] = code

    return grouped


def get_section_id(section_name: str) -> str | None:
    """Look up product_section_id from product_sections table."""
    resp = (
        supabase.table("product_sections")
        .select("id")
        .ilike("name", f"%{section_name}%")
        .limit(1)
        .execute()
    )
    if resp.data:
        return resp.data[0]["id"]
    return None


def get_existing_row(variant_name: str, section_id: str) -> dict | None:
    """Return the existing DB row for this variant, or None."""
    resp = (
        supabase.table("sub_products_ipc")
        .select("*")
        .eq("product_section_id", section_id)
        .eq("variant_name", variant_name)
        .limit(1)
        .execute()
    )
    return resp.data[0] if resp.data else None


def run():
    print(f"Loading {JSON_FILE} …")
    grouped = load_and_group(JSON_FILE)
    print(f"  {len(grouped)} unique variant rows found for section '{JSON_SECTION}'")

    print("Fetching product_section_id …")
    section_id = get_section_id(DB_SECTION_NAME)
    if not section_id:
        print(f"  ✖ Could not find a product_sections row matching '{DB_SECTION_NAME}'. Aborting.")
        return
    print(f"  product_section_id = {section_id}")

    inserted = 0
    updated  = 0
    skipped  = 0

    for variant_name, cols in grouped.items():
        existing = get_existing_row(variant_name, section_id)

        if existing is None:
            # ── INSERT ────────────────────────────────────────────────────────
            row = {"product_section_id": section_id, "variant_name": variant_name}
            row.update(cols)
            supabase.table("sub_products_ipc").insert(row).execute()
            print(f"  ✅ INSERT  [{variant_name or '(empty)'}]  {cols}")
            inserted += 1

        else:
            # ── UPDATE only NULL/empty columns ────────────────────────────────
            updates = {
                db_col: code
                for db_col, code in cols.items()
                if not existing.get(db_col)   # None or ""
            }
            if updates:
                supabase.table("sub_products_ipc").update(updates).eq("id", existing["id"]).execute()
                print(f"  ✏  UPDATE  [{variant_name or '(empty)'}]  {updates}")
                updated += 1
            else:
                print(f"  ↷  SKIP    [{variant_name or '(empty)'}]  (all columns already populated)")
                skipped += 1

    print(f"\n{'='*55}")
    print(f"  Inserted : {inserted}")
    print(f"  Updated  : {updated}")
    print(f"  Skipped  : {skipped}")
    print(f"{'='*55}")
    print("✅ Done!")


if __name__ == "__main__":
    run()
