"""'udesk.cn'（'智能化'）独立 XPath 爬虫 —— 沃丰科技 /ucm 内容栏目。

站点：'https://www.udesk.cn/'
内容栏目（真实结构，2026-12-11 探测确认）：

- 媒体报道   https://www.udesk.cn/ucm/udesknews/
- 企业资讯   https://www.udesk.cn/ucm/update/
- 常见问题   https://www.udesk.cn/ucm/faq/
- 产品专题   https://www.udesk.cn/ucm/report/
- 客户案例   https://www.udesk.cn/ucm/solution/
- 旧版资讯   https://www.udesk.cn/udesk_news.html（静态入口，仅含少量历史文章链接）

列表页为 WordPress 主题模板：每个列表项是
``//ul[contains(@class,'loop_list')]/li``，标题链接是
``.//h2[contains(@class,'posts_title')]/a``；分页是 ``/page/N/`` 形式的页码链接
（``//*[contains(@class,'pager')]//a``，下一页为文本"下一页" / class ``ajaxbtn_cat``）。

详情页真实 URL 形如 ``/ucm/udesknews/26794/``、``/ucm/update/68763/``、
``/ucm/faq/68746/``、``/ucm/report/...``、``/ucm/solution/...``（末尾斜杠），
请求会 301 到 ``ucms.udesk.cn`` 同模板页面。正文容器是
``div.nomorepost``（内含 ``header.post_title_head`` 标题/日期/作者、
``div.content-super-p`` 正文块）。正文前剔除 header、nav/aside/footer、
``div.post_next``、标签、原创声明、register 广告图与"热点关键词"等区块。

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。所有解析均通过 XPath 完成。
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
_PAGE_RE = re.compile(r"/page/(\d+)/?$")

# 真实详情页：/ucm/<栏目>/<数字id>/（允许无末尾斜杠）
DETAIL_PATH_RE = re.compile(r"^/ucm/(?:udesknews|update|faq|report|solution)/\d+/?$")

# 站点内容栏目（导航/办事服务/视频中心不算文章栏目）
SECTION_URLS = [
    "https://www.udesk.cn/ucm/udesknews/",   # 媒体报道
    "https://www.udesk.cn/ucm/update/",      # 企业资讯
    "https://www.udesk.cn/ucm/faq/",         # 常见问题
    "https://www.udesk.cn/ucm/report/",      # 产品专题
    "https://www.udesk.cn/ucm/solution/",    # 客户案例
    "https://www.udesk.cn/udesk_news.html",  # 旧版企业资讯入口
]

# 真实列表项 XPath（WordPress loop）
LIST_ITEM_XPATH = "//ul[contains(@class,'loop_list')]/li"
LIST_TITLE_LINK_XPATH = ".//h2[contains(@class,'posts_title')]/a[@href]"
PAGER_LINK_XPATH = "//*[contains(@class,'pager')]//a[@href]"

# 真实详情页正文容器（按优先级）
CONTENT_XPATH = (
    "//div[contains(@class,'nomorepost')]",
    "//div[contains(@class,'the_page_content')]",
)

DETAIL_TITLE_XPATH = (
    "//h1[contains(@class,'h1title')]//text()",
    "//meta[@property='og:title']/@content",
    "//title/text()",
)
DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'description')]//span[contains(.,'作者')]/text()",
    "//span[contains(@class,'author')]//text()",
    "//meta[@name='author']/@content",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'description')]//time//text()",
    "//div[contains(@class,'description')]//time/@datetime",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
)

# 正文内需要剔除的模板/推荐/广告区块
_CONTENT_JUNK_XPATH = " | ".join(
    (
        ".//header",
        ".//nav",
        ".//aside",
        ".//footer",
        ".//script",
        ".//style",
        ".//noscript",
        ".//*[contains(@class,'post_next')]",
        ".//*[contains(@class,'postfooter')]",
        ".//*[contains(@class,'related')]",
        ".//*[contains(@class,'recommend')]",
        ".//*[contains(@class,'share')]",
        ".//a[@id='tagss']",
        ".//figure[.//a[contains(@href,'register')]]",
    )
)

_TRACKING_KEYS = {"spss", "spm", "gclid", "fbclid", "from", "source", "ref", "_ga", "share_token"}


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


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
    match = _PAGE_RE.search(urlparse(url).path)
    return int(match.group(1)) if match else 1


def _canonical_url(url, base=""):
    """规范化 URL：统一站内主机、去 fragment/跟踪参数、统一末尾斜杠。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(urljoin(base, raw) if base else raw)
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    if host in ("udesk.cn", "ucms.udesk.cn"):
        host = "www.udesk.cn"
    if not (host == "www.udesk.cn" or host.endswith(".udesk.cn")):
        return ""

    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and not path.endswith("/"):
        last = path.rsplit("/", 1)[-1]
        if not re.search(r"\.[A-Za-z0-9]{1,6}$", last):
            path += "/"

    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_KEYS
    ]
    return urlunparse(("https", host, path, "", urlencode(query), ""))


