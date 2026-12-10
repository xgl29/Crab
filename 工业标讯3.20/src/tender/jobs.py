"""采集调度引擎（V3.2）：HTTP+浏览器双引擎、RFC9309宽容robots与SSL兼容、严格生命周期过滤、时间段筛选与防重附件下载。"""
import gzip
import hashlib
import re
import sqlite3
import ssl
import time
import uuid
import webbrowser
import zlib
from contextlib import closing
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib import error, request, robotparser
from urllib.parse import urljoin, urlsplit
from .browser import BrowserAccessRequired, BrowserClient, playwright_status
from .extract import analyze, detail, matches_discovery_keywords, stage
from .imports import download_attachment
from .sources import allowed, credential_url, discover
from .store import (
    TZ,
    connect,
    get_platform,
    get_settings,
    list_keyword_rules,
    now,
    record_intervention,
    save,
    pack,
    tracked_project_nos,
    validate_iso_date,
)

AGENT = 'IndustrialTenderMonitor/3.2'
BROWSER_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'

LOGIN_URL_RE = re.compile(r'(?:login|signin|passport|sso|auth|captcha|verify|waf|validate)', re.I)
CAPTCHA_BODY_RE = re.compile(
    r'请输入验证码|滑块验证|滑动验证|安全验证|人机验证|点击验证|访问过于频繁|访问被拒绝|Access Denied|阿里云盾|请开启\s*JavaScript|Checking your browser|行为验证',
    re.I,
)
LOGIN_BODY_RE = re.compile(
    r'<input[^>]+type=["\']?password|请先登录|用户登录|扫码登录|会员登录|CA登录|登录后查看|请登录后继续',
    re.I,
)
URL_DATE_RE = re.compile(r'(?:/|t)(20\d{2})[-_/]?([01]\d)[-_/]?([0-3]\d)(?:[/_\.]|$)')

class Pause(Exception):
    def __init__(self, message, until=None):
        super().__init__(message)
        self.until = until

class Cancelled(Exception):
    pass

class InterventionRequired(Pause):
    """遇到网页验证、登录墙、WAF拦截或动态渲染页时抛出，转入人工接管流程。"""
    def __init__(self, kind: str, url: str, message: str, scope: str = ''):
        super().__init__(message)
        self.kind = kind
        self.url = url
        self.scope = scope

def _extract_hint_date(url: str) -> str:
    m = URL_DATE_RE.search(url or '')
    if m:
        cand = f'{m[1]}-{m[2]}-{m[3]}'
        try:
            datetime.strptime(cand, '%Y-%m-%d')
            return cand
        except ValueError:
            pass
    return ''

def _in_date_range(pub_date: str, date_from: str, date_to: str) -> bool:
    d = (pub_date or '').strip()[:10]
    if len(d) < 10:
        return True
    if date_from and d < date_from:
        return False
    if date_to and d > date_to:
        return False
    return True

def retry_time(raw):
    try:
        return time.time() + max(1, int(raw))
    except (ValueError, TypeError):
        try:
            return parsedate_to_datetime(raw).timestamp()
        except (ValueError, TypeError, OverflowError):
            return time.time() + 3600

def _decode_body(body: bytes, header_charset: str | None) -> str:
    if header_charset:
        return body.decode(header_charset, errors='replace')
    m = re.search(rb'charset\s*=\s*["\']?([a-zA-Z0-9_-]+)', body[:4096], re.I)
    if m:
        enc = m[1].decode('ascii', errors='ignore').lower()
        if enc in ('gb2312', 'gbk'):
            enc = 'gb18030'
        try:
            return body.decode(enc, errors='replace')
        except LookupError:
            pass
    try:
        return body.decode('utf-8')
    except UnicodeDecodeError:
        return body.decode('gb18030', errors='replace')

def _decompress_body(body: bytes, content_encoding: str | None) -> bytes:
    ce = (content_encoding or '').lower().strip()
    if 'gzip' in ce:
        try:
            return gzip.decompress(body)
        except OSError:
            return body
    if 'deflate' in ce:
        try:
            return zlib.decompress(body)
        except zlib.error:
            try:
                return zlib.decompress(body, -zlib.MAX_WBITS)
            except zlib.error:
                return body
    return body

