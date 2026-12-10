#!/usr/bin/env python3
"""Windows/Linux 本机一键并发实测 241 个招投标平台可采性脚本。

用法：
  把本脚本放到《工业设备招投标网站筛分与获取路径.xlsx》（或 V2.2 解压目录）旁边，运行：
      python batch_probe_241.py
  程序将在约 1~2 分钟内并发探测全部 241 个网站，自动识别：
    1-可直接静态爬取 / 2-需浏览器动态渲染 / 3-需人工验证或登录 / 4-存在反爬屏障(403/429/WAF) / 5-超时或无法连接
  并输出 UTF-8 CSV 报告：本机实测结果_241平台.csv（可直接用 Excel 打开）。
"""
import concurrent.futures
import csv
import json
import re
import ssl
import sys
import time
from pathlib import Path
from urllib import error, request
from urllib.parse import urlsplit

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
CAPTCHA_RE = re.compile(r'请输入验证码|滑块验证|滑动验证|安全验证|人机验证|访问过于频繁|Access Denied|阿里云盾|瑞数|Checking your browser', re.I)
LOGIN_RE = re.compile(r'<input[^>]+type=["\']?password|请先登录|用户登录|扫码登录|会员登录|CA登录|登录后查看', re.I)
LINK_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TENDER_RE = re.compile(r'公告|招标|采购|项目|公示|变更|结果|磋商|询价|设备|改造|维修')

def load_sites():
    here = Path(__file__).resolve().parent
    # 优先读取同目录或 src/data 下的 platforms_catalog.json
    for cand in [here / 'src' / 'data' / 'platforms_catalog.json', here / 'data' / 'platforms_catalog.json']:
        if cand.is_file():
            return json.loads(cand.read_text('utf-8'))
    # 否则尝试读取同目录 Excel
    xlsx = next(here.glob('*招投标网站筛分*.xlsx'), None)
    if xlsx:
        import openpyxl
        wb = openpyxl.load_workbook(xlsx, data_only=True)
        ws, wu = wb['筛分明细'], wb['网址与证据']
        umap = {str(wu.cell(r, 1).value).strip(): str(wu.cell(r, 6).value or wu.cell(r, 5).value or '').strip()
                for r in range(4, wu.max_row + 1) if wu.cell(r, 1).value}
        sites = []
        for r in range(4, ws.max_row + 1):
            rid = str(ws.cell(r, 1).value or '').strip()
            if not rid:
                continue
            sites.append({
                'orig_id': rid,
                'name': str(ws.cell(r, 3).value or '').strip(),
                'region': str(ws.cell(r, 4).value or '').strip(),
                'entry_url': umap.get(rid, ''),
            })
        return sites
    raise SystemExit('未在当前目录找到 platforms_catalog.json 或《工业设备招投标网站筛分与获取路径.xlsx》')

def probe_one(site):
    url = (site.get('entry_url') or '').strip()
    base = {'原表ID': site.get('orig_id', ''), '平台名称': site.get('name', ''), '地区': site.get('region', ''), '测试网址': url}
    if not url.startswith(('http://', 'https://')):
        return {**base, '实测分类': '5-超时或无法连接', 'HTTP状态': '-', '候选公告链接数': 0, '详情说明': '无有效入口网址'}
    ctx = ssl.create_default_context()
    req = request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9'})
    t0 = time.monotonic()
    try:
        with request.urlopen(req, timeout=10, context=ctx) as resp:
            code = resp.status
            final_url = resp.geturl()
            raw = resp.read(500_000)
            html = raw.decode(resp.headers.get_content_charset() or 'utf-8', errors='replace')
            ms = int((time.monotonic() - t0) * 1000)
            if re.search(r'login|signin|passport|sso|captcha|verify', final_url, re.I):
                return {**base, '实测分类': '3-需人工验证或登录', 'HTTP状态': code, '候选公告链接数': 0, '详情说明': f'重定向至登录/验证页 ({ms}ms)'}
            if len(html) < 40000 and CAPTCHA_RE.search(html):
                return {**base, '实测分类': '4-存在反爬屏障(403/429/WAF)', 'HTTP状态': code, '候选公告链接数': 0, '详情说明': f'检测到验证码/WAF安全校验 ({ms}ms)'}
            if len(html) < 40000 and LOGIN_RE.search(html) and not re.search(r'招标公告|采购公告', html):
                return {**base, '实测分类': '3-需人工验证或登录', 'HTTP状态': code, '候选公告链接数': 0, '详情说明': f'页面要求账号登录 ({ms}ms)'}
            links = 0
            for href, text in LINK_RE.findall(html):
                txt = re.sub(r'<[^>]+>|\s+', '', text)
                if len(txt) >= 10 and TENDER_RE.search(txt) and not href.lower().startswith('javascript:'):
                    links += 1
            if links >= 3:
                return {**base, '实测分类': '1-可直接静态爬取', 'HTTP状态': code, '候选公告链接数': links, '详情说明': f'直采可读，发现 {links} 条候选公告链接 ({ms}ms)'}
            return {**base, '实测分类': '2-需浏览器动态渲染', 'HTTP状态': code, '候选公告链接数': links, '详情说明': f'页面打开正常但静态公告链接少({links}条)，疑似JS动态加载 ({ms}ms)'}
    except error.HTTPError as e:
        if e.code == 401:
            return {**base, '实测分类': '3-需人工验证或登录', 'HTTP状态': 401, '候选公告链接数': 0, '详情说明': 'HTTP 401 需要登录'}
        if e.code in (403, 429, 521, 567):
            return {**base, '实测分类': '4-存在反爬屏障(403/429/WAF)', 'HTTP状态': e.code, '候选公告链接数': 0, '详情说明': f'HTTP {e.code} 反爬/限流/WAF拦截'}
        return {**base, '实测分类': '5-超时或无法连接', 'HTTP状态': e.code, '候选公告链接数': 0, '详情说明': f'HTTP {e.code} 错误'}
    except Exception as e:
        return {**base, '实测分类': '5-超时或无法连接', 'HTTP状态': 'ERR', '候选公告链接数': 0, '详情说明': str(e)[:120]}

def main():
    sites = load_sites()
    print(f'开始并发实测 {len(sites)} 个招投标网站（16 线程，约需 1~2 分钟）...')
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for i, res in enumerate(pool.map(probe_one, sites), 1):
            results.append(res)
            if i % 20 == 0 or i == len(sites):
                print(f'进度：{i}/{len(sites)}', flush=True)
    out = Path(__file__).resolve().parent / '本机实测结果_241平台.csv'
    with out.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['原表ID', '平台名称', '地区', '实测分类', 'HTTP状态', '候选公告链接数', '详情说明', '测试网址'])
        w.writeheader()
        w.writerows(results)
    from collections import Counter
    print('\n实测汇总：')
    for k, v in sorted(Counter(r['实测分类'] for r in results).items()):
        print(f'  {k}: {v}')
    print(f'\n结果已保存至：{out}')

if __name__ == '__main__':
    main()
