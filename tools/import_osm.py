#!/usr/bin/env python3
"""Calzada, puentes, deprimidos y estaciones de TransMilenio desde OpenStreetMap, por recuadro.

    python3 tools/import_osm.py --bbox S,W,N,E --network RUTA/network.json [--raw descarga.json]
                                [--nota "texto"] [--dry-run]

`data/curated/busway.json` sale del simulador (tools/import_busway.py, OSM del 12 sep. 2026), que solo
conserva la calzada cercana a los servicios que él simula: una troncal nueva no entra por ahí (la Av. 68,
abierta el 19 dic. 2026). Esta herramienta actualiza busway.json dentro de un recuadro con las reglas del
simulador:

- Calzada: vías `highway=busway`, o `highway=service|construction` con `name=TransMilenio`. Las que ya
  están se actualizan (trazado y si siguen en obra) y salen las que OSM ya no trae dentro del recuadro. Se
  añaden las nuevas en operación que van junto a la calzada que ya está o a una troncal en obra
  (`troncales_obra.json`): a ≤ 45 m en todo su largo, como en el simulador. Las nuevas que siguen en obra no
  se añaden: las dibuja el modo de obras.
- Puentes y deprimidos (`bridge`, `tunnel`, `layer`) de la calzada en operación, clasificados como en el
  simulador (tools/build_busway_structures.py): un deprimido con una calle encima es `underpass`, a 5,5 m por
  nivel; sin calle encima, `cutting`, a 3 m (salvo un tramo corto entre dos `underpass`). Un puente sobre una
  calle es `overpass`; uno de nivel 1 sin calle debajo, corto (≤ 30 m) o solo sobre agua (≤ 60 m), va a nivel
  (`at_grade`). Los que ya estaban conservan su clasificación (el simulador vio también el contexto urbano);
  solo se actualiza el trazado.
- Estaciones: las del GTFS (`network.json`, también las cerradas) del recuadro que aún no tienen huella
  toman la de la estación de OSM más cercana (`public_transport=station` o `amenity=bus_station`, a ≤ 150 m
  de sus vagones): andenes cerrados si los hay; si no, las «islas» largas y angostas de la estación; si no,
  su edificio, como en import_busway.py.

La descarga (Overpass) se guarda en `.cache/osm/` (fuera del repositorio). Geometría de OSM, ODbL 1.0.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KX = 111_320 * math.cos(math.radians(4.63))
KY = 110_574
NEAR_M = 45.0          # una vía nueva va junto a la calzada o a una troncal en obra (regla del simulador)
STATION_M = 150.0      # estación de OSM a esta distancia, como mucho, de los vagones del GTFS
NIVEL_M, TRINCHERA_M, ENLACE_MAX_M = 5.5, 3.0, 40.0
AGUA_MAX_M, CORTO_MAX_M = 60.0, 30.0
ROADS = ('motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street|'
         'motorway_link|trunk_link|primary_link|secondary_link|tertiary_link')
OVERPASS = 'https://overpass-api.de/api/interpreter'


def query(bbox) -> str:
    s, w, n, e = bbox
    return f"""[out:json][timeout:180][bbox:{s},{w},{n},{e}];
