"""'zhihuiya.com'（智慧芽 · 新闻资讯）独立 XPath 爬虫。

站点：'https://www.zhihuiya.com/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实页面结构（已用 run_state/probe/140_zhihuiya_com/ 下快照验证）：

* 新闻列表 ``/news.html`` 的条目在 ``ul.news-list > li``；标题取 ``a/@title``，
  详情链接形如 ``/news/info_<id>.html``，日期在 ``div.date``（MM-DD + 年份）。
* 分页是纯静态页 ``/news/index/p/<N>.html``，首屏分页条最后一页为 ``p/480.html``，
  每页 5 条；因此按页号显式入队，不依赖整页所有链接递归。
* ``/searchnews.html`` 是站点服务端渲染的完整新闻索引（实测 12724 条
  ``/news/info_*.html``），作为历史全量发现的补充入口。
* 详情页正文容器是 ``div.article-content``；标题是 ``h1.article-title2``；
  作者在 ``div.article-come > span.span-article``，日期在同层 ``span.span-date``。
"""
import contextlib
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
_ARTICLE_RE = re.compile(r"^/news/info_\d+\.html$", re.I)
_LIST_PAGE_RE = re.compile(r"/news/index/p/(\d+)\.html$", re.I)
_TRACKING_PARAMS = frozenset({"spss", "from", "ref", "share", "timestamp", "t"})

# 站点真实选择器（2026-12 实测，快照见 run_state/probe/140_zhihuiya_com/）。
LIST_ITEM_XPATH = "//ul[contains(@class,'news-list')]/li"
LIST_LINK_XPATH = ".//a[contains(@href,'/news/info_')]/@href"
LIST_TITLE_XPATH = (
    ".//a[contains(@href,'/news/info_')]/@title",
    ".//span[contains(@class,'overf')]//text()",
)
LIST_PAGER_XPATH = "//a[contains(@href,'/news/index/p/')]/@href"

DETAIL_TITLE_XPATH = (
    "//h1[contains(@class,'article-title')]//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = ("//div[contains(@class,'article-content')]",)
DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'article-come')]/span[contains(@class,'span-article')]/text()",
    "//meta[@name='author']/@content",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'article-come')]/span[contains(@class,'span-date')]/text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
)
# 正文容器内部需要剔除的分享/相关阅读等噪声；nav/aside/footer 等页面级噪声
# 不在 article-content 内，但一并做防御性剔除。
_NOISE_XPATH = (
    ".//script | .//style | .//noscript | .//iframe | .//nav | .//aside | "
    ".//footer | .//header | .//form | "
    ".//*[contains(@class,'share') or contains(@class,'related') or "
    "contains(@class,'recommend') or contains(@class,'comment') or "
    "contains(@class,'sidebar') or contains(@class,'breadcrumb')]"
)
LIST_PAGE_BASE = "https://www.zhihuiya.com/news/index/p/"


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace("\u00a0", " ")).strip()


def _first_text(node, xpaths):
    for xpath in xpaths:
        text = _clean(" ".join(node.xpath(xpath).getall()))
        if text:
            return text
    return ""


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    match = _DATE_RE.search(text)
    if not match:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
    try:
        return datetime(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4) or 0),
            int(match.group(5) or 0),
            int(match.group(6) or 0),
        ).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _canonical_url(url):
    """规范化本站 URL：统一 https/www、去 fragment、去跟踪参数、去掉多余斜杠。"""
    raw = _clean(url)
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if host == "zhihuiya.com":
        host = "www.zhihuiya.com"
    if host != "www.zhihuiya.com":
        return ""
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
    ]
    return urlunparse(("https", host, path, "", urlencode(query), ""))


def _is_article_path(path):
    return bool(_ARTICLE_RE.match(path)) and not _BINARY_EXT.search(path)


def _clean_author(value):
    text = _clean(value)
    return re.sub(r"^(?:作者|撰文|文|记者|本报记者)\s*[：:]\s*", "", text)


def _strip_noise(node):
    """在原地剔除正文容器内的分享、相关阅读、评论等噪声节点。"""
    for bad in list(node.xpath(_NOISE_XPATH)):
        parent = bad.root.getparent()
        if parent is not None:
            parent.remove(bad.root)


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


_SYNCED_SECTION_URLS = [
    'https://www.zhihuiya.com/newknowledge.html',
    'https://www.zhihuiya.com/observer/innoresearchall/8',
    'https://www.zhihuiya.com/observer/innoresearchall/2',
    'https://www.zhihuiya.com/observer/innoresearchall/3',
    'https://www.zhihuiya.com/observer/innoresearchall/4',
]

