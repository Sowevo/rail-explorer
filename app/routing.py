"""从站点构造轨迹草案。按 OSM 共享节点寻路，不推断真实列车交路。"""

import heapq
import itertools
import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass

if __package__:
    from .connection import ConnectionPlanner
    from .stations import distance
    from .osm_names import display, labels
else:
    from connection import ConnectionPlanner
    from stations import distance
    from osm_names import display, labels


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


def find_names(store, scope, query, lang=None):
    query = query.strip()
    if not query:
        raise ValueError('请输入名称。')
    if not store.info.get('name_index'):
        records = store.station_records(query) if scope == 'station' else store.lines()
        return search(records, query)
    hits = store.name_hits(scope, query, lang=lang)
    direct = []
    if scope == 'station' and re.fullmatch('[nw][0-9]{1,18}', query.lower()):
        direct = [r for r in store.station_records(query, exact=True, lang=lang)
                  if r['id'] == query.lower()]
    if scope == 'line' and re.fullmatch('r?[0-9]{1,18}', query):
        rid = int(query.lstrip('r'))
        tags = store.nearby.relation_tags(rid)
        if tags.get('type') in ('route', 'route_master', 'railway'):
            record = store.line_record(rid, tags)
            if lang:
                record['display_name'] = display(labels(tags), lang, record['name'])
            direct = [record]
    if direct:
        direct[0].update(matched_tag='id', matched_name=query, match_type='exact')
        hits = direct + [h for h in hits if h['id'] != direct[0]['id']]
    return hits


def resolve_station(store, value, lang=None):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('请指定站名、要素 ID 或 WGS84 坐标。')
    key = value.strip().casefold()
    records = list(store.station_records(key, exact=True, lang=lang))
    for r in records:
        if key == r['id']:
            return r
    candidates = [r for r in search(records, key) if r['name'].casefold() == key]
    if not candidates:
        candidates = store.name_hits('station', value, exact=True, lang=lang)
    if not candidates:
        raise QueryError('station_not_found', f'找不到车站：{value}',
                         candidates=find_names(store, 'station', value, lang)[:10])
    # 同一 stop_area 内优先使用车站中心，不凭同名合并不同车站。
    groups = {}
    for record in candidates:
        groups.setdefault(record['stop_area'] or record['id'], record)
    if len(groups) > 1:
        raise QueryError('ambiguous_station', f'请用站点 ID 指定：{value}',
                         candidates=list(groups.values())[:20])
    return next(iter(groups.values()))


def resolve_point(store, value, lang=None):
    """保留含逗号的站名，数字对和 JSON 数组按坐标解析。"""
    message = '坐标应为 WGS84 纬度,经度，纬度范围 [-90,90]，经度范围 [-180,180]。'
    if isinstance(value, str) and ',' in value:
        parts = value.split(',')
        try:
            value = [float(part) for part in parts]
        except ValueError:
            if any(char.isalpha() for char in value):
                return resolve_station(store, value, lang)
            raise QueryError('invalid_coordinate', message) from None
    if not isinstance(value, list):
        return resolve_station(store, value, lang)
    if (len(value) != 2 or any(type(x) not in (int, float) for x in value)
            or not -90 <= value[0] <= 90 or not -180 <= value[1] <= 180):
        raise QueryError('invalid_coordinate', message)
    lat, lon = map(float, value)
    return dict(kind='coordinate', id=None, name=f'{lat},{lon}', point=[lat, lon],
                station=False, stop=False, stop_area=None)