class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

class PublicWeb:
    def __init__(self, platform: dict, interval=0.6):
        self.platform = platform
        self.source = platform['id']
        self.interval = interval
        self.last = 0.0
        self.robots = {}
        self.cookie = (platform.get('cookie') or '').strip()
        self.ua = (platform.get('user_agent') or '').strip() or BROWSER_UA
        self.opener = request.build_opener(NoRedirect())
        self._insecure_opener = None

    def _get_insecure_opener(self):
        if self._insecure_opener is None:
            ctx = ssl._create_unverified_context()
            self._insecure_opener = request.build_opener(NoRedirect(), request.HTTPSHandler(context=ctx))
        return self._insecure_opener

    def _open_request(self, q, timeout=12):
        try:
            return self.opener.open(q, timeout=timeout)
        except error.URLError as exc:
            # 国内部分政务/国企招采平台存在中间证书链不完整问题，SSL 校验证书失败时自动降级重试
            if isinstance(exc.reason, ssl.SSLError) or 'CERTIFICATE_VERIFY_FAILED' in str(exc):
                return self._get_insecure_opener().open(q, timeout=timeout)
            raise
        except ssl.SSLError:
            return self._get_insecure_opener().open(q, timeout=timeout)

    def read(self, url, robots=False, redirects=0):
        if not robots and not allowed(self.platform, url):
            raise Pause('站外地址未纳入此平台范围')
        time.sleep(max(0, self.interval - (time.monotonic() - self.last)))
        self.last = time.monotonic()
        parsed = urlsplit(url)
        headers = {
            'User-Agent': self.ua,
            'Accept': 'text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'Accept-Encoding': 'gzip, deflate',
        }
        if not robots and parsed.scheme and parsed.netloc:
            headers['Referer'] = f'{parsed.scheme}://{parsed.netloc}/'
        try:
            q = request.Request(url, headers=headers)
            if self.cookie and not robots and not redirects and credential_url(url, self.platform['host']):
                q.add_unredirected_header('Cookie', self.cookie)
            with self._open_request(q, timeout=12) as r:
                body = r.read(3_500_001)
                if len(body) > 3_500_000:
                    raise ValueError('页面超过3.5MB')
                body = _decompress_body(body, r.headers.get('Content-Encoding'))
                return _decode_body(body, r.headers.get_content_charset())
        except error.HTTPError as e:
            if robots and e.code in (400, 401, 403, 404, 405, 410, 500, 502, 503):
                return ''
            if e.code in (301, 302, 303, 307, 308) and redirects < 5:
                dest = urljoin(url, e.headers.get('Location', ''))
                if not robots and LOGIN_URL_RE.search(dest):
                    raise InterventionRequired('login', dest, f'页面跳转至登录或验证地址，请人工操作：{dest}')
                if not robots:
                    self.check(dest)
                return self.read(dest, robots, redirects + 1)
            if e.code == 429:
                raise Pause('HTTP 429，已记录退避时间；Retry-After=' + str(e.headers.get('Retry-After', '未提供')), retry_time(e.headers.get('Retry-After')))
            if e.code == 401:
                raise InterventionRequired('login', url, 'HTTP 401 需要登录，已转入人工接管')
            if e.code == 403:
                raise InterventionRequired('waf', url, 'HTTP 403 访问被拒绝/需人工验证，已转入人工接管')
            raise

    def check(self, url):
        if not allowed(self.platform, url):
            raise Pause('地址超出平台配置域名范围')
        parsed = urlsplit(url)
        scheme = parsed.scheme or 'https'
        netloc = parsed.netloc or self.platform['host']
        origin = f'{scheme}://{netloc}'
        if origin not in self.robots:
            robots_url = f'{origin}/robots.txt'
            rule = ''
            try:
                rule = self.read(robots_url, robots=True)
            except (Pause, InterventionRequired, OSError, ValueError):
                # 按 RFC 9309：robots.txt 不可达或返回异常时视为未设置限制，不中断正常站点采集
                rule = ''
            low_rule = rule.lower()
            if '<html' in low_rule or '<!doctype' in low_rule:
                # 许多国内站点对 /robots.txt 返回自定义 HTML 404/首页，按未配置处理
                rule = ''
            parser = robotparser.RobotFileParser()
            parser.parse(rule.splitlines())
            self.robots[origin] = parser
            self.interval = max(self.interval, min(5.0, parser.crawl_delay(AGENT) or 0))
            rate = parser.request_rate(AGENT)
            if rate and rate.requests:
                self.interval = max(self.interval, min(5.0, rate.seconds / rate.requests))
        if not self.robots[origin].can_fetch(AGENT, url):
            raise Pause('robots.txt 限制此路径，建议改用人工浏览导入')

    def get(self, url):
        self.check(url)
        body = self.read(url)
        if len(body) < 35000 and CAPTCHA_BODY_RE.search(body):
            raise InterventionRequired('captcha', url, '检测到网页验证码或访问安全拦截，需跳转用户操作')
        if len(body) < 40000 and LOGIN_BODY_RE.search(body) and not re.search(r'招标公告|采购公告|项目编号', body):
            raise InterventionRequired('login', url, '页面要求用户登录或会员权限，需跳转用户操作')
        stripped = re.sub(r'<script[\s\S]*?</script>|<style[\s\S]*?</style>|<[^>]+>|\s+', '', body, flags=re.I)
        if len(stripped) < 60 and re.search(r'id=["\'](?:app|root)["\']|__NEXT_DATA__|window\.__INITIAL_STATE__', body, re.I):
            raise InterventionRequired('spa_dynamic', url, '页面为前端动态渲染，请使用浏览器引擎或打开后回传网页')
        return body

    def close(self):
        pass

