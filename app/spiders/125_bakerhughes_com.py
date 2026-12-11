"""Baker Hughes（bakerhughes.com）独立爬虫。

站点：https://www.bakerhughes.com

采集策略
--------
1. ``sitemap.xml`` 是站点自身维护的完整 URL 清单（约 3300 条），本脚本用它
   枚举全部文章详情页，再按真实 URL 前缀归属栏目。
2. 站点前置 Incapsula WAF：普通下载器与 curl_cffi 的 Chrome 指纹都可能拿到
   ``/_Incapsula_Resource`` 挑战页，只有 Playwright 真实浏览器能稳定通过，
   因此 ``custom_settings`` 只配置 ``PLAYWRIGHT_HOSTS``，不再同时配置
   ``CURL_CFFI_HOSTS``（两者同域时 curl_cffi 先返回，会短路 Playwright）。
3. 列表页分页（``?page=N`` + ``rel=next``）也显式实现，仅在 sitemap 拿不到
   任何详情 URL 时作为兜底，避免依赖单点入口。

正文结构（均来自真实页面确认）
----------------------------
* 公司新闻 / 公司故事：``div.article-body__content``
* 案例研究：``div.case-study-body__content``
* 洞察 / Bently Nevada / Cordant / 长文博客：主区域
  ``div.bh-layouts__region--first`` 内的多个 ``div.body`` 区块，需按文档顺序拼接，
  只取首个会丢失长文后续章节。
* Waygate Technologies：页面重定向到 ``waygatetechnologies.com``，正文在
  Next.js ``__NEXT_DATA__`` 的 Sitecore ``headless-main`` 占位符 ``Text`` 字段
  （ck-content HTML）中，按文档顺序拼接。
* Panametrics 详情页重定向到 ``panametrics.com`` 的 WordPress + Elementor 站，
  正文在 ``elementor-widget-theme-post-content``；Druck 的旧文章 URL 会重定向到
  ``druck.com/news/`` 列表页，按列表页丢弃而不是产出垃圾正文。
* 其他 Drupal 主题：按段落数选择主 ``article``，并剔除导航/侧栏/相关推荐。

本脚本自包含全部抓取/解析逻辑，只依赖 scrapy、项目 html_markdown 工具与
Python 标准库，不继承任何项目级通用爬虫基类。
"""

import html
import json
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import scrapy
from scrapy import Selector

from app.html_markdown import html_images, html_plain_text, html_to_markdown

# 站点 sitemap。Incapsula 会拦截普通下载器；Playwright 中间件会按扩展名跳过
# ``.xml``，这里把点编码成 ``%2E``，让请求仍落在 Playwright 上并由真实浏览器取回 XML。
_SITEMAP_URL = "https://www.bakerhughes.com/sitemap%2Exml"

# 真实栏目落地页（来自 sitemap 中的文章路径前缀，用于兜底列表抓取与配置展示）
_SECTION_URLS = [
    "https://www.bakerhughes.com/company/newsroom",
    "https://www.bakerhughes.com/company/stories",
    "https://www.bakerhughes.com/insights",
    "https://www.bakerhughes.com/cordant/blog",
    "https://www.bakerhughes.com/bently-nevada/blog",
    "https://www.bakerhughes.com/bently-nevada/news",
    "https://www.bakerhughes.com/waygate-technologies/news-insights",
    "https://www.bakerhughes.com/panametrics/news-insights",
    "https://www.bakerhughes.com/druck/news-insights",
]