class Network:
    def __init__(self, store, lang=None):
        self.lang = lang
        self.store = store
        self.planner = ConnectionPlanner(store.ways, store.coords, store.metadata, store.node_ways)
        self.index = store.nearby

    def constraint(self, leg):
        if 'relation_id' in leg:
            rid = leg['relation_id']
            if type(rid) is not int or not 0 < rid < 2**63 or 'line' in leg:
                raise ValueError('请指定有效的 relation_id，不能与 line 同用。')
            return self.resolve_line(f'r{rid}')
        return self.resolve_line(leg['line']) if 'line' in leg else None

    def resolve_line(self, value):
        """所有线路选项共享解析逻辑。显式 ID 永远不回退到同名标签。"""
        if not isinstance(value, str) or not value.strip():
            raise ValueError('线路应为非空字符串，可用名称、ref、r<关系ID> 或 w<轨道ID>。')
        token = value.strip()
        match = re.fullmatch(r'([rw])([0-9]+)', token)
        if match:
            kind, digits = match.groups()
            if len(digits) > 19 or not 0 < int(digits) < 2**63:
                raise QueryError('invalid_line_id', 'OSM ID 必须是有效的正整数。', selector=token)
            ident = int(digits)
            if kind == 'w':
                if ident not in self.store.ways:
                    raise QueryError('line_not_found', f'本地没有轨道 w{ident}。', selector=token)
                return {ident}
            return self.relation_tracks(ident, token)

        # 显式标签可消除 R1 等真实线路编号与 OSM ID 的冲突。
        field, sep, text = token.partition(':')
        if not sep or field not in ('name', 'ref'):
            field, text = ('ref' if token.isdecimal() else None), token
        if not text.strip():
            raise ValueError('线路名称或 ref 不能为空。')
        matches = list(self.store.lines(exact=text, field=field))
        if not matches and field is None:
            matches = self.store.name_hits('line', text, exact=True)
        if len(matches) > 1:
            raise QueryError('ambiguous_line', '请在原选项中用 r<关系ID> 指定线路。',
                             selector=token, candidates=matches[:20])
        if matches:
            return self.relation_tracks(matches[0]['id'], token)
        ways = self.store.named_ways(text, field)
        if not ways and field is None:
            ways = {r['id'] for r in self.store.name_hits('way', text, exact=True)}
        if not ways:
            raise QueryError('line_not_found', f'找不到线路：{token}', selector=token)
        return ways

    def relation_tracks(self, rid, token):
        if rid not in self.index.relations:
            raise QueryError('line_not_found', f'本地没有关系 r{rid}。', selector=token)
        ways = set(self.index.relation_way_ids(rid))
        if not ways:
            raise QueryError('no_track', f'关系 r{rid} 在本地没有轨道成员。', selector=token)
        return ways

    def nearby(self, value, radius, mode, limit, avoid_service=False):
        if not 1 <= radius <= 5000 or not 1 <= limit <= 100:
            raise ValueError('radius 应为 1 到 5000 米，limit 应为 1 到 100。')
        point = resolve_point(self.store, value)['point']
        rows = []
        for wid in self.index.candidates(*point, radius):
            tags = self.planner.metadata[wid]['tags']
            if (mode and tags.get('railway') != mode) or (avoid_service and tags.get('service')):
                continue
            metres, projected, _ = self.planner.projection(self.planner.raw(wid), point)
            if metres <= radius:
                rows.append((metres, wid, projected, tags))
        rows.sort(key=lambda row: row[:2])
        results = [
            dict(way_id=wid, offset_m=round(metres, 1), snapped_point=projected,
                 name=tags.get('name'), ref=tags.get('ref'), mode=tags.get('railway'),
                 usage=tags.get('usage'), service=tags.get('service'), oneway=tags.get('oneway'),
                 highspeed=tags.get('highspeed'), maxspeed=tags.get('maxspeed'))
            for metres, wid, projected, tags in rows[:limit]]
        if self.lang:
            for row, (_, _, _, tags) in zip(results, rows):
                row['display_name'] = display(labels(tags), self.lang, row['name'] or row['ref'])
        return dict(point=point, radius_m=radius, total=len(rows), results=results)

    def line_set(self, names):
        if isinstance(names, str):
            names = [names]
        if not isinstance(names, list) or len(names) > 20:
            raise ValueError('线路偏好或排除项应为字符串或最多 20 项的字符串数组。')
        ways = set()
        for name in names:
            ways.update(self.resolve_line(name))
        return ways

    def leg(self, leg, *, with_meta=False, diagnostics=False):
        started = time.perf_counter()
        fields = {'from', 'to', 'via', 'line', 'relation_id', 'mode', 'prefer_line',
                  'avoid_line', 'prefer_highspeed', 'avoid_service'}
        if not isinstance(leg, dict) or set(leg) - fields:
            raise ValueError('行程段格式错误或包含未知字段。')
        via = leg.get('via', [])
        if not isinstance(via, list) or len(via) > 50:
            raise ValueError('via 应为最多 50 个车站或坐标的数组。')
        stops = [resolve_point(self.store, v, self.lang) for v in [leg.get('from'), *via, leg.get('to')]]
        mode = leg.get('mode')
        if mode not in (None, 'rail', 'subway', 'light_rail', 'monorail'):
            raise ValueError('未知轨道类型。')
        allowed = self.constraint(leg)
        graph = LegGraph(self.planner, self.index, allowed, mode)
        for field in ('avoid_service', 'prefer_highspeed'):
            if field in leg and type(leg[field]) is not bool:
                raise ValueError(f'{field} 应为布尔值。')
        graph.preferred = self.line_set(leg.get('prefer_line', []))
        graph.excluded = self.line_set(leg.get('avoid_line', []))
        if graph.preferred and graph.preferred <= graph.excluded:
            raise ValueError('偏好线路已被全部排除。')
        graph.avoid_service = leg.get('avoid_service', False)
        graph.prefer_highspeed = leg.get('prefer_highspeed', False)
        # 先登记全部投影，保证压缩边首次展开时已经包含途经站。
        choices = graph.candidates(stops)
        ready = time.perf_counter()
        path, selected = graph.shortest(stops, choices)
        finished = time.perf_counter()
        for station, option, options in zip(stops, selected, choices):
            metres, wid, vertex = option
            station.update(way_id=wid, offset_m=round(metres, 1))
            if station.get('kind') == 'coordinate':
                station['snapped_point'] = list(graph.point(vertex))
            if option != options[0]:
                station['nearest_way_id'] = options[0][1]
        items = []
        for item in path:
            track = dict(coords=self.planner.line(item))
            if with_meta:
                track['meta'] = self.index.track_meta(item['way_id'])
            items.append(track)
        summary = dict(name=' → '.join(s.get('display_name', s['name']) for s in stops), mode=graph.mode, path=path, stations=stops)
        if diagnostics:
            summary['diagnostics'] = dict(
                prepare_ms=round((ready - started) * 1000, 2), search_ms=round((finished - ready) * 1000, 2),
                expanded_states=graph.visited, expanded_ways=len(graph.expanded),
                candidates=[[dict(way_id=w, offset_m=round(m, 1)) for m, w, _ in opts] for opts in choices])
        return summary, items


