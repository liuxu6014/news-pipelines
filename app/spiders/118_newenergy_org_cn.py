"""'中国新能源网'（newenergy.org.cn）独立 XPath 爬虫。

站点：'http://www.newenergy.org.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

已按站点真实结构校准（2026-12 实测）：

* 栏目列表页有两种模板：
  - 一级栏目（产业信息、政策法规等）为 ``ul.list_article > li > span + a[@title]``；
  - 二级栏目（太阳能/风能/生物质能子频道）为 ``table`` 行，
    ``td/a[@title]`` 承载标题，另一 ``td`` 文本形如 ``[2025-12-24]``；
* 分页统一为 ``index_N.html``（0 基，index_1.html 即第 2 页），
  页数来自页面文本 ``共N页`` / 脚本 ``countPage = N``；
* 详情页标题为 ``table.articlebox h2``，元信息在 ``div.infor``，
  正文容器为 ``div.bodybox``（内部多为 ``div.trs_editor_view`` 或 ``div.TRS_Editor``）；
  ``div.infor`` 内的 ``span`` 依次为 文章来源 / 发布日期 / 作者 / 点击次数，
  作者多为空，缺失时输出空字符串，不编造；
* 详情 URL 形态为 ``/tYYYYMMDD_N.html``。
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
_ARTICLE_RE = re.compile(r"/t\d{8}_\d+\.s?html?$", re.I)
_PAGE_COUNT_CN_RE = re.compile(r"共\s*(\d+)\s*页")
_PAGE_COUNT_JS_RE = re.compile(r"countPage\s*=\s*(\d+)")
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_TRACKING_PREFIXES = ("utm_", "spss", "from", "source", "share", "isappinstalled", "_ga")

# ---- 列表页（实测两种模板）----
LIST_LI_XPATH = '//ul[contains(@class,"list_article")]/li'
LIST_TR_XPATH = (
    '//tr[td[a[@href and @title]] and td[contains(normalize-space(.),"[")]]'
)
LIST_LINK_XPATH = ".//a[@href and @title][1]/@href"
LIST_TITLE_XPATH = ".//a[@href and @title][1]/@title"

# ---- 详情页（实测：table.articlebox / div.infor / div.bodybox）----
DETAIL_TITLE_XPATH = (
    '//table[contains(@class,"articlebox")]//h2//text()',
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    '//div[contains(@class,"bodybox")]',
    '//div[contains(@class,"trs_editor_view")]',
    '//div[contains(@class,"TRS_Editor")]',
)
DETAIL_DATE_XPATH = (
    '//div[contains(@class,"infor")]//span'
    '[contains(preceding-sibling::text()[1],"发布日期")]/text()',
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@name='dc.date']/@content",
    "//time/@datetime",
    "//time//text()",
)
DETAIL_AUTHOR_XPATH = (
    '//div[contains(@class,"infor")]//span'
    '[contains(preceding-sibling::text()[1],"作者")]/text()',
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)
DETAIL_SOURCE_XPATH = (
    '//div[contains(@class,"infor")]//span'
    '[contains(preceding-sibling::text()[1],"文章来源")]/text()',
    "//meta[@name='ContentSource']/@content",
    "//meta[@name='source']/@content",
)

# 正文内需要剔除的模板节点（分享、相关阅读、推荐、评论、侧栏）。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'fenxiang')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'tuijian')]",
    ".//*[contains(@class,'xiangguan')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'pinglun')]",
    ".//*[contains(@class,'sidebar')]",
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


def _joined_text(response, xpaths):
    for xpath in xpaths:
        text = _clean(" ".join(response.xpath(xpath).getall()))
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
    'http://www.newenergy.org.cn',
    'http://newenergy.giec.cas.cn/tyn/',
    'http://newenergy.giec.cas.cn/fn/',
    'http://newenergy.giec.cas.cn/swzn/',
    'http://newenergy.giec.cas.cn/hynxsdtrqshw/',
    'http://newenergy.giec.cas.cn/xsdt/',
    'http://newenergy.giec.cas.cn/cpyjs_15721/',
    'http://newenergy.giec.cas.cn/zcfg/',
    'http://newenergy.giec.cas.cn/jnjp/',
    'http://newenergy.giec.cas.cn/cyxx/',
    'http://newenergy.giec.cas.cn/hzxx/',
    'http://newenergy.giec.cas.cn/zhdt/',
    'http://newenergy.giec.cas.cn/zhjs/',
    'http://newenergy.giec.cas.cn/xnyjz/yjdt/',
    'http://newenergy.giec.cas.cn/tyn/jrjj/',
    'http://newenergy.giec.cas.cn/tyn/gfdt/',
    'http://newenergy.giec.cas.cn/tyn/grdt/',
    'http://newenergy.giec.cas.cn/tyn/jcyy/',
    'http://newenergy.giec.cas.cn/tyn/xydt/',
    'http://newenergy.giec.cas.cn/tyn/hzxx_15703/',
    'http://newenergy.giec.cas.cn/tyn/cpyjs/',
    'http://newenergy.giec.cas.cn/fn/jrjj_15706/',
    'http://newenergy.giec.cas.cn/fn/fndt/',
    'http://newenergy.giec.cas.cn/fn/cydt/',
    'http://newenergy.giec.cas.cn/fn/fnzy/',
    'http://newenergy.giec.cas.cn/fn/cpyjs_15710/',
    'http://newenergy.giec.cas.cn/swzn/jrjj_15712/',
    'http://newenergy.giec.cas.cn/swzn/xydt_15713/',
    'http://newenergy.giec.cas.cn/swzn/swrl/',
    'http://newenergy.giec.cas.cn/swzn/swzfd/',
    'http://newenergy.giec.cas.cn/swzn/jcyy_15716/',
    'http://newenergy.giec.cas.cn/swzn/cp/',
    'http://newenergy.giec.cas.cn/swzn/js/',
]

class XPathNewenergyOrgCnSpider(scrapy.Spider):
    name = '118_newenergy_org_cn'
    site_id = 'newenergy.org.cn'
    site_name = '中国新能源网'
    site_type = 'energy'
    language = 'zh-CN'
    source_title = '中国新能源网'
    source_name = '中国新能源网'
    source_category = '新能源'
    source_site = 'http://www.newenergy.org.cn/'
    allowed_domains = ['newenergy.org.cn']
    entry_url = 'http://www.newenergy.org.cn/'

    # 实测自首页导航与各栏目页枚举的新闻/动态/政策/要闻类频道（导航、友情链接不采集）。
    section_urls = [
        # 综合资讯栏目
        'http://www.newenergy.org.cn/xnyjz/yjdt/',
        'http://www.newenergy.org.cn/cyxx/',
        'http://www.newenergy.org.cn/zcfg/',
        'http://www.newenergy.org.cn/zhdt/',
        'http://www.newenergy.org.cn/hzxx/',
        'http://www.newenergy.org.cn/cpyjs_15721/',
        'http://www.newenergy.org.cn/hynxsdtrqshw/',
        'http://www.newenergy.org.cn/zhjs/',
        'http://www.newenergy.org.cn/xsdt/',
        'http://www.newenergy.org.cn/jnjp/',
        # 太阳能子栏目
        'http://www.newenergy.org.cn/tyn/jrjj/',
        'http://www.newenergy.org.cn/tyn/gfdt/',
        'http://www.newenergy.org.cn/tyn/grdt/',
        'http://www.newenergy.org.cn/tyn/jcyy/',
        'http://www.newenergy.org.cn/tyn/xydt/',
        'http://www.newenergy.org.cn/tyn/hzxx_15703/',
        'http://www.newenergy.org.cn/tyn/cpyjs/',
        # 风能子栏目
        'http://www.newenergy.org.cn/fn/jrjj_15706/',
        'http://www.newenergy.org.cn/fn/fndt/',
        'http://www.newenergy.org.cn/fn/cydt/',
        'http://www.newenergy.org.cn/fn/fnzy/',
        'http://www.newenergy.org.cn/fn/cpyjs_15710/',
        # 生物质能子栏目
        'http://www.newenergy.org.cn/swzn/jrjj_15712/',
        'http://www.newenergy.org.cn/swzn/xydt_15713/',
        'http://www.newenergy.org.cn/swzn/swrl/',
        'http://www.newenergy.org.cn/swzn/swzfd/',
        'http://www.newenergy.org.cn/swzn/jcyy_15716/',
        'http://www.newenergy.org.cn/swzn/cp/',
        'http://www.newenergy.org.cn/swzn/js/',
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # 栏目名取自各栏目页真实 <title>（如“光伏动态----中国新能源网”）。
    section_categories = {
        'http://www.newenergy.org.cn/xnyjz/yjdt/': '研究动态',
        'http://www.newenergy.org.cn/cyxx/': '产业信息',
        'http://www.newenergy.org.cn/zcfg/': '政策法规',
        'http://www.newenergy.org.cn/zhdt/': '综合动态',
        'http://www.newenergy.org.cn/hzxx/': '会展信息',
        'http://www.newenergy.org.cn/cpyjs_15721/': '产品与技术',
        'http://www.newenergy.org.cn/hynxsdtrqshw/': '海洋能 小水电 天然气水合物',
        'http://www.newenergy.org.cn/zhjs/': '综合技术',
        'http://www.newenergy.org.cn/xsdt/': '学术动态',
        'http://www.newenergy.org.cn/jnjp/': '节能减排',
        'http://www.newenergy.org.cn/tyn/jrjj/': '今日聚焦',
        'http://www.newenergy.org.cn/tyn/gfdt/': '光伏动态',
        'http://www.newenergy.org.cn/tyn/grdt/': '光热动态',
        'http://www.newenergy.org.cn/tyn/jcyy/': '集成应用',
        'http://www.newenergy.org.cn/tyn/xydt/': '行业动态',
        'http://www.newenergy.org.cn/tyn/hzxx_15703/': '会展信息',
        'http://www.newenergy.org.cn/tyn/cpyjs/': '产品与技术',
        'http://www.newenergy.org.cn/fn/jrjj_15706/': '今日聚焦',
        'http://www.newenergy.org.cn/fn/fndt/': '风能动态',
        'http://www.newenergy.org.cn/fn/cydt/': '产业动态',
        'http://www.newenergy.org.cn/fn/fnzy/': '风能资源',
        'http://www.newenergy.org.cn/fn/cpyjs_15710/': '产品与技术',
        'http://www.newenergy.org.cn/swzn/jrjj_15712/': '今日聚焦',
        'http://www.newenergy.org.cn/swzn/xydt_15713/': '行业动态',
        'http://www.newenergy.org.cn/swzn/swrl/': '生物燃料',
        'http://www.newenergy.org.cn/swzn/swzfd/': '生物质发电',
        'http://www.newenergy.org.cn/swzn/jcyy_15716/': '集成应用',
        'http://www.newenergy.org.cn/swzn/cp/': '产品',
        'http://www.newenergy.org.cn/swzn/js/': '技术',
    }

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['newenergy.org.cn', '*.newenergy.org.cn'],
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

    # 单栏目分页安全上限，超出部分记录到 stats，不使用全局 URL 预算截断分页。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()
        self._reported_truncation = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``（旧版 ``start_requests`` 已不再被调用）。
        for url in self.start_urls:
            self._seen_lists.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self.errback,
                meta={"category": self.section_categories.get(url, self.source_category)},
            )

    def errback(self, failure):
        self._stat_inc("ne_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("ne_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        category = response.meta.get("category") or self.source_category
        found = 0
        for node in self._list_nodes(response):
            href = (node.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            url = self._normalize_url(urljoin(response.url, href))
            if not url or not self._is_same_site(url):
                self._stat_inc("ne_non_site_links")
                continue
            if not self._is_article(url):
                self._stat_inc("ne_non_article_links")
                continue
            if url in self._seen_articles:
                continue
            self._seen_articles.add(url)

            title = _clean(node.xpath(LIST_TITLE_XPATH).get())
            if not title:
                anchors = node.xpath(".//a[1]")
                if anchors:
                    title = _text_of(anchors[0])
            list_date = _normalize_date(_text_of(node))

            found += 1
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self.errback,
                meta={
                    "list_title": title,
                    "list_date": list_date,
                    "category": category,
                },
            )

        if found == 0:
            self._stat_inc("ne_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        yield from self._queue_section_pages(response, category)

    def _list_nodes(self, response):
        nodes = response.xpath(LIST_LI_XPATH)
        if nodes:
            return nodes
        return response.xpath(LIST_TR_XPATH)

    def _queue_section_pages(self, response, category):
        """按页面真实的“共N页”/countPage 显式生成 index_N.html 翻页请求。"""
        if response.meta.get("is_paginated"):
            return
        page_count = self._page_count(response.text)
        if page_count <= 1:
            return

        base_url = response.url
        if not base_url.endswith("/"):
            base_url = base_url.rsplit("/", 1)[0] + "/"
        limit = min(page_count, self.max_pages_per_section)
        if page_count > limit and base_url not in self._reported_truncation:
            self._reported_truncation.add(base_url)
            self._stat_inc("ne_section_pages_truncated", page_count - limit)
            self.logger.warning(
                "section %s truncated: %s of %s pages kept",
                base_url,
                limit,
                page_count,
            )

        for index in range(1, limit):
            page_url = self._normalize_url(urljoin(base_url, f"index_{index}.html"))
            if not page_url or page_url in self._seen_lists:
                continue
            self._seen_lists.add(page_url)
            yield scrapy.Request(
                page_url,
                callback=self.parse,
                errback=self.errback,
                meta={"category": category, "is_paginated": True},
            )

    def _page_count(self, text):
        match = _PAGE_COUNT_CN_RE.search(text) or _PAGE_COUNT_JS_RE.search(text)
        if not match:
            return 0
        try:
            return int(match.group(1))
        except ValueError:
            return 0

    def parse_detail(self, response):
        try:
            item = self._build_item(response)
        except Exception:
            self._stat_inc("ne_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)
            return
        if item is None:
            return
        yield item

    def _build_item(self, response):
        title = _joined_text(response, DETAIL_TITLE_XPATH) or _clean(
            response.meta.get("list_title")
        )
        content_node = self._extract_content_node(response)
        if content_node is None:
            self._stat_inc("ne_detail_without_content")
            self.logger.warning("no content container: %s", response.url)
            return None

        content = _block_text(content_node)
        if len(content) < self.min_content_length:
            self._stat_inc("ne_dropped_short_content")
            self.logger.warning("short content (%s chars): %s", len(content), response.url)
            return None

        content_html = content_node.get() or ""
        content_md = html_to_markdown(content_html, response.url)
        if not content_md:
            self._stat_inc("ne_markdown_fallback")
            content_md = content
        images = html_images(content_html, response.url)

        publish_time = self._extract_date(response) or _normalize_date(
            response.meta.get("list_date")
        )
        author = _first_text(response, DETAIL_AUTHOR_XPATH)
        source = _first_text(response, DETAIL_SOURCE_XPATH) or self.source_name
        category = response.meta.get("category") or self.source_category
        host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

        return {
            "title": title[:300],
            "url": self._normalize_url(response.url) or response.url,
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
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        # 站点 https 证书不受信任，同站统一使用 http，避免整站请求失败。
        scheme = "http" if (host == "newenergy.org.cn" or host.endswith(".newenergy.org.cn")) else parsed.scheme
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
        return host == "newenergy.org.cn" or host.endswith(".newenergy.org.cn")

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
