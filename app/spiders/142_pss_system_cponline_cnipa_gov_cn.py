"""'pss-system.cponline.cnipa.gov.cn'（专利检索及分析系统·通知公告）独立爬虫。

站点：'https://pss-system.cponline.cnipa.gov.cn/'
本脚本自包含全部抓取/解析逻辑，不继承任何项目级通用爬虫基类；HTML 片段解析只用
``response.xpath`` / ``Selector.xpath``（无 CSS 选择器）。

真实页面结构（已用 run_state/probe/142_pss_system_cponline_cnipa_gov_cn/ 快照验证）：

* 站点是 Vue SPA，前面挂瑞数（RiverSecurity）动态防护：普通 HTTP 请求（含 curl_cffi
  浏览器指纹）一律 412，只有真实浏览器执行挑战 JS 后才拿得到内容。
* 栏目页 ``/inform`` 的列表与详情不是服务端渲染，也没有可 XPath 的 ``<a href>``：
  表格行只绑定 ``row-click``，真实数据由页面内 JS 调用
  ``POST /api/pubsearch-app-portal/portal/notice/getNotices`` 得到；
  详情 ``/informDetail?xqId=<id>&source=inform`` 由
  ``POST /api/pubsearch-app-portal/portal/notice/getNotice`` 渲染。
* 列表请求体 ``{"interfaceId":2034152,"param":"zh_CN","pagination":{"page":N,"limit":50}}``，
  响应 ``t.totalCounts`` 为总数、``t.notices`` 为列表（已含 ``content`` HTML）。
  详情请求体 ``{"id":"<id>","language":"zh_CN"}``，响应 ``t`` 含
  ``title/publishDate/createDate/creatorId/clickNum/content``。
* 详情页正文容器是 ``div.con > div.content``；标题 ``p.title``、发布时间
  ``div.context > p`` 的“发布时间：”行。实现直接取接口同源字段
  ``title`` / ``publishDate`` / ``createDate``，正文里的图片用 ``img/@src``。
* 站点只有「通知公告」一个内容型栏目；其余（在线提问/数据收录范围/培训视频/帮助中心/
  网站导航/版权声明/联系我们/友情链接）是工具或静态说明页，不是新闻栏目。

因此抓取流程是：在 start() 里用 Playwright 真实浏览器过一次挑战（瑞数 Cookie 与
每次请求的动态签名只能由页面 JS 生成），再在页面上下文内用 ``fetch`` 调上面两个
真实接口，逐条产出 item；正文 HTML 用 XPath 清洗后交给 html_markdown 转 Markdown。
"""
import asyncio
import concurrent.futures
import contextlib
import json
import re
import sys
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import scrapy
from lxml import etree
from scrapy import signals
from scrapy.selector import Selector

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_BASE = "https://pss-system.cponline.cnipa.gov.cn"
_SECTION_URL = _BASE + "/inform"
_NOTICES_API = "/api/pubsearch-app-portal/portal/notice/getNotices"
_NOTICE_API = "/api/pubsearch-app-portal/portal/notice/getNotice"
_NOTICE_INTERFACE_ID = 2034152

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)

# 详情页真实正文容器（详情页快照 div.con > div.content；接口返回的是同类片段）。
CONTENT_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' content ')]",
    "//div[contains(@class,'con')]//div[contains(@class,'content')]",
)
# 正文内噪声：脚本、分享、推荐、相关阅读、评论、侧栏、面包屑等一律剔除。
NOISE_XPATH = (
    ".//script | .//style | .//noscript | .//iframe | .//nav | .//aside | "
    ".//footer | .//header | .//form | "
    ".//*[contains(@class,'share') or contains(@class,'recommend') or "
    "contains(@class,'related') or contains(@class,'comment') or "
    "contains(@class,'sidebar') or contains(@class,'breadcrumb') or "
    "contains(@class,'copyright')]"
)

