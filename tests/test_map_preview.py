"""用测试瓦片检查 PNG 渲染、缓存和离线约束，不访问公共地图。"""
from io import BytesIO
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import map_preview as maps
import rail_cli

KML = """<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
<Style id="a"><LineStyle><color>ff00a5ff</color></LineStyle></Style>
<Placemark><name>第 1 段 · A → B</name><styleUrl>#a</styleUrl>
<MultiGeometry><LineString><coordinates>179.99,20 -179.99,20</coordinates></LineString>
<LineString><coordinates>-179.97,20 -179.96,20</coordinates></LineString></MultiGeometry>
</Placemark></Document></kml>"""


def fake_tile(request, timeout):
    assert request.full_url.startswith('https://tile.openstreetmap.org/')
    assert 'RailExplorer' in request.get_header('User-agent')
    data = BytesIO()
    Image.new('RGB', (256, 256), 'white').save(data, 'PNG')
    data.seek(0)
    data.headers = {'Cache-Control': 'max-age=86400'}
    return data


class PreviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.source = self.folder / 'fixture.kml'
        self.source.write_text(KML, encoding='utf-8')
        self.output = self.folder / 'map.png'
        self.args = ['preview', str(self.source), '-o', str(self.output)]
        self.parser = rail_cli.parser()

    def test_segments_style_and_world_wrap(self):
        lines = maps.parse_kml(KML)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0][:2], ('A → B', '#ffa500'))
        self.assertGreater(maps.viewport(maps.project(lines), None)[3], 10)

    def test_visible_tiles_cached_and_offline_rejected_even_on_hit(self):
        with patch.object(maps.dm, 'cache', return_value=self.folder), \
             patch.object(maps, 'urlopen', side_effect=fake_tile) as url, \
             patch.dict(os.environ, RAIL_OFFLINE='0'):
            result = rail_cli.run(self.parser.parse_args(self.args + ['--size', '1000x720']))
            self.assertTrue(3000 < result['distance_m'] < 3200)  # 不计算缺口
            with Image.open(self.output) as image:
                self.assertEqual(image.size, (1000, 720))
            calls = url.call_count
            self.assertGreater(calls, 0)
            with self.assertRaises(FileExistsError):
                rail_cli.run(self.parser.parse_args(self.args))
            self.output.unlink()
            rail_cli.run(self.parser.parse_args(self.args + ['--size', '1000x720']))
            self.assertEqual(calls, url.call_count)
            self.output.unlink()
            for args in (self.args + ['--offline'], ['--offline', *self.args],
                         ['route', '--from', 'A', '--to', 'B', '--preview', str(self.output), '--offline'],
                         ['build', 'absent.json', '--preview', str(self.output), '--offline']):
                with self.assertRaises(rail_cli.QueryError) as error:
                    rail_cli.run(self.parser.parse_args(args))
                self.assertEqual(error.exception.code, 'preview_offline')
            with patch.dict(os.environ, RAIL_OFFLINE='1'), self.assertRaises(rail_cli.QueryError):
                rail_cli.run(self.parser.parse_args(self.args))
            self.assertFalse(self.output.exists())
            self.assertEqual(calls, url.call_count)

    def test_rejected_inputs_do_not_request_tiles(self):
        with patch.object(maps, 'urlopen') as url:
            for raw in ['<kml/>', KML.replace('179.99,20', '179.99,nan'), '<!DOCTYPE kml>' + KML]:
                with self.assertRaises(ValueError):
                    maps.render(raw, self.output)
            with self.assertRaises(ValueError):
                maps.render(KML, self.output, '1x1')
            url.assert_not_called()

    def test_failed_request_leaves_no_png(self):
        with patch.object(maps.dm, 'cache', return_value=self.folder), \
             patch.object(maps, 'urlopen', side_effect=OSError('network down')):
            with self.assertRaises(OSError):
                maps.render(KML, self.output)
            self.assertFalse(self.output.exists())
