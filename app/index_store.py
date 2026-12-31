"""单个 rail.db 是一代只读快照。建库和查询都不需要外部数据库服务。"""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import zlib
from uuid import uuid4

if __package__:
    from .osm_names import NameIndex
    from .stations import distance
else:
    from osm_names import NameIndex
    from stations import distance

INDEX_FORMAT = 2
DATABASE = 'rail.db'

SCHEMA = """
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE nodes (id INTEGER PRIMARY KEY, lat_e7 INTEGER NOT NULL, lon_e7 INTEGER NOT NULL, ways BLOB NOT NULL);
CREATE TABLE ways (id INTEGER PRIMARY KEY, name TEXT, ref TEXT, nodes TEXT NOT NULL,
                   meta BLOB NOT NULL, segments TEXT NOT NULL);
CREATE VIRTUAL TABLE way_bounds USING rtree(id, south, north, west, east);
CREATE TABLE relations (id INTEGER PRIMARY KEY, tags TEXT NOT NULL, members BLOB NOT NULL);
CREATE TABLE parents (kind TEXT, child INTEGER, parent INTEGER, PRIMARY KEY(kind,child,parent)) WITHOUT ROWID;
CREATE TABLE stations (id INTEGER PRIMARY KEY, kind TEXT, ref INTEGER, folded TEXT, feature TEXT,
                       UNIQUE(kind,ref));
CREATE VIRTUAL TABLE station_bounds USING rtree(id, south, north, west, east);
CREATE TABLE stops (route INTEGER PRIMARY KEY, members TEXT);
CREATE TABLE way_routes (way INTEGER, route INTEGER, PRIMARY KEY(way,route)) WITHOUT ROWID;
CREATE TABLE map_points (id INTEGER PRIMARY KEY, station TEXT);
CREATE VIRTUAL TABLE map_bounds USING rtree(id, south, north, west, east);
"""


def managed_path(root, item):
    key = item.get('sha256', '')
    if not re.fullmatch('[a-f0-9]{64}', key):
        raise ValueError('无效的数据库快照 ID。')
    return root / 'managed' / (key + '.db')


def resolve_index(root):
    root = Path(root)
    if root.is_file():
        return root
    if (root / 'current').exists():
        return (root / 'current').resolve()
    marker = root / 'managed.json'
    if marker.is_file() and not (root / DATABASE).exists():
        state = json.loads(marker.read_text(encoding='utf-8'))
        return managed_path(root, state['current'])
    return root


def database_path(directory):
    path = Path(directory)
    return path if path.is_file() else path / DATABASE


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def connect(directory):
    path = database_path(directory).resolve()
    if not path.is_file():
        raise FileNotFoundError(f'未找到 {path}，请从 PBF 重新建库。')
    # 服务的所有线程固定使用同一代文件，即使 current 被原子替换也不混读。
    db = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True,
                         check_same_thread=False, cached_statements=0)
    try:
        db.execute('PRAGMA trusted_schema=OFF')
        if db.execute('PRAGMA user_version').fetchone()[0] != INDEX_FORMAT:
            raise ValueError('索引格式不兼容，请重新生成。')
        return db
    except BaseException:
        db.close()
        raise


def metadata_from(db):
    data = {key: json.loads(value) for key, value in db.execute('SELECT key,value FROM metadata')}
    if data.get('index_format') != INDEX_FORMAT or not data.get('dataset_version'):
        raise ValueError('索引格式不兼容，请重新生成。')
    return data


def read_metadata(directory):
    if not database_path(directory).is_file():
        return {}
    with closing(connect(directory)) as db:
        return metadata_from(db)


def validate_index(directory):
    with closing(connect(directory)) as db:
        data = metadata_from(db)
        if data.get('name_index'):
            groups = db.execute('SELECT count(*) FROM name_sets').fetchone()[0]
            if groups != data.get('name_groups') or (groups and not db.execute(
                    'SELECT 1 FROM name_keys LIMIT 1').fetchone()):
                raise ValueError('名称索引为空或记录数不符。')
        if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
            raise ValueError('SQLite 完整性检查未通过。')
        counts = {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                  for table in ('ways', 'nodes', 'relations', 'stations', 'map_points')}
        if not counts['ways'] or not counts['nodes'] or counts != data.get('counts'):
            raise ValueError('铁路索引为空或记录数不符。')
        for spatial, table in [('way_bounds', 'ways'), ('station_bounds', 'stations'), ('map_bounds', 'map_points')]:
            if db.execute(f'SELECT count(*) FROM {spatial}').fetchone()[0] != counts[table]:
                raise ValueError(f'空间索引不完整：{spatial}')
        return counts


def segments(nodes, coords, memberships, stops):
    """只压缩无分支形状点，累计原始折线距离。保留重复节点、站点与端点。"""
    repeated = {n for n, count in Counter(nodes).items() if count > 1}
    start, length = 0, 0.0
    for i in range(1, len(nodes)):
        n = nodes[i]
        length += distance(coords[nodes[i-1]], coords[n])
        if i == len(nodes)-1 or len(memberships[n]) > 1 or n in repeated or n in stops:
            yield start, i, length
            start, length = i, 0.0