# 页面内 fetch：瑞数脚本会给 XHR/fetch 自动追加动态签名参数并带上 Cookie。
_FETCH_JS = """
async ({url, body}) => {
  const response = await fetch(url, {
    method: 'POST',
    headers: {'Content-Type': 'application/json;charset=UTF-8'},
    body: JSON.stringify(body),
  });
  const text = await response.text();
  return {status: response.status, text: text};
}
"""


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    match = _DATE_RE.search(text)
    if not match:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return ""
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        if match.group(4) is None:
            return datetime(year, month, day).strftime("%Y-%m-%d")
        return datetime(
            year,
            month,
            day,
            int(match.group(4)),
            int(match.group(5) or 0),
            int(match.group(6) or 0),
        ).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _canonical_url(url):
    """规范化 URL：固定 https、去 fragment、去跟踪参数、排序 query、去重复斜杠。"""
    raw = _clean(url)
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
        and key.lower() not in {"spss", "from", "ref", "share", "timestamp"}
    ]
    query.sort()
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    return urlunparse(("https", parsed.netloc.lower(), path, "", urlencode(query), ""))


def _clean_content_html(html_fragment):
    """用 XPath 取正文容器、剔除噪声，返回可交给 html_markdown 的 HTML 片段。"""
    raw = str(html_fragment or "").strip()
    if not raw:
        return ""
    try:
        selector = Selector(text=raw, type="html")
    except Exception:
        return raw
    nodes = []
    for xpath in CONTENT_XPATH:
        nodes = selector.xpath(xpath)
        if nodes:
            break
    if nodes:
        root = nodes[0].root
    else:
        # 列表/详情接口的 content 字段本身就是纯正文片段（无站点容器类名），
        # 此时整段片段即正文，取 body 内容作根节点，仍先剔噪再输出。
        bodies = selector.xpath("//body")
        root = bodies[0].root if bodies else selector.root
    if root is None:
        return ""
    try:
        for bad in root.xpath(NOISE_XPATH):
            parent = bad.getparent()
            if parent is not None:
                parent.remove(bad)
    except Exception:
        pass
    try:
        cleaned = "".join(
            etree.tostring(child, encoding="unicode", method="html") for child in root
        )
    except Exception:
        return raw
    return cleaned.replace("\xa0", " ")


_SYNCED_SECTION_URLS = [
    'https://pss-system.cponline.cnipa.gov.cn/',
]

