"""SQLite 快照的独立性、空间过滤、拓扑与原始几何一致性。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from index_store import DATABASE, build_database, validate_index
from rail_store import RailStore, RailStations
from routing import LegGraph, Network, QueryError
from stations import distance


class SegmentTests(unittest.TestCase):
    def route(self, edges):
        # 已展开的单向图。坐标只用于启发式和绕行上限，边长单位为米。
        points = {n: (35, 139 + n * .000001) for n in range(1, 6)}
        graph = LegGraph(SimpleNamespace(coords=points, node_ways={}), None, None, 'rail')
        for wid, (a, b, length) in enumerate(edges, 1):
            graph.edges[a].append((b, length, wid, 0, 1))
        stops = [dict(point=points[n]) for n in (1, 2, 5)]
        choices = [[(0, 1, 1)], [(0, 1, 2), (.1, 2, 3)], [(0, 5, 5)]]
        path, selected = graph.shortest(stops, choices)
        return [p['way_id'] for p in path], selected[1][2]

    def test_selects_more_expensive_prefix_for_better_total(self):
        edges = [(1, 2, 10), (1, 3, 20), (2, 5, 100), (3, 5, 10)]
        self.assertEqual(self.route(edges), ([2, 4], 3))
        # 后半程相同时应选较便宜的前缀。
        self.assertEqual(self.route(edges[:2] + [(2, 5, 10), (3, 5, 10)]), ([1, 3], 2))

    def test_preserves_shorter_segment_when_cheaper_prefix_exceeds_limit(self):
        # 在节点 4 汇合。经 2 累计成本低，但第二段 21 km 超限。经 3 的 19 km 仍可达。
        edges = [(1, 2, 100), (1, 3, 4000), (2, 4, 18000), (3, 4, 16000), (4, 5, 3000)]
        self.assertEqual(self.route(edges), ([2, 4, 5], 3))

    def test_offset_penalty_is_counted_once_at_via(self):
        # 经 3 节省 1.5 米，扣除一次 1 米偏移惩罚仍占优。
        edges = [(1, 2, 10), (1, 3, 10), (2, 5, 11.5), (3, 5, 10)]
        self.assertEqual(self.route(edges), ([2, 4], 3))


class RailStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.coords = {1: (35, 139), 2: (35.001, 139.01), 3: (35, 139.02),
                       4: (35, 139.03), 5: (35, 139.04), 6: (35.01, 139.03)}
        self.features = {
            ('n', key): dict(name=name, coords=point, rail=True, station_node=True)
            for key, name, point in [(1, '甲', self.coords[1]), (5, '乙', self.coords[5]),
                                     (6, '丙', self.coords[6]), (7, '中', self.coords[2]),
                                     (8, '半', (35.0005, 139.015))]}
        self.data = dict(way_to_nodes={10: [1, 2, 3, 4, 5], 20: [4, 6]},
                         node_coords=self.coords, node_to_ways={1:[10], 2:[10], 3:[10], 4:[10,20], 5:[10], 6:[20]},
                         way_to_meta={w: {'id': w, 'tags': {'railway': 'rail'}} for w in [10, 20]},
                         relations={100: dict(id=100, tags={'type':'route', 'route':'train', 'name':'R'},
                                    members=[dict(type='w', ref=10, role=''), dict(type='w', ref=999, role=''),
                                             dict(type='n', ref=1, role='stop')])},
                         stations=dict(features=self.features, routes={100: dict(ways=[10], stops=[('n',1)])}))
        build_database(self.root, **self.data)

    def test_copy_and_snapshot_survives_replacement(self):
        self.assertEqual(list(self.root.iterdir()), [self.root / DATABASE])
        copy = self.root / 'example.db'
        shutil.copyfile(self.root / DATABASE, copy)
        with RailStore(copy) as store, RailStore(self.root) as original:
            version = store.info['dataset_version']
            self.assertEqual(version, original.info['dataset_version'])
            with self.assertRaises(sqlite3.OperationalError):
                store.db.execute('DELETE FROM ways')
            build_database(self.root, **self.data)
            self.assertEqual(original.ways[20], [4, 6])
            with RailStore(self.root) as new:
                self.assertNotEqual(new.info['dataset_version'], version)

    def test_compressed_branch_and_interior_endpoints(self):
        with RailStore(self.root) as store:
            graph = Network(store)
            self.assertEqual(len(store.way(10)[2]), 2)
            leg, items = graph.leg({'from':'甲', 'to':'丙'})
            self.assertEqual([s['span'] for s in leg['path']], [[0,3],[0,1]])
            self.assertEqual(items[0]['coords'], [list(self.coords[1]), self.coords[2],
                                                  self.coords[3], list(self.coords[4])])
            length = sum(distance(self.coords[i], self.coords[i+1]) for i in range(1,4))
            self.assertAlmostEqual(store.way(10)[2][0][2], length)
            leg, _ = graph.leg({'from':'乙', 'via':['半'], 'to':'中'})
            self.assertAlmostEqual(leg['path'][0]['span'][1], 1.5)
            self.assertEqual(leg['path'][1]['span'][1], 1)

    def test_station_track_choice_and_detour_limit(self):
        # 甲站中心最近的股道必须向北绕行，稍远的股道可以直达乙。
        self.coords[2] = (35.5, 139.01)
        self.features[('n', 1)]['coords'] = (35.00001, 138.99995)
        self.coords[9] = (34.99993, 139)
        self.data['way_to_nodes'][30] = [9, 5]
        self.data['node_to_ways'].update({9: [30], 5: [10, 30]})
        self.data['way_to_meta'][30] = dict(id=30, tags={'railway': 'rail'})
        build_database(self.root, **self.data)
        with RailStore(self.root) as store:
            network = Network(store)
            for start, end, i in [('甲', '乙', 0), ('乙', '甲', 1)]:
                leg, _ = network.leg({'from': start, 'to': end})
                self.assertEqual([item['way_id'] for item in leg['path']], [30])
                self.assertEqual(leg['stations'][i]['nearest_way_id'], 10)
                self.assertEqual(leg['stations'][i]['way_id'], 30)
            leg, _ = network.leg({'from': '甲', 'to': '乙', 'relation_id': 100})
            self.assertEqual([item['way_id'] for item in leg['path']], [10])

        self.coords[9] = (34.999, 139)
        build_database(self.root, **self.data)
        with RailStore(self.root) as store:
            with self.assertRaises(QueryError) as caught:
                Network(store).leg({'from': '甲', 'to': '乙'})
            self.assertEqual(caught.exception.code, 'detour_limit')

    def test_via_selects_through_track_without_jumping(self):
        # 最近支线单向进站，到站可行但出不去。较远的正线必须在同一投影处进出。
        self.coords[9] = (35.0007, 139.02)
        self.features[('n', 7)]['coords'] = (35.00069, 139.02)
        self.data['way_to_nodes'][30] = [1, 9]
        self.data['node_to_ways'][1].append(30)
        self.data['node_to_ways'][9] = [30]
        self.data['way_to_meta'][30] = dict(id=30, tags={'railway': 'rail', 'oneway': 'yes'})
        self.data['way_to_meta'][10]['tags']['name'] = '正线'
        build_database(self.root, **self.data)
        with RailStore(self.root) as store:
            network = Network(store)
            spec = {'from': '甲', 'via': ['中'], 'to': '乙'}
            leg, items = network.leg(spec)
            via = leg['stations'][1]
            self.assertEqual((via['nearest_way_id'], via['way_id']), (30, 10))
            self.assertEqual([x['way_id'] for x in leg['path']], [10, 10])
            self.assertEqual(items[0]['coords'][-1], items[1]['coords'][0])
            self.assertAlmostEqual(distance(items[0]['coords'][-1], via['point']), via['offset_m'], delta=.05)
            with self.assertRaisesRegex(QueryError, '重合'):
                network.leg(dict(spec, via=['中', '中']))

        # 删除相邻站同名正线的证据后，候选只剩断头支线，禁止站内跳轨。
        del self.data['way_to_meta'][10]['tags']['name']
        build_database(self.root, **self.data)
        with RailStore(self.root) as store:
            with self.assertRaises(QueryError) as caught:
                Network(store).leg(spec)
            self.assertEqual(caught.exception.code, 'no_path')

    def test_shorter_route_wins_even_below_detour_limit(self):
        # 原来最近组合也能在上限内到达。稍远的起终点可以共同选中一条平行直线。
        self.coords[2] = (35.01, 139.01)
        self.features[('n', 1)]['coords'] = (34.99999, 139)
        self.features[('n', 5)]['coords'] = (34.99999, 139.04)
        self.coords.update({9: (34.9999, 139), 11: (34.9999, 139.04)})
        self.data['way_to_nodes'][30] = [9, 11]
        self.data['node_to_ways'].update({9: [30], 11: [30]})
        self.data['way_to_meta'][30] = dict(id=30, tags={'railway': 'rail'})
        build_database(self.root, **self.data)
        with RailStore(self.root) as store:
            leg, _ = Network(store).leg({'from': '甲', 'to': '乙'})
            self.assertEqual([s['way_id'] for s in leg['stations']], [30, 30])
            self.assertEqual([s['nearest_way_id'] for s in leg['stations']], [10, 10])

    def test_preview_skips_colours_and_export_only_reads_tags(self):
        self.data['relations'][100]['tags']['colour'] = '#abcdef'
        build_database(self.root, **self.data)
        with RailStore(self.root) as store:
            queries = []
            store.db.set_trace_callback(queries.append)
            network = Network(store)
            spec = {'from': '甲', 'to': '乙'}
            summary, items = network.leg(spec)
            self.assertNotIn('meta', items[0])
            self.assertFalse(any(' FROM parents' in q or ' FROM relations' in q for q in queries))
            exported, tracks = network.leg(spec, with_meta=True)
            self.assertEqual(summary, exported)
            self.assertEqual(tracks[0]['meta']['relation_colours'], ['#abcdef'])
            self.assertEqual(sum('SELECT tags FROM relations' in q for q in queries), 1)
            self.assertFalse(any('members FROM relations' in q for q in queries))

    def test_preferences_can_change_path_and_exclusions_are_hard(self):
        # 10 略长于直线 30，偏好可以改变选择，但不能突破排除约束。
        self.data['way_to_meta'][10]['tags'].update(name='高速', highspeed='yes')
        self.data['way_to_meta'][10]['name'] = '高速'
        self.data['way_to_nodes'][30] = [1, 5]
        self.data['node_to_ways'][1].append(30)
        self.data['node_to_ways'][5].append(30)
        self.data['way_to_meta'][30] = dict(id=30, name='短线', tags={'railway': 'rail', 'name': '短线', 'service': 'passing'})
        build_database(self.root, **self.data)
        with RailStore(self.root) as store:
            network = Network(store)
            def chosen(**kwargs):
                leg, _ = network.leg(dict(kwargs, **{'from': '甲', 'to': '乙'}))
                return leg['path'][0]['way_id']
            self.assertEqual(chosen(), 30)
            self.assertEqual(chosen(prefer_highspeed=True), 10)
            self.assertEqual(chosen(prefer_line=['高速']), 10)
            self.assertEqual(chosen(prefer_line='w10'), 10)
            self.assertEqual(chosen(prefer_line='r100'), 10)
            self.assertEqual(chosen(avoid_line=['w30']), 10)
            self.assertEqual(chosen(avoid_line='短线'), 10)
            self.assertEqual(chosen(avoid_service=True), 10)
            self.assertEqual(chosen(prefer_highspeed=True, avoid_line='高速'), 30)
            with self.assertRaises(ValueError):
                chosen(prefer_line='高速', avoid_line='高速')
            with self.assertRaises(QueryError):
                chosen(relation_id=100, avoid_line='高速')

    def test_line_tag_collisions_and_ambiguous_relation(self):
        self.data['relations'][100]['tags']['ref'] = 'r200'
        self.data['relations'][200] = dict(id=200, tags={'type': 'route', 'name': 'R'},
                                            members=[dict(type='w', ref=20, role='')])
        self.data['relations'][300] = dict(id=300, tags={'type': 'route_master'},
                                            members=[dict(type='r', ref=200, role='')])
        self.data['way_to_meta'][20].update(ref='w10', name='300')
        build_database(self.root, **self.data)
        with RailStore(self.root) as store:
            n = Network(store)
            self.assertEqual(n.resolve_line('ref:r200'), {10})
            self.assertEqual(n.resolve_line('r200'), {20})
            self.assertEqual(n.resolve_line('r300'), {20})
            self.assertEqual(n.resolve_line('ref:w10'), {20})
            self.assertEqual(n.resolve_line('w10'), {10})
            self.assertEqual(n.resolve_line('name:300'), {20})
            with self.assertRaises(QueryError) as err:
                n.resolve_line('300')
            self.assertEqual(err.exception.code, 'line_not_found')
            for field in ['line', 'prefer_line', 'avoid_line']:
                with self.assertRaises(QueryError) as err:
                    n.leg({'from': '甲', 'to': '乙', field: 'R'})
                self.assertEqual(err.exception.code, 'ambiguous_line')
                self.assertEqual({x['id'] for x in err.exception.details['candidates']}, {100, 200})

    def test_spatial_and_relations(self):
        with RailStore(self.root) as store:
            self.assertEqual(store.nearby.query(35, 139, 100)['total'], 1)
            self.assertEqual(store.nearby.parent_relations([10]), [100])
            self.assertEqual(store.relations[100]['members'][1]['ref'], 999)
            self.assertEqual(store.nearby.relation_way_ids(100), [10])
            self.assertEqual(store.visible(35,139,35,139)['stations'][0]['lines'][0]['name'], 'R')
            self.assertEqual(store.visible(35.0000001,139,35.0000002,139)['stations'], [])
            self.assertEqual(RailStations(store).query(self.coords[1], [10])[0]['name'], '甲')
            with ThreadPoolExecutor(4) as pool:
                replies = list(pool.map(lambda i: store.nearby.query(35, 139, 100), range(40)))
            self.assertTrue(all(row == replies[0] for row in replies))

    def test_failed_build_and_corrupt_counts(self):
        self.coords.pop(4)
        with self.assertRaises(ValueError):
            build_database(self.root, **self.data)
        self.assertEqual(validate_index(self.root)['ways'], 2)
        with sqlite3.connect(self.root / DATABASE) as db:
            db.execute('DELETE FROM way_bounds WHERE id=10')
        db.close()
        with self.assertRaisesRegex(ValueError, '空间索引'):
            validate_index(self.root)
