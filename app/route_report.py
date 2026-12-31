"""CLI 轨迹核查与开放格式导出。所有长度只统计实际轨道。"""
import itertools
import json
from collections import defaultdict
from xml.etree import ElementTree as ET

if __package__:
    from .stations import distance
    from .osm_names import display, labels
else:
    from stations import distance
    from osm_names import display, labels


def length(coords):
    return sum(distance(a, b) for a, b in itertools.pairwise(coords))


def overlap(planner, spans):
    """按同一 way 的原始位置区间求重叠，处理不同截取点和多次折返。"""
    repeated = reverse = 0.0
    for wid, intervals in spans.items():
        if len(intervals) < 2:
            continue
        events = defaultdict(lambda: [0, 0])
        for a, b in intervals:
            direction = int(a > b)
            events[min(a, b)][direction] += 1
            events[max(a, b)][direction] -= 1
        forward = backward = 0
        for a, b in itertools.pairwise(sorted(events)):
            forward += events[a][0]
            backward += events[a][1]
            if forward + backward > 1:
                metres = length(planner.line(dict(way_id=wid, span=[a, b])))
                repeated += metres * (forward + backward - 1)
                reverse += metres * min(forward, backward)
    return repeated, reverse


def report(summary, items, planner, details, lang=None):
    translations = {}
    totals, runs, spans = {}, [], defaultdict(list)
    total = 0.0
    previous_speed = None
    switches = speed_changes = 0
    last_named = None
    for item, track in zip(summary['path'], items, strict=True):
        wid = item['way_id']
        tags = planner.metadata[wid]['tags']
        name = tags.get('name') or tags.get('ref') or None
        if lang and translations.get(name, name) == name:
            translations[name] = display(labels(tags), lang, name)
        metres = length(track['coords'])
        total += metres
        totals[name] = totals.get(name, 0) + metres
        spans[wid].append(item['span'])
        if not runs or runs[-1]['name'] != name:
            runs.append(dict(name=name, distance_m=0))
        runs[-1]['distance_m'] += metres
        if name:
            switches += int(last_named is not None and name != last_named)
            last_named = name
        speed = tags.get('highspeed')
        if speed in ('yes', 'no'):
            speed_changes += int(previous_speed is not None and previous_speed != speed)
            previous_speed = speed

    stations = summary['stations']
    direct = length([s['point'] for s in stations])
    ratio = total / direct if direct else None
    repeated, reverse = overlap(planner, spans)
    maximum = max(s['offset_m'] for s in stations)
    alerts = []
    if ratio is not None and ratio > 1.6 and total - direct > 1000:
        alerts.append('detour')
    if reverse >= 100:
        alerts.append('backtrack')
    if repeated >= 100:
        alerts.append('repeated_track')
    offsets = [dict(index=i, name=s['name'], offset_m=s['offset_m'], way_id=s['way_id'])
               for i, s in enumerate(stations, 1)
               if s['offset_m'] > (50 if s.get('kind') == 'coordinate' else 100)]
    if offsets:
        alerts.append('large_offset')
    if switches >= 5 and switches * 10000 > total:
        alerts.append('frequent_line_changes')
    if speed_changes:
        alerts.append('highspeed_change')
    summary.update(distance_m=round(total, 1), way_count=len(items),
                   lines=[dict(name=name, distance_m=round(m, 1),
                               percentage=round(100 * m / total, 2) if total else 0)
                          for name, m in totals.items()],
                   checks=dict(direct_m=round(direct, 1), detour_ratio=round(ratio, 3) if ratio else None,
                               repeated_m=round(repeated, 1), backtrack_m=round(reverse, 1),
                               max_offset_m=maximum, line_changes=switches, highspeed_changes=speed_changes,
                               alerts=alerts, large_offsets=offsets))
    if details:
        summary['line_sequence'] = [dict(name=r['name'], distance_m=round(r['distance_m'], 1)) for r in runs]

    if lang:
        for row in summary['lines'] + summary.get('line_sequence', []):
            row['display_name'] = translations[row['name']]


def segments(tracks):
    """只合并同一乘车段且端点一致的有向轨道。"""
    points = []
    current = None
    for track in tracks:
        coords = track['coords']
        if points and (current != track['leg'] or tuple(points[-1]) != tuple(coords[0])):
            yield current, points
            points = []
        current = track['leg']
        points.extend(coords[1:] if points else coords)
    if points:
        yield current, points


def geojson(legs, tracks, title):
    features = []
    for index, points in segments(tracks):
        features.append(dict(type='Feature', properties=dict(leg=index + 1, name=legs[index]['name']),
                             geometry=dict(type='LineString', coordinates=[[lon, lat] for lat, lon in points])))
    return json.dumps(dict(type='FeatureCollection', name=title, features=features),
                      ensure_ascii=False, allow_nan=False)


def gpx(tracks, title):
    root = ET.Element('gpx', xmlns='http://www.topografix.com/GPX/1/1', version='1.1', creator='Rail Explorer')
    track = ET.SubElement(root, 'trk')
    ET.SubElement(track, 'name').text = title
    for _, points in segments(tracks):
        segment = ET.SubElement(track, 'trkseg')
        for lat, lon in points:
            ET.SubElement(segment, 'trkpt', lat=str(lat), lon=str(lon))
    xml = ET.tostring(root, encoding='unicode', xml_declaration=True)
    ET.fromstring(xml)
    return xml
