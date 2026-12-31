"""按地区安装只读 SQLite 快照。仅管理默认缓存中自己创建的文件。"""
from contextlib import contextmanager
from datetime import date, datetime, timezone
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import zipfile
import zlib

if __package__:
    from .index_store import INDEX_FORMAT, read_metadata, validate_index, managed_path
else:
    from index_store import INDEX_FORMAT, read_metadata, validate_index, managed_path

try:
    from ._preview import PREVIEW_REPO
except ImportError:
    PREVIEW_REPO = None

CHANNEL = 'data-preview' if PREVIEW_REPO else 'data'
REPO = PREVIEW_REPO or 'Sowevo/rail-explorer'
MANIFEST = f'https://github.com/{REPO}/releases/download/{CHANNEL}/manifest.json'
DAY = 86400
ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error, HTTPException, zipfile.BadZipFile, zlib.error, EOFError)


def cache():
    return Path.home() / '.cache' / ('rail-explorer-preview' if PREVIEW_REPO else 'rail-explorer')


def region_name(value):
    if not isinstance(value, str) or not re.fullmatch('[a-z][a-z0-9_-]{0,63}', value):
        raise ValueError('地区代码无效。')
    return value


def offline(args):
    return args.offline or os.getenv('RAIL_OFFLINE', '').lower() in ('1', 'yes', 'true')


def log(message):
    print(message, file=sys.stderr, flush=True)


def load(path):
    if not path.exists():
        return {}
    obj = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(obj, dict):
        raise ValueError('缓存格式错误。')
    return obj


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        stage = Path(temp) / 'next'
        stage.write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')
        os.replace(stage, path)


@contextmanager
def lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.index.lock').open('a+b') as fp:
        try:
            if os.name == 'nt':
                import msvcrt
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('该地区正在更新，请稍后重试。') from exc
        yield


def request(url, offset=0):
    parts = urlsplit(url)
    if parts.scheme != 'https' and not (parts.scheme == 'http' and parts.hostname in ('127.0.0.1', 'localhost', '::1')):
        raise ValueError('数据下载要求 HTTPS。')
    headers = {'Range': f'bytes={offset}-'} if offset else {}
    response = urlopen(Request(url, headers=headers), timeout=30)
    if parts.scheme == 'https' and not response.url.startswith('https://'):
        response.close()
        raise ValueError('拒绝不安全的下载重定向。')
    return response


def validate_manifest(doc):
    if not isinstance(doc, dict) or doc.get('version') != 1 or not isinstance(doc.get('regions'), dict):
        raise ValueError('清单格式不兼容，请升级 CLI。')
    for region, item in doc['regions'].items():
        region_name(region)
        if (region == 'custom' or not isinstance(item, dict)
                or not all(isinstance(item.get(k), str) and item[k] for k in
                           ('build_id', 'data_date', 'url', 'sha256'))
                or not re.fullmatch('[a-f0-9]{64}', item['sha256'])
                or not all(type(item.get(k)) is int and item[k] > 0 for k in
                           ('size', 'compressed_size', 'index_format', 'name_index'))):
            raise ValueError('地区清单字段错误。')
        date.fromisoformat(item['data_date'])
    return doc['regions']


def catalog(local=False, refresh=False):
    url = os.getenv('RAIL_MANIFEST_URL', MANIFEST)
    path = cache() / 'manifest.json'
    try:
        cached = load(path) if not refresh or local else {}
    except ValueError:
        cached = {}
    if cached.get('url') == url and (local or time.time() - cached.get('checked', 0) < DAY):
        return validate_manifest(cached['doc'])
    if local:
        return {}
    with request(url) as stream:
        buf = stream.read(2**20 + 1)
    if len(buf) > 2**20:
        raise ValueError('清单过大。')
    doc = json.loads(buf)
    items = validate_manifest(doc)
    save(path, dict(url=url, checked=time.time(), doc=doc))
    return items


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def download(part, item):
    size = item['compressed_size']
    offset = part.stat().st_size if part.exists() else 0
    if offset > size:
        part.unlink()
        offset = 0
    if shutil.disk_usage(part.parent).free < item['size'] + size - offset:
        raise OSError('可用磁盘空间不足。')
    if offset < size:
        with request(item['url'], offset) as stream:
            if stream.status == 200:
                offset = 0
            elif stream.status != 206 or stream.headers.get('Content-Range') != f'bytes {offset}-{size-1}/{size}':
                raise ValueError('下载分段范围错误。')
            log(f'下载 {item["build_id"]}，{offset}/{size} 字节')
            with part.open('ab' if offset else 'wb') as fp:
                while chunk := stream.read(1024 * 1024):
                    if fp.tell() + len(chunk) > size:
                        raise ValueError('下载超出声明大小。')
                    fp.write(chunk)
                    if fp.tell() // 2**24 > offset // 2**24:
                        log(f'已下载 {fp.tell() / size:.0%}')
                        offset = fp.tell()
    if part.stat().st_size != size:
        raise OSError('下载中断，下次将尝试续传。')
    if digest(part) != item['sha256']:
        part.unlink()
        raise ValueError('压缩包 SHA-256 校验失败。')


def verify(path, region, item):
    meta = read_metadata(path)
    if (meta.get('region') != region or path.stat().st_size != item['size']
            or any(meta.get(k) != item[k] for k in ('index_format', 'data_date', 'name_index'))):
        raise ValueError('数据库地区、大小、日期或索引版本与清单不一致。')
    validate_index(path)


