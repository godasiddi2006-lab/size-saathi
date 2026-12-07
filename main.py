# main.py
# Step 7 of Size Saathi.
# Same engine and pages as before, plus:
#  - optional waist, hip, shoulder and height (on top of chest)
#  - the admin upload now REPLACES a chart that is already there
#    (same brand + category), so you never need to click Remove first
#  - your existing database is upgraded automatically when the server starts

CLOSE_CM = 2.5  # how near a single-number size must be to count as "closest"

import csv
import glob
import io
import os
import sqlite3
from pathlib import Path
import json
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

DB_FILE = "sizefit.db"
HERE = Path(__file__).parent
PAGE_FILE = HERE / "index.html"
ADMIN_FILE = HERE / "admin.html"

# The first 8 columns are required (same as before).
# The extra measurement columns are optional: leave a cell empty when the brand does not publish it.
CSV_BASE = ["brand", "category", "size", "chest_low_cm", "chest_high_cm",
            "measure_type", "source_url", "note"]
MEASURES = ["waist", "hip", "shoulder", "height"]
CSV_EXTRA = [m + s for m in MEASURES for s in ("_low_cm", "_high_cm")]
CSV_COLUMNS = CSV_BASE + CSV_EXTRA
MEASURE_LIMITS = {"waist": (30, 250), "hip": (30, 250), "shoulder": (20, 100), "height": (100, 230)}

# Later, when the site is online, set a secret ADMIN_KEY on the host.
# While it is not set (on your laptop), the admin page needs no key.
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")


def get_connection():
    return sqlite3.connect(DB_FILE)


def upgrade_database():
    """Add the new measurement columns to an existing database (keeps all data)."""
    conn = get_connection()
    have = {r[1] for r in conn.execute("PRAGMA table_info(size_ranges)")}
    if have:
        for m in MEASURES:
            for part in ("_low", "_high"):
                if m + part not in have:
                    conn.execute("ALTER TABLE size_ranges ADD COLUMN " + m + part + " REAL")
        conn.commit()
    conn.close()


upgrade_database()


def make_submission_table():
    conn = get_connection()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS submitted_charts ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, brand TEXT NOT NULL, gender TEXT NOT NULL, "
        "source_url TEXT NOT NULL, sizes_json TEXT NOT NULL, "
        "created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    conn.commit()
    conn.close()


make_submission_table()


def match_chart(sizes, value):
    """sizes is a list of (size, low, high), smallest to largest."""
    chest = value
    # 1. Inside a size?
    for size, low, high in sizes:
        if low <= chest <= high:
            return {"status": "fit", "size": size}

    # 1b. Brands that list ONE number per size (low and high are the same).
    if all(low == high for _, low, high in sizes):
        best = None
        for size, low, high in sizes:
            d = abs(chest - low)
            if best is None or d <= best[0]:
                best = (d, size)
        if best[0] <= CLOSE_CM + 0.000001:
            return {"status": "closest", "size": best[1],
                    "message": "Closest size, check the chart"}

    # 2. Smaller or bigger than the whole chart?
    if chest < sizes[0][1]:
        return {"status": "too_small", "size": None,
                "message": "Smaller than the smallest size (" + sizes[0][0] + ")"}
    if chest > sizes[-1][2]:
        return {"status": "too_large", "size": None,
                "message": "Bigger than the largest size (" + sizes[-1][0] + ")"}

    # 3. Otherwise it is in a gap between two sizes.
    for i in range(len(sizes) - 1):
        if sizes[i][2] < chest < sizes[i + 1][1]:
            return {
                "status": "between",
                "size": sizes[i + 1][0],
                "between": [sizes[i][0], sizes[i + 1][0]],
                "message": "Between " + sizes[i][0] + " and " + sizes[i + 1][0]
                           + ". Most people size up: " + sizes[i + 1][0],
            }
    return {"status": "too_small", "size": None, "message": "No clear size in this chart"}


