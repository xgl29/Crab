"""公告正文抽取、标包识别、可配置关键词引擎与关键词吻合度评分算法（0-100）。"""
import re
from collections import defaultdict
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

DATE = r'20\d{2}[-年/.]\s*\d{1,2}[-月/.]\s*\d{1,2}日?(?:[ T]+\d{1,2}[:时：]\d{1,2}分?(?::\d{2})?)?'
URL_DATE = re.compile(r'(?:/|t)(20\d{2})[-_/]?([01]\d)[-_/]?([0-3]\d)(?:[/_\.]|$)')
BLOCKS = set('p div li tr h1 h2 h3 h4 h5 br section article table header footer'.split())
LOT = re.compile(r'(?:标包|包件|标段|第)\s*([0-9一二三四五六七八九十]+)\s*(?:标包|标段|包)?\s*[:：]')
ONCLICK_URL_RE = re.compile(r"""(?:window\.open|location\.href\s*=|openDetail|goDetail|toDetail|viewDetail)\s*\(\s*['"]([^'"]+)['"]""", re.I)

DEFAULT_EQUIP = (
    '泵, 风机, 压缩机, 齿轮箱, 减速机, 轴承, 主轴, 轧机, 磨煤机, 辊, 输煤, 输送, '
    '破碎, 机组, 转动设备, 旋转设备, 电机, 传动, 机床, 机电设备, 汽轮机, 球磨机, '
    '皮带机, 提升机, 空压机, 透平, 回转窑, 立磨, 烧结机, 高炉, 设备'
)

CONDITION_ALIASES = ('设备状态智能检测', '设备状态智能监测')
LEGACY_CONDITION_TERMS = {
    'must_any': '振摆传感器, 振动监测, 温振, 振动诊断, 状态监测, 轴位移, 位移传感器, 故障诊断, 油液监测, 预测性维护, 在线监测, 无损检测, 声学检测',
    'context_any': (
        '泵, 风机, 压缩机, 齿轮箱, 减速机, 轴承, 主轴, 轧机, 磨煤机, 辊, 输煤, 输送, '
        '破碎, 机组, 转动设备, 旋转设备, 电机, 传动, 机床, 机电设备, 振摆传感器, 温振, 振动诊断, 故障诊断, 油液监测'
    ),
}

DEFAULT_KEYWORD_RULES = [
    {
        'name': '机械设备备件',
        'enabled': 1,
        'must_any': '备品备件, 备件, 配件, 辊套, 衬瓦, 叶轮, 机械密封, 轴承座, 磨辊, 联轴器, 轴套',
        'context_any': DEFAULT_EQUIP + ', 采购, 供货, 更换, 加工',
        'exclude_any': '汽车配件, 办公配件, 电脑配件, 手机配件, 医疗配件, 食堂, 家具, 绿化',
        'override_any': '',
    },
    {
        'name': '设备润滑改造',
        'enabled': 1,
        'must_any': '集中润滑, 自动润滑, 自动注脂, 干油站, 稀油站, 润滑改造, 润滑系统, 润滑站, 油雾润滑, 油气润滑, 智能润滑, 润滑, 注脂, 过滤筒, 油泵, 分配器',
        'context_any': '改造, 升级, 加装, 自动注脂, 集中润滑, 自动润滑, 润滑系统, 润滑站, 油气润滑, 油雾润滑, 智能润滑, 干油, 稀油',
        'exclude_any': '润滑油采购, 润滑脂采购, 润滑油(脂)集中采购, 润滑油脂采购, 机油采购, 车用润滑油, 食用油, 化妆品, 美容',
        'override_any': '集中润滑, 自动注脂, 自动润滑, 润滑改造, 油气润滑, 油雾润滑, 智能润滑',
    },
    {
        'name': '设备智能化改造',
        'enabled': 1,
        'must_any': '自动化, 智能化, 无人值守, 智能巡检, 智能控制, PLC, DCS, 控制系统, 联锁',
        'context_any': DEFAULT_EQUIP + ', 产线, 生产线, 车间, 矿山, 煤矿, 选煤, 选矿, 选厂, 轧钢, 水泥窑, 锅炉, 变电站, 泵站',
        'exclude_any': '办公自动化, 园区安防, 会议室, 门禁, 监控摄像头, 智慧校园, 校园, 医院, 病房, 宿舍, 食堂, 办公楼, 住宅, 物业, 酒店, 公寓, 政务, 档案, 图书馆, 展厅, 路灯, 交通信号',
        'override_any': '智能巡检, 无人值守泵站, 无人值守压风机',
    },
    {
        'name': '设备状态监测',
        'enabled': 1,
        'must_any': ', '.join((
            LEGACY_CONDITION_TERMS['must_any'],
            'PHM, 油液在线监测, 铁谱, 声纹监测, 红外测温, 局部放电, 旋转机械监测, 动平衡, 预防诊断性试验',
            *CONDITION_ALIASES,
        )),
        'context_any': ', '.join((
            DEFAULT_EQUIP,
            '振摆传感器, 温振, 振动诊断, 故障诊断, 油液监测, PHM, 预测性维护, 预防诊断性试验',
            *CONDITION_ALIASES,
        )),
        'exclude_any': '基坑, 沉降, 边坡, 水质, 地表形变, SF6, 气体泄漏, 环境监测, 空气质量, 烟气在线监测, 废水在线监测, 污水在线监测, 污染源在线监测, CEMS, 扬尘, 噪声监测, 碳排放, 辐射监测, 医疗, 桥梁, 隧道, 大坝变形, 食品安全',
        'override_any': '轴承振动, 主轴位移, 振摆传感器, 齿轮箱振动, 油液在线监测, 旋转机械监测',
    },
]