class XPathPssSystemCponlineCnipaGovCnSpider(scrapy.Spider):
    name = "142_pss_system_cponline_cnipa_gov_cn"
    site_id = "pss-system.cponline.cnipa.gov.cn"
    site_name = "专利检索及分析系统"
    site_type = "ip"
    language = "zh-CN"
    source_title = "专利检索及分析系统·通知公告"
    source_name = "专利检索及分析系统"
    source_category = "通知公告"
    source_site = _BASE + "/"
    allowed_domains = ["pss-system.cponline.cnipa.gov.cn"]
    entry_url = _BASE + "/"
    section_urls = [_SECTION_URL]
    start_urls = [_SECTION_URL]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["pss-system.cponline.cnipa.gov.cn"],
        # 瑞数动态防护：必须真实浏览器执行挑战 JS。
        "PLAYWRIGHT_HOSTS": ["pss-system.cponline.cnipa.gov.cn"],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    page_size = 50
    max_pages = 200  # 每栏目分页安全上限；到达上限且未抓全会记 pss/pagination_truncated
    warm_attempts = 5
    browser_timeout_ms = 45000
    min_content_len = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="pss142")
        self._seen_sections = set()
        self._seen_articles = set()

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def _on_spider_closed(self, spider, reason):
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    # ---- 入口：真实浏览器过挑战 + 页面内调接口，逐条产出 ----
    async def start(self):
        section_url = _canonical_url(_SECTION_URL)
        if not section_url or section_url in self._seen_sections:
            self._inc("pss/section_duplicate")
            return
        self._seen_sections.add(section_url)
        loop = asyncio.get_running_loop()
        try:
            records = await loop.run_in_executor(self._executor, self._harvest_sync)
        except Exception as exc:
            self.logger.error("通知公告抓取失败：%r", exc)
            self._inc("pss/harvest_failed")
            return
        if not records:
            self.logger.warning("通知公告未取到任何记录（反爬或接口异常）")
            return
        for record in records:
            try:
                item = self._build_item(record)
            except Exception as exc:
                self.logger.warning("单篇解析失败 id=%s：%r", record.get("id"), exc)
                self._inc("pss/item_error")
                continue
            if item is not None:
                yield item

    # ---- Playwright 采集（同步，跑在单线程执行器）----
    def _harvest_sync(self):
        if sys.platform == "win32":
            # 与 app.runtime.playwright_http 相同：worker 线程里切回 Proactor 事件循环。
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = self._launch_browser(playwright)
            context = browser.new_context(
                user_agent=self.custom_settings["USER_AGENT"],
                viewport={"width": 1366, "height": 900},
                locale="zh-CN",
            )
            # 站点根组件要求 localStorage.disclaimer 才不跳转 /Disclaimer；首次导航前注入。
            context.add_init_script("try { localStorage.setItem('disclaimer', '1'); } catch (e) {}")
            page = context.new_page()
            page.set_default_timeout(self.browser_timeout_ms)
            try:
                if not self._warm_page(page):
                    self._inc("pss/challenge_failed")
                    self.logger.error("未能通过瑞数挑战，放弃本次采集")
                    return []
                notices = self._fetch_notice_list(page)
                self._inc("pss/notices_seen", len(notices))
                records = []
                for notice in notices:
                    records.append(self._fetch_notice_detail(page, notice))
                self._inc("pss/notices", len(records))
                self.logger.info("通知公告采集完成：列表 %s 篇", len(records))
                return records
            finally:
                try:
                    context.close()
                finally:
                    browser.close()

    def _launch_browser(self, playwright):
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        }
        for channel in ("chrome", "msedge", None):
            try:
                if channel:
                    return playwright.chromium.launch(channel=channel, **launch_kwargs)
                return playwright.chromium.launch(**launch_kwargs)
            except Exception as exc:
                self.logger.warning("Playwright channel=%s 启动失败：%r", channel, exc)
        raise RuntimeError("没有可用的 Chromium/Chrome/Edge 内核")

    def _warm_page(self, page):
        """首次导航会返回 412 挑战页并种 Cookie，挑战 JS 落地后同页即可拿到真实 DOM。"""
        for attempt in range(1, self.warm_attempts + 1):
            status = None
            try:
                response = page.goto(
                    _SECTION_URL, wait_until="domcontentloaded", timeout=self.browser_timeout_ms
                )
                status = response.status if response else None
            except Exception as exc:
                self.logger.info("通知公告挑战导航第 %s 次异常：%r", attempt, exc)
            with contextlib.suppress(Exception):
                page.wait_for_load_state("networkidle", timeout=8000)
            page.wait_for_timeout(2500)
            try:
                body = page.inner_text("body")
            except Exception:
                body = ""
            if "通知公告" in body and ("专利检索" in body or "标题" in body):
                self.logger.info("瑞数挑战已通过（attempt=%s, status=%s）", attempt, status)
                return True
            self.logger.info("挑战未通过 attempt=%s status=%s body_len=%s", attempt, status, len(body))
            page.wait_for_timeout(1500)
        return False

    def _rewarm_page(self, page):
        try:
            page.goto(_SECTION_URL, wait_until="domcontentloaded", timeout=self.browser_timeout_ms)
            page.wait_for_timeout(2000)
        except Exception:
            pass

    def _api_post(self, page, path, payload, attempts=3):
        """在页面上下文内 POST 真实接口；412/403 时重新过挑战后重试。"""
        last_error = ""
        for attempt in range(attempts):
            result = None
            try:
                result = page.evaluate(_FETCH_JS, {"url": path, "body": payload})
            except Exception as exc:
                last_error = repr(exc)
            if result:
                status = result.get("status")
                if status == 200:
                    try:
                        return json.loads(result.get("text") or "{}")
                    except ValueError:
                        last_error = "invalid json"
                else:
                    last_error = f"HTTP {status}"
                    if status not in (202, 403, 412, 429):
                        break
            if attempt + 1 < attempts:
                self.logger.info("接口 %s 第 %s 次失败（%s），重新过挑战", path, attempt + 1, last_error)
                self._rewarm_page(page)
        self.logger.warning("接口请求失败 %s：%s", path, last_error)
        return None

    def _fetch_notice_list(self, page):
        notices = []
        seen_ids = set()
        total = None
        page_no = 1
        truncated = False
        while page_no <= self.max_pages:
            data = self._api_post(
                page,
                _NOTICES_API,
                {
                    "interfaceId": _NOTICE_INTERFACE_ID,
                    "param": "zh_CN",
                    "pagination": {"page": page_no, "limit": self.page_size},
                },
            )
            if not data:
                self._inc("pss/list_failed")
                break
            payload = data.get("t") or {}
            batch = payload.get("notices") or []
            if payload.get("totalCounts") is not None:
                total = int(payload["totalCounts"])
            for notice in batch:
                notice_id = _clean(notice.get("id"))
                if not notice_id or notice_id in seen_ids:
                    continue
                seen_ids.add(notice_id)
                notices.append(notice)
            self._inc("pss/list_pages")
            if len(batch) < self.page_size:
                break
            if total is not None and len(notices) >= total:
                break
            page_no += 1
        else:
            truncated = True
        if total is not None:
            self.logger.info("通知公告总数=%s，已取=%s", total, len(notices))
            stats = getattr(self.crawler, "stats", None)
            if stats is not None:
                stats.set_value("pss/list_total", total)
        if truncated:
            self._inc("pss/pagination_truncated")
            self.logger.warning("分页达到安全上限 %s 页，仍有未抓取页", self.max_pages)
        return notices

    def _fetch_notice_detail(self, page, notice):
        data = self._api_post(
            page,
            _NOTICE_API,
            {"id": _clean(notice.get("id")), "language": _clean(notice.get("language")) or "zh_CN"},
        )
        detail = (data or {}).get("t") if isinstance(data, dict) else None
        if not detail:
            self._inc("pss/detail_failed")
            self.logger.info("详情接口失败，回退列表内容 id=%s", notice.get("id"))
            return notice
        merged = dict(notice)
        merged.update({key: value for key, value in detail.items() if value not in (None, "")})
        return merged

    # ---- item 构造 ----
    def _build_item(self, record):
        title = _clean(record.get("title") or record.get("tip"))
        article_id = _clean(record.get("id"))
        if not title:
            self._inc("pss/dropped/missing_title")
            return None
        if not article_id:
            self._inc("pss/dropped/missing_id")
            return None
        article_url = _canonical_url(
            f"{_BASE}/informDetail?{urlencode({'xqId': article_id, 'source': 'inform'})}"
        )
        if not article_url:
            self._inc("pss/dropped/invalid_url")
            return None
        if article_url in self._seen_articles:
            self._inc("pss/duplicate_article")
            return None
        self._seen_articles.add(article_url)

        content_html = _clean_content_html(record.get("content"))
        content = _clean(html_plain_text(content_html)) if content_html else ""
        if not content:
            self._inc("pss/dropped/content_empty")
            self.logger.warning("正文为空，跳过 id=%s title=%s", article_id, title)
            return None
        if len(content) < self.min_content_len:
            # 本站是通知公告，短通知（实测最短 22 字）本身就是完整正文，保留不丢弃，仅计数留痕。
            self._inc("pss/short_content_kept")
            self.logger.warning(
                "正文偏短（%s 字符，保留）id=%s title=%s", len(content), article_id, title
            )

        content_md = html_to_markdown(content_html, article_url) if content_html else content
        images = html_images(content_html, article_url) if content_html else []
        publish_time = _normalize_date(record.get("publishDate")) or _normalize_date(
            record.get("createDate")
        )
        # 站点没有展示作者字段；creatorId 是接口自带的发布账号，原样输出，缺失留空不编造。
        author = _clean(record.get("creatorId"))
        host = (urlparse(article_url).hostname or "").lower()
        self._inc("pss/articles")
        return {
            "title": title[:300],
            "url": article_url,
            "content": content,
            "content_md": content_md,
            "summary": content[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": publish_time,
            "author": author,
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": host,
        }