def recommend_size(chest_cm, gender, extras=None):
    """extras is a dict like {"waist": 80.0}. Only body charts use them."""
    extras = extras or {}
    conn = get_connection()
    cur = conn.cursor()
    results = []
    charts = cur.execute(
        """
        SELECT charts.id, brands.name, charts.category, charts.measure_type,
               charts.source_url, charts.note
        FROM charts JOIN brands ON brands.id = charts.brand_id
        WHERE charts.gender = ?
        ORDER BY brands.id, charts.id
        """,
        (gender,),
    ).fetchall()
    for chart_id, brand, category, measure_type, source_url, note in charts:
        rows = cur.execute(
            "SELECT size, chest_low, chest_high, waist_low, waist_high, hip_low, hip_high, "
            "shoulder_low, shoulder_high, height_low, height_high "
            "FROM size_ranges WHERE chart_id = ? ORDER BY sort_order",
            (chart_id,),
        ).fetchall()
        order = [r[0] for r in rows]
        answer = match_chart([(r[0], r[1], r[2]) for r in rows], chest_cm)
        chest_status = answer["status"]
        chest_size = answer["size"]
        answer["brand"] = brand
        answer["category"] = category
        answer["measure_type"] = measure_type
        answer["source_url"] = source_url
        answer["note"] = note

        # Extra measurements: only for body-measurement charts.
        details = []
        if extras:
            is_body = measure_type.lower().startswith("body")
            pos = {"waist": 3, "hip": 5, "shoulder": 7, "height": 9}
            for m in MEASURES:
                if m not in extras:
                    continue
                i = pos[m]
                have = all(r[i] is not None and r[i + 1] is not None for r in rows)
                if not is_body:
                    details.append({"measure": m, "status": "not_used",
                                    "message": "This chart is for the garment, not your body"})
                elif not have:
                    details.append({"measure": m, "status": "not_published",
                                    "message": "Not published by this brand"})
                else:
                    res = match_chart([(r[0], r[i], r[i + 1]) for r in rows], extras[m])
                    details.append({"measure": m, "status": res["status"], "size": res["size"],
                                    "message": res.get("message", "")})
        answer["details"] = details

        # Combine: the biggest size any measurement points to.
        picks = [("chest", chest_size)] if chest_size else []
        for d in details:
            if d.get("size"):
                picks.append((d["measure"], d["size"]))
        if len(details) and any(d.get("size") for d in details):
            distinct = {s for _, s in picks}
            if len(distinct) > 1:
                biggest = max(distinct, key=lambda s: order.index(s))
                answer["status"] = "mixed"
                answer["size"] = biggest
                answer["message"] = ("Your measurements point to different sizes: "
                                     + ", ".join(m + " " + s for m, s in picks)
                                     + ". The bigger one, " + biggest
                                     + ", is the safer pick. Check the chart.")
            elif chest_status in ("fit", "closest", "between"):
                pass
        results.append(answer)
    conn.close()
    return results


app = FastAPI()


@app.get("/")
def home():
    # The web page people see.
    return FileResponse(PAGE_FILE)


