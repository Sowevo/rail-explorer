from flask import Flask, request, jsonify, render_template
import os
import math
from index_store import resolve_index, database_path
from rail_store import RailStore, RailStations
from geocoding import Geocoder
from routing import find_names
from connection import ConnectionPlanner
from urllib.error import HTTPError, URLError
from diagnostics import configure_logging, record_diagnostic

DATA_DIR = os.environ.get('RAIL_DATA_DIR', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data'))
DB_PATH = database_path(resolve_index(DATA_DIR))
store = RailStore(DB_PATH)
BUILD_INFO = dict(store.info, revision=os.environ.get('RAIL_REVISION', 'local'))
DATASET_VERSION = BUILD_INFO['dataset_version']
map_bounds = BUILD_INFO['map_bounds']
node_to_ways, way_to_nodes = store.node_ways, store.ways
node_coords, way_to_meta = store.coords, store.metadata
relations, nearby_index = store.relations, store.nearby
station_index = RailStations(store)
geocoder = Geocoder()

app = Flask(__name__)
log_path = configure_logging(app, os.environ.get('RAIL_LOG_DIR', str(DB_PATH.parent / 'logs')))
app.logger.info('startup', extra={'event_data': {
    'event': 'startup', 'database': str(DB_PATH), 'log_path': str(log_path),
    'counts': store.info['counts'], 'map_bounds': map_bounds,
    'bytes': DB_PATH.stat().st_size, 'dataset_version': DATASET_VERSION
}})


@app.before_request
def check_dataset():
    indexed = request.path.startswith(('/track-data', '/connections/preview', '/elements/', '/nearby', '/stations/'))
    if not indexed:
        return
    payload = request.get_json(silent=True) if request.is_json else None
    supplied = payload.get('dataset_version') if isinstance(payload, dict) else request.args.get('dataset_version')
    if supplied != DATASET_VERSION:
        return jsonify(error='数据源已切换或页面版本过旧，请先导出已有轨迹，再清空行程或刷新页面。',
                       code='dataset_changed', dataset_version=DATASET_VERSION), 409


@app.get('/health')
def health():
    return jsonify(ready=True, **BUILD_INFO)


@app.get('/dataset')
def dataset():
    return jsonify(dataset_version=DATASET_VERSION, map_bounds=map_bounds)


@app.route('/')
def index():
    return render_template('index.html', map_bounds=map_bounds, dataset_version=DATASET_VERSION, build_info=BUILD_INFO)

@app.post('/track-data')
def track_data():
    payload = request.get_json(silent=True)
    ids = payload.get('way_ids') if isinstance(payload, dict) else None
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 1000 or
            any(isinstance(wid, bool) or not isinstance(wid, int) for wid in ids)):
        return jsonify(error='请提供 1 至 1000 个轨道 ID。'), 400
    missing = [wid for wid in ids if wid not in way_to_nodes]
    if missing:
        return jsonify(error='当前索引中没有指定轨道。', missing=missing), 404
    return jsonify(dataset_version=DATASET_VERSION, **pack_tracks(ids))


def pack_tracks(ids):
    nodes = {node for wid in ids for node in way_to_nodes[wid]}
    return dict(
        ways={wid: {'nodes': way_to_nodes[wid], 'meta': nearby_index.track_meta(wid)} for wid in ids},
        coords={node: node_coords[node] for node in nodes if node in node_coords},
        node_ways={node: sorted(node_to_ways.get(node, ())) for node in nodes},
        stops=[node for node in nodes if station_index and
               station_index.features.get(('n', node), {}).get('stop_position')])


@app.post('/connections/preview')
def connection_preview():
    if request.content_length and request.content_length > 16 * 1024 * 1024:
        return jsonify(error='连接约束过大，请缩短当前行程后重试。'), 413
    payload = request.get_json(silent=True)
    planner = ConnectionPlanner(way_to_nodes, node_coords, way_to_meta, node_to_ways, record_diagnostic)
    try:
        plan = planner.preview(payload)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    # 一并返回实际采用的轨道及末条候选数据；前端确认后无需逐条补取。
    ids = {item['way_id'] for item in plan['items']}
    for node in planner.kept_nodes(plan['items'][-1]):
        ids.update(node_to_ways.get(node, ()))
    record_diagnostic('connection_request', target_way=plan['target_way'],
                      tail_count=len(payload['tail']), blocked_node_count=len(payload['blocked_nodes']),
                      used_way_count=len(payload['used_way_ids']), returned_way_count=len(ids))
    return jsonify(dataset_version=DATASET_VERSION, **plan, track_data=pack_tracks(ids))


@app.post('/diagnostics')
def client_diagnostics():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or len(request.data) > 64000:
        return jsonify(error='无效的诊断记录。'), 400
    allowed = ('page_id', 'operation', 'dataset_version', 'revision', 'parameters',
               'before', 'after', 'result', 'error', 'details')
    record_diagnostic('client_operation', **{k: payload[k] for k in allowed if k in payload})
    return jsonify(ok=True)


