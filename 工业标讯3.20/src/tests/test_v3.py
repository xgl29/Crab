"""工业标讯工作台 V3.0 全功能单元测试：半自动轮动、10分钟有效率、吻合度降序、一键全测自动分类与HTTP接口。"""
import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib import request

from tender import extract, imports, prober, scheduler, store
from tender.server import make_server


class V3CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'v3.sqlite3'
        store.init(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_keyword_match_score_and_descending_sort(self):
        with closing(store.connect(self.db_path)) as db, db:
            imports.sample(db)
            rows = store.current(db, sort_by='score')
            scores = [r['match_score'] for r in rows]
            # 严格降序排列
            self.assertEqual(scores, sorted(scores, reverse=True))
            # 陕西龙源（同时命中润滑改造+状态监测双主题）得分应最高且 >= 70
            top = rows[0]
            self.assertIn('陕西龙源', top['title'])
            self.assertGreaterEqual(top['match_score'], 70)
            # 基坑监测排除样本应为 0 分
            pit = [r for r in rows if r['project_no'] == 'DEMO-101'][0]
            self.assertEqual(pit['match_score'], 0)

    def test_rotation_scheduler_and_10min_efficiency(self):
        rot = scheduler.RotationScheduler(self.db_path)
        visited = []

        def fake_crawl(db_path, source, pages=1, limit=5, allow_browser_open=False, date_from='', date_to='', **kwargs):
            visited.append((source, pages, limit, date_from, date_to))
            return {'status': '完成', 'found': 3, 'added': 2, 'changed': 0, 'same': 0, 'skipped': 8, 'errors': 0, 'detail_checked': 10}

        # 仅保留 2 个启用站点快速测 2 轮轮动
        with closing(store.connect(self.db_path)) as db, db:
            db.execute("UPDATE platforms SET enabled=0")
            db.execute("UPDATE platforms SET enabled=1 WHERE id IN ('energy','csg')")

        rot.start(date_from='2026-11-01', date_to='2026-12-04', pages_per_turn=1, batch_limit=5, interval_sec=0, max_rounds=2, runner=fake_crawl)
        for _ in range(40):
            if not rot.status()['running']:
                break
            time.sleep(0.05)

        st = rot.status()
        self.assertFalse(st['running'])
        self.assertEqual(st['status'], '已完成')
        self.assertEqual(len(visited), 4)  # 2 sites x 2 rounds
        self.assertEqual(st['added'], 8)
        self.assertEqual(st['skipped'], 32)
        self.assertEqual(st['efficiency_pct'], 20.0)
        self.assertEqual(st['progress_pct'], 100)

        # 验证 10 分钟有效率表已自动写入
        with closing(store.connect(self.db_path)) as db:
            series = scheduler.get_efficiency_series(db)
            self.assertEqual(len(series), 1)
            self.assertEqual(series[0]['total_checked'], 40)
            self.assertEqual(series[0]['effective'], 8)
            self.assertEqual(series[0]['efficiency_pct'], 20.0)

    def test_batch_prober_classifies_without_rewriting_settings(self):
        bp = prober.BatchProber(self.db_path)
        with closing(store.connect(self.db_path)) as db:
            before = {p['id']: (p['enabled'], p['engine'], p['adapter']) for p in store.list_platforms(db)}
        bp.start(mode='baseline')
        for _ in range(100):
            if not bp.status()['running']:
                break
            time.sleep(0.05)

        st = bp.status()
        self.assertFalse(st['running'])
        self.assertEqual(st['done'], 262)
        self.assertEqual(st['progress_pct'], 100.0)

        with closing(store.connect(self.db_path)) as db:
            all_plats = store.list_platforms(db)
            self.assertEqual({p['id']: (p['enabled'], p['engine'], p['adapter']) for p in all_plats}, before)
            self.assertTrue(all(p['probe_category'] for p in all_plats))


class V3HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'http_v3.sqlite3'
        store.init(self.db_path)
        self.srv = make_server(self.db_path, 0)
        self.port = self.srv.server_port
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def _req(self, path, data=None):
        url = f'http://127.0.0.1:{self.port}{path}'
        if data is None:
            with request.urlopen(url, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        body = json.dumps(data).encode()
        req = request.Request(url, data=body, headers={'Content-Type': 'application/json', 'X-Tender-Local': '1'})
        with request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())

    def test_v3_http_roundtrip(self):
        self._req('/api/demo', {})
        code, res = self._req('/api/notices?sort=score')
        self.assertEqual(code, 200)
        self.assertGreaterEqual(res['high_match'], 1)
        scores = [r['match_score'] for r in res['rows']]
        self.assertEqual(scores, sorted(scores, reverse=True))

        # Rotation status + efficiency series
        code, rot = self._req('/api/rotation/status')
        self.assertEqual(code, 200)
        self.assertIn('rotation', rot)
        self.assertIn('efficiency_series', rot)

        # Trigger baseline full probe via HTTP
        code, pr = self._req('/api/prober/start', {'mode': 'baseline'})
        self.assertEqual(code, 200)
        for _ in range(100):
            _, st = self._req('/api/prober/status')
            if not st['running']:
                break
            time.sleep(0.05)
        self.assertEqual(st['done'], 262)


if __name__ == '__main__':
    unittest.main()