@app.get("/brands")
def list_brands():
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT brands.name, charts.category, charts.gender
        FROM charts JOIN brands ON brands.id = charts.brand_id
        ORDER BY brands.id, charts.id
        """
    ).fetchall()
    conn.close()
    return {"brands": [{"brand": r[0], "category": r[1], "gender": r[2]} for r in rows]}


@app.get("/recommend")
def recommend(chest: float = Query(..., ge=50, le=200), gender: str = "men",
              waist: Optional[float] = Query(None, ge=30, le=250),
              hip: Optional[float] = Query(None, ge=30, le=250),
              shoulder: Optional[float] = Query(None, ge=20, le=100),
              height: Optional[float] = Query(None, ge=100, le=230)):
    gender = gender.lower()
    if gender not in ("men", "women"):
        return {"error": "gender must be men or women"}
    extras = {k: v for k, v in (("waist", waist), ("hip", hip),
                                ("shoulder", shoulder), ("height", height)) if v is not None}
    return {"chest_cm": chest, "gender": gender, "extras": extras,
            "results": recommend_size(chest, gender, extras)}


# ---------------------------------------------------------------
# Admin: add or replace brand charts from a CSV, or remove one.
# ---------------------------------------------------------------

class UploadBody(BaseModel):
    csv_text: str
    key: str = ""


def check_key(key):
    if ADMIN_KEY and key != ADMIN_KEY:
        raise HTTPException(status_code=401, detail="Wrong admin key.")


def csv_path():
    files = sorted(glob.glob(str(HERE / "brand_size_charts*.csv")))
    return Path(files[0]) if files else HERE / "brand_size_charts.csv"


def read_master_csv():
    path = csv_path()
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_master_csv(rows):
    with open(csv_path(), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in CSV_COLUMNS})


def parse_upload(text):
    """Check the uploaded CSV. Returns (rows, list of problems)."""
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return [], ["The file is empty."]
    names = [n.strip() for n in reader.fieldnames]
    reader.fieldnames = names
    missing = [c for c in CSV_BASE if c not in names]
    if missing:
        return [], ["Missing column(s): " + ", ".join(missing)
                    + ". The first line must start with: " + ",".join(CSV_BASE)]
    rows, problems = [], []
    for n, raw in enumerate(reader, start=2):
        row = {c: (raw.get(c) or "").strip() for c in CSV_COLUMNS}
        if not any(row.values()):
            continue
        where = "Line " + str(n) + ": "
        for c in ("brand", "category", "size", "source_url"):
            if not row[c]:
                problems.append(where + c + " is empty.")
        try:
            row["chest_low_cm"] = float(row["chest_low_cm"])
            row["chest_high_cm"] = float(row["chest_high_cm"])
            if row["chest_low_cm"] > row["chest_high_cm"]:
                problems.append(where + "chest_low_cm is bigger than chest_high_cm.")
            if not (30 <= row["chest_low_cm"] <= 250 and 30 <= row["chest_high_cm"] <= 250):
                problems.append(where + "chest numbers must be in cm (between 30 and 250).")
        except ValueError:
            problems.append(where + "chest_low_cm and chest_high_cm must be numbers.")
        if row["source_url"] and not row["source_url"].startswith(("http://", "https://")):
            problems.append(where + "source_url must start with http:// or https://")
        # Optional measurements: both cells filled, or both empty.
        for m in MEASURES:
            lo, hi = row[m + "_low_cm"], row[m + "_high_cm"]
            if lo == "" and hi == "":
                row[m + "_low_cm"] = row[m + "_high_cm"] = None
                continue
            if lo == "" or hi == "":
                problems.append(where + m + ": fill both " + m + "_low_cm and " + m + "_high_cm, or leave both empty.")
                continue
            try:
                lo, hi = float(lo), float(hi)
            except ValueError:
                problems.append(where + m + " values must be numbers.")
                continue
            a, b = MEASURE_LIMITS[m]
            if lo > hi:
                problems.append(where + m + "_low_cm is bigger than " + m + "_high_cm.")
            if not (a <= lo <= b and a <= hi <= b):
                problems.append(where + m + " numbers must be in cm (between " + str(a) + " and " + str(b) + ").")
            row[m + "_low_cm"], row[m + "_high_cm"] = lo, hi
        rows.append(row)
    if not rows and not problems:
        problems.append("The file has a header but no size rows.")
    # Sizes must go from smallest to largest.
    last = {}
    for row in rows:
        if not isinstance(row["chest_low_cm"], float):
            continue
        key = (row["brand"], row["category"])
        if key in last and row["chest_low_cm"] < last[key]:
            problems.append(key[0] + " / " + key[1] + ": sizes must be listed smallest to largest.")
            break
        last[key] = row["chest_low_cm"]
    # A measurement must be filled for every size of a chart, or none of them.
    for key in {(r["brand"], r["category"]) for r in rows}:
        chart_rows = [r for r in rows if (r["brand"], r["category"]) == key]
        for m in MEASURES:
            filled = [r[m + "_low_cm"] is not None for r in chart_rows]
            if any(filled) and not all(filled):
                problems.append(key[0] + " / " + key[1] + ": " + m
                                + " is filled for some sizes but not all. Fill every size or none.")
    return rows, problems[:8]


@app.get("/admin")
def admin_page():
    return FileResponse(ADMIN_FILE)


@app.get("/admin/needs-key")
def needs_key():
    return {"needs_key": bool(ADMIN_KEY)}


def delete_chart(conn, chart_id, brand_id):
    conn.execute("DELETE FROM size_ranges WHERE chart_id = ?", (chart_id,))
    conn.execute("DELETE FROM charts WHERE id = ?", (chart_id,))
    left = conn.execute("SELECT COUNT(*) FROM charts WHERE brand_id = ?", (brand_id,)).fetchone()[0]
    if left == 0:
        conn.execute("DELETE FROM brands WHERE id = ?", (brand_id,))


def store_rows(rows):
    """Put checked rows into the database. A chart with the same brand + category is replaced."""
    conn = get_connection()
    cur = conn.cursor()
    keys = {(r["brand"], r["category"]) for r in rows}
    replaced = []
    try:
        for brand, category in sorted(keys):
            found = cur.execute(
                "SELECT charts.id, charts.brand_id FROM charts JOIN brands ON brands.id = charts.brand_id "
                "WHERE brands.name = ? AND charts.category = ?", (brand, category)).fetchone()
            if found:
                cur.execute("DELETE FROM size_ranges WHERE chart_id = ?", (found[0],))
                cur.execute("DELETE FROM charts WHERE id = ?", (found[0],))
                replaced.append(brand + " / " + category)

        brand_ids, chart_ids, counter = {}, {}, {}
        for r in rows:
            b = r["brand"]
            if b not in brand_ids:
                found = cur.execute("SELECT id FROM brands WHERE name = ?", (b,)).fetchone()
                if found:
                    brand_ids[b] = found[0]
                else:
                    cur.execute("INSERT INTO brands (name) VALUES (?)", (b,))
                    brand_ids[b] = cur.lastrowid
            key = (b, r["category"])
            if key not in chart_ids:
                gender = "women" if r["category"].lower().startswith("women") else "men"
                cur.execute(
                    "INSERT INTO charts (brand_id, category, gender, measure_type, source_url, note) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (brand_ids[b], r["category"], gender, r["measure_type"],
                     r["source_url"], r["note"]))
                chart_ids[key] = cur.lastrowid
                counter[key] = 1
            cur.execute(
                "INSERT INTO size_ranges (chart_id, size, chest_low, chest_high, sort_order, "
                "waist_low, waist_high, hip_low, hip_high, shoulder_low, shoulder_high, "
                "height_low, height_high) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chart_ids[key], r["size"], r["chest_low_cm"], r["chest_high_cm"], counter[key],
                 r.get("waist_low_cm"), r.get("waist_high_cm"), r.get("hip_low_cm"), r.get("hip_high_cm"),
                 r.get("shoulder_low_cm"), r.get("shoulder_high_cm"), r.get("height_low_cm"), r.get("height_high_cm")))
            counter[key] += 1
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        raise
    conn.close()

    # Keep the master CSV in step with the database.
    kept = [r for r in read_master_csv() if (r.get("brand"), r.get("category")) not in keys]
    write_master_csv(kept + rows)
    return {"ok": True, "added_charts": len(chart_ids), "added_rows": len(rows),
            "replaced": replaced, "brands": sorted(brand_ids)}


@app.post("/admin/upload")
def upload_chart(body: UploadBody):
    check_key(body.key)
    rows, problems = parse_upload(body.csv_text)
    if problems:
        return {"ok": False, "problems": problems}
    return store_rows(rows)


# ---------------------------------------------------------------
# Shoppers add a brand that is missing: type its chart into the page.
# They get their size at once; the chart only joins the site after you approve it.
# ---------------------------------------------------------------

class SizeIn(BaseModel):
    size: str
    low: float
    high: float


class CustomChart(BaseModel):
    brand: str
    gender: str
    source_url: str = ""
    sizes: List[SizeIn]
    chest: Optional[float] = None


def check_custom(body):
    problems = []
    brand = body.brand.strip()
    if not brand or len(brand) > 60:
        problems.append("Type the brand name (up to 60 characters).")
    if body.gender not in ("men", "women"):
        problems.append("Choose Men or Women at the top of the page.")
    if not (2 <= len(body.sizes) <= 15):
        problems.append("Add between 2 and 15 sizes.")
    last = None
    for s in body.sizes:
        label = s.size.strip()
        if not label or len(label) > 12:
            problems.append("Each size needs a short name like S, M or 38.")
            break
        if s.low > s.high:
            problems.append("Size " + label + ": the first number is bigger than the second.")
            break
        if not (30 <= s.low <= 250 and 30 <= s.high <= 250):
            problems.append("Size " + label + ": numbers must be in cm, between 30 and 250.")
            break
        if last is not None and s.low < last:
            problems.append("List the sizes from smallest to largest.")
            break
        last = s.low
    return problems


@app.post("/custom/match")
def custom_match(body: CustomChart):
    problems = check_custom(body)
    if body.chest is None or not (50 <= body.chest <= 200):
        problems.append("Type your chest or bust (50 to 200 cm) at the top of the page.")
    if problems:
        return {"ok": False, "problems": problems[:4]}
    sizes = [(s.size.strip(), s.low, s.high) for s in body.sizes]
    return {"ok": True, "result": match_chart(sizes, body.chest)}


@app.post("/custom/submit")
def custom_submit(body: CustomChart):
    problems = check_custom(body)
    url = body.source_url.strip()
    if not url.startswith(("http://", "https://")) or len(url) > 300:
        problems.append("Add the link to the brand's own size chart page (starting with https://).")
    if problems:
        return {"ok": False, "problems": problems[:4]}
    conn = get_connection()
    waiting = conn.execute("SELECT COUNT(*) FROM submitted_charts").fetchone()[0]
    if waiting >= 200:
        conn.close()
        return {"ok": False, "problems": ["Too many charts are waiting for review. Try again later."]}
    sizes = [{"size": s.size.strip(), "low": s.low, "high": s.high} for s in body.sizes]
    conn.execute(
        "INSERT INTO submitted_charts (brand, gender, source_url, sizes_json) VALUES (?, ?, ?, ?)",
        (body.brand.strip(), body.gender, url, json.dumps(sizes)))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/admin/export")
def export_charts(key: str = ""):
    """Download the current charts as one CSV (same format as the upload page)."""
    check_key(key)
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=CSV_COLUMNS, lineterminator="\n")
    w.writeheader()
    for r in read_master_csv():
        w.writerow({c: r.get(c, "") for c in CSV_COLUMNS})
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=brand_size_charts.csv"})


@app.get("/admin/submitted")
def list_submitted(key: str = ""):
    check_key(key)
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, brand, gender, source_url, sizes_json, created_at FROM submitted_charts ORDER BY id").fetchall()
    conn.close()
    return {"submitted": [{"id": r[0], "brand": r[1], "gender": r[2], "source_url": r[3],
                           "sizes": json.loads(r[4]), "created_at": r[5]} for r in rows]}


@app.post("/admin/submitted/{sub_id}/approve")
def approve_submitted(sub_id: int, key: str = ""):
    check_key(key)
    conn = get_connection()
    r = conn.execute("SELECT brand, gender, source_url, sizes_json FROM submitted_charts WHERE id = ?",
                     (sub_id,)).fetchone()
    conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="Not found.")
    brand, gender, url, sizes_json = r
    category = ("Women" if gender == "women" else "Men") + " tops (shopper added)"
    rows = []
    for s in json.loads(sizes_json):
        row = {c: "" for c in CSV_COLUMNS}
        for mname in MEASURES:
            row[mname + "_low_cm"] = row[mname + "_high_cm"] = None
        row.update({"brand": brand, "category": category, "size": s["size"],
                    "chest_low_cm": float(s["low"]), "chest_high_cm": float(s["high"]),
                    "measure_type": "body (shopper added)", "source_url": url,
                    "note": "Typed in by a shopper and approved by the admin. Check the link."})
        rows.append(row)
    result = store_rows(rows)
    conn = get_connection()
    conn.execute("DELETE FROM submitted_charts WHERE id = ?", (sub_id,))
    conn.commit()
    conn.close()
    return result


@app.delete("/admin/submitted/{sub_id}")
def reject_submitted(sub_id: int, key: str = ""):
    check_key(key)
    conn = get_connection()
    conn.execute("DELETE FROM submitted_charts WHERE id = ?", (sub_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.delete("/admin/chart")
def remove_chart(brand: str, category: str, key: str = ""):
    check_key(key)
    conn = get_connection()
    found = conn.execute(
        "SELECT charts.id, charts.brand_id FROM charts JOIN brands ON brands.id = charts.brand_id "
        "WHERE brands.name = ? AND charts.category = ?", (brand, category)).fetchone()
    if not found:
        conn.close()
        raise HTTPException(status_code=404, detail="Chart not found.")
    delete_chart(conn, found[0], found[1])
    conn.commit()
    conn.close()
    write_master_csv([r for r in read_master_csv()
                      if not (r["brand"] == brand and r["category"] == category)])
    return {"ok": True}
