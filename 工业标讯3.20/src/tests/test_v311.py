"""分类同义词、合写截止时间和旧版台账升级回归。"""
import unittest
from contextlib import closing
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from tender import extract, imports, jobs, store
from test_v2 import FakeClient


SOURCE = 'https://www.chnenergybidding.com.cn'
LIST = SOURCE + '/bidweb/001/001002/001002003/1.html'
DETAIL = SOURCE + '/bidweb/001/001002/001002003/20261204/e6c91840-b051-4acf-9696-677a356e5ae6.html'
TITLE = '大渡河公司流域设备状态智能检测平台建设公开招标项目招标公告'
BODY = (
    '项目招标编号为：CEZB260510015，招标人为国能大渡河瀑布沟发电有限公司。\n'
    '招标范围：建设设备状态智能检测平台。\n'
    '招标文件购买截止时间2026-12-09 16:00:00。\n'
    '投标文件递交的截止时间（投标截止时间，下同）及开标时间为2026-12-28 16:00:00（北京时间）。'
)
DATES = {'购标截止': ['2026-12-09 16:00'], '投标截止': ['2026-12-28 16:00'], '开标时间': ['2026-12-28 16:00']}


class V311Regression(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'tenders.sqlite3'
        store.init(self.path)

    def test_title_and_sentence_use_new_synonyms_without_expanding_generic_detection(self):
        for phrase in extract.CONDITION_ALIASES:
            with self.subTest(phrase=phrase):
                self.assertTrue(extract.matches_discovery_keywords(f'某电站{phrase}平台采购公告'))
                self.assertIn('设备状态监测', extract.labels('建设' + phrase + '平台'))
        self.assertNotIn('设备状态监测', extract.labels('市政设备外观质量智能检测'))
        self.assertNotIn('设备状态监测', extract.labels('地表形变及设备状态智能检测'))

    def test_joint_deadline_and_opening_and_purchase_are_distinct_fields(self):
        self.assertEqual(extract.deadlines(BODY), DATES)
        self.assertEqual(extract.deadlines('投标文件提交的截止时间与开标时间 （北京时间） 为 2026年12月20日 08:15。'),
                         {'投标截止': ['2026-12-20 08:15'], '开标时间': ['2026-12-20 08:15']})

    def test_separate_events_with_different_times_do_not_get_merged(self):
        self.assertEqual(extract.deadlines('投标文件的递交截止时间：2026-12-20 08:00，开标时间为2026-12-20 09:00。'),
                         {'投标截止': ['2026-12-20 08:00'], '开标时间': ['2026-12-20 09:00']})
        self.assertEqual(extract.deadlines('投标截止时间以公告为准，开标时间为2026-12-20 09:00。'),
                         {'开标时间': ['2026-12-20 09:00']})

    def test_offline_energy_path_from_title_to_saved_dates(self):
        listing = f'<a href="{DETAIL}">{TITLE}</a>'
        html = f'<h1>{TITLE}</h1><p>发布时间：2026-12-04 14:59:59</p>' + ''.join(
            f'<p>{escape(line)}</p>' for line in BODY.splitlines()
        )
        with closing(store.connect(self.path)) as db, db:
            store.update_platform(db, 'energy', {'scopes': {'服务': LIST}, 'enabled': 1})
        result = jobs.run(self.path, 'energy', client=FakeClient({LIST: listing, DETAIL: html}))
        self.assertEqual((result['added'], result['detail_checked']), (1, 1))
        with closing(store.connect(self.path)) as db:
            [record] = store.current(db)
            self.assertEqual(record['project_no'], 'CEZB260510015')
            self.assertIn('设备状态监测', record['tags'])
            self.assertEqual(record['dates'], DATES)
            self.assertEqual(store.info(db, record['id'])['lot_dates'][0]['date'], '2026-12-28 16:00')
            self.assertIn('2026-12-28 16:00', imports.export([record]).decode('utf-8-sig'))

    def _make_old(self, custom):
        with closing(store.connect(self.path)) as db, db:
            db.execute("DELETE FROM settings WHERE key='_migration_v311_extraction'")
            rule = next(r for r in store.list_keyword_rules(db) if r['name'] == '设备状态监测')
            for k, v in extract.LEGACY_CONDITION_TERMS.items():
                rule[k] = v
            if custom:
                rule['must_any'] = '我的专用关键词'
            store.upsert_keyword_rule(db, rule)
            record = dict(source='energy', url=DETAIL, title=TITLE, body=BODY,
                          project_no='CEZB260510015', published='2026-12-04')
            nid, _ = store.save(db, {**record, 'body': BODY + '\n首版。'})
            store.save(db, record)
            store.review(db, nid, '跟进', '保留备注')
            db.execute("UPDATE notice SET hidden=1 WHERE id=?", (nid,))
            db.execute("UPDATE version SET dates=? WHERE notice_id=?",
                       (store.pack({k: v for k, v in DATES.items() if k != '投标截止'}), nid))
        return nid

    def test_existing_default_rules_and_saved_deadlines_migrate_without_changing_review(self):
        nid = self._make_old(custom=False)
        store.init(self.path)
        with closing(store.connect(self.path)) as db:
            self.assertEqual(store.current(db), [])
            [r] = store.current(db, include_hidden=True)
            self.assertIn('设备状态监测', r['tags'])
            self.assertEqual((r['review'], r['note'], r['rev']), ('跟进', '保留备注', 2))
            detail = store.info(db, nid)
            self.assertEqual(len(detail['history']), 1)
            self.assertEqual([v['dates'] for v in detail['versions']], [DATES, DATES])
            self.assertEqual(detail['versions'][0]['record']['body'], BODY)
            start = list(map(tuple, db.execute('SELECT * FROM version ORDER BY rev')))
        store.init(self.path)
        with closing(store.connect(self.path)) as db:
            self.assertEqual(list(map(tuple, db.execute('SELECT * FROM version ORDER BY rev'))), start)

    def test_custom_rule_is_not_overwritten_but_missing_deadline_is_migrated(self):
        nid = self._make_old(custom=True)
        store.init(self.path)
        with closing(store.connect(self.path)) as db:
            rule = next(r for r in store.list_keyword_rules(db) if r['name'] == '设备状态监测')
            self.assertEqual(rule['must_any'], '我的专用关键词')
            self.assertEqual(store.info(db, nid)['versions'][0]['dates'], DATES)
