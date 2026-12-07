# setup_db.py
# Rebuilds sizefit.db from brand_size_charts.csv (safe to run again).
# Step 7: also reads the optional waist, hip, shoulder and height columns.
# You only need this if you want to rebuild the database from scratch.

import csv
import glob
import sqlite3

files = sorted(glob.glob("brand_size_charts*.csv"))
if not files:
    print("ERROR: I can't find brand_size_charts.csv in this folder.")
    raise SystemExit(1)
csv_file = files[0]

MEASURES = ["waist", "hip", "shoulder", "height"]

conn = sqlite3.connect("sizefit.db")
cur = conn.cursor()
cur.execute("DROP TABLE IF EXISTS size_ranges")
cur.execute("DROP TABLE IF EXISTS charts")
cur.execute("DROP TABLE IF EXISTS brands")
cur.execute("CREATE TABLE brands (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE)")
cur.execute("""
    CREATE TABLE charts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        brand_id INTEGER NOT NULL,
        category TEXT NOT NULL,
        gender TEXT NOT NULL,
        measure_type TEXT NOT NULL,
        source_url TEXT NOT NULL,
        note TEXT,
        FOREIGN KEY (brand_id) REFERENCES brands (id)
    )
""")
cur.execute("""
    CREATE TABLE size_ranges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chart_id INTEGER NOT NULL,
        size TEXT NOT NULL,
        chest_low REAL NOT NULL,
        chest_high REAL NOT NULL,
        sort_order INTEGER NOT NULL,
        waist_low REAL, waist_high REAL,
        hip_low REAL, hip_high REAL,
        shoulder_low REAL, shoulder_high REAL,
        height_low REAL, height_high REAL,
        FOREIGN KEY (chart_id) REFERENCES charts (id)
    )
""")


def num(v):
    v = (v or "").strip()
    return float(v) if v else None


brand_ids, chart_ids, sort_counter, row_count = {}, {}, {}, 0
with open(csv_file, newline="", encoding="utf-8") as f:
    for row in csv.DictReader(f):
        brand = row["brand"].strip()
        category = row["category"].strip()
        if brand not in brand_ids:
            cur.execute("INSERT INTO brands (name) VALUES (?)", (brand,))
            brand_ids[brand] = cur.lastrowid
        key = (brand, category)
        if key not in chart_ids:
            gender = "women" if category.lower().startswith("women") else "men"
            cur.execute(
                "INSERT INTO charts (brand_id, category, gender, measure_type, source_url, note) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (brand_ids[brand], category, gender, row["measure_type"].strip(),
                 row["source_url"].strip(), row["note"].strip()))
            chart_ids[key] = cur.lastrowid
            sort_counter[chart_ids[key]] = 1
        cid = chart_ids[key]
        extra = []
        for m in MEASURES:
            extra += [num(row.get(m + "_low_cm")), num(row.get(m + "_high_cm"))]
        cur.execute(
            "INSERT INTO size_ranges (chart_id, size, chest_low, chest_high, sort_order, "
            "waist_low, waist_high, hip_low, hip_high, shoulder_low, shoulder_high, height_low, height_high) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [cid, row["size"].strip(), float(row["chest_low_cm"]), float(row["chest_high_cm"]),
             sort_counter[cid]] + extra)
        sort_counter[cid] += 1
        row_count += 1

conn.commit()
conn.close()
print("Database created: sizefit.db")
print("Brands stored:", len(brand_ids))
print("Charts stored:", len(chart_ids))
print("Size rows stored:", row_count)
