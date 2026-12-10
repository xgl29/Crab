"""UTF-8 CSV、授权附件落盘、URL+SHA256双层防重复下载及示例输入。"""
import csv
import hashlib
import io
import json
import re
import tempfile
import zipfile
from pathlib import Path
from urllib import request
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from .extract import analyze, readable_date
from .resources import read_resource_text
from .sources import credential_url
from .store import get_settings, list_keyword_rules, now, pack, save

FIELDS = {'来源': 'source', '原文网址': 'url', '公告标题': 'title', '正文': 'body', '项目编号': 'project_no', '采购人': 'buyer', '发布时间': 'published', '标包': 'lot', '公告阶段': 'stage'}
LIMIT = 15 * 1024 * 1024  # 15 MB per attachment
ALLOWED_EXTS = ('.txt', '.docx', '.doc', '.xlsx', '.xls', '.pdf', '.zip', '.rar')
BROWSER_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'

def _safe_filename(name: str, fallback: str = 'attachment.bin') -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', '_', (name or '').strip()).strip('. ')
    if clean.partition('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        clean = '_' + clean
    if len(clean) > 120:
        suffix = Path(clean).suffix[:10]
        clean = clean[:120 - len(suffix)] + suffix
    return clean or fallback

def _notice_folder_name(db, notice_id: int) -> str:
    row = db.execute(
        'SELECT v.record FROM notice n JOIN version v ON n.id=v.notice_id AND n.current_version=v.rev WHERE n.id=?',
        (notice_id,),
    ).fetchone()
    if not row:
        return f'notice_{notice_id}'
    rec = json.loads(row['record'])
    prefix = rec.get('project_no') or f'N{notice_id}'
    title = _safe_filename(rec.get('title', ''), f'notice_{notice_id}')[:40]
    return _safe_filename(f'{prefix}_{title}', f'notice_{notice_id}')

def _persist_to_disk(db, notice_id: int, filename: str, digest: str, raw: bytes) -> str:
    """将附件实体保存到用户配置的自定义本地目录，按项目编号/公告名分文件夹归档。"""
    settings = get_settings(db)
    base_dir = Path(settings['files_dir'])
    folder = base_dir / _notice_folder_name(db, notice_id)
    folder.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_filename(filename)
    target = folder / safe_name
    if target.exists():
        # If identical bytes already exist on disk, reuse without creating duplicates
        if hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            return str(target.resolve())
        stem, suffix = target.stem, target.suffix
        target = folder / f'{stem}_{digest[:8]}{suffix}'
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(raw)
            handle.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    return str(target.resolve())

def read_csv(db, raw):
    if len(raw) > LIMIT:
        raise ValueError('CSV 上限 15 MB')
    try:
        t = raw.decode('utf-8-sig')
    except UnicodeError:
        raise ValueError('CSV 请另存为 UTF-8')
    reader = csv.DictReader(io.StringIO(t, newline=''))
    if not {'原文网址', '公告标题', '正文'} <= set(reader.fieldnames or []):
        raise ValueError('请保留模板的原文网址、公告标题、正文列')
    counts = {'added': 0, 'changed': 0, 'same': 0}
    for i, row in enumerate(reader, 2):
        r = {v: (row.get(k) or '').strip() for k, v in FIELDS.items()}
        r['source'] = 'manual:' + (r['source'] or '人工')
        if r.get('published'):
            date = readable_date(r['published'])
            if not date:
                raise ValueError(f'第{i}行发布时间无效')
            r['published'] = date
        if r['stage'] and r['stage'] not in ('计划', '采购', '变更', '结果', '候选', '终止'):
            raise ValueError(f'第{i}行阶段无效')
        try:
            _, state = save(db, r)
        except ValueError as exc:
            raise ValueError(f'第{i}行：{exc}') from exc
        counts[state] += 1
    if sum(counts.values()) == 0:
        raise ValueError('文件中没有数据行')
    return counts

def sample(db):
    rows = json.loads(read_resource_text('examples/样本.json'))
    counts = {'added': 0, 'changed': 0, 'same': 0}
    for r in rows:
        _, outcome = save(db, r)
        counts[outcome] += 1
    return counts

def archive_check(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if sum(x.file_size for x in z.infolist()) > 40 * 1024 * 1024:
            raise ValueError('解压体积超过40MB')

def attachment_text(name, raw):
    ext = Path(name).suffix.lower()
    if ext == '.txt':
        return raw.decode('utf-8-sig', errors='replace')[:180000]
    if ext == '.docx':
        archive_check(raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            doc = ET.fromstring(z.read('word/document.xml'))
        ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
        return '\n'.join(''.join(n.text or '' for n in p.iter(ns + 't')) for p in doc.iter(ns + 'p'))[:180000]
    if ext == '.pdf':
        try:
            from pypdf import PdfReader
        except ImportError:
            return ''
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            return ''
        return '\n'.join(f'[P{i}] {p.extract_text() or ""}' for i, p in enumerate(reader.pages[:80], 1)).strip()[:180000]
    if ext == '.xlsx':
        try:
            import openpyxl
        except ImportError:
            return ''
        archive_check(raw)
        book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            lines = []
            for sheet in book.worksheets[:20]:
                for i, row in enumerate(sheet.iter_rows(max_row=min(sheet.max_row or 1, 2000), max_col=min(sheet.max_column or 1, 40), values_only=True), 1):
                    text = ' | '.join(str(v) for v in row if v is not None)
                    if text:
                        lines.append(f'[{sheet.title} 行{i}] {text}')
            return '\n'.join(lines)[:180000]
        finally:
            book.close()
    return ''

def add_file(db, key, name, raw, source_url: str = ''):
    """保存附件并落盘到自定义目录，执行 URL + SHA-256 双层防重复校验。"""
    if not raw or len(raw) > LIMIT:
        raise ValueError('附件必须为 1 字节至 15 MB')
    name = _safe_filename(Path(name.replace('\\', '/')).name)
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError('附件类型支持 TXT、PDF、DOC/DOCX、XLS/XLSX、ZIP、RAR')
    if ext in ('.docx', '.xlsx'):
        archive_check(raw)
    if ext == '.pdf' and b'%PDF-' not in raw[:1024]:
        raise ValueError('PDF 文件格式无效')
    if not db.execute('UPDATE notice SET hidden=hidden WHERE id=?', (key,)).rowcount:
        raise ValueError('公告不存在')

    digest = hashlib.sha256(raw).hexdigest()
    existing_same = db.execute(
        'SELECT id, name, local_path FROM files WHERE notice_id=? AND hash=?', (key, digest),
    ).fetchone()
    if existing_same:
        local_path = existing_same['local_path']
        if not local_path or not Path(local_path).is_file():
            local_path = _persist_to_disk(db, key, existing_same['name'], digest, raw)
            db.execute('UPDATE files SET local_path=? WHERE id=?', (local_path, existing_same['id']))
        return {'id': existing_same['id'], 'status': 'duplicate', 'local_path': local_path,
                'message': '本公告已关联相同内容，已核对本地路径'}

    text = attachment_text(name, raw)
    existing_global = db.execute(
        "SELECT local_path FROM files WHERE hash=? AND local_path!='' ORDER BY id DESC", (digest,),
    )
    local_path = next((r['local_path'] for r in existing_global if Path(r['local_path']).is_file()), '')
    dedup_note = '（已复用本地原件）' if local_path else ''
    if not local_path:
        local_path = _persist_to_disk(db, key, name, digest, raw)
    usable = bool(re.sub(r'\[P\d+\]|\s', '', text))
    fid = db.execute(
        'INSERT INTO files(notice_id,name,hash,content,created,source_url,local_path) VALUES(?,?,?,?,?,?,?)',
        (key, name, digest, raw, now(), (source_url or '').strip(), local_path),
    ).lastrowid
    if usable:
        rules = list_keyword_rules(db)
        hits = analyze({'title': '', 'body': text}, rules)
        for h in hits:
            h['file'] = name
        db.execute('INSERT OR IGNORE INTO file_text VALUES(?,?,?,?)', (key, digest, text, pack(hits)))
        db.execute("UPDATE notice SET review='待复核',hidden=0 WHERE id=?", (key,))
    msg = ('已提取附件文字并保存至本地目录' if usable else '已保存原件至本地目录') + dedup_note
    return {'id': fid, 'status': 'saved', 'local_path': local_path, 'message': msg}

def download_attachment(db, notice_id: int, url: str, hint_name: str = '', cookie: str = '', fetcher=None, *, cookie_host='', refresh=False) -> dict:
    """从公开链接下载招投标附件到自定义本地目录，下载前按 URL 去重，下载后按 SHA-256 去重。"""
    clean_url = (url or '').strip()
    parsed = urlsplit(clean_url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ValueError('附件链接无效')

    def link(result):
        db.execute(
            """INSERT INTO file_links(notice_id,url,file_id) VALUES(?,?,?)
               ON CONFLICT(notice_id,url) DO UPDATE SET file_id=excluded.file_id""",
            (notice_id, clean_url, result['id']),
        )
        return result

    if not refresh:
        cached = db.execute(
            """SELECT f.name,f.content,f.local_path FROM file_links l JOIN files f ON f.id=l.file_id
               WHERE l.url=? ORDER BY (l.notice_id=?) DESC,f.id DESC LIMIT 1""",
            (clean_url, notice_id),
        ).fetchone()
        if cached and cached['local_path'] and Path(cached['local_path']).is_file():
            result = add_file(db, notice_id, cached['name'], cached['content'], source_url=clean_url)
            if result['status'] == 'saved':
                result.update(status='linked', message='已将本地原件关联到当前公告')
            return link(result)

    if fetcher is not None:
        raw, server_name = fetcher(clean_url)
    else:
        req = request.Request(clean_url, headers={'User-Agent': BROWSER_UA})
        if cookie and credential_url(clean_url, cookie_host):
            # urllib 不会把这个请求头复制到重定向请求。
            req.add_unredirected_header('Cookie', cookie)
        with request.urlopen(req, timeout=20) as resp:
            ctype = (resp.headers.get('Content-Type') or '').lower()
            if 'text/html' in ctype:
                raise ValueError('该链接返回的是网页（可能需要登录或验证码），请先在浏览器打开下载后手工关联')
            raw = resp.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise ValueError('远程附件超过 15 MB 上限')
            cd = resp.headers.get('Content-Disposition') or ''
            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
            server_name = unquote(m[1]).strip() if m else ''

    url_name = unquote(Path(parsed.path).name)
    chosen = server_name or (url_name if Path(url_name).suffix.lower() in ALLOWED_EXTS else '') or hint_name or 'tender_file.pdf'
    if Path(chosen).suffix.lower() not in ALLOWED_EXTS:
        if raw[:5] == b'%PDF-':
            chosen += '.pdf'
        elif raw[:2] == b'PK':
            chosen += '.docx'
        else:
            chosen += '.txt'
    return link(add_file(db, notice_id, chosen, raw, source_url=clean_url))

def safe_cell(value):
    s = str(value) if value is not None else ''
    return "'" + s if s.lstrip().startswith(('=', '+', '-', '@')) or s.startswith(('\t', '\r', '\n')) else s

def export(rows):
    out = io.StringIO(newline='')
    w = csv.writer(out)
    w.writerow(['来源', '项目编号', '标包', '标题', '阶段', '发布时间', '主题', '复核状态', '投标截止候选', '原文网址'])
    for r in rows:
        w.writerow([safe_cell(v) for v in (r.get('source_name') or r['source'], r['project_no'], r['lot'], r['title'], r['stage'], r['published'], '、'.join(r['tags']), r['review'], ' / '.join(r['dates'].get('投标截止', [])), r['url'])])
    return out.getvalue().encode('utf-8-sig')
