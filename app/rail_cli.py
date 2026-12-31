"""Rail Explorer 命令行。标准输出只写 JSON，进度与诊断写入标准错误。"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from xml.etree import ElementTree

if __package__:
    from . import data_manager as dm
    from .index_store import database_path, read_metadata, resolve_index, validate_index
    from .routing import Network, QueryError, find_names
    from .rail_store import RailStore
    from .route_report import report, geojson, gpx
else:
    import data_manager as dm
    from index_store import database_path, read_metadata, resolve_index, validate_index
    from routing import Network, QueryError, find_names
    from rail_store import RailStore
    from route_report import report, geojson, gpx

HERE = Path(__file__).resolve().parent
REGIONS = ('china', 'japan')


def parser():
    cli = argparse.ArgumentParser(prog='rail', description='本地铁路轨迹草案与 KML 导出（默认 JSON）')
    cli.add_argument('--offline', action='store_true', help='禁止联网')
    commands = cli.add_subparsers(dest='command', required=True)

    data = commands.add_parser('data', help='管理默认缓存中的预构建 SQLite 数据库')
    data.add_argument('--offline', action='store_true', default=argparse.SUPPRESS, help='禁止联网')
    actions = data.add_subparsers(dest='action', required=True)
    for action in ('list', 'check', 'install', 'update', 'rollback', 'remove', 'clean'):
        sub = actions.add_parser(action)
        if action not in ('list', 'check'):
            sub.add_argument('region', type=dm.region_name, nargs='?' if action in ('update', 'clean') else None)
        if action == 'update':
            sub.add_argument('--all', action='store_true')
        sub.add_argument('--offline', action='store_true', default=argparse.SUPPRESS, help='禁止联网')
        sub.add_argument('--json', action='store_true')

    def command(name, help_text):
        p = commands.add_parser(name, help=help_text)
        data = p.add_mutually_exclusive_group()
        data.add_argument('--data-dir', type=Path, help='数据目录，默认 RAIL_DATA_DIR 或 ~/.cache/rail-explorer')
        if name != 'index':
            data.add_argument('--db', type=Path, help='指定单个只读 SQLite 文件')
        p.add_argument('--region', type=dm.region_name, help='未显式指定目录时按地区隔离')
        p.add_argument('--offline', action='store_true', default=argparse.SUPPRESS, help='禁止联网')
        p.add_argument('--json', action='store_true', help='明确使用默认 JSON 格式')
        if name in ('station', 'line', 'nearby', 'route', 'build', 'batch'):
            p.add_argument('--lang', help='首选显示语言，如 en、ja、zh-Hant。搜索始终匹配所有已收录名称')
        return p

    preview = commands.add_parser('preview', help='从 KML 和 OpenStreetMap 底图生成 PNG，无需铁路数据库')
    preview.add_argument('file', type=Path)
    preview.add_argument('-o', '--output', type=Path, required=True, help='新的 PNG 文件')
    preview.add_argument('--offline', action='store_true', default=argparse.SUPPRESS, help='离线模式不支持 PNG 预览')
    preview.add_argument('--size', help='输出像素 宽x高，默认按轨迹自动选择')
    preview.add_argument('--json', action='store_true')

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
    selector = '线路名、ref、r<关系ID> 或 w<轨道ID>（如 r9405634、w845559692）'
    group.add_argument('--line', help='仅限指定轨道集合。' + selector)
    group.add_argument('--relation-id', type=int, help='关系数字 ID，与 --line r<关系ID> 等价')
    modes = ['rail', 'subway', 'light_rail', 'monorail']
    route.add_argument('--mode', choices=modes)
    route.add_argument('--prefer-line', action='append', help='偏好，可重复。' + selector)
    route.add_argument('--avoid-line', action='append', help='排除，可重复。' + selector)
    route.add_argument('--prefer-highspeed', action='store_true', help='偏好标注为高速的轨道')
    route.add_argument('--avoid-service', action='store_true', help='排除所有带 service 标签的轨道')
    nearby = command('nearby', '按距离列出附近轨道')
    nearby.add_argument('--point', required=True, help=point_help)
    nearby.add_argument('--mode', choices=modes)
    nearby.add_argument('--radius', type=int, default=200, help='米，默认 200，最大 5000')
    nearby.add_argument('--limit', type=int, default=20)
    nearby.add_argument('--avoid-service', action='store_true', help='隐藏带 service 标签的轨道')
    batch = command('batch', '逐行预览 JSONL 行程，共用同一本地数据库')
    batch.add_argument('--input', default='-', help='JSONL 文件，默认从标准输入读取')
    build = command('build', '读取多段行程 JSON')
    build.add_argument('file', help='JSON 文件路径或 -（标准输入）')
    for p in (route, build):
        p.add_argument('--preview', type=Path, help='同时生成 PNG，将按可见范围请求 OpenStreetMap 瓦片')
        p.add_argument('--size', help='预览图像素 宽x高，需搭配 --preview')
        p.add_argument('-o', '--output', type=Path, help='写入新的 .kml、.gpx 或 .geojson 文件')
    for p in (route, build, batch):
        level = p.add_mutually_exclusive_group()
        level.add_argument('--summary', action='store_true', help='精简输出，不列出各站投影')
        p.add_argument('--diagnostics', action='store_true', help='添加候选、搜索状态、耗时及内存')
        level.add_argument('--details', action='store_true', help='返回具体 way_id 和保留区间')
    return cli


def specification(args):
    if args.command == 'route':
        leg = {'from': args.origin, 'to': args.to, 'via': args.via}
        for field in ('line', 'relation_id', 'mode', 'prefer_line', 'avoid_line',
                      'prefer_highspeed', 'avoid_service'):
            if getattr(args, field) is not None:
                leg[field] = getattr(args, field)
        return {'legs': [leg]}
    if args.command != 'build':
        return {}
    raw = sys.stdin.read() if args.file == '-' else Path(args.file).read_text(encoding='utf-8')
    return validate_spec(json.loads(raw), args.region)


def validate_spec(spec, region):
    if not isinstance(spec, dict) or set(spec) - {'region', 'legs', 'title'}:
        raise ValueError('行程仅接受 region、legs、title。')
    if not isinstance(spec.get('legs'), list) or not 1 <= len(spec['legs']) <= 100:
        raise ValueError('legs 必须是包含 1 至 100 段的数组。')
    if not isinstance(spec.get('title', ''), str):
        raise ValueError('title 应为字符串。')
    if 'region' in spec:
        selected = dm.region_name(spec['region'])
        if region and region != selected:
            raise ValueError('地区与命令行不一致。')
    return spec


def kml(legs, tracks, title):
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
    return xml


def write_tracks(target, legs, tracks, title, xml=None):
    suffix = target.suffix.lower()
    if suffix == '.kml':
        content = xml or kml(legs, tracks, title)
    elif suffix == '.gpx':
        content = gpx(tracks, title)
    elif suffix == '.geojson':
        content = geojson(legs, tracks, title)
    else:
        raise ValueError('输出文件必须以 .kml、.gpx 或 .geojson 结尾。')
    # 创建成功之前不暴露半个文件，也不覆盖用户的已有轨迹。
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / 'route'
        stage.write_text(content, encoding='utf-8')
        os.link(stage, target)


def preview_module():
    if __package__:
        from . import map_preview
    else:
        import map_preview
    return map_preview


def run(args):
    if (args.command == 'preview' or getattr(args, 'preview', None)) and dm.offline(args):
        raise QueryError('preview_offline', '离线模式不支持 PNG 预览。可去掉 --preview 单独导出轨迹。')
    if args.command == 'preview':
        renderer = preview_module()
        with args.file.open('rb') as stream:
            raw = stream.read(renderer.MAX_BYTES + 1).decode('utf-8-sig')
        return renderer.render(raw, args.output, args.size)
    if getattr(args, 'size', None) and not args.preview:
        raise ValueError('--size 需要搭配 --preview。')
    if args.command == 'data':
        return dm.manage(args)
    spec = specification(args)
    region = args.region or spec.get('region')
    db_file = getattr(args, 'db', None)
    if db_file is not None and not db_file.expanduser().is_file():
        raise QueryError('missing_index', '数据库文件不存在。', database=str(db_file))
    base = db_file or args.data_dir or os.environ.get('RAIL_DATA_DIR')
    root = Path(base).expanduser() if base else dm.cache() / (region or 'custom')
    if (not base and region and region != 'custom' and not dm.offline(args)
            and args.command in ('station', 'line', 'nearby', 'route', 'build', 'batch')):
        dm.ensure(region)
    if args.command == 'index':
        if (root / 'managed.json').exists():
            raise ValueError('此目录由 rail data 管理，请用 --data-dir 指定独立建库目录。')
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
        if dm.offline(args) and source.lstrip().lower().startswith(('http:', 'https:')):
            raise ValueError('离线模式只允许本地 PBF。')
        if sys.platform == 'win32':
            raise ValueError('建索引使用 POSIX 文件锁，请使用 Linux、macOS 或 WSL。')
        subprocess.run([sys.executable, str(HERE / 'container_cli.py'), 'index', source,
                        '--region', region or 'custom'], env=dict(os.environ, RAIL_DATA_DIR=str(root.absolute())),
                       stdout=sys.stderr, check=True)
    directory = resolve_index(root)
    if not database_path(directory).is_file():
        raise QueryError('missing_index', '未找到 rail.db，请用 rail data install 地区 或 rail index。', directory=str(root))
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
                    index_format=metadata['index_format'], counts=metadata['counts'], name_index=metadata.get('name_index', 0))
    if args.command in ('station', 'line'):
        if not 1 <= args.limit <= 100:
            raise ValueError('limit 应为 1 至 100。')
        found = find_names(store, args.command, args.query, args.lang)
        return dict(result, total=len(found), results=found[:args.limit])
    if args.command == 'nearby':
        rows = Network(store, args.lang).nearby(args.point, args.radius, args.mode, args.limit, args.avoid_service)
        return dict(result, **rows)
    if args.command == 'batch':
        if args.input == '-':
            return batch_queries(sys.stdin, args, store, result)
        with open(args.input, encoding='utf-8-sig') as stream:
            return batch_queries(stream, args, store, result)
    return journey(args, store, result, spec)


def batch_queries(stream, args, store, result):
    # 每行只能预览，禁止行程数据指定文件路径或切换数据库。
    failed = False
    for number, raw in enumerate(stream, 1):
        if not raw.strip():
            continue
        try:
            spec = json.loads(raw)
            if isinstance(spec, dict) and 'from' in spec:
                spec = {'legs': [spec]}
            spec = validate_spec(spec, result['region'])
            row = dict(ok=True, **journey(args, store, result, spec))
        except QueryError as error:
            row = dict(ok=False, code=error.code, error=str(error), **error.details)
        except (ValueError, RecursionError) as error:
            row = dict(ok=False, code='error', error=str(error))
        failed |= not row['ok']
        print(json.dumps(dict(row, row=number), ensure_ascii=False), flush=True)
    return int(failed)


def journey(args, store, result, spec):
    start = time.perf_counter()
    output = getattr(args, 'output', None)
    preview = getattr(args, 'preview', None)
    want_kml = bool(preview or (output and output.suffix.lower() == '.kml'))
    network = Network(store, args.lang)
    legs, tracks = [], []
    for index, leg in enumerate(spec['legs']):
        try:
            summary, items = network.leg(leg, with_meta=want_kml,
                                         diagnostics=args.diagnostics)
        except QueryError as error:
            error.details['leg'] = index + 1
            raise
        report(summary, items, network.planner, args.details, args.lang)
        if not args.details:
            del summary['path']
        legs.append(summary)
        if output or preview:
            tracks.extend(dict(item, leg=index) for item in items)
    title = spec.get('title', '轨道行程')
    xml = kml(legs, tracks, title) if preview else None
    if output:
        write_tracks(output, legs, tracks, title, xml)
    if preview:
        names = {row.get('display_name') or row['name'] for leg in legs for row in leg['lines']}
        caption = names.pop() if len(names) == 1 else None
        try:
            details = preview_module().render(xml, preview, args.size, caption,
                                              sum(leg['distance_m'] for leg in legs))
        except dm.ERRORS + (ImportError, ElementTree.ParseError) as error:
            raise QueryError('preview_failed', f'PNG 预览失败：{error}',
                             output=str(output) if output else None) from error
        result = dict(result, preview=details)
    warnings = ['基于 OSM 轨道和站点偏移推算，未核实车次、站台或调度。']
    for i, leg in enumerate(legs, 1):
        if leg['checks']['alerts']:
            warnings.append(f"第 {i} 段请核查 " + ', '.join(leg['checks']['alerts']))
        for offset in leg['checks']['large_offsets']:
            warnings.append(f"第 {i} 段第 {offset['index']} 个点 {offset['name']} 距选用轨道 "
                            f"w{offset['way_id']} 有 {offset['offset_m']} 米，请核对。")
        for station in leg['stations']:
            if 'nearest_way_id' in station:
                warnings.append(f"{station['name']} 按全程里程和站点偏移综合选轨，"
                                f"已从 w{station['nearest_way_id']} 改用 w{station['way_id']}。")
        if args.summary:
            del leg['stations']
    if args.diagnostics:
        peak = None
        try:
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            peak = round(peak / (1048576 if sys.platform == 'darwin' else 1024), 2)
        except ImportError:
            pass
        result = dict(result, diagnostics=dict(elapsed_ms=round((time.perf_counter() - start) * 1000, 2),
                                               process_peak_mib=peak))
    return dict(result, legs=legs, distance_m=round(sum(x['distance_m'] for x in legs), 1),
                output=str(output) if output else None, estimated=True,
                warnings=warnings)


def main():
    # argparse 会把负纬度的坐标串当作选项，合并为 --from=-33.8,151.2。
    argv = []
    for arg in sys.argv[1:]:
        if argv and argv[-1] in ('--from', '--to', '--via', '--point') and arg.startswith('-') and ',' in arg:
            argv[-1] += '=' + arg
        else:
            argv.append(arg)
    args = parser().parse_args(argv)
    try:
        response = run(args)
        if args.command == 'batch':
            return response
        result = dict(ok=True, **response)
    except QueryError as error:
        result = dict(ok=False, code=error.code, error=str(error), **error.details)
    except dm.ERRORS + (ImportError, ElementTree.ParseError, subprocess.CalledProcessError) as error:
        result = dict(ok=False, code='error', error=str(error))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
