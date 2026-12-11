"""'standard-robots.com'（斯坦德机器人）独立 XPath 爬虫。

站点：'https://www.standard-robots.com'
新闻栏目（依据站点真实页面结构确认，2026-12-11 通过站点历史快照核对）：

- 全部资讯   https://www.standard-robots.com/blog
- 新闻       https://www.standard-robots.com/blog/cid-1.html
- 博客       https://www.standard-robots.com/blog/cid-2.html
- 活动       https://www.standard-robots.com/blog/cid-3.html

列表页由站点 CMS（module/blog 0002）渲染，每个列表项是
``//a[contains(@class,'lyuiitem_003')]``，标题在
``.//div[contains(@class,'lyuiitem_003-name')]``，日期在
``.//div[contains(@class,'lyuiitem_003-time')]``；分页为 ``?pg=N``，
“下一页”链接的 class 是 ``lyui_paging_next``。

详情页真实 URL 形如 ``/blog-detail/id-59.html``；正文容器是
``section#my_blog_detail_0001_1_info > div.content.detail``，
标题是同一 section 内的 ``h1.title``，发布时间是 ``div.time``。
站点页面没有作者字段，作者取不到时输出空字符串（不编造）。

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。所有解析均通过 ``response.xpath(...)`` 完成。
"""
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)

# 站点真实详情页形态：/blog-detail/id-59.html
DETAIL_PATH_RE = re.compile(r"^/blog-detail/id-\d+\.html$")
# 新闻栏目形态：/blog 或 /blog/cid-1.html
SECTION_PATH_RE = re.compile(r"^/blog(?:/cid-\d+\.html)?$")

# 真实列表项 XPath（CMS module/blog 0002）
LIST_ITEM_XPATH = "//a[contains(concat(' ', normalize-space(@class), ' '), ' lyuiitem_003 ')]"
LIST_TITLE_XPATH = ".//div[contains(@class,'lyuiitem_003-name')]//text()"
LIST_ITEM_ALT_XPATH = ".//img/@alt"
LIST_FALLBACK_XPATH = "//a[contains(@href,'/blog-detail/')]"

# 分页：?pg=N，下一页 / 页码链接
PAGER_NEXT_XPATH = (
    "//a[contains(concat(' ', normalize-space(@class), ' '), ' lyui_paging_next ')]/@href"
)
PAGER_NUMBER_XPATH = (
    "//a[contains(concat(' ', normalize-space(@class), ' '), ' lyui_paging_btn ')]/@href"
)

# 真实详情页字段 XPath
DETAIL_INFO_SECTION_XPATH = "//section[@id='my_blog_detail_0001_1_info']"
DETAIL_TITLE_XPATH = (
    "//section[@id='my_blog_detail_0001_1_info']//h1[contains(@class,'title')]//text()",
    "//h1[contains(@class,'title')]//text()",
    "//meta[@property='og:title']/@content",
    "//title/text()",
)
DETAIL_DATE_XPATH = (
    "//section[@id='my_blog_detail_0001_1_info']//div[contains(@class,'time')]//text()",
    "//div[contains(@class,'time')]//text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//time/@datetime",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@property='article:author']/@content",
    "//section[@id='my_blog_detail_0001_1_info']//*[contains(@class,'author')]//text()",
)
DETAIL_CONTENT_XPATH = (
    DETAIL_INFO_SECTION_XPATH
    + "//div[contains(concat(' ', normalize-space(@class), ' '), ' detail ')]",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' content ') "
    "and contains(concat(' ', normalize-space(@class), ' '), ' detail ')]",
)

# 正文内需要剔除的模板/推荐/广告区块
_CONTENT_JUNK_XPATH = " | ".join(
    (
        ".//script",
        ".//style",
        ".//noscript",
        ".//iframe",
        ".//form",
        ".//nav",
        ".//aside",
        ".//footer",
        ".//*[contains(@class,'related')]",
        ".//*[contains(@class,'recommend')]",
        ".//*[contains(@class,'share')]",
        ".//*[contains(@class,'prev')]",
        ".//*[contains(@class,'next')]",
    )
)

_TRACKING_KEYS = {
    "spss",
    "spm",
    "gclid",
    "fbclid",
    "from",
    "source",
    "ref",
    "_ga",
    "share_token",
}

