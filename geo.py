"""Betriebe im Umkreis einer Verkehrsmassnahme bestimmen.

Quellen:
- Adressen und Koordinaten: geo.admin.ch (amtliches Gebäudeadressverzeichnis des Bundes)
- Betriebe (Restaurants, Läden, Handwerk, Büros, Hotels) und Strassenverläufe:
  OpenStreetMap über die Overpass-Schnittstelle (© OpenStreetMap-Mitwirkende, ODbL)
"""
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

RADIUS = 100  # Meter
ROOT = Path(__file__).resolve().parent
GEO_CACHE = ROOT / "cache" / "geo.json"
UA = {"User-Agent": "verkehrsanordnungen-basel (GitHub Actions; Kontakt via GitHub TamaraHunziker1986)"}
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]
OSM_CACHE = ROOT / "cache" / "osm.json"
OSM_MAX_AGE_DAYS = 7

POI_QUERY = """[out:json][timeout:240];
area["ISO3166-2"="CH-BS"]->.a;
(
  nwr["shop"]["name"]["shop"!="vacant"](area.a);
  nwr["craft"]["name"](area.a);
  nwr["office"]["name"](area.a);
  nwr["amenity"~"^(restaurant|cafe|bar|pub|fast_food|biergarten|ice_cream|food_court|pharmacy|bank|car_rental|car_wash|fuel|marketplace|veterinary|dentist|doctors|clinic)$"]["name"](area.a);
  nwr["tourism"~"^(hotel|hostel|guest_house|motel|apartment)$"]["name"](area.a);
);
out center tags;"""

STREET_QUERY = """[out:json][timeout:240];
area["ISO3166-2"="CH-BS"]->.a;
way["highway"]["name"](area.a);
out geom tags;"""

CAT_NAMES = {"G": "Gastronomie", "U": "Hotels", "L": "Läden", "H": "Handwerk und Gewerbe",
             "A": "Auto und Verkehr", "D": "Dienstleistung und Büros", "M": "Gesundheit"}


def _get(url, data=None, timeout=300, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise
            print(f"  geo: Fehler {e}, neuer Versuch", file=sys.stderr)
            time.sleep(10 * (i + 1))


def overpass(query):
    last = None
    for url in OVERPASS:
        try:
            return _get(url, data=urllib.parse.urlencode({"data": query}).encode())
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"  Overpass {url} nicht erreichbar: {e}", file=sys.stderr)
    raise last


def category(t):
    a, s = t.get("amenity", ""), t.get("shop", "")
    if a in ("restaurant", "cafe", "bar", "pub", "fast_food", "biergarten", "ice_cream", "food_court"):
        return "G"
    if t.get("tourism"):
        return "U"
    if a in ("pharmacy", "dentist", "doctors", "clinic", "veterinary") or t.get("office") in ("physician", "therapist"):
        return "M"
    if a in ("car_rental", "car_wash", "fuel") or s in ("car", "car_repair", "car_parts", "bicycle", "motorcycle", "tyres"):
        return "A"
    if t.get("craft"):
        return "H"
    if s:
        return "L"
    return "D"


def load_pois():
    j = overpass(POI_QUERY)
    pois, seen = [], set()
    for e in j.get("elements", []):
        t = e.get("tags", {})
        lat = e.get("lat") or (e.get("center") or {}).get("lat")
        lon = e.get("lon") or (e.get("center") or {}).get("lon")
        if lat is None or not t.get("name"):
            continue
        key = (t["name"], round(lat, 4), round(lon, 4))
        if key in seen:
            continue
        seen.add(key)
        addr = " ".join(x for x in (t.get("addr:street", ""), t.get("addr:housenumber", "")) if x)
        pois.append((t["name"], category(t), lat, lon, addr))
    return pois


def norm(s):
    s = s.lower().replace("ß", "ss")
    s = re.sub(r"str\b\.?", "strasse", s)
    return re.sub(r"[^a-z0-9äöüéèà]", "", s)


