#!/usr/bin/env python3
"""
أماكن إضافية من Overture Maps (مجانية، برخصة CDLA Permissive 2.0) لتكملة ما ينقص OpenStreetMap
في الرياض: البقالات والصيدليات والمدارس والمخابز والمجمعات الطبية والصرافات.

يقرأ فقط الجزء الخاص بحدود المدينة من ملفات Overture على Amazon S3 (بدون حساب)، ويحفظ نقاطًا بسيطة:
  python3 overture.py --city riyadh --out overture-riyadh.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time

import duckdb

HERE = os.path.dirname(os.path.abspath(__file__))
AR = re.compile(r"[؀-ۿ]")

# Overture taxonomy words → our categories (exact token matches on the category hierarchy)
CAT_TOKENS: list[tuple[str, set[str]]] = [
    ("mosque", {"mosque", "masjid"}),
    ("pharmacy", {"pharmacy", "drugstore"}),
    ("supermarket", {"supermarket", "hypermarket", "grocery_store_chain", "wholesale_store"}),
    ("grocery", {"convenience_store", "grocery_store", "grocery", "food_store", "fruits_and_vegetables", "butcher_shop"}),
    ("bakery", {"bakery"}),
    ("kindergarten", {"preschool", "kindergarten", "nursery_school", "child_care_and_day_care", "day_care"}),
    ("school", {"elementary_school", "middle_school", "high_school", "primary_school", "secondary_school", "public_school", "private_school", "school"}),
    ("hospital", {"hospital", "general_hospital", "specialty_hospital"}),
    ("clinic", {"medical_center", "clinic", "health_center", "urgent_care_clinic", "polyclinic"}),
    ("bank", {"atm", "bank", "bank_credit_union", "banks"}),
    ("fuel", {"gas_station", "fuel_station"}),
    ("mall", {"shopping_center", "shopping_mall", "mall"}),
    ("park", {"park", "public_park", "city_park"}),
]
NOT_SCHOOL = {"driving_school", "language_school", "music_school", "dance_school", "art_school", "cooking_school",
              "vocational_school", "tutoring_center", "test_preparation", "flight_school", "beauty_school"}
NON_COMMERCIAL_ROOTS = {"religious_organization", "education", "public_service_and_government", "attractions_and_activities",
                        "structure_and_geography", "travel", "real_estate"}


def classify(tokens: set[str]) -> str | None:
    if tokens & NOT_SCHOOL:
        tokens = tokens - {"school"}
    for cat, words in CAT_TOKENS:
        if tokens & words:
            return cat
    return None


def latest_release(con) -> str:
    rows = con.execute("SELECT DISTINCT split_part(file, '/', 5) AS r FROM glob('s3://overturemaps-us-west-2/release/*/theme=places/type=place/*')").fetchall()
    rels = sorted(r[0] for r in rows if r[0])
    if not rels:
        raise SystemExit("no Overture releases found")
    return rels[-1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default="riyadh")
    ap.add_argument("--out", required=True)
    ap.add_argument("--min-confidence", type=float, default=0.62)
    ap.add_argument("--src", help="local parquet file/glob instead of the latest S3 release (for tests)")
    args = ap.parse_args()
    with open(os.path.join(HERE, "cities.json"), encoding="utf-8") as f:
        cfg = json.load(f)[args.city]
    x0, y0, x1, y1 = cfg["bbox"]
    t0 = time.time()
    con = duckdb.connect()
    if args.src:
        rel, src = "local", args.src
    else:
        con.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
        rel = latest_release(con)
        src = f"s3://overturemaps-us-west-2/release/{rel}/theme=places/type=place/*"
    cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{src}') LIMIT 0").fetchall()}
    # Classify on the PRIMARY category (and its parents) only: alternates are noisy
    # (an ATM listing «pharmacy» as an alternate would otherwise become a pharmacy).
    cat_expr, alt_expr = [], []
    if "taxonomy" in cols:
        cat_expr.append("coalesce(taxonomy.hierarchy, [taxonomy.primary])")
        alt_expr.append("coalesce(taxonomy.alternates, [])")
    if "categories" in cols:
        cat_expr.append("[categories.primary]")
        alt_expr.append("coalesce(categories.alternate, [])")
    if "basic_category" in cols:
        cat_expr.append("[basic_category]")
    cats_sql = " , ".join(cat_expr) if cat_expr else "[]"
    alts_sql = " , ".join(alt_expr) if alt_expr else "[]"
    ds_sql = "[x.dataset FOR x IN sources]" if "sources" in cols else "[]"   # list comprehension: stable across DuckDB versions
    status = "AND coalesce(operating_status, 'open') = 'open'" if "operating_status" in cols else ""
    q = f"""
      SELECT id, names.primary AS name, names.common AS common, brand.names.primary AS brand, CAST(confidence AS DOUBLE) AS confidence,
             CAST((bbox.ymin + bbox.ymax) / 2 AS DOUBLE) AS lat, CAST((bbox.xmin + bbox.xmax) / 2 AS DOUBLE) AS lng,
             flatten([{cats_sql}]) AS cats, flatten([{alts_sql}]) AS alts, {ds_sql} AS ds
      FROM read_parquet('{src}', hive_partitioning = 1)
      WHERE bbox.xmin BETWEEN {x0} AND {x1} AND bbox.ymin BETWEEN {y0} AND {y1}
        AND coalesce(confidence, 0) >= {args.min_confidence} {status}
    """
    rows = con.execute(q).fetchall()
    out = []
    commercial = []
    for (pid, name, common, brand, conf, lat, lng, cats, alts, ds) in rows:
        tokens = {c for c in (cats or []) if c}
        cat = classify(tokens)
        ar = None
        if isinstance(common, dict):
            ar = common.get("ar")
        elif common:
            try:
                ar = dict(common).get("ar")
            except (TypeError, ValueError):
                ar = None
        if not ar and name and AR.search(name):
            ar = name
        en = name if name and not AR.search(name) else None
        root = next(iter(sorted(tokens & NON_COMMERCIAL_ROOTS)), None)
        if not cat and not root and tokens:
            commercial.append([round(lat, 6), round(lng, 6)])
        if not cat:
            continue
        if cat not in ("mosque", "school", "kindergarten", "park", "hospital"):
            commercial.append([round(lat, 6), round(lng, 6)])
        # id: short, collision-safe and stable across runs (a prefix of the Overture id is not unique)
        out.append({"id": "o" + hashlib.blake2b(pid.encode(), digest_size=8).hexdigest(), "cat": cat, "ar": ar, "en": en, "brand": brand,
                    "lat": round(lat, 6), "lng": round(lng, 6),
                    "conf": round(conf or 0, 2), "prim": sorted(tokens)[:4], "ds": sorted(set(ds or []))})
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"release": rel, "places": out, "commercial": commercial}, f, ensure_ascii=False)
    by = {}
    for p in out:
        by[p["cat"]] = by.get(p["cat"], 0) + 1
    # confidence profile per category (to tune thresholds)
    for c in sorted(by):
        cs = sorted(p["conf"] for p in out if p["cat"] == c)
        q = lambda f: cs[min(len(cs) - 1, int(f * len(cs)))]
        multi = sum(1 for p in out if p["cat"] == c and len(p["ds"]) > 1)
        print(f"  {c:13} n={len(cs):4}  conf p10={q(.1):.2f} p50={q(.5):.2f} p90={q(.9):.2f}  multi-source={multi}", file=sys.stderr)
    print(f"overture {rel}: {len(rows):,} places in bbox → {len(out):,} useful, {len(commercial):,} commercial points "
          f"({time.time() - t0:.0f}s) {json.dumps(by)}", file=sys.stderr)


if __name__ == "__main__":
    main()