def split_terms(raw: str) -> list[str]:
    if not raw:
        return []
    parts = re.split(r'[,，、;；\n\r]+', str(raw))
    seen = []
    for p in parts:
        t = p.strip()
        if t and t not in seen:
            seen.append(t)
    return seen

def _match_any(text: str, terms: list[str]) -> list[str]:
    if not terms:
        return []
    low = text.lower()
    return [t for t in terms if t.lower() in low]

def match_rules(text: str, rules: list[dict] | None = None) -> list[dict]:
    active_rules = DEFAULT_KEYWORD_RULES if rules is None else rules
    results = []
    for rule in active_rules:
        if not rule.get('enabled', 1):
            continue
        must_terms = split_terms(rule.get('must_any', ''))
        if not must_terms:
            continue
        must_hits = _match_any(text, must_terms)
        if not must_hits:
            continue
        ctx_terms = split_terms(rule.get('context_any', ''))
        ctx_hits = _match_any(text, ctx_terms) if ctx_terms else []
        if ctx_terms and not ctx_hits:
            continue
        excl_terms = split_terms(rule.get('exclude_any', ''))
        excl_hits = _match_any(text, excl_terms) if excl_terms else []
        ovr_terms = split_terms(rule.get('override_any', ''))
        ovr_hits = _match_any(text, ovr_terms) if ovr_terms else []
        if excl_hits and not ovr_hits:
            continue
        results.append({
            'tag': rule['name'],
            'keywords': sorted(set(must_hits + ovr_hits)),
        })
    return results

def labels(text: str, rules: list[dict] | None = None) -> list[str]:
    return [m['tag'] for m in match_rules(text, rules)]

# 在列表标题预筛阶段，过于宽泛的词单独出现时需排除明显非工业场景，减少无效详情请求
_BROAD_TITLE_TERMS = {'智能化', '自动化', '控制系统', '在线监测', '润滑', '配件', '备件', '油泵'}
_NON_INDUSTRIAL_TITLE_RE = re.compile(
    r'校园|学校|小学|中学|大学|医院|病房|食堂|餐饮|保洁|物业|安保|保安|绿化|园林|办公楼|写字楼|宿舍|公寓|酒店|展厅|图书馆|政务|路灯|交通信号|烟气在线|废水在线|污水在线|水质监测|空气质量|扬尘|基坑|边坡|沉降',
    re.I,
)

def matches_discovery_keywords(title: str, rules: list[dict] | None = None) -> bool:
    """列表发现阶段关键词预过滤：结合排除词与工业场景过滤，避免无效详情抓取。"""
    active_rules = DEFAULT_KEYWORD_RULES if rules is None else rules
    enabled_rules = [r for r in active_rules if r.get('enabled', 1)]
    if not enabled_rules:
        return True
    non_ind = bool(_NON_INDUSTRIAL_TITLE_RE.search(title or ''))
    for r in enabled_rules:
        must_terms = split_terms(r.get('must_any', ''))
        ovr_terms = split_terms(r.get('override_any', ''))
        excl_terms = split_terms(r.get('exclude_any', ''))
        must_hits = _match_any(title, must_terms)
        ovr_hits = _match_any(title, ovr_terms)
        if must_hits or ovr_hits:
            if excl_terms and _match_any(title, excl_terms) and not ovr_hits:
                continue
            # 若标题命中明显非工业场景且仅命中宽泛词（无强特征覆盖词），直接跳过
            if non_ind and not ovr_hits and all(h in _BROAD_TITLE_TERMS for h in must_hits):
                continue
            return True
    return False

