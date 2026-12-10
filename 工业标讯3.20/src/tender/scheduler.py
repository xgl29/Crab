"""半自动多站点并发轮动采集调度器与 10 分钟抓取有效率统计模块（V3.2 并发提速版）。"""
import concurrent.futures
import threading
from contextlib import closing
from datetime import datetime
from . import jobs, store


def ten_min_bucket(dt: datetime | None = None) -> str:
    """将当前时间向下对齐到 10 分钟时间桶（例如 2026-12-04 13:20）。"""
    d = dt or datetime.now(store.TZ)
    minute = (d.minute // 10) * 10
    return d.replace(minute=minute, second=0, microsecond=0).strftime('%Y-%m-%d %H:%M')


def record_efficiency(db, total_checked: int, effective: int, bucket: str | None = None):
    """累加写入 10 分钟时间片的扫描总量与有效命中数。"""
    b = bucket or ten_min_bucket()
    db.execute(
        """INSERT INTO detail_efficiency_metrics(bucket, total_checked, effective, updated_at)
           VALUES(?, ?, ?, ?)
           ON CONFLICT(bucket) DO UPDATE SET
             total_checked = total_checked + excluded.total_checked,
             effective = effective + excluded.effective,
             updated_at = excluded.updated_at""",
        (b, max(0, int(total_checked)), max(0, int(effective)), store.now()),
    )


def efficiency_pct(total_checked, effective):
    return round(100 * effective / total_checked, 1) if total_checked else 0.0


def get_efficiency_series(db, limit: int = 12) -> list[dict]:
    """返回最近 limit 个 10 分钟时间片的有效率柱状图数据。"""
    rows = db.execute(
        'SELECT bucket, total_checked, effective, updated_at FROM detail_efficiency_metrics ORDER BY bucket DESC LIMIT ?',
        (limit,),
    ).fetchall()
    out = []
    for r in reversed(rows):
        tot = r['total_checked'] or 0
        eff = r['effective'] or 0
        pct = efficiency_pct(tot, eff)
        out.append({
            'bucket': r['bucket'],
            'total_checked': tot,
            'effective': eff,
            'efficiency_pct': pct,
            'updated_at': r['updated_at'],
        })
    return out


class RotationScheduler:
    """后台半自动多站并发轮动采集控制器：不同域名并发抓取、同域名互斥限速、异常站点本轮次自动跳过。"""

    def __init__(self, db_path):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread = None
        self._state = {
            'running': False,
            'status': '空闲',
            'date_from': '',
            'date_to': '',
            'pages_per_turn': 2,
            'batch_limit': 15,
            'interval_sec': 2,
            'max_rounds': 3,
            'max_workers': 4,
            'current_round': 0,
            'current_site': '',
            'current_site_name': '',
            'total_sites': 0,
            'completed_steps': 0,
            'total_steps': 0,
            'found': 0,
            'added': 0,
            'changed': 0,
            'skipped': 0,
            'same': 0,
            'detail_checked': 0,
            'errors': 0,
            'started_at': '',
            'finished_at': '',
            'log': [],
        }

    def status(self) -> dict:
        with self._lock:
            st = dict(self._state)
            st['log'] = list(self._state['log'][-20:])
        tot_steps = st['total_steps'] or 1
        st['progress_pct'] = min(100, round((st['completed_steps'] / tot_steps) * 100, 1)) if st['total_steps'] else 0
        st['efficiency_pct'] = efficiency_pct(st['detail_checked'], st['added'] + st['changed'])
        return st

    def start(self, date_from='', date_to='', pages_per_turn=2, batch_limit=15, interval_sec=2, max_rounds=3, max_workers=4, runner=None):
        pages_per_turn = max(1, min(10, int(pages_per_turn)))
        batch_limit = max(1, min(50, int(batch_limit)))
        interval_sec = max(0, min(600, int(interval_sec)))
        max_rounds = max(1, min(50, int(max_rounds)))
        max_workers = max(1, min(8, int(max_workers)))
        date_from = store.validate_iso_date(date_from, '起始日期')
        date_to = store.validate_iso_date(date_to, '结束日期')
        if date_from and date_to and date_from > date_to:
            raise ValueError('起始日期不能晚于结束日期')

        with closing(store.connect(self.db_path)) as db:
            enabled = store.list_platforms(db, enabled_only=True)
        if not enabled:
            raise ValueError('没有已启用的站点，请先执行「一键全测」或手动启用至少一个平台')

        with self._lock:
            if self._state['running']:
                raise ValueError('半自动轮动任务正在运行中')
            self._stop_evt.clear()
            self._state.update({
                'running': True,
                'status': '并发轮动采集中',
                'date_from': date_from,
                'date_to': date_to,
                'pages_per_turn': pages_per_turn,
                'batch_limit': batch_limit,
                'interval_sec': interval_sec,
                'max_rounds': max_rounds,
                'max_workers': max_workers,
                'current_round': 1,
                'current_site': '',
                'current_site_name': '',
                'total_sites': len(enabled),
                'completed_steps': 0,
                'total_steps': len(enabled) * max_rounds,
                'found': 0,
                'added': 0,
                'changed': 0,
                'skipped': 0,
                'same': 0,
                'detail_checked': 0,
                'errors': 0,
                'started_at': store.now(),
                'finished_at': '',
                'log': [f'启动并发轮动：{len(enabled)} 个站点 × 最多 {max_rounds} 轮（{min(max_workers, len(enabled))} 并发，每站上限 {batch_limit} 条）'],
            })

        def _worker():
            crawl_fn = runner or jobs.run
            finished_status = '已完成'
            host_locks = {p.get('host') or p['id']: threading.Lock() for p in enabled}
            blocked_sites = set()

            def _run_site(rd, plat):
                if self._stop_evt.is_set():
                    return None
                lock_key = plat.get('host') or plat['id']
                with host_locks[lock_key]:
                    if self._stop_evt.is_set():
                        return None
                    with self._lock:
                        self._state['current_site'] = plat['id']
                        self._state['current_site_name'] = plat['name']
                    try:
                        res = crawl_fn(
                            self.db_path,
                            plat['id'],
                            pages=pages_per_turn,
                            limit=batch_limit,
                            allow_browser_open=False,
                            date_from=date_from,
                            date_to=date_to,
                            historical=True,
                            refresh_home=rd == 1,
                            stop_event=self._stop_evt,
                        )
                        return ('ok', plat, res)
                    except Exception as exc:
                        return ('err', plat, exc)

            try:
                workers = min(max_workers, max(1, len(enabled)))
                for rd in range(1, max_rounds + 1):
                    if self._stop_evt.is_set():
                        break
                    active_plats = [p for p in enabled if p['id'] not in blocked_sites]
                    if not active_plats:
                        finished_status = '已提前结束'
                        with self._lock:
                            self._state['log'].append(f'第 {rd} 轮无可继续采集的站点，提前结束')
                        break
                    with self._lock:
                        self._state['current_round'] = rd
                    has_more = False
                    round_activity = 0

                    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                        futs = [pool.submit(_run_site, rd, p) for p in active_plats]
                        for fut in concurrent.futures.as_completed(futs):
                            outcome = fut.result()
                            if not outcome:
                                continue
                            kind, plat, payload = outcome
                            if kind == 'ok':
                                res = payload
                                added = res.get('added', 0)
                                changed = res.get('changed', 0)
                                skipped = res.get('skipped', 0)
                                same = res.get('same', 0)
                                found = res.get('found', 0)
                                errs = res.get('errors', 0)
                                checked = res.get('detail_checked', added + changed + same)
                                effective = added + changed
                                round_activity += found + added + changed
                                has_more |= bool(res.get('has_more'))
                                st_label = res.get('status', '完成')
                                if st_label in ('待人工处理', '已暂停', '失败'):
                                    blocked_sites.add(plat['id'])
                                if checked > 0:
                                    with closing(store.connect(self.db_path)) as db, db:
                                        record_efficiency(db, checked, effective)
                                with self._lock:
                                    self._state['found'] += found
                                    self._state['added'] += added
                                    self._state['changed'] += changed
                                    self._state['skipped'] += skipped
                                    self._state['same'] += same
                                    self._state['detail_checked'] += checked
                                    self._state['errors'] += errs
                                    self._state['completed_steps'] += 1
                                    self._state['log'].append(
                                        f"[第{rd}轮] {plat['name']}：{st_label}（新增{added}/跳过{skipped}）"
                                    )
                            else:
                                blocked_sites.add(plat['id'])
                                with self._lock:
                                    self._state['errors'] += 1
                                    self._state['completed_steps'] += 1
                                    self._state['log'].append(f"[第{rd}轮] {plat['name']} 异常：{str(payload)[:80]}")

                    if not has_more and round_activity == 0 and rd >= 2:
                        finished_status = '已提前结束'
                        with self._lock:
                            self._state['log'].append(f'第 {rd} 轮所有站点均无新增发现，提前结束轮动')
                        break
                    # 轮次间短休眠，避免对同站点高频轮询
                    if interval_sec > 0 and not self._stop_evt.is_set() and rd < max_rounds:
                        self._stop_evt.wait(interval_sec)
            finally:
                with self._lock:
                    stopped = self._stop_evt.is_set()
                    self._state['running'] = False
                    self._state['status'] = '已手动停止' if stopped else finished_status
                    if not stopped and self._state['errors']:
                        self._state['status'] += '（有异常）'
                    self._state['current_site'] = ''
                    self._state['current_site_name'] = ''
                    self._state['finished_at'] = store.now()

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()
        return self.status()

    def stop(self) -> dict:
        self._stop_evt.set()
        with self._lock:
            if self._state['running']:
                self._state['status'] = '正在停止...'
        return self.status()
