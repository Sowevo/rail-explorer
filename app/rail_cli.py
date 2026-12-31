"""Rail Explorer 命令行。标准输出只写 JSON，进度与诊断写入标准错误。"""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from xml.etree import ElementTree

if __package__:
    from .index_store import database_path, read_metadata, resolve_index, validate_index
    from .routing import Network, QueryError, search
    from .rail_store import RailStore
    from .stations import distance
else:
    from index_store import database_path, read_metadata, resolve_index, validate_index
    from routing import Network, QueryError, search
    from rail_store import RailStore
    from stations import distance

HERE = Path(__file__).resolve().parent
REGIONS = ('china', 'japan')


def parser():
    cli = argparse.ArgumentParser(prog='rail', description='本地铁路轨迹草案与 KML 导出（默认 JSON）')
    commands = cli.add_subparsers(dest='command', required=True)

    def command(name, help_text):
        p = commands.add_parser(name, help=help_text)
        data = p.add_mutually_exclusive_group()
        data.add_argument('--data-dir', type=Path, help='数据目录，默认 RAIL_DATA_DIR 或 ~/.cache/rail-explorer')
        if name != 'index':
            data.add_argument('--db', type=Path, help='指定单个只读 SQLite 文件')
        p.add_argument('--region', choices=(*REGIONS, 'custom'), help='未显式指定目录时按地区隔离')
        p.add_argument('--json', action='store_true', help='明确使用默认 JSON 格式')
        return p

    index = command('index', '用本地 PBF、URL 或地区最新数据建立索引')
    index.add_argument('source', nargs='?', help='省略时按 --region 下载中国或日本最新 PBF')
    command('info', '读取本地索引版本')
    command('validate', '检查 SQLite、索引版本、记录数和空间索引')
    for cmd, desc in [('station', '本地站名或要素 ID 搜索'), ('line', '本地线路关系搜索')]:
        p = command(cmd, desc)
        p.add_argument('query')
        p.add_argument('--limit', type=int, default=20)
    route = command('route', '单段轨迹草案')
    point_help = '站名、OSM 站点 ID 或 WGS84 纬度,经度'
    route.add_argument('--from', dest='origin', required=True, help=point_help)
    route.add_argument('--to', required=True, help=point_help)
    route.add_argument('--via', action='append', default=[], help='按经过顺序重复指定' + point_help)
    group = route.add_mutually_exclusive_group()
    group.add_argument('--line')
    group.add_argument('--relation-id', type=int)
    route.add_argument('--mode', choices=['rail', 'subway', 'light_rail', 'monorail'])
    build = command('build', '读取多段行程 JSON')
    build.add_argument('file', help='JSON 文件路径或 -（标准输入）')
    for p in (route, build):
        p.add_argument('-o', '--output', type=Path, help='写入新的 .kml 文件，省略时仅预览')
        p.add_argument('--details', action='store_true', help='返回具体 way_id 和保留区间')
    return cli


def specification(args):
    if args.command == 'route':
        leg = {'from': args.origin, 'to': args.to, 'via': args.via}
        for field in ('line', 'relation_id', 'mode'):
            if getattr(args, field) is not None:
                leg[field] = getattr(args, field)
        return {'legs': [leg]}
    if args.command != 'build':
        return {}
    raw = sys.stdin.read() if args.file == '-' else Path(args.file).read_text(encoding='utf-8')
    spec = json.loads(raw)
    if not isinstance(spec, dict) or set(spec) - {'region', 'legs', 'title'}:
        raise ValueError('行程仅接受 region、legs、title。')
    if not isinstance(spec.get('legs'), list) or not 1 <= len(spec['legs']) <= 100:
        raise ValueError('legs 必须是包含 1 至 100 段的数组。')
    if not isinstance(spec.get('title', ''), str):
        raise ValueError('title 应为字符串。')
    if 'region' in spec and (spec['region'] not in (*REGIONS, 'custom') or
                             args.region and args.region != spec['region']):
        raise ValueError('地区无效或与命令行不一致。')
    return spec


def write_kml(target, legs, tracks, title):
    if target.suffix.lower() != '.kml':
        raise ValueError('输出文件必须以 .kml 结尾。')
    # 共享网页导出器。只执行打包的静态源码，所有外部数据作为字符串参数传入。
    from quickjs import Context, JSException
    js = Context()
    js.eval((HERE / 'static/journey_export.js').read_text(encoding='utf-8'))
    render = js.eval("""(text, title) => {
        const data = JSON.parse(text);
        return journeyKml(data, 'all', data.legs.map(journeyColour), title);
    }""")
    try:
        xml = render(json.dumps({'legs': legs, 'total_path_coords': tracks}), title)
    except JSException as error:
        raise ValueError(f'KML 导出失败：{error}') from error
    ElementTree.fromstring(xml)
    # 创建成功之前不暴露半个文件，也不覆盖用户的已有轨迹。
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / 'route.kml'
        stage.write_text(xml, encoding='utf-8')
        os.link(stage, target)


