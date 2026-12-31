"""构建独立预览包，发布到指向特性分支提交的 GitHub Pre-release。"""
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import tomllib

from distribute import (LICENSE, ROOT, archive, digest, ensure_release, gh, package_program,
                        publish_manifest, read_metadata, validate_manifest)
from index_store import INDEX_FORMAT

OUT = Path('out')
REGIONS = ('china', 'japan')


def database(repo, region, db):
    if region not in REGIONS or read_metadata(db).get('region') != region:
        raise ValueError('快照地区错误。')
    OUT.mkdir(exist_ok=True)
    _, _, item = archive(db, OUT, repo)
    (OUT / f'{region}.json').write_text(json.dumps(item), encoding='utf-8')


def package(repo, run):
    with TemporaryDirectory() as temp:
        source = Path(temp)
        for folder in ('app', 'skills'):
            shutil.copytree(ROOT / folder, source / folder, ignore=shutil.ignore_patterns('data', '__pycache__'))
        (source / 'app/_preview.py').write_text(f'PREVIEW_REPO = {repo!r}\n', encoding='utf-8')
        config = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
        version = tomllib.loads(config)['project']['version']
        preview = f'{version}.dev{run}'
        config = config.replace(f'version = "{version}"', f'version = "{preview}"')
        config = config.replace('only-include = [', 'only-include = ["app/_preview.py",')
        (source / 'pyproject.toml').write_text(config, encoding='utf-8')
        skill = source / 'skills/rail-explorer/SKILL.md'
        note = (f'预发布版 {preview}。安装同一 Pre-release 中的 wheel。'
                '默认使用 data-preview 清单和 ~/.cache/rail-explorer-preview 独立缓存。')
        skill.write_text(skill.read_text(encoding='utf-8').replace('# 铁路轨迹补录', '# 铁路轨迹补录\n\n' + note),
                         encoding='utf-8')
        OUT.mkdir(exist_ok=True)
        return package_program(OUT.absolute(), source)


def existing_data():
    # 只检查清单，不访问 Geofabrik、不下载数据库，也不修改 data-preview。
    with TemporaryDirectory() as folder:
        gh('download', 'data-preview', '--pattern', 'manifest.json', '--dir', folder)
        items = validate_manifest(json.loads((Path(folder) / 'manifest.json').read_bytes()))
    for region in REGIONS:
        item = items.get(region, {})
        if item.get('index_format') != INDEX_FORMAT or item.get('name_index') != 1:
            raise ValueError(f'{region} 缺失或不兼容，请显式执行 [rail-preview-data]。')
        print(f'{region} 复用 {item["build_id"]}', flush=True)
    return items


def publish(repo, run, rebuild):
    tag = f'rail-preview-{run}'
    revision = os.environ['GITHUB_SHA']
    wheel, = OUT.glob('rail_explorer-*.whl')
    files = [wheel, OUT / 'rail-explorer-skill.zip']
    if rebuild:
        items = {}
        for region in REGIONS:
            path = OUT / f'{region}.zip'
            item = json.loads((OUT / f'{region}.json').read_bytes())
            if digest(path) != item['sha256'] or path.stat().st_size != item['compressed_size']:
                raise ValueError(f'{region} 构建产物校验失败。')
            item['url'] = f'https://github.com/{repo}/releases/download/{tag}/{path.name}'
            items[region] = item
            files.append(path)
        doc = dict(version=1, regions=items)
        validate_manifest(doc)
        manifest = OUT / 'manifest.json'
        manifest.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding='utf-8')
        files.append(manifest)
    else:
        items = existing_data()
    notes = (f'Rail Explorer 预览版，来自 feature/rail-cli-skill 提交 {revision}。\n\n'
             f'安装后运行 `rail data list`。首次查询自动下载预览数据库。\n\n'
             f'`python -m pip install https://github.com/{repo}/releases/download/{tag}/{wheel.name}`\n\n'
             + '\n'.join(f'- {r} {item["data_date"]}' for r, item in items.items()) + '\n\n' + LICENSE)
    ensure_release(tag, revision, files, notes, preview=True)
    if rebuild:
        publish_manifest(items, revision, preview=True)
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as fp:
        print(f'tag={tag}\nwheel={wheel.name}', file=fp)


if __name__ == '__main__':
    repo = os.environ['GITHUB_REPOSITORY']
    run = int(os.environ['GITHUB_RUN_ID'])
    if sys.argv[1] == 'database':
        database(repo, sys.argv[2], Path(sys.argv[3]))
    elif sys.argv[1] == 'package':
        package(repo, run)
    elif sys.argv[1] == 'publish' and os.environ['GITHUB_REF'] == 'refs/heads/feature/rail-cli-skill':
        if sys.argv[2:] not in (['reuse'], ['rebuild']):
            raise SystemExit('请指定 reuse 或 rebuild。')
        publish(repo, run, sys.argv[2] == 'rebuild')
    else:
        raise SystemExit('仅允许特性分支执行预发布。')