def populate(db, way_to_nodes, node_coords, node_to_ways, way_to_meta, relations, stations, metadata):
    if __package__:
        from .station_map import StationMap
    else:
        from station_map import StationMap
    if not way_to_nodes or not node_coords:
        raise ValueError('没有找到可用铁路，保留原索引。')
    db.executescript(SCHEMA)
    db.execute(f'PRAGMA user_version={INDEX_FORMAT}')
    db.executemany('INSERT INTO nodes VALUES (?,?,?,?)',
                   ((n, round(lat * 1e7), round(lon * 1e7),
                     next(iter(node_to_ways[n])) if len(node_to_ways[n]) == 1 else encode(sorted(node_to_ways[n])))
                    for n, (lat, lon) in node_coords.items()))
    names = NameIndex()
    features = stations['features']
    stops = {ref for (kind, ref) in features if kind == 'n'}
    for wid, nodes in way_to_nodes.items():
        if len(nodes) < 2 or any(n not in node_coords for n in nodes):
            raise ValueError(f'轨道 {wid} 缺少完整节点。')
        meta = way_to_meta[wid].copy()
        meta.pop('nodes', None)
        names.add('way', wid, meta.get('tags', {}), meta.get('name'))
        parts = list(segments(nodes, node_coords, node_to_ways, stops))
        db.execute('INSERT INTO ways VALUES (?,?,?,?,?,?)',
                   (wid, meta.get('name'), meta.get('ref'), encode(nodes),
                    zlib.compress(encode(meta).encode(), 1), encode(parts)))
        lat, lon = zip(*(node_coords[n] for n in nodes))
        db.execute('INSERT INTO way_bounds VALUES (?,?,?,?,?)', (wid, min(lat), max(lat), min(lon), max(lon)))
    for rid, relation in relations.items():
        if relation['tags'].get('type') in ('route', 'route_master', 'railway'):
            names.add('line', rid, relation['tags'])
        db.execute('INSERT INTO relations VALUES (?,?,?)',
                   (rid, encode(relation['tags']), zlib.compress(encode(relation['members']).encode(), 3)))
        db.executemany('INSERT OR IGNORE INTO parents VALUES (?,?,?)',
                       ((m['type'], m['ref'], rid) for m in relation['members'] if
                        (m['type'] == 'w' and m['ref'] in way_to_nodes) or
                        (m['type'] == 'r' and m['ref'] in relations)))
    for i, ((kind, ref), feature) in enumerate(features.items(), 1):
        feature = feature.copy()
        tags = feature.pop('name_tags', {})
        area = feature.pop('area_names', {})
        group = names.add('station', i, tags, feature['name'], area)
        if group:
            feature['name_set'] = group
        lat, lon = feature['coords']
        db.execute('INSERT INTO stations VALUES (?,?,?,?,?)',
                   (i, kind, ref, feature['name'].casefold(), encode(feature)))
        db.execute('INSERT INTO station_bounds VALUES (?,?,?,?,?)', (i, lat, lat, lon, lon))
    for rid, route in stations['routes'].items():
        db.execute('INSERT INTO stops VALUES (?,?)', (rid, encode(route['stops'])))
        db.executemany('INSERT OR IGNORE INTO way_routes VALUES (?,?)', ((wid, rid) for wid in route['ways']))
    points = StationMap(features, relations).stations
    for i, station in enumerate(points.values(), 1):
        lat, lon = station['lat'], station['lon']
        db.execute('INSERT INTO map_points VALUES (?,?)', (i, encode(station)))
        db.execute('INSERT INTO map_bounds VALUES (?,?,?,?,?)', (i, lat, lat, lon, lon))
    db.execute('CREATE INDEX station_name ON stations(folded)')
    db.execute('CREATE INDEX way_name ON ways(name) WHERE name IS NOT NULL')
    db.execute('CREATE INDEX way_ref ON ways(ref) WHERE ref IS NOT NULL')
    south, north, west, east = db.execute(
        'SELECT min(lat_e7)/1e7,max(lat_e7)/1e7,min(lon_e7)/1e7,max(lon_e7)/1e7 FROM nodes'
    ).fetchone()
    counts = dict(nodes=len(node_coords), ways=len(way_to_nodes), relations=len(relations),
                  stations=len(features), map_points=len(points))
    names.write(db)
    info = dict(metadata, name_index=1, name_groups=len(names.groups), index_format=INDEX_FORMAT, counts=counts, dataset_version=uuid4().hex,
                map_bounds=[[south, west], [north, east]])
    db.executemany('INSERT INTO metadata VALUES (?,?)', ((k, encode(v)) for k, v in info.items()))


def build_database(directory, *, way_to_nodes, node_coords, node_to_ways, way_to_meta,
                   relations, stations, metadata=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        path = Path(tmp) / DATABASE
        with closing(sqlite3.connect(path)) as db, db:
            populate(db, way_to_nodes, node_coords, node_to_ways, way_to_meta,
                     relations, stations, metadata or {})
        validate_index(path)
        path.replace(directory / DATABASE)
