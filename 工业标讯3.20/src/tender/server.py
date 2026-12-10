"""仅监听回环地址的 V3.1 半自动管理台和 JSON API。"""
import base64
import binascii
import csv
import json
import os
import re
import subprocess
import sys
import threading
import traceback
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from . import browser, extract, imports, jobs, prober, scheduler, store
from .resources import read_resource

def filtered(rows, params):
    q = params.get('q', [''])[0].lower().strip()
    d_from = params.get('date_from', [''])[0].strip()
    d_to = params.get('date_to', [''])[0].strip()
    out = []
    for r in rows:
        if q and q not in ' '.join((r['title'], r['project_no'], r['buyer'], r['lot'], r.get('source_name', ''))).lower():
            continue
        if not all(not params.get(k, [''])[0] or r[k] == params[k][0] for k in ('review', 'stage', 'source')):
            continue
        if params.get('tag', [''])[0] and params['tag'][0] not in r['tags']:
            continue
        pub = (r.get('published') or '')[:10]
        if d_from and (not pub or pub < d_from):
            continue
        if d_to and (not pub or pub > d_to):
            continue
        out.append(r)
    return out

def _open_local_folder(target_path: Path):
    folder = target_path.parent if target_path.is_file() else target_path
    folder.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith('win'):
        os.startfile(str(folder))
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', str(folder)])
    else:
        subprocess.Popen(['xdg-open', str(folder)])

