"""用离线 PBF 贯通索引、命令行、网页共用的几何和 KML 导出。"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

import osmium

ROOT = Path(__file__).resolve().parents[1]
HAS_JS = importlib.util.find_spec('quickjs') is not None


class RailCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        pbf = cls.root / 'example.osm.pbf'
        with osmium.SimpleWriter(str(pbf)) as writer:
            for nid, lon, name in [(1, 120, '起点'), (2, 120.01, '途经'), (3, 120.02, '终点'),
                                   (4, 120.03, '同名'), (5, 120.04, '同名'), (6, 120.005, '中间'),
                                   (7, 120.05, '孤站')]:
                tags = {'railway': 'station', 'name': name}
                if nid == 1:
                    tags.update({'name:en': 'Zürich West', 'name:ja': 'ニシ', 'alt_name': '甲站;乙站',
                                 'old_name': '旧站', 'name:zh-Hant': '西車站'})
                if nid in (4, 5):
                    tags['name:en'] = 'Shared'
                writer.add_node(osmium.osm.mutable.Node(id=nid, location=(lon, 30), tags=tags))
            for wid, nodes in [(10, [1, 2]), (20, [2, 3]), (30, [4, 5]), (40, [5, 7])]:
                tags = {'railway': 'rail', 'name': '甲线', 'colour': '#003685', 'name:en': 'Railway A'}
                if wid == 20:
                    tags['oneway'] = 'yes'
                writer.add_way(osmium.osm.mutable.Way(id=wid, nodes=nodes, tags=tags))
            writer.add_relation(osmium.osm.mutable.Relation(id=100, members=[('w', 10, ''), ('w', 20, '')],
                tags={'type': 'route', 'route': 'train', 'name': '测试线', 'ref': '007', 'name:en': 'Test–Rail', 'alt_name': '别称'}))
        cls.invoke('index', str(pbf))

    @classmethod
    def invoke(cls, *args, spec=None, ok=True):
        result = subprocess.run([sys.executable, str(ROOT / 'app/rail_cli.py'), *args],
            cwd=cls.root, env=dict(os.environ, RAIL_DATA_DIR=str(cls.root / 'data')),
            input=json.dumps(spec) if spec else None, capture_output=True, text=True, timeout=30)
        if result.returncode != (0 if ok else 1):
            raise AssertionError((result.stdout, result.stderr))
        data = json.loads(result.stdout)
        if data['ok'] != ok:
            raise AssertionError(data)
        return data

    def test_standalone_db(self):
        database = self.invoke('info')['database']
        copy = self.root / 'standalone.db'
        shutil.copyfile(database, copy)
        self.assertEqual(self.invoke('validate', '--db', str(copy))['counts']['ways'], 4)
        self.assertEqual(self.invoke('station', '起点', '--db', str(copy))['total'], 1)
        self.assertEqual(self.invoke('info', '--db', 'missing.db', ok=False)['code'], 'missing_index')
        self.assertEqual(self.invoke('info', '--db', str(copy), '--region', 'china', ok=False)['code'],
                         'region_mismatch')

    def test_search(self):
        self.assertEqual(self.invoke('info')['index_format'], 2)
        self.assertEqual(self.invoke('station', '同名', '--limit', '1')['total'], 2)
        self.assertEqual(self.invoke('line', '测试')['results'][0]['id'], 100)

    def test_localized_names(self):
        self.assertEqual(self.invoke('info')['name_index'], 1)
        for query in ['zurich  west', 'ＺＵＲＩＣＨ WEST', 'にし', '乙站', '旧站']:
            hit = self.invoke('station', query, '--lang', 'zh-Hant-HK')['results'][0]
            self.assertEqual((hit['id'], hit['display_name']), ('n1', '西車站'))
        self.assertEqual(self.invoke('station', '西车站')['total'], 0)
        self.assertEqual(self.invoke('station', 'n1', '--lang', 'en')['results'][0]['display_name'], 'Zürich West')
        self.assertEqual(self.invoke('line', 'test-rail')['results'][0]['matched_tag'], 'name:en')
        self.assertEqual(self.invoke('line', '别称', '--lang', 'en')['results'][0]['display_name'], 'Test–Rail')
        self.assertEqual(self.invoke('route', '--from', 'Shared', '--to', '终点', ok=False)['code'],
                         'ambiguous_station')
        data = self.invoke('route', '--from', 'Zurich West', '--via', '途经', '--to', '终点',
                           '--line', 'Test-Rail', '--prefer-line', 'Railway A', '--lang', 'en')
        self.assertEqual(data['legs'][0]['lines'][0]['display_name'], 'Railway A')
        self.assertEqual(data['legs'][0]['stations'][0]['match_type'], 'normalized')
        self.assertEqual(self.invoke('nearby', '--point', 'にし', '--lang', 'en')['results'][0]['display_name'],
                         'Railway A')
        self.invoke('route', '--from', '起点', '--to', '终点', '--avoid-line', '别称', ok=False)

    def test_via_and_projection(self):
        for option in [('--relation-id', '100'), ('--line', '甲线'), ('--line', '测试线')]:
            data = self.invoke('route', '--from', '中间', '--via', '途经', '--to', '终点',
                               '--details', *option)
            self.assertAlmostEqual(data['legs'][0]['path'][0]['span'][0], .5)
            self.assertEqual([item['way_id'] for item in data['legs'][0]['path']], [10, 20])
            self.assertTrue(1400 < data['distance_m'] < 1500)
            self.assertIsNone(data['output'])

    def test_line_selectors_and_legacy_relation(self):
        route = ('route', '--from', '起点', '--to', '终点', '--details')
        expected = self.invoke(*route, '--relation-id', '100')
        for token in ('测试线', '007', 'r100', 'ref:007', 'name:测试线'):
            self.assertEqual(self.invoke(*route, '--line', token), expected)
            self.assertEqual(self.invoke(*route, '--prefer-line', token), expected)
            self.assertEqual(self.invoke(*route, '--avoid-line', token, ok=False)['code'], 'no_track')
        # 纯数字不是关系 ID，前导零属于 ref。
        for value in ('100', '7', 'r999', 'w999'):
            self.assertEqual(self.invoke(*route, '--line', value, ok=False)['code'], 'line_not_found')
        for value in ('w0', 'r9223372036854775808'):
            self.assertEqual(self.invoke(*route, '--prefer-line', value, ok=False)['code'], 'invalid_line_id')

    def test_exact_way_and_mixed_lists(self):
        route = ('route', '--from', '起点', '--to', '途经', '--details')
        data = self.invoke(*route, '--line', 'w10', '--prefer-line', 'r100', '--prefer-line', 'w10',
                           '--avoid-line', 'w20', '--avoid-line', 'w30')
        self.assertEqual([x['way_id'] for x in data['legs'][0]['path']], [10])
        leg = {'from': '起点', 'to': '途经', 'line': 'w10', 'prefer_line': ['007', 'w10'],
               'avoid_line': ['w20', 'w30']}
        self.assertEqual(self.invoke('build', '-', '--details', spec={'legs': [leg]}), data)
        self.assertEqual(self.invoke(*route, '--avoid-line', 'w10', ok=False)['code'], 'no_track')
        self.assertEqual(self.invoke('route', '--from', '起点', '--to', '终点', '--line', 'w10',
                                     ok=False)['code'], 'no_track')
        self.invoke('build', '-', spec={'legs': [dict(leg, relation_id=100)]}, ok=False)

    def test_ordered_via_matches_json_and_excludes_offset_cost(self):
        route = self.invoke('route', '--from', '起点', '--via', '中间', '--via', '途经',
                            '--to', '终点', '--details')
        spec = {'legs': [{'from': '起点', 'via': ['中间', '途经'], 'to': '终点'}]}
        self.assertEqual(route['legs'], self.invoke('build', '-', '--details', spec=spec)['legs'])
        self.assertEqual([s['name'] for s in route['legs'][0]['stations']], ['起点', '中间', '途经', '终点'])
        self.assertEqual([s['way_id'] for s in route['legs'][0]['path']], [10, 10, 20])
        self.assertAlmostEqual(route['distance_m'], self.invoke('route', '--from', '起点',
                                                               '--to', '终点')['distance_m'], delta=.1)

    def test_coordinate_route_matches_mixed_json(self):
        route = self.invoke('route', '--from', '30.0001,120.002', '--via', '途经',
                            '--via', '30, 120.014', '--to', '30,120.019', '--details',
                            '--relation-id', '100', '--mode', 'rail')
        spec = {'legs': [{'from': [30.0001, 120.002], 'via': ['n2', [30, 120.014]],
                          'to': [30, 120.019], 'mode': 'rail', 'relation_id': 100}]}
        self.assertEqual(route, self.invoke('build', '-', '--details', spec=spec))
        leg = route['legs'][0]
        first, station, via, end = leg['stations']
        self.assertEqual(first['kind'], 'coordinate')
        self.assertIsNone(first['id'])
        self.assertEqual(first['point'], [30.0001, 120.002])
        self.assertAlmostEqual(first['offset_m'], 11.1)
        self.assertAlmostEqual(first['snapped_point'][0], 30)
        self.assertEqual(station['id'], 'n2')
        self.assertEqual(via['offset_m'], 0)
        self.assertEqual(end['way_id'], 20)
        self.assertEqual([x['way_id'] for x in leg['path']], [10, 20, 20])
        self.assertAlmostEqual(leg['path'][0]['span'][0], .2)
        self.assertAlmostEqual(leg['path'][1]['span'][1], .4)
        self.assertEqual(leg['path'][1]['span'][1], leg['path'][2]['span'][0])
        self.assertAlmostEqual(leg['path'][2]['span'][1], .9)

    def test_coordinate_validation_and_radius(self):
        for point in ([True, 120], [30], [30, 120, 5], ['30', 120], [30, None],
                      [91, 0], [0, -181], 'NaN,120', '30,inf', '30,', '30,120,1'):
            result = self.invoke('build', '-', spec={'legs': [{'from': '起点', 'via': [point],
                                                               'to': '终点'}]}, ok=False)
            self.assertEqual(result['code'], 'invalid_coordinate', point)
        for point in ('30.001,120.005', '-33.8,151.2', '-90,-180'):
            result = self.invoke('route', '--from', point, '--to', '终点', ok=False)
            self.assertEqual(result['code'], 'no_track')
            self.assertEqual(result['radius_m'], 100)
        self.assertEqual(self.invoke('route', '--from', '30.00089,120.005', '--to', '终点')
                         ['legs'][0]['stations'][0]['offset_m'], 99.0)
        self.assertEqual(self.invoke('route', '--from', '30,120.018', '--to', '30,120.013',
                                     ok=False)['code'], 'no_path')
        self.assertEqual(self.invoke('route', '--from', '起点', '--via', '30,120',
                                     '--to', '终点', ok=False)['code'], 'same_point')

    def test_nearby_and_diagnostics(self):
        nearby = self.invoke('nearby', '--point', '30,120.01', '--radius', '100', '--limit', '1')
        self.assertEqual(nearby['total'], 2)
        self.assertEqual(len(nearby['results']), 1)
        self.assertEqual(nearby['results'][0]['way_id'], 10)
        self.assertEqual(self.invoke('nearby', '--point', '起点', '--mode', 'subway')['total'], 0)
        self.invoke('nearby', '--point', '起点', '--radius', '0', ok=False)
        data = self.invoke('route', '--from', '起点', '--to', '终点', '--prefer-line', '甲线',
                           '--prefer-highspeed', '--summary', '--diagnostics')
        leg = data['legs'][0]
        self.assertNotIn('stations', leg)
        self.assertNotIn('path', leg)
        self.assertEqual(leg['lines'][0]['percentage'], 100)
        self.assertEqual(leg['distance_m'], self.invoke('route', '--from', '起点', '--to', '终点')['distance_m'])
        self.assertGreater(leg['diagnostics']['expanded_states'], 0)
        self.assertIn('process_peak_mib', data['diagnostics'])
        self.invoke('route', '--from', '起点', '--to', '终点', '--avoid-line', '甲线', ok=False)

    def test_partial_backtrack(self):
        d = self.invoke('route', '--from', '起点', '--via', '途经', '--to', '中间', '--details')
        leg = d['legs'][0]
        checks = leg['checks']
        self.assertIn('backtrack', checks['alerts'])
        self.assertEqual(checks['repeated_m'], checks['backtrack_m'])
        self.assertAlmostEqual(checks['backtrack_m'], d['distance_m'] / 3, delta=.1)
        self.assertEqual(len(leg['line_sequence']), 1)
        offset = self.invoke('route', '--from', '30.0008,120.002', '--to', '终点')
        self.assertEqual(offset['legs'][0]['checks']['large_offsets'][0]['index'], 1)

    def test_batch_rows_are_isolated(self):
        rows = ['{"from":"起点","to":"途经"}', 'bad-json', '',
                '{"from":"起点","to":"终点","output":"x.kml"}',
                '{"legs":[{"from":"起点","to":"终点"}]}']
        run = subprocess.run([sys.executable, str(ROOT / 'app/rail_cli.py'), 'batch', '--summary'],
                             input='\n'.join(rows), capture_output=True, text=True, cwd=self.root,
                             env=dict(os.environ, RAIL_DATA_DIR=str(self.root / 'data')), timeout=30)
        self.assertEqual(run.returncode, 1)
        replies = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual([x['row'] for x in replies], [1, 2, 4, 5])
        self.assertEqual([x['ok'] for x in replies], [True, False, False, True])
        self.assertFalse((self.root / 'x.kml').exists())

    def test_geojson_and_gpx_separate_transfers(self):
        spec = {'title': '甲 & 乙', 'legs': [{'from': '起点', 'to': '终点'}, {'from': 'n5', 'to': 'n4'}]}
        for suffix in ['geojson', 'gpx']:
            file = self.root / ('multi.' + suffix)
            self.invoke('build', '-', '-o', str(file), spec=spec)
            self.invoke('build', '-', '-o', str(file), spec=spec, ok=False)
        geo = json.loads((self.root / 'multi.geojson').read_text())
        self.assertEqual([f['geometry']['coordinates'] for f in geo['features']],
                         [[[120,30], [120.01,30], [120.02,30]], [[120.04,30], [120.03,30]]])
        xml = ElementTree.parse(self.root / 'multi.gpx')
        self.assertEqual(xml.findtext('.//{*}name'), spec['title'])
        self.assertEqual(len(xml.findall('.//{*}trkseg')), 2)
        self.assertEqual(float(xml.find('.//{*}trkpt').get('lat')), 30)

    def test_errors_do_not_publish(self):
        for a, b, error in [('同名', '孤站', 'ambiguous_station'), ('n4', '终点', 'no_path'),
                            ('终点', '起点', 'no_path'), ('起点', '不存在', 'station_not_found')]:
            result = self.invoke('route', '--from', a, '--to', b, '-o', 'bad.kml', ok=False)
            self.assertEqual(result['code'], error)
            self.assertFalse((self.root / 'bad.kml').exists())
        self.assertEqual(self.invoke('route', '--from', '起点', '--to', '终点', '--mode', 'subway',
                                    ok=False)['code'], 'no_track')
        self.assertFalse(self.invoke('build', '-', spec={'legs': [{'from': '起点', 'to': '终点',
                                                                  'typo': True}]}, ok=False)['ok'])

    @unittest.skipUnless(HAS_JS, '完整 CLI 测试需 pip install .')
    def test_transfer_and_no_overwrite(self):
        spec = {'title': '甲 & 乙', 'legs': [{'from': '起点', 'to': '终点'}, {'from': 'n5', 'to': 'n4'}]}
        self.invoke('build', '-', '-o', 'multi.kml', spec=spec)
        file = self.root / 'multi.kml'
        xml = ElementTree.parse(file)
        self.assertEqual(xml.findtext('.//{*}name'), spec['title'])
        self.assertEqual([node.text for node in xml.findall('.//{*}coordinates')],
                         ['120,30,0 120.01,30,0 120.02,30,0', '120.04,30,0 120.03,30,0'])
        original = file.read_bytes()
        self.invoke('build', '-', '-o', 'multi.kml', spec=spec, ok=False)
        self.assertEqual(file.read_bytes(), original)

    @unittest.skipUnless(HAS_JS, '完整 CLI 测试需 pip install .')
    def test_png_and_export_share_tracks(self):
        from PIL import Image
        sys.path.insert(0, str(ROOT / 'app'))
        from map_preview import parse_kml
        import rail_cli
        spec = {'legs': [{'from': '起点', 'to': '终点'}, {'from': 'n5', 'to': 'n4'}]}
        source = self.root / 'preview.json'
        source.write_text(json.dumps(spec))
        kml = self.root / 'two.kml'
        png = self.root / 'two.png'
        parser = rail_cli.parser()
        args = parser.parse_args(['build', str(source), '--data-dir', str(self.root / 'data'),
                                  '-o', str(kml), '--preview', str(png), '--size', '960x720'])
        with patch.dict(os.environ, RAIL_OFFLINE='0'), patch('map_preview.tile', return_value=Image.new('RGB', (256, 256))):
            data = rail_cli.run(args)
            self.assertEqual(data['preview']['segments'], 2)
            self.assertEqual(len(parse_kml(kml.read_text(encoding='utf-8'))), 2)
            with Image.open(png) as im:
                self.assertEqual(im.size, (960, 720))
            args = parser.parse_args(['route', '--from', '起点', '--to', '终点',
                                      '--data-dir', str(self.root / 'data'), '--preview', str(self.root / 'single.png')])
            self.assertIsNone(rail_cli.run(args)['output'])

    @unittest.skipUnless(HAS_JS and shutil.which('node'), '需要 CLI 依赖和 Node 对比网页输出')
    def test_web_export_parity(self):
        self.invoke('route', '--from', '起点', '--to', '终点', '-o', 'compare.kml')
        script = (ROOT / 'app/static/journey_export.js').read_text() + """
        const legs = [{name:'起点 → 终点'}];
        const total_path_coords = [[120,120.01], [120.01,120.02]].map(pair => ({
          leg:0, coords:pair.map(lon => [30,lon]), meta:{tags:{colour:'#003685'}}
        }));
        process.stdout.write(journeyKml({legs,total_path_coords}, 'all', legs.map(journeyColour)));
        """
        web = subprocess.check_output(['node', '-e', script])
        self.assertEqual((self.root / 'compare.kml').read_bytes(), web)
