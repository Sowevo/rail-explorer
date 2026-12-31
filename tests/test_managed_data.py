"""用本机 HTTP 服务贯通发布包、CLI 自动下载、故障回退和离线查询。"""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from pbf_fixture import write_pbf
from scripts import distribute
import data_manager as dm
from index_store import resolve_index


class ManagedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.web = Path(temp.name)
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), partial(SimpleHTTPRequestHandler, directory=temp.name))
        cls.addClassCleanup(cls.server.server_close)
        Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)
        cls.url = 'http://127.0.0.1:' + str(cls.server.server_port)
        cls.cli = [sys.executable, str(distribute.ROOT / 'app/rail_cli.py')]
        pbf = cls.web / 'example.osm.pbf'
        write_pbf(pbf)
        subprocess.run([*cls.cli, 'index', str(pbf), '--region', 'japan', '--data-dir', str(cls.web / 'src')],
                       check=True, capture_output=True)
        db = resolve_index(cls.web / 'src') / 'rail.db'
        cls.versions = []
        for index in range(3):
            with sqlite3.connect(db) as connection:
                connection.execute("UPDATE metadata SET value=? WHERE key='data_date'",
                                   (json.dumps(f'2020-01-0{index+1}'),))
            connection.close()
            tag, path, item = distribute.archive(db, cls.web, 'owner/repo')
            path.rename(cls.web / (tag + '.zip'))
            item['url'] = f'{cls.url}/{tag}.zip'
            cls.versions.append(item)

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name) / '.cache/rail-explorer/japan'
        self.env = dict(os.environ, HOME=home.name, USERPROFILE=home.name, RAIL_OFFLINE='0',
                        RAIL_MANIFEST_URL=self.url + '/manifest.json', RAIL_AUTO_UPDATE='7d')
        self.env.pop('RAIL_DATA_DIR', None)
        self.publish(0)

    def publish(self, index, **changes):
        item = dict(self.versions[index], **changes)
        (self.web / 'manifest.json').write_text(json.dumps(dict(version=1, regions=dict(japan=item))))

    def cli_run(self, *args, ok=True):
        p = subprocess.run([*self.cli, *args], capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(p.returncode, 0 if ok else 1, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def test_cli_lifecycle(self):
        query = ('station', '测试站', '--region', 'japan')
        self.assertEqual(self.cli_run(*query, '--offline', ok=False)['code'], 'missing_index')
        self.assertEqual(self.cli_run('--offline', *query, ok=False)['code'], 'missing_index')
        self.assertEqual(self.cli_run(*query)['data_date'], '2020-01-01')
        self.publish(1)
        self.assertTrue(self.cli_run('data', 'check')['regions'][0]['update'])
        self.assertEqual(self.cli_run(*query)['data_date'], '2020-01-01')
        self.cli_run('data', 'update', '--all')
        self.assertEqual(self.cli_run(*query, '--offline')['data_date'], '2020-01-02')
        self.assertTrue(self.cli_run('data', 'rollback', 'japan')['pinned'])
        self.assertEqual(self.cli_run(*query)['data_date'], '2020-01-01')
        self.cli_run('data', 'update', 'japan')
        self.publish(2)
        self.cli_run('data', 'update', 'japan')
        self.cli_run('data', 'clean')
        self.assertEqual(len(list((self.root / 'managed').glob('*.db'))), 2)
        self.cli_run('data', 'remove', 'japan')
        self.assertFalse(resolve_index(self.root).is_file())
        self.assertFalse(list((self.root / 'managed').glob('*.db')))

    def test_rejects_invalid_packages_without_switch(self):
        self.cli_run('data', 'install', 'japan')
        db = resolve_index(self.root)
        for change in [dict(sha256='a' * 64), dict(index_format=99), dict(data_date='2021-01-01'),
                       dict(name_index=2), dict(size=13), dict(compressed_size=1)]:
            self.publish(1, **change)
            self.cli_run('data', 'update', 'japan', ok=False)
            self.assertEqual(resolve_index(self.root), db)
        self.cli_run('validate', '--region', 'japan', '--offline')

    def test_stale_update_and_failed_refresh(self):
        self.cli_run('data', 'install', 'japan')
        query = ('station', '测试站', '--region', 'japan')
        for index in (1, 2):
            self.publish(index)
            marker = self.root / 'managed.json'
            marker.write_text(json.dumps(dict(dm.load(marker), checked=0)))
            (self.root.parent / 'manifest.json').unlink()
            if index == 2:
                self.publish(index, sha256='b' * 64)
            self.assertEqual(self.cli_run(*query)['data_date'], '2020-01-02')

    def test_custom_file_is_protected(self):
        self.root.mkdir(parents=True)
        db = self.root / 'rail.db'
        shutil.copy(resolve_index(self.web / 'src') / 'rail.db', db)
        self.cli_run('data', 'remove', 'japan', ok=False)
        self.cli_run('data', 'install', 'japan', ok=False)
        self.env['RAIL_MANIFEST_URL'] = 'invalid'
        self.cli_run('station', '测试站', '--region', 'japan')
        self.cli_run('station', '测试站', '--db', str(db))

    def test_range_resume(self):
        item = self.versions[0]
        content = (self.web / item['url'].split('/')[-1]).read_bytes()
        part = self.root.parent.parent.parent / 'resume.part'
        part.write_bytes(content[:123])
        response = io.BytesIO(content[123:])
        response.status = 206
        response.headers = {'Content-Range': f'bytes 123-{len(content)-1}/{len(content)}'}
        with patch.object(dm, 'request', return_value=response) as req:
            dm.download(part, item)
            req.assert_called_once_with(item['url'], 123)
        self.assertEqual(part.read_bytes(), content)

    def test_manifest_preserves_other_country_and_restores_failed_upload(self):
        original = dict(version=1, regions=dict(china=self.versions[0]))
        state = {}
        def command(action, tag, *args):
            if action == 'download':
                (Path(args[-1]) / 'manifest.json').write_text(json.dumps(original))
            elif action == 'upload':
                state['doc'] = json.loads(Path(args[0]).read_bytes())
                if 'japan' in state['doc']['regions']:
                    raise subprocess.CalledProcessError(1, ['gh'])
        with patch.object(distribute, 'api', return_value={'assets': []}), patch.object(distribute, 'gh', command):
            with self.assertRaises(subprocess.CalledProcessError):
                distribute.publish_manifest(dict(japan=self.versions[1]), 'abc')
        self.assertEqual(state['doc'], original)