def make_server(path, port):
    active = set()
    lock = threading.Lock()
    rot_sched = scheduler.RotationScheduler(path)
    batch_prober = prober.BatchProber(path)

    def start_crawl_thread(source, pages=1, limit=20, retry=False, date_from=None, date_to=None, intervention=None):
        with lock:
            if source in active:
                raise ValueError('该平台作业正在执行')
            active.add(source)

        def worker():
            try:
                res = jobs.run(path, source, pages, limit, retry=retry, date_from=date_from, date_to=date_to,
                               resume=intervention[1:] if intervention else None)
                with closing(store.connect(path)) as db, db:
                    if res['detail_checked']:
                        scheduler.record_efficiency(db, res['detail_checked'], res['added'] + res['changed'])
                    if intervention:
                        iid, _, target = intervention
                        if target in res['fetched_urls']:
                            store.resolve_intervention(db, iid, '已成功读取原接管页面')
                        else:
                            db.execute("UPDATE interventions SET note=? WHERE id=? AND status='待处理'",
                                       ('续采未完成原页面。' + res['message'][:400], iid))
            except Exception:
                traceback.print_exc()
            finally:
                with lock:
                    active.discard(source)

        threading.Thread(target=worker, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def send(self, status, data, mime, extra=None):
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header(
                'Content-Security-Policy',
                "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            )
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def js(self, status, data):
            self.send(status, json.dumps(data, ensure_ascii=False).encode(), 'application/json; charset=utf-8')

        def valid_host(self):
            return self.headers.get('Host', '') in (f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}')

        def do_GET(self):
            if not self.valid_host():
                return self.js(403, {'error': '仅允许本机地址'})
            try:
                self.get_route()
            except ValueError as exc:
                self.js(400, {'error': str(exc)})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                traceback.print_exc()
                self.js(500, {'error': '读取失败，请查看控制台'})

        def get_route(self):
            parts = urlsplit(self.path)
            u = parts.path
            params = parse_qs(parts.query)
            assets = {
                '/': ('web/index.html', 'text/html; charset=utf-8'),
                '/app.js': ('web/app.js', 'text/javascript; charset=utf-8'),
                '/style.css': ('web/style.css', 'text/css; charset=utf-8'),
            }
            if u in assets:
                f, mime = assets[u]
                return self.send(200, read_resource(f), mime)
            if u == '/template.csv':
                return self.send(
                    200,
                    read_resource('examples/人工导入模板.csv'),
                    'text/csv; charset=utf-8',
                    {'Content-Disposition': 'attachment; filename="import_template.csv"'},
                )
            with closing(store.connect(path)) as db:
                if u in ('/api/notices', '/export.csv'):
                    sort_by = params.get('sort', ['score'])[0]
                    all_rows = store.current(db, sort_by=sort_by)
                    rows = filtered(all_rows, params)
                    if u == '/export.csv':
                        return self.send(200, imports.export(rows), 'text/csv; charset=utf-8', {'Content-Disposition': 'attachment; filename="tenders.csv"'})
                    start = max(0, int(params.get('offset', ['0'])[0]))
                    pending_interv = db.execute("SELECT COUNT(*) FROM interventions WHERE status='待处理'").fetchone()[0]
                    files_count = db.execute('SELECT COUNT(*) FROM files').fetchone()[0]
                    rules = [r['name'] for r in store.list_keyword_rules(db) if r['enabled']]
                    sources_list = sorted({(r['source'], r.get('source_name') or r['source']) for r in all_rows})
                    return self.js(200, dict(
                        total=len(rows),
                        all=len(all_rows),
                        pending=sum(r['review'] == '待复核' for r in all_rows),
                        matched=sum(bool(r['tags']) for r in all_rows),
                        unmatched=sum(not r['tags'] for r in all_rows),
                        cleanup_count=len(store.cleanup_candidates(db, all_rows)),
                        hidden_count=db.execute('SELECT count(*) FROM notice WHERE hidden=1').fetchone()[0],
                        high_match=sum(r['match_score'] >= 70 for r in all_rows),
                        pending_interventions=pending_interv,
                        files_count=files_count,
                        tags=rules,
                        sources=[{'id': s[0], 'name': s[1]} for s in sources_list],
                        rows=rows[start:start + 50],
                    ))
                if m := re.fullmatch(r'/api/notices/(\d+)', u):
                    return self.js(200, store.info(db, int(m[1])))
                if m := re.fullmatch(r'/api/files/(\d+)', u):
                    row = db.execute('SELECT name,content FROM files WHERE id=?', (int(m[1]),)).fetchone()
                    if not row:
                        return self.js(404, {'error': '文件不存在'})
                    return self.send(200, row['content'], 'application/octet-stream', {'Content-Disposition': "attachment; filename*=UTF-8''" + quote(row['name'], safe='')})
                if u == '/api/files':
                    q = params.get('q', [''])[0]
                    return self.js(200, dict(files=store.list_all_files(db, q=q), settings=store.get_settings(db)))
                if u == '/api/rotation/status':
                    return self.js(200, dict(
                        rotation=rot_sched.status(),
                        efficiency_series=scheduler.get_efficiency_series(db, limit=12),
                    ))
                if u == '/api/prober/status':
                    return self.js(200, batch_prober.status())
                if u == '/api/runs':
                    with lock:
                        running = list(active)
                    enabled_platforms = store.list_platforms(db, enabled_only=True)
                    active_rules = [r for r in store.list_keyword_rules(db) if r['enabled']]
                    return self.js(200, dict(
                        active=running,
                        settings=store.get_settings(db),
                        browser_status=browser.playwright_status(),
                        rotation=rot_sched.status(),
                        prober=batch_prober.status(),
                        efficiency_series=scheduler.get_efficiency_series(db, limit=12),
                        active_rules=active_rules,
                        platforms=[store.public_platform(p) for p in enabled_platforms],
                        runs=[dict(x) for x in db.execute("SELECT r.*, COALESCE(p.name, r.source) AS source_name FROM run r LEFT JOIN platforms p ON r.source=p.id ORDER BY r.id DESC LIMIT 100")],
                        queue=[dict(x) for x in db.execute('SELECT source,status,count(*) AS n FROM queue GROUP BY source,status')],
                        failed=[dict(x) for x in db.execute("SELECT q.source,COALESCE(p.name,q.source) AS source_name,q.url,q.title,q.error FROM queue q LEFT JOIN platforms p ON q.source=p.id WHERE q.status='失败' ORDER BY q.last_try DESC LIMIT 40")],
                    ))
                if u == '/api/platforms':
                    grade = params.get('grade', [''])[0]
                    q = params.get('q', [''])[0]
                    pcat = params.get('probe_category', [''])[0]
                    enabled_only = params.get('enabled', [''])[0] == '1'
                    plats = store.list_platforms(db, enabled_only=enabled_only, grade=grade, q=q, probe_category=pcat)
                    counts = {r['grade']: r['n'] for r in db.execute('SELECT grade, COUNT(*) AS n FROM platforms GROUP BY grade')}
                    pcat_counts = {r['probe_category']: r['n'] for r in db.execute("SELECT probe_category, COUNT(*) AS n FROM platforms WHERE probe_category!='' GROUP BY probe_category")}
                    enabled_cnt = db.execute('SELECT COUNT(*) FROM platforms WHERE enabled=1').fetchone()[0]
                    return self.js(200, dict(platforms=[store.public_platform(p) for p in plats], total=len(plats), enabled_count=enabled_cnt, grades=counts, probe_categories=pcat_counts))
                if u == '/api/interventions':
                    status = params.get('status', [''])[0]
                    return self.js(200, dict(items=store.list_interventions(db, status=status), settings=store.get_settings(db)))
                if u == '/api/keywords':
                    return self.js(200, dict(rules=store.list_keyword_rules(db), settings=store.get_settings(db)))
            return self.js(404, {'error': '路径不存在'})

        def do_POST(self):
            origin = self.headers.get('Origin')
            if not self.valid_host() or self.headers.get('X-Tender-Local') != '1' or (origin and origin != 'http://' + self.headers['Host']):
                return self.js(403, {'error': '仅接受本机管理台操作'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length < 1 or length > 21 * 1024 * 1024:
                    raise ValueError('请求体大小无效')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('需要JSON对象')
                u = urlsplit(self.path).path
                if u == '/api/rotation/start':
                    st = rot_sched.start(
                        date_from=str(data.get('date_from', '')).strip(),
                        date_to=str(data.get('date_to', '')).strip(),
                        pages_per_turn=int(data.get('pages_per_turn', 2)),
                        batch_limit=int(data.get('batch_limit', 15)),
                        interval_sec=int(data.get('interval_sec', 2)),
                        max_rounds=int(data.get('max_rounds', 3)),
                        max_workers=int(data.get('max_workers', 4)),
                    )
                    return self.js(200, {'rotation': st, 'message': '半自动轮动采集已启动'})
                if u == '/api/rotation/stop':
                    st = rot_sched.stop()
                    return self.js(200, {'rotation': st, 'message': '正在停止轮动采集'})
                if u == '/api/prober/start':
                    mode = str(data.get('mode', 'live'))
                    if mode not in ('live', 'baseline'):
                        raise ValueError('测试模式仅支持 live 或 baseline')
                    st = batch_prober.start(mode=mode)
                    return self.js(200, {'prober': st, 'message': '站点一键可采性全测已启动'})

                with closing(store.connect(path)) as db, db:
                    if u == '/api/demo':
                        result = imports.sample(db)
                    elif u == '/api/notices/cleanup-preview':
                        rows = store.cleanup_candidates(db)
                        result = {'rows': [{'id': r['id'], 'title': r['title']} for r in rows]}
                    elif u == '/api/notices/purge-unmatched':
                        result = store.purge_unmatched_notices(db, [int(key) for key in data.get('ids', [])])
                    elif u == '/api/notices/restore-hidden':
                        result = store.restore_hidden_notices(db)
                    elif u == '/api/browser/test':
                        result = browser.test_browser()
                    elif u == '/api/notices/batch-download':
                        ids = [int(x) for x in data.get('ids', []) if str(x).isdigit()]
                        if not ids:
                            raise ValueError('请先勾选至少一条公告')
                        downloaded, linked, skipped, failed = 0, 0, 0, 0
                        failures = []
                        for nid in ids:
                            row = db.execute(
                                'SELECT n.source, v.record FROM notice n JOIN version v ON n.id=v.notice_id AND n.current_version=v.rev WHERE n.id=?',
                                (nid,),
                            ).fetchone()
                            if not row:
                                continue
                            rec = json.loads(row['record'])
                            p = db.execute('SELECT cookie,host FROM platforms WHERE id=?', (row['source'],)).fetchone()
                            for att in (rec.get('attachments') or []):
                                try:
                                    with db:
                                        r_dl = imports.download_attachment(
                                            db, nid, att['url'], att.get('name', ''),
                                            cookie=p['cookie'] if p else '', cookie_host=p['host'] if p else '',
                                        )
                                    if r_dl['status'] == 'duplicate':
                                        skipped += 1
                                    elif r_dl['status'] == 'linked':
                                        linked += 1
                                    else:
                                        downloaded += 1
                                except Exception as exc:
                                    failed += 1
                                    if len(failures) < 10:
                                        failures.append(f'公告 {nid} · {att.get("name") or att.get("url")} · {exc}')
                        message = f'附件处理完成：保存 {downloaded}，复用关联 {linked}，已关联 {skipped}，失败 {failed}'
                        result = {'downloaded': downloaded, 'linked': linked, 'skipped': skipped, 'failed': failed,
                                  'failures': failures, 'message': message}
                    elif u == '/api/import':
                        result = imports.read_csv(db, base64.b64decode(data['data'], validate=True))
                    elif u == '/api/file':
                        result = imports.add_file(db, int(data['id']), data['name'], base64.b64decode(data['data'], validate=True))
                    elif u == '/api/files/download':
                        nid = int(data['notice_id'])
                        url = str(data['url'])
                        hint = str(data.get('name', ''))
                        row = db.execute(
                            """SELECT v.record, p.cookie, p.host FROM notice n JOIN version v
                               ON n.id=v.notice_id AND n.current_version=v.rev
                               LEFT JOIN platforms p ON n.source=p.id WHERE n.id=?""", (nid,),
                        ).fetchone()
                        if not row or url not in {a['url'] for a in json.loads(row['record']).get('attachments', [])}:
                            raise ValueError('请选择该公告正文中记录的附件链接，其他附件可手工上传')
                        result = imports.download_attachment(
                            db, nid, url, hint_name=hint, cookie=row['cookie'] or '',
                            cookie_host=row['host'] or '', refresh=bool(data.get('refresh')),
                        )
                    elif u == '/api/files/open-dir':
                        st = store.get_settings(db)
                        target = Path(data.get('path') or st['files_dir'])
                        try:
                            _open_local_folder(target)
                            result = {'path': str(target), 'message': f'已尝试打开本地目录：{target}'}
                        except Exception as exc:
                            result = {'path': str(target), 'message': f'当前环境无法拉起文件管理器（路径：{target}）：{exc}'}
                    elif u == '/api/review':
                        store.review(db, int(data['id']), data['status'], str(data.get('note', ''))[:3000])
                        result = {'message': '复核已记录'}
                    elif u == '/api/crawl':
                        source = data['source']
                        pages = int(data.get('pages', 1))
                        limit = int(data.get('limit', 20))
                        store.get_platform(db, source)
                        if not (1 <= pages <= 20 and 1 <= limit <= 300):
                            raise ValueError('页数或详情上限无效')
                        start_crawl_thread(source, pages, limit, retry=bool(data.get('retry')), date_from=data.get('date_from', None), date_to=data.get('date_to', None))
                        result = {'message': '采集作业已提交'}
                    elif u == '/api/platforms/update':
                        plat = store.update_platform(db, data['id'], data)
                        result = {'platform': store.public_platform(plat), 'message': '平台配置已保存'}
                    elif u == '/api/platforms/add':
                        plat = store.add_custom_platform(db, data)
                        result = {'platform': store.public_platform(plat), 'message': '已新增平台并启用'}
                    elif u == '/api/platforms/probe':
                        plat = store.get_platform(db, data['id'])
                        result = prober.probe_single_live(plat)
                        db.execute('UPDATE platforms SET probe_category=?,probe_status=?,last_probe=? WHERE id=?',
                                   (result['category'], result['status'][:200], store.now(), plat['id']))
                    elif u == '/api/keywords/save':
                        rule = store.upsert_keyword_rule(db, data)
                        result = {'rule': rule, 'message': '关键词规则已保存'}
                    elif u == '/api/keywords/delete':
                        store.delete_keyword_rule(db, int(data['id']))
                        result = {'message': '关键词规则已删除'}
                    elif u == '/api/keywords/reset':
                        rules = store.reset_keyword_rules(db)
                        result = {'rules': rules, 'message': '已恢复默认四类工业关键词规则'}
                    elif u == '/api/keywords/test':
                        rules = store.list_keyword_rules(db)
                        text = str(data.get('text', ''))
                        hits = extract.analyze({'title': text.splitlines()[0] if text.strip() else '', 'body': text}, rules)
                        score, kws = extract.compute_match_score(text.splitlines()[0] if text.strip() else '', hits, rules)
                        result = {'hits': hits, 'tags': sorted({h['tag'] for h in hits}), 'match_score': score, 'keywords': kws}
                    elif u == '/api/keywords/reanalyze':
                        counts = store.reanalyze_all(db)
                        result = {**counts, 'message': f"已重算 {counts['versions_reanalyzed']} 个公告版本与 {counts['files_reanalyzed']} 份附件"}
                    elif u == '/api/settings':
                        st = store.update_settings(db, data)
                        result = {'settings': st, 'message': '设置已保存'}
                    elif u == '/api/interventions/open':
                        iid = int(data['id'])
                        row = db.execute('SELECT url FROM interventions WHERE id=?', (iid,)).fetchone()
                        if not row:
                            raise ValueError('接管记录不存在')
                        try:
                            webbrowser.open(row['url'])
                        except Exception:
                            pass
                        result = {'url': row['url'], 'message': '已尝试调用本机浏览器打开目标网页'}
                    elif u == '/api/interventions/cookie':
                        iid = int(data['id'])
                        cookie = str(data.get('cookie', '')).strip()
                        if not cookie:
                            raise ValueError('请输入从浏览器复制的 Cookie 字符串')
                        row = db.execute('SELECT source, scope, url FROM interventions WHERE id=?', (iid,)).fetchone()
                        if not row:
                            raise ValueError('接管记录不存在')
                        plat = store.get_platform(db, row['source'])
                        if not jobs.credential_url(row['url'], plat['host']):
                            raise ValueError('请通过配置的平台 HTTPS 原站提交网页 HTML，跨域凭证无法用于续采')
                        store.update_platform(db, row['source'], {'cookie': cookie})
                        db.commit()
                        if data.get('retry', True):
                            start_crawl_thread(row['source'], pages=1, limit=20, intervention=(iid, row['scope'], row['url']))
                        result = {'message': '凭证已保存。原页面成功读取后会更新待办结果'}
                    elif u == '/api/interventions/html':
                        iid = int(data['id'])
                        html = str(data.get('html', ''))
                        if data.get('file_b64'):
                            raw = base64.b64decode(data['file_b64'], validate=True)
                            html = raw.decode('utf-8', errors='replace')
                        row = db.execute('SELECT source, url FROM interventions WHERE id=?', (iid,)).fetchone()
                        if not row:
                            raise ValueError('接管记录不存在')
                        res = jobs.ingest_manual_html(db, row['source'], data.get('url') or row['url'], html, mode=data.get('mode', 'auto'))
                        store.resolve_intervention(db, iid, res['message'])
                        result = res
                    elif u == '/api/interventions/resolve':
                        store.resolve_intervention(db, int(data['id']), str(data.get('note', '已人工确认'))[:300])
                        result = {'message': '已标记为已处理'}
                    elif u == '/api/interventions/simulate':
                        result = jobs.simulate_intervention(db, data.get('source', 'ccgp'))
                    else:
                        return self.js(404, {'error': '操作不存在'})
                self.js(200, result)
            except (ValueError, TypeError, KeyError, binascii.Error, csv.Error) as exc:
                self.js(400, {'error': str(exc)})
            except Exception as exc:
                traceback.print_exc()
                self.js(400, {'error': '操作未提交：' + str(exc)[:200]})

    return ThreadingHTTPServer(('127.0.0.1', port), Handler)
