"""SQLite 持久化（V3.2）：262 平台增量迁移、严格生命周期过滤、半自动并发轮动统计与关键词吻合度排序。"""
import hashlib
import json
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from .extract import (
    DEFAULT_KEYWORD_RULES, LEGACY_CONDITION_TERMS, analyze, compute_match_score,
    deadlines, split_terms, stage,
)
from .resources import app_home, read_resource_text

TZ = timezone(timedelta(hours=8))

def now():
    return datetime.now(TZ).isoformat(timespec='seconds')

def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

SCHEMA = """
CREATE TABLE IF NOT EXISTS notice(
 id INTEGER PRIMARY KEY, source TEXT NOT NULL, url TEXT NOT NULL,
 identity_lot TEXT NOT NULL DEFAULT '', current_version INTEGER NOT NULL DEFAULT 0,
 review TEXT NOT NULL DEFAULT '待复核', note TEXT NOT NULL DEFAULT '',
 UNIQUE(source,url,identity_lot));
CREATE TABLE IF NOT EXISTS version(
 notice_id INTEGER NOT NULL REFERENCES notice, rev INTEGER NOT NULL,
 hash TEXT NOT NULL, observed TEXT NOT NULL, record TEXT NOT NULL, hits TEXT NOT NULL, dates TEXT NOT NULL,
 PRIMARY KEY(notice_id,rev));
CREATE TABLE IF NOT EXISTS run(
 id INTEGER PRIMARY KEY, source TEXT NOT NULL, start TEXT NOT NULL, finish TEXT,
 status TEXT NOT NULL, found INTEGER DEFAULT 0, added INTEGER DEFAULT 0, changed INTEGER DEFAULT 0,
 same INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, message TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS queue(
 source TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL, status TEXT DEFAULT '待采集',
 seen TEXT, last_try TEXT, attempts INTEGER DEFAULT 0, error TEXT DEFAULT '',
 PRIMARY KEY(source,url));
CREATE TABLE IF NOT EXISTS scopes(
 source TEXT NOT NULL, name TEXT NOT NULL, checkpoint TEXT, last_success TEXT,
 PRIMARY KEY(source,name));
CREATE TABLE IF NOT EXISTS leases(source TEXT PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS history(
 id INTEGER PRIMARY KEY, notice_id INTEGER NOT NULL REFERENCES notice,
 time TEXT NOT NULL, action TEXT NOT NULL, notes TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(
 id INTEGER PRIMARY KEY, notice_id INTEGER NOT NULL REFERENCES notice,
 name TEXT NOT NULL, hash TEXT NOT NULL, content BLOB NOT NULL, created TEXT NOT NULL,
 source_url TEXT NOT NULL DEFAULT '', local_path TEXT NOT NULL DEFAULT '',
 UNIQUE(notice_id,hash));
CREATE TABLE IF NOT EXISTS file_text(
 notice_id INTEGER NOT NULL REFERENCES notice, hash TEXT NOT NULL,
 text TEXT NOT NULL, hits TEXT NOT NULL, PRIMARY KEY(notice_id,hash));
CREATE TABLE IF NOT EXISTS cooldown(source TEXT PRIMARY KEY, until REAL NOT NULL);

CREATE TABLE IF NOT EXISTS platforms(
 id TEXT PRIMARY KEY,
 orig_id TEXT NOT NULL DEFAULT '',
 name TEXT NOT NULL,
 grade TEXT NOT NULL DEFAULT 'E',
 grade_label TEXT NOT NULL DEFAULT '',
 region TEXT NOT NULL DEFAULT '',
 province TEXT NOT NULL DEFAULT '',
 order_tag TEXT NOT NULL DEFAULT '',
 adapter TEXT NOT NULL DEFAULT 'generic_html',
 engine TEXT NOT NULL DEFAULT 'auto',
 enabled INTEGER NOT NULL DEFAULT 0,
 host TEXT NOT NULL DEFAULT '',
 entry_url TEXT NOT NULL DEFAULT '',
 scopes_json TEXT NOT NULL DEFAULT '{}',
 alt_url TEXT NOT NULL DEFAULT '',
 alt_note TEXT NOT NULL DEFAULT '',
 list_obs TEXT NOT NULL DEFAULT '',
 body_obs TEXT NOT NULL DEFAULT '',
 reason TEXT NOT NULL DEFAULT '',
 method_note TEXT NOT NULL DEFAULT '',
 cookie TEXT NOT NULL DEFAULT '',
 user_agent TEXT NOT NULL DEFAULT '',
 last_probe TEXT NOT NULL DEFAULT '',
 probe_status TEXT NOT NULL DEFAULT '',
 probe_category TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS keyword_rules(
 id INTEGER PRIMARY KEY,
 name TEXT UNIQUE NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1,
 must_any TEXT NOT NULL,
 context_any TEXT NOT NULL DEFAULT '',
 exclude_any TEXT NOT NULL DEFAULT '',
 override_any TEXT NOT NULL DEFAULT '',
 updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS interventions(
 id INTEGER PRIMARY KEY,
 source TEXT NOT NULL,
 scope TEXT NOT NULL DEFAULT '',
 url TEXT NOT NULL,
 kind TEXT NOT NULL,
 reason TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT '待处理',
 created_at TEXT NOT NULL,
 resolved_at TEXT NOT NULL DEFAULT '',
 note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS efficiency_metrics(
 bucket TEXT PRIMARY KEY,
 total_checked INTEGER NOT NULL DEFAULT 0,
 effective INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings(
 key TEXT PRIMARY KEY,
 value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS queue_work ON queue(source,status,last_try);
CREATE INDEX IF NOT EXISTS plat_grade ON platforms(grade, enabled);
CREATE INDEX IF NOT EXISTS interv_status ON interventions(status, created_at);
CREATE INDEX IF NOT EXISTS files_hash_idx ON files(hash);
CREATE TABLE IF NOT EXISTS file_links(
 notice_id INTEGER NOT NULL REFERENCES notice, url TEXT NOT NULL, file_id INTEGER NOT NULL REFERENCES files,
 PRIMARY KEY(notice_id,url)
);
CREATE INDEX IF NOT EXISTS file_links_url ON file_links(url);
CREATE TABLE IF NOT EXISTS history_scan(
 source TEXT NOT NULL, name TEXT NOT NULL, config_key TEXT NOT NULL, next_url TEXT NOT NULL,
 PRIMARY KEY(source,name)
);
CREATE TABLE IF NOT EXISTS detail_efficiency_metrics(
 bucket TEXT PRIMARY KEY, total_checked INTEGER NOT NULL, effective INTEGER NOT NULL, updated_at TEXT NOT NULL
);
"""

