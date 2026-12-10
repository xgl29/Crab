"""工业标讯工作台 V2.1 入口 — 多平台接入、时间段筛选、防重文件中心、验证/登录接管与自定义关键词。"""
import argparse
import json
import sys
import threading
import webbrowser
from contextlib import closing
from pathlib import Path
from tender import __version__, browser, imports, jobs, store
from tender.resources import app_home
from tender.server import make_server

def main(argv=None):
    default_db = app_home() / 'data' / 'tenders.sqlite3'
    cli = argparse.ArgumentParser(description=f'工业标讯工作台 V{__version__}（本地单机版）')
    cli.add_argument('--version', action='version', version=__version__)
    cli.add_argument('--db', type=Path, default=default_db, help='SQLite 数据库路径')
    cmds = cli.add_subparsers(dest='command')

    serve = cmds.add_parser('serve', help='启动本地网页工作台')
    serve.add_argument('--port', type=int, default=8765)
    serve.add_argument('--open', action='store_true', help='自动打开默认浏览器')

    cmds.add_parser('browser-check', help='实际启动并关闭浏览器引擎')
    cmds.add_parser('demo', help='加载离线示例公告')
    cmds.add_parser('platforms', help='列出已启用的招投标平台')

    scan = cmds.add_parser('crawl', help='对指定平台执行一次采集')
    scan.add_argument('source', help='平台 ID，例如 energy / csg / ccgp / p_市040')
    scan.add_argument('--pages', type=int, default=1)
    scan.add_argument('--limit', type=int, default=20)
    scan.add_argument('--date-from', default=None, help='起始发布日期 YYYY-MM-DD')
    scan.add_argument('--date-to', default=None, help='结束发布日期 YYYY-MM-DD')
    scan.add_argument('--retry', action='store_true')
    scan.add_argument('--no-browser', action='store_true', help='遇到验证时不自动拉起浏览器')

    imp = cmds.add_parser('import-csv', help='导入 UTF-8 CSV 公告')
    imp.add_argument('file', type=Path)

    exp = cmds.add_parser('export', help='导出当前台账为 CSV')
    exp.add_argument('file', type=Path)

    args = cli.parse_args(argv)
    if args.command == 'browser-check':
        result = browser.test_browser()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['available'] else 2
    store.init(args.db)

    if args.command in (None, 'serve'):
        port = getattr(args, 'port', 8765)
        http = make_server(args.db, port)
        url = f'http://127.0.0.1:{http.server_port}'
        print(f'工业标讯工作台 V{__version__} 已启动：{url}   （按 Ctrl+C 停止）', flush=True)
        if getattr(args, 'open', False):
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            http.server_close()
        return 0

    if args.command == 'crawl':
        result = jobs.run(
            args.db,
            args.source,
            args.pages,
            args.limit,
            retry=args.retry,
            allow_browser_open=not args.no_browser,
            date_from=args.date_from,
            date_to=args.date_to,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['status'] == '完成' else 2

    with closing(store.connect(args.db)) as db, db:
        if args.command == 'platforms':
            plats = store.list_platforms(db, enabled_only=True)
            result = [{'id': p['id'], 'orig_id': p['orig_id'], 'name': p['name'], 'grade': p['grade'], 'adapter': p['adapter']} for p in plats]
        elif args.command == 'demo':
            result = imports.sample(db)
        elif args.command == 'import-csv':
            result = imports.read_csv(db, args.file.read_bytes())
        else:
            rows = store.current(db)
            args.file.write_bytes(imports.export(rows))
            result = {'exported': len(rows)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
