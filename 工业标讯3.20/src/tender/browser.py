"""浏览器动态采集引擎：复用 Windows 本机 Edge/Chrome（Playwright），支持防检测、iframe 提取与快速资源拦截。"""
import re
import time

CAPTCHA_RE = re.compile(
    r'请输入验证码|滑块验证|滑动验证|安全验证|人机验证|点击验证|访问过于频繁|Access Denied|行为验证|请先登录|用户登录|扫码登录',
    re.I,
)
STEALTH_SCRIPT = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"

def playwright_status() -> dict:
    """检查当前环境是否已安装 Playwright。"""
    try:
        import playwright  # noqa: F401
        return {'available': True, 'message': '已安装 Playwright，尚未验证浏览器能启动'}
    except ImportError:
        return {'available': False, 'message': '未安装 Playwright（运行同目录「安装浏览器采集引擎_Win_x64.bat」即可启用）'}

class BrowserAccessRequired(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def test_browser() -> dict:
    client = BrowserClient({})
    try:
        page = client._ensure_page(headless=True)
        page.goto('about:blank', timeout=5000)
        return {'available': True, 'message': '浏览器已通过实际启动自检'}
    except Exception as exc:
        return {'available': False, 'message': str(exc)[:240]}
    finally:
        client.close()


class BrowserClient:
    """基于 Playwright 的浏览器采集客户端，优先复用系统已安装的 Edge / Chrome。"""

    def __init__(self, platform: dict, headless: bool = True, wait_ms: int = 1500, interactive_timeout: int = 120, interactive: bool = True):
        self.platform = platform
        self.headless = headless
        self.wait_ms = wait_ms
        self.interactive_timeout = interactive_timeout
        self.interactive = interactive
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

    def _launch_browser(self, pw, headless: bool):
        args = ['--disable-blink-features=AutomationControlled']
        for channel in ('msedge', 'chrome', None):
            try:
                kwargs = {'headless': headless, 'args': args}
                if channel:
                    kwargs['channel'] = channel
                return pw.chromium.launch(**kwargs)
            except Exception:
                continue
        raise RuntimeError('未能启动本机 Edge/Chrome 或 Playwright Chromium，请确认已安装 Edge/Chrome 或执行 playwright install chromium')

    def _ensure_page(self, headless: bool):
        if self._page is not None and self.headless == headless:
            return self._page
        self.close()
        from playwright.sync_api import sync_playwright
        self.headless = headless
        self._pw = sync_playwright().start()
        self._browser = self._launch_browser(self._pw, headless=headless)
        self._context = self._browser.new_context(
            locale='zh-CN',
            viewport={'width': 1366, 'height': 860},
            ignore_https_errors=True,
        )
        self._context.add_init_script(STEALTH_SCRIPT)
        raw_cookie = (self.platform.get('cookie') or '').strip()
        host = (self.platform.get('host') or '').strip()
        if raw_cookie and host:
            cookies = []
            for part in raw_cookie.split(';'):
                if '=' in part:
                    k, v = part.split('=', 1)
                    cookies.append({'name': k.strip(), 'value': v.strip(), 'url': f'https://{host}/', 'secure': True})
            if cookies:
                try:
                    self._context.add_cookies(cookies)
                except Exception:
                    pass
        self._page = self._context.new_page()
        # 无头模式下拦截图片、字体与音视频资源，显著提升动态站加载速度
        if headless:
            try:
                self._page.route(
                    '**/*',
                    lambda route: route.abort() if route.request.resource_type in ('image', 'media', 'font') else route.continue_(),
                )
            except Exception:
                pass
        return self._page

    def _collect_html(self, page) -> str:
        html = page.content()
        # 兼容将公告列表嵌套在 iframe 中的传统招采门户
        extras = []
        try:
            for frame in page.frames:
                if frame == page.main_frame:
                    continue
                f_url = (frame.url or '').lower()
                if not f_url.startswith(('http://', 'https://')):
                    continue
                try:
                    f_html = frame.content()
                    if f_html and len(f_html) > 200:
                        extras.append(f_html)
                except Exception:
                    continue
        except Exception:
            pass
        return html + ('\n'.join(extras) if extras else '')

    def get(self, url: str) -> str:
        page = self._ensure_page(headless=self.headless)
        response = page.goto(url, wait_until='domcontentloaded', timeout=25000)
        if response and response.status == 429:
            raise BrowserAccessRequired('浏览器收到 HTTP 429，已暂停该站',
                                        retry_after=response.headers.get('retry-after') or '3600')
        if response and response.status >= 400:
            raise BrowserAccessRequired(f'浏览器收到 HTTP {response.status}，请检查公开访问权限')
        try:
            page.wait_for_load_state('networkidle', timeout=4000)
        except Exception:
            pass
        page.wait_for_timeout(self.wait_ms)
        html = self._collect_html(page)

        if len(html) < 50000 and CAPTCHA_RE.search(html):
            if not self.interactive:
                raise BrowserAccessRequired('页面要求人工验证或登录')
            if self.headless:
                page = self._ensure_page(headless=False)
                page.goto(url, wait_until='domcontentloaded', timeout=30000)
            deadline = time.time() + self.interactive_timeout
            while time.time() < deadline:
                page.wait_for_timeout(2000)
                try:
                    html = self._collect_html(page)
                except Exception:
                    break
                if not CAPTCHA_RE.search(html) or re.search(r'招标公告|采购公告|项目编号', html):
                    break
            if CAPTCHA_RE.search(html):
                raise BrowserAccessRequired('人工验证或登录尚未完成')
        return html

    def close(self):
        for obj in (self._context, self._browser):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
        self._page = self._context = self._browser = self._pw = None