def compute_match_score(title: str, hits: list[dict], rules: list[dict] | None = None) -> tuple[int, list[str]]:
    """计算公告的关键词吻合度评分（0~100）及去重命中词列表，用于商机台账降序排列。

    评分维度：
      1. 命中业务主题数：首主题 35 分，每增 1 个主题 +20 分（上限 55 分）
      2. 命中不同核心关键词种类数：每词 +8 分（上限 24 分）
      3. 标题直接命中核心关键词：+12 分（强相关信号）
      4. 有效正文证据句数量：2 句 +5 分，3 句及以上 +9 分（上限 9 分）
    """
    if not hits:
        return 0, []
    tags = {h.get('tag', '') for h in hits if h.get('tag')}
    kws = []
    for h in hits:
        for k in h.get('keywords', []):
            if k and k not in kws:
                kws.append(k)
    topic_score = min(55, 35 + max(0, len(tags) - 1) * 20) if tags else 0
    kw_score = min(24, len(kws) * 8)
    title_low = (title or '').lower()
    title_hit = any(k.lower() in title_low for k in kws) or (bool(title) and bool(match_rules(title, rules)))
    title_score = 12 if title_hit else 0
    unique_quotes = {h.get('quote', '') for h in hits if h.get('quote')}
    density_score = 9 if len(unique_quotes) >= 3 else (5 if len(unique_quotes) == 2 else 2)
    total = min(100, topic_score + kw_score + title_score + density_score)
    return total, kws

class Page(HTMLParser):
    def __init__(self, base, html):
        super().__init__(convert_charrefs=True)
        self.base, self.links, self.parts, self.headings = base, [], [], []
        self.anchor = self.heading = None
        self.skip = 0
        self.feed(html)
        self.close()
        self.lines = [re.sub(r'\s+', ' ', x).strip() for x in ''.join(self.parts).split('\n') if x.strip()]

    def _resolve_target(self, raw_href: str, attrs: dict) -> str:
        href = (raw_href or '').strip()
        if href and not href.lower().startswith(('javascript:', 'mailto:', 'tel:', '#')):
            return urljoin(self.base, href)
        for attr_key in ('data-href', 'data-url', 'data-link'):
            val = (attrs.get(attr_key) or '').strip()
            if val and not val.lower().startswith(('javascript:', '#')):
                return urljoin(self.base, val)
        onclick = (attrs.get('onclick') or '').strip()
        if onclick:
            m = ONCLICK_URL_RE.search(onclick)
            if m and not m[1].lower().startswith(('javascript:', '#')):
                return urljoin(self.base, m[1].strip())
        return ''

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'noscript'):
            self.skip += 1
        if self.skip:
            return
        attrs = dict(attrs)
        if tag in BLOCKS:
            self.parts.append('\n')
        if tag in ('td', 'th'):
            self.parts.append(' | ')
        if tag in ('h1', 'h2', 'title'):
            self.heading = (tag, [])
        if tag == 'a':
            target = self._resolve_target(attrs.get('href') or '', attrs)
            self.anchor = (target, [], attrs.get('title') or '')
        elif tag in ('li', 'tr', 'div', 'span') and any(k in attrs for k in ('onclick', 'data-href', 'data-url')):
            target = self._resolve_target('', attrs)
            if target and not self.anchor:
                self.anchor = (target, [], attrs.get('title') or '')
        if tag == 'meta' and attrs.get('name', '').lower() == 'articletitle':
            self.headings.append(('meta', attrs.get('content', '')))

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'noscript'):
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in ('a', 'li', 'tr', 'div', 'span') and self.anchor:
            url, pieces, title = self.anchor
            if url:
                self.links.append((url, ''.join(pieces).strip() or title))
            self.anchor = None
        if self.heading and tag == self.heading[0]:
            self.headings.append((tag, ''.join(self.heading[1]).strip()))
            self.heading = None
        if tag in BLOCKS:
            self.parts.append('\n')

    def handle_data(self, data):
        if self.skip:
            return
        self.parts.append(data)
        if self.anchor:
            self.anchor[1].append(data)
        if self.heading:
            self.heading[1].append(data)

