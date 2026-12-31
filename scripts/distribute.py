"""发布经镜像验证的数据库。快照地址固定，清单最后更新。"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'app'))
from data_manager import digest, validate_manifest
from index_store import read_metadata, validate_index

LICENSE = """© OpenStreetMap contributors, https://www.openstreetmap.org/copyright
Open Database License 1.0 https://opendatacommons.org/licenses/odbl/1-0/
Source extracts by Geofabrik https://download.geofabrik.de/
Derived railway database built with Rail Explorer.
"""


def archive(db, output, repo):
    started = time.monotonic()
    validate_index(db)
    meta = read_metadata(db)
    region = meta['region']
    day = meta['data_date'].replace('-', '')
    if not re.fullmatch('[a-z][a-z0-9_-]{0,63}', region) or not re.fullmatch('[0-9]{8}', day):
        raise ValueError('缺少有效的地区或数据日期。')
    path = output / f'{region}.zip'
    # 固定时间，避免仅因文件复制时间不同产生新快照。
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as target:
        for filename in ('rail.db', 'DATA_LICENSE.txt'):
            entry = zipfile.ZipInfo(filename)
            entry.compress_type = zipfile.ZIP_DEFLATED
            with target.open(entry, 'w', force_zip64=True) as fp:
                if filename == 'rail.db':
                    with db.open('rb') as source:
                        for buf in iter(lambda: source.read(1024 * 1024), b''):
                            fp.write(buf)
                else:
                    fp.write(LICENSE.encode())
    sha = digest(path)
    build = f'{day}-{sha[:16]}'
    tag = f'data-{region}-{build}'
    item = {k: meta[k] for k in ('data_date', 'index_format', 'name_index')}
    item.update(size=db.stat().st_size, compressed_size=path.stat().st_size, sha256=sha,
                build_id=build, url=f'https://github.com/{repo}/releases/download/{tag}/{path.name}')
    validate_manifest(dict(version=1, regions={region: item}))
    print(f'{region} SQLite {item["size"]} → ZIP {item["compressed_size"]} 字节，'
          f'SHA-256 {sha}，耗时 {time.monotonic()-started:.1f}s', flush=True)
    return tag, path, item


def api(suffix, missing=False):
    repo = os.environ['GITHUB_REPOSITORY']
    req = Request(f'https://api.github.com/repos/{repo}/releases{suffix}',
                  headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN']})
    try:
        with urlopen(req, timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        if missing and error.code == 404:
            return None
        raise


def gh(*args):
    subprocess.run(['gh', 'release', *map(str, args)], check=True)


def ensure_release(tag, revision, files, notes, *, preview=False):
    release = api('/tags/' + tag, missing=True)
    if release is None:
        gh('create', tag, '--target', revision, '--latest=false', '--notes', notes,
           *(['--prerelease'] if preview else []), *files)
    elif bool(release['prerelease']) != preview:
        raise ValueError(f'{tag} 发布通道不匹配。')
    else:
        names = {a['name'] for a in release['assets']}
        for path in files:
            if path.name not in names:
                gh('upload', tag, path)
    assets = {a['name']: a for a in api('/tags/' + tag)['assets']}
    for path in files:
        if assets[path.name]['digest'] != 'sha256:' + digest(path):
            raise RuntimeError(f'{tag}/{path.name} 内容不同，拒绝覆盖。')


def publish_data(image, region, revision, export_index):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        export_index(image, work)
        db = work / 'rail.db'
        if read_metadata(db).get('region') != region:
            raise ValueError('镜像地区与请求不符。')
        tag, path, item = archive(db, work, os.environ['GITHUB_REPOSITORY'])
        ensure_release(tag, revision, [path], LICENSE)
        return item


def publish_manifest(updates, revision, *, preview=False):
    channel = 'data-preview' if preview else 'data'
    if not updates:
        return
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'manifest.json'
        previous = api('/tags/' + channel, missing=True)
        doc = dict(version=1, regions={})
        if previous:
            if bool(previous.get('prerelease')) != preview:
                raise ValueError('清单发布通道不匹配。')
            gh('download', channel, '--pattern', path.name, '--dir', tmp)
            doc = json.loads(path.read_bytes())
            validate_manifest(doc)
        for region, item in updates.items():
            if item['data_date'] < doc['regions'].get(region, {}).get('data_date', ''):
                raise ValueError(f'{region} 发布日期倒退，保留原清单。')
        doc['regions'].update(updates)
        validate_manifest(doc)
        old = path.read_bytes() if previous else None
        path.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding='utf-8')
        if old != path.read_bytes():
            if previous:
                try:
                    gh('upload', channel, path, '--clobber')
                except subprocess.CalledProcessError:
                    path.write_bytes(old)
                    gh('upload', channel, path, '--clobber')
                    raise
            else:
                ensure_release(channel, revision, [path], LICENSE, preview=preview)
        assets = api('/tags/' + channel)['assets']
        if not any(a['name'] == path.name and a['digest'] == 'sha256:' + digest(path) for a in assets):
            raise RuntimeError('上传后的清单校验失败。')
        if not preview:
            prune(doc['regions'])


def prune(regions):
    # 仅清理自动生成的快照，保留各地区最近三份和清单指向的版本。
    releases = api('?per_page=100')
    for region, item in regions.items():
        tags = [r for r in releases if not r['draft'] and
                re.fullmatch(f'data-{region}-[0-9]{{8}}-[a-f0-9]{{16}}', r['tag_name'])]
        for release in sorted(tags, key=lambda r: r['created_at'], reverse=True)[3:]:
            tag = release['tag_name']
            if tag != f'data-{region}-{item["build_id"]}':
                gh('delete', tag, '--cleanup-tag', '--yes')


def package_program(work, source=ROOT):
    subprocess.run([sys.executable, '-m', 'pip', 'wheel', '--no-deps', '-w', str(work), str(source)], check=True)
    wheel, = work.glob('rail_explorer-*.whl')
    skill = work / 'rail-explorer-skill.zip'
    with zipfile.ZipFile(skill, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(zipfile.ZipInfo('rail-explorer/SKILL.md'),
                         (source / 'skills/rail-explorer/SKILL.md').read_bytes(), zipfile.ZIP_DEFLATED)
    return wheel, skill


def publish_program(revision):
    with tempfile.TemporaryDirectory() as tmp:
        wheel, skill = package_program(Path(tmp))
        version = wheel.name.split('-')[1]
        ensure_release('v' + version, revision, [wheel, skill], 'Rail Explorer CLI + Agent Skill')
