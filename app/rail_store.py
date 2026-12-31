"""网页与 CLI 共用的只读查询。所有缓存均按数据库实例隔离且限制容量。"""
from contextlib import AbstractContextManager
from functools import lru_cache
import json
import math
import zlib

if __package__:
    from .index_store import connect, metadata_from
    from .nearby import NearbyIndex
    from .osm_names import display, lookup
    from .stations import StationIndex
else:
    from index_store import connect, metadata_from
    from nearby import NearbyIndex
    from osm_names import display, lookup
    from stations import StationIndex


class Lookup:
    """仅支持点查，避免在已有算法中意外遍历全表。"""
    def __init__(self, get):
        self._get = get

    def __getitem__(self, key):
        try:
            return self._get(key)
        except OverflowError:
            raise KeyError(key) from None

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key):
        return self.get(key) is not None


def boxes(lat, lon, radius):
    dy = radius / 111195
    dx = dy / max(math.cos(math.radians(lat)), 1e-6)
    for shift in (0, -360, 360):
        left, right = lon + shift - dx, lon + shift + dx
        if left <= 180 and right >= -180:
            yield lat - dy, left, lat + dy, right


class RailStore(AbstractContextManager):
    def __init__(self, directory):
        self.db = connect(directory)
        try:
            self.info = metadata_from(self.db)
        except BaseException:
            self.db.close()
            raise
        self.node = lru_cache(32768)(self._node)
        self.way = lru_cache(4096)(self._way)
        self.coords = Lookup(lambda n: self.node(n)[0])
        self.node_ways = Lookup(lambda n: self.node(n)[1])
        self.ways = Lookup(lambda wid: self.way(wid)[0])
        self.metadata = Lookup(lambda wid: self.way(wid)[1])
        self.relations = Lookup(lru_cache(128)(self._relation))
        self.nearby = RailNearby(self)

    def close(self):
        self.db.close()

    def __exit__(self, *args):
        self.close()

    def one(self, sql, *args):
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise KeyError(args)
        return row

    def _node(self, nid):
        lat, lon, ways = self.one('SELECT lat_e7,lon_e7,ways FROM nodes WHERE id=?', nid)
        return (lat / 1e7, lon / 1e7), ([ways] if isinstance(ways, int) else json.loads(ways))

    def _way(self, wid):
        raw, meta, segments = self.one('SELECT nodes,meta,segments FROM ways WHERE id=?', wid)
        nodes = json.loads(raw)
        return nodes, dict(json.loads(zlib.decompress(meta)), nodes=nodes), json.loads(segments)

    def _relation(self, rid):
        tags, members = self.one('SELECT tags,members FROM relations WHERE id=?', rid)
        return dict(id=rid, tags=json.loads(tags), members=json.loads(zlib.decompress(members)))

    def parents(self, key):
        return [row[0] for row in self.db.execute('SELECT parent FROM parents WHERE kind=? AND child=?', key)]

    def station_record(self, kind, ref, raw, lang=None):
        feature = json.loads(raw)
        if not feature.get('name') or not feature.get('rail'):
            return None
        record = dict(id=f'{kind}{ref}', name=feature['name'], point=feature['coords'],
                      stop_area=feature.get('stop_area'), station=bool(feature.get('station_node')),
                      stop=bool(feature.get('stop_position')))
        if lang:
            group = feature.get('name_set')
            pairs = json.loads(self.one('SELECT labels FROM name_sets WHERE id=?', group)[0]) if group else []
            record['display_name'] = display(pairs, lang, record['name'])
        return record

    def station_records(self, query, exact=False, lang=None):
        key = query.strip().casefold()
        sql = 'SELECT kind,ref,feature FROM stations WHERE '
        sql += 'folded=?' if exact else 'instr(folded,?)>0'
        params = [key]
        if key[:1] in ('n', 'w', 'r') and key[1:].isascii() and key[1:].isdigit() and len(key) <= 19:
            sql += ' OR (kind=? AND ref=?)'
            params.extend((key[0], int(key[1:])))
        for row in self.db.execute(sql + ' ORDER BY id', params):
            record = self.station_record(*row, lang=lang)
            if record:
                yield record

    def name_hits(self, scope, query, exact=False, lang=None):
        if not self.info.get('name_index'):
            return []
        hits = []
        for ident, pairs, score, info in lookup(self.db, scope, query, exact):
            if scope == 'station':
                row = self.one('SELECT kind,ref,feature FROM stations WHERE id=?', ident)
                record = self.station_record(*row)
                if not record:
                    continue
            elif scope == 'line':
                tags = self.nearby.relation_tags(ident)
                record = self.line_record(ident, tags)
            else:
                record = {'id': ident}
            if lang and scope != 'way':
                record['display_name'] = display(pairs, lang, record['name'])
            hits.append((score, dict(record, **info)))
        hits.sort(key=lambda h: (h[0], not h[1].get('station'), h[1].get('name', ''), h[1]['id']))
        if exact and hits:
            # 同级候选只按匹配质量筛选，保留不同站点供消歧。
            hits = [h for h in hits if h[0] == hits[0][0]]
        return [record for _, record in hits]

    @staticmethod
    def line_record(rid, tags):
        return {'id': rid, 'name': tags.get('name') or tags.get('ref') or str(rid),
                'from': tags.get('from'), 'to': tags.get('to'), 'ref': tags.get('ref')}

    def lines(self, exact=None, field=None):
        for rid, raw in self.db.execute('SELECT id,tags FROM relations'):
            tags = json.loads(raw)
            if exact is not None:
                # 搜索列表的显示名可能回退到关系 ID，匹配时只检查原始标签。
                values = (tags.get(field),) if field else (tags.get('name'), tags.get('ref'))
                if exact not in values:
                    continue
            if tags.get('type') in ('route', 'route_master', 'railway'):
                yield self.line_record(rid, tags)

    def named_ways(self, name, field=None):
        if field == 'ref':
            return {row[0] for row in self.db.execute('SELECT id FROM ways WHERE ref=?', (name,))}
        if field == 'name':
            return {row[0] for row in self.db.execute('SELECT id FROM ways WHERE name=?', (name,))}
        return {row[0] for row in self.db.execute('SELECT id FROM ways WHERE name=? OR ref=?', (name, name))}

    def visible(self, south, west, north, east, limit=500):
        if __package__:
            from .station_map import StationMap
        else:
            from station_map import StationMap
        rows = self.db.execute("""SELECT station FROM map_bounds JOIN map_points USING(id)
            WHERE north>=? AND east>=? AND south<=? AND west<=?""", (south, west, north, east))
        # SQLite R-Tree 向外舍入到单精度，最终仍用原始坐标过滤。
        found = [s for s in (json.loads(row[0]) for row in rows)
                 if south <= s['lat'] <= north and west <= s['lon'] <= east]
        return StationMap.rank(found, south, west, north, east, limit)


