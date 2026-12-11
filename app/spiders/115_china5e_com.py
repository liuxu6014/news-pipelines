"""'china5e.com'（'中国能源网'）独立 XPath 爬虫。

站点：'https://www.china5e.com/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测）：

* 频道列表页（如 ``/new-energy/general/``）模板：``ul.lista > li.singleline``，
  每项 ``li > span``（日期）+ ``li > a[@href][@title]``；每页 30 条。
* 法规列表页（如 ``/rule/new-energy/``）模板：``table.zebra`` 的 ``tr``，
  第 2 列 ``a`` 为标题，末列 ``td`` 为发布时间；每页 20 条。
* 公司动态 ``/company-news/`` 模板：``div.listUl > ul > li``，
  ``li > span``（日期）+ ``li > a``；每页 12 条。
* 分页统一为静态 ``index_N.html``（N 从 2 起；首页为栏目目录本身），
  末页页码写在 ``div.Pagination`` 的链接里。顶层频道页（如 ``/new-energy/``）
  只是聚合概览、无分页，因此栏目取各二级频道。
* 深度解析归档频道（如 ``/depth-analysis/new-energy/``）使用同一 ``ul.lista``
  列表模板（``li`` 无 ``singleline`` 类），文章命名空间为
  ``/depth-analysis/news-<id>-<page>.html``，作为 ``depth`` 类型纳入。
* 文章 URL 形态：
  ``/news/news-<id>-<page>.html``、``/rule/news-<id>-<page>.html``、
  ``/company-news/news-<id>-<page>.html``、``/depth-analysis/news-<id>-<page>.html``；
  ``-0.html`` 与 ``-1.html`` 内容相同，统一归一为 ``-1.html``；列表若给出
  ``-N.html``（N>1）的后续页，也按同 id 归一为 ``-1.html`` 去重，避免把分页页
  当独立文章。实测 sitemap_news 中全部文章均为 ``-1.html``，
  详情页内未发现后续分页，但仍保留同 id 下一页跟随/合并逻辑以防改版。
* 详情页统一模板：标题 ``div.showtitle > h1``；正文
  ``div#showcontent > div[1]``（其后依次是广告、``div.authorInfo``、
  ``div.nextArictle``，解析前剔除）；时间 ``meta[name=dateUpdate]``，
  法规页回退到 ``dl.subinfo`` 的“发布时间”；作者取 ``div.authorInfo`` 的
  “责任编辑：xxx”（站点无独立作者署名，见下）。
* 实测站点无“作者”字段，仅有“责任编辑”署名；这里把责任编辑作为 author
  输出（真实署名，不编造），未命中时输出空字符串。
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

_INDEX_PAGE_RE = re.compile(r"index_(\d+)\.html$", re.I)
# 详情页第 N 页：news-1213169-2.html
_ARTICLE_PAGE_RE = re.compile(r"/news-(?P<id>\d+)-(?P<page>\d+)\.html$")
# -0.html 是 -1.html 的别名，统一到 -1。
_PAGE_ZERO_RE = re.compile(r"/news-(\d+)-0\.html$")
# 任意页文章 URL（含 -N 后续页）；用于把分页页归一为首页去重。
_ARTICLE_ANY_PAGE_RE = re.compile(r"/news-(\d+)-\d+\.html$")

_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share")

_BASE_URL = "https://www.china5e.com"

# 实测自首页/站点地图枚举出的新闻、公告、动态、政策类二级栏目（均返回 200）。
# 顶层频道页仅为聚合概览且无 index_N 分页，故栏目取二级频道。
_NEWS_PATHS = (
    "/energy-economy/macroeconomy/",
    "/energy-economy/energy-strategy/",
    "/energy-economy/stock/",
    "/oil-gas/general/",
    "/oil-gas/oil/",
    "/oil-gas/gas/",
    "/oil-gas/coal-bed-gas/",
    "/oil-gas/shale-gas-and-oil/",
    "/coal/general/",
    "/coal/coal-mining/",
    "/coal/coal-transportation/",
    "/coal/coal-chemical/",
    "/coal/coal-safety/",
    "/power/general/",
    "/power/coal-fire/",
    "/power/nuclear-power/",
    "/power/hydro-power/",
    "/power/thermal-power/",
    "/power/power-gird/",
    "/power/smart-grid/",
    "/new-energy/general/",
    "/new-energy/solar-power/",
    "/new-energy/wind-energy/",
    "/new-energy/biomass-energy/",
    "/new-energy/geothermy/",
    "/new-energy/stored-energy/",
    "/new-energy/hydrogen/",
    "/new-energy/clean-energy-vehicles/",
    "/new-energy/others/",
    "/energy-conservation/general/",
    "/energy-conservation/energy-conservation-and-emission-reduction/",
    "/energy-conservation/energy-conservation-service/",
    "/energy-conservation/environmental-protection/",
    "/energy-conservation/low-carbon-economy/",
    "/energy-conservation/recycle-economy/",
    "/carbon-neutrality/general/",
    "/carbon-neutrality/carbon-trading/",
    "/carbon-neutrality/carbon-finance/",
    "/carbon-neutrality/carbon-management/",
    "/carbon-neutrality/carbon-policy/",
    "/carbon-neutrality/carbon-consultant/",
    "/carbon-neutrality/enterprise-action/",
    "/distributed-energy/general/",
    "/distributed-energy/renewable-energy/",
    "/distributed-energy/triple-support/",
    "/distributed-energy/others/",
)
_RULE_PATHS = (
    "/rule/energy-economy/",
    "/rule/power/",
    "/rule/new-energy/",
    "/rule/oil-gas/",
    "/rule/coal/",
    "/rule/energy-conservation/",
    "/rule/distributed-energy/",
    "/rule/carbon-neutrality/",
)
# 深度解析归档频道（站点地图与频道页均可达，独立文章命名空间）。
_DEPTH_PATHS = (
    "/depth-analysis/energy-economy/",
    "/depth-analysis/power/",
    "/depth-analysis/new-energy/",
    "/depth-analysis/oil-gas/",
    "/depth-analysis/coal/",
    "/depth-analysis/energy-conservation/",
    "/depth-analysis/distributed-energy/",
    "/depth-analysis/carbon-neutrality/",
)
# (kind, url) 列表；kind 决定列表模板与文章 URL 形态。
_SECTIONS = (
    [("news", f"{_BASE_URL}{path}") for path in _NEWS_PATHS]
    + [("rule", f"{_BASE_URL}{path}") for path in _RULE_PATHS]
    + [("depth", f"{_BASE_URL}{path}") for path in _DEPTH_PATHS]
    + [("company", f"{_BASE_URL}/company-news/")]
)
_SECTION_URLS = [url for _, url in _SECTIONS]

# ---- 列表页：站点真实模板 ----
_LIST_ITEM_XPATHS = {
    "news": ("//ul[contains(@class,'lista')]/li[contains(@class,'singleline')]",),
    "rule": (
        "//table[contains(@class,'zebra')]//tr[.//a[contains(@href,'/rule/news-')]]",
    ),
    "company": (
        "//div[contains(@class,'listUl')]//li[.//a[contains(@href,'/company-news/news-')]]",
    ),
    "depth": (
        "//ul[contains(@class,'lista')]/li[.//a[contains(@href,'/depth-analysis/news-')]]",
    ),
}

_ARTICLE_PATTERNS = {
    "news": re.compile(r"^/news/news-\d+-\d+\.html$"),
    "rule": re.compile(r"^/rule/news-\d+-\d+\.html$"),
    "company": re.compile(r"^/company-news/news-\d+-\d+\.html$"),
    "depth": re.compile(r"^/depth-analysis/news-\d+-\d+\.html$"),
}

# ---- 详情页：站点真实模板 ----
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'showtitle')]//h1//text()",
    "//h1//text()",
    "//meta[@property='og:title']/@content",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='showcontent']/div[1]",
    "//div[contains(@class,'showcontent')]/div[1]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='dateUpdate']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='publishdate']/@content",
    # 部分老文章无 dateUpdate meta，日期只在标题下方的 showtitinfo 中。
    "//div[contains(@class,'showtitinfo')]//text()",
    # 法规页：dl.subinfo 中 “发布时间” 后紧跟的 dd。
    "//div[@id='showcontent']//dl[contains(@class,'subinfo')]"
    "//dt[normalize-space(.)='发布时间']/following-sibling::dd[1]//text()",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@name='Author']/@content",
    "//div[contains(@class,'authorInfo')]/p//text()",
)

# 正文容器内需要剔除的广告/分享/推荐/评论/相邻文章节点（均为站点真实类名）。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//header",
    ".//div[contains(@class,'authorInfo')]",
    ".//div[contains(@class,'nextArictle')]",
    ".//dl[contains(@class,'subinfo')]",
    ".//div[contains(@class,'both')][.//script]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'share')]",
)

# 按叶子块级节点分段，保留段落换行。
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


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _block_text(node):
    """按块级节点提取正文纯文本，保留段落换行，避免整篇压成一行。"""
    if node is None:
        return ""
    lines = []
    for block in node.xpath(_BLOCK_XPATH):
        text = _node_text(block)
        if text:
            lines.append(text)
    if not lines:
        return _node_text(node)
    return "\n".join(lines)


def _first_text(response, xpaths):
    """返回首个命中 XPath 的全部文本（合并嵌套标签，避免标题被截断）。"""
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


def _parse_author(raw):
    """从“责任编辑：张磊 / 作者：xxx”文本中取署名，未命中返回空串。"""
    text = _clean(raw)
    if not text:
        return ""
    match = re.search(r"(?:责任编辑|作者|撰稿)\s*[:：]\s*(.+)$", text)
    if match:
        text = match.group(1)
    text = re.split(r"\s*(?:标签|来源|编辑|责任编辑|发布时间|时间)\s*[:：]", text)[0]
    text = _clean(text)
    if not text or len(text) > 40 or _DATE_RE.search(text):
        return ""
    return text


def _canonical_article_url(url):
    """把同一文章的 -N 后续页归一为首页 -1，避免重复入库与正文截断。"""
    parsed = urlparse(url)
    path = _ARTICLE_ANY_PAGE_RE.sub(r"/news-\1-1.html", parsed.path)
    if path == parsed.path:
        return url
    return urlunparse(parsed._replace(path=path))


def _drop_boilerplate(node):
    """删除正文容器内的模板/广告/分享/推荐节点，返回同一节点。"""
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    for comment in list(node.xpath(".//comment()")):
        root = getattr(comment, "root", None)
        if root is None:
            continue
        parent = root.getparent()
        if parent is not None:
            with contextlib.suppress(AttributeError, AssertionError, ValueError):
                parent.remove(root)
    return node


_SYNCED_SECTION_URLS = [
    'https://www.china5e.com/energy-economy/',
    'https://www.china5e.com/oil-gas/',
    'https://www.china5e.com/coal/',
    'https://www.china5e.com/power/',
    'https://www.china5e.com/new-energy/',
    'https://www.china5e.com/energy-conservation/',
    'https://www.china5e.com/',
    'https://www.china5e.com/information/',
]

class XPathChina5eComSpider(scrapy.Spider):
    name = '115_china5e_com'
    site_id = 'china5e.com'
    site_name = '中国能源网'
    site_type = 'energy'
    language = 'zh-CN'
    source_title = '中国能源网'
    source_name = '中国能源网'
    source_category = '新能源'
    source_site = 'https://www.china5e.com/'
    allowed_domains = ['china5e.com']
    entry_url = 'https://www.china5e.com/'
    section_urls = _SECTION_URLS
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['china5e.com', '*.china5e.com'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        # 站点偶发 WAF 403/412/5xx，重试提升长期运行稳定性。
        "RETRY_HTTP_CODES": [408, 429, 403, 412, 500, 502, 503, 504],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 单栏目分页安全上限；超限记录截断，不使用全局 URL 预算。
    max_pages_per_column = 200
    max_article_pages = 20
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 ``start()``。
        for kind, url in _SECTIONS:
            normalized = self._normalize_url(url)
            if not normalized or normalized in self._seen_lists:
                continue
            self._seen_lists.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"kind": kind, "section": normalized, "base": normalized},
            )

    def errback(self, failure):
        self._stat_inc("china5e_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("china5e_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        kind = response.meta.get("kind") or "news"
        section = response.meta.get("section") or response.url
        item_xpaths = _LIST_ITEM_XPATHS.get(kind, ())
        parsed = 0
        seen_on_page = set()

        for item_xpath in item_xpaths:
            for node in response.xpath(item_xpath):
                item = self._item_from_node(node, kind)
                if item is None:
                    continue
                href, title, list_date = item
                key = (href, title)
                if key in seen_on_page:
                    continue
                seen_on_page.add(key)
                parsed += 1
                request = self._article_request(
                    response, href, title, list_date, kind
                )
                if request is not None:
                    yield request

        if parsed == 0:
            self._stat_inc("china5e_list_pages_without_items")
            self.logger.warning(
                "no list items parsed (kind=%s): %s", kind, response.url
            )

        next_url = self._next_page_url(response)
        if next_url and next_url not in self._seen_lists:
            self._seen_lists.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                # Scrapy 2.13 默认 LIFO 内存队列；分页必须让位于详情页，
                # 否则会一直翻页而迟迟不产出文章。
                priority=-20,
                meta={
                    "kind": kind,
                    "section": section,
                    "base": response.meta.get("base") or section,
                },
            )

    def _item_from_node(self, node, kind):
        """在一个列表项内选择真实文章锚点，返回 (href, title, list_date)。"""
        pattern = _ARTICLE_PATTERNS.get(kind)
        if pattern is None:
            return None
        chosen = None
        for anchor in node.xpath(".//a[@href]"):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href:
                continue
            path = urlparse(urljoin(_BASE_URL, href)).path
            if not pattern.match(path):
                continue
            title = _clean(anchor.xpath("@title").get()) or _clean(
                "".join(anchor.xpath(".//text()").getall())
            )
            chosen = (href, title)
            if title:
                break
        if chosen is None:
            return None
        href, title = chosen
        if kind == "rule":
            list_date = _clean(" ".join(node.xpath("./td[last()]//text()").getall()))
        else:
            list_date = _clean(" ".join(node.xpath("./span[1]//text()").getall()))
        return href, title, list_date

    def _article_request(self, response, href, title, list_date, kind):
        url = self._normalize_url(urljoin(response.url, href))
        if not url or not self._is_same_site(url):
            self._stat_inc("china5e_non_site_links")
            return None
        if not self._is_article(url, kind):
            self._stat_inc("china5e_non_article_links")
            return None
        url = _canonical_article_url(url)
        if url in self._seen_articles:
            self._stat_inc("china5e_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            # 详情页优先于栏目分页，保证单次运行持续产出文章。
            priority=20,
            meta={"list_title": title, "list_date": list_date, "kind": kind},
        )

    def _next_page_url(self, response):
        """按真实 Pagination 的最大页码顺序翻页，并遵守单栏目页数上限。"""
        pages = []
        for href in response.xpath(
            "//div[contains(@class,'Pagination')]//a/@href"
        ).getall():
            match = _INDEX_PAGE_RE.search(href or "")
            if match:
                try:
                    pages.append(int(match.group(1)))
                except ValueError:
                    continue
        if not pages:
            return ""
        max_page = max(pages)

        path = urlparse(response.url).path or "/"
        current_match = _INDEX_PAGE_RE.search(path)
        try:
            current = int(current_match.group(1)) if current_match else 1
        except ValueError:
            current = 1
        next_page = current + 1
        if next_page > max_page:
            return ""
        if next_page > self.max_pages_per_column:
            self._stat_inc("china5e_column_pages_truncated")
            self.logger.warning(
                "column page cap (%s) reached at %s; site has %s pages",
                self.max_pages_per_column,
                response.url,
                max_page,
            )
            return ""
        base = response.meta.get("base") or response.url
        if not base.endswith("/"):
            base = base.rsplit("/", 1)[0] + "/"
        return self._normalize_url(urljoin(base, f"index_{next_page}.html"))

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            yield from self._handle_detail(response)
        except Exception:
            self._stat_inc("china5e_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _handle_detail(self, response):
        chain = response.meta.get("chain")
        if chain:
            title = chain.get("title", "")
            publish_time = chain.get("publish_time", "")
            author = chain.get("author", "")
            parts = [[html, url] for html, url in chain.get("parts", [])]
            texts = list(chain.get("texts", []))
        else:
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            publish_time = self._extract_date(response)
            author = self._extract_author(response)
            parts = []
            texts = []

        content_node, content_text = self._extract_content_node(response)
        if content_node is not None:
            content_html = content_node.get() or ""
            if content_html:
                parts.append([content_html, response.url])
            if content_text:
                texts.append(content_text)

        next_url = self._multipage_next(response)
        if next_url:
            if not chain:
                chain = {
                    "title": title,
                    "publish_time": publish_time,
                    "author": author,
                    "parts": [],
                    "texts": [],
                }
            chain = {
                "title": title,
                "publish_time": publish_time,
                "author": author,
                "parts": parts,
                "texts": texts,
            }
            self._stat_inc("china5e_multipage_follow")
            yield scrapy.Request(
                next_url,
                callback=self.parse_detail,
                errback=self.errback,
                dont_filter=True,
                priority=20,
                meta={
                    "chain": chain,
                    "list_title": response.meta.get("list_title", ""),
                    "list_date": response.meta.get("list_date", ""),
                    "kind": response.meta.get("kind", ""),
                },
            )
            return

        content = "\n".join(text for text in texts if text)
        if not content:
            self._stat_inc("china5e_missing_content")
            self.logger.warning("no article content: %s", response.url)
            return
        if len(content) < self.min_content_length:
            self._stat_inc("china5e_dropped_short_content")
            self.logger.warning(
                "short content (%s chars): %s", len(content), response.url
            )
            return

        if not publish_time:
            publish_time = _normalize_date(response.meta.get("list_date"))

        content_md_parts = []
        images = []
        for content_html, page_url in parts:
            try:
                content_md_parts.append(html_to_markdown(content_html, page_url))
            except Exception:
                self._stat_inc("china5e_markdown_errors")
                self.logger.exception("markdown conversion failed: %s", page_url)
            try:
                for image in html_images(content_html, page_url):
                    if image not in images:
                        images.append(image)
            except Exception:
                self._stat_inc("china5e_image_extract_errors")
                self.logger.exception("image extraction failed: %s", page_url)
        content_md = "\n\n".join(part for part in content_md_parts if part)

        if not title:
            self._stat_inc("china5e_missing_title")
            self.logger.warning("missing title: %s", response.url)
        if not publish_time:
            self._stat_inc("china5e_missing_publish_time")
            self.logger.warning("missing publish_time: %s", response.url)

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
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": host,
        }

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“候选容器取最长文本”的猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            node = nodes[0]
            _drop_boilerplate(node)
            text = _block_text(node)
            if text:
                return node, text
        return None, ""

    def _extract_author(self, response):
        """逐条解析作者候选，取首个有效署名。

        不能把 authorInfo 全部段落拼成一行再解析：法规页的 ``authorInfo`` 里混有
        百度分享脚本文本，拼接后会把“责任编辑：xxx”撑成超长串而丢弃署名。
        """
        for xpath in DETAIL_AUTHOR_XPATH:
            for value in response.xpath(xpath).getall():
                author = _parse_author(value)
                if author:
                    return author
        return ""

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

    def _multipage_next(self, response):
        """同一文章 id 的下一页（news-<id>-<page>.html）存在时返回其 URL。"""
        match = _ARTICLE_PAGE_RE.search(urlparse(response.url).path)
        if not match:
            return ""
        article_id = match.group("id")
        try:
            page = int(match.group("page"))
        except ValueError:
            return ""
        if page >= self.max_article_pages:
            return ""
        for href in response.xpath("//a[@href]/@href").getall():
            url = self._normalize_url(urljoin(response.url, href))
            if not url:
                continue
            page_match = _ARTICLE_PAGE_RE.search(urlparse(url).path)
            if not page_match:
                continue
            if page_match.group("id") != article_id:
                continue
            try:
                next_page = int(page_match.group("page"))
            except ValueError:
                continue
            if next_page == page + 1:
                return url
        return ""

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(urljoin(_BASE_URL, url))
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        is_china5e = host == "china5e.com" or host.endswith(".china5e.com")
        scheme = "https" if is_china5e else parsed.scheme
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = re.sub(r"/{2,}", "/", parsed.path or "/")
        path = _PAGE_ZERO_RE.sub(r"/news-\1-1.html", path)
        if path != "/":
            last = path.rsplit("/", 1)[-1]
            path = path.rstrip("/") if "." in last else path.rstrip("/") + "/"
        return urlunparse((scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain or host.endswith("." + domain)
            for domain in self.allowed_domains
        )

    def _is_article(self, url, kind):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        pattern = _ARTICLE_PATTERNS.get(kind) or _ARTICLE_PATTERNS["news"]
        return bool(pattern.match(path))