# 站点内容栏目（导航/产品/解决方案/支持等不算文章栏目）
SECTION_URLS = [
    "https://www.standard-robots.com/blog",            # 全部资讯
    "https://www.standard-robots.com/blog/cid-1.html",  # 新闻
    "https://www.standard-robots.com/blog/cid-2.html",  # 博客
    "https://www.standard-robots.com/blog/cid-3.html",  # 活动
]


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace("\u00a0", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    match = _DATE_RE.search(text)
    if not match:
        try:
            return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        datetime(year, month, day)
    except ValueError:
        return ""
    if match.group(4) is None:
        return f"{year:04d}-{month:02d}-{day:02d}"
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    try:
        return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _page_number(url):
    for key, value in parse_qsl(urlparse(url).query, keep_blank_values=True):
        if key.lower() == "pg":
            try:
                return int(value)
            except ValueError:
                return 1
    return 1


def _canonical_url(url, base=""):
    """规范化 URL：统一站内主机、去 fragment/跟踪参数、去无扩展名路径末尾斜杠。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(urljoin(base, raw) if base else raw)
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    if host == "standard-robots.com" or host.endswith(".standard-robots.com"):
        host = "www.standard-robots.com"
    else:
        return ""

    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_KEYS
    ]
    return urlunparse(("https", host, path, "", urlencode(query), ""))


_SYNCED_SECTION_URLS = [
    'https://www.standard-robots.com',
    'https://en.standard-robots.com/blog',
    'https://en.standard-robots.com/blog/cid-1.html',
    'https://en.standard-robots.com/blog/cid-2.html',
    'https://standard-robots.com/blog',
    'https://standard-robots.com/blog/cid-1.html',
    'https://standard-robots.com/blog/cid-2.html',
]

class XPathStandardRobotsComSpider(scrapy.Spider):
    name = '127_standard_robots_com'
    site_id = 'standard-robots.com'
    site_name = '斯坦德机器人'
    site_type = 'robot'
    language = 'zh-CN'
    source_title = 'standard-robots.com'
    source_name = 'standard-robots.com'
    source_category = '机器人'
    source_site = 'https://www.standard-robots.com'
    allowed_domains = ['standard-robots.com']
    entry_url = 'https://www.standard-robots.com/blog'
    section_urls = list(SECTION_URLS)
    start_urls = list(SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['standard-robots.com', '*.standard-robots.com'],
        # 瑞数/Incapsula/JS 壳等反爬，用 Playwright 真实浏览器渲染。
        "PLAYWRIGHT_HOSTS": ['standard-robots.com', '*.standard-robots.com'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        # 当前站点 WAF 对部分请求返回 403，但响应体仍是真实详情页；
        # 允许解析 403，正文缺失时由 min_content_length 兜底丢弃。
        "HTTPERROR_ALLOWED_CODES": [403],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每栏目分页安全上限，超出后记录 truncated 统计，不再继续翻页。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_pages = set()

    def _bump(self, key):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key)

    def _drop(self, selector):
        element = getattr(selector, "root", None)
        if element is None:
            return
        parent = element.getparent()
        if parent is not None:
            parent.remove(element)

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 start()。
        for url in self.start_urls:
            canonical = _canonical_url(url)
            if not canonical or canonical in self._seen_pages:
                continue
            self._seen_pages.add(canonical)
            yield scrapy.Request(
                canonical,
                callback=self.parse_listing,
                errback=self._on_error,
                meta={"section": canonical, "page": 1},
            )

    def _on_error(self, failure):
        self._bump("request_errors")
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))

    def parse_listing(self, response):
        try:
            self._bump("list_pages")
            yield from self._article_requests(response)
            yield from self._section_requests(response)

            current = _page_number(response.url)
            next_url = self._next_page_url(response)
            if not next_url:
                return
            next_page = _page_number(next_url)
            if current >= self.max_pages_per_section:
                self._bump("listing_truncated_pages")
                self.logger.warning(
                    "section truncated at page %s (limit %s): %s",
                    current,
                    self.max_pages_per_section,
                    response.url,
                )
                return
            if next_page <= current:
                return
            self._seen_pages.add(next_url)
            section = response.meta.get("section") or _canonical_url(response.url)
            yield scrapy.Request(
                next_url,
                callback=self.parse_listing,
                errback=self._on_error,
                meta={"section": section, "page": next_page},
            )
        except Exception as exc:  # 单页失败不影响其它栏目
            self._bump("list_errors")
            self.logger.warning("parse_listing failed: %s (%s)", response.url, exc)

    def _article_requests(self, response):
        candidates = []
        items = response.xpath(LIST_ITEM_XPATH)
        if items:
            for item in items:
                href = item.xpath("./@href").get()
                title = _clean(" ".join(item.xpath(LIST_TITLE_XPATH).getall()))
                if not title:
                    title = _clean(item.xpath(LIST_ITEM_ALT_XPATH).get())
                candidates.append((href, title))
        else:
            # 列表模板变化时按真实详情 URL 形态兜底。
            for anchor in response.xpath(LIST_FALLBACK_XPATH):
                candidates.append((anchor.xpath("./@href").get(), _node_text(anchor)))

        emitted = set()
        for href, title in candidates:
            url = _canonical_url(href, response.url)
            if not url or url in emitted or not self._is_article(url):
                continue
            if url in self._seen_articles:
                continue
            emitted.add(url)
            self._seen_articles.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self._on_error,
                meta={"list_title": title},
            )

    def _section_requests(self, response):
        """从栏目导航发现新的 /blog/cid-N.html 栏目，覆盖站点全部资讯分类。"""
        for href in response.xpath("//a[contains(@href,'/blog/cid-')]/@href").getall():
            url = _canonical_url(href, response.url)
            if not url or url in self._seen_pages:
                continue
            parsed = urlparse(url)
            # 只收栏目首页；?pg=N 属于分页，交给 _next_page_url 处理。
            if parsed.query or not SECTION_PATH_RE.match(parsed.path):
                continue
            self._seen_pages.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse_listing,
                errback=self._on_error,
                meta={"section": url, "page": 1},
            )

    def _next_page_url(self, response):
        current = _page_number(response.url)
        # 优先跟随“下一页”链接。
        for href in response.xpath(PAGER_NEXT_XPATH).getall():
            url = _canonical_url(href, response.url)
            if url and _page_number(url) > current and url not in self._seen_pages:
                return url
        # 兜底：取大于当前页的最小页码链接。
        best = None
        for href in response.xpath(PAGER_NUMBER_XPATH).getall():
            url = _canonical_url(href, response.url)
            if not url or url in self._seen_pages:
                continue
            number = _page_number(url)
            if number > current and (best is None or number < best[0]):
                best = (number, url)
        return best[1] if best else ""

    def _is_article(self, url):
        parsed = urlparse(url)
        if _BINARY_EXT.search(parsed.path):
            return False
        return bool(DETAIL_PATH_RE.match(parsed.path))

    def _extract_title(self, response):
        for xpath in DETAIL_TITLE_XPATH:
            # h1 内可能有 <br>/<span> 分段，必须拼接该 XPath 的全部文本片段。
            title = _clean(" ".join(response.xpath(xpath).getall()))
            if title:
                # 仅去掉真正的站点后缀，避免误删标题正文中的“斯坦德机器人”。
                title = re.sub(r"\s*[-–—|｜]\s*斯坦德机器人\s*$", "", title).strip()
                if title:
                    return title
        return _clean(response.meta.get("list_title"))

    def _extract_author(self, response):
        for xpath in DETAIL_AUTHOR_XPATH:
            for value in response.xpath(xpath).getall():
                text = _clean(value)
                text = re.sub(r"^(?:作者|撰文|文|编辑)\s*[:：]\s*", "", text)
                text = _clean(text)
                if text and text not in ("作者", "编辑"):
                    return text[:100]
        # 站点真实页面没有作者字段，取不到就留空，不编造。
        return ""

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in re.finditer(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            response.text[:30000],
        ):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        # URL 日期兜底：/n1/2026/1211/cxxx.html 或 /2026/12/11/xxx.html 等
        m = re.search(r"/(20\d{2})/(\d{2})(\d{2})/", response.url)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        m = re.search(r"/(20\d{2})[-/](\d{1,2})[-/](\d{1,2})/", response.url)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        # t20261123 / 20261123 形式（年+月+日 8 位）
        m = re.search(r"(?:t|/)(20\d{2})(\d{2})(\d{2})[_/]", response.url)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        return ""

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    def _clean_content_node(self, node):
        for bad in node.xpath(_CONTENT_JUNK_XPATH):
            self._drop(bad)
        return node

    def parse_detail(self, response):
        try:
            # 元数据须在清理正文节点之前提取。
            title = self._extract_title(response)
            publish_time = self._extract_date(response)
            author = self._extract_author(response)

            content_node = self._extract_content_node(response)
            if content_node is None:
                self._bump("detail_empty")
                self.logger.warning("content container missing: %s", response.url)
                return
            content_node = self._clean_content_node(content_node)
            content = _node_text(content_node)
            if len(content) < self.min_content_length:
                self._bump("dropped_short")
                self.logger.warning("content too short (%s): %s", len(content), response.url)
                return

            content_html = content_node.get() or ""
            images = html_images(content_html, response.url)
            content_md = html_to_markdown(content_html, response.url)
            host = (urlparse(response.url).hostname or "").lower()
            domain = "standard-robots.com" if host.endswith("standard-robots.com") else host

            self._bump("detail_ok")
            yield {
                "title": title[:300],
                "url": response.url,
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
                "domain": domain,
            }
        except Exception as exc:  # 单篇失败不影响后续文章
            self._bump("detail_errors")
            self.logger.warning("parse_detail failed: %s (%s)", response.url, exc)
