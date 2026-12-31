"""程序升级只查小清单，不能隐式重建数据库或推进数据指针。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import preview


class ProgramPreviewTests(unittest.TestCase):
    def test_publish_reuses_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            wheel = out / 'rail_explorer-1-py3-none-any.whl'
            wheel.touch()
            data = dict(data_date='2026-12-30', build_id='test', url='https://example.org/test',
                        sha256='a' * 64, size=100, compressed_size=50, name_index=1, index_format=2)
            manifest = dict(version=1, regions=dict(china=data, japan=data))

            def fetch(*args):
                self.assertEqual(args[:-1], ('download', 'data-preview', '--pattern', 'manifest.json', '--dir'))
                (Path(args[-1]) / 'manifest.json').write_text(json.dumps(manifest))

            with patch.object(preview, 'OUT', out), patch.object(preview, 'gh', fetch), \
                 patch.object(preview, 'ensure_release') as release, \
                 patch.object(preview, 'publish_manifest') as update, \
                 patch.dict(os.environ, GITHUB_SHA='a' * 40, GITHUB_OUTPUT=str(out / 'output')):
                preview.publish('example/test', 1, False)
                self.assertEqual(release.call_args.args[2], [wheel, out / 'rail-explorer-skill.zip'])
                data['index_format'] = 99
                with self.assertRaises(ValueError):
                    preview.publish('example/test', 2, False)
                release.assert_called_once()
                update.assert_not_called()