def run(args):
    spec = specification(args)
    region = args.region or spec.get('region')
    db_file = getattr(args, 'db', None)
    if db_file is not None and not db_file.expanduser().is_file():
        raise QueryError('missing_index', '数据库文件不存在。', database=str(db_file))
    base = db_file or args.data_dir or os.environ.get('RAIL_DATA_DIR')
    root = Path(base).expanduser() if base else Path.home() / '.cache' / 'rail-explorer' / (region or 'custom')
    if args.command == 'index':
        if root.is_file():
            raise ValueError('建库请指定输出目录，不能指定已有数据库文件。')
        previous = read_metadata(resolve_index(root)).get('region')
        if previous and previous != (region or 'custom'):
            raise QueryError('region_mismatch', '目录中已有其他地区的数据，请指定独立目录。')
        source = args.source
        if not source:
            if region not in REGIONS:
                raise ValueError('请指定 PBF 或 --region china/japan。')
            source = f'https://download.geofabrik.de/asia/{region}-latest.osm.pbf'
        if sys.platform == 'win32':
            raise ValueError('建索引使用 POSIX 文件锁，请使用 Linux、macOS 或 WSL。')
        subprocess.run([sys.executable, str(HERE / 'container_cli.py'), 'index', source,
                        '--region', region or 'custom'], env=dict(os.environ, RAIL_DATA_DIR=str(root.absolute())),
                       stdout=sys.stderr, check=True)
    directory = resolve_index(root)
    if not database_path(directory).is_file():
        raise QueryError('missing_index', '未找到 rail.db，请先执行 rail index。', directory=str(root))
    with RailStore(directory) as store:
        return query(args, store, directory, region, spec)


def query(args, store, directory, region, spec):
    metadata = store.info
    if region and metadata.get('region') != region:
        raise QueryError('region_mismatch', '本地索引地区与请求不符。')
    result = dict(region=metadata.get('region'), data_date=metadata.get('data_date'))
    if args.command == 'validate':
        return dict(result, counts=validate_index(directory), index_format=metadata['index_format'])
    if args.command in ('index', 'info'):
        return dict(result, directory=str(database_path(directory).parent), database=str(database_path(directory)),
                    index_format=metadata['index_format'], counts=metadata['counts'])
    if args.command in ('station', 'line'):
        if not 1 <= args.limit <= 100:
            raise ValueError('limit 应为 1 至 100。')
        records = store.station_records(args.query) if args.command == 'station' else store.lines()
        found = search(records, args.query)
        return dict(result, total=len(found), results=found[:args.limit])
    network = Network(store)
    legs, tracks = [], []
    for index, leg in enumerate(spec['legs']):
        try:
            summary, items = network.leg(leg, with_meta=bool(args.output))
        except QueryError as error:
            error.details['leg'] = index + 1
            raise
        summary['distance_m'] = round(sum(distance(a, b) for item in items
                                          for a, b in zip(item['coords'], item['coords'][1:])), 1)
        summary['way_count'] = len(summary['path'])
        if not args.details:
            del summary['path']
        legs.append(summary)
        if args.output:
            tracks.extend(dict(item, leg=index) for item in items)
    if args.output:
        write_kml(args.output, legs, tracks, spec.get('title', '轨道行程'))
    warnings = ['基于 OSM 轨道和站点偏移推算，未核实车次、站台或调度。']
    for leg in legs:
        for station in leg['stations']:
            if 'nearest_way_id' in station:
                warnings.append(f"{station['name']} 按全程里程和站点偏移综合选轨，"
                                f"已从 w{station['nearest_way_id']} 改用 w{station['way_id']}。")
    return dict(result, legs=legs, distance_m=round(sum(x['distance_m'] for x in legs), 1),
                output=str(args.output) if args.output else None, estimated=True,
                warnings=warnings)


def main():
    # argparse 会把负纬度的坐标串当作选项，合并为 --from=-33.8,151.2。
    argv = []
    for arg in sys.argv[1:]:
        if argv and argv[-1] in ('--from', '--to', '--via') and arg.startswith('-') and ',' in arg:
            argv[-1] += '=' + arg
        else:
            argv.append(arg)
    args = parser().parse_args(argv)
    try:
        result = dict(ok=True, **run(args))
    except QueryError as error:
        result = dict(ok=False, code=error.code, error=str(error), **error.details)
    except (ValueError, OSError, RuntimeError, ImportError, EOFError, sqlite3.Error,
            ElementTree.ParseError, subprocess.CalledProcessError) as error:
        result = dict(ok=False, code='error', error=str(error))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
