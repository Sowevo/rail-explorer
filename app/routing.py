"""从站点构造轨迹草案。按 OSM 共享节点寻路，不推断真实列车交路。"""

import heapq
import itertools
import math
import pickle
from collections import defaultdict

if __package__:
    from .connection import ConnectionPlanner
    from .nearby import NearbyIndex
    from .stations import distance
else:
    from connection import ConnectionPlanner
    from nearby import NearbyIndex
    from stations import distance


class QueryError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def load(root, name):
    # 仅用于本地可信索引，与网页使用相同的格式。
    with (root / (name + '.pkl')).open('rb') as stream:
        return pickle.load(stream)


def stations(root):
    for (kind, ref), feature in load(root, 'stations')['features'].items():
        if feature.get('name') and feature.get('rail'):
            yield dict(id=f'{kind}{ref}', name=feature['name'], point=feature['coords'],
                       stop_area=feature.get('stop_area'), station=bool(feature.get('station_node')),
                       stop=bool(feature.get('stop_position')))


def search(records, query):
    key = query.strip().casefold()
    if not key:
        raise ValueError('请输入名称。')
    return sorted((r for r in records if key in r['name'].casefold() or key == str(r['id'])
                   or key == (r.get('ref') or '').casefold()),
                  key=lambda r: (r['name'].casefold() != key, not r.get('station'), r['name'], r['id']))