_SYNCED_SECTION_URLS = [
    'https://www.udesk.cn/feature_weifeng.html',
    'https://www.udesk.cn/industry-solution/fast-consumption.html',
    'https://www.udesk.cn/industry-solution/chain.html',
    'https://www.udesk.cn/industry-solution/home-appliances.html',
    'https://www.udesk.cn/industry-solution/equipment-manufacturing.html',
    'https://www.udesk.cn/industry-solution/industrial-robot.html',
    'https://www.udesk.cn/industry-solution/electronic.html',
    'https://www.udesk.cn/industry-solution/biological-medicine.html',
    'https://www.udesk.cn/industry-solution/medical-apparatus-and-instruments.html',
    'https://www.udesk.cn/industry-solution/car.html',
    'https://www.udesk.cn/industry-solution/bank.html',
    'https://www.udesk.cn/industry-solution/insurance.html',
    'https://www.udesk.cn/industry-solution/airport.html',
    'https://www.udesk.cn/industry-solution/rail-traffic.html',
    'https://www.udesk.cn/industry-solution/material-flow.html',
    'https://www.udesk.cn/active/onlinedemo.html',
    'https://www.udesk.cn/industry-solution/enterprise-intelligent-customer.html',
    'https://www.udesk.cn/ucm/',
    'https://www.udesk.cn/ucm/report',
    'https://www.udesk.cn/feature_mobile.html',
    'https://www.udesk.cn/joinus.html',
    'https://www.udesk.cn/sitemap.xml',
]

class XPathUdeskCnSpider(scrapy.Spider):
    name = '122_udesk_cn'
    site_id = 'udesk.cn'
    site_name = '沃丰科技'
    site_type = 'smart'
    language = 'zh-CN'
    source_title = 'udesk.cn'
    source_name = 'udesk.cn'
    source_category = '智能化'
    source_site = 'https://www.udesk.cn/ucm/'
    allowed_domains = ['udesk.cn']
    entry_url = 'https://www.udesk.cn/ucm/udesknews/'
    section_urls = list(SECTION_URLS)
    start_urls = list(SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['udesk.cn', '*.udesk.cn'],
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

    # 每栏目安全上限（如 FAQ 有 1600+ 页），超出时记录 truncated 统计。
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
            next_url = self._next_page_url(response)
            if next_url:
                next_page = _page_number(next_url)
                section = response.meta.get("section") or _canonical_url(response.url)
                if next_page <= self.max_pages_per_section:
                    self._seen_pages.add(next_url)
                    yield scrapy.Request(
                        next_url,
                        callback=self.parse_listing,
                        errback=self._on_error,
                        meta={"section": section, "page": next_page},
                    )
                else:
                    self._bump("listing_truncated_pages")
                    self.logger.warning(
                        "section %s truncated at page %s (limit %s): %s",
                        section,
                        next_page,
                        self.max_pages_per_section,
                        next_url,
                    )
        except Exception as exc:  # 单页失败不影响其它栏目
            self._bump("list_errors")
            self.logger.warning("parse_listing failed: %s (%s)", response.url, exc)

    def _article_requests(self, response):
        items = response.xpath(LIST_ITEM_XPATH)
        candidates = []
        if items:
            for item in items:
                link = item.xpath(LIST_TITLE_LINK_XPATH)
                if link:
                    candidates.append((link.xpath("@href").get(), _node_text(link)))
                else:
                    anchor = item.xpath(".//a[@href]")
                    if anchor:
                        candidates.append((anchor.xpath("@href").get(), _node_text(anchor)))
        else:
            # 旧版静态入口（udesk_news.html）无 loop_list，扫描全页链接。
            for anchor in response.xpath("//a[@href]"):
                candidates.append((anchor.xpath("@href").get(), _node_text(anchor)))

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

    def _next_page_url(self, response):
        current = _page_number(response.url)
        pager = response.xpath(PAGER_LINK_XPATH)

        # 优先跟随“下一页”链接，并确认页码严格递增。
        for anchor in pager:
            text = _node_text(anchor)
            classes = anchor.xpath("@class").get() or ""
            if text in ("下一页", "下页") or "ajaxbtn_cat" in classes:
                url = _canonical_url(anchor.xpath("@href").get(), response.url)
                if url and _page_number(url) > current and url not in self._seen_pages:
                    return url
                break

        # 兜底：取大于当前页的最小页码链接。
        best = None
        for anchor in pager:
            url = _canonical_url(anchor.xpath("@href").get(), response.url)
            if not url or url in self._seen_pages:
                continue
            number = _page_number(url)
            if number > current and (best is None or number < best[0]):
                best = (number, url)
        return best[1] if best else ""

    def _is_article(self, url):
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not (host == "www.udesk.cn" or host.endswith(".udesk.cn")):
            return False
        if _BINARY_EXT.search(parsed.path):
            return False
        return bool(DETAIL_PATH_RE.match(parsed.path))

    def _extract_title(self, response):
        for xpath in DETAIL_TITLE_XPATH:
            for value in response.xpath(xpath).getall():
                title = _clean(value)
                if title:
                    title = re.sub(r"\s*[-_|]\s*沃丰科技.*$", "", title).strip()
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
        for xpath in CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    def _clean_content_node(self, node):
        for bad in node.xpath(_CONTENT_JUNK_XPATH):
            self._drop(bad)
        for anchor in node.xpath(".//a[contains(@href,'register')]"):
            self._drop(anchor)

        # 原创声明 / 热点关键词 / 试用 CTA 等模板尾部区块
        for note in node.xpath(".//*[contains(@class,'content-super-p')]"):
            if "文章为沃丰科技原创" in _node_text(note):
                self._drop(note)
        for paragraph in node.xpath(".//p"):
            text = _node_text(paragraph)
            if not text:
                continue
            is_promo_cta = text.startswith("点击") and any(
                word in text for word in ("试用", "咨询", "了解")
            )
            if text.startswith("热点关键词") or is_promo_cta:
                self._drop(paragraph)
        return node

    def parse_detail(self, response):
        try:
            # 元数据须在清理正文节点之前提取：清理会从响应 DOM 中移除 header。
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
            domain = "udesk.cn" if host.endswith("udesk.cn") else host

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