class XPathZhihuiyaComSpider(scrapy.Spider):
    name = "140_zhihuiya_com"
    site_id = "zhihuiya.com"
    site_name = "智慧芽"
    site_type = "ip"
    language = "zh-CN"
    source_title = "智慧芽新闻资讯"
    source_name = "智慧芽"
    source_category = "新闻资讯"
    source_site = "https://www.zhihuiya.com/"
    allowed_domains = ["zhihuiya.com"]
    entry_url = "https://www.zhihuiya.com/news.html"
    section_urls = ["https://www.zhihuiya.com/news.html"]
    start_urls = ["https://www.zhihuiya.com/news.html"]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))
    # 站点服务端渲染的完整新闻索引，用于补全超出分页范围的历史文章。
    archive_url = "https://www.zhihuiya.com/searchnews.html"

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["zhihuiya.com", "*.zhihuiya.com"],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 45,
        "RETRY_TIMES": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 分页安全上限：实测最后一页为 480，留出余量；超出会记录被截断页数。
    max_pages_per_section = 600
    min_content_chars = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_lists = set()
        self._seen_articles = set()
        self._max_page = 0

    async def start(self):
        for url in self.start_urls:
            request = self._list_request(url, page=1)
            if request is not None:
                yield request
        if self.archive_url:
            yield scrapy.Request(
                self.archive_url,
                callback=self.parse_archive,
                errback=self.errback_list,
                meta={"page": 0},
                dont_filter=True,
            )

    def parse_list(self, response):
        try:
            if response.status != 200:
                self._inc("list_http_errors")
                self.logger.warning("list HTTP %s: %s", response.status, response.url)
                return
            page = int(response.meta.get("page") or 1)
            found = 0
            for href, title in self._iter_list_items(response):
                request = self._article_request(href, title, response.url)
                if request is not None:
                    found += 1
                    yield request
            if found:
                self._inc("list_items", found)

            if page == 1:
                yield from self._schedule_pages(response)
                # 分页条缺失时的兜底：本页有文章就按页号继续下一页，避免只抓首屏。
                if found and not self._max_page and page < self.max_pages_per_section:
                    request = self._list_request(LIST_PAGE_BASE + f"{page + 1}.html", page + 1)
                    if request is not None:
                        yield request
            else:
                # 未解析到末页时的兜底：有本页条目就继续下一页。
                if found and not self._max_page and page < self.max_pages_per_section:
                    request = self._list_request(LIST_PAGE_BASE + f"{page + 1}.html", page + 1)
                    if request is not None:
                        yield request
        except Exception:
            self._inc("list_parse_errors")
            self.logger.exception("failed to parse list: %s", response.url)

    def parse_archive(self, response):
        try:
            if response.status != 200:
                self._inc("archive_http_errors")
                self.logger.warning("archive HTTP %s: %s", response.status, response.url)
                return
            found = 0
            for href, title in self._iter_list_items(response):
                request = self._article_request(href, title, response.url)
                if request is not None:
                    found += 1
                    yield request
            self._inc("archive_items", found)
            self.logger.info("archive index yielded %s new article urls: %s", found, response.url)
        except Exception:
            self._inc("archive_parse_errors")
            self.logger.exception("failed to parse archive index: %s", response.url)

    def parse_detail(self, response):
        try:
            if response.status != 200:
                self._inc("detail_http_errors")
                self.logger.warning("detail HTTP %s: %s", response.status, response.url)
                return
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(response.meta.get("list_title"))
            if not title:
                self._inc("detail_title_missing")
                self.logger.warning("detail title missing: %s", response.url)
                return

            node = None
            for xpath in DETAIL_CONTENT_XPATH:
                nodes = response.xpath(xpath)
                if nodes:
                    node = nodes[0]
                    break
            if node is None:
                self._inc("dropped_missing_content")
                self.logger.warning("detail content container missing: %s", response.url)
                return
            _strip_noise(node)
            content = _node_text(node)
            if len(content) < self.min_content_chars:
                self._inc("dropped_short_content")
                self.logger.warning("content too short (%s chars): %s", len(content), response.url)
                return

            content_html = node.get() or ""
            images = html_images(content_html, response.url)
            self._inc("articles_parsed")
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": html_to_markdown(content_html, response.url),
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_date(response),
                "author": _clean_author(_first_text(response, DETAIL_AUTHOR_XPATH)),
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception:
            self._inc("detail_parse_errors")
            self.logger.exception("failed to parse detail: %s", response.url)

    def errback_list(self, failure):
        request = getattr(failure, "request", None)
        self._inc("list_request_errors")
        self.logger.warning(
            "list request failed: %s (%s)",
            request.url if request is not None else "",
            failure.value,
        )

    def errback_detail(self, failure):
        request = getattr(failure, "request", None)
        self._inc("detail_request_errors")
        self.logger.warning(
            "detail request failed: %s (%s)",
            request.url if request is not None else "",
            failure.value,
        )

    def _list_request(self, url, page):
        canonical = _canonical_url(url)
        if not canonical or canonical in self._seen_lists:
            return None
        self._seen_lists.add(canonical)
        return scrapy.Request(
            canonical,
            callback=self.parse_list,
            errback=self.errback_list,
            meta={"page": page},
            dont_filter=True,
        )

    def _article_request(self, href, title, base_url):
        url = _canonical_url(urljoin(base_url or self.entry_url, href))
        if not url or not _is_article_path(urlparse(url).path):
            return None
        if url in self._seen_articles:
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback_detail,
            meta={"list_title": title},
            dont_filter=True,
        )

    def _schedule_pages(self, response):
        """从首屏分页条解析最后一页，按页号显式入队，避免依赖链接递归深度。"""
        pages = []
        for href in response.xpath(LIST_PAGER_XPATH).getall():
            match = _LIST_PAGE_RE.search(urlparse(href).path)
            if match:
                pages.append(int(match.group(1)))
        self._max_page = max(pages) if pages else 0
        if not self._max_page:
            self._inc("pagination_not_found")
            self.logger.warning("pagination max page not found: %s", response.url)
            return
        last_page = min(self._max_page, self.max_pages_per_section)
        if self._max_page > last_page:
            self._inc("pagination_pages_truncated", self._max_page - last_page)
            self.logger.warning(
                "pagination truncated at %s/%s pages: %s",
                last_page,
                self._max_page,
                response.url,
            )
        for page in range(2, last_page + 1):
            request = self._list_request(LIST_PAGE_BASE + f"{page}.html", page)
            if request is not None:
                yield request

    def _iter_list_items(self, response):
        for node in response.xpath(LIST_ITEM_XPATH):
            href = (node.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            title = _first_text(node, LIST_TITLE_XPATH)
            yield href, title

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

    def _inc(self, key, count=1):
        with contextlib.suppress(Exception):
            self.crawler.stats.inc_value(f"zhihuiya/{key}", count=count)
