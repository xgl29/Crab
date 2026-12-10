"""V3.2.0 优化专项回归测试：严格变更过滤、排除词防误报、宽容robots、onclick发现、并发轮动与262站点迁移。"""
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tender import extract, jobs, scheduler, sources, store
from test_v2 import FakeClient


class V32OptimizationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'tenders.sqlite3'
        store.init(self.path)
        self.db = store.connect(self.path)
        self.addCleanup(self.db.close)

    def test_strict_lifecycle_blocks_unrelated_but_keeps_tracked_project(self):
        lst = 'https://www.bidding.csg.cn/zbgg/index.jhtml'
        p1 = 'https://www.bidding.csg.cn/zbgg/20001.jhtml'
        p2 = 'https://www.bidding.csg.cn/zbgg/20002.jhtml'
        p3 = 'https://www.bidding.csg.cn/zbgg/20003.jhtml'
        t1 = '某电厂主风机振动监测与故障诊断系统招标公告'
        t2 = '某园区食堂保洁服务中标结果公告'
        t3 = '项目编号 ZB2026-8888 递交时间延期变更公告'
        html1 = f'<h1>{t1}</h1><p>发布时间：2026-12-01</p><p>项目编号：ZB2026-8888</p><p>招标人：某电厂</p><p>招标范围：主风机振动在线监测与故障诊断。</p>'
        html2 = f'<h1>{t2}</h1><p>发布时间：2026-12-02</p><p>项目编号：OTHER-9999</p><p>招标人：某物业</p><p>中标结果：食堂保洁服务中标。</p>'
        html3 = f'<h1>{t3}</h1><p>发布时间：2026-12-03</p><p>项目编号：ZB2026-8888</p><p>招标人：某电厂</p><p>投标截止时间延期至2026年12月20日 10:00。</p>'
        with self.db:
            self.db.execute('UPDATE platforms SET enabled=0')
            store.update_platform(self.db, 'csg', {'scopes': {'招标': lst}, 'enabled': 1})
        fx = FakeClient({
            lst: f'<a href="{p1}">{t1}</a><a href="{p2}">{t2}</a><a href="{p3}">{t3}</a>',
            p1: html1,
            p2: html2,
            p3: html3,
        })
        # 第一轮先入库主招标公告，无关食堂中标结果公告被直接跳过
        r1 = jobs.run(self.path, 'csg', client=fx)
        self.assertEqual(r1['added'], 1)
        self.assertNotIn(p2, fx.calls)
        # 第二轮因 ZB2026-8888 已在台账中，其对应的延期变更公告被精准关联入库
        r2 = jobs.run(self.path, 'csg', client=fx)
        rows = store.current(self.db)
        titles = [r['title'] for r in rows]
        self.assertIn(t1, titles)
        self.assertIn(t3, titles)
        self.assertNotIn(t2, titles)

    def test_tightened_keywords_reject_noise_and_match_core_domains(self):
        # 噪音应被拦截
        self.assertEqual(extract.labels('某大学智慧校园智能化系统建设项目'), [])
        self.assertEqual(extract.labels('某化工厂烟气在线监测CEMS运维项目'), [])
        self.assertEqual(extract.labels('中国中煤2026年度进口润滑油(脂)集中采购项目'), [])
        self.assertFalse(extract.matches_discovery_keywords('某小学智慧校园智能化建设招标公告'))
        self.assertFalse(extract.matches_discovery_keywords('某园区烟气在线监测设备采购公告'))
        # 核心业务应精准命中
        self.assertIn('设备状态监测', extract.labels('煤矿主通风机PHM预测性维护及故障诊断系统'))
        self.assertIn('设备润滑改造', extract.labels('热轧机干油集中润滑系统升级改造项目'))
        self.assertIn('设备智能化改造', extract.labels('选煤厂无人值守智能巡检与PLC控制系统改造'))

    def test_graceful_robots_allows_html_or_403_robots(self):
        plat = store.get_platform(self.db, 'ind_ccteg')
        web = jobs.PublicWeb(plat, interval=0)
        with patch.object(web, 'read', return_value='<!doctype html><html><body>404 Not Found</body></html>'):
            # 不应因 /robots.txt 返回 HTML 而抛出 Pause
            web.check('https://cg.ccteg.cn/cms/channel/ywgg1hw/index.htm')

    def test_onclick_links_and_enterprise_detail_fields(self):
        plat = {'id': 'ind_test', 'host': 'bidding.example.com', 'adapter': 'generic_html'}
        list_html = """
        <ul>
          <li onclick="window.open('/cms/channel/10086.html')">某钢厂轧机集中润滑改造项目询比公告</li>
          <div data-href="/detail/20261205/999.html">某电厂引风机振动在线监测系统招标公告</div>
        </ul>
        """
        items, _ = sources.discover(plat, 'https://bidding.example.com/list.html', list_html)
        self.assertEqual(len(items), 2)
        det_html = """
        <h1>某钢厂轧机集中润滑改造项目询比公告</h1>
        <p>发布日期：2026-12-05</p>
        <p>询比人：某某钢铁有限公司</p>
        <p>采购范围：对2号热轧机组进行集中润滑系统升级改造，含智能分配器与油气润滑站。</p>
        """
        rec = extract.detail('ind_test', 'https://bidding.example.com/cms/channel/10086.html', det_html)
        self.assertEqual(rec['buyer'], '某某钢铁有限公司')
        self.assertIn('设备润滑改造', [h['tag'] for h in extract.analyze(rec)])

    def test_concurrent_rotation_runs_sites_in_parallel_and_skips_blocked(self):
        with self.db:
            self.db.execute('UPDATE platforms SET enabled=0')
            self.db.execute("UPDATE platforms SET enabled=1 WHERE id IN ('ind_chng','ind_cgnpc','ind_ccteg')")
        seen_calls = []
        active_now = 0
        max_concurrent = 0
        lock = threading.Lock()

        def fake_runner(db_path, source, **kw):
            nonlocal active_now, max_concurrent
            with lock:
                seen_calls.append(source)
                active_now += 1
                max_concurrent = max(max_concurrent, active_now)
            time.sleep(0.08)
            with lock:
                active_now -= 1
            if source == 'ind_chng':
                return {'status': '待人工处理', 'added': 0, 'changed': 0, 'skipped': 0, 'same': 0, 'found': 0, 'errors': 1, 'detail_checked': 0, 'has_more': False}
            return {'status': '完成', 'added': 1, 'changed': 0, 'skipped': 0, 'same': 0, 'found': 1, 'errors': 0, 'detail_checked': 1, 'has_more': True}

        rot = scheduler.RotationScheduler(self.path)
        rot.start(max_rounds=2, interval_sec=0, max_workers=3, runner=fake_runner)
        rot._thread.join(5)
        st = rot.status()
        self.assertGreaterEqual(max_concurrent, 2)
        # ind_chng 第1轮受阻后第2轮自动跳过，仅执行1次；其余两站各执行2次
        self.assertEqual(seen_calls.count('ind_chng'), 1)
        self.assertEqual(seen_calls.count('ind_cgnpc'), 2)
        self.assertEqual(st['added'], 4)

    def test_v320_migration_adds_21_industrial_platforms_and_cleanup_catches_orphan_results(self):
        plats = store.list_platforms(self.db)
        self.assertEqual(len(plats), 262)
        ids = {p['id'] for p in plats}
        for must_id in ('ind_chng', 'ind_cgnpc', 'ind_ccteg', 'ind_ansteel', 'ind_cncecyc', 'ind_whchem'):
            self.assertIn(must_id, ids)

        # 验证孤立的无关中标结果公告可被一键清理识别并隐藏
        with self.db:
            nid, _ = store.save(self.db, {
                'source': 'csg',
                'url': 'https://www.bidding.csg.cn/zbgg/999999.jhtml',
                'title': '某办公楼食堂保洁服务中标结果公告',
                'body': '招标人：某物业公司。中标结果：食堂保洁服务项目已完成评标并公示。',
                'project_no': 'ORPHAN-001',
                'published': '2026-12-01',
            })
            cands = store.cleanup_candidates(self.db)
            self.assertIn(nid, [c['id'] for c in cands])
            res = store.purge_unmatched_notices(self.db, [nid])
            self.assertEqual(res['hidden'], 1)


if __name__ == '__main__':
    unittest.main()
