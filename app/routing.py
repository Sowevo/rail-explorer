"""从站点构造轨迹草案。按 OSM 共享节点寻路，不推断真实列车交路。"""

import heapq
import itertools
import math
from collections import defaultdict

if __package__:
    from .connection import ConnectionPlanner
    from .stations import distance
else:
    from connection import ConnectionPlanner
    from stations import distance


class QueryError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def search(records, query):
    key = query.strip().casefold()
    if not key:
        raise ValueError('请输入名称。')
    return sorted((r for r in records if key in r['name'].casefold() or key == str(r['id'])
                   or key == (r.get('ref') or '').casefold()),
                  key=lambda r: (r['name'].casefold() != key, not r.get('station'), r['name'], r['id']))


def resolve_station(store, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('站点必须为站名或要素 ID。')
    key = value.strip().casefold()
    records = list(store.station_records(key, exact=True))
    for r in records:
        if key == r['id']:
            return r
    candidates = [r for r in search(records, key) if r['name'].casefold() == key]
    if not candidates:
        raise QueryError('station_not_found', f'找不到车站：{value}', candidates=search(store.station_records(key), key)[:10])
    # 同一 stop_area 内优先使用车站中心，不凭同名合并不同车站。
    groups = {}
    for record in candidates:
        groups.setdefault(record['stop_area'] or record['id'], record)
    if len(groups) > 1:
        raise QueryError('ambiguous_station', f'请用站点 ID 指定：{value}',
                         candidates=list(groups.values())[:20])
    return next(iter(groups.values()))


class Network:
    def __init__(self, store):
        self.store = store
        self.planner = ConnectionPlanner(store.ways, store.coords, store.metadata, store.node_ways)
        self.index = store.nearby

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
        matches = [r for r in self.store.lines() if line in (r['name'], r['ref'])]
        if len(matches) > 1:
            raise QueryError('ambiguous_line', '请用 relation_id 指定线路。', candidates=matches[:20])
        if matches:
            return set(self.index.relation_way_ids(matches[0]['id']))
        ways = self.store.named_ways(line)
        if not ways:
            raise QueryError('line_not_found', f'找不到线路：{line}')
        return ways

    def leg(self, leg):
        if not isinstance(leg, dict) or set(leg) - {'from', 'to', 'via', 'line', 'relation_id', 'mode'}:
            raise ValueError('行程段格式错误或包含未知字段。')
        via = leg.get('via', [])
        if not isinstance(via, list) or len(via) > 50:
            raise ValueError('via 应为最多 50 个站点的数组。')
        stops = [resolve_station(self.store, v) for v in [leg.get('from'), *via, leg.get('to')]]
        mode = leg.get('mode')
        if mode not in (None, 'rail', 'subway', 'light_rail', 'monorail'):
            raise ValueError('未知轨道类型。')
        allowed = self.constraint(leg)
        graph = LegGraph(self.planner, self.index, allowed, mode)
        # 先登记所有候选投影，再展开压缩边。途经点固定，避免前后段在站内跳轨。
        choices = [graph.candidates(s, i in (0, len(stops) - 1)) for i, s in enumerate(stops)]
        path = []
        for i, (starts, ends) in enumerate(itertools.pairwise(choices)):
            direct = distance(stops[i]['point'], stops[i + 1]['point'])
            limit = max(3 * direct, direct + 20000) if allowed is None else math.inf
            segment, start, end = graph.connect(starts, ends, limit)
            for station, selected, options in zip(stops[i:i+2], (start, end), (starts, ends)):
                metres, wid, _ = selected
                station.update(way_id=wid, offset_m=round(metres, 1))
                if selected != options[0]:
                    station['nearest_way_id'] = options[0][1]
            path.extend(segment)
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
        self.anchors = set()
        self.edges = defaultdict(list)
        self.expanded = set()
        self.points = {}

    def accepts(self, wid):
        if self.allowed is not None and wid not in self.allowed:
            return False
        tags = self.p.metadata[wid]['tags']
        return (not self.mode or tags.get('railway') == self.mode) and tags.get('service') not in (
            'yard', 'siding', 'spur', 'crossover')

    def candidates(self, station, alternatives):
        point = station['point']
        nearby = []
        for wid in self.index.candidates(*point, 500):
            if self.accepts(wid):
                metres, projected, pos = self.p.projection(self.p.raw(wid), point)
                if metres <= 500:
                    nearby.append((metres, wid, pos, projected))
        if not nearby:
            raise QueryError('no_track', f"{station['name']} 周围 500 米内没有符合约束的轨道。")
        nearby.sort()
        best, first, *_ = nearby[0]
        if not self.mode:
            self.mode = self.p.metadata[first]['tags'].get('railway')
        # 精确落在轨道上的站点及明确的停靠点不移动。
        count = 4 if alternatives and best > 0.01 and not station.get('stop') else 1
        options = {}
        for metres, wid, pos, projected in nearby:
            if len(options) >= count or metres > best + 25:
                break
            if self.accepts(wid):
                vertex = self.anchor(wid, pos, projected)
                options.setdefault(vertex, (metres, wid, vertex))
        return list(options.values())

    def anchor(self, wid, pos, projected):
        if abs(pos - round(pos)) < 1e-9:
            node = self.p.ways[wid][round(pos)]
            self.anchors.add(node)
            return node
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
        nodes, _, segments = self.index.store.way(wid)
        # 仅在投影落入压缩边内部时重算这条边；span 仍指向原始节点序号。
        for start, end, length in segments:
            cuts = [pos for pos in self.splits.get(wid, ()) if start < pos < end]
            cuts.extend(i for i in range(start + 1, end) if nodes[i] in self.anchors)
            positions = [start, *sorted(cuts), end]
            for a, b in itertools.pairwise(positions):
                u = nodes[a] if isinstance(a, int) else self.splits[wid][a]
                v = nodes[b] if isinstance(b, int) else self.splits[wid][b]
                metres = length
                if cuts:
                    line = self.p.line({'way_id': wid, 'span': [a, b]})
                    metres = sum(distance(x, y) for x, y in itertools.pairwise(line))
                if direction != '-1':
                    self.edges[u].append((v, metres, wid, a, b))
                if direction not in ('yes', '1', 'true'):
                    self.edges[v].append((u, metres, wid, b, a))

    def connect(self, starts, ends, limit):
        def priority(pair):
            a, b = pair
            name = self.p.metadata[a[1]]['tags'].get('name')
            same = name and name == self.p.metadata[b[1]]['tags'].get('name')
            return not same, a[0] + b[0]

        # 最近组合优先。失败才尝试同名轨道及偏移较小的其他组合。
        pairs = itertools.product(starts, ends)
        first = next(pairs)
        failure = None
        for a, b in [first, *sorted(pairs, key=priority)]:
            if failure and a[2] == b[2]:
                continue
            try:
                return self.shortest(a[2], b[2], limit), a, b
            except QueryError as error:
                if error.code not in ('no_path', 'detour_limit'):
                    raise
                if failure is None or error.code == 'detour_limit':
                    failure = error.with_traceback(None)
        raise failure

    def shortest(self, start, goal, limit):
        if start == goal:
            raise QueryError('same_point', '相邻站点投影重合，请核对站点与线路。')
        serial = itertools.count()
        queue = [(0, next(serial), 0, start)]
        costs, previous = {start: 0}, {}
        while queue:
            estimate, _, cost, u = heapq.heappop(queue)
            if cost != costs[u]:
                continue
            if estimate > limit:
                raise QueryError('detour_limit', '在绕行上限内未找到路径，请指定线路或途经站。',
                                 limit_m=round(limit, 1))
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