def resolve_station(records, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('站点必须为站名或要素 ID。')
    key = value.strip().casefold()
    for r in records:
        if key == r['id']:
            return r
    candidates = [r for r in search(records, key) if r['name'].casefold() == key]
    if not candidates:
        raise QueryError('station_not_found', f'找不到车站：{value}', candidates=search(records, key)[:10])
    # 同一 stop_area 内优先使用车站中心，不凭同名合并不同车站。
    groups = {}
    for record in candidates:
        groups.setdefault(record['stop_area'] or record['id'], record)
    if len(groups) > 1:
        raise QueryError('ambiguous_station', f'请用站点 ID 指定：{value}',
                         candidates=list(groups.values())[:20])
    return next(iter(groups.values()))


def lines(relations):
    for rid, relation in relations.items():
        tags = relation['tags']
        if tags.get('type') in ('route', 'route_master', 'railway'):
            yield {'id': rid, 'name': tags.get('name') or tags.get('ref') or str(rid),
                   'from': tags.get('from'), 'to': tags.get('to'), 'ref': tags.get('ref')}


class Network:
    def __init__(self, root):
        self.planner = ConnectionPlanner(load(root, 'way_to_nodes'), load(root, 'node_coords'),
                                         load(root, 'way_to_meta'), load(root, 'node_to_ways'))
        self.index = NearbyIndex(self.planner.ways, self.planner.coords,
                                 self.planner.metadata, load(root, 'relations'))
        self.stations = list(stations(root))

    def constraint(self, leg):
        line, rid = leg.get('line'), leg.get('relation_id')
        if 'relation_id' in leg:
            if type(rid) is not int or rid not in self.index.relations or 'line' in leg:
                raise ValueError('请指定有效的 relation_id，不能与 line 同用。')
            return set(self.index.relation_way_ids(rid))
        if 'line' not in leg:
            return None
        if not isinstance(line, str) or not line.strip():
            raise ValueError('线路名不能为空。')
        matches = [r for r in lines(self.index.relations) if line in (r['name'], r['ref'])]
        if len(matches) > 1:
            raise QueryError('ambiguous_line', '请用 relation_id 指定线路。', candidates=matches[:20])
        if matches:
            return set(self.index.relation_way_ids(matches[0]['id']))
        ways = {wid for wid, meta in self.index.metadata.items() if line in (meta.get('name'), meta.get('ref'))}
        if not ways:
            raise QueryError('line_not_found', f'找不到线路：{line}')
        return ways

    def leg(self, leg):
        if not isinstance(leg, dict) or set(leg) - {'from', 'to', 'via', 'line', 'relation_id', 'mode'}:
            raise ValueError('行程段格式错误或包含未知字段。')
        via = leg.get('via', [])
        if not isinstance(via, list) or len(via) > 50:
            raise ValueError('via 应为最多 50 个站点的数组。')
        stops = [resolve_station(self.stations, v).copy() for v in [leg.get('from'), *via, leg.get('to')]]
        mode = leg.get('mode')
        if mode not in (None, 'rail', 'subway', 'light_rail', 'monorail'):
            raise ValueError('未知轨道类型。')
        allowed = self.constraint(leg)
        graph = LegGraph(self.planner, self.index, allowed, mode)
        anchors = [graph.anchor(s) for s in stops]
        path = []
        for start, end in itertools.pairwise(anchors):
            path.extend(graph.shortest(start, end))
        items = []
        for item in path:
            wid = item['way_id']
            items.append(dict(coords=self.planner.line(item), meta=self.index.track_meta(wid)))
        return {'name': ' → '.join(s['name'] for s in stops), 'mode': graph.mode, 'path': path, 'stations': stops}, items


class LegGraph:
    """仅展开搜索经过的 way。站点投影临时拆分边，不修改索引或连接邻近平行线。"""
    def __init__(self, planner, index, allowed, mode):
        self.index = index
        self.p = planner
        self.allowed = allowed
        self.mode = mode
        self.splits = defaultdict(dict)
        self.edges = defaultdict(list)
        self.expanded = set()
        self.points = {}

    def accepts(self, wid):
        if self.allowed is not None and wid not in self.allowed:
            return False
        tags = self.p.metadata[wid]['tags']
        return (not self.mode or tags.get('railway') == self.mode) and tags.get('service') not in (
            'yard', 'siding', 'spur', 'crossover')

    def anchor(self, station):
        point = station['point']
        # 只在车站附近筛选符合本段约束的轨道，不受网页查询结果数量限制。
        best = None
        for wid in self.index.candidates(*point, 500):
            if not self.accepts(wid):
                continue
            metres, projected, pos = self.p.projection(self.p.raw(wid), point)
            if metres <= 500 and (best is None or (metres, wid) < best[:2]):
                best = metres, wid, pos, projected
        if best is None:
            raise QueryError('no_track', f"{station['name']} 周围 500 米内没有符合约束的轨道。")
        metres, wid, pos, projected = best
        station.update(way_id=wid, offset_m=round(metres, 1))
        if not self.mode:
            self.mode = self.p.metadata[wid]['tags'].get('railway')
        if abs(pos - round(pos)) < 1e-9:
            return self.p.ways[wid][round(pos)]
        key = (wid, pos)
        self.points[key] = projected
        self.splits[wid][pos] = key
        return key

    def point(self, vertex):
        return self.points[vertex] if isinstance(vertex, tuple) else self.p.coords[vertex]

    def expand(self, wid):
        if wid in self.expanded or not self.accepts(wid):
            return
        self.expanded.add(wid)
        direction = self.p.metadata[wid]['tags'].get('oneway')
        positions = sorted([*enumerate(self.p.ways[wid]), *self.splits[wid].items()])
        for (a, u), (b, v) in itertools.pairwise(positions):
            if any(type(n) is int and n not in self.p.coords for n in (u, v)):
                continue
            length = distance(self.point(u), self.point(v))
            if direction != '-1':
                self.edges[u].append((v, length, wid, a, b))
            if direction not in ('yes', '1', 'true'):
                self.edges[v].append((u, length, wid, b, a))

    def shortest(self, start, goal):
        if start == goal:
            raise QueryError('same_point', '相邻站点投影重合，请核对站点与线路。')
        serial = itertools.count()
        queue = [(0, next(serial), 0, start)]
        costs, previous = {start: 0}, {}
        while queue:
            _, _, cost, u = heapq.heappop(queue)
            if cost != costs[u]:
                continue
            if u == goal:
                break
            if len(costs) > 500000:
                raise QueryError('search_limit', '搜索超过 50 万节点，请指定线路或途经站。')
            for wid in ([u[0]] if isinstance(u, tuple) else sorted(self.p.node_ways.get(u, ()))):
                self.expand(wid)
            for v, length, wid, a, b in self.edges[u]:
                new = cost + length
                if new < costs.get(v, math.inf):
                    costs[v] = new
                    previous[v] = u, wid, a, b
                    score = new + distance(self.point(v), self.point(goal))
                    heapq.heappush(queue, (score, next(serial), new, v))
        else:
            raise QueryError('no_path', '选定轨道之间没有找到连通路径，请检查方向、线路或拆分换乘。')
        reverse = []
        while goal != start:
            goal, wid, a, b = previous[goal]
            if reverse and reverse[-1]['way_id'] == wid and reverse[-1]['span'][0] == b:
                reverse[-1]['span'][0] = a
            else:
                reverse.append({'way_id': wid, 'span': [a, b]})
        return reverse[::-1]