def street_specs(s):
    """«Paradieshofstrasse Wanderstr bis Reusstr, Wanderstrasse Ecke Paradieshofstr» ->
    [(Strasse, von, bis)]. Klammerzusätze wie «(Nebenfahrbahn)» fallen weg."""
    s = re.sub(r"\([^)]*\)", "", s)
    out = []
    for part in re.split(r",|\s-\s?|\s?-\s|\bund\b", s):
        part = re.sub(r"\b(Riehen|Bettingen|Basel|Bereich|Rheinufer|Abschnitt|vis à vis|Höhe Hausnummern|Höhe|Nr\.?)\b", " ", part)
        part = re.sub(r"\s+", " ", part).strip(" .")
        if not part:
            continue
        m = re.match(r"^(.+?)\s+Ecke\s+(.+)$", part)
        if m:
            out.append((m.group(1).strip(), m.group(2).strip(), None))
            continue
        m = re.match(r"^(.+?(?:strasse|gasse|weg|ring|platz|allee|graben|rain|berg|vorstadt|steg|weglein|promenade|quai|brücke|anlage|matte|matten|loh))\s+(.+?)\s+bis\s+(.+)$", part, re.I)
        if m:
            out.append((m.group(1).strip(), m.group(2).strip(), m.group(3).strip()))
            continue
        out.append((re.sub(r"\s*\d.*$", "", part).strip(), None, None))
    return [o for o in out if len(o[0]) > 3]


def load_streets():
    j = overpass(STREET_QUERY)
    streets = {}
    for e in j.get("elements", []):
        g = e.get("geometry")
        if not g:
            continue
        streets.setdefault(norm(e["tags"]["name"]), []).append([(p["lat"], p["lon"]) for p in g])
    return streets


# ---------- Geometrie ----------

def _xy(lat, lon, lat0):
    return (lon * 111320 * math.cos(math.radians(lat0)), lat * 110540)


def dist_pt(a, b):
    lat0 = a[0]
    ax, ay = _xy(*a, lat0)
    bx, by = _xy(*b, lat0)
    return math.hypot(ax - bx, ay - by)


def dist_seg(p, a, b):
    lat0 = p[0]
    px, py = _xy(*p, lat0)
    ax, ay = _xy(*a, lat0)
    bx, by = _xy(*b, lat0)
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0 if L == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(px - ax - t * dx, py - ay - t * dy)


def dist_line(p, line):
    if len(line) == 1:
        return dist_pt(p, line[0])
    return min(dist_seg(p, line[i], line[i + 1]) for i in range(len(line) - 1))


# ---------- Adressen ----------

class Geocoder:
    def __init__(self):
        self.cache = json.loads(GEO_CACHE.read_text(encoding="utf-8")) if GEO_CACHE.exists() else {}
        self.calls = 0

    def save(self):
        GEO_CACHE.parent.mkdir(exist_ok=True)
        GEO_CACHE.write_text(json.dumps(self.cache, ensure_ascii=False, sort_keys=True), encoding="utf-8")

    def __call__(self, street, number, town):
        key = f"{street} {number}, {town}"
        if key in self.cache:
            return self.cache[key]
        q = urllib.parse.urlencode({"searchText": f"{street} {number} {town}", "type": "locations",
                                    "origins": "address", "limit": 5, "sr": 4326})
        res = None
        try:
            j = _get("https://api3.geo.admin.ch/rest/services/api/SearchServer?" + q, timeout=30)
            self.calls += 1
            for r in j.get("results", []):
                at = r.get("attrs", {})
                label = re.sub(r"<[^>]+>", "", at.get("label", ""))
                # Strasse, Hausnummer und Gemeinde müssen stimmen
                if norm(street) in norm(label) and re.search(rf"\b{re.escape(str(number))}\b", label) \
                        and town.lower() in label.lower():
                    res = [at["lat"], at["lon"]]
                    break
            time.sleep(0.2)
        except Exception as e:  # noqa: BLE001
            print(f"  Adresse nicht gefunden ({key}): {e}", file=sys.stderr)
            return None
        if res:
            self.cache[key] = res
        return res

    def near(self, street, number, town):
        """Hausnummer oder, falls es sie nicht gibt, die nächste auf derselben Strassenseite."""
        p = self(street, number, town)
        if p or not str(number).isdigit():
            return p
        n = int(number)
        for d in (2, -2, 4, -4):
            if n + d > 0:
                p = self(street, n + d, town)
                if p:
                    return p
        return None


# ---------- Orte aus dem Text lesen ----------

LIEG = re.compile(r"Liegenschaft(?:en)?\s+(?P<str>[^,:]*?)\s*Nrn?\.\s*(?P<a>\d+[a-z]?)"
                  r"(?:\s*(?:-|–|bis|und)\s*(?P<b>\d+[a-z]?))?", re.I)