class RailNearby(NearbyIndex):
    def __init__(self, store):
        self.store = store
        self.ways, self.coords = store.ways, store.coords
        self.metadata, self.relations = store.metadata, store.relations
        self.parents = Lookup(lru_cache(2048)(store.parents))
        self.relation_tags = lru_cache(1024)(self._relation_tags)

    def _relation_tags(self, rid):
        # 配色不需要解压关系的全部成员。缓存跟随当前 SQLite 快照。
        row = self.store.db.execute('SELECT tags FROM relations WHERE id=?', (rid,)).fetchone()
        return json.loads(row[0]) if row else {}

    def candidates(self, lat, lon, radius):
        seen = set()
        for box in boxes(lat, lon, radius):
            for wid, in self.store.db.execute("""SELECT id FROM way_bounds
                    WHERE north>=? AND east>=? AND south<=? AND west<=?""", box):
                if wid not in seen:
                    seen.add(wid)
                    yield wid


class RailStations(StationIndex):
    def __init__(self, store):
        self.store = store
        self.ways = store.ways
        self.features = Lookup(self.feature)

    def feature(self, key):
        return json.loads(self.store.one('SELECT feature FROM stations WHERE kind=? AND ref=?', *key)[0])

    def related(self, wid):
        rows = self.store.db.execute("""SELECT members FROM way_routes JOIN stops USING(route)
                                        WHERE way=?""", (wid,))
        return {tuple(key) for raw, in rows for key in json.loads(raw)}

    def candidates(self, point, radius):
        for box in boxes(*point, radius * 1.01):
            rows = self.store.db.execute("""SELECT kind,ref,feature FROM station_bounds JOIN stations USING(id)
                WHERE north>=? AND east>=? AND south<=? AND west<=? ORDER BY stations.id""", box)
            for kind, ref, raw in rows:
                yield (kind, ref), json.loads(raw)