# 文章详情路径：全部来自 sitemap 真实 URL，按"栏目前缀 + 一个 slug"精确匹配。
_DETAIL_PATH_RE = re.compile(
    r"""
^(?:
  /company/news/[^/]+
 |/company/newsroom/[^/]+
 |/company/stories/[^/]+
 |/insights/[^/]+
 |/cordant/news/[^/]+
 |/cordant/blog/[^/]+
 |/cordant/case-study/[^/]+
 |/waygate-technologies/news/[^/]+
 |/waygate-technologies/blog/[^/]+
 |/waygate-technologies/story/[^/]+
 |/waygate-technologies/success-stories/[^/]+
 |/waygate-technologies/case-study/[^/]+
 |/waygate-technologies/news-insights/(?:news|blog|case-study)/[^/]+
 |/panametrics/news/[^/]+
 |/panametrics/blog/[^/]+
 |/panametrics/story/[^/]+
 |/panametrics/success-stories/[^/]+
 |/panametrics/applications-stories/[^/]+
 |/panametrics/news-insights/news/[^/]+
 |/panametrics/news-insights/(?!news$|blog$|case-study$)[^/]+
 |/druck/news/[^/]+
 |/druck/blog/[^/]+
 |/druck/success-stories/[^/]+
 |/druck/applications-stories/[^/]+
 |/druck/application-stories/(?!blog$)[^/]+
 |/druck/application-stories/blog/[^/]+
 |/druck/news-insights/(?:news|blog|case-study)/[^/]+
 |/bently-nevada/news/[^/]+
 |/bently-nevada/blog/[^/]+
 |/bently-nevada/success-stories/[^/]+
 |/bently-nevada/orbit-home/orbit-article/[^/]+
 |/bently-nevadatm/blog/[^/]+
 |/reuter-stokes/news/[^/]+
 |/story/[^/]+
 |/blog/[^/]+
 |/case-study/[^/]+
 |/stories/[^/]+
 |/geothermal-heat-and-power-solutions-[^/]+/story/[^/]+
 |/fps-cypre-success-story
)$
""",
    re.I | re.X,
)

# 跳过的资源与模板页
_EXCLUDE_PATH_RE = re.compile(
    r"\.(?:pdf|jpe?g|png|gif|webp|svg|docx?|xlsx?|pptx?|zip|rar|7z|mp4|mp3)(?:$|\?)",
    re.I,
)
_LISTING_PATHS = {
    "/company/newsroom",
    "/company/stories",
    "/insights",
    "/insights-case-studies",
    "/waygate-technologies/news-insights",
    "/panametrics/news-insights",
    "/druck/news-insights",
    "/druck/news",
    "/druck/blog",
    "/druck/applications-stories",
    "/druck/application-stories",
    "/bently-nevada/news",
    "/bently-nevada/blog",
    "/bently-nevada/success-stories",
    "/cordant/blog",
    "/cordant/news",
    "/news",
    "/blog",
    "/category/news",
    "/category/blog",
}

# 栏目归属：(路径正则, 展示名)
_SECTION_RULES = [
    (r"^/company/newsroom", "公司新闻"),
    (r"^/company/news/", "公司新闻"),
    (r"^/company/stories/", "公司故事"),
    (r"^/insights/", "洞察"),
    (r"^/cordant/news/", "Cordant 新闻"),
    (r"^/cordant/blog/", "Cordant 博客"),
    (r"^/cordant/case-study/", "Cordant 案例"),
    (r"^/waygate-technologies/news-insights/", "Waygate 新闻与洞察"),
    (r"^/waygate-technologies/news/", "Waygate 新闻"),
    (r"^/waygate-technologies/blog/", "Waygate 博客"),
    (r"^/waygate-technologies/story/", "Waygate 故事"),
    (r"^/waygate-technologies/success-stories/", "Waygate 成功案例"),
    (r"^/waygate-technologies/case-study/", "Waygate 案例"),
    (r"^/panametrics/news/", "Panametrics 新闻"),
    (r"^/panametrics/blog/", "Panametrics 博客"),
    (r"^/panametrics/story/", "Panametrics 故事"),
    (r"^/panametrics/success-stories/", "Panametrics 成功案例"),
    (r"^/panametrics/applications-stories/", "Panametrics 应用故事"),
    (r"^/panametrics/news-insights/", "Panametrics 新闻与洞察"),
    (r"^/druck/news/", "Druck 新闻"),
    (r"^/druck/blog/", "Druck 博客"),
    (r"^/druck/success-stories/", "Druck 成功案例"),
    (r"^/druck/applications-stories/", "Druck 应用故事"),
    (r"^/druck/application-stories/", "Druck 应用故事"),
    (r"^/druck/news-insights/", "Druck 新闻与洞察"),
    (r"^/bently-nevada/news/", "Bently Nevada 新闻"),
    (r"^/bently-nevada/blog/", "Bently Nevada 博客"),
    (r"^/bently-nevada/success-stories/", "Bently Nevada 成功案例"),
    (r"^/bently-nevada/orbit-home/orbit-article/", "Bently Nevada Orbit 文章"),
    (r"^/bently-nevadatm/blog/", "Bently Nevada 博客"),
    (r"^/reuter-stokes/news/", "Reuter-Stokes 新闻"),
    (r"^/geothermal-heat-and-power-solutions-", "地热故事"),
    (r"^/fps-cypre-success-story", "案例"),
    (r"^/case-study/", "案例"),
    (r"^/stories/", "故事"),
    (r"^/story/", "故事"),
    (r"^/blog/", "博客"),
]