CROSS = re.compile(r"(?:Einmündung (?:in |)(?:den |die |das |)|Verzweigung |Höhe |Kreuzung (?:mit |)(?:der |dem |)|Ecke )"
                   r"(?P<x>[A-ZÄÖÜ][\w.\- ]+?(?:strasse|gasse|weg|ring|platz|allee|graben|rain|berg|vorstadt|steg|weglein|promenade|quai|brücke|matten))", re.I)
BETWEEN = re.compile(r"(?:zwischen|Abschnitt)\s+(?:der |dem |)(?P<x>[A-ZÄÖÜ][\w.\- ]+?)\s+(?:und|bis)\s+(?:der |dem |zur |zum |)(?P<y>[A-ZÄÖÜ][\w.\- ]+?)(?=[\s:,(]|$)")
ADDR_IN_TITLE = re.compile(r"([A-ZÄÖÜ][\w.\- ]*?[a-zäöü])\s+(\d+[a-z]?)(?=\s*(?:[,+/]|-|$|\s+\d))")


def town_of(rec):
    s = rec[2] + " " + rec[3]
    if "Riehen" in s:
        return "Riehen"
    if "Bettingen" in s and "Basel, Bettingen" not in rec[2]:
        return "Bettingen"
    return "Basel"


def main_streets(rec):
    return [x[0] for x in street_specs(rec[3])]


class Locator:
    def __init__(self, geocode, streets):
        self.geocode, self.streets = geocode, streets

    def street_lines(self, name):
        return self.streets.get(norm(name), [])

    def crossing(self, a, b):
        """Punkt, an dem sich zwei Strassen am nächsten kommen."""
        best = None
        for la in self.street_lines(a):
            for lb in self.street_lines(b):
                for p in la:
                    for q in lb:
                        d = dist_pt(p, q)
                        if best is None or d < best[0]:
                            best = (d, p)
        return best[1] if best and best[0] < 40 else None

    def section(self, street, a, b):
        pa, pb = self.crossing(street, a), self.crossing(street, b)
        lines = self.street_lines(street)
        if not (pa and pb and lines):
            return None
        lat1, lat2 = sorted((pa[0], pb[0]))
        lon1, lon2 = sorted((pa[1], pb[1]))
        pad = 0.0004  # rund 40 m
        out = []
        for line in lines:
            seg = [p for p in line if lat1 - pad <= p[0] <= lat2 + pad and lon1 - pad <= p[1] <= lon2 + pad]
            if seg:
                out.append(seg)
        return out or None

    def locate(self, rec):
        """Liefert (Punkte, Linien, Genauigkeit)."""
        town = town_of(rec)
        mains = main_streets(rec)
        main = mains[0] if mains else ""
        points, lines, kinds = [], [], set()
        text = rec[6]
        items = [t.strip() for t in re.split(r"\n\s*-\s*|^\s*-\s*", text) if t.strip()] or [text]
        if rec[1] in ("VE40",):
            for it in items:
                head = it.split(":")[0] if ":" in it else it[:200]
                found = False
                for m in LIEG.finditer(head):
                    st = m.group("str").strip()
                    st = re.sub(r"^(Eck|der|den|dem)\s+", "", st).strip()
                    st = st if re.match(r"^[A-ZÄÖÜ]", st) and len(st) > 3 else main
                    for n in filter(None, (m.group("a"), m.group("b"))):
                        p = self.geocode.near(st, n, town)
                        if p:
                            points.append(p)
                            found = True
                    if found:
                        kinds.add("Adresse")
                if found:
                    continue
                m = CROSS.search(head)
                if m and main:
                    p = self.crossing(main, m.group("x"))
                    if p:
                        points.append(p)
                        kinds.add("Kreuzung")
                        continue
                m = BETWEEN.search(head)
                if m and main:
                    sec = self.section(main, m.group("x"), m.group("y"))
                    if sec:
                        lines += sec
                        kinds.add("Abschnitt")
                        continue
                for st in mains:
                    ls = self.street_lines(st)
                    if ls:
                        lines += ls
                        kinds.add("ganze Strasse")
        else:
            # Bau- und Allmendgesuche: Adressen aus dem Titel, sonst Abschnitte oder Strassenverlauf
            tail = rec[2].split(":", 1)[-1]
            tail = re.sub(r"\s+(?:vis à vis\s+)?Nr\.\s*(\d)", r" \1", tail)
            tail = re.sub(r"\s+Rheinufer,?\s+Höhe Hausnummern\s+", " ", tail)
            for st, n in ADDR_IN_TITLE.findall(tail):
                st = re.sub(r"^(Basel|Riehen|Bettingen)\s*,?\s*", "", st).strip()
                p = self.geocode.near(st, n, town)
                if p:
                    points.append(p)
                    kinds.add("Adresse")
            if not points:
                for st, a, b in street_specs(rec[3]):
                    if a and b:
                        sec = self.section(st, a, b)
                        if sec:
                            lines += sec
                            kinds.add("Abschnitt")
                            continue
                    if a and not b:
                        p = self.crossing(st, a)
                        if p:
                            points.append(p)
                            kinds.add("Kreuzung")
                            continue
                    ls = self.street_lines(st)
                    if ls:
                        lines += ls
                        kinds.add("ganze Strasse")
        order = ["Adresse", "Kreuzung", "Abschnitt", "ganze Strasse"]
        kind = ", ".join(k for k in order if k in kinds)
        return points, lines, kind


