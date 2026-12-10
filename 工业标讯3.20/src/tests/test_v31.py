"""V3.0 自检问题的回归样本。所有数据及附件写入临时目录。"""
import hashlib
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from tender import extract, imports, jobs, prober, scheduler, store
from test_v2 import FakeClient
from test_v3 import V3HttpTests as _HTTP


LIST = 'https://www.bidding.csg.cn/zbgg/index.jhtml'
PAGE2 = LIST.replace('index', 'index_2')
FIRST = LIST.replace('index', '1200453155')
SECOND = LIST.replace('index', '1200453156')
TITLE = '广东电网某厂循环水泵轴承及备件采购项目公告'
GENERIC_TITLE = '招标公告-中国南方电网-供应链统一服务平台'


def detail_html(title=TITLE, published='2026-11-12', body='采购循环水泵轴承、机械密封及检修备件，用于工厂转动设备维护。'):
    return (f'<title>{GENERIC_TITLE}</title><div>首页</div><div>{title}</div>'
            f'<p>发布时间：{published}</p><p>项目编号：TEST-2026-001</p>'
            f'<p>采购人：某热电厂</p><p>采购需求：{body}</p>')


def listing(items, next_url=''):
    links = ''.join(f'<a href="{u}">{title}</a>' for u, title in items)
    return links + (f'<a href="{next_url}">下一页</a>' if next_url else '')


