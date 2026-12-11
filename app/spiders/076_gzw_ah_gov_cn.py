"""'安徽省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'http://gzw.ah.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

已按站点真实结构校准（2026-12 实测）：

* 栏目页列表容器为 ``ul.doc_list``，列表项为 ``li``，标题在 ``a/@title``，
  日期在 ``span.right.date``；
* 分页由页面内 ``Ls.pagination`` 脚本给出 ``pageCount``，真实翻页地址为
  ``/content/column/<columnId>?pageIndex=N``（1 基，第 1 页即栏目 index.html）；
* 详情页正文容器为 ``div#article_content``，标题/发布时间/作者/信息来源分别来自
  ``meta[name=ArticleTitle]``、``meta[name=PubDate]``、``meta[name=Author]``、
  ``meta[name=ContentSource]``；
* 站点生成的链接是 https 绝对地址，但本机只能连通 http，因此同站请求统一降级为
  http，避免整站 0 条。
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
_ARTICLE_RE = re.compile(r"/\d{7,}\.html?$")
_PAGE_COUNT_RE = re.compile(r"pageCount\s*:\s*(\d+)")
_COLUMN_ID_RE = re.compile(r'id="page_(\d+)"')
_COLUMN_URL_RE = re.compile(r"/content/column/(\d+)")
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share")

# ---- 列表页（实测：ul.doc_list > li > a[title] + span.right.date）----
LIST_ITEM_XPATH = '//ul[contains(@class,"doc_list")]/li'
LIST_LINK_XPATH = ".//a[@href]/@href"
LIST_TITLE_XPATH = ".//a/@title"
LIST_DATE_XPATH = './/span[contains(@class,"date")]/text()'

# ---- 详情页（实测：div#article_content / meta ArticleTitle、PubDate、Author）----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='article_content']",
    "//div[contains(@class,'article_content')]",
    "//div[contains(@class,'wzcon')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@name='dc.date']/@content",
    "//span[contains(@class,'fbsj')]/text()",
    "//div[contains(@class,'wzfbxx')]//text()",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
    "//span[contains(@class,'aut')]/text()",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//span[contains(@class,'res')]/text()",
)
DETAIL_CATEGORY_XPATH = ("//meta[@name='ColumnName']/@content",)

# 正文内需要剔除的模板节点（分享、打印、相关阅读、推荐、评论）。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'wzbot')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'comment')]",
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


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _text_of(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean("".join(parts))


def _block_text(node):
    """按块级节点提取正文纯文本，保留段落换行。

    部分稿件是“图片 + 直接文本节点”结构，叶子块匹配不到正文；
    当块文本明显短于整节点文本时回退到整节点，避免只取到图片文件名。
    """
    if node is None:
        return ""
    lines = []
    for block in node.xpath(_BLOCK_XPATH):
        text = _text_of(block)
        if text:
            lines.append(text)
    block_text = "\n".join(lines)
    whole_text = _text_of(node)
    if not block_text:
        return whole_text
    if whole_text and len(block_text) < len(whole_text) * 0.8:
        return whole_text
    return block_text


def _first_text(response, xpaths):
    for xpath in xpaths:
        for value in response.xpath(xpath).getall():
            text = _clean(value)
            if text:
                return text
    return ""


def _strip_label(value, labels):
    text = _clean(value)
    for label in labels:
        for sep in ("：", ":"):
            prefix = label + sep
            if text.startswith(prefix):
                return _clean(text[len(prefix):])
    return text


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
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    try:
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
    'http://gzw.ah.gov.cn/ahgz/index.html',
    'http://gzw.ah.gov.cn/hdjl/index.html',
    'http://gzw.ah.gov.cn/hdjl/zrxx/index.html',
    'https://gzw.ah.gov.cn/ztzl/zt/index.html',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796711&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43795501&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6717051&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796681&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796631&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796551&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6717061&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6717581&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796641&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796671&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796581&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796591&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796601&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796611&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=43796691&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6716331&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6716341&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6716351&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6716361&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6716371&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6716381&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6717701&action=list',
    'https://gzw.ah.gov.cn/public/column/7031?type=4&catId=6717711&action=list',
    'https://gzw.ah.gov.cn/hdjl/zjdc/index.html',
    'https://gzw.ah.gov.cn/hdjl/zxft/index.html',
    'https://gzw.ah.gov.cn/hdjl/dwzsk/index.html',
    'https://gzw.ah.gov.cn/public/column/7031?type=3&action=list',
]

class XPathGzwAhGovCnSpider(scrapy.Spider):
    name = '076_gzw_ah_gov_cn'
    site_id = 'gzw.ah.gov.cn'
    site_name = '安徽省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '安徽省国有资产监督管理委员会'
    source_name = '安徽省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'http://gzw.ah.gov.cn/'
    allowed_domains = ['ah.gov.cn']
    entry_url = 'http://gzw.ah.gov.cn/'

    # 实测自首页 /ahgz/index.html 的导航：新闻、要闻、公告、党建、改革、媒体、企业动态。
    section_urls = [
        'http://gzw.ah.gov.cn/ahgz/tzgg/index.html',
        'http://gzw.ah.gov.cn/ahgz/szywen/index.html',
        'http://gzw.ah.gov.cn/ahgz/gzyw/index.html',
        'http://gzw.ah.gov.cn/ahgz/gzjg/index.html',
        'http://gzw.ah.gov.cn/ahgz/gqdj/index.html',
        'http://gzw.ah.gov.cn/ahgz/ggcx/index.html',
        'http://gzw.ah.gov.cn/ahgz/mtzx/index.html',
        'http://gzw.ah.gov.cn/ssqy/qyfc/index.html',
        'http://gzw.ah.gov.cn/ssqy/qyrm/index.html',
        'http://gzw.ah.gov.cn/ssqy/yxjc/index.html',
        'http://gzw.ah.gov.cn/ssqy/qyzp/index.html',
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['ah.gov.cn', '*.ah.gov.cn'],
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

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            yield scrapy.Request(url, callback=self.parse, errback=self.errback)

    def errback(self, failure):
        self._stat_inc("gzw_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("gzw_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        matched = 0
        for node in response.xpath(LIST_ITEM_XPATH):
            href = (node.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            matched += 1
            url = self._normalize_url(urljoin(response.url, href))
            if not url or not self._is_same_site(url):
                self._stat_inc("gzw_non_site_links")
                continue
            if not self._is_article(url):
                self._stat_inc("gzw_non_article_links")
                continue
            if url in self._seen_articles:
                # 同一稿件常被多个栏目转载，去重命中不等于列表页解析失败。
                self._stat_inc("gzw_duplicate_articles")
                continue
            self._seen_articles.add(url)

            title = _clean(node.xpath(LIST_TITLE_XPATH).get())
            if not title:
                anchors = node.xpath(".//a")
                if anchors:
                    title = _text_of(anchors[0])
            list_date = _clean(node.xpath(LIST_DATE_XPATH).get())

            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self.errback,
                meta={"list_title": title, "list_date": list_date},
            )

        if matched == 0:
            self._stat_inc("gzw_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        yield from self._queue_section_pages(response)

    def _queue_section_pages(self, response):
        """从栏目页的 Ls.pagination 脚本读取 pageCount，显式生成翻页 URL。"""
        count_match = _PAGE_COUNT_RE.search(response.text)
        if not count_match:
            self._stat_inc("gzw_list_pages_without_pagination")
            return
        column_match = _COLUMN_ID_RE.search(response.text) or _COLUMN_URL_RE.search(response.url)
        if not column_match:
            self._stat_inc("gzw_list_pages_without_column_id")
            return

        page_count = int(count_match.group(1))
        column_id = column_match.group(1)
        limit = min(page_count, self.max_pages_per_section)
        if page_count > limit and column_id not in self._reported_truncation:
            self._reported_truncation.add(column_id)
            self._stat_inc("gzw_section_pages_truncated", page_count - limit)
            self.logger.warning(
                "section %s truncated: %s of %s pages kept", column_id, limit, page_count
            )

        for index in range(2, limit + 1):
            page_url = f"http://gzw.ah.gov.cn/content/column/{column_id}?pageIndex={index}"
            if page_url in self._seen_lists:
                continue
            self._seen_lists.add(page_url)
            yield scrapy.Request(page_url, callback=self.parse, errback=self.errback)

    def parse_detail(self, response):
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            content_node = self._extract_content_node(response)
            content = _block_text(content_node)
            content_html = content_node.get() if content_node is not None else ""
            images = html_images(content_html, response.url)
            # 纯图片稿件正文可以很短甚至为空，此时只要有图片就保留；
            # 既无有效正文又无图片才认为解析失败。
            if content_node is None or (
                len(content) < self.min_content_length and not images
            ):
                self._stat_inc("gzw_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            content_md = html_to_markdown(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = _strip_label(_first_text(response, DETAIL_AUTHOR_XPATH), ("作者",))
            source = _strip_label(
                _first_text(response, DETAIL_SOURCE_XPATH), ("信息来源", "来源")
            ) or self.source_name
            category = _first_text(response, DETAIL_CATEGORY_XPATH) or self.source_category
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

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
                "source": source,
                "source_site": self.source_site,
                "source_category": category,
                "domain": host,
            }
        except Exception:
            self._stat_inc("gzw_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“最长文本节点”猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                if len(_block_text(node)) >= self.min_content_length:
                    return node
                # 图片新闻正文可能只有图注，不能因文本短就丢掉整篇。
                if node.xpath(".//img"):
                    return node
        return None

    def _extract_date(self, response):
        """只用站点真实的 meta/信息栏选择器，缺失时留空，不做全页猜日期。"""
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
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
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        # 站点页面里的链接是 https，本环境只能连通 http；同站统一降级。
        scheme = "http" if host == "gzw.ah.gov.cn" or host.endswith(".gzw.ah.gov.cn") else parsed.scheme
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        return urlunparse((scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "gzw.ah.gov.cn" or host.endswith(".gzw.ah.gov.cn")

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
