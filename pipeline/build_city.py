#!/usr/bin/env python3
"""
تجهيز بيانات مدينة من خريطة OpenStreetMap لتطبيق واثق.

يقرأ ملف .osm.pbf لمدينة (مثل الرياض) ويطلع ملفات صغيرة يستخدمها التطبيق بدون أي خدمة مدفوعة:

  meta.json        وصف البيانات: تاريخ الخريطة، حدود المدينة، الأعداد
  pois.json        الأماكن المهمة مصنفة (مساجد، مدارس، بقالات، صيدليات، مترو، مستشفيات، مولات ...)
  major.json       شبكة الطرق الرئيسية للمدينة كاملة (لحساب مسافة القيادة للأماكن البعيدة)
  g/X_Y.json       شبكة الطرق التفصيلية لكل مربع (للمشي والقيادة القريبة)
  m/X_Y.json       رسم الخريطة لكل مربع (الطرق، الحدائق، المترو، الشوارع التجارية)
  overview.json    رسم مبسط للمدينة كاملة (الطرق الكبيرة والمترو والحدائق الكبيرة)

الاستخدام:
  python3 build_city.py riyadh.osm.pbf out/geo/riyadh --city riyadh

المسافات في التطبيق تُحسب على هذه الشبكة (طرق حقيقية)، مو بخط مستقيم.
البيانات © مساهمو OpenStreetMap، برخصة ODbL.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

import osmium

HERE = os.path.dirname(os.path.abspath(__file__))

# ----------------------------------------------------------------------------- geometry helpers

R_EARTH = 6371008.8


def hav(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R_EARTH * math.asin(min(1.0, math.sqrt(h)))


class Local:
    """Equirectangular projection around a reference point (good to a few cm inside one city)."""

    def __init__(self, lat0: float, lng0: float):
        self.lat0, self.lng0 = lat0, lng0
        self.kx = math.cos(math.radians(lat0)) * 111320.0
        self.ky = 110574.0

    def xy(self, lat: float, lng: float) -> tuple[float, float]:
        return (lng - self.lng0) * self.kx, (lat - self.lat0) * self.ky


def ring_area_centroid(pts: list[tuple[float, float]], proj: Local) -> tuple[float, float, float]:
    """Area (m², always positive) and centroid (lat, lng) of a closed ring given as (lat, lng)."""
    if len(pts) < 3:
        lat = sum(p[0] for p in pts) / max(1, len(pts))
        lng = sum(p[1] for p in pts) / max(1, len(pts))
        return 0.0, lat, lng
    xy = [proj.xy(*p) for p in pts]
    a = cx = cy = 0.0
    for i in range(len(xy) - 1):
        x0, y0 = xy[i]
        x1, y1 = xy[i + 1]
        cr = x0 * y1 - x1 * y0
        a += cr
        cx += (x0 + x1) * cr
        cy += (y0 + y1) * cr
    if abs(a) < 1e-9:
        lat = sum(p[0] for p in pts) / len(pts)
        lng = sum(p[1] for p in pts) / len(pts)
        return 0.0, lat, lng
    cx /= 3 * a
    cy /= 3 * a
    return abs(a) / 2, proj.lat0 + cy / proj.ky, proj.lng0 + cx / proj.kx


def simplify(pts: list[tuple[float, float]], tol_m: float, proj: Local) -> list[tuple[float, float]]:
    """Douglas–Peucker on (lat, lng) points with a tolerance in metres."""
    n = len(pts)
    if n <= 2 or tol_m <= 0:
        return pts
    xy = [proj.xy(*p) for p in pts]
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    tol2 = tol_m * tol_m
    while stack:
        i0, i1 = stack.pop()
        x0, y0 = xy[i0]
        x1, y1 = xy[i1]
        dx, dy = x1 - x0, y1 - y0
        L2 = dx * dx + dy * dy
        best, bi = -1.0, -1
        for i in range(i0 + 1, i1):
            px, py = xy[i]
            if L2 == 0:
                d2 = (px - x0) ** 2 + (py - y0) ** 2
            else:
                t = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / L2))
                d2 = (px - x0 - t * dx) ** 2 + (py - y0 - t * dy) ** 2
            if d2 > best:
                best, bi = d2, i
        if best > tol2 and bi > 0:
            keep[bi] = True
            stack.append((i0, bi))
            stack.append((bi, i1))
    return [p for p, k in zip(pts, keep) if k]


def seg_dist_m(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


class Grid:
    """Simple spatial hash for nearest-point queries (cell size in degrees)."""

    def __init__(self, cell: float):
        self.cell = cell
        self.cells: dict[tuple[int, int], list] = defaultdict(list)

    def key(self, lat: float, lng: float) -> tuple[int, int]:
        return int(math.floor(lat / self.cell)), int(math.floor(lng / self.cell))

    def add(self, lat: float, lng: float, item) -> None:
        self.cells[self.key(lat, lng)].append((lat, lng, item))

    def near(self, lat: float, lng: float, rings: int):
        ky, kx = self.key(lat, lng)
        for dy in range(-rings, rings + 1):
            for dx in range(-rings, rings + 1):
                yield from self.cells.get((ky + dy, kx + dx), ())

    def nearest(self, lat: float, lng: float, max_m: float):
        """Nearest item within max_m metres, searching outward ring by ring."""
        cell_m = self.cell * 111000
        max_rings = int(max_m / cell_m) + 1
        best, best_d = None, float("inf")
        ky, kx = self.key(lat, lng)
        for r in range(0, max_rings + 1):
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    if max(abs(dy), abs(dx)) != r:
                        continue
                    for (la, ln, it) in self.cells.get((ky + dy, kx + dx), ()):
                        d = hav(lat, lng, la, ln)
                        if d < best_d:
                            best, best_d = it, d
            # anything in ring r+1 is at least r*cell_m away
            if best is not None and best_d <= r * cell_m:
                break
        if best is None or best_d > max_m:
            return None, None
        return best, best_d


# ----------------------------------------------------------------------------- names

AR = re.compile(r"[؀-ۿ]")
LATIN = re.compile(r"[A-Za-z]")
SPACES = re.compile(r"\s+")


FARSI = str.maketrans({"پ": "ب", "چ": "ج", "ژ": "ز", "گ": "ك", "ک": "ك", "ی": "ي", "ى": "ى"})
EDGE_LATIN_HEAD = re.compile(r"^[A-Za-z0-9 .,&'’\-]*[A-Za-z][A-Za-z0-9 .,&'’\-]*(?=[؀-ۿ])")
EDGE_LATIN_TAIL = re.compile(r"(?<=[؀-ۿ\)])[A-Za-z0-9 .,&'’\-]*[A-Za-z][A-Za-z0-9 .,&'’\-]*$")


def clean(s: str) -> str:
    s = s.replace("ـ", "").translate(FARSI)  # tatweel; Farsi-keyboard letters
    s = SPACES.sub(" ", s).strip(" -|،,\\/.*_")
    return s


def arabic_part(s: str) -> str | None:
    """«مسجد الراجحي - Al Rajhi Mosque» → «مسجد الراجحي»."""
    if not AR.search(s):
        return None
    for sep in (" - ", " | ", " / ", "|", " – ", "(", "/"):
        if sep in s:
            parts = [p.strip(" )") for p in s.split(sep)]
            ar = [p for p in parts if AR.search(p) and not LATIN.search(p)]
            if ar:
                return clean(ar[0])
    s = EDGE_LATIN_TAIL.sub("", EDGE_LATIN_HEAD.sub("", s.strip()))
    return clean(s) or None


def load_json(name: str, default):
    path = os.path.join(HERE, name)
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


BRANDS: dict[str, str] = {k.lower(): v for k, v in load_json("brands.json", {}).items()}


def name_ar(tags) -> str | None:
    for k in ("name:ar", "official_name:ar", "name", "brand:ar", "operator:ar"):
        v = tags.get(k)
        if v:
            a = arabic_part(v)
            if a:
                return a
    for k in ("brand", "name:en", "name", "operator"):
        v = tags.get(k)
        if v and v.strip().lower() in BRANDS:
            return BRANDS[v.strip().lower()]
    return None


def name_en(tags) -> str | None:
    for k in ("name:en", "brand:en", "name", "brand"):
        v = tags.get(k)
        # skip machine transliterations such as «MustashfaalAmirMuhammadBin`Abdal`Aziz»
        if v and LATIN.search(v) and not AR.search(v) and "`" not in v and not re.search(r"[A-Za-z]{19,}", v):
            return clean(v)
    return None


# ----------------------------------------------------------------------------- categories

COMMERCIAL_AMENITY = {
    "restaurant", "cafe", "fast_food", "bank", "pharmacy", "clinic", "dentist", "doctors", "ice_cream",
    "bureau_de_change", "money_transfer", "car_rental", "car_wash", "laundry", "post_office", "marketplace",
}


def classify(tags) -> str | None:
    """Category of a point of interest, or None."""
    g = tags.get
    rw, pt, am, sh, le, hc = g("railway"), g("public_transport"), g("amenity"), g("shop"), g("leisure"), g("healthcare")
    if (rw == "station" and (g("station") == "subway" or g("subway") == "yes")) or (
        pt == "station" and g("subway") == "yes") or (rw == "station" and "metro" in (g("network", "") + g("name:en", "")).lower()):
        return "metro"
    if g("aeroway") == "terminal":
        return "terminal"
    if am == "place_of_worship" and g("religion", "muslim") == "muslim":
        return "mosque"
    if am == "school":
        return "school"
    if am in ("kindergarten", "childcare"):
        return "kindergarten"
    if am in ("university", "college"):
        return "university"
    if am == "hospital" or hc == "hospital":
        return "hospital"
    if am in ("clinic", "doctors") or hc in ("clinic", "centre", "doctor"):
        return "clinic"
    if am == "pharmacy" or hc == "pharmacy" or sh == "chemist":
        return "pharmacy"
    if sh == "mall":
        return "mall"
    if sh in ("supermarket", "hypermarket", "wholesale"):
        return "supermarket"
    if sh in ("convenience", "grocery", "general", "kiosk"):
        return "grocery"
    if sh == "bakery":
        return "bakery"
    if le in ("park", "garden") and g("access", "yes") not in ("private", "no"):
        return "park"
    if g("highway") == "bus_stop" or (pt == "platform" and g("bus") == "yes"):
        return "bus"
    if am == "fuel":
        return "fuel"
    if am in ("bank", "atm"):
        return "bank"
    return None


def is_commercial(tags) -> bool:
    sh = tags.get("shop")
    if sh and sh not in ("vacant", "no"):
        return True
    return tags.get("amenity") in COMMERCIAL_AMENITY or "office" in tags


# road classes: code, drivable, walkable, km/h (used by the app for time; kept here for documentation)
CLASSES = {
    "motorway": 1, "motorway_link": 2, "trunk": 3, "trunk_link": 4, "primary": 5, "primary_link": 6,
    "secondary": 7, "secondary_link": 8, "tertiary": 9, "tertiary_link": 10, "unclassified": 11,
    "residential": 12, "living_street": 13, "service": 14, "road": 15, "pedestrian": 16, "footway": 17,
    "path": 18, "steps": 19, "cycleway": 20,
}
DRIVE = {k for k, v in CLASSES.items() if v <= 15}
NO_WALK = {"motorway", "motorway_link", "trunk", "trunk_link"}
MAJOR_MAX = 10  # motorway … tertiary_link
SKIP_SERVICE = {"parking_aisle", "drive-through", "driveway", "emergency_access"}

# metro line names (Riyadh Metro uses line numbers 1–6 with colours)
METRO_LINES = {
    "1": ("المسار الأزرق", "Blue Line", "#1f6fd1"),
    "2": ("المسار الأحمر", "Red Line", "#d32f2f"),
    "3": ("المسار البرتقالي", "Orange Line", "#f08a00"),
    "4": ("المسار الأصفر", "Yellow Line", "#f2c200"),
    "5": ("المسار الأخضر", "Green Line", "#2e9b47"),
    "6": ("المسار البنفسجي", "Purple Line", "#7b3fa0"),
}


def oneway_of(tags, cls: str) -> int:
    ow = tags.get("oneway")
    if ow in ("yes", "1", "true"):
        return 1
    if ow == "-1":
        return -1
    if ow == "no":
        return 0
    if tags.get("junction") in ("roundabout", "circular") or cls in ("motorway", "motorway_link"):
        return 1
    return 0


# ----------------------------------------------------------------------------- reading

class City:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.cell = cfg["cell"]
        b = cfg["bbox"]  # [minLng, minLat, maxLng, maxLat]
        self.proj = Local((b[1] + b[3]) / 2, (b[0] + b[2]) / 2)
        self.ways: list[dict] = []          # routable highway ways
        self.draw_ways: list[dict] = []     # everything drawn on the map (roads + rails)
        self.areas: list[dict] = []         # parks / water / commercial land / campuses (drawn)
        self.pois: list[dict] = []
        self.commercial: list[tuple[float, float]] = []
        self.node_use: dict[int, int] = defaultdict(int)
        self.major_use: dict[int, int] = defaultdict(int)
        self.subway_lines: dict[int, set[str]] = defaultdict(set)   # way id → line refs
        self.line_info: dict[str, tuple[str, str, str]] = {}
        self.osm_time: str | None = None

    def inside(self, lat: float, lng: float) -> bool:
        b = self.cfg["bbox"]
        return b[1] <= lat <= b[3] and b[0] <= lng <= b[2]

    def read(self, path: str) -> None:
        t0 = time.time()
        reader = osmium.io.Reader(path, osmium.osm.NOTHING)
        hdr = reader.header()
        self.osm_time = hdr.get("osmosis_replication_timestamp") or hdr.get("timestamp") or None
        reader.close()

        fp = osmium.FileProcessor(path).with_locations().with_areas()
        n = 0
        for o in fp:
            n += 1
            t = o.type_str()
            if t == "n":
                self._node(o)
            elif t == "w":
                self._way(o)
            elif t == "r":
                self._relation(o)
            elif t == "a":
                self._area(o)
        print(f"read {n:,} objects in {time.time() - t0:.1f}s — ways {len(self.ways):,}, pois {len(self.pois):,}", file=sys.stderr)

    # nodes: points of interest
    def _node(self, n) -> None:
        tags = n.tags
        if not tags:
            return
        loc = n.location
        if not loc.valid() or not self.inside(loc.lat, loc.lon):
            return
        if is_commercial(tags):
            self.commercial.append((loc.lat, loc.lon))
        cat = classify(tags)
        if cat:
            self._poi("n", n.id, cat, tags, loc.lat, loc.lon, 0.0)

    def _poi(self, kind: str, oid: int, cat: str, tags, lat: float, lng: float, area: float) -> None:
        self.pois.append({
            "id": f"{kind}{oid}", "cat": cat, "ar": name_ar(tags), "en": name_en(tags), "lat": lat, "lng": lng,
            "area": area, "tags": {k: tags.get(k) for k in (
                "name", "name:ar", "name:en", "brand", "operator", "religion", "isced:level", "school:gender",
                "beds", "station", "network", "iata", "access", "leisure", "shop", "amenity", "healthcare",
                "operator:type", "wikidata") if tags.get(k)},
        })

    # ways: roads (routing + drawing) and railways (drawing)
    def _way(self, w) -> None:
        tags = w.tags
        hw = tags.get("highway")
        rw = tags.get("railway")
        if not hw and rw not in ("subway", "light_rail", "rail", "monorail"):
            return
        try:
            nodes = [(nd.ref, nd.lat, nd.lon) for nd in w.nodes]
        except osmium.InvalidLocationError:
            nodes = [(nd.ref, nd.lat, nd.lon) for nd in w.nodes if nd.location.valid()]
        if len(nodes) < 2:
            return
        if not any(self.inside(la, ln) for _, la, ln in nodes):
            return
        if rw:
            if tags.get("tunnel") == "yes" and rw == "rail":
                return
            self.draw_ways.append({"kind": "rail", "rail": rw, "id": w.id, "nodes": nodes, "tunnel": tags.get("tunnel") == "yes"})
            return
        cls = hw
        if cls not in CLASSES:
            return
        if cls == "service" and tags.get("service") in SKIP_SERVICE:
            # drawn only (thin) — not used for routing
            self.draw_ways.append({"kind": "road", "cls": CLASSES[cls], "id": w.id, "nodes": nodes, "ar": None, "en": None})
            return
        access = tags.get("access")
        drive = cls in DRIVE and access not in ("no", "private") and tags.get("motor_vehicle") not in ("no", "private")
        walk = (cls not in NO_WALK or tags.get("foot") in ("yes", "designated")) and tags.get("foot") not in ("no",) and access != "private"
        if tags.get("area") == "yes" and cls in ("pedestrian", "footway"):
            walk, drive = True, False
        ar = name_ar(tags)
        en = name_en(tags)
        rec = {
            "id": w.id, "cls": CLASSES[cls], "drive": drive, "walk": walk, "oneway": oneway_of(tags, cls) if drive else 0,
            "ar": ar, "en": en, "nodes": nodes,
        }
        if drive or walk:
            self.ways.append(rec)
            ids = [nd[0] for nd in nodes]
            for i in ids:
                self.node_use[i] += 1
            self.node_use[ids[0]] += 1
            self.node_use[ids[-1]] += 1
            if drive and CLASSES[cls] <= MAJOR_MAX:
                for i in ids:
                    self.major_use[i] += 1
                self.major_use[ids[0]] += 1
                self.major_use[ids[-1]] += 1
        self.draw_ways.append({"kind": "road", "cls": CLASSES[cls], "id": w.id, "nodes": nodes, "ar": ar, "en": en,
                               "tunnel": tags.get("tunnel") == "yes", "bridge": tags.get("bridge") == "yes"})

    def _relation(self, r) -> None:
        tags = r.tags
        if tags.get("type") == "route" and tags.get("route") in ("subway", "light_rail"):
            ref = (tags.get("ref") or "").strip()
            m = re.search(r"\d", ref) or re.search(r"\d", tags.get("name:en", "") or tags.get("name", ""))
            key = m.group(0) if m else ref
            colour = tags.get("colour")
            if key in METRO_LINES:
                ar, en, col = METRO_LINES[key]
                self.line_info[key] = (ar, en, colour or col)
            elif key:
                self.line_info[key] = (tags.get("name:ar") or tags.get("name") or key, tags.get("name:en") or key, colour or "#555")
            for mem in r.members:
                if mem.type == "w" and key:
                    self.subway_lines[mem.ref].add(key)

    def _area(self, a) -> None:
        tags = a.tags
        if not tags:
            return
        cat = classify(tags)
        le, lu, nat, am = tags.get("leisure"), tags.get("landuse"), tags.get("natural"), tags.get("amenity")
        draw_kind = None
        if le in ("park", "garden", "pitch", "playground") or lu in ("grass", "recreation_ground", "village_green", "forest") or nat in ("wood", "scrub"):
            draw_kind = "green"
        elif nat == "water" or lu in ("reservoir", "basin") or tags.get("water"):
            draw_kind = "water"
        elif lu in ("retail", "commercial"):
            draw_kind = "commercial"
        elif am in ("university", "college", "school", "hospital") or tags.get("aeroway") == "aerodrome":
            draw_kind = "campus"
        if not cat and not draw_kind:
            return
        rings = []
        try:
            for outer in a.outer_rings():
                rings.append([(p.lat, p.lon) for p in outer])
        except osmium.InvalidLocationError:
            return
        if not rings:
            return
        total, clat, clng, best = 0.0, 0.0, 0.0, -1.0
        for ring in rings:
            ar_, la, ln = ring_area_centroid(ring, self.proj)
            total += ar_
            if ar_ > best:
                best, clat, clng = ar_, la, ln
        if not self.inside(clat, clng):
            return
        kind = "w" if a.from_way() else "r"
        if cat and cat != "bus":
            self._poi(kind, a.orig_id(), cat, tags, clat, clng, total)
        if draw_kind:
            self.areas.append({"kind": draw_kind, "rings": rings, "area": total, "ar": name_ar(tags) if draw_kind == "green" else None})


# ----------------------------------------------------------------------------- routing graphs

def build_graph(ways: list[dict], use: dict[int, int], major_only: bool):
    """Split ways into edges between vertices (intersections and ends).

    Returns (vertices{id: (lat, lng)}, edges[(a, b, length_m, cls, flags, name, mid_lat, mid_lng)]).
    flags: 1 = drive a→b, 2 = drive b→a, 4 = walk.
    """
    verts: dict[int, tuple[float, float]] = {}
    edges = []
    for w in ways:
        if major_only and not (w["drive"] and w["cls"] <= MAJOR_MAX):
            continue
        nodes = w["nodes"]
        flags = 0
        if w["drive"]:
            ow = w["oneway"]
            flags |= 1 if ow >= 0 else 0
            flags |= 2 if ow <= 0 else 0
        if w["walk"] and not major_only:
            flags |= 4
        if flags == 0:
            continue
        name = w["ar"] if w["cls"] <= 12 else None
        start = 0
        length = 0.0
        for i in range(1, len(nodes)):
            length += hav(nodes[i - 1][1], nodes[i - 1][2], nodes[i][1], nodes[i][2])
            nid = nodes[i][0]
            if use.get(nid, 0) >= 2 or i == len(nodes) - 1:
                a, b = nodes[start], nodes[i]
                if a[0] != b[0]:
                    mid = nodes[(start + i) // 2]
                    verts[a[0]] = (a[1], a[2])
                    verts[b[0]] = (b[1], b[2])
                    edges.append((a[0], b[0], length, w["cls"], flags, name, mid[1], mid[2]))
                start, length = i, 0.0
    return verts, edges


def encode_graph(verts: dict[int, tuple[float, float]], edges: list, with_names: bool, en_of: dict | None = None) -> dict:
    """Compact JSON: vertex ids + coordinates delta-encoded, edges as flat int arrays."""
    ids = sorted({e[0] for e in edges} | {e[1] for e in edges})
    index = {v: i for i, v in enumerate(ids)}
    lat = [round(verts[v][0] * 1e6) for v in ids]
    lng = [round(verts[v][1] * 1e6) for v in ids]
    names: list[str] = []
    name_ix: dict[str, int] = {}
    flat = []
    for (a, b, L, cls, flags, name, _, _) in edges:
        ni = -1
        if with_names and name:
            ni = name_ix.setdefault(name, len(names))
            if ni == len(names):
                # "عربي\tEnglish" when the road has an English name (for the English copy)
                names.append(f"{name}\t{en_of[name]}" if en_of and name in en_of else name)
        flat.extend((index[a], index[b], max(1, round(L * 10)), cls, flags, ni))
    return {"ids": delta(ids), "lat": delta(lat), "lng": delta(lng), "e": flat, "names": names}


def delta(xs: list[int]) -> list[int]:
    out, prev = [], 0
    for x in xs:
        out.append(x - prev)
        prev = x
    return out


# ----------------------------------------------------------------------------- main build

def cell_of(lat: float, lng: float, cell: float) -> tuple[int, int]:
    return int(math.floor(lng / cell)), int(math.floor(lat / cell))


def notability(p: dict) -> float:
    """Bigger / better-known places rank higher when we look for the «best» of a category."""
    a = p["area"]
    tags = p["tags"]
    s = math.log10(a + 1) if a > 0 else 0.0
    if tags.get("wikidata"):
        s += 1.5
    if tags.get("beds"):
        try:
            s += math.log10(float(tags["beds"]) + 1)
        except ValueError:
            pass
    if p["ar"]:
        s += 0.3
    return round(s, 3)


# Overture places must carry a name that agrees with their category (or a known chain): its sources
# file embassies, doughnut shops and oud stores as «pharmacy» often enough to matter.
OV_NAME_FITS = {
    "pharmacy": r"صيدل|pharm|دواء|نهدي|nahdi|وايت|whites|بوتس|boots|المتحدة|united",
    "bakery": r"مخبز|مخابز|خبز|خباز|فرن|أفران|افران|تنور|فطير|فطائر|معجنات|منؤشة|مناقيش|صامولي|bake|bread|paul|بول|الحطب|hatab",
    "grocery": r"بقال|تموين|ماركت|market|mart\b|grocery|meat|أسواق|اسواق|خضار|خضروات|فواكه|ملحم|لحوم|مخضر|"
               r"الدانوب|danube|التميمي|tamimi|بنده|panda|العثيم|othaim|كارفور|carrefour|لولو|lulu|نستو|nesto|المزرعة|farm|بن داود|dawood|السدحان",
    "bank": r"بنك|مصرف|صراف|atm|bank|الراجحي|rajhi|الأهلي|الاهلي|snb|alahli|الإنماء|الانماء|alinma|البلاد|albilad|ساب|sabb|\bsab\b|الفرنسي|fransi|الجزيرة|الجزيره|jazira|riyad|\banb\b|العربي الوطني",
    "fuel": r"محطة|محطه|بنزين|وقود|petrol|fuel|gas station|الدريس|aldrees|ساسكو|sasco|نفط|naft|بترومين|petromin|المحروقات",
    "school": r"مدرس|مدارس|ابتدائ|متوسط|ثانوي|روضة|حضان|أكاديمي|اكاديمي|معهد|school|schule|école|ecole|sekolah|academy",
    "kindergarten": r"روضة|روضات|حضان|رياض الأطفال|رياض اطفال|nursery|kindergarten|\bkg\b|day ?care|montessori|pre-?school",
    "park": r"حديقة|حديقه|منتز|متنز|ممشى|ممشي|park|garden|walk",
    "hospital": r"مستشفى|مستشفي|مدينة الملك|مدينة الأمير|المدينة الطبية|مدينة طبية|hospital|medical city|عياد|مستوصف|مجمع|مركز|طبي|صحي|clinic|polyclinic|dental|أسنان",
    "supermarket": r"سوبر|هايبر|ماركت|market|mart\b|hyper|أسواق|اسواق|تموينات|"
                   r"الدانوب|danube|التميمي|tamimi|بنده|panda|العثيم|othaim|كارفور|carrefour|لولو|lulu|نستو|nesto|المزرعة|farm|بن داود|dawood|السدحان|مانويل|manuel|الراية|raya|سبار|spar",
    "clinic": r"عياد|مستوصف|مجمع|مركز|طبي|صحي|أسنان|اسنان|clinic|polyclinic|medical|dental|health",
}
OV_NAME_FITS = {k: re.compile(v, re.I) for k, v in OV_NAME_FITS.items()}

SCHOOL_WORD = re.compile(r"مدرس|مدارس|ابتدائ|متوسط|ثانوي|روضة|روضات|رياض الأطفال|حضان|أكاديمي|اكاديمي|معهد|school|schule|école|ecole|academy|nursery|kindergarten|\bkg\b|day ?care|montessori", re.I)
FUEL_BRAND = re.compile(r"الدريس|aldrees|ساسكو|sasco|محطة|محطه|بترومين|petromin|\bnaft\b|نفط", re.I)
PART_OF = re.compile(r"^\s*(بوابة|بوابه|مبنى|مبني|موقف|مواقف|مدخل|برج|gate|building|parking|entrance)\b", re.I)
GENERIC_AR = {"مستشفى", "مستشفي", "صيدلية", "صيدليه", "مدرسة", "مدرسه", "مخبز", "بقالة", "بقاله", "حديقة", "حديقه", "روضة", "عيادة", "بنك", "صراف", "محطة", "محطة وقود"}
VET = re.compile(r"بيطر|veterinar|\bvet\b|animal|حيوان|pet ?(clinic|care|hospital)", re.I)


def named_any(p: dict) -> bool:
    return bool(p["ar"] or p["en"] or p.get("named"))


HOSPITAL_NAME = re.compile(r"مستشفى|مستشفي|المستشفى|مدينة الملك|مدينة الأمير|المدينة الطبية|hospital|medical city", re.I)
NOT_HOSPITAL = re.compile(r"عياد|مجمع|مستوصف|مركز|طبي|صحي|أسنان|اسنان|clinic|polyclinic|medical|dental|pharmacy|صيدلي", re.I)
SUPER_CHAIN = re.compile(r"الدانوب|danube|التميمي|tamimi|بنده|هايبر بنده|panda|كارفور|carrefour|لولو|lulu|العثيم(?! ?(اكسبرس|إكسبرس|express))|othaim(?! ?express)|"
                         r"نستو|nesto|أسواق المزرعة|اسواق المزرعة|farm superstore|بن داود|bin ?dawood|مانويل|manuel|الراية|al ?raya|السدحان|sadhan", re.I)
HYPER_NAME = re.compile(r"هايبر|سوبر ?ماركت|ماركت|أسواق|hyper|market|supermarket|panda|carrefour|lulu|danube|othaim|tamimi", re.I)
MALL_NAME = re.compile(r"مول|مجمع|سنتر|بلازا|غاليري|جاليري|بارك|mall|center|centre|plaza|gallery|park|avenue|front|walk", re.I)


def keep_poi(p: dict, rules: dict) -> bool:
    cat, ar, area, tags = p["cat"], p["ar"], p["area"], p["tags"]
    if p["id"] in rules.get("exclude", []):
        return False
    if p["id"] in rules.get("notable", []):
        return True
    if p.get("src") == "ov":
        fits = OV_NAME_FITS.get(cat)
        text = " ".join(filter(None, [ar, p.get("named"), tags.get("brand")]))
        if fits is not None and not fits.search(text):
            return False
        # a gate, building or car park of a place is not the place; a bare «مستشفى» names nothing
        if PART_OF.search(text) or (ar and ar.strip() in GENERIC_AR):
            return False
    if cat in ("hospital", "clinic"):
        text = " ".join(filter(None, [ar, p["en"], tags.get("name"), p.get("named")]))
        if VET.search(text):
            return False
    if cat == "hospital":
        text = " ".join(filter(None, [ar, p["en"], tags.get("name")]))
        if HOSPITAL_NAME.search(text):
            return True
        if NOT_HOSPITAL.search(text) and area < 20000:
            p["cat"] = "clinic"
            return named_any(p)
        return area >= 8000
    if cat == "mall":
        text = " ".join(filter(None, [ar, p["en"]]))
        if HYPER_NAME.search(text):
            p["cat"] = "supermarket"   # a hypermarket tagged as a mall
            return True
        # «Montblanc - Solitaire mall» is a shop inside a mall: real malls are big buildings
        return area >= 12000 or (area >= 4000 and bool(MALL_NAME.search(text)))
    if cat in ("grocery", "supermarket") and FUEL_BRAND.search(" ".join(filter(None, [ar, p["en"], tags.get("brand"), p.get("named")]))):
        return False   # the shop of a fuel station is not where you do the weekly shopping
    if cat == "grocery":
        if SUPER_CHAIN.search(" ".join(filter(None, [ar, p["en"], tags.get("brand")]))):
            p["cat"] = "supermarket"
        return True
    if cat == "university":
        return area >= 20000 or bool(tags.get("wikidata"))
    if cat == "park":
        return area >= 1500 or bool(ar)
    named = bool(ar or p["en"] or p.get("named"))
    if cat in ("school", "kindergarten"):
        if p.get("src") == "ov":
            # Overture schools come partly from social-media pages: demand a school word and good confidence
            text = " ".join(filter(None, [ar, p.get("named")]))
            if not SCHOOL_WORD.search(text) or p.get("conf", 0) < 0.75:
                return False
        return named
    if cat in ("supermarket", "pharmacy", "clinic", "bakery", "bank"):
        return named
    return True


def school_info(p: dict) -> dict:
    t = " ".join(filter(None, [p["ar"], p["tags"].get("name")]))
    info = {}
    g = p["tags"].get("school:gender")
    if re.search(r"بنات|للبنات|البنات|girls", t, re.I) or g == "female":
        info["g"] = "f"
    elif re.search(r"بنين|للبنين|البنين|boys", t, re.I) or g == "male":
        info["g"] = "m"
    if re.search(r"ابتدائ", t):
        info["lv"] = "p"
    elif re.search(r"متوسط", t):
        info["lv"] = "m"
    elif re.search(r"ثانوي", t):
        info["lv"] = "s"
    if re.search(r"عالمي|international|أهلي|الأهلية|private", t, re.I):
        info["pv"] = 1
    return info


def build(pbf: str, out: str, cfg: dict, osm_date: str | None = None, overture: str | None = None) -> None:
    city = City(cfg)
    city.read(pbf)
    if osm_date:
        city.osm_time = osm_date
    ov_release = None
    if overture and os.path.exists(overture):
        with open(overture, encoding="utf-8") as f:
            ov = json.load(f)
        ov_release = ov.get("release")
        n0 = len(city.pois)
        for q in ov.get("places", []):
            if not city.inside(q["lat"], q["lng"]):
                continue
            ar = q.get("ar")
            if ar:
                ar = arabic_part(ar)
            if not ar:
                for k in (q.get("brand"), q.get("en")):
                    if k and k.strip().lower() in BRANDS:
                        ar = BRANDS[k.strip().lower()]
                        break
            brand = q.get("brand")
            en = brand if brand and brand.strip().lower() in BRANDS else None
            city.pois.append({"id": q["id"], "cat": q["cat"], "ar": ar, "en": en, "lat": q["lat"], "lng": q["lng"], "area": 0.0,
                              "tags": {"brand": brand} if brand else {}, "src": "ov", "conf": q.get("conf", 0),
                              "named": q.get("en") or q.get("ar")})
        city.commercial.extend((la, ln) for la, ln in ov.get("commercial", []) if city.inside(la, ln))
        print(f"overture {ov_release}: +{len(city.pois) - n0:,} places, +{len(ov.get('commercial', [])):,} commercial points", file=sys.stderr)
    cell = cfg["cell"]
    rules = load_json(os.path.join("overrides", f"{cfg['id']}.json"), {})
    proj = city.proj
    os.makedirs(os.path.join(out, "g"), exist_ok=True)
    os.makedirs(os.path.join(out, "m"), exist_ok=True)

    road_rename = rules.get("roads", {})
    if road_rename:
        for w in city.ways + city.draw_ways:
            if w.get("ar") in road_rename:
                w["ar"] = road_rename[w["ar"]]

    # ---- routing graphs
    t0 = time.time()
    lv, le = build_graph(city.ways, city.node_use, major_only=False)
    mv, me = build_graph(city.ways, city.major_use, major_only=True)
    print(f"graph: local {len(lv):,} vertices / {len(le):,} edges; major {len(mv):,} / {len(me):,} ({time.time() - t0:.1f}s)", file=sys.stderr)

    by_cell: dict[tuple[int, int], list] = defaultdict(list)
    for e in le:
        by_cell[cell_of(e[6], e[7], cell)].append(e)
    graph_cells = []
    for (cx, cy), edges in by_cell.items():
        data = encode_graph(lv, edges, with_names=False)
        write_json(os.path.join(out, "g", f"{cx}_{cy}.json"), data)
        graph_cells.append([cx, cy])
    # one English name per Arabic road name (the most common spelling across its ways)
    en_votes: dict[str, Counter] = defaultdict(Counter)
    for w in city.ways:
        if w["ar"] and w["en"]:
            en_votes[w["ar"]][w["en"].replace("\t", " ")] += 1
    en_of = {ar: c.most_common(1)[0][0] for ar, c in en_votes.items()}
    write_json(os.path.join(out, "major.json"), encode_graph(mv, me, with_names=True, en_of=en_of))

    # vertex indexes for snapping
    drive_v, walk_v = Grid(0.002), Grid(0.002)
    seen_d, seen_w = set(), set()
    for (a, b, _, _, flags, _, _, _) in le:
        for v in (a, b):
            if flags & 3 and v not in seen_d:
                seen_d.add(v)
                drive_v.add(*lv[v], v)
            if flags & 4 and v not in seen_w:
                seen_w.add(v)
                walk_v.add(*lv[v], v)
    major_v = Grid(0.01)
    for v, (la, ln) in mv.items():
        major_v.add(la, ln, v)

    # ---- metro lines per station (by distance to subway tracks)
    rail_grid = Grid(0.003)
    for w in city.draw_ways:
        if w["kind"] == "rail" and w["id"] in city.subway_lines:
            for _, la, ln in w["nodes"]:
                rail_grid.add(la, ln, w["id"])

    # ---- points of interest
    pois = [p for p in city.pois if keep_poi(p, rules)]
    # de-duplicate (same place mapped as a point and as a building)
    pois.sort(key=lambda p: (-p["area"], p.get("src") == "ov"))   # OpenStreetMap wins over Overture on duplicates
    dedup_grid = Grid(0.002)
    kept = []

    def norm(s):
        return re.sub(r"\s+|^ال", "", (s or "").translate(str.maketrans("أإآةى", "ااايه"))).lower()

    for p in pois:
        dup = False
        for (la, ln, q) in dedup_grid.near(p["lat"], p["lng"], 2):
            if q["cat"] != p["cat"]:
                continue
            d = hav(la, ln, p["lat"], p["lng"])
            big = p["cat"] in ("mall", "hospital", "university", "metro", "park")
            pn, qn = norm(p["ar"] or p["en"]), norm(q["ar"] or q["en"])
            # the same named shop from two sources can sit 100–200 m apart (Overture points are rough)
            same = bool(pn) and pn == qn and p["cat"] not in ("mosque", "bus", "fuel", "bank")
            limit = 250 if same else (150 if big else 70)
            if d < limit and (big or same or p["cat"] not in ("mosque", "school", "bus", "fuel") or
                              (q["ar"] or q["en"]) == (p["ar"] or p["en"]) or not (p["ar"] or p["en"])):
                if not q["ar"] and p["ar"]:
                    q["ar"] = p["ar"]   # keep the Arabic name if only the duplicate had it
                dup = True
                break
        if not dup:
            dedup_grid.add(p["lat"], p["lng"], p)
            kept.append(p)
    rename = rules.get("rename", {})
    cats: dict[str, list] = defaultdict(list)
    terminals = []
    for p in kept:
        if p["id"] in rename:
            p["ar"] = rename[p["id"]]
        if p["cat"] == "terminal":
            terminals.append(p)
            continue
        extra: dict = {}
        if p["cat"] == "mosque":
            if p["ar"] and "جامع" in p["ar"]:
                extra["j"] = 1
        elif p["cat"] in ("school", "kindergarten"):
            extra = school_info(p)
        elif p["cat"] == "metro":
            lines = set()
            for (la, ln, wid) in rail_grid.near(p["lat"], p["lng"], 1):
                if hav(la, ln, p["lat"], p["lng"]) < 250:
                    lines |= city.subway_lines.get(wid, set())
            if lines:
                extra["ln"] = sorted(lines)
        elif p["cat"] in ("supermarket", "pharmacy", "grocery", "bakery", "bank", "fuel") and p["tags"].get("brand"):
            extra["b"] = 1
        w_id, w_d = walk_v.nearest(p["lat"], p["lng"], 400)
        d_id, d_d = drive_v.nearest(p["lat"], p["lng"], 600)
        m_id, m_d = major_v.nearest(p["lat"], p["lng"], 4000)
        cats[p["cat"]].append([
            p["id"], p["ar"], p["en"], round(p["lat"], 6), round(p["lng"], 6), notability(p), extra or None,
            w_id, round(w_d) if w_d is not None else None,
            d_id, round(d_d) if d_d is not None else None,
            m_id, round(m_d) if m_d is not None else None,
        ])

    # airport: the passenger terminals are what people drive to (not the middle of the runway)
    ap = cfg.get("airport")
    if ap:
        if terminals:
            near_t = [t for t in terminals if hav(t["lat"], t["lng"], ap["lat"], ap["lng"]) < 8000]
            if near_t:
                tl = sum(t["lat"] for t in near_t) / len(near_t)
                tg = sum(t["lng"] for t in near_t) / len(near_t)
                ap = {**ap, "lat": tl, "lng": tg}
        d_id, d_d = drive_v.nearest(ap["lat"], ap["lng"], 3000)
        m_id, m_d = major_v.nearest(ap["lat"], ap["lng"], 6000)
        cats["airport"].append([ap["id"], ap["ar"], ap["en"], round(ap["lat"], 6), round(ap["lng"], 6), 9.0, None, None, None,
                                d_id, round(d_d) if d_d is not None else None, m_id, round(m_d) if m_d is not None else None])

    poi_out = {"fields": ["id", "ar", "en", "lat", "lng", "score", "extra", "walkV", "walkD", "driveV", "driveD", "majorV", "majorD"],
               "lines": {k: list(v) for k, v in city.line_info.items()}, "cats": cats}
    write_json(os.path.join(out, "pois.json"), poi_out)

    # ---- commercial streets: count shops/restaurants along each named street
    com_grid = Grid(0.0015)
    for (la, ln) in city.commercial:
        com_grid.add(la, ln, 1)
    street_shops: dict[int, int] = {}
    groups: dict[tuple[str, tuple[int, int]], list] = defaultdict(lambda: [0, 0.0, []])   # (name, cell) → [shops, metres, way ids]
    for w in city.draw_ways:
        if w["kind"] != "road" or not w.get("ar") or not (5 <= w["cls"] <= 13):
            continue
        nodes = w["nodes"]
        xy = [proj.xy(la, ln) for _, la, ln in nodes]
        seg = [math.hypot(xy[i][0] - xy[i - 1][0], xy[i][1] - xy[i - 1][1]) for i in range(1, len(xy))]
        length = sum(seg)
        if length < 40:
            continue
        reach = 60 if w["cls"] <= 8 else 40          # wide boulevards have service lanes before the shop fronts
        # points every ~70 m along the street
        samples = [(nodes[0][1], nodes[0][2])]
        for i, L in enumerate(seg):
            k = int(L // 70)
            for j in range(1, k + 1):
                t = j * 70 / L
                samples.append((nodes[i][1] + (nodes[i + 1][1] - nodes[i][1]) * t, nodes[i][2] + (nodes[i + 1][2] - nodes[i][2]) * t))
            samples.append((nodes[i + 1][1], nodes[i + 1][2]))
        seen = set()
        count = 0
        for (la, ln) in samples:
            for (pla, pln, _) in com_grid.near(la, ln, 1):
                key = (round(pla, 6), round(pln, 6))
                if key in seen:
                    continue
                px, py = proj.xy(pla, pln)
                d = min(seg_dist_m(px, py, xy[i][0], xy[i][1], xy[i + 1][0], xy[i + 1][1]) for i in range(len(xy) - 1))
                if d <= reach:
                    seen.add(key)
                    count += 1
        mid = nodes[len(nodes) // 2]
        g = groups[(w["ar"], cell_of(mid[1], mid[2], cell))]
        g[0] += count
        g[1] += length
        g[2].append((w["id"], count, length))
    for (name, _), (shops, metres, ways) in groups.items():
        # a stretch of street (inside one map cell) with shops all along it
        if shops >= 8 and shops / max(metres / 1000, 0.25) >= 10:
            for (wid, c, _) in ways:
                street_shops[wid] = max(c, shops)
        else:
            for (wid, c, L) in ways:
                if c >= 6 and c / (L / 1000) >= 12:
                    street_shops[wid] = c

    # ---- map drawing tiles
    draw_cells: dict[tuple[int, int], dict] = defaultdict(lambda: {"r": [], "a": [], "names": []})
    name_ix: dict[tuple[int, int], dict[str, int]] = defaultdict(dict)

    def cells_of(points):
        lats = [p[0] for p in points]
        lngs = [p[1] for p in points]
        c0 = cell_of(min(lats), min(lngs), cell)
        c1 = cell_of(max(lats), max(lngs), cell)
        for cx in range(c0[0], c1[0] + 1):
            for cy in range(c0[1], c1[1] + 1):
                yield cx, cy

    def enc(points):
        flat, pla, pln = [], 0, 0
        for la, ln in points:
            a, b = round(la * 1e5), round(ln * 1e5)
            flat.extend((a - pla, b - pln))
            pla, pln = a, b
        return flat

    overview = {"r": [], "a": [], "names": []}
    ov_ix: dict[str, int] = {}
    for w in city.draw_ways:
        pts = [(la, ln) for _, la, ln in w["nodes"]]
        if w["kind"] == "rail":
            lines = sorted(city.subway_lines.get(w["id"], set()))
            code = 30 if w["rail"] in ("subway", "light_rail", "monorail") else 31
            simp = simplify(pts, 2.0, proj)
            rec = [code, -1, (1 if w.get("tunnel") else 0), lines[0] if lines else "", enc(simp)]
            for c in cells_of(simp):
                draw_cells[c]["r"].append(rec)
            ov = simplify(pts, 12.0, proj)
            overview["r"].append([code, -1, (1 if w.get("tunnel") else 0), lines[0] if lines else "", enc(ov)])
            continue
        cls = w["cls"]
        simp = simplify(pts, 1.5 if cls >= 11 else 2.5, proj)
        flags = (1 if w.get("tunnel") else 0) | (2 if w.get("bridge") else 0) | (4 if w["id"] in street_shops else 0)
        for c in cells_of(simp):
            ni = -1
            if w.get("ar"):
                ix = name_ix[c]
                ni = ix.setdefault(w["ar"], len(ix))
                if ni == len(draw_cells[c]["names"]):
                    draw_cells[c]["names"].append(w["ar"])
            draw_cells[c]["r"].append([cls, ni, flags, street_shops.get(w["id"], 0), enc(simp)])
        if cls <= 8:
            ni = -1
            if w.get("ar") and cls <= 6:
                ni = ov_ix.setdefault(w["ar"], len(ov_ix))
                if ni == len(overview["names"]):
                    overview["names"].append(w["ar"])
            overview["r"].append([cls, ni, flags & 3, 0, enc(simplify(pts, 10.0 if cls <= 4 else 6.0, proj))])
    kind_code = {"green": 1, "water": 2, "commercial": 3, "campus": 4}
    for a in city.areas:
        for ring in a["rings"]:
            simp = simplify(ring, 2.0, proj)
            if len(simp) < 4:
                continue
            rec = [kind_code[a["kind"]], enc(simp)]
            for c in cells_of(simp):
                draw_cells[c]["a"].append(rec)
        if a["kind"] in ("green", "water") and a["area"] >= 40000:
            for ring in a["rings"]:
                simp = simplify(ring, 10.0, proj)
                if len(simp) >= 4:
                    overview["a"].append([kind_code[a["kind"]], enc(simp)])
    map_cells = []
    for (cx, cy), data in draw_cells.items():
        write_json(os.path.join(out, "m", f"{cx}_{cy}.json"), data)
        map_cells.append([cx, cy])
    write_json(os.path.join(out, "overview.json"), overview)

    counts = {k: len(v) for k, v in cats.items()}
    meta = {
        "v": 1, "city": cfg["id"], "name": cfg["ar"], "cell": cell, "bbox": cfg["bbox"],
        "osm": city.osm_time, "built": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "graphCells": sorted(graph_cells), "mapCells": sorted(map_cells), "counts": counts,
        "streets": {"commercial": len(street_shops)},
        "attribution": "© مساهمو OpenStreetMap — ODbL" + (" · Overture Maps — CDLA Permissive 2.0" if ov_release else ""),
        "overture": ov_release,
    }
    write_json(os.path.join(out, "meta.json"), meta)
    print(json.dumps({"counts": counts, "commercialStreets": len(street_shops), "graphCells": len(graph_cells),
                      "mapCells": len(map_cells)}, ensure_ascii=False), file=sys.stderr)


def write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pbf")
    ap.add_argument("out")
    ap.add_argument("--city", default="riyadh")
    ap.add_argument("--osm-date", default=None, help="date of the OpenStreetMap data (from the source file header)")
    ap.add_argument("--overture", default=None, help="extra places from overture.py (JSON)")
    args = ap.parse_args()
    cities = load_json("cities.json", {})
    if args.city not in cities:
        sys.exit(f"unknown city {args.city}; known: {', '.join(cities)}")
    build(args.pbf, args.out, cities[args.city], args.osm_date, args.overture)


if __name__ == "__main__":
    main()
