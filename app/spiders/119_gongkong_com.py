"""'gongkong.com'（中国工控网）独立 XPath 爬虫。

站点：https://www.gongkong.com/
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实页面结构（2026-12 探测结果）：
- 新闻频道栏目：/news/list/{0,1,2,6}_{page}.html，分页靠“下一页”链接递增 page。
- 产业政策：/Manufacturing/Policy?pageIndex=N&pageSize=15&institutions=0。
- 智造示范：/Manufacturing/Example?hy=0&pageindex=N&pageSize=15。
- 工控资讯：info.gongkong.com/update/news.html?pageindex=N，聚合新闻列表。
- 应用设计：/article/ 首页 8 条，/article/?pageIndex=2 另有 8 条；pageIndex>=3
  返回与第 2 页相同的内容，因此最多跟到第 2 页（站内“下一页”指向
  /design/DemandLink，不跟进）。
- 详情页统一模板：h1.msg-title；正文 div.summary；来源/时间 div.regsiter；
  站点没有作者字段（只有“审核编辑”），author 输出空字符串，不编造。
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
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)"
)
_TRACKING_PARAMS = ("utm_", "spm", "spss", "from", "source", "ref")

# 正文按叶子块级节点分段，避免整段正文被压成一行。
_BLOCK_XPATH = (
    ".//*[self::p or self::div or self::li or self::tr or self::blockquote or self::pre "
    "or self::h1 or self::h2 or self::h3 or self::h4 or self::h5 or self::h6]"
    "[not(descendant::p) and not(descendant::div) and not(descendant::li) "
    "and not(descendant::tr) and not(descendant::blockquote) and not(descendant::pre) "
    "and not(descendant::h1) and not(descendant::h2) and not(descendant::h3) "
    "and not(descendant::h4) and not(descendant::h5) and not(descendant::h6)]"
)

# 正文容器内需要剔除的模板/分享/评论/隐藏区块。
_BAD_NODE_XPATHS = (
    ".//nav",
    ".//aside",
    ".//footer",
    ".//script",
    ".//style",
    ".//iframe",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'advert')]",
    ".//*[contains(@style,'display:none')]",
    ".//*[contains(@style,'display: none')]",
)

# ---- 站点 XPath 选择器（均来自真实详情页）----
DETAIL_TITLE_XPATH = ("//h1[contains(@class,'msg-title')]",)
DETAIL_CONTENT_XPATH = ("//div[contains(@class,'summary')]",)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'regsiter')]/div[last()]//text()",
    "//meta[@property='og:release_date']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//time/@datetime",
)
# 站点没有作者字段（正文只有“审核编辑”），只保留标准 meta 兜底，不编造。
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@property='article:author']/@content",
)
DETAIL_SOURCE_XPATH = (
    "//div[contains(@class,'regsiter')]/div[1]//text()",
)

_ARTICLE_HOSTS = ("www.gongkong.com", "gongkong.com")

_NEWS_LINK_XPATHS = (
    "//div[contains(@class,'recommend-title-index')]/a[@href]",
    "//p[contains(@class,'list-msg-title')]/a[@href]",
)
_POLICY_LINK_XPATHS = ("//div[contains(@class,'a-box')]/a[@href]",)
_EXAMPLE_LINK_XPATHS = (
    "//ul[contains(@class,'secpageul')]/li/p[contains(@class,'li1_1')]/a[@href]",
)
_DESIGN_LINK_XPATHS = ("//a[contains(@class,'cname')][@href]",)
_INFO_LINK_XPATHS = ("//div[contains(@class,'nleft')]//li//a[@href]",)

_NEWS_ARTICLE_RE = r"/news/\d{6}/\d+\.html$"
_ARTICLE_RE = r"/article/\d{6}/[\w\-.]+/?$"

# 站点真实栏目（新闻中心 4 个栏目 + 产业政策 + 智造示范 + 应用设计）。
_SECTIONS = (
    {
        "key": "news_0",
        "name": "业界动态",
        "start": "https://www.gongkong.com/news/list/0_1.html",
        "link_xpaths": _NEWS_LINK_XPATHS,
        "article_re": _NEWS_ARTICLE_RE,
        "next_prefix": "/news/list/0_",
    },
    {
        "key": "news_1",
        "name": "新品速递",
        "start": "https://www.gongkong.com/news/list/1_1.html",
        "link_xpaths": _NEWS_LINK_XPATHS,
        "article_re": _NEWS_ARTICLE_RE,
        "next_prefix": "/news/list/1_",
    },
    {
        "key": "news_2",
        "name": "市场评论",
        "start": "https://www.gongkong.com/news/list/2_1.html",
        "link_xpaths": _NEWS_LINK_XPATHS,
        "article_re": _NEWS_ARTICLE_RE,
        "next_prefix": "/news/list/2_",
    },
    {
        "key": "news_6",
        "name": "人物专访",
        "start": "https://www.gongkong.com/news/list/6_1.html",
        "link_xpaths": _NEWS_LINK_XPATHS,
        "article_re": _NEWS_ARTICLE_RE,
        "next_prefix": "/news/list/6_",
    },
    {
        "key": "policy",
        "name": "产业政策",
        "start": "https://www.gongkong.com/Manufacturing/Policy?pageIndex=1&pageSize=15&institutions=0",
        "link_xpaths": _POLICY_LINK_XPATHS,
        "article_re": _NEWS_ARTICLE_RE,
        "next_prefix": "/Manufacturing/Policy",
    },
    {
        "key": "example",
        "name": "智造示范",
        "start": "https://www.gongkong.com/Manufacturing/Example?hy=0&pageindex=1&pageSize=15",
        "link_xpaths": _EXAMPLE_LINK_XPATHS,
        "article_re": _ARTICLE_RE,
        "next_prefix": "/Manufacturing/Example",
    },
    {
        "key": "info_news",
        "name": "工控资讯",
        "start": "https://info.gongkong.com/update/news.html",
        "link_xpaths": _INFO_LINK_XPATHS,
        "article_re": _NEWS_ARTICLE_RE,
        "next_prefix": "/update/news.html",
    },
    {
        "key": "design",
        "name": "应用设计",
        "start": "https://www.gongkong.com/article/",
        "link_xpaths": _DESIGN_LINK_XPATHS,
        "article_re": _ARTICLE_RE,
        "next_prefix": "/article/",
        # 站内“下一页”指向 /design/DemandLink，真实分页靠 pageIndex 查询参数；
        # 探测确认 pageIndex>=3 与第 2 页重复，故上限为 2。
        "page_param": "pageIndex",
        "page_cap": 2,
    },
)
_SECTION_BY_KEY = {section["key"]: section for section in _SECTIONS}


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _join_text(parts):
    """拼接文本节点：ASCII 单词之间补空格，中文行内标签之间不插入多余空格。"""
    result = ""
    for part in parts:
        part = str(part or "").replace(" ", " ")
        if not part:
            continue
        if result and re.search(r"[A-Za-z0-9]$", result) and re.match(r"[A-Za-z0-9]", part):
            result += " "
        result += part
    return _clean(result)


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _join_text(parts)


def _block_text(node):
    """按叶子块级节点提取正文纯文本，保留段落换行。"""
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


def _first_node_text(response, xpaths):
    for xpath in xpaths:
        for node in response.xpath(xpath):
            text = _node_text(node)
            if text:
                return text
    return ""


def _first_text(response, xpaths):
    for xpath in xpaths:
        for value in response.xpath(xpath).getall():
            text = _clean(value)
            if text:
                return text
    return ""


def _sanitize_author(value):
    text = _clean(value)
    if not text or len(text) > 40:
        return ""
    if _DATE_RE.search(text):
        return ""
    if any(marker in text for marker in ("来源", "编辑", "责任编辑", "发布时间", "时间")):
        return ""
    if not re.search(r"[一-鿿A-Za-z]", text):
        return ""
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
    """删除正文容器内的模板/分享/评论/隐藏节点。"""
    for xpath in _BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    return node


_SYNCED_SECTION_URLS = [
    'http://www.gongkong.com/',
    'https://www.gongkong.com/news/',
    'https://www.gongkong.com/Manufacturing/Policy',
    'https://www.gongkong.com/Manufacturing/Example',
    'https://www.gongkong.com/intelligence/index?P=1',
    'https://www.gongkong.com/exhibition/List/ExhibitionDetails',
    'https://www.gongkong.com/Manufacturing/Consult',
]

class XPathGongkongComSpider(scrapy.Spider):
    name = "119_gongkong_com"
    site_id = "gongkong.com"
    site_name = "中国工控网"
    site_type = "smart"
    language = "zh-CN"
    source_title = "中国工控网"
    source_name = "中国工控网"
    source_category = "智能化"
    source_site = "https://www.gongkong.com/"
    allowed_domains = ["gongkong.com"]
    entry_url = "https://www.gongkong.com/"
    section_urls = [section["start"] for section in _SECTIONS]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gongkong.com", "*.gongkong.com"],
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

    # 单栏目分页安全上限；达到上限时记录截断，不使用全局 URL 预算。
    max_pages_per_column = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for section in _SECTIONS:
            url = self._normalize_url(section["start"])
            if not url:
                continue
            key = self._dedupe_key(url)
            if key in self._seen_lists:
                continue
            self._seen_lists.add(key)
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"section_key": section["key"], "page": 1},
            )

    def errback(self, failure):
        self._stat_inc("gongkong_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("gongkong_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        section = _SECTION_BY_KEY.get(response.meta.get("section_key")) or self._match_section(
            response.url
        )
        if section is None:
            self._stat_inc("gongkong_unknown_section")
            self.logger.warning("unknown section page: %s", response.url)
            return

        article_re = re.compile(section["article_re"])
        parsed = 0
        for xpath in section["link_xpaths"]:
            for anchor in response.xpath(xpath):
                href = (anchor.xpath("@href").get() or "").strip()
                if not href:
                    continue
                url = self._normalize_url(urljoin(response.url, href))
                if not url:
                    continue
                if not self._is_same_site(url):
                    self._stat_inc("gongkong_non_site_links")
                    continue
                if not self._is_article_host(url):
                    self._stat_inc("gongkong_non_article_host_links")
                    continue
                if _BINARY_EXT.search(urlparse(url).path):
                    continue
                if not article_re.search(urlparse(url).path):
                    continue
                key = self._dedupe_key(url)
                if key in self._seen_articles:
                    self._stat_inc("gongkong_duplicate_article_links")
                    continue
                self._seen_articles.add(key)

                title = _clean(anchor.xpath("@title").get()) or _node_text(anchor)
                parsed += 1
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self.errback,
                    dont_filter=True,
                    meta={
                        "list_title": title,
                        "section_key": section["key"],
                        "section_name": section["name"],
                    },
                )

        if parsed == 0:
            self._stat_inc("gongkong_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        next_url = self._next_page_url(response, section)
        if not next_url:
            return
        key = self._dedupe_key(next_url)
        if key in self._seen_lists:
            return
        self._seen_lists.add(key)
        yield scrapy.Request(
            next_url,
            callback=self.parse,
            errback=self.errback,
            dont_filter=True,
            meta={
                "section_key": section["key"],
                "page": int(response.meta.get("page", 1)) + 1,
            },
        )

    def _match_section(self, url):
        path = urlparse(url).path
        for section in _SECTIONS:
            if path.startswith(section["next_prefix"]):
                return section
        return None

    def _next_page_url(self, response, section):
        """只跟进当前栏目自己的“下一页”，并遵守每栏目分页上限。"""
        next_page = int(response.meta.get("page", 1)) + 1
        page_param = section.get("page_param")
        if page_param:
            # 该栏目真实分页靠查询参数，而非站内“下一页”链接。
            page_cap = int(section.get("page_cap") or 0)
            if page_cap and next_page > page_cap:
                self._stat_inc("gongkong_column_pages_truncated")
                self.logger.info(
                    "column page cap reached (%s) at %s", page_cap, response.url
                )
                return ""
            parsed = urlparse(response.url)
            query = dict(parse_qsl(parsed.query, keep_blank_values=True))
            query[page_param] = str(next_page)
            return self._normalize_url(
                urlunparse(
                    (parsed.scheme, parsed.netloc, parsed.path, "", urlencode(query), "")
                )
            )

        href = response.xpath("//a[normalize-space(.)='下一页']/@href").get()
        if not href:
            return ""
        url = self._normalize_url(urljoin(response.url, href.strip()))
        if not url or not self._is_same_site(url):
            return ""
        path = urlparse(url).path
        if not path.startswith(section["next_prefix"]):
            return ""
        if next_page > self.max_pages_per_column:
            self._stat_inc("gongkong_column_pages_truncated")
            self.logger.warning(
                "column page cap reached (%s) at %s", self.max_pages_per_column, response.url
            )
            return ""
        return url

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode(
                "latin1"
            ).lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                self._stat_inc("gongkong_non_html_detail")
                self.logger.warning(
                    "skip non-HTML detail (%s): %s", content_type, response.url
                )
                return

            title = _first_node_text(response, DETAIL_TITLE_XPATH)
            if not title:
                title = _first_text(response, ("//meta[@property='og:title']/@content",))
                title = re.sub(r"_[^_]+$", "", title).strip() if title else ""
            if not title:
                title = _clean(response.meta.get("list_title"))
            if not title:
                self._stat_inc("gongkong_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("gongkong_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return

            content = _block_text(content_node)
            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            # 正文为长图的信息图文章没有可抽取文本，但图片本身即完整正文，
            # 因此仅在既无文本也无图片时才丢弃。
            if len(content) < self.min_content_length and not images:
                self._stat_inc("gongkong_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return
            if len(content) < self.min_content_length:
                self._stat_inc("gongkong_image_only_articles")
            publish_time = self._extract_date(response)
            author = _sanitize_author(_first_text(response, DETAIL_AUTHOR_XPATH))
            source = _first_text(response, DETAIL_SOURCE_XPATH) or self.source_name
            category = response.meta.get("section_name") or self.source_category
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

            self._stat_inc("gongkong_articles_parsed")
            yield {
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
        except Exception:
            self._stat_inc("gongkong_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点真实正文容器 div.summary 命中即用，不做跨容器“取最长文本”。"""
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return _drop_boilerplate(nodes[0])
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

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        stats = getattr(getattr(self, "crawler", None), "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(urljoin(self.entry_url, url))
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        scheme = "https" if host == "gongkong.com" or host.endswith(".gongkong.com") else parsed.scheme
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PARAMS)
        ]
        path = re.sub(r"/{2,}", "/", parsed.path or "/")
        return urlunparse((scheme, host, path, "", urlencode(query), ""))

    def _dedupe_key(self, url):
        parsed = urlparse(url)
        path = parsed.path.rstrip("/") or "/"
        query = parsed.query
        return f"{parsed.netloc.lower()}{path}?{query}" if query else f"{parsed.netloc.lower()}{path}"

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain or host.endswith("." + domain)
            for domain in self.allowed_domains
        )

    def _is_article_host(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host in _ARTICLE_HOSTS