def readable_date(raw):
    nums = [int(x) for x in re.findall(r'\d+', raw or '')]
    if len(nums) < 3:
        return ''
    try:
        stamp = datetime(*nums[:5])
    except ValueError:
        return ''
    return stamp.strftime('%Y-%m-%d %H:%M' if len(nums) >= 5 else '%Y-%m-%d')

def stage(title):
    for pattern, label in [
        ('终止|终结|取消|流标|废标', '终止'),
        ('中标候选|成交候选', '候选'),
        ('中标|成交结果|结果公告', '结果'),
        ('延期|澄清|更正|变更|补遗', '变更'),
        ('意向|预告|招标计划', '计划'),
    ]:
        if re.search(pattern, title):
            return label
    return '采购'

def analyze(record, rules: list[dict] | None = None):
    text = record['body']
    hits = []
    scoped = bool(LOT.search(text))
    lot = ''
    qualification = False
    for pos, line in enumerate(text.splitlines(), 1):
        if re.match(r'^\s*(?:[一二三四五六七八九十、.．\d\s]+)?(?:投标人资格|申请人.{0,3}资格|资格要求|业绩要求|联系方式)', line):
            qualification = True
        if re.match(r'^\s*(?:[一二三四五六七八九十、.．\d\s]+)?(?:招标范围|采购需求|项目概况与招标范围)', line):
            qualification = False
        if qualification:
            continue
        if re.search('业绩要求|须具有.{0,18}业绩', line):
            continue
        for frag in re.split(r'(?=(?:标包|包件|标段)\s*[0-9一二三四五六七八九十]+\s*[:：])', line):
            m = LOT.search(frag)
            if m:
                lot = '包' + m[1]
            if scoped and not lot:
                continue
            for sentence in re.split(r'[；;。]', frag):
                for matched in match_rules(sentence, rules):
                    hits.append(dict(
                        tag=matched['tag'],
                        keywords=matched['keywords'],
                        lot=record.get('lot') or lot,
                        line=pos,
                        quote=sentence.strip()[:500],
                    ))
    if not hits and not scoped:
        for matched in match_rules(record.get('title', ''), rules):
            hits.append(dict(
                tag=matched['tag'],
                keywords=matched['keywords'],
                lot=record.get('lot', ''),
                line=0,
                quote=record.get('title', ''),
            ))
    return hits

DETAIL_SIGNAL_RE = re.compile(
    r'招标人|采购人|招标单位|采购单位|询比人|发包人|比选人|竞价人|业主单位|'
    r'招标范围|采购范围|采购需求|项目概况|项目名称|标的名称|'
    r'项目编号|招标编号|采购编号|招标项目编号|标包|标段|'
    r'投标人|响应文件|报价截止|报名时间|成交|中标|预算金额'
)

