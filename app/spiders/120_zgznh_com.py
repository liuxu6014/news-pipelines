"""'zgznh.com'（'智能化网'）独立 XPath 爬虫。

站点：'https://www.zgznh.com/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

已按站点真实结构校准（2026-12 实测）：

* 站点为 DESTOON 模板，资讯频道四个有效栏目：智荐头条 ``list-437``、zgznh展览
  ``list-87``、智能化学会动态 ``list-1025``、阿智茶八 ``list-1243``（``list-13`` /
  ``list-500`` / ``list-1245`` 实测为“分类不存在”页，不纳入）；
* 栏目列表容器为 ``div.catlist > ul > li``，日期在 ``li > i``，标题在
  ``li > a/@title``，详情链接形态为 ``/news/show-<id>.html``；
* 分页由 ``div.pages > cite`` 的 “共 N 条 / M 页” 给出，真实翻页地址为
  ``/news/list-<catid>-<page>.html``（第 1 页即 ``list-<catid>.html``）；
* 详情页标题为 ``h1#title.title``，发布时间为 ``div.info > i.ui-ico-time``，
  正文容器为 ``div#content > div#article.content``，摘要为 ``div.introduce``；
* 详情页信息区没有作者/来源节点，故 ``author`` 输出空字符串，不编造。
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
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
# 详情页 URL：/news/show-<数字>.html
_ARTICLE_RE = re.compile(r"^/news/show-\d+\.html$")
# 栏目页 URL：/news/list-<catid>.html 或 /news/list-<catid>-<page>.html
_LIST_URL_RE = re.compile(r"^/news/list-(\d+)(?:-(\d+))?\.html$")
# 分页总数：“共 207 条 / 11 页”
_PAGE_COUNT_RE = re.compile(r"共\s*\d+\s*条\s*/\s*(\d+)\s*页")
_TRACKING_PREFIXES = ("utm_", "spss", "spm", "from", "isappinstalled", "share")

# ---- 列表页（实测：div.catlist > ul > li > i + a[@title]）----
LIST_ITEM_XPATH = '//div[contains(@class,"catlist")]//li'
LIST_LINK_XPATH = ".//a[@href]/@href"
LIST_TITLE_XPATH = ".//a/@title"
LIST_DATE_XPATH = ".//i/text()"

# ---- 详情页（实测）----
DETAIL_TITLE_XPATH = (
    "//h1[@id='title']//text()",
    "//h1[contains(@class,'title')]//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='article']",
    "//div[@id='content']//div[contains(@class,'content')]",
    "//div[@id='content']",
)
DETAIL_DATE_XPATH = (
    "//div[@class='info']//i[contains(@class,'ui-ico-time')]/text()",
    "//i[contains(@class,'ui-ico-time')]/text()",
    "//div[@class='info']//span[contains(@class,'time')]/text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@property='dc:date']/@content",
    "//time/@datetime",
    "//time//text()",
    "//*[contains(@class,'publish')]//text()",
)
# 站点详情页实测无作者节点；保留站点专属候选，缺失时输出空字符串。
DETAIL_AUTHOR_XPATH = (
    "//div[@class='info']//i[contains(@class,'ui-ico-user')]/text()",
    "//div[@class='info']//*[contains(text(),'作者')]/text()",
)
DETAIL_SUMMARY_XPATH = ("//div[@class='introduce']//text()",)

# 正文内需要剔除的模板节点（分享、相关阅读、推荐、评论、广告）。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'advert')]",
)

# 取正文纯文本时按叶子块级节点分段，避免整页文本压平成一行。
_BLOCK_XPATH = (
    ".//*[self::p or self::div or self::li or self::tr or self::h1 or self::h2 "
    "or self::h3 or self::h4 or self::h5 or self::h6]"
    "[not(descendant::p) and not(descendant::div) and not(descendant::li) "
    "and not(descendant::tr) and not(descendant::h1) and not(descendant::h2) "
    "and not(descendant::h3) and not(descendant::h4) and not(descendant::h5) "
    "and not(descendant::h6)]"
)

# 实测有效资讯栏目（首页 / 栏目页 / archiver 交叉确认）。
SECTIONS = (
    ("智荐头条", "https://www.zgznh.com/news/list-437.html"),
    ("zgznh展览", "https://www.zgznh.com/news/list-87.html"),
    ("智能化学会动态", "https://www.zgznh.com/news/list-1025.html"),
    ("阿智茶八", "https://www.zgznh.com/news/list-1243.html"),
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _text_of(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _block_text(node):
    """按块级节点提取正文纯文本，保留段落换行。"""
    if node is None:
        return ""
    lines = []
    for block in node.xpath(_BLOCK_XPATH):
        text = _text_of(block)
        if text:
            lines.append(text)
    if not lines:
        return _text_of(node)
    return "\n".join(lines)


def _first_text(response, xpaths):
    for xpath in xpaths:
        for value in response.xpath(xpath).getall():
            text = _clean(value)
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
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return ""
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        # 项目契约：只给日期时按 00:00:00 输出，由 pipeline 统一格式为 00:00。
        hour = int(match.group(4) or 0)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
        return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _drop_boilerplate(node):
    """删除正文容器内的模板/推荐/分享节点，返回同一节点。"""
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    return node


_SYNCED_SECTION_URLS = [
    'https://www.zgznh.com/mall/',
    'https://www.zgznh.com/psznh/',
    'https://www.zgznh.com/sell/',
    'https://www.zgznh.com/news/',
    'https://www.zgznh.com/exhibit/',
    'https://www.zgznh.com/link/index-htm-action-reg.html',
    'https://www.zgznh.com/down/',
    'https://www.zgznh.com/extend/agreement.html',
    'https://www.zgznh.com/spread/',
    'https://www.zgznh.com/gift/',
    'https://www.zgznh.com/exhibit/list-361.html',
    'https://www.zgznh.com/exhibit/list-1504.html',
]

class XPathZgznhComSpider(scrapy.Spider):
    name = '120_zgznh_com'
    site_id = 'zgznh.com'
    site_name = '智能化网'
    site_type = 'smart'
    language = 'zh-CN'
    source_title = 'zgznh.com'
    source_name = 'zgznh.com'
    source_category = '智能化'
    source_site = 'https://www.zgznh.com/'
    allowed_domains = ['zgznh.com']
    entry_url = 'https://www.zgznh.com/news/'
    section_urls = [url for _, url in SECTIONS]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['zgznh.com', '*.zgznh.com'],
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

    # 单栏目分页安全上限，超出部分记录到 stats，不使用全局 URL 预算截断。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()
        self._reported_truncation = set()
        self._section_names = {url: name for name, url in SECTIONS}

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            if url in self._seen_lists:
                continue
            self._seen_lists.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self.errback,
                meta={
                    "section": url,
                    "category": self._section_names.get(url, self.source_category),
                    "page": 1,
                },
            )

    def errback(self, failure):
        self._stat_inc("zgznh_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("zgznh_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        section = response.meta.get("section") or response.url
        category = response.meta.get("category") or self.source_category
        found = 0
        for node in response.xpath(LIST_ITEM_XPATH):
            href = (node.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            url = self._normalize_url(urljoin(response.url, href))
            if not url or not self._is_same_site(url):
                self._stat_inc("zgznh_non_site_links")
                continue
            if not self._is_article(url):
                self._stat_inc("zgznh_non_article_links")
                continue
            if url in self._seen_articles:
                self._stat_inc("zgznh_duplicate_articles")
                continue
            self._seen_articles.add(url)

            title = _clean(node.xpath(LIST_TITLE_XPATH).get())
            if not title:
                anchors = node.xpath(".//a")
                if anchors:
                    title = _text_of(anchors[0])
            list_date = _clean(node.xpath(LIST_DATE_XPATH).get())

            found += 1
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self.errback,
                meta={
                    "list_title": title,
                    "list_date": list_date,
                    "category": category,
                    "section": section,
                },
            )

        if found == 0:
            self._stat_inc("zgznh_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        if int(response.meta.get("page") or 1) == 1:
            yield from self._queue_section_pages(response)

    def _queue_section_pages(self, response):
        """从栏目页 ``div.pages > cite`` 读取总页数，显式生成翻页 URL。"""
        match = _PAGE_COUNT_RE.search(response.text)
        if not match:
            self._stat_inc("zgznh_list_pages_without_pagination")
            return
        list_match = _LIST_URL_RE.search(urlparse(response.url).path)
        if not list_match:
            self._stat_inc("zgznh_list_pages_without_catid")
            return

        catid = list_match.group(1)
        page_count = int(match.group(1))
        limit = min(page_count, self.max_pages_per_section)
        if page_count > limit and catid not in self._reported_truncation:
            self._reported_truncation.add(catid)
            self._stat_inc("zgznh_section_pages_truncated", page_count - limit)
            self.logger.warning(
                "section %s truncated: %s of %s pages kept", catid, limit, page_count
            )

        section = response.meta.get("section") or response.url
        category = response.meta.get("category") or self.source_category
        base = urlparse(response.url)
        for page in range(2, limit + 1):
            page_url = urlunparse(
                (base.scheme, base.netloc, f"/news/list-{catid}-{page}.html", "", "", "")
            )
            if page_url in self._seen_lists:
                continue
            self._seen_lists.add(page_url)
            yield scrapy.Request(
                page_url,
                callback=self.parse,
                errback=self.errback,
                meta={"section": section, "category": category, "page": page},
            )

    def parse_detail(self, response):
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            content_node = self._extract_content_node(response)
            content = _block_text(content_node)
            if len(content) < self.min_content_length:
                self._stat_inc("zgznh_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            summary = _first_text(response, DETAIL_SUMMARY_XPATH) or content[:400]
            category = response.meta.get("category") or self.source_category
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": summary[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": category,
                "domain": host,
            }
        except Exception:
            self._stat_inc("zgznh_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“最长文本节点”猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                if len(_block_text(node)) >= self.min_content_length:
                    return node
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in _LABEL_DATE_RE.finditer(response.text[:50000]):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return ""

    def _stat_inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return ""
        if not parsed.hostname:
            return ""
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        return urlunparse(
            (parsed.scheme, parsed.netloc.lower(), path, "", urlencode(query), "")
        )

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "zgznh.com" or host.endswith(".zgznh.com")

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