# 站点专属正文容器（真实页面确认），优先于任何通用兜底。
_PRIMARY_CONTENT_XPATHS = [
    "//div[contains(@class,'article-body__content')]",
    "//div[contains(@class,'case-study-body__content')]",
    # Panametrics 重定向后的 WordPress/Elementor 正文容器
    "//*[contains(@class,'elementor-widget-theme-post-content')]",
]

_CONTENT_XPATHS = [
    *_PRIMARY_CONTENT_XPATHS,
    "//article//div[contains(concat(' ',normalize-space(@class),' '),' body ')]",
    "//article//div[contains(@class,'article-content')]",
    "//article//div[contains(@class,'field--name-body')]",
    "//div[contains(@class,'ck-content')]",
]

# 站点专属时间节点
_DATE_XPATHS = [
    "//p[contains(@class,'article-header__publish-date')]//text()",
    "//*[contains(@class,'publish-date')]//text()",
    "//*[contains(@class,'article-date')]//text()",
    "//*[contains(@class,'entry-date')]//text()",
]

_META_DATE_XPATHS = [
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='date']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='publishdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
    "//time//text()",
]

_GENERIC_DATE_XPATHS = [
    "//*[contains(@class,'date')]//text()",
]

# 作者节点（真实页面确认：洞察 / Bently / Cordant 用 bh-hero-author__name）
_AUTHOR_XPATHS = [
    "//div[contains(@class,'bh-hero-author__name')]//text()",
    "//*[contains(@class,'article-author')]//text()",
    "//*[contains(@class,'author-name')]//text()",
    "//*[contains(@class,'byline')]//text()",
]

_SPACE_RE = re.compile(r"\s+")
_TRACKING_RE = re.compile(
    r"^(?:utm_|spss|itok|h$|ved|gclid|fbclid|mc_cid|mc_eid|_ga)", re.I
)
_DATE_TEXT_RE = re.compile(
    r"(?:(?:January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+"
    r"\d{1,2}(?:st|nd|rd|th)?,?\s+20\d{2}|"
    r"\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"[a-z]*\.?\s+20\d{2}|20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}|"
    r"\d{1,2}/\d{1,2}/20\d{2})"
)
_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%m/%d/%Y - %H:%M",
    "%m/%d/%Y",
    "%B %d, %Y",
    "%b %d, %Y",
    "%B %d %Y",
    "%b %d %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%d %B, %Y",
    "%d %b, %Y",
    "%d %B %Y %H:%M",
    "%d %b %Y %H:%M",
)