def detail(source, url, html, hint=''):
    p = Page(url, html)
    def project_title(value):
        return (len(value) > 6 and re.search(r'项目|公告|采购|公示|招标|询价|磋商|询比|竞价|谈判', value)
                and not re.fullmatch(r'(?:招标|采购|结果|变更)?公告(?:[-_｜|].*)?', value))

    titles = [v for t, v in p.headings if t in ('h1', 'h2', 'meta') and project_title(v)]
    page_title = next((v for t, v in p.headings if t == 'title' and project_title(v)), '')
    title = next(iter(titles), '') or hint or page_title
    text = '\n'.join(p.lines)
    if not title or not DETAIL_SIGNAL_RE.search(text):
        raise ValueError('详情缺少公告标题或采购字段，请检查模板或改用人工接管')
    starts = [i for i, l in enumerate(p.lines) if l == title]
    if starts:
        lines = p.lines[starts[0] + 1:]
    else:
        start = next((i for i, line in enumerate(p.lines)
                      if re.match(r'^(?:发布时间|信息时间|发布日期|公告日期|[（(]?项目编号)\s*[：:]', line)), 0)
        lines = p.lines[start:]
    stops = [i for i, l in enumerate(lines) if re.search(r'^(?:上一篇|下一篇|友情链接|Copyright|公司网站群|主办单位)', l, re.I)]
    if stops:
        lines = lines[:stops[0]]
    body = '\n'.join(lines).strip()
    if len(body) < 40:
        raise ValueError('详情正文过短，需复核')
    ref = re.search(r'(?:CEZB[A-Z0-9]{7,}|CG\d{10,}|CCTEG-[A-Z0-9\-]{6,})', body, re.I)
    if not ref:
        m_ref = re.search(r'(?:项目编号|招标编号|采购编号|交易编号)[：:\s]*([A-Za-z0-9\-_/]{6,40})', body)
        project_no = m_ref[1].strip().upper() if m_ref else ''
    else:
        project_no = ref[0].upper()
    buyer = re.search(r'(?:本项目)?(?:招标人|采购人|招标单位|采购单位|询比人|发包人)(?:名称)?(?:为|[：:])\s*([^，。；;\n|]{3,80})', body)
    pub = re.search(r'(?:发布时间|信息时间|发布日期|公告日期)[：:\s]*(' + DATE + ')', text)
    published = readable_date(pub[1]) if pub else ''
    if not published:
        m_url = URL_DATE.search(url or '')
        if m_url:
            published = readable_date(f'{m_url[1]}-{m_url[2]}-{m_url[3]}')
    attachments = [
        {'name': name[:200], 'url': u}
        for u, name in p.links
        if urlsplit(u).scheme in ('https', 'http')
        and (re.search(r'\.(?:pdf|docx?|xlsx?|zip|rar)(?:$|\?)', u, re.I) or re.search(r'附件|技术规范书|需求清单|招标文件', name))
    ]
    specific = re.findall(r'(?:标包|包件|标段|包)\s*([0-9一二三四五六七八九十]+)|第\s*([0-9一二三四五六七八九十]+)\s*(?:标包|标段|包)', title)
    lot_ids = {a or b for a, b in specific}
    lot = '包' + next(iter(lot_ids)) if len(lot_ids) == 1 and not re.search(r'(?:包|标段)\s*\d+\s*[,，、至~-]\s*\d+', title) else ''
    return dict(
        source=source,
        url=url,
        title=title.strip()[:300],
        body=body,
        project_no=project_no,
        buyer=buyer[1].strip() if buyer else '',
        published=published,
        stage=stage(title),
        lot=lot,
        attachments=attachments,
    )

# Shared-time clauses explicitly name both events before a single datetime.
# Do not infer a bid deadline from an opening time on its own.
_BID_CUTOFF = r'投标(?:文件(?:的?(?:递交|提交))?的?)?截止(?:时间)?'
_RESPONSE_CUTOFF = r'响应文件(?:递交|提交)?(?:的)?截止(?:时间)?'
_DATE_JOIN = r'[）)]*\s*(?:(?:[：:为]|延至|延期至|调整为|变更为|修改为|现为|[（(]北京时间[）)])\s*)*'
_BID_ALIAS = r'(?:\s*[（(]\s*投标截止(?:时间)?(?:\s*[，,]?\s*下同)?\s*[）)])?'
_SHARED_BID_OPEN = r'(?:' + _BID_CUTOFF + '|' + _RESPONSE_CUTOFF + ')' + _BID_ALIAS + r'\s*(?:以及|及|和|与|、)\s*开标时间'
_DEADLINE_PATTERNS = {
    '投标截止': re.compile(r'(?:' + _SHARED_BID_OPEN + '|' + _BID_CUTOFF + _BID_ALIAS + '|' + _RESPONSE_CUTOFF + ')' + _DATE_JOIN + '(' + DATE + ')'),
    '购标截止': re.compile(r'(?:购标截止(?:时间)?|招标文件(?:购买|获取|发售)截止(?:时间)?)' + _DATE_JOIN + '(' + DATE + ')'),
    '报名截止': re.compile(r'报名截止(?:时间)?' + _DATE_JOIN + '(' + DATE + ')'),
    '开标时间': re.compile(r'开标时间' + _DATE_JOIN + '(' + DATE + ')'),
}


def deadlines(text):
    result = defaultdict(list)
    for line in text.splitlines():
        for key, pattern in _DEADLINE_PATTERNS.items():
            for m in pattern.finditer(line):
                d = readable_date(m[1])
                if d and d not in result[key]:
                    result[key].append(d)
    return dict(result)