@app.get('/stations/map')
def visible_stations():
    try:
        south, west, north, east = map(float, request.args['bbox'].split(','))
        zoom = float(request.args['zoom'])
        if (not all(map(math.isfinite, (south, west, north, east, zoom)))
                or not -90 <= south <= north <= 90 or not -180 <= west <= east <= 180
                or north - south > 5 or east - west > 5):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return jsonify(error='无效的地图范围。'), 400
    if zoom < 16:
        return jsonify(stations=[], truncated=False)
    return jsonify(store.visible(south, west, north, east))


@app.post('/stations/nearby')
def endpoint_stations():
    body = request.get_json(silent=True)
    try:
        endpoints = body['endpoints']
        if not isinstance(endpoints, list) or not 2 <= len(endpoints) <= 100:
            raise ValueError
        validated = []
        for endpoint in endpoints:
            point = tuple(map(float, endpoint['point']))
            ids = endpoint['way_ids']
            if (len(point) != 2 or not all(map(math.isfinite, point))
                    or not -90 <= point[0] <= 90 or not -180 <= point[1] <= 180
                    or not isinstance(ids, list) or not ids or len(ids) != 1
                    or any(not isinstance(wid, int) or wid not in way_to_nodes for wid in ids)):
                raise ValueError
            validated.append((point, ids))
    except (KeyError, TypeError, ValueError):
        return jsonify(error='请提供有效的轨迹端点及已选轨道。'), 400
    return jsonify(stations=[station_index.query(point, ids) for point, ids in validated])


@app.route('/nearby')
def nearby_elements():
    try:
        lat = float(request.args['lat'])
        lon = float(request.args['lon'])
        radius = float(request.args.get('radius', 250))
        if not (math.isfinite(lat) and math.isfinite(lon) and math.isfinite(radius)
                and -90 <= lat <= 90 and -180 <= lon <= 180 and 10 <= radius <= 500):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        return jsonify(error='请提供有效经纬度及10至500米的查询半径。'), 400
    result = nearby_index.query(lat, lon, radius)
    result['relations_available'] = True
    return jsonify(result)


@app.get('/stations/search')
def local_search():
    query = request.args.get('q', '').strip()
    scope = request.args.get('scope', 'station')
    if not 1 <= len(query) <= 200 or scope not in ('station', 'line'):
        return jsonify(error='请输入车站或线路名称。'), 400
    results, seen = [], set()
    for record in find_names(store, scope, query, request.args.get('lang')):
        title = record.get('display_name', record['name'])
        if title != record['name']:
            title += ' · ' + record['name']
        if scope == 'station':
            key = record.get('stop_area') or record['id']
            if key in seen:
                continue
            seen.add(key)
            lat, lon = record['point']
            results.append(dict(name=title, lat=lat, lon=lon, id=record['id']))
        else:
            ids = nearby_index.relation_way_ids(record['id'])
            if not ids:
                continue
            # 地图只需定位范围，不把全线几何发给浏览器。
            bounds = []
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ','.join('?' for _ in chunk)
                bounds.extend(store.db.execute('SELECT south,west,north,east FROM way_bounds '
                                               f'WHERE id IN ({marks})', chunk))
            south, west, north, east = zip(*bounds)
            results.append(dict(name=f"{title} · r{record['id']}", id=record['id'],
                                bounds=[[min(south), min(west)], [max(north), max(east)]],
                                lat=(min(south) + max(north)) / 2, lon=(min(west) + max(east)) / 2))
        if len(results) >= 10:
            break
    return jsonify(results=results)


@app.route('/geocode')
def geocode():
    query = request.args.get('q', '').strip()
    if not query or len(query) > 200:
        return jsonify(error='请输入1至200个字符的地点名称或地址。'), 400
    try:
        return jsonify(results=geocoder.search(query))
    except HTTPError as error:
        app.logger.warning('地名服务返回HTTP %s', error.code)
        if error.code in (403, 429):
            return jsonify(error='在线地名服务暂时限制请求，请稍后重试。'), 503
        return jsonify(error='在线地名服务暂时不可用，请稍后重试。'), 502
    except (URLError, OSError) as error:
        app.logger.warning('地名服务请求失败：%r', error)
        reason = getattr(error, 'reason', error)
        if isinstance(reason, TimeoutError):
            return jsonify(error='在线地名服务响应超时，重试后仍未成功，请稍后再试。'), 504
        return jsonify(error='暂时无法连接在线地名服务，重试后仍未成功，请稍后再试。'), 502
    except (ValueError, KeyError, TypeError) as error:
        app.logger.warning('地名服务响应格式异常：%r', error)
        return jsonify(error='在线地名服务返回了异常数据，请稍后重试。'), 502


@app.route('/elements/<kind>/<int:element_id>')
def element_detail(kind, element_id):
    source = way_to_meta if kind == 'way' else relations if kind == 'relation' else {}
    if element_id not in source:
        return jsonify(error='当前索引中没有这个要素。'), 404
    anchor = request.args.get('anchor_way')
    try:
        anchor = int(anchor) if anchor is not None else None
        detail = nearby_index.detail(kind, element_id, anchor_way=anchor,
                                     full=request.args.get('full') == '1')
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(detail)


if __name__ == '__main__':
    app.run(debug=True, port=5050)