def acquire(db, source, owner):
    ts = time.time()
    with db:
        db.execute('DELETE FROM leases WHERE until<?', (ts,))
        try:
            db.execute('INSERT INTO leases VALUES(?,?,?)', (source, owner, ts + 900))
        except sqlite3.IntegrityError:
            raise ValueError('该平台已有作业正在执行')
        db.execute("UPDATE run SET status='中断',finish=? WHERE source=? AND finish IS NULL", (now(), source))
        return db.execute("INSERT INTO run(source,start,status) VALUES(?,?,'运行中')", (source, now())).lastrowid

def _open_browser_safe(url: str):
    try:
        webbrowser.open(url)
    except Exception:
        pass

def run(path, source, pages=1, limit=20, client=None, retry=False, allow_browser_open=True, date_from=None, date_to=None, *, historical=False, refresh_home=True, stop_event=None, resume=None):
    if not (1 <= pages <= 20 and 1 <= limit <= 300):
        raise ValueError('页数或详情上限超出范围')
    owner = uuid.uuid4().hex
    with closing(connect(path)) as db:
        platform = get_platform(db, source)
        settings = get_settings(db)
        rules = list_keyword_rules(db)
        only_save_matched = settings.get('only_save_matched', '1') == '1'
        filter_on_discover = settings.get('filter_on_discover', '1') == '1'
        strict_lifecycle = settings.get('strict_lifecycle_filter', '1') == '1'
        auto_open = allow_browser_open and (settings.get('auto_open_browser') == '1')
        auto_dl = settings.get('auto_download_attachments') == '1'
        pw_ok = playwright_status()['available']
        tracked_nos = tracked_project_nos(db, source)

        eff_engine = platform.get('engine', 'auto')
        if settings.get('browser_engine') == 'browser':
            eff_engine = 'browser'
        elif settings.get('browser_engine') == 'http':
            eff_engine = 'http'
        headless = settings.get('browser_headless', '1') == '1'

        eff_from = (settings.get('crawl_date_from', '') if date_from is None else str(date_from)).strip()
        eff_to = (settings.get('crawl_date_to', '') if date_to is None else str(date_to)).strip()
        eff_from = validate_iso_date(eff_from, '采集起始日期')
        eff_to = validate_iso_date(eff_to, '采集结束日期')
        filter_key = hashlib.sha256(pack([eff_from, eff_to, only_save_matched, filter_on_discover, strict_lifecycle, rules]).encode()).hexdigest()
        if eff_from and eff_to and eff_from > eff_to:
            raise ValueError('采集起始日期不能晚于结束日期')

        browser_client = None
        browser_policy = PublicWeb(platform)
        browser_last = 0.0
        if client is not None:
            active_client = client
        elif eff_engine == 'browser' and pw_ok:
            browser_client = BrowserClient(platform, headless=headless, interactive=auto_open)
            active_client = browser_client
        else:
            active_client = PublicWeb(platform)

        job = acquire(db, source, owner)
        count = dict(found=0, added=0, changed=0, same=0, skipped=0, errors=0, detail_checked=0)
        has_more = False
        fetched_urls = []
        issues = []
        status = '完成'
        intervention_id = None

        def check_cancelled():
            if stop_event is not None and stop_event.is_set():
                raise Cancelled

        def touch():
            check_cancelled()
            with db:
                if not db.execute('UPDATE leases SET until=? WHERE source=? AND owner=?', (time.time() + 900, source, owner)).rowcount:
                    raise Pause('作业租约已失效')

        def get_page(target_url):
            nonlocal browser_last
            if active_client is browser_client:
                browser_policy.check(target_url)
                wait = max(0, browser_policy.interval - (time.monotonic() - browser_last))
                if stop_event is not None:
                    if stop_event.wait(wait):
                        raise Cancelled
                else:
                    time.sleep(wait)
                browser_last = time.monotonic()
                try:
                    return browser_client.get(target_url)
                except BrowserAccessRequired as exc:
                    if exc.retry_after:
                        raise Pause(str(exc), retry_time(exc.retry_after)) from exc
                    raise InterventionRequired('login', target_url, str(exc)) from exc
            return active_client.get(target_url)

        def fetch_with_fallback(target_url, scope_name, is_list=False):
            nonlocal browser_client, active_client
            try:
                html = get_page(target_url)
            except InterventionRequired as exc:
                # 遇到 SPA 动态渲染、HTTP 403(waf) 或基础验证码时，自动降级到本机浏览器引擎尝试读取
                if exc.kind not in ('spa_dynamic', 'waf', 'captcha') or client is not None or eff_engine == 'http' or not pw_ok or browser_client:
                    raise
                browser_client = BrowserClient(platform, headless=headless, interactive=auto_open)
                active_client = browser_client
                html = get_page(target_url)
            if not is_list:
                return html, None
            try:
                return html, discover(platform, target_url, html)
            except ValueError:
                if client is None and eff_engine != 'http' and pw_ok and not browser_client:
                    browser_client = BrowserClient(platform, headless=headless, interactive=auto_open)
                    active_client = browser_client
                    html = get_page(target_url)
                    try:
                        return html, discover(platform, target_url, html)
                    except ValueError:
                        pass
                raise InterventionRequired('spa_dynamic', target_url, '列表未识别到公告，请检查栏目或回传网页', scope=scope_name)

        def _matches_tracked(title: str) -> bool:
            if not tracked_nos or not title:
                return False
            up = title.upper()
            return any(pno in up for pno in tracked_nos)

        def eligible(title, target):
            hint = _extract_hint_date(target)
            if not _in_date_range(hint, eff_from, eff_to):
                return False
            if not filter_on_discover:
                return True
            if stage(title) in ('变更', '终止', '候选', '结果'):
                if not strict_lifecycle:
                    return True
                return matches_discovery_keywords(title, rules) or _matches_tracked(title)
            return matches_discovery_keywords(title, rules)

        try:
            if client is None and eff_engine == 'browser' and not pw_ok:
                raise Pause('尚未安装 Playwright，请安装后验证浏览器启动，或选择 HTTP/人工导入')
            if platform['adapter'] == 'manual_assist' and not platform.get('cookie'):
                entry = platform.get('entry_url') or platform.get('alt_url') or ''
                raise InterventionRequired('login', entry, '请在获授权后浏览公告并导入 HTML，或提交本平台 HTTPS 会话')

            backoff = db.execute('SELECT until FROM cooldown WHERE source=?', (source,)).fetchone()
            if backoff and backoff[0] > time.time():
                raise Pause('仍在退避期，至 ' + datetime.fromtimestamp(backoff[0], TZ).isoformat(timespec='seconds'))

            if not retry and not (resume and resume[0] == '详情'):
                scopes = platform.get('scopes') or ({'默认入口': platform['entry_url']} if platform.get('entry_url') else {})
                if resume and resume[0] != '详情':
                    scopes = {resume[0] or '接管页面': resume[1]}
                if not scopes:
                    raise ValueError('该平台未配置采集入口网址')
                for name, first in scopes.items():
                    if not first:
                        continue
                    scan_key = hashlib.sha256(pack([first, filter_key]).encode()).hexdigest()
                    cursor = db.execute(
                        'SELECT next_url FROM history_scan WHERE source=? AND name=? AND config_key=?',
                        (source, name, scan_key),
                    ).fetchone() if historical else None
                    if historical:
                        url = cursor['next_url'] if cursor else first
                        if not url and refresh_home:
                            url = first
                    else:
                        checkpoint = db.execute('SELECT checkpoint FROM scopes WHERE source=? AND name=?', (source, name)).fetchone()
                        url = first if resume else ((checkpoint[0] if checkpoint else '') or first)

                    seen = set()
                    while url and url not in seen and len(seen) < pages:
                        seen.add(url)
                        touch()
                        try:
                            _, (items, nxt) = fetch_with_fallback(url, name, is_list=True)
                            fetched_urls.append(url)
                            if nxt in seen or nxt == first:
                                nxt = None
                            dates = [_extract_hint_date(target) for target in items]
                            if eff_from and dates and all(d and d < eff_from for d in dates):
                                nxt = None
                            with db:
                                for target, title in items.items():
                                    accepted = eligible(title, target)
                                    state = '待采集' if accepted else '列表跳过'
                                    inserted = db.execute(
                                        "INSERT OR IGNORE INTO queue(source,url,title,seen,status,filter_key) VALUES(?,?,?,?,?,?)",
                                        (source, target, title, now(), state, filter_key),
                                    ).rowcount
                                    promoted = 0
                                    if not inserted and accepted:
                                        promoted = db.execute(
                                            "UPDATE queue SET status='待采集' WHERE source=? AND url=? AND status='列表跳过'",
                                            (source, target),
                                        ).rowcount
                                    count['found'] += (inserted if accepted else 0) + promoted
                                    count['skipped'] += int(not accepted)
                                    db.execute('UPDATE queue SET seen=?,title=? WHERE source=? AND url=?', (now(), title, source, target))
                                db.execute('INSERT OR REPLACE INTO scopes VALUES(?,?,?,?)', (source, name, None, now()))
                                if historical:
                                    db.execute('INSERT OR REPLACE INTO history_scan VALUES(?,?,?,?)',
                                               (source, name, scan_key, nxt or ''))
                            url = nxt
                        except Exception as exc:
                            with db:
                                if historical:
                                    db.execute('INSERT OR REPLACE INTO history_scan VALUES(?,?,?,?)',
                                               (source, name, scan_key, url))
                                else:
                                    db.execute('INSERT INTO scopes(source,name,checkpoint) VALUES(?,?,?) ON CONFLICT(source,name) DO UPDATE SET checkpoint=excluded.checkpoint', (source, name, url))
                            if isinstance(exc, InterventionRequired):
                                exc.scope = name
                                exc.url = url
                            if isinstance(exc, (Pause, Cancelled)):
                                raise
                            count['errors'] += 1
                            issues.append(f'{name}列表：{exc}')
                            break
                    has_more |= bool(historical and url)

                with db:
                    skipped_rows = db.execute(
                        "SELECT url,title,status,published FROM queue WHERE source=? AND filter_key!=? AND status IN ('列表跳过','范围外跳过','关键词跳过')",
                        (source, filter_key),
                    ).fetchall()
                    for row in skipped_rows:
                        if row['status'] == '列表跳过':
                            enqueue = eligible(row['title'], row['url'])
                        elif row['status'] == '范围外跳过':
                            enqueue = _in_date_range(row['published'], eff_from, eff_to)
                        else:
                            enqueue = True
                        db.execute('UPDATE queue SET status=?,filter_key=? WHERE source=? AND url=?',
                                   ('待采集' if enqueue else row['status'], filter_key, source, row['url']))

            cutoff = (datetime.now(TZ) - timedelta(days=2)).isoformat(timespec='seconds')
            condition = "status='失败'" if retry else "(status IN ('待采集','失败') OR (status='完成' AND last_try<? AND seen>=?))"
            args = (source,) if retry else (source, cutoff, (datetime.now(TZ) - timedelta(days=7)).isoformat(timespec='seconds'))
            if resume and resume[0] == '详情':
                condition = "url=? AND status='失败'"
                args = (source, resume[1])
            pending = db.execute(
                'SELECT * FROM queue WHERE source=? AND ' + condition + " ORDER BY CASE status WHEN '待采集' THEN 0 WHEN '失败' THEN 1 ELSE 2 END, last_try, rowid LIMIT ?",
                (*args, limit),
            ).fetchall()
            for item in pending:
                touch()
                try:
                    html, _ = fetch_with_fallback(item['url'], '详情', is_list=False)
                    record = detail(source, item['url'], html, item['title'])
                    fetched_urls.append(item['url'])
                    count['detail_checked'] += 1
                    published = record.get('published', '')[:10]
                    if not _in_date_range(record.get('published', ''), eff_from, eff_to):
                        with db:
                            db.execute("UPDATE queue SET status='范围外跳过',last_try=?,attempts=attempts+1,error=?,published=?,filter_key=? WHERE source=? AND url=?", (now(), f"发布日期 {record.get('published')} 不在设定时间段内", published, filter_key, source, item['url']))
                        count['skipped'] += 1
                        continue
                    # 严格关键词过滤：未命中已启用业务主题则不入库；
                    # 变更/终止/候选/结果公告在开启严格生命周期过滤时，仅当命中关键词或属于已入库跟踪项目编号时才保留。
                    hits = analyze(record, rules)
                    is_lifecycle = record['stage'] in ('变更', '终止', '候选', '结果')
                    pno = (record.get('project_no') or '').strip().upper()
                    keep_lifecycle = is_lifecycle and ((not strict_lifecycle) or (bool(pno) and pno in tracked_nos))
                    if only_save_matched and not hits and not keep_lifecycle:
                        with db:
                            db.execute("UPDATE queue SET status='关键词跳过',last_try=?,attempts=attempts+1,error='未命中已启用关键词',published=?,filter_key=? WHERE source=? AND url=?", (now(), published, filter_key, source, item['url']))
                        count['skipped'] += 1
                        continue
                    with db:
                        nid, what = save(db, record)
                        db.execute("UPDATE queue SET status='完成',last_try=?,attempts=attempts+1,error='' WHERE source=? AND url=?", (now(), source, item['url']))
                    if pno:
                        tracked_nos.add(pno)
                    count[what] += 1
                    if auto_dl and record.get('attachments'):
                        for att in record['attachments'][:5]:
                            check_cancelled()
                            try:
                                with db:
                                    download_attachment(db, nid, att['url'], att.get('name', ''), cookie=platform.get('cookie', ''), cookie_host=platform['host'])
                            except Exception as exc:
                                count['errors'] += 1
                                issues.append(f'公告 {nid} 附件 {att.get("name") or att["url"]}：{exc}')
                except Cancelled:
                    raise
                except InterventionRequired as exc:
                    exc.scope = '详情'
                    exc.url = item['url']
                    with db:
                        db.execute("UPDATE queue SET status='失败',last_try=?,attempts=attempts+1,error=? WHERE source=? AND url=?", (now(), str(exc), source, item['url']))
                    raise
                except Exception as exc:
                    with db:
                        db.execute("UPDATE queue SET status='失败',last_try=?,attempts=attempts+1,error=? WHERE source=? AND url=?", (now(), str(exc), source, item['url']))
                    if isinstance(exc, Pause):
                        raise
                    count['errors'] += 1
                    issues.append('详情：' + str(exc))
            has_more |= bool(db.execute("SELECT 1 FROM queue WHERE source=? AND status='待采集' LIMIT 1", (source,)).fetchone())
        except Cancelled:
            status = '已停止'
        except InterventionRequired as exc:
            status = '待人工处理'
            count['errors'] += 1
            issues.append(str(exc))
            with db:
                intervention_id = record_intervention(db, source, exc.scope, exc.url, exc.kind, str(exc))
            if auto_open and exc.url:
                _open_browser_safe(exc.url)
        except Pause as exc:
            status = '已暂停'
            count['errors'] += 1
            issues.append(str(exc))
            if exc.until:
                with db:
                    db.execute('INSERT OR REPLACE INTO cooldown VALUES(?,?)', (source, exc.until))
        except Exception as exc:
            status = '失败'
            count['errors'] += 1
            issues.append(str(exc))
        finally:
            if browser_client is not None:
                browser_client.close()

        if issues and status == '完成':
            status = '部分失败'
        notes = []
        if eff_from or eff_to:
            notes.append(f'时间段[{eff_from or "不限"}~{eff_to or "不限"}]')
        if only_save_matched:
            notes.append('严格入库' + ('+严格变更过滤' if strict_lifecycle else ''))
        if browser_client is not None:
            notes.append('浏览器引擎')
        notes.extend(issues)
        msg = ' / '.join([x for x in notes if x])[:1600]
        with db:
            db.execute(
                'UPDATE run SET finish=?,status=?,found=?,added=?,changed=?,same=?,skipped=?,errors=?,detail_checked=?,message=? WHERE id=?',
                (now(), status, count['found'], count['added'], count['changed'], count['same'], count['skipped'], count['errors'], count['detail_checked'], msg, job),
            )
            db.execute('DELETE FROM leases WHERE source=? AND owner=?', (source, owner))
        res = dict(id=job, status=status, **count, message=msg, has_more=has_more, fetched_urls=fetched_urls)
        if intervention_id:
            res['intervention_id'] = intervention_id
        return res

