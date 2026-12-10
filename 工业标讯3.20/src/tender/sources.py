"""多平台来源适配器：专用适配器（国能/南网/中国政府采购网/全国平台）及 262 平台通用规则引擎。"""
import re
from urllib.parse import urlsplit
from .extract import Page

TENDER_LABEL_RE = re.compile(
    r'公告|招标|采购|项目|公示|变更|澄清|结果|候选|询价|询比|磋商|谈判|竞价|设备|改造|维修|备件|监测|诊断|润滑|泵站|机组|计划'
)
NEWS_EXCLUDE_RE = re.compile(
    r'管理办法|暂行办法|典型案例|政策交流|征求意见|论坛在|简要情况|全流程电子化|评审生态|新闻|要闻|工作动态|操作手册|操作指引|放假及工作安排|不良行为|供应商大会|诈骗|电子签章',
    re.I,
)
GENERIC_DETAIL_URL_RE = re.compile(
    r'(?:/20\d{6}/|/\d{6}/t20\d{6}_|/cms/channel/|/zbgg/|/cggg/|/zbjjxx/|/gg/|/zb/|/cg/|/info/|/article/|/show/|/view/|'
    r'detail|content|bulletin|notice|tender|purchase|announcement|jyxx.*\.(?:s?html?|jhtml)|'
    r'/\d{5,}\.(?:s?html?|jhtml)$|(?:guid|id|infoid|noticeid|bulletinid|projectid|uuid)=[A-Za-z0-9\-_]{5,})',
    re.I,
)
SKIP_URL_RE = re.compile(
    r'(?:login|signin|register|logout|download|/xw/|/zcfg/|index\.(?:s?html?|jhtml)$|\.(?:pdf|docx?|xlsx?|zip|rar|jpg|jpeg|png|gif|svg|css|js)(?:$|\?))',
    re.I,
)
NEXT_PAGE_RE = re.compile(r'下\s*(?:一\s*)?页|^next$|^>$|^»$', re.I)

def _norm_host(h: str) -> str:
    return (h or '').lower().strip().split(':')[0]

def allowed(platform: dict, url: str) -> bool:
    p = urlsplit(url)
    if p.scheme not in ('http', 'https'):
        return False
    target_host = _norm_host(p.netloc)
    plat_host = _norm_host(platform.get('host', ''))
    if not target_host or not plat_host:
        return False
    if target_host == plat_host or target_host.endswith('.' + plat_host) or plat_host.endswith('.' + target_host):
        return True
    # 兼容同一主域名下的不同子域名跳转（如 ebid.sinochemitc.com <-> e.sinochemitc.com）
    t_parts = target_host.split('.')
    p_parts = plat_host.split('.')
    if len(t_parts) >= 3 and len(p_parts) >= 3:
        t_root = '.'.join(t_parts[-3:] if t_parts[-2] in ('com', 'gov', 'org', 'net', 'edu') and t_parts[-1] == 'cn' else t_parts[-2:])
        p_root = '.'.join(p_parts[-3:] if p_parts[-2] in ('com', 'gov', 'org', 'net', 'edu') and p_parts[-1] == 'cn' else p_parts[-2:])
        return t_root == p_root and len(t_root) >= 5
    return False

def credential_url(url: str, host: str) -> bool:
    target = urlsplit(url)
    return (target.scheme == 'https' and bool(host) and target.hostname == host.lower()
            and target.port in (None, 443) and target.username is None)


def discover(platform: dict, url: str, html: str):
    """从列表页提取公告详情链接与下一页链接，自动过滤新闻与政策法规条目。"""
    adapter = platform.get('adapter', 'generic_html')
    page = Page(url, html)
    items = {}
    following = None

    if adapter == 'energy':
        pattern = r'^/bidweb/001/(?:\d+/)+\d{8}/[^/]+\.html$'
        for target, label in page.links:
            if not allowed(platform, target):
                continue
            if re.search(pattern, urlsplit(target).path) and label:
                if len(label) > len(items.get(target, '')):
                    items[target] = label
            if NEXT_PAGE_RE.search(label) and urlsplit(target).path.rsplit('/', 1)[0] == urlsplit(url).path.rsplit('/', 1)[0] and target != url:
                following = target
    elif adapter == 'csg':
        pattern = r'^/[a-zA-Z]+/\d+\.jhtml$'
        for target, label in page.links:
            if not allowed(platform, target):
                continue
            if re.search(pattern, urlsplit(target).path) and label:
                if len(label) > len(items.get(target, '')):
                    items[target] = label
            if NEXT_PAGE_RE.search(label) and urlsplit(target).path.rsplit('/', 1)[0] == urlsplit(url).path.rsplit('/', 1)[0] and target != url:
                following = target
    elif adapter == 'ccgp':
        pattern = r'/cggg/.+/t20\d{6}_\d+\.htm$'
        for target, label in page.links:
            if not allowed(platform, target):
                continue
            clean_label = re.sub(r'\s+', ' ', label or '').strip()
            if re.search(pattern, urlsplit(target).path, re.I) and clean_label and not NEWS_EXCLUDE_RE.search(clean_label):
                if len(clean_label) > len(items.get(target, '')):
                    items[target] = clean_label
            if NEXT_PAGE_RE.search(clean_label) and target != url:
                following = target
    else:
        for target, label in page.links:
            if not allowed(platform, target) or target == url:
                continue
            clean_label = re.sub(r'\s+', ' ', label or '').strip()
            if NEXT_PAGE_RE.search(clean_label) and target != url:
                following = target
                continue
            if len(clean_label) < 8 or SKIP_URL_RE.search(target) or NEWS_EXCLUDE_RE.search(clean_label):
                continue
            if GENERIC_DETAIL_URL_RE.search(target) and TENDER_LABEL_RE.search(clean_label):
                if len(clean_label) > len(items.get(target, '')):
                    items[target] = clean_label
        if not items:
            for target, label in page.links:
                if not allowed(platform, target) or target == url:
                    continue
                clean_label = re.sub(r'\s+', ' ', label or '').strip()
                if len(clean_label) >= 12 and not SKIP_URL_RE.search(target) and not NEWS_EXCLUDE_RE.search(clean_label) and TENDER_LABEL_RE.search(clean_label):
                    if len(clean_label) > len(items.get(target, '')):
                        items[target] = clean_label

    if not items:
        raise ValueError('未发现项目行，可能为动态渲染页、模板变更或访问受限')
    return items, following