_GENERIC_TITLES = {
    "news",
    "news release",
    "news releases",
    "press release",
    "press releases",
    "media advisory",
    "media statement",
    "media statements",
    "media center",
    "announcement",
    "announcements",
    "statement",
    "statements",
    "blog",
    "article",
    "articles",
    "stories",
    "newsroom",
    "insights",
    "updates",
    "case study",
    "case studies",
    "media release",
    "media releases",
    "video",
    "videos",
    "webinar",
    "webinars",
    "white paper",
    "white papers",
    "event",
    "events",
    "publication",
    "publications",
    "press",
    "media",
    "report",
    "reports",
    "newsletter",
    "podcast",
    "podcasts",
    "back button",
}


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _canonical_url(url):
    """规范化入队 URL：去 fragment、去跟踪参数、统一末尾斜杠。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _TRACKING_RE.match(key)
    ]
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), "")
    )


def _format_datetime(value):
    if value.hour or value.minute or value.second:
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return value.strftime("%Y-%m-%d")


def _parse_date(raw):
    """把页面上的日期文本规范化为 ``%Y-%m-%d[ %H:%M:%S]``。"""
    text = _clean(raw)
    if not text:
        return ""
    # Drupal JSON-LD: "Wed, 09/11/2019 - 09:00"；先去掉星期前缀。
    text = re.sub(
        r"^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*[,.]?\s+", "", text, flags=re.I
    )
    iso_text = text.replace("Z", "+00:00")
    try:
        return _format_datetime(datetime.fromisoformat(iso_text))
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return _format_datetime(datetime.strptime(text, fmt))
        except ValueError:
            continue
    match = _DATE_TEXT_RE.search(text)
    if match:
        fragment = _clean(match.group(0))
        for fmt in _DATE_FORMATS:
            try:
                return _format_datetime(datetime.strptime(fragment, fmt))
            except ValueError:
                continue
    return ""


def _json_ld_objects(selector):
    for raw in selector.xpath("//script[contains(@type,'ld+json')]/text()").getall():
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            yield data
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    yield item


def _find_key(node, key):
    """在 JSON-LD 中深度查找第一个 ``key``。"""
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for value in node.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None


def _is_challenge(text):
    head = (text or "")[:6000]
    return (
        "_Incapsula_Resource" in head
        or "Request unsuccessful. Incapsula" in head
        or "__cf_chl" in head
        or "Just a moment" in head
    )


_SYNCED_SECTION_URLS = [
    'https://www.bakerhughes.com/waygate-technologies/blog/',
    'https://www.bakerhughes.com/waygate-technologies/news/',
    'https://www.bakerhughes.com/blog/',
]

class BakerhughesComSpider(scrapy.Spider):
    name = "125_bakerhughes_com"
    site_id = "bakerhughes.com"
    site_name = "Baker Hughes"
    site_type = "robot"
    language = "en"
    source_title = "Baker Hughes"
    source_name = "Baker Hughes"
    source_category = "机器人"
    source_site = "https://www.bakerhughes.com"
    allowed_domains = [
        "bakerhughes.com",
        "waygatetechnologies.com",
        "druck.com",
        "panametrics.com",
    ]
    entry_url = "https://www.bakerhughes.com/company/newsroom"
    section_urls = list(_SECTION_URLS)
    start_urls = [_SITEMAP_URL, *_SECTION_URLS]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 45,
        "RETRY_TIMES": 2,
        # 本站被 Incapsula 保护：Twisted 默认下载器与 curl_cffi 的指纹都会被挑战，
        # 只有真实浏览器（Playwright）能通过。这里只保留 PLAYWRIGHT_HOSTS，
        # 不同时配置 CURL_CFFI_HOSTS，避免 curl_cffi 先返回挑战页短路 Playwright。
        "SSRF_ALLOWED_HOSTS": [
            "bakerhughes.com",
            "*.bakerhughes.com",
            "waygatetechnologies.com",
            "*.waygatetechnologies.com",
            "druck.com",
            "*.druck.com",
            "panametrics.com",
            "*.panametrics.com",
        ],
        "PLAYWRIGHT_HOSTS": [
            "bakerhughes.com",
            "*.bakerhughes.com",
            "waygatetechnologies.com",
            "*.waygatetechnologies.com",
            "druck.com",
            "*.druck.com",
            "panametrics.com",
            "*.panametrics.com",
        ],
        "PLAYWRIGHT_CONCURRENCY_PER_HOST": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    _MAX_LIST_PAGES = 200
    _MAX_SITEMAP_DEPTH = 3
    _MAX_CHALLENGE_RETRIES = 2

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_sitemaps = set()
        self._seen_lists = set()
        self._section_seeds = []
        self._listing_fallback_started = False

    async def start(self):
        self._section_seeds = [
            _canonical_url(url)
            for url in self.start_urls
            if url != _SITEMAP_URL and _canonical_url(url)
        ]
        canonical_sitemap = _canonical_url(_SITEMAP_URL)
        if canonical_sitemap:
            self._seen_sitemaps.add(canonical_sitemap)
        yield scrapy.Request(
            _SITEMAP_URL,
            callback=self.parse_sitemap,
            meta={"sitemap_depth": 0},
            dont_filter=True,
        )

    # ------------------------------------------------------------------ helpers
    def _inc(self, key, value=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, value)

    def _enqueue_detail(self, url):
        canonical = _canonical_url(url)
        if not canonical or canonical in self._seen_articles:
            return None
        parts = urlsplit(canonical)
        path = parts.path
        if _EXCLUDE_PATH_RE.search(path):
            return None
        if path.rstrip("/") in _LISTING_PATHS:
            return None
        if not _DETAIL_PATH_RE.match(path):
            return None
        self._seen_articles.add(canonical)
        return scrapy.Request(
            canonical,
            callback=self.parse_detail,
            meta={"url": canonical},
        )

    def _fallback_listing_requests(self):
        if self._listing_fallback_started:
            return []
        self._listing_fallback_started = True
        requests = []
        for url in self._section_seeds:
            if url in self._seen_lists:
                continue
            self._seen_lists.add(url)
            requests.append(
                scrapy.Request(
                    url,
                    callback=self.parse_listing,
                    meta={"list_page": 1},
                    dont_filter=True,
                )
            )
        if requests:
            self.logger.warning(
                "sitemap 未产出详情 URL，回退到栏目列表抓取：%d 个栏目", len(requests)
            )
            self._inc("listing_fallback_columns", len(requests))
        return requests

    # --------------------------------------------------------------- sitemap
    def parse_sitemap(self, response):
        try:
            text = response.text or ""
            if _is_challenge(text):
                retries = int(response.meta.get("challenge_retry", 0))
                self._inc("sitemap_challenge")
                if retries < self._MAX_CHALLENGE_RETRIES:
                    meta = dict(response.meta)
                    meta["challenge_retry"] = retries + 1
                    self.logger.warning("sitemap 被反爬挑战，重试 %d", retries + 1)
                    yield response.request.replace(dont_filter=True, meta=meta)
                    return
                self.logger.error("sitemap 重试后仍被反爬挑战，回退栏目列表")
                for request in self._fallback_listing_requests():
                    yield request
                return

            try:
                selector = Selector(text=text, type="xml")
            except Exception:  # XML 不合法时用 HTML 解析器兜底
                selector = Selector(text=text)

            depth = int(response.meta.get("sitemap_depth", 0))
            sub_maps = selector.xpath(
                "//*[local-name()='sitemapindex']/*[local-name()='sitemap']"
                "/*[local-name()='loc']/text()"
            ).getall()
            if not sub_maps:
                sub_maps = selector.xpath(
                    "//*[local-name()='sitemap']/*[local-name()='loc']/text()"
                ).getall()
            if sub_maps:
                if depth >= self._MAX_SITEMAP_DEPTH:
                    self._inc("sitemap_depth_truncated")
                    self.logger.warning("sitemap 递归深度达到上限 %d", depth)
                    return
                for sub in sub_maps:
                    canonical = _canonical_url(sub)
                    if not canonical or canonical in self._seen_sitemaps:
                        continue
                    self._seen_sitemaps.add(canonical)
                    self._inc("sitemap_index_followed")
                    yield scrapy.Request(
                        canonical,
                        callback=self.parse_sitemap,
                        meta={"sitemap_depth": depth + 1},
                    )
                return

            locs = selector.xpath(
                "//*[local-name()='url']/*[local-name()='loc']/text()"
            ).getall()
            if not locs:
                locs = selector.xpath("//loc/text()").getall()
            self._inc("sitemap_locs", len(locs))

            enqueued = 0
            for loc in locs:
                request = self._enqueue_detail(loc)
                if request is not None:
                    enqueued += 1
                    yield request
            self._inc("detail_enqueued", enqueued)
            self.logger.info(
                "sitemap 共 %d 条 URL，命中文章详情 %d 条", len(locs), enqueued
            )
            if enqueued == 0:
                for request in self._fallback_listing_requests():
                    yield request
        except Exception as exc:  # 单页失败不拖垮整站
            self._inc("parse_errors")
            self.logger.error("parse_sitemap 失败 %s：%r", response.url, exc)

    # --------------------------------------------------------------- listings
    def parse_listing(self, response):
        try:
            if _is_challenge(response.text):
                self._inc("listing_challenge")
                self.logger.warning("列表页被反爬挑战：%s", response.url)
                return
            page = int(response.meta.get("list_page", 1))
            selector = Selector(response=response)
            self._inc("list_pages")

            hrefs = selector.xpath(
                "//article[contains(@class,'bh-article-list-item')]"
                "//a[contains(@class,'hotspot-link')]/@href"
            ).getall()
            if not hrefs:
                hrefs = selector.xpath(
                    "//a[contains(@href,'/company/news/') or "
                    "contains(@href,'/company/stories/') or "
                    "contains(@href,'/case-study/') or "
                    "contains(@href,'/insights/')]/@href"
                ).getall()
            if not hrefs:
                # 其他栏目主题（Waygate / Panametrics / Bently 等）没有统一的列表卡片
                # class，取全部链接交给 _enqueue_detail 用真实详情路径正则过滤。
                hrefs = selector.xpath("//a/@href").getall()

            added = 0
            for href in hrefs:
                request = self._enqueue_detail(urljoin(response.url, href))
                if request is not None:
                    added += 1
                    yield request
            self._inc("listing_article_links", added)

            next_href = selector.xpath("//a[@rel='next']/@href").get()
            if not next_href:
                next_href = selector.xpath("//link[@rel='next']/@href").get()
            if not next_href:
                next_href = selector.xpath(
                    "//li[contains(@class,'pager__item')]"
                    "/a[contains(@href,'page=')]/@href"
                ).get()
            if next_href:
                if page >= self._MAX_LIST_PAGES:
                    self._inc("list_pages_truncated")
                    self.logger.warning(
                        "列表分页达到上限 %d，截断：%s", self._MAX_LIST_PAGES, response.url
                    )
                    return
                next_url = _canonical_url(urljoin(response.url, next_href))
                if next_url and next_url not in self._seen_lists:
                    self._seen_lists.add(next_url)
                    yield scrapy.Request(
                        next_url,
                        callback=self.parse_listing,
                        meta={"list_page": page + 1},
                    )
        except Exception as exc:  # 单页失败不拖垮整站
            self._inc("parse_errors")
            self.logger.error("parse_listing 失败 %s：%r", response.url, exc)

    # ---------------------------------------------------------------- detail
    def parse_detail(self, response):
        url = response.meta.get("url") or response.url
        try:
            text = response.text or ""
            if _is_challenge(text):
                retries = int(response.meta.get("challenge_retry", 0))
                self._inc("detail_challenge")
                if retries < self._MAX_CHALLENGE_RETRIES:
                    meta = dict(response.meta)
                    meta["challenge_retry"] = retries + 1
                    self.logger.warning(
                        "详情页被反爬挑战，重试 %d：%s", retries + 1, url
                    )
                    yield response.request.replace(dont_filter=True, meta=meta)
                    return
                self._inc("detail_dropped_challenge")
                self.logger.error("详情页反爬挑战未通过，丢弃：%s", url)
                return

            final_path = urlsplit(response.url).path.rstrip("/") or "/"
            if final_path in _LISTING_PATHS:
                self._inc("detail_dropped_redirect_listing")
                self.logger.warning("详情 URL 重定向到列表页，丢弃：%s", url)
                return

            selector = Selector(response=response)
            final_host = (urlsplit(response.url).hostname or "").lower()
            if final_host.endswith("waygatetechnologies.com"):
                data = self._extract_waygate(selector, response.url)
            else:
                data = self._extract_html(selector, response.url)

            if not data:
                self._inc("detail_dropped_no_content")
                self.logger.warning("未取到正文容器，丢弃：%s", url)
                return

            title = data.get("title") or ""
            content = data.get("content") or ""
            content_html = data.get("content_html") or ""
            if not title:
                self._inc("detail_dropped_no_title")
                self.logger.warning("未取到标题，丢弃：%s", url)
                return
            if len(content) < 80:
                self._inc("detail_dropped_short")
                self.logger.warning("正文过短（%d 字符），丢弃：%s", len(content), url)
                return

            content_md = html_to_markdown(content_html, url) if content_html else ""
            if not content_md:
                content_md = content
            images = html_images(content_html, url) if content_html else []

            yield {
                "title": title[:300],
                "url": url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": data.get("publish_time") or "",
                "author": data.get("author") or "",
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": (
                    f"{self.source_category}·{self._section_for(urlsplit(url).path)}"
                ),
                "domain": (urlsplit(url).hostname or "bakerhughes.com")
                .lower()
                .removeprefix("www."),
            }
            self._inc("detail_ok")
        except Exception as exc:  # 单篇失败不拖垮整站
            self._inc("detail_errors")
            self.logger.error("parse_detail 失败 %s：%r", url, exc)

    # --------------------------------------------------------------- extractors
    def _extract_html(self, selector, base_url):
        title = self._extract_title(selector)
        author = self._extract_author(selector)
        publish_time = self._extract_date(selector)
        node = self._extract_primary_node(selector)
        if node is not None:
            self._strip_boilerplate(node)
            content_html = node.get() or ""
            content = _node_text(node)
        else:
            # 长文博客/洞察主题把正文拆成多个 div.body，需要整段拼接。
            content_html = self._extract_sectioned_content(selector)
            if content_html is not None:
                content = html_plain_text(content_html)
            else:
                node = self._extract_content_node(selector)
                if node is None:
                    return None
                self._strip_boilerplate(node)
                content_html = node.get() or ""
                content = _node_text(node)
                if len(content) < 80:
                    content = html_plain_text(content_html)
        return {
            "title": title,
            "author": author,
            "publish_time": publish_time,
            "content": content,
            "content_html": content_html,
        }

    def _extract_waygate(self, selector, base_url):
        raw = selector.xpath("//script[@id='__NEXT_DATA__']/text()").get()
        if raw:
            try:
                route = (
                    (json.loads(raw).get("props") or {})
                    .get("pageProps", {})
                    .get("page", {})
                    .get("layout", {})
                    .get("sitecore", {})
                    .get("route", {})
                )
            except (TypeError, ValueError):
                route = {}
            if route:
                parts = []

                def walk(node):
                    if isinstance(node, dict):
                        fields = node.get("fields")
                        if isinstance(fields, dict):
                            text_field = fields.get("Text")
                            if isinstance(text_field, dict):
                                value = text_field.get("value")
                                if (
                                    isinstance(value, str)
                                    and "<" in value
                                    and len(value) >= 20
                                ):
                                    parts.append(value)
                        for value in node.values():
                            walk(value)
                    elif isinstance(node, list):
                        for value in node:
                            walk(value)

                walk((route.get("placeholders") or {}).get("headless-main") or [])
                if parts:
                    content_html = "\n".join(parts)
                    fields = route.get("fields") or {}
                    title = self._extract_title(selector)
                    if not title:
                        meta_title = (fields.get("MetaTitle") or {}).get("value") or ""
                        title = _clean(meta_title).split(" | ")[0]
                    author_field = (fields.get("baseMetadataAuthor") or {}).get("value")
                    publish_time = _parse_date(route.get("published") or "")
                    if not publish_time:
                        publish_time = self._extract_date(selector)
                    return {
                        "title": title,
                        "author": _clean(author_field),
                        "publish_time": publish_time,
                        "content": html_plain_text(content_html),
                        "content_html": content_html,
                    }
        # 非 Next.js 或 JSON 解析失败时退回 HTML 主题选择器
        return self._extract_html(selector, base_url)

    def _extract_title(self, selector):
        best = ""
        for node in selector.xpath("//h1"):
            text = _node_text(node)
            if len(text) > len(best):
                best = text
        best = _clean(best).strip("|").strip()
        if best and best.lower() not in _GENERIC_TITLES:
            return html.unescape(best)
        for xpath in ("//meta[@property='og:title']/@content", "//title/text()"):
            value = selector.xpath(xpath).get()
            if value:
                value = _clean(value)
                for separator in (" | ", " - "):
                    head = value.split(separator)[0].strip()
                    if separator in value and len(head) >= 5:
                        value = head
                        break
                if value:
                    return html.unescape(value)
        return html.unescape(best) if best else ""

    def _extract_author(self, selector):
        for xpath in _AUTHOR_XPATHS:
            for value in selector.xpath(xpath).getall():
                text = _clean(value)
                if text:
                    text = re.sub(r"^by\s+", "", text, flags=re.I)
                    return html.unescape(text)[:120]
        for document in _json_ld_objects(selector):
            author = _find_key(document, "author")
            if isinstance(author, list) and author:
                author = author[0]
            if isinstance(author, dict):
                author_type = str(author.get("@type") or "")
                name = author.get("name")
                if author_type.lower() == "person" and isinstance(name, str) and name:
                    return html.unescape(_clean(name))[:120]
        return ""

    def _extract_date(self, selector):
        for xpath in _DATE_XPATHS:
            for value in selector.xpath(xpath).getall():
                parsed = _parse_date(value)
                if parsed:
                    return parsed
        for xpath in _META_DATE_XPATHS:
            for value in selector.xpath(xpath).getall():
                parsed = _parse_date(value)
                if parsed:
                    return parsed
        for document in _json_ld_objects(selector):
            value = _find_key(document, "datePublished")
            if isinstance(value, str):
                parsed = _parse_date(value)
                if parsed:
                    return parsed
        for xpath in _GENERIC_DATE_XPATHS:
            for value in selector.xpath(xpath).getall():
                parsed = _parse_date(value)
                if parsed:
                    return parsed
        return ""

    def _extract_primary_node(self, selector):
        """按站点专属容器取正文节点，优先于通用兜底。"""
        for xpath in _PRIMARY_CONTENT_XPATHS:
            for node in selector.xpath(xpath):
                if len(node.xpath(".//p")) >= 1 and len(_node_text(node)) >= 80:
                    return node
        return None

    def _extract_sectioned_content(self, selector):
        """拼接主内容区（region--first）内的多个 ``div.body`` 区块。

        洞察 / Bently / Cordant / 长文博客把正文拆成多个 ``div.body`` 区块，
        只取首个会丢失后续章节，因此按文档顺序全部拼接；侧栏在 region--second，
        不会被选中。
        """
        parts = []
        nodes = selector.xpath(
            "//div[contains(@class,'bh-layouts__region--first')]"
            "//div[contains(concat(' ',normalize-space(@class),' '),' body ')]"
        )
        for node in nodes:
            if len(node.xpath(".//p")) < 1 or len(_node_text(node)) < 80:
                continue
            self._strip_boilerplate(node)
            html_part = node.get() or ""
            if html_part:
                parts.append(html_part)
        if not parts:
            return None
        return "\n".join(parts)

    def _extract_content_node(self, selector):
        for xpath in _CONTENT_XPATHS:
            for node in selector.xpath(xpath):
                if len(node.xpath(".//p")) >= 1 and len(_node_text(node)) >= 80:
                    return node
        # 结构化兜底：在 article 中按段落数选择主正文，排除列表卡片（多文章链接）。
        best = None
        best_score = 0
        for node in selector.xpath("//article"):
            paragraph_count = len(node.xpath(".//p"))
            if paragraph_count < 2:
                continue
            text = _node_text(node)
            if len(text) < 80:
                continue
            article_links = len(
                node.xpath(
                    ".//a[contains(@href,'/company/news/') or "
                    "contains(@href,'/case-study/') or "
                    "contains(@href,'/insights/')]"
                )
            )
            if article_links >= 3:
                continue
            score = paragraph_count * 200 + min(len(text), 4000)
            if score > best_score:
                best_score = score
                best = node
        return best

    @staticmethod
    def _strip_boilerplate(node):
        """从正文节点中移除导航、侧栏、页脚、相关推荐等非正文区块。"""
        for tag in ("script", "style", "noscript", "nav", "aside", "footer", "header", "form"):
            for matched in node.xpath(".//" + tag):
                element = matched.root
                parent = element.getparent()
                if parent is not None:
                    parent.remove(element)
        bad_class = re.compile(
            r"(related|recommend|sidebar|side-bar|share|social|breadcrumb|cookie|"
            r"newsletter|subscription|promo|advert|banner|menu|pagination|pager|"
            r"tag-list|author-bio|article-header|article-footer|hero|"
            r"product-case-study)",
            re.I,
        )
        for matched in list(node.xpath(".//*[@class]")):
            classes = str(matched.root.get("class") or "")
            if bad_class.search(classes):
                element = matched.root
                parent = element.getparent()
                if parent is not None:
                    parent.remove(element)

    @staticmethod
    def _section_for(path):
        for pattern, label in _SECTION_RULES:
            if re.search(pattern, path, re.I):
                return label
        return "新闻"
