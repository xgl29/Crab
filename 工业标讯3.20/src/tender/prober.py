"""一键全量站点可采性并发测试与自动分类引擎（可静态爬取默认启用，其他手动启用）。"""
import concurrent.futures
import threading
from contextlib import closing
from . import jobs, store
from .extract import detail
from .sources import discover

CAT_STATIC = '1-可直接静态爬取'
CAT_DYNAMIC = '2-需浏览器动态渲染'
CAT_LOGIN = '3-需人工验证或登录'
CAT_WAF = '4-存在反爬屏障'
CAT_TIMEOUT = '5-超时或无法连接'


def probe_single_live(plat: dict, client=None) -> dict:
    """按正式作业的访问规则，抽验配置中的首个栏目和一条公开详情。"""
    url = next((v for v in plat.get('scopes', {}).values() if v), plat.get('entry_url') or '')
    if not url.startswith(('http://', 'https://')):
        return {'category': CAT_TIMEOUT, 'status': '无有效栏目或入口网址'}
    public_platform = {**plat, 'cookie': ''}
    client = client or jobs.PublicWeb(public_platform)
    step = '读取栏目'
    try:
        html = client.get(url)
        step = '解析列表'
        items, _ = discover(plat, url, html)
        target, label = next(iter(items.items()))
        step = '读取详情'
        html = client.get(target)
        step = '解析详情'
        record = detail(plat['id'], target, html, label)
        return {'category': CAT_STATIC, 'status': f'列表 {len(items)} 条，详情抽验 1 条：{record["title"]}'}
    except jobs.InterventionRequired as exc:
        category = CAT_WAF if exc.kind in ('waf', 'captcha') else CAT_DYNAMIC if exc.kind == 'spa_dynamic' else CAT_LOGIN
        return {'category': category, 'status': f'{step}受限：{exc}'}
    except jobs.Pause as exc:
        return {'category': CAT_WAF if exc.until else CAT_TIMEOUT, 'status': f'{step}暂停：{exc}'}
    except ValueError as exc:
        return {'category': CAT_DYNAMIC, 'status': f'{step}未通过：{exc}'}
    except Exception as exc:
        return {'category': CAT_TIMEOUT, 'status': f'{step}失败：{exc}'}



def classify_from_baseline(plat: dict) -> dict:
    """离线快速基线分类（依据原表实测核验字段自动分类，可静态爬取默认启用，其他手动启用）。"""
    pid = plat['id']
    lobs = plat.get('list_obs', '')
    bobs = plat.get('body_obs', '')
    url = plat.get('entry_url', '')
    grade = plat.get('grade', 'E')
    reason = plat.get('reason', '')
    if '国家电投' in plat.get('name', '') or pid == 'ccgp' or any(k in lobs for k in ('403', '拒访')):
        if grade == 'C':
            return {'category': CAT_LOGIN, 'status': f'基线判定：{lobs}（会员/订阅）', 'enabled': 0, 'engine': 'browser', 'adapter': 'manual_assist'}
        return {'category': CAT_WAF, 'status': f'基线判定：{lobs or "限流/403"}', 'enabled': 0, 'engine': 'browser', 'adapter': plat.get('adapter', 'generic_html')}
    if pid in ('ggzy', 'p_省010') or '/#/' in url or '仅门户/页面文字少' in lobs or '页面外壳' in reason:
        return {'category': CAT_DYNAMIC, 'status': '基线判定：JS/SPA动态渲染', 'enabled': 0, 'engine': 'browser', 'adapter': plat.get('adapter', 'generic_html')}
    if grade == 'C' or '登录页' in lobs or '会员' in reason or '公开范围有限' in bobs:
        return {'category': CAT_LOGIN, 'status': '基线判定：需登录或会员权限', 'enabled': 0, 'engine': 'browser', 'adapter': 'manual_assist'}
    if any(k in lobs for k in ('超时', '未读通', '未获有效回传')):
        return {'category': CAT_TIMEOUT, 'status': f'基线判定：{lobs}', 'enabled': 0, 'engine': 'auto', 'adapter': plat.get('adapter', 'generic_html')}
    if grade == 'A' or any(k in lobs for k in ('可见项目标题或链接', '可见交易栏目', '可见工程', '招标栏目有项目链接', '均见项目链接')):
        return {'category': CAT_STATIC, 'status': '基线判定：静态列表可读（历史参考）', 'enabled': 1, 'engine': 'http', 'adapter': plat.get('adapter', 'generic_html')}
    return {'category': CAT_TIMEOUT, 'status': '基线判定：待核验', 'enabled': 0, 'engine': 'auto', 'adapter': plat.get('adapter', 'generic_html')}


class BatchProber:
    """后台 16 线程并发一键全测管理器，完成后记录结果供人工选择站点。"""

    def __init__(self, db_path):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._state = {
            'running': False,
            'mode': '',
            'done': 0,
            'total': 0,
            'counts': {},
            'started_at': '',
            'finished_at': '',
            'message': '',
        }

    def status(self) -> dict:
        with self._lock:
            st = dict(self._state)
            st['counts'] = dict(self._state['counts'])
        st['progress_pct'] = round((st['done'] / st['total']) * 100, 1) if st['total'] else 0
        return st

    def start(self, mode: str = 'live', probe_fn=None) -> dict:
        with closing(store.connect(self.db_path)) as db:
            plats = store.list_platforms(db)
        with self._lock:
            if self._state['running']:
                raise ValueError('站点一键全测正在进行中，请稍候')
            self._state.update({
                'running': True,
                'mode': mode,
                'done': 0,
                'total': len(plats),
                'counts': {},
                'started_at': store.now(),
                'finished_at': '',
                'message': f'开始{"实时并发" if mode == "live" else "离线基线"}全测 {len(plats)} 个站点...',
            })

        fn = probe_fn or (probe_single_live if mode == 'live' else classify_from_baseline)

        def _worker():
            try:
                counts = {}
                host_locks = {p['host']: threading.Lock() for p in plats}

                def probe(plat):
                    with host_locks[plat['host']]:
                        return fn(plat)
                with concurrent.futures.ThreadPoolExecutor(max_workers=16 if mode == 'live' else 4) as pool:
                    fut_map = {pool.submit(probe, p): p for p in plats}
                    for fut in concurrent.futures.as_completed(fut_map):
                        plat = fut_map[fut]
                        try:
                            res = fut.result()
                        except Exception as exc:
                            res = {'category': CAT_TIMEOUT, 'status': f'异常：{str(exc)[:60]}', 'enabled': 0, 'engine': 'auto', 'adapter': plat.get('adapter', 'generic_html')}
                        cat = res['category']
                        counts[cat] = counts.get(cat, 0) + 1
                        with closing(store.connect(self.db_path)) as db, db:
                            db.execute(
                                'UPDATE platforms SET probe_category=?, probe_status=?, last_probe=? WHERE id=?',
                                (cat, res['status'][:200], store.now(), plat['id']),
                            )
                        with self._lock:
                            self._state['done'] += 1
                            self._state['counts'] = dict(counts)
                static_n = counts.get(CAT_STATIC, 0)
                with self._lock:
                    summary = '基线静态候选' if mode == 'baseline' else '静态详情抽验通过'
                    self._state['message'] = f'分类完成，{summary} {static_n} 个。请按需选择启用站点。'
            except Exception as exc:
                with self._lock:
                    self._state['message'] = f'探测中断：{str(exc)[:160]}'
            finally:
                with self._lock:
                    self._state['running'] = False
                    self._state['finished_at'] = store.now()

        threading.Thread(target=_worker, daemon=True).start()
        return self.status()
