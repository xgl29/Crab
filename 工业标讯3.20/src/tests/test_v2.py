"""工业标讯工作台 V2.2 端到端测试：严格关键词过滤、浏览器双引擎、ccgp去新闻与日期兜底、时间段筛选、防重文件中心。"""
import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib import request

from tender import imports, jobs, sources, store
from tender.server import make_server


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        val = self.responses[url]
        if isinstance(val, Exception):
            raise val
        return val


class V22CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'test.sqlite3'
        self.files_dir = Path(self.tmp.name) / 'custom_downloads'
        store.init(self.db_path)
        with closing(store.connect(self.db_path)) as db, db:
            store.update_settings(db, {'files_dir': str(self.files_dir)})

    def tearDown(self):
        self.tmp.cleanup()

    def test_strict_keyword_filter_blocks_irrelevant_notices(self):
        # 模拟中国政府采购网混入食堂食材、医院洗涤、水利部新闻 + 1条真实工业状态监测公告
        list_url = 'https://www.ccgp.gov.cn/cggg/zygg/gkzb/index.htm'
        url_food = 'https://www.ccgp.gov.cn/cggg/zygg/gkzb/202612/t20261201_1001.htm'
        url_news = 'https://www.ccgp.gov.cn/xw/202612/t20261201_2002.htm'
        url_match = 'https://www.ccgp.gov.cn/cggg/zygg/gkzb/202612/t20261201_3003.htm'
        list_html = f'''
        <html><body>
          <a href="{url_food}">国家税务总局某局2027年食堂食材配送服务采购项目公开招标公告</a>
          <a href="{url_news}">水利部印发评标专家库和评标专家管理暂行办法_中国政府采购网</a>
          <a href="{url_match}">某热电厂空压机振动监测与故障诊断系统采购项目公开招标公告</a>
        </body></html>
        '''
        # 注意：正文故意不写"发布时间："，验证 URL 日期兜底提取 2026-12-01
        detail_match = '''
        <html><body>
          <h1>某热电厂空压机振动监测与故障诊断系统采购项目公开招标公告</h1>
          <p>项目编号：CCGP-2026-3003</p>
          <p>采购人：华北热电有限公司</p>
          <p>采购需求：对厂区压缩机与风机加装振动监测与故障诊断传感器。</p>
        </body></html>
        '''
        # 只测中央公开招标栏
        with closing(store.connect(self.db_path)) as db, db:
            store.update_platform(db, 'ccgp', {'scopes': {'中央公开招标': list_url}})
        client = FakeClient({list_url: list_html, url_match: detail_match})
        res = jobs.run(self.db_path, 'ccgp', pages=1, limit=10, client=client, allow_browser_open=False)
        self.assertEqual(res['status'], '完成')
        self.assertEqual(res['added'], 1)
        # 食堂食材在列表阶段被关键词预筛跳过，未请求其详情；新闻链接直接被 ccgp 规则排除
        self.assertNotIn(url_food, client.calls)
        self.assertNotIn(url_news, client.calls)
        with closing(store.connect(self.db_path)) as db:
            rows = store.current(db)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['project_no'], 'CCGP-2026-3003')
            self.assertEqual(rows[0]['published'], '2026-12-01')
            self.assertIn('设备状态监测', rows[0]['tags'])

    def test_empty_dynamic_list_escalates_to_intervention(self):
        # 模拟全国平台返回动态空壳 HTML（有导航菜单但无公告链接）-> 自动生成待人工处理接管任务
        list_url = 'https://www.ggzy.gov.cn/deal/dealList.html'
        shell_html = '<html><body><nav>全国公共资源交易平台 工程建设 政府采购 全部省份</nav><div id="t_list"></div></body></html>'
        client = FakeClient({list_url: shell_html})
        res = jobs.run(self.db_path, 'ggzy', pages=1, limit=5, client=client, allow_browser_open=False)
        self.assertEqual(res['status'], '待人工处理')
        self.assertIn('intervention_id', res)
        with closing(store.connect(self.db_path)) as db:
            intervs = store.list_interventions(db, status='待处理')
            self.assertEqual(len(intervs), 1)
            self.assertEqual(intervs[0]['kind'], 'spa_dynamic')

    def test_crawl_date_range_filter(self):
        list_url = 'http://njggzy.nanjing.gov.cn/njweb/'
        url_old = 'http://njggzy.nanjing.gov.cn/njweb/jyxx/20260915/detail_old.html'
        url_in = 'http://njggzy.nanjing.gov.cn/njweb/jyxx/20261120/detail_in.html'
        list_html = f'''
        <html><body>
          <a href="{url_old}">旧项目泵站润滑改造招标公告</a>
          <a href="{url_in}">南京江北水务泵站机电设备润滑改造及振动监测采购招标公告</a>
        </body></html>
        '''
        detail_in_html = '''
        <html><body>
          <h1>南京江北水务泵站机电设备润滑改造及振动监测采购招标公告</h1>
          <p>发布时间：2026-11-20</p>
          <p>项目编号：NJGC-2026-8899</p>
          <p>采购人：南京江北水务有限公司</p>
          <p>招标范围：对泵站6台立式离心泵实施集中润滑系统改造，并加装轴承振动监测传感器。</p>
        </body></html>
        '''
        client = FakeClient({list_url: list_html, url_in: detail_in_html})
        res = jobs.run(
            self.db_path, 'p_市040', pages=1, limit=10, client=client,
            allow_browser_open=False, date_from='2026-11-01', date_to='2026-11-30',
        )
        self.assertEqual(res['added'], 1)
        self.assertNotIn(url_old, client.calls)
        self.assertEqual(res['skipped'], 1)

    def test_custom_dir_and_duplicate_download_prevention(self):
        with closing(store.connect(self.db_path)) as db, db:
            imports.sample(db)
            rows = store.current(db)
            n1, n2 = rows[0]['id'], rows[1]['id']
            sample_bytes = b'Pump lubrication upgrade technical specification.'
            fetch_calls = []

            def fake_fetcher(url):
                fetch_calls.append(url)
                return sample_bytes, 'tech_spec.txt'

            r1 = imports.download_attachment(db, n1, 'https://example.org/files/spec_v1.txt', fetcher=fake_fetcher)
            self.assertEqual(r1['status'], 'saved')
            self.assertTrue(Path(r1['local_path']).is_file())
            r2 = imports.download_attachment(db, n1, 'https://example.org/files/spec_v1.txt', fetcher=fake_fetcher)
            self.assertEqual(r2['status'], 'duplicate')
            self.assertEqual(len(fetch_calls), 1)
            r3 = imports.download_attachment(db, n2, 'https://example.org/mirror/spec_copy.txt', fetcher=fake_fetcher)
            self.assertEqual(r3['local_path'], r1['local_path'])

    def test_purge_unmatched_notices(self):
        with closing(store.connect(self.db_path)) as db, db:
            imports.sample(db)
            candidates = store.cleanup_candidates(db)
            self.assertEqual(len(candidates), 1)
            self.assertIn('基坑', candidates[0]['title'])
            res = store.purge_unmatched_notices(db, [r['id'] for r in candidates])
            self.assertEqual(res['hidden'], 1)
            self.assertEqual(len(store.current(db)), 5)
            self.assertEqual(len(store.current(db, include_hidden=True)), 6)


class V22HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'http.sqlite3'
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

    def test_http_v22_endpoints(self):
        self._req('/api/demo', {})
        code, runs = self._req('/api/runs')
        self.assertEqual(code, 200)
        self.assertIn('browser_status', runs)
        self.assertIn('active_rules', runs)
        self.assertEqual(runs['settings']['only_save_matched'], '1')
        self.assertEqual(runs['settings']['filter_on_discover'], '1')

        _, preview = self._req('/api/notices/cleanup-preview', {})
        code, result = self._req('/api/notices/purge-unmatched', {'ids': [r['id'] for r in preview['rows']]})
        self.assertEqual(code, 200)
        self.assertEqual(result['hidden'], 1)
        _, restored = self._req('/api/notices/restore-hidden', {})
        self.assertEqual(restored['restored'], 1)


if __name__ == '__main__':
    unittest.main()