def install(root, item):
    folder = root / 'managed'
    folder.mkdir(exist_ok=True)
    part = folder / (item['sha256'] + '.part')
    download(part, item)
    target = managed_path(root, item)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        db = Path(temp) / 'rail.db'
        with zipfile.ZipFile(part) as archive:
            if archive.namelist().count('rail.db') != 1 or archive.getinfo('rail.db').file_size != item['size']:
                raise ValueError('数据库压缩包内容不符。')
            with archive.open('rail.db') as source, db.open('wb') as dest:
                shutil.copyfileobj(source, dest, 1024 * 1024)
        log('检查 SQLite 完整性和空间索引…')
        verify(db, root.name, item)
        os.replace(db, target)
    part.unlink()
    log('数据库已验证。© OpenStreetMap contributors，ODbL 1.0，来源 Geofabrik。')


def clean(root, state):
    keep = {managed_path(root, state[k]) for k in ('current', 'previous') if state.get(k)}
    for path in (root / 'managed').glob('*'):
        if path not in keep and re.fullmatch('[a-f0-9]{64}\\.(db|part)', path.name):
            try:
                path.unlink()
            except OSError as error:
                log(f'稍后可用 rail data clean 重试清理：{error}')


def manual(root):
    return (root / 'rail.db').exists() or (root / 'current').exists() or (root / 'current').is_symlink()


def apply(region, action, items=None):
    root = cache() / region_name(region)
    state_path = root / 'managed.json'
    with lock(root):
        if manual(root) or region == 'custom':
            raise ValueError('保留自建库，请使用独立目录。')
        state = load(state_path)
        current = state.get('current')
        if action == 'clean':
            clean(root, state)
        elif action == 'remove':
            state_path.unlink(missing_ok=True)
            state = {}
            clean(root, state)
        elif action == 'rollback':
            previous = state.get('previous')
            if not previous:
                raise ValueError('没有可回退的版本。')
            verify(managed_path(root, previous), region, previous)
            state = dict(current=previous, previous=current, pinned=True)
            save(state_path, state)
        else:
            if items is None:
                if current and state.get('pinned') and managed_path(root, current).is_file():
                    return dict(region=region, current=current, pinned=True)
                if current and managed_path(root, current).is_file():
                    # 即便检查失败也限制自动重试频率，显式更新不受影响。
                    state['checked'] = time.time()
                    save(state_path, state)
                items = catalog()
            item = items.get(region)
            if not item:
                raise ValueError(f'清单未发布 {region}，可用 rail data list 查看地区。')
            if item['index_format'] != INDEX_FORMAT or item['name_index'] != 1:
                raise ValueError('数据库版本不兼容，请升级 CLI。')
            target = managed_path(root, item)
            if current and item['data_date'] < current['data_date']:
                raise ValueError('拒绝安装比本地更旧的快照。')
            if current and current['sha256'] == item['sha256'] and target.is_file():
                state.pop('pinned', None)
            else:
                install(root, item)
                state = dict(current=item, previous=current if current and current['sha256'] != item['sha256']
                             else state.get('previous'))
            state['checked'] = time.time()
            save(state_path, state)
            clean(root, state)
        return dict(region=region, current=state.get('current'), pinned=state.get('pinned', False))


def ensure(region):
    root = cache() / region
    if manual(root):
        return
    state = load(root / 'managed.json')
    current = state.get('current')
    if not current or not managed_path(root, current).is_file():
        apply(region, 'install')
        return
    policy = os.getenv('RAIL_AUTO_UPDATE', '7d')
    if policy == 'never' or state.get('pinned') or time.time() - state.get('checked', 0) < DAY:
        return
    if not re.fullmatch('[0-9]{1,5}d', policy):
        raise ValueError('RAIL_AUTO_UPDATE 应为天数（如 7d）或 never。')
    age = datetime.now(timezone.utc).date() - date.fromisoformat(current['data_date'])
    if age.days >= int(policy[:-1]):
        try:
            apply(region, 'update')
        except ERRORS as error:
            log(f'更新失败，继续使用本地数据库：{error}')


def manage(args):
    action = args.action
    local = offline(args)
    roots = {p.parent.name for p in cache().glob('*/managed.json')}
    if action in ('list', 'check'):
        items = catalog(local, refresh=True)
        result = []
        for key in sorted(roots | set(items)):
            state = load(cache() / key / 'managed.json')
            current, available = state.get('current'), items.get(key)
            result.append(dict(region=key, current=current, available=available, pinned=state.get('pinned', False),
                               update=bool(current and available and current['sha256'] != available['sha256']
                                           and current['data_date'] <= available['data_date'])))
        return dict(regions=result, offline=local)
    if action in ('update', 'install') and local:
        raise ValueError('离线模式禁止下载。')
    if action in ('clean', 'update') and not getattr(args, 'region', None):
        if action == 'update' and not args.all:
            raise ValueError('请指定地区或 --all。')
        keys = roots if action == 'update' else {p.parent.name for p in cache().glob('*/managed')}
        items = catalog(refresh=True) if action == 'update' and keys else {}
        results, failed = [], {}
        for key in sorted(keys):
            try:
                results.append(apply(key, action, items))
            except ERRORS as error:
                failed[key] = str(error)
        if failed:
            raise RuntimeError(f'部分地区失败：{failed}')
        return dict(results=results)
    if action == 'update' and args.all:
        raise ValueError('地区与 --all 互斥。')
    items = catalog(refresh=True) if action in ('update', 'install') else {}
    return apply(args.region, action, items)