def ingest_manual_html(db, source: str, url: str, html: str, mode: str = 'auto') -> dict:
    platform = get_platform(db, source)
    if not html or len(html.strip()) < 30:
        raise ValueError('回传的网页内容过短')
    if mode in ('auto', 'detail'):
        try:
            rec = detail(source, url, html)
            nid, what = save(db, rec)
            db.execute("UPDATE queue SET status='完成',last_try=?,error='' WHERE source=? AND url=?", (now(), source, url))
            return {'mode': 'detail', 'notice_id': nid, 'outcome': what, 'title': rec['title'], 'message': f'已解析公告详情并入库：{rec["title"]}'}
        except ValueError:
            if mode == 'detail':
                raise
    items, _ = discover(platform, url, html)
    added = 0
    for target, title in items.items():
        added += db.execute('INSERT OR IGNORE INTO queue(source,url,title,seen) VALUES(?,?,?,?)', (source, target, title, now())).rowcount
        db.execute('UPDATE queue SET seen=?,title=? WHERE source=? AND url=?', (now(), title, source, target))
    return {'mode': 'list', 'discovered': len(items), 'enqueued': added, 'message': f'已从列表页提取 {len(items)} 条链接（新增入队 {added} 条）'}

def simulate_intervention(db, source: str = 'ccgp') -> dict:
    try:
        plat = get_platform(db, source)
    except ValueError:
        plat = get_platform(db, 'energy')
    url = plat.get('entry_url') or 'https://www.ccgp.gov.cn/cggg/dfgg/gkzb/index.htm'
    iid = record_intervention(
        db,
        plat['id'],
        '演示栏目',
        url,
        'captcha',
        '【离线演示】检测到人机滑块验证 / HTTP 403，已暂停自动采集并等待用户浏览器操作后回传 Cookie 或网页 HTML',
    )
    return {'id': iid, 'source': plat['id'], 'url': url, 'message': '已生成 1 条演示接管任务，请点击「打开网页」或「提交HTML/Cookie」体验闭环'}