(
  way["highway"="busway"];
  way["highway"~"^(service|construction)$"]["name"~"TransMilenio",i];
  nwr["public_transport"~"^(station|platform)$"];
  nwr["amenity"="bus_station"];
  way["highway"~"^({ROADS})$"];
  way["footway"="crossing"];
  way["waterway"~"^(river|stream|canal|drain|ditch)$"];
);
out geom;"""


def download(bbox) -> dict:
    body = urllib.parse.urlencode({'data': query(bbox)}).encode()
    # El servidor público se satura a menudo (502): reintentos con espera creciente.
    for attempt in range(6):
        try:
            req = urllib.request.Request(OVERPASS, data=body, headers={'user-agent': 'transmi-live-import'})
            d = json.loads(urllib.request.urlopen(req, timeout=240).read())
            if 'elements' in d:
                return d
        except Exception as e:  # servidor saturado o respuesta en HTML
            print(f'  Overpass: {type(e).__name__}, reintento {attempt + 1}', file=sys.stderr)
        time.sleep(min(120, 10 * 2 ** attempt))
    sys.exit('Overpass no respondió: probar más tarde o pasar --raw')


# ── Geometría local (metros) ────────────────────────────────────────────────────────────────────────
def m(p):
    return (p[0] * KX, p[1] * KY)


def length(pts) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


def dist_seg(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    f = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy or 1e-12)))
    return math.hypot(p[0] - a[0] - f * dx, p[1] - a[1] - f * dy)


def cross(a, b, c, d) -> bool:
    """¿Se cortan los segmentos ab y cd (en su interior)?"""
    def o(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    d1, d2, d3, d4 = o(c, d, a), o(c, d, b), o(a, b, c), o(a, b, d)
    return d1 * d2 < 0 and d3 * d4 < 0


def crosses(p, q) -> bool:
    """¿Se cruzan dos líneas (en metros)? Primero por sus cajas."""
    if (max(x for x, _ in p) < min(x for x, _ in q) or max(x for x, _ in q) < min(x for x, _ in p)
            or max(y for _, y in p) < min(y for _, y in q) or max(y for _, y in q) < min(y for _, y in p)):
        return False
    return any(cross(a, b, c, d) for a, b in zip(p, p[1:]) for c, d in zip(q, q[1:]))


def samples(pts, step=10.0):
    out = [pts[0]]
    for a, b in zip(pts, pts[1:]):
        n = max(1, int(math.hypot(b[0] - a[0], b[1] - a[1]) // step))
        out += [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(1, n + 1)]
    return out


class SegIndex:
    """Segmentos en una rejilla de 50 m para medir distancias a líneas."""
    G = 50.0

    def __init__(self, lines):
        self.segs, self.grid = [], defaultdict(list)
        for pts in lines:
            for a, b in zip(pts, pts[1:]):
                i = len(self.segs)
                self.segs.append((a, b))
                for gx in range(int(min(a[0], b[0]) // self.G) - 1, int(max(a[0], b[0]) // self.G) + 2):
                    for gy in range(int(min(a[1], b[1]) // self.G) - 1, int(max(a[1], b[1]) // self.G) + 2):
                        self.grid[(gx, gy)].append(i)

    def dist(self, p) -> float:
        ids = self.grid.get((int(p[0] // self.G), int(p[1] // self.G)), ())
        return min((dist_seg(p, *self.segs[i]) for i in ids), default=math.inf)


def area(ring) -> float:
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, ring[1:] + ring[:1]))) / 2


def dims(ring) -> tuple[float, float]:
    """Largo y ancho del rectángulo de menor área que contiene el anillo (sobre su envolvente)."""
    pts = sorted(set(ring))
    if len(pts) < 3:
        return (0.0, 0.0)

    def half(seq):
        h = []
        for p in seq:
            while len(h) >= 2 and (h[-1][0] - h[-2][0]) * (p[1] - h[-2][1]) - (h[-1][1] - h[-2][1]) * (p[0] - h[-2][0]) <= 0:
                h.pop()
            h.append(p)
        return h
    hull = half(pts)[:-1] + half(pts[::-1])[:-1]
    best = None
    for a, b in zip(hull, hull[1:] + hull[:1]):
        L = math.hypot(b[0] - a[0], b[1] - a[1])
        if L == 0:
            continue
        ux, uy = (b[0] - a[0]) / L, (b[1] - a[1]) / L
        us = [p[0] * ux + p[1] * uy for p in hull]
        vs = [-p[0] * uy + p[1] * ux for p in hull]
        w, h = max(us) - min(us), max(vs) - min(vs)
        if best is None or w * h < best[0]:
            best = (w * h, max(w, h), min(w, h))
    return (best[1], best[2]) if best else (0.0, 0.0)


def rnd(p):
    return [round(p[0], 7), round(p[1], 7)]


# ── OSM → calzada, estructuras y estaciones ──────────────────────────────────────────────────────────
def geom(e) -> list:
    return [(g['lon'], g['lat']) for g in e.get('geometry') or [] if g]


def is_tm(t: dict) -> bool:
    hw = t.get('highway')
    return hw == 'busway' or (hw in ('service', 'construction') and 'transmilenio' in (t.get('name') or '').lower())


def is_building(t: dict) -> bool:
    return t.get('highway') == 'construction'


def layer_of(t: dict) -> int:
    try:
        return int(float(t.get('layer', '')))
    except ValueError:
        return 0


def lane_entry(e) -> dict:
    t = e['tags']
    return {'id': e['id'], 'oneway': t.get('oneway') == 'yes',
            'lanes': int(t['lanes']) if str(t.get('lanes') or '').isdigit() else None,
            'building': is_building(t), 'c': [rnd(p) for p in geom(e)]}


def structure_of(e) -> dict | None:
    """Puente o deprimido de una vía de la calzada en operación (sin clasificar), o None."""
    t = e['tags']
    if is_building(t):
        return None
    lv = layer_of(t)
    if t.get('tunnel') not in (None, 'no') or lv < 0:
        return {'id': e['id'], 'kind': 'tunnel', 'layer': lv or -1, 'c': [rnd(p) for p in geom(e)]}
    if t.get('bridge') not in (None, 'no') or lv > 0:
        return {'id': e['id'], 'kind': 'bridge', 'layer': lv or 1, 'c': [rnd(p) for p in geom(e)]}
    return None


def classify(structs: list, roads: list, water: list, all_structs: list) -> None:
    """Nivel y `grade` de las estructuras nuevas, con las reglas del simulador. `roads`: calles a nivel o
    encima (líneas en metros, cada una con su `layer`); `water`: cursos de agua; `all_structs`: todas las
    estructuras (también las que ya estaban) para los empalmes."""
    def ends(s):
        c = [m(p) for p in s['c']]
        return c[0], c[-1]
    overpasses = [ends(s) for s in all_structs if s.get('grade') == 'overpass']
    for s in structs:
        pts = [m(p) for p in s['c']]
        L = length(pts)
        if s['kind'] == 'tunnel':
            under = any(r['layer'] >= 0 and not r['tunnel'] and crosses(pts, r['pts']) for r in roads)
            s['grade'] = 'underpass' if under else 'cutting'
            s['level'] = s['layer'] if under else round(s['layer'] * TRINCHERA_M / NIVEL_M, 2)
        else:
            over_road = any(r['layer'] <= 0 and not r['bridge'] and crosses(pts, r['pts']) for r in roads)
            wet = any(crosses(pts, w) for w in water)
            touches = any(min(math.hypot(p[0] - q[0], p[1] - q[1]) for q in o) < 2 for o in overpasses for p in (pts[0], pts[-1]))
            if not over_road and not touches and s['layer'] == 1 and (L <= CORTO_MAX_M or (wet and L <= AGUA_MAX_M)):
                s['kind'], s['grade'], s['level'] = 'at_grade', 'at_grade', 0
            else:
                s['grade'], s['level'] = 'overpass', s['layer']
    # Un tramo corto a cielo abierto entre dos pasos inferiores es parte del túnel.
    under = [s for s in all_structs + structs if s.get('grade') == 'underpass']
    for s in structs:
        if s.get('grade') != 'cutting' or length([m(p) for p in s['c']]) > ENLACE_MAX_M:
            continue
        a, b = ends(s)
        joined = [any(min(math.hypot(p[0] - q[0], p[1] - q[1]) for q in ends(t)) < 2 for t in under if t is not s) for p in (a, b)]
        if all(joined):
            s['grade'], s['level'] = 'underpass', s['layer']
    for s in structs:
        s.pop('layer', None)


def station_rings(elements) -> list:
    """Estaciones de OSM: (id, nombre, [anillos lon/lat]) de las relaciones y vías de estación."""
    out = []
    for e in elements:
        t = e.get('tags') or {}
        if not (t.get('public_transport') == 'station' or t.get('amenity') == 'bus_station'):
            continue
        rings = []
        if e['type'] == 'way':
            rings = [geom(e)]
        elif e['type'] == 'relation':
            rings = [[(g['lon'], g['lat']) for g in mb.get('geometry') or [] if g]
                     for mb in e.get('members') or [] if mb.get('type') == 'way' and mb.get('role') in ('outer', '')]
        rings = [r for r in rings if len(r) >= 4 and r[0] == r[-1]]
        if rings:
            out.append((f"{e['type']}/{e['id']}", t.get('name') or '', rings))
    return out


def platform_rings(elements) -> list:
    """Andenes cerrados de OSM (no los paraderos del SITP)."""
    out = []
    for e in elements:
        t = e.get('tags') or {}
        if e['type'] != 'way' or t.get('public_transport') != 'platform' or t.get('highway') == 'bus_stop':
            continue
        r = geom(e)
        if len(r) >= 4 and r[0] == r[-1] and area([m(p) for p in r[:-1]]) >= 60:
            out.append(r)
    return out


def footprint(rings_ll, platforms_ll) -> tuple[str, list] | None:
    """Huella de una estación de OSM, como en import_busway.py: andenes cerrados a ≤ 60 m; si no, las
    islas (≥ 20 m de largo, 1,5–12 m de ancho, tres veces más largas que anchas); si no, el edificio más
    grande con proporción de estación (≥ 250 m², 3–20 m de ancho)."""
    rings_m = [[m(p) for p in r[:-1]] for r in rings_ll]
    near = [p for p in platforms_ll
            if min(math.hypot(a[0] - b[0], a[1] - b[1]) for a in (m(q) for q in p) for r in rings_m for b in r) <= 60]
    if near:
        return 'platform', near
    islands = []
    for r_ll, r in zip(rings_ll, rings_m):
        L, W = dims(r)
        if L >= 20 and 1.5 <= W <= 12 and L >= 3 * W:
            islands.append(r_ll)
    if islands:
        return 'island', islands
    best = None
    for r_ll, r in zip(rings_ll, rings_m):
        a, (L, W) = area(r), dims(r)
        if a >= 250 and 3 <= W <= 20 and (best is None or a > best[0]):
            best = (a, r_ll)
    return ('building', [best[1]]) if best else None


def match_stations(gtfs: list, osm: list) -> dict:
    """Estación de OSM de cada estación del GTFS: la más cercana a sus vagones, a ≤ 150 m; cada una a una
    sola estación del GTFS (por pares, de la más cercana a la más lejana)."""
    pairs = []
    for s in gtfs:
        ref = [m((p['lon'], p['lat'])) for p in s.get('platforms') or []] or [m((s['lon'], s['lat']))]
        cx, cy = sum(p[0] for p in ref) / len(ref), sum(p[1] for p in ref) / len(ref)
        for oid, name, rings in osm:
            pts = [m(p) for r in rings for p in r[:-1]]
            ox, oy = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
            d = math.hypot(ox - cx, oy - cy)
            if d <= STATION_M:
                pairs.append((d, s['id'], oid))
    out, used = {}, set()
    for d, sid, oid in sorted(pairs):
        if sid not in out and oid not in used:
            out[sid] = oid
            used.add(oid)
    return out


def update(busway: dict, raw: dict, bbox, network: dict, obras: dict, nota: str = '') -> dict:
    """Aplica la descarga de OSM a busway.json (en sitio) y devuelve el resumen de lo que cambió."""
    s_, w_, n_, e_ = bbox
    inside = lambda p: s_ <= p[1] <= n_ and w_ <= p[0] <= e_
    E = raw['elements']
    ways = [e for e in E if e['type'] == 'way' and len(geom(e)) >= 2]
    tm = {e['id']: e for e in ways if is_tm(e.get('tags') or {})}
    rep = defaultdict(list)

    # Calzada.
    lanes = busway['lanes']
    by_id = {l['id']: l for l in lanes}
    for l in list(lanes):
        if l['id'] in tm:
            new = lane_entry(tm[l['id']])
            if new['building'] != l['building']:
                rep['a operación' if not new['building'] else 'a obra'].append(l['id'])
            l.update({k: v for k, v in new.items() if k != 'lanes' or v is not None})
        elif all(inside(p) for p in l['c']):
            lanes.remove(l)
            rep['calzada que OSM ya no trae'].append(l['id'])
    guide = SegIndex([[m(p) for p in l['c']] for l in lanes]
                     + [[m(p) for p in w['points']] for wk in obras.get('works', []) for w in wk['ways']])
    for i, e in tm.items():
        if i in by_id or is_building(e['tags']):
            continue
        pts = [m(p) for p in geom(e)]
        if all(guide.dist(p) <= NEAR_M for p in samples(pts)):
            lanes.append(lane_entry(e))
            rep['calzada nueva'].append(i)
        else:
            rep['lejos de la red (no se añade)'].append(i)

    # Puentes y deprimidos.
    structs = busway['structures']
    st_by_id = {s['id']: s for s in structs}
    fresh = []
    for i, e in tm.items():
        st = structure_of(e)
        if i in st_by_id:
            if st:
                st_by_id[i]['c'] = st['c']
            continue
        if st:
            fresh.append(st)
    roads = []
    for e in ways:
        t = e.get('tags') or {}
        if is_tm(t) or not (t.get('highway') and (t.get('highway') != 'footway' or t.get('footway') == 'crossing')):
            continue
        roads.append({'pts': [m(p) for p in geom(e)], 'layer': layer_of(t),
                      'tunnel': t.get('tunnel') not in (None, 'no'), 'bridge': t.get('bridge') not in (None, 'no')})
    water = [[m(p) for p in geom(e)] for e in ways if (e.get('tags') or {}).get('waterway')]
    classify(fresh, roads, water, structs)
    for st in fresh:
        structs.append(st)
        rep[f"estructura nueva ({st['kind']}, {st['grade']}, nivel {st['level']})"].append(st['id'])

    # Estaciones sin huella.
    have = {s['id'] for s in busway['stations']}
    gtfs = [s for s in network['stations'] if s['kind'] != 'cable' and s['id'] not in have and inside((s['lon'], s['lat']))]
    osm = station_rings(E)
    plats = platform_rings(E)
    pick = match_stations(gtfs, osm)
    osm_by = {oid: (name, rings) for oid, name, rings in osm}
    for s in gtfs:
        oid = pick.get(s['id'])
        fp = footprint(osm_by[oid][1], plats) if oid else None
        if not fp:
            rep['estación sin huella en OSM'].append(s['name'])
            continue
        kind, polys = fp
        busway['stations'].append({'id': s['id'], 'kind': kind, 'polys': [[rnd(p) for p in r] for r in polys], 'roofs': [], 'src': f'osm:{oid}'})
        rep[f'estación con huella ({kind})'].append(f"{s['name']} ← {osm_by[oid][0]} ({len(polys)})")

    busway.setdefault('updates', []).append({
        'bbox': list(bbox), 'osm_base': (raw.get('osm3s') or {}).get('timestamp_osm_base'),
        'tool': 'tools/import_osm.py', **({'note': nota} if nota else {}),
    })
    return dict(rep)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--bbox', required=True, help='sur,oeste,norte,este')
    ap.add_argument('--network', required=True, help='network.json (ruta o dirección) con las estaciones del GTFS')
    ap.add_argument('--raw', help='descarga de Overpass ya hecha (si no, se descarga)')
    ap.add_argument('--nota', default='')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()
    bbox = tuple(float(x) for x in a.bbox.split(','))
    if a.raw:
        raw = json.loads(Path(a.raw).read_text())
    else:
        raw = download(bbox)
        cache = ROOT / '.cache' / 'osm'
        cache.mkdir(parents=True, exist_ok=True)
        stamp = ((raw.get('osm3s') or {}).get('timestamp_osm_base') or datetime.now(timezone.utc).isoformat()).replace(':', '')
        (cache / f'{stamp}.json').write_text(json.dumps(raw))
    if a.network.startswith('http'):
        req = urllib.request.Request(a.network, headers={'user-agent': 'transmi-live-import'})
        network = json.loads(urllib.request.urlopen(req, timeout=60).read())
    else:
        network = json.loads(Path(a.network).read_text())
    p = ROOT / 'data' / 'curated' / 'busway.json'
    busway = json.loads(p.read_text())
    obras_p = ROOT / 'data' / 'curated' / 'troncales_obra.json'
    obras = json.loads(obras_p.read_text()) if obras_p.exists() else {}
    rep = update(busway, raw, bbox, network, obras, a.nota)
    print(f"OSM al {(raw.get('osm3s') or {}).get('timestamp_osm_base')}:")
    for k, v in rep.items():
        print(f'  {k}: {len(v)} · {", ".join(map(str, v))}')
    if a.dry_run:
        return
    p.write_text(json.dumps(busway, ensure_ascii=False, separators=(',', ':')))
    print(f'{p.name}: {p.stat().st_size // 1024} kB · {len(busway["lanes"])} vías · {len(busway["stations"])} estaciones con huella · {len(busway["structures"])} estructuras')


if __name__ == '__main__':
    main()