def affected(pois, points, lines):
    allp = list(points) + [q for line in lines for q in line]
    if not allp:
        return []
    pad_lat, pad_lon = 0.0011, 0.0016  # gut 100 m
    lat1 = min(q[0] for q in allp) - pad_lat
    lat2 = max(q[0] for q in allp) + pad_lat
    lon1 = min(q[1] for q in allp) - pad_lon
    lon2 = max(q[1] for q in allp) + pad_lon
    out = []
    for name, cat, lat, lon, addr in pois:
        if not (lat1 <= lat <= lat2 and lon1 <= lon <= lon2):
            continue
        p = (lat, lon)
        d = None
        for q in points:
            x = dist_pt(p, q)
            d = x if d is None or x < d else d
        for line in lines:
            if line:
                x = dist_line(p, line)
                d = x if d is None or x < d else d
        if d is not None and d <= RADIUS:
            out.append([name, cat, int(round(d)), addr])
    out.sort(key=lambda r: (r[2], r[0]))
    return out


def enrich(rows, old_rows):
    """Hängt an jeden Datensatz [Betriebe, Genauigkeit] an. Fällt zurück auf den letzten Lauf."""
    old = {r[7]: r[9:11] for r in old_rows if len(r) >= 11}
    pois = streets = None
    cached = json.loads(OSM_CACHE.read_text(encoding="utf-8")) if OSM_CACHE.exists() else None
    age = (time.time() - cached["ts"]) / 86400 if cached else 999
    if age < OSM_MAX_AGE_DAYS:
        pois, streets = cached["pois"], cached["streets"]
        print(f"OpenStreetMap aus Zwischenspeicher ({age:.1f} Tage alt)")
    else:
        try:
            pois = load_pois()
            streets = load_streets()
            OSM_CACHE.parent.mkdir(exist_ok=True)
            OSM_CACHE.write_text(json.dumps({"ts": time.time(), "pois": pois, "streets": {
                k: [[[round(a, 5), round(b, 5)] for a, b in line] for line in v] for k, v in streets.items()}},
                ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            print(f"OpenStreetMap neu geladen: {len(pois)} Betriebe, {len(streets)} Strassennamen")
        except Exception as e:  # noqa: BLE001
            if cached:
                pois, streets = cached["pois"], cached["streets"]
                print(f"OpenStreetMap nicht erreichbar ({e}); Zwischenspeicher vom letzten Mal verwendet.")
            else:
                print(f"OpenStreetMap nicht erreichbar ({e}); Betriebe aus dem letzten Lauf übernommen.")
                for r in rows:
                    r[9:] = old.get(r[7], [[], ""])
                return
    geocode = Geocoder()
    loc = Locator(geocode, streets)
    for r in rows:
        while len(r) < 9:
            r.append("")
        try:
            pts, lines, kind = loc.locate(r)
            r[9:] = [affected(pois, pts, lines), kind]
        except Exception as e:  # noqa: BLE001
            print(f"  Ort nicht bestimmbar ({r[2]}): {e}", file=sys.stderr)
            r[9:] = old.get(r[7], [[], ""])
    geocode.save()
    n_none = sum(1 for r in rows if not r[10])
    print(f"Betriebe bestimmt; {geocode.calls} neue Adressabfragen, {n_none} Einträge ohne Ort")
