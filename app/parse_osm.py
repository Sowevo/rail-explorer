import osmium
import json
import sqlite3
from datetime import datetime, timezone
from index_store import build_database
from tqdm import tqdm
import os
import argparse
import time
from pathlib import Path
from http.client import HTTPException
from urllib.parse import urlsplit
from pbf_download import download_pbf
from station_index import build_station_index

DATA_DIR = Path(os.environ.get('RAIL_DATA_DIR', Path(__file__).resolve().parent / 'data'))
RAILWAY_TYPES = ('rail', 'subway', 'light_rail', 'monorail')

class RailWayHandler(osmium.SimpleHandler):
    def __init__(self, pbar=None):
        super().__init__()
        self.node_to_ways = {}
        self.way_to_nodes = {}
        self.rail_node_ids = set()
        self.way_to_meta = {}
        self.way_count = 0
        self.pbar = pbar
    def way(self, w):
        if w.tags.get('railway') in RAILWAY_TYPES:
            node_ids = [n.ref for n in w.nodes]
            self.way_to_nodes[w.id] = node_ids
            for n in node_ids:
                self.node_to_ways.setdefault(n, set()).add(w.id)
                self.rail_node_ids.add(n)
            meta = {
                'id': w.id,
                'name': w.tags.get('name'),
                'ref': w.tags.get('ref'),
                'operator': w.tags.get('operator'),
                'tags': dict(w.tags),
                'nodes': node_ids
            }
            self.way_to_meta[w.id] = meta
            self.way_count += 1
        if self.pbar is not None:
            self.pbar.update(1)

class RailNodeHandler(osmium.SimpleHandler):
    def __init__(self, rail_node_ids, pbar=None):
        super().__init__()
        self.rail_node_ids = rail_node_ids
        self.node_coords = {}
        self.node_count = 0
        self.pbar = pbar
    def node(self, n):
        if n.id in self.rail_node_ids:
            self.node_coords[n.id] = (n.location.lat, n.location.lon)
            self.node_count += 1
            if self.pbar is not None:
                self.pbar.update(1)


class RailRelationHandler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.relations = {}

    def relation(self, relation):
        self.relations[relation.id] = {
            'id': relation.id, 'tags': dict(relation.tags),
            'members': [{'type': member.type, 'ref': member.ref, 'role': member.role}
                        for member in relation.members],
        }

    def related_to(self, way_ids):
        # 保留直接包含轨道的关系及其父关系，支持 route_master 和循环引用。
        parents = {}
        selected = set()
        for rid, relation in self.relations.items():
            for member in relation['members']:
                if member['type'] == 'w' and member['ref'] in way_ids:
                    selected.add(rid)
                elif member['type'] == 'r':
                    parents.setdefault(member['ref'], set()).add(rid)
        pending = list(selected)
        while pending:
            for rid in parents.get(pending.pop(), ()):
                if rid not in selected:
                    selected.add(rid)
                    pending.append(rid)
        return {rid: self.relations[rid] for rid in selected}

def build_and_save_index(pbf_path):
    started = time.monotonic()
    os.makedirs(DATA_DIR, exist_ok=True)
    with osmium.io.Reader(str(pbf_path)) as reader:
        timestamp = reader.header().get('osmosis_replication_timestamp')
    # 地图日期只取自文件头，不能用下载时间代替。
    metadata = {'region': 'custom', **json.loads(os.environ.get('RAIL_BUILD_METADATA', '{}'))}
    metadata.update(data_timestamp=timestamp or None,
                    data_date=datetime.fromisoformat(timestamp.replace('Z', '+00:00')).date().isoformat()
                    if timestamp else None,
                    generator_revision=os.environ.get('RAIL_REVISION', 'local'),
                    generated_at=datetime.now(timezone.utc).isoformat())
    print('第一遍：收集way和相关node id...')
    # 在底层只读取way并过滤轨道，避免为进度统计额外扫描整个文件。
    rail_filter = osmium.filter.TagFilter(
        *(('railway', railway_type) for railway_type in RAILWAY_TYPES)
    )
    with tqdm(desc='轨道处理', unit='way') as way_pbar:
        way_handler = RailWayHandler(pbar=way_pbar)
        with osmium.io.Reader(pbf_path, osmium.osm.WAY) as reader:
            osmium.apply(reader, rail_filter, way_handler)
    print(f'共找到铁路/地铁/轻轨/单轨way: {way_handler.way_count} 条，相关node: {len(way_handler.rail_node_ids)} 个')
    print('第二遍：收集相关node的坐标...')
    # 节点自带坐标，无需为全部OSM节点建立位置缓存；仅匹配节点进入Python。
    with tqdm(total=len(way_handler.rail_node_ids), desc='Node处理', unit='node') as node_pbar:
        node_handler = RailNodeHandler(way_handler.rail_node_ids, pbar=node_pbar)
        with osmium.io.Reader(pbf_path, osmium.osm.NODE) as reader:
            osmium.apply(reader, osmium.filter.IdFilter(way_handler.rail_node_ids), node_handler)
    print(f'共找到相关node坐标: {node_handler.node_count} 个')
    print('读取轨道所属的OSM关系...')
    relation_handler = RailRelationHandler()
    with osmium.io.Reader(pbf_path, osmium.osm.RELATION) as reader:
        osmium.apply(reader, relation_handler)
    relations = relation_handler.related_to(way_handler.way_to_nodes)
    print(f'共找到相关关系: {len(relations)} 个')
    stations = build_station_index(pbf_path, way_handler.way_to_nodes, relation_handler.relations)
    del relation_handler
    print('写入 SQLite 和 R-Tree 空间索引...', flush=True)
    build_database(DATA_DIR, way_to_nodes=way_handler.way_to_nodes,
                   node_coords=node_handler.node_coords, node_to_ways=way_handler.node_to_ways,
                   way_to_meta=way_handler.way_to_meta, relations=relations, stations=stations,
                   metadata=metadata)
    print(f'索引已保存，耗时 {time.monotonic() - started:.1f} 秒')


def prepare_index(source):
    if urlsplit(source).scheme.lower() in ('http', 'https'):
        pbf_path = download_pbf(source)
    else:
        pbf_path = Path(source).expanduser()
        if not pbf_path.is_file():
            raise FileNotFoundError(f'本地文件不存在：{pbf_path}；也可以直接传入 HTTP/HTTPS 下载链接')
    build_and_save_index(str(pbf_path))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='从本地OSM PBF文件或下载链接生成轨道索引')
    parser.add_argument('source', help='必填：本地PBF路径或HTTP/HTTPS下载链接')
    args = parser.parse_args()
    try:
        prepare_index(args.source)
    except (OSError, ValueError, RuntimeError, HTTPException, sqlite3.Error) as error:
        parser.exit(1, f'生成索引失败：{error}\n')
    except KeyboardInterrupt:
        parser.exit(130, '已中断；下载进度会保留，用同一链接重试即可续传。\n')