# 每站只计一次偏移，权重至少为 1 才能覆盖到站中心的启发式估算。
OFFSET_WEIGHT = 10


@dataclass(slots=True, eq=False)
class Label:
    stage: int  # 已选定的站点数
    vertex: object
    cost: float
    segment: float  # 从上一站起算的真实轨道长度
    parent: 'Label | None'
    edge: tuple | None  # None 表示在原位置确认到站


class LegGraph:
    """仅展开搜索经过的 way。站点投影临时拆分边，不修改索引或连接邻近平行线。"""
    def __init__(self, planner, index, allowed, mode):
        self.index = index
        self.p = planner
        self.allowed = allowed
        self.preferred, self.excluded = set(), set()
        self.avoid_service = self.prefer_highspeed = False
        self.weights = {}
        self.mode = mode
        self.splits = defaultdict(dict)
        self.anchors = set()
        self.edges = defaultdict(list)
        self.expanded = set()
        self.points = {}

    def accepts(self, wid):
        if wid in self.excluded or (self.allowed is not None and wid not in self.allowed):
            return False
        tags = self.p.metadata[wid]['tags']
        if self.avoid_service and tags.get('service'):
            return False
        return (not self.mode or tags.get('railway') == self.mode) and tags.get('service') not in (
            'yard', 'siding', 'spur', 'crossover')

    def nearby_tracks(self, station):
        point = station['point']
        radius = 100 if station.get('kind') == 'coordinate' else 500
        nearby = []
        for wid in self.index.candidates(*point, radius):
            if self.accepts(wid):
                metres, projected, pos = self.p.projection(self.p.raw(wid), point)
                if metres <= radius:
                    nearby.append((metres, wid, pos, projected))
        if not nearby:
            raise QueryError('no_track', f"{station['name']} 周围 {radius} 米内没有符合约束的轨道。",
                             point=point, radius_m=radius)
        nearby.sort()
        best, first, *_ = nearby[0]
        if not self.mode:
            self.mode = self.p.metadata[first]['tags'].get('railway')
        if best <= 0.01 or station.get('stop'):
            return nearby[:1]
        return [row for row in nearby if row[0] <= best + 100 and self.accepts(row[1])]

    def candidates(self, stops):
        tracks = [self.nearby_tracks(s) for s in stops]
        choices = [dict() for _ in stops]
        names = [set() for _ in stops]
        for rows, options, lines in zip(tracks, choices, names):
            for metres, wid, pos, projected in rows:
                if len(options) >= 4 or metres > rows[0][0] + 25:
                    break
                vertex = self.anchor(wid, pos, projected)
                options.setdefault(vertex, (metres, wid, vertex))
                name = self.p.metadata[wid]['tags'].get('name')
                if name:
                    lines.add(name)

        # 大站的正线可能在站场另一侧。只用相邻站初选的线路名补充，避免递归扩大范围。
        for i, (rows, options) in enumerate(zip(tracks, choices)):
            adjacent = set()
            if i:
                adjacent.update(names[i - 1])
            if i + 1 < len(stops):
                adjacent.update(names[i + 1])
            for metres, wid, pos, projected in rows:
                if len(options) >= 8:
                    break
                if self.p.metadata[wid]['tags'].get('name') in adjacent:
                    vertex = self.anchor(wid, pos, projected)
                    options.setdefault(vertex, (metres, wid, vertex))
        return [list(options.values()) for options in choices]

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
        tags = self.p.metadata[wid]['tags']
        direction = tags.get('oneway')
        # 惩罚只影响搜索成本，保留真实里程和 A* 下界。
        weight = 1.0
        if self.preferred and wid not in self.preferred:
            weight += 0.25
        if self.prefer_highspeed and tags.get('highspeed') != 'yes':
            weight += 0.2
        if weight > 1:
            self.weights[wid] = weight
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

    def shortest(self, stops, choices):
        """分段多源多目标 A*。每个到站投影只向下一段传递最优前缀。"""
        targets = [{c[2]: c for c in options} for options in choices]
        starts = [Label(1, vertex, OFFSET_WEIGHT * metres, 0, None, None)
                  for metres, _, vertex in choices[0]]
        self.visited = 0
        for i in range(1, len(stops)):
            if choices[i - 1][0][2] == choices[i][0][2]:
                raise QueryError('same_point', '相邻站点投影重合，请核对站点与线路。')
            point = stops[i]['point']
            direct = distance(stops[i - 1]['point'], point)
            limit = max(3 * direct, direct + 20000) if self.allowed is None else math.inf
            starts = self._segment(starts, targets[i], point, limit, i == len(stops) - 1)
        return self.trace(min(starts, key=lambda x: x.cost), targets)

    def _segment(self, starts, targets, point, limit, final):
        stage = starts[0].stage
        radius = max(c[0] for c in targets.values())
        serial = itertools.count()
        queue, labels, arrivals = [], {}, {}
        limited = False
        bounded = math.isfinite(limit)

        def offer(label):
            nonlocal limited
            u = label.vertex
            # 段内保留成本与里程互不支配的方案。到站后绕行额度重置。
            current = labels.get(u, ())
            if any(x.cost <= label.cost and (not bounded or x.segment <= label.segment)
                   for x in current):
                return
            remaining = distance(self.point(u), point)
            if bounded and label.segment + max(0, remaining - radius) > limit:
                limited = True
                return
            labels[u] = [x for x in current if x.cost < label.cost or
                         (bounded and x.segment < label.segment)] + [label]
            heapq.heappush(queue, (label.cost + remaining, next(serial), label))

        for start in starts:
            offer(start)
        best = math.inf
        while queue:
            estimate, _, label = heapq.heappop(queue)
            # 终点只需最佳方案，途经站则要保留每个可达股道的最优前缀。
            if final and estimate >= best:
                break
            u = label.vertex
            if label not in labels[u]:
                continue
            self.visited += 1
            if self.visited > 500000:
                raise QueryError('search_limit', '搜索超过 50 万个状态，请指定线路或拆分行程。')
            # 到站中心的启发式一致，同一投影首次出队即为最低成本。
            if u in targets and label.segment > 0 and u not in arrivals:
                cost = label.cost + OFFSET_WEIGHT * targets[u][0]
                arrivals[u] = Label(stage + 1, u, cost, 0, label, None)
                best = min(best, cost)
                if len(arrivals) == len(targets):
                    break
            for wid in ([u[0]] if isinstance(u, tuple) else sorted(self.p.node_ways.get(u, ()))):
                self.expand(wid)
            for v, length, wid, a, b in self.edges[u]:
                cost = label.cost + length * self.weights.get(wid, 1)
                offer(Label(stage, v, cost, label.segment + length, label, (wid, a, b)))

        if arrivals:
            return list(arrivals.values())
        if limited:
            raise QueryError('detour_limit', '在绕行上限内未找到路径，请指定线路或途经站。',
                             limit_m=round(limit, 1), segment=stage)
        raise QueryError('no_path', '选定轨道之间没有找到连通路径，请检查方向、线路或拆分换乘。')

    @staticmethod
    def trace(label, targets):
        reverse, selected = [], []
        merge = False
        while label is not None:
            if label.edge is None:
                selected.append(targets[label.stage - 1][label.vertex])
                merge = False  # 保留途经站两侧的截取位置
            else:
                wid, a, b = label.edge
                if merge and reverse[-1]['way_id'] == wid and reverse[-1]['span'][0] == b:
                    reverse[-1]['span'][0] = a
                else:
                    reverse.append({'way_id': wid, 'span': [a, b]})
                merge = True
            label = label.parent
        return reverse[::-1], selected[::-1]