class V31Regression(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'tenders.sqlite3'
        store.init(self.path)
        self.db = store.connect(self.path)
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute('UPDATE platforms SET enabled=0')
            store.update_platform(self.db, 'csg', {'scopes': {'招标': LIST}, 'enabled': 1})
            store.update_settings(self.db, {'files_dir': str(self.root / 'attachments')})

    def test_cleanup_protects_lot_dates_and_manual_review(self):
        with self.db:
            imports.sample(self.db)
            pit = next(r for r in store.current(self.db) if '基坑' in r['title'])
            store.review(self.db, pit['id'], '跟进', '核实包件')
            self.assertEqual(store.purge_unmatched_notices(self.db, [pit['id'], 5])['hidden'], 0)
            dates = {d['lot']: d['date'] for d in store.info(self.db, 4)['lot_dates']}
            self.assertEqual(dates, {'包1': '2026-12-10 09:00', '包2': '2026-12-14 15:00'})
            self.assertEqual(store.info(self.db, pit['id'])['history'][0]['notes'], '核实包件')

    def test_migrate_v1_files_table_and_preserve_records(self):
        # 用旧版附件 DDL 装入完整公告、附件和复核记录后执行两遍迁移。
        with self.db:
            imports.sample(self.db)
            store.review(self.db, 1, '跟进', '从旧库迁移')
            self.db.execute('DROP TABLE file_links')
            self.db.execute('DROP INDEX files_url_idx')
            self.db.execute('ALTER TABLE files DROP COLUMN source_url')
            self.db.execute('ALTER TABLE files DROP COLUMN local_path')
            payload = '旧版附件'.encode()
            self.db.execute('INSERT INTO files(notice_id,name,hash,content,created) VALUES(?,?,?,?,?)',
                            (1, '旧版.txt', hashlib.sha256(payload).hexdigest(), payload, store.now()))
        for _ in range(2):
            store.init(self.path)
        self.assertEqual(len(store.current(self.db)), 6)
        self.assertEqual(store.info(self.db, 1)['history'][0]['notes'], '从旧库迁移')
        self.assertEqual(self.db.execute('SELECT content FROM files').fetchone()[0], payload)
        self.assertEqual(self.db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_expand_dates_and_keep_lifecycle_event(self):
        with self.db:
            store.update_settings(self.db, {'strict_lifecycle_filter': '0'})
        change = '项目递交时间延期公告'
        fx = FakeClient({LIST: listing([(FIRST, TITLE), (SECOND, change)]), FIRST: detail_html(),
                         SECOND: detail_html(change, '2026-11-23', '投标截止时间调整为2026年12月14日 15:00，其他要求详见原公告。')})
        a = jobs.run(self.path, 'csg', client=fx, date_from='2026-11-20')
        self.assertEqual(a['added'], 1)  # 无关键词的延期公告仍保留
        b = jobs.run(self.path, 'csg', client=fx, date_from='2026-11-01')
        self.assertEqual(b['added'], 1)
        self.assertEqual(len(store.current(self.db)), 2)

    def test_list_skips_reeligible_after_policy_change(self):
        neutral = '某电厂生产材料公开采购公告'
        fx = FakeClient({LIST: listing([(FIRST, neutral)]), FIRST: detail_html(neutral)})
        self.assertEqual(jobs.run(self.path, 'csg', client=fx)['detail_checked'], 0)
        with self.db:
            store.update_settings(self.db, {'filter_on_discover': '0'})
        self.assertEqual(jobs.run(self.path, 'csg', client=fx)['added'], 1)

    def test_rotation_advances_next_page_and_reports_actual_steps(self):
        fx = FakeClient({LIST: listing([(FIRST, TITLE)], PAGE2), PAGE2: listing([(SECOND, TITLE)]),
                         FIRST: detail_html(), SECOND: detail_html()})
        rot = scheduler.RotationScheduler(self.path)
        rot.start(pages_per_turn=1, max_rounds=4, interval_sec=0, runner=lambda *a, **kw: jobs.run(*a, client=fx, **kw))
        rot._thread.join(5)
        self.assertEqual(fx.calls.count(PAGE2), 1)
        self.assertEqual(rot.status()['added'], 2)
        self.assertEqual(rot.status()['completed_steps'], 3)
        self.assertEqual(rot.status()['total_steps'], 4)

    def test_stop_between_detail_requests(self):
        stop = threading.Event()
        client = FakeClient({LIST: listing([(FIRST, TITLE), (SECOND, TITLE)]), FIRST: detail_html()})
        get = client.get
        def fetch(url):
            html = get(url)
            if url == FIRST:
                stop.set()
            return html
        client.get = fetch
        result = jobs.run(self.path, 'csg', client=client, stop_event=stop)
        self.assertEqual(result['status'], '已停止')
        self.assertNotIn(SECOND, client.calls)

    def test_same_url_links_and_refreshes(self):
        url = 'https://example.org/shared.txt'
        with self.db:
            imports.sample(self.db)
            reads = []
            def fetch(url):
                reads.append(url)
                return f'水泵轴承座及备件采购，第{len(reads)}版'.encode(), '清单.txt'
            first = imports.download_attachment(self.db, 1, url, fetcher=fetch)
            self.assertEqual(store.info(self.db, 2)['downloaded_urls'], [])
            second = imports.download_attachment(self.db, 2, url, fetcher=fetch)
            self.assertEqual(second['status'], 'linked')
            self.assertEqual(first['local_path'], second['local_path'])
            self.assertEqual(reads, [url])
            self.assertEqual(len(store.info(self.db, 2)['file_evidence']), 1)
            latest = imports.download_attachment(self.db, 2, url, fetcher=fetch, refresh=True)
            self.assertNotEqual(latest['local_path'], first['local_path'])
            self.assertEqual(len(store.info(self.db, 2)['files']), 2)

    def test_parses_project_title_and_checks_detail_during_probe(self):
        plat = store.get_platform(self.db, 'csg')
        doc = detail_html()
        result = extract.detail('csg', FIRST, doc, TITLE)
        self.assertEqual(result['title'], TITLE)
        self.assertTrue(result['body'].startswith('发布时间'))
        portal = listing([(FIRST, TITLE), (SECOND, TITLE)])
        self.assertEqual(prober.probe_single_live(plat, FakeClient({LIST: portal, FIRST: doc}))['category'],
                         prober.CAT_STATIC)
        self.assertNotEqual(prober.probe_single_live(plat, FakeClient({LIST: portal, FIRST: '<title>门户</title>'}))['category'],
                            prober.CAT_STATIC)

    def test_efficiency_includes_same_and_bucket_includes_year(self):
        rot = scheduler.RotationScheduler(self.path)
        rot.start(interval_sec=0, max_rounds=1, runner=lambda *a, **k: {'added': 1, 'same': 9, 'detail_checked': 10})
        rot._thread.join(5)
        self.assertEqual(rot.status()['efficiency_pct'], 10.0)
        self.assertEqual(scheduler.get_efficiency_series(self.db)[0]['efficiency_pct'], 10.0)
        self.assertNotEqual(scheduler.ten_min_bucket(datetime(2026, 12, 4)), scheduler.ten_min_bucket(datetime(2027, 12, 4)))

    def test_credentials_are_limited_to_https_origin(self):
        self.assertTrue(jobs.credential_url(FIRST, 'www.bidding.csg.cn'))
        self.assertFalse(jobs.credential_url('https://static.bidding.csg.cn/file.pdf', 'www.bidding.csg.cn'))
        self.assertFalse(jobs.credential_url('http://www.bidding.csg.cn/file.pdf', 'www.bidding.csg.cn'))


class V31Http(unittest.TestCase):
    setUp = _HTTP.setUp
    tearDown = _HTTP.tearDown
    _req = _HTTP._req

    def test_cookie_is_not_returned_by_platform_apis(self):
        _, result = self._req('/api/platforms/update', {'id': 'csg', 'enabled': True, 'cookie': 'demo=placeholder'})
        self.assertTrue(result['platform']['has_cookie'])
        self.assertNotIn('cookie', result['platform'])
        for endpoint in ('/api/platforms', '/api/runs'):
            _, result = self._req(endpoint)
            target = next(p for p in result['platforms'] if p['id'] == 'csg')
            self.assertTrue(target['has_cookie'])
            self.assertNotIn('cookie', target)

del _HTTP
