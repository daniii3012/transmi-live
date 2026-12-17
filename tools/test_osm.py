#!/usr/bin/env python3
"""Pruebas de la actualización de OSM por recuadro (tools/import_osm.py), del modo de obras que sigue en
obra (build_data.works_pending) y de las rampas de fuera que siguen por el carril siguiente
(build_data._elevate). python3 tools/test_osm.py"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_data as B  # noqa: E402
import import_osm as osm  # noqa: E402

B.log = lambda *a: None
LON0, LAT0 = -74.10, 4.63


def ll(x, y):
    """Metros (x este, y norte) desde un origen → lon/lat."""
    return [LON0 + x / osm.KX, LAT0 + y / osm.KY]


def way(i, pts, **tags):
    return {'type': 'way', 'id': i, 'tags': tags, 'geometry': [{'lon': p[0], 'lat': p[1]} for p in (ll(*q) for q in pts)]}


def rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


class ImportOsmTests(unittest.TestCase):
    def setUp(self):
        self.busway = {'lanes': [{'id': 1, 'oneway': True, 'lanes': None, 'building': True, 'c': [ll(0, 0), ll(300, 0)]}],
                       'stations': [], 'structures': []}
        self.network = {'stations': [{'id': '9', 'name': 'Nueva', 'kind': 'station', 'lon': ll(150, 6)[0], 'lat': ll(150, 6)[1],
                                      'platforms': [{'lon': ll(140, 6)[0], 'lat': ll(140, 6)[1]}]}]}
        self.bbox = (LAT0 - 0.01, LON0 - 0.01, LAT0 + 0.01, LON0 + 0.01)

    def run_update(self, elements):
        return osm.update(self.busway, {'elements': elements}, self.bbox, self.network, {})

    def test_la_via_que_abre_deja_de_estar_en_obra(self):
        rep = self.run_update([way(1, [(0, 0), (300, 0)], highway='service', name='TransMilenio', oneway='yes')])
        self.assertFalse(self.busway['lanes'][0]['building'])
        self.assertEqual(rep['a operación'], [1])

    def test_deprimido_bajo_una_calle_es_paso_inferior(self):
        rep = self.run_update([
            way(1, [(0, 0), (300, 0)], highway='service', name='TransMilenio', tunnel='yes', layer='-1'),
            way(50, [(150, -40), (150, 40)], highway='primary'),
        ])
        st = self.busway['structures'][0]
        self.assertEqual((st['kind'], st['grade'], st['level']), ('tunnel', 'underpass', -1))
        self.assertIn('estructura nueva (tunnel, underpass, nivel -1)', rep)

    def test_deprimido_sin_calle_encima_es_trinchera(self):
        self.run_update([way(1, [(0, 0), (300, 0)], highway='service', name='TransMilenio', tunnel='yes', layer='-1')])
        st = self.busway['structures'][0]
        self.assertEqual((st['grade'], st['level']), ('cutting', round(-3 / 5.5, 2)))

    def test_puente_corto_sin_calle_debajo_va_a_nivel(self):
        self.busway['lanes'][0]['c'] = [ll(0, 0), ll(20, 0)]
        self.run_update([way(1, [(0, 0), (20, 0)], highway='service', name='TransMilenio', bridge='yes', layer='1')])
        self.assertEqual(self.busway['structures'][0]['kind'], 'at_grade')

    def test_via_nueva_solo_junto_a_la_red(self):
        rep = self.run_update([
            way(1, [(0, 0), (300, 0)], highway='construction', construction='service', name='TransMilenio'),
            way(2, [(0, 8), (300, 8)], highway='service', name='TransMilenio'),
            way(3, [(0, 500), (300, 500)], highway='service', name='TransMilenio'),
            way(4, [(0, -8), (300, -8)], highway='construction', construction='service', name='TransMilenio'),
        ])
        self.assertEqual(rep['calzada nueva'], [2])
        self.assertEqual(rep['lejos de la red (no se añade)'], [3])
        self.assertEqual({l['id'] for l in self.busway['lanes']}, {1, 2})

    def test_la_via_que_osm_ya_no_trae_sale(self):
        rep = self.run_update([])
        self.assertEqual(self.busway['lanes'], [])
        self.assertEqual(rep['calzada que OSM ya no trae'], [1])

    def test_estacion_toma_las_islas_de_osm(self):
        rel = {'type': 'relation', 'id': 7, 'tags': {'public_transport': 'station', 'amenity': 'bus_station', 'name': 'Nueva'},
               'members': [{'type': 'way', 'role': 'outer', 'geometry': [{'lon': p[0], 'lat': p[1]} for p in (ll(*q) for q in r)]}
                           for r in (rect(100, 4, 160, 9), rect(170, 4, 230, 9))]}
        rep = self.run_update([rel])
        st = self.busway['stations'][0]
        self.assertEqual((st['id'], st['kind'], len(st['polys']), st['src']), ('9', 'island', 2, 'osm:relation/7'))
        self.assertTrue(any(k.startswith('estación con huella') for k in rep))

    def test_estacion_lejana_no_se_asocia(self):
        rel = {'type': 'relation', 'id': 7, 'tags': {'public_transport': 'station'},
               'members': [{'type': 'way', 'role': 'outer', 'geometry': [{'lon': p[0], 'lat': p[1]} for p in (ll(*q) for q in rect(600, 4, 660, 9))]}]}
        rep = self.run_update([rel])
        self.assertEqual(self.busway['stations'], [])
        self.assertEqual(rep['estación sin huella en OSM'], ['Nueva'])

    def test_dimensiones_del_rectangulo(self):
        L, W = osm.dims([(0, 0), (80, 0), (80, 5), (0, 5)])
        self.assertAlmostEqual(L, 80, places=6)
        self.assertAlmostEqual(W, 5, places=6)


def lane(i, pts, building=False):
    return {'id': i, 'oneway': True, 'lanes': None, 'building': building, 'c': [ll(*p) for p in pts]}


def work(*ways):
    return [{'id': 'w', 'name': 'Obra', 'areas': [], 'ways': [{'built': True, 'points': [ll(*p) for p in w[0]], **w[1]} for w in ways]}]


class WorksPendingTests(unittest.TestCase):
    def test_tramo_que_opera_sale_y_el_resto_sigue(self):
        bw = {'lanes': [lane(1, [(0, 0), (300, 0)])], 'structures': []}
        out, gone = B.works_pending(work(([(0, 0), (600, 0)], {})), bw)
        rest = out[0]['ways']
        self.assertEqual(len(rest), 1)
        self.assertGreater(rest[0]['points'][0][0], ll(295, 0)[0])
        self.assertAlmostEqual(gone['w'], 300, delta=10)

    def test_carril_de_enfrente_no_cuenta(self):
        bw = {'lanes': [lane(1, [(300, 0), (0, 0)])], 'structures': []}
        out, gone = B.works_pending(work(([(0, 0), (300, 0)], {})), bw)
        self.assertEqual(gone, {})
        self.assertEqual(len(out[0]['ways']), 1)

    def test_carril_aun_en_obra_no_cuenta(self):
        bw = {'lanes': [lane(1, [(0, 0), (300, 0)], building=True)], 'structures': []}
        _, gone = B.works_pending(work(([(0, 0), (300, 0)], {})), bw)
        self.assertEqual(gone, {})

    def test_puente_en_obra_sobre_la_calzada_que_opera_sigue(self):
        bw = {'lanes': [lane(1, [(0, 0), (300, 0)])], 'structures': []}
        _, gone = B.works_pending(work(([(0, 0), (300, 0)], {'level': 1})), bw)
        self.assertEqual(gone, {})

    def test_deprimido_que_abre_sale(self):
        bw = {'lanes': [lane(1, [(0, 0), (300, 0)])], 'structures': [{'id': 1, 'kind': 'tunnel', 'level': -1}]}
        out, gone = B.works_pending(work(([(0, 0), (300, 0)], {'level': -1})), bw)
        self.assertEqual(out, [])
        self.assertIn('w', gone)

    def test_empalme_corto_sigue_en_obra(self):
        bw = {'lanes': [lane(1, [(-100, 0), (20, 0)])], 'structures': []}
        out, gone = B.works_pending(work(([(0, 0), (300, 0)], {})), bw)
        self.assertEqual(gone, {})
        self.assertEqual(len(out[0]['ways'][0]['points']), 2)


class RampTests(unittest.TestCase):
    def test_la_rampa_sigue_por_el_carril_siguiente(self):
        # Deprimido de 60 m (las rampas no caben dentro); a la salida, un empalme de 40 m y luego la troncal
        # en el mismo sentido, con un carril que gira al norte en el empalme.
        bw = {'lanes': [lane(1, [(0, 0), (60, 0)]), lane(2, [(60, 0), (100, 0)]), lane(3, [(100, 0), (500, 0)]),
                        lane(4, [(100, 0), (100, 200)])],
              'structures': [{'id': 1, 'kind': 'tunnel', 'level': -1, 'grade': 'underpass', 'c': [ll(0, 0), ll(60, 0)]}]}
        ramps = [pc for pc in B._elevate(bw, -1) if 'cov' not in pc]
        self.assertEqual(len(ramps), 1)
        r = ramps[0]
        self.assertAlmostEqual(r['z'][0], -5.5, places=2)
        self.assertAlmostEqual(r['z'][-1], 0.0, places=2)
        # Pasa el empalme de 40 m y sigue recta por la troncal (no gira al norte por el carril 4).
        x0 = ll(60, 0)[0] * B.KX
        self.assertGreater(r['pts'][-1][0] - x0, 100)
        self.assertLess(abs(r['pts'][-1][1] - r['pts'][0][1]), 1.0)


if __name__ == '__main__':
    unittest.main()