def default_files_dir() -> str:
    return str((app_home() / 'data' / 'downloads').resolve())

DEFAULT_SETTINGS = {
    'auto_open_browser': '1',
    'only_save_matched': '1',
    'filter_on_discover': '1',
    'strict_lifecycle_filter': '1',
    'browser_engine': 'auto',
    'browser_headless': '1',
    'crawl_date_from': '',
    'crawl_date_to': '',
    'files_dir': '',
    'auto_download_attachments': '0',
}

DYNAMIC_BROWSER_PLATFORMS = {'ggzy', 'p_省010', 'p_省019', 'p_综012'}

def _ensure_column(db, table: str, col: str, ddl: str):
    cols = {r['name'] for r in db.execute(f'PRAGMA table_info({table})')}
    if col not in cols:
        db.execute(f'ALTER TABLE {table} ADD COLUMN {col} {ddl}')

def _insert_catalog_platforms(db):
    catalog = json.loads(read_resource_text('data/platforms_catalog.json'))
    for p in catalog:
        eng = p.get('engine') or ('browser' if p['id'] in DYNAMIC_BROWSER_PLATFORMS else 'auto')
        db.execute(
            """INSERT OR IGNORE INTO platforms(
               id,orig_id,name,grade,grade_label,region,province,order_tag,adapter,engine,
               enabled,host,entry_url,scopes_json,alt_url,alt_note,list_obs,body_obs,reason,method_note
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                p['id'], p.get('orig_id', ''), p['name'], p.get('grade', 'E'), p.get('grade_label', ''),
                p.get('region', ''), p.get('province', ''), p.get('order_tag', ''),
                p.get('adapter', 'generic_html'), eng, int(p.get('enabled', 0)),
                p.get('host', ''), p.get('entry_url', ''), pack(p.get('scopes', {})),
                p.get('alt_url', ''), p.get('alt_note', ''), p.get('list_obs', ''),
                p.get('body_obs', ''), p.get('reason', ''), p.get('method_note', ''),
            ),
        )

def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=12)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    return conn

def init(path):
    db = connect(path)
    try:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(SCHEMA)
        _ensure_column(db, 'run', 'skipped', 'INTEGER DEFAULT 0')
        _ensure_column(db, 'files', 'source_url', "TEXT NOT NULL DEFAULT ''")
        db.execute('CREATE INDEX IF NOT EXISTS files_url_idx ON files(source_url)')
        db.execute("""INSERT OR IGNORE INTO file_links(notice_id,url,file_id)
                      SELECT notice_id,source_url,id FROM files WHERE source_url!='' ORDER BY id DESC""")
        _ensure_column(db, 'notice', 'hidden', 'INTEGER NOT NULL DEFAULT 0')
        _ensure_column(db, 'queue', 'filter_key', "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, 'queue', 'published', "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, 'run', 'detail_checked', 'INTEGER NOT NULL DEFAULT 0')
        _ensure_column(db, 'files', 'local_path', "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, 'platforms', 'engine', "TEXT NOT NULL DEFAULT 'auto'")
        _ensure_column(db, 'platforms', 'probe_category', "TEXT NOT NULL DEFAULT ''")
        with db:
            for k, v in DEFAULT_SETTINGS.items():
                val = default_files_dir() if k == 'files_dir' and not v else v
                db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)', (k, val))
            if not db.execute('SELECT COUNT(*) FROM keyword_rules').fetchone()[0]:
                ts = now()
                for r in DEFAULT_KEYWORD_RULES:
                    db.execute(
                        'INSERT OR IGNORE INTO keyword_rules(name,enabled,must_any,context_any,exclude_any,override_any,updated_at) VALUES(?,?,?,?,?,?,?)',
                        (r['name'], r['enabled'], r['must_any'], r['context_any'], r['exclude_any'], r['override_any'], ts),
                    )
            if not db.execute('SELECT COUNT(*) FROM platforms').fetchone()[0]:
                _insert_catalog_platforms(db)
            _migrate_v311_extraction(db)
            _migrate_v320_upgrade(db)
    finally:
        db.close()


def _migrate_v311_extraction(db):
    migration = '_migration_v311_extraction'
    if db.execute('SELECT 1 FROM settings WHERE key=?', (migration,)).fetchone():
        return

    default = next(r for r in DEFAULT_KEYWORD_RULES if r['name'] == '设备状态监测')
    current_rule = db.execute('SELECT * FROM keyword_rules WHERE name=?', (default['name'],)).fetchone()
    if current_rule and current_rule['enabled'] == default['enabled'] and (
        set(split_terms(current_rule['must_any'])) == set(split_terms(LEGACY_CONDITION_TERMS['must_any']))
        and set(split_terms(current_rule['context_any'])) == set(split_terms(LEGACY_CONDITION_TERMS['context_any']))
    ):
        db.execute(
            'UPDATE keyword_rules SET must_any=?, context_any=?, exclude_any=?, override_any=?, updated_at=? WHERE id=?',
            (default['must_any'], default['context_any'], default['exclude_any'], default['override_any'], now(), current_rule['id']),
        )
        reanalyze_all(db, restore_matched=False)

    for row in db.execute("SELECT notice_id, rev, record, dates FROM version WHERE instr(record, '截止')>0"):
        old_dates = json.loads(row['dates'])
        parsed_bid = deadlines(json.loads(row['record'])['body']).get('投标截止', [])
        if parsed_bid and parsed_bid != old_dates.get('投标截止', []):
            old_dates['投标截止'] = parsed_bid
            db.execute('UPDATE version SET dates=? WHERE notice_id=? AND rev=?',
                       (pack(old_dates), row['notice_id'], row['rev']))
    db.execute('INSERT INTO settings (key, value) VALUES (?, ?)', (migration, '1'))


def _migrate_v320_upgrade(db):
    migration = '_migration_v320_upgrade'
    if db.execute('SELECT 1 FROM settings WHERE key=?', (migration,)).fetchone():
        return
    # 为旧库增量导入 V3.2 新增的 21 个高匹配工业央国企招采站点，不覆盖用户原有配置
    _insert_catalog_platforms(db)
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('strict_lifecycle_filter','1')")
    db.execute('INSERT INTO settings (key, value) VALUES (?, ?)', (migration, '1'))


def tracked_project_nos(db, source: str) -> set[str]:
    """返回指定来源当前商机台账中已入库（未隐藏）的非空项目编号集合，用于精准关联变更/结果公告。"""
    nos = set()
    rows = db.execute(
        """SELECT v.record FROM notice n
           JOIN version v ON n.id=v.notice_id AND n.current_version=v.rev
           WHERE n.source=? AND n.hidden=0""",
        (source,),
    )
    for row in rows:
        pno = (json.loads(row['record']).get('project_no') or '').strip().upper()
        if len(pno) >= 5:
            nos.add(pno)
    return nos


# --- Settings ---
def get_settings(db) -> dict:
    rows = {r['key']: r['value'] for r in db.execute('SELECT key,value FROM settings')}
    merged = {**DEFAULT_SETTINGS, **rows}
    if not merged.get('files_dir'):
        merged['files_dir'] = default_files_dir()
    return merged

def validate_iso_date(val: str, label: str) -> str:
    s = (val or '').strip()
    if not s:
        return ''
    try:
        return datetime.strptime(s, '%Y-%m-%d').date().isoformat()
    except ValueError:
        raise ValueError(f'{label}格式必须为 YYYY-MM-DD（例如 2026-11-01）')

def update_settings(db, updates: dict) -> dict:
    cur = get_settings(db)
    bool_keys = {
        'auto_open_browser', 'only_save_matched', 'filter_on_discover',
        'strict_lifecycle_filter', 'browser_headless', 'auto_download_attachments',
    }
    d_from = cur.get('crawl_date_from', '')
    d_to = cur.get('crawl_date_to', '')
    if 'crawl_date_from' in updates:
        d_from = validate_iso_date(str(updates['crawl_date_from']), '起始日期')
    if 'crawl_date_to' in updates:
        d_to = validate_iso_date(str(updates['crawl_date_to']), '结束日期')
    if d_from and d_to and d_from > d_to:
        raise ValueError('起始日期不能晚于结束日期')

    for k, v in updates.items():
        if k in bool_keys:
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (k, '1' if str(v) in ('1', 'true', 'True') else '0'))
        elif k == 'browser_engine':
            val = str(v).strip()
            if val not in ('auto', 'http', 'browser'):
                raise ValueError('无效的采集引擎模式')
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (k, val))
        elif k == 'crawl_date_from':
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (k, d_from))
        elif k == 'crawl_date_to':
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (k, d_to))
        elif k == 'files_dir':
            raw_dir = str(v or '').strip()
            target = Path(raw_dir).expanduser() if raw_dir else Path(default_files_dir())
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ValueError(f'无法创建或访问目录 {target}：{exc}')
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (k, str(target.resolve())))
    return get_settings(db)

# --- Keyword Rules ---
def list_keyword_rules(db) -> list[dict]:
    return [dict(r) for r in db.execute('SELECT * FROM keyword_rules ORDER BY id ASC')]

def upsert_keyword_rule(db, data: dict) -> dict:
    name = (data.get('name') or '').strip()
    must_any = (data.get('must_any') or '').strip()
    if not name:
        raise ValueError('主题名称不能为空')
    if not must_any:
        raise ValueError('核心关键词不能为空')
    enabled = 1 if data.get('enabled', 1) else 0
    context_any = (data.get('context_any') or '').strip()
    exclude_any = (data.get('exclude_any') or '').strip()
    override_any = (data.get('override_any') or '').strip()
    ts = now()
    rid = data.get('id')
    if rid:
        cur = db.execute(
            'UPDATE keyword_rules SET name=?,enabled=?,must_any=?,context_any=?,exclude_any=?,override_any=?,updated_at=? WHERE id=?',
            (name, enabled, must_any, context_any, exclude_any, override_any, ts, int(rid)),
        )
        if not cur.rowcount:
            raise ValueError('规则不存在')
        row_id = int(rid)
    else:
        cur = db.execute(
            'INSERT INTO keyword_rules(name,enabled,must_any,context_any,exclude_any,override_any,updated_at) VALUES(?,?,?,?,?,?,?)',
            (name, enabled, must_any, context_any, exclude_any, override_any, ts),
        )
        row_id = cur.lastrowid
    return dict(db.execute('SELECT * FROM keyword_rules WHERE id=?', (row_id,)).fetchone())

def delete_keyword_rule(db, rid: int):
    if not db.execute('DELETE FROM keyword_rules WHERE id=?', (int(rid),)).rowcount:
        raise ValueError('规则不存在')

def reset_keyword_rules(db) -> list[dict]:
    db.execute('DELETE FROM keyword_rules')
    ts = now()
    for r in DEFAULT_KEYWORD_RULES:
        db.execute(
            'INSERT INTO keyword_rules(name,enabled,must_any,context_any,exclude_any,override_any,updated_at) VALUES(?,?,?,?,?,?,?)',
            (r['name'], r['enabled'], r['must_any'], r['context_any'], r['exclude_any'], r['override_any'], ts),
        )
    return list_keyword_rules(db)

def reanalyze_all(db, *, restore_matched=True) -> dict:
    rules = list_keyword_rules(db)
    notices_updated = 0
    for row in db.execute('SELECT notice_id, rev, record FROM version'):
        rec = json.loads(row['record'])
        hits = analyze(rec, rules)
        db.execute('UPDATE version SET hits=? WHERE notice_id=? AND rev=?', (pack(hits), row['notice_id'], row['rev']))
        if hits and restore_matched:
            db.execute('UPDATE notice SET hidden=0 WHERE id=? AND current_version=?', (row['notice_id'], row['rev']))
        notices_updated += 1
    files_updated = 0
    for row in db.execute('SELECT f.name, t.notice_id, t.hash, t.text FROM file_text t JOIN files f ON f.notice_id=t.notice_id AND f.hash=t.hash'):
        hits = analyze({'title': '', 'body': row['text']}, rules)
        for h in hits:
            h['file'] = row['name']
        db.execute('UPDATE file_text SET hits=? WHERE notice_id=? AND hash=?', (pack(hits), row['notice_id'], row['hash']))
        files_updated += 1
    return {'versions_reanalyzed': notices_updated, 'files_reanalyzed': files_updated}

def cleanup_candidates(db, rows=None):
    rows = current(db) if rows is None else rows
    protected = {project_key(r) for r in rows if r['tags'] or r['review'] != '待复核'}
    reviewed = {row[0] for row in db.execute('SELECT DISTINCT notice_id FROM history')}
    # 未命中任何业务主题、未人工复核、无本地附件且不隶属于任何受保护项目的孤立公告（含无关变更/结果公告）均可一键清理
    return [r for r in rows if not r['tags']
            and r['review'] == '待复核' and not r['note'] and not r['local_file_count']
            and r['id'] not in reviewed and project_key(r) not in protected]


def purge_unmatched_notices(db, ids):
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    approved = set(ids)
    hidden = [r['id'] for r in cleanup_candidates(db) if r['id'] in approved]
    db.executemany('UPDATE notice SET hidden=1 WHERE id=?', ((key,) for key in hidden))
    return {'hidden': len(hidden), 'message': f'已隐藏 {len(hidden)} 条公告，可恢复'}


def restore_hidden_notices(db):
    restored = db.execute('UPDATE notice SET hidden=0 WHERE hidden=1').rowcount
    return {'restored': restored, 'message': f'已恢复 {restored} 条公告'}


def public_platform(platform):
    return {key: value for key, value in platform.items() if key != 'cookie'}

# --- Platforms ---
def _row_to_platform(row) -> dict:
    d = dict(row)
    d['scopes'] = json.loads(d.pop('scopes_json') or '{}')
    d['has_cookie'] = bool(d.get('cookie'))
    return d

def get_platform(db, pid: str) -> dict:
    row = db.execute('SELECT * FROM platforms WHERE id=?', (pid,)).fetchone()
    if not row:
        raise ValueError(f'平台不存在：{pid}')
    return _row_to_platform(row)

def list_platforms(db, enabled_only=False, grade='', q='', probe_category='') -> list[dict]:
    sql = 'SELECT * FROM platforms WHERE 1=1'
    args = []
    if enabled_only:
        sql += ' AND enabled=1'
    if grade:
        sql += ' AND grade=?'
        args.append(grade)
    if probe_category:
        sql += ' AND probe_category=?'
        args.append(probe_category)
    if q:
        like = f'%{q.strip()}%'
        sql += ' AND (name LIKE ? OR region LIKE ? OR province LIKE ? OR orig_id LIKE ? OR host LIKE ?)'
        args.extend([like, like, like, like, like])
    sql += " ORDER BY enabled DESC, CASE grade WHEN 'A' THEN 0 WHEN 'B' THEN 1 WHEN 'D' THEN 2 WHEN 'C' THEN 3 ELSE 4 END, orig_id ASC"
    return [_row_to_platform(r) for r in db.execute(sql, args)]

def update_platform(db, pid: str, data: dict) -> dict:
    plat = get_platform(db, pid)
    enabled = int(bool(data['enabled'])) if 'enabled' in data else plat['enabled']
    adapter = data.get('adapter', plat['adapter'])
    if adapter not in ('energy', 'csg', 'ccgp', 'ggzy', 'generic_html', 'manual_assist'):
        raise ValueError('无效的适配器类型')
    engine = data.get('engine', plat.get('engine', 'auto'))
    if engine not in ('auto', 'http', 'browser'):
        raise ValueError('无效的采集引擎')
    scopes = data.get('scopes', plat['scopes'])
    if not isinstance(scopes, dict):
        raise ValueError('栏目配置必须为 JSON 对象')
    entry_url = (data.get('entry_url', plat['entry_url']) or '').strip()
    host = (data.get('host', plat['host']) or '').strip()
    if entry_url and not host:
        host = urlsplit(entry_url).hostname or ''
    if 'host' not in data and entry_url != plat['entry_url']:
        host = urlsplit(entry_url).hostname or ''
    cookie = data.get('cookie', plat['cookie'] if host == plat['host'] and entry_url == plat['entry_url'] else '')
    ua = data['user_agent'] if 'user_agent' in data else plat['user_agent']
    db.execute(
        'UPDATE platforms SET enabled=?,adapter=?,engine=?,scopes_json=?,entry_url=?,host=?,cookie=?,user_agent=? WHERE id=?',
        (enabled, adapter, engine, pack(scopes), entry_url, host, str(cookie or '').strip(), str(ua or '').strip(), pid),
    )
    return get_platform(db, pid)

def add_custom_platform(db, data: dict) -> dict:
    name = (data.get('name') or '').strip()
    entry_url = (data.get('entry_url') or '').strip()
    if not name or not entry_url:
        raise ValueError('平台名称和入口网址不能为空')
    parsed = urlsplit(entry_url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ValueError('入口网址必须为有效的 HTTP(S) 地址')
    pid = 'custom_' + hashlib.md5(f'{name}:{entry_url}'.encode()).hexdigest()[:8]
    scopes = data.get('scopes') or {'默认栏目': entry_url}
    adapter = data.get('adapter') or 'generic_html'
    engine = data.get('engine') or 'auto'
    region = (data.get('region') or '自定义').strip()
    db.execute(
        """INSERT OR REPLACE INTO platforms(
           id,orig_id,name,grade,grade_label,region,province,order_tag,adapter,engine,
           enabled,host,entry_url,scopes_json,method_note
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (pid, '自定义', name, 'A', '自定义接入', region, region, '自定义', adapter, engine, 1, parsed.hostname, entry_url, pack(scopes), '用户自定义新增平台'),
    )
    return get_platform(db, pid)

# --- Interventions ---
def record_intervention(db, source: str, scope: str, url: str, kind: str, reason: str) -> int:
    existing = db.execute(
        "SELECT id FROM interventions WHERE source=? AND url=? AND status='待处理'",
        (source, url),
    ).fetchone()
    if existing:
        db.execute('UPDATE interventions SET reason=?, created_at=? WHERE id=?', (reason, now(), existing['id']))
        return existing['id']
    cur = db.execute(
        "INSERT INTO interventions(source,scope,url,kind,reason,status,created_at) VALUES(?,?,?,?,?,'待处理',?)",
        (source, scope or '', url, kind, reason, now()),
    )
    return cur.lastrowid

def list_interventions(db, status='') -> list[dict]:
    sql = """SELECT i.*, COALESCE(p.name, i.source) AS platform_name, COALESCE(p.alt_url, '') AS alt_url
             FROM interventions i LEFT JOIN platforms p ON i.source=p.id"""
    args = []
    if status:
        sql += ' WHERE i.status=?'
        args.append(status)
    sql += " ORDER BY CASE i.status WHEN '待处理' THEN 0 ELSE 1 END, i.id DESC LIMIT 100"
    return [dict(r) for r in db.execute(sql, args)]

def resolve_intervention(db, iid: int, note: str = ''):
    cur = db.execute(
        "UPDATE interventions SET status='已处理', resolved_at=?, note=? WHERE id=?",
        (now(), note[:500], int(iid)),
    )
    if not cur.rowcount:
        raise ValueError('接管记录不存在')

# --- Files Center ---
def list_all_files(db, q: str = '') -> list[dict]:
    rows = db.execute(
        """SELECT f.id, f.notice_id, f.name, f.hash, length(f.content) AS size, f.created,
                  f.source_url, f.local_path, v.record
           FROM files f
           JOIN notice n ON n.id = f.notice_id
           JOIN version v ON v.notice_id = n.id AND v.rev = n.current_version
           ORDER BY f.id DESC LIMIT 300"""
    ).fetchall()
    out = []
    ql = (q or '').strip().lower()
    for r in rows:
        rec = json.loads(r['record'])
        item = {
            'id': r['id'],
            'notice_id': r['notice_id'],
            'name': r['name'],
            'hash': r['hash'][:12],
            'size': r['size'],
            'created': r['created'],
            'source_url': r['source_url'],
            'local_path': r['local_path'],
            'exists_on_disk': bool(r['local_path'] and Path(r['local_path']).is_file()),
            'notice_title': rec.get('title', ''),
            'project_no': rec.get('project_no', ''),
            'source': rec.get('source', ''),
        }
        if ql and ql not in ' '.join((item['name'], item['notice_title'], item['project_no'], item['local_path'])).lower():
            continue
        out.append(item)
    return out

# --- Notices ---
def save(db, record):
    r = dict(record)
    for k in ('title', 'url', 'body', 'source'):
        if not isinstance(r.get(k), str) or not r[k].strip():
            raise ValueError('缺少字段 ' + k)
        r[k] = r[k].strip()
    if urlsplit(r['url']).scheme not in ('http', 'https') or not urlsplit(r['url']).hostname:
        raise ValueError('原文须为 HTTP(S) 网址')
    for k in ('project_no', 'buyer', 'published', 'lot'):
        r[k] = (r.get(k) or '').strip()
    r['stage'] = r.get('stage') or stage(r['title'])
    r.setdefault('attachments', [])
    raw = pack(r)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    identity_lot = r['lot'] if r['source'].startswith('manual:') else ''
    db.execute('INSERT OR IGNORE INTO notice(source,url,identity_lot) VALUES(?,?,?)', (r['source'], r['url'], identity_lot))
    row = db.execute('SELECT id,current_version FROM notice WHERE source=? AND url=? AND identity_lot=?', (r['source'], r['url'], identity_lot)).fetchone()
    key, rev = row
    if rev:
        old = db.execute('SELECT hash FROM version WHERE notice_id=? AND rev=?', (key, rev)).fetchone()
        if old[0] == digest:
            return key, 'same'
    rules = list_keyword_rules(db)
    db.execute('INSERT INTO version VALUES(?,?,?,?,?,?,?)', (key, rev + 1, digest, now(), raw, pack(analyze(r, rules)), pack(deadlines(r['body']))))
    db.execute("UPDATE notice SET current_version=?,review='待复核',hidden=0 WHERE id=?", (rev + 1, key))
    return key, 'changed' if rev else 'added'

def current(db, sort_by: str = 'score', include_hidden=False):
    result = []
    extra = {}
    for fid, items in db.execute('SELECT notice_id,hits FROM file_text'):
        extra.setdefault(fid, []).extend(json.loads(items))
    local_file_cnt = {r['notice_id']: r['n'] for r in db.execute('SELECT notice_id, COUNT(*) AS n FROM files GROUP BY notice_id')}
    plat_names = {r['id']: r['name'] for r in db.execute('SELECT id,name FROM platforms')}
    rules = list_keyword_rules(db)
    visibility = '' if include_hidden else ' WHERE n.hidden=0'
    for row in db.execute('SELECT n.id,n.review,n.note,v.* FROM notice n JOIN version v ON n.id=v.notice_id AND n.current_version=v.rev' + visibility + ' ORDER BY v.observed DESC,n.id DESC'):
        r = json.loads(row['record'])
        hits = json.loads(row['hits']) + extra.get(row['id'], [])
        score, matched_kws = compute_match_score(r.get('title', ''), hits, rules)
        atts = r.get('attachments') or []
        item = {
            **r,
            'id': row['id'],
            'rev': row['rev'],
            'review': row['review'],
            'note': row['note'],
            'source_name': plat_names.get(r['source'], r['source']),
            'tags': sorted({h['tag'] for h in hits}),
            'match_score': score,
            'matched_keywords': matched_kws[:8],
            'public_att_count': len(atts),
            'local_file_count': local_file_cnt.get(row['id'], 0),
            'dates': json.loads(row['dates']),
            'observed': row['observed'],
        }
        item.pop('body')
        item.pop('attachments')
        result.append(item)
    if sort_by == 'score':
        result.sort(key=lambda x: (x['match_score'], x.get('published') or '', x['observed'], x['id']), reverse=True)
    return result

def project_key(r):
    return (r['source'], r.get('project_no') or f"url:{r['url']}")

def info(db, key):
    vs = db.execute('SELECT * FROM version WHERE notice_id=? ORDER BY rev DESC', (key,)).fetchall()
    if not vs:
        raise ValueError('没有这条公告')
    versions = [dict(rev=v['rev'], observed=v['observed'], record=json.loads(v['record']), hits=json.loads(v['hits']), dates=json.loads(v['dates'])) for v in vs]
    related = [r for r in current(db, sort_by='time', include_hidden=True) if project_key(r) == project_key(versions[0]['record'])]
    file_evidence = [dict(name=row['name'], hits=json.loads(row['hits'])) for row in db.execute('SELECT f.name,t.hits FROM files f JOIN file_text t ON f.notice_id=t.notice_id AND f.hash=t.hash WHERE f.notice_id=?', (key,))]
    downloaded_urls = [r['url'] for r in db.execute(
        'SELECT l.url, f.local_path FROM file_links l JOIN files f ON f.id=l.file_id WHERE l.notice_id=?',
        (key,),
    ) if r['local_path'] and Path(r['local_path']).is_file()]
    return dict(
        versions=versions,
        related=related,
        lot_dates=latest_lot_dates(related),
        file_evidence=file_evidence,
        downloaded_urls=sorted(downloaded_urls),
        files=[dict(x) for x in db.execute('SELECT id,name,length(content) AS size,created,source_url,local_path FROM files WHERE notice_id=?', (key,))],
        history=[dict(x) for x in db.execute('SELECT time,action,notes FROM history WHERE notice_id=? ORDER BY id DESC', (key,))],
    )

def review(db, key, status, note):
    if status not in ('待复核', '跟进', '排除', '已归档'):
        raise ValueError('复核状态无效')
    if not db.execute('UPDATE notice SET review=?,note=?,hidden=0 WHERE id=?', (status, note, key)).rowcount:
        raise ValueError('记录不存在')
    db.execute('INSERT INTO history(notice_id,time,action,notes) VALUES(?,?,?,?)', (key, now(), status, note))

def latest_lot_dates(related):
    grouped = {}
    for r in sorted(related, key=lambda x: (x.get('published', ''), x['id'])):
        lot = r.get('lot') or '公告级（未指明标包）'
        line = grouped.setdefault(lot, {'lot': lot, 'date': '', 'event': '', 'status': '待确认', 'id': None, 'asof': ''})
        ds = r['dates'].get('投标截止', [])
        if not r.get('published'):
            continue
        if line['asof'] and line['asof'] == r['published'] and (line['event'] != r['stage'] or (ds and ds != [line['date']])):
            line.update(date='', status='同日冲突，待复核', event='待核', id=r['id'])
            continue
        if len(ds) > 1:
            line.update(date='', status='多个截止时间，待复核')
        elif len(ds) == 1:
            line.update(date=ds[0], status='原文已列')
        if r['stage'] in ('终止', '结果'):
            line.update(date='', status='已终止' if r['stage'] == '终止' else '已出结果')
        line.update(event=r['stage'], id=r['id'], asof=r['published'])
    return list(grouped.values())
