"""Pipeline & Gas Journal（pgjonline.com）独立 XPath 爬虫。

站点：https://pgjonline.com
自包含全部抓取/解析逻辑，只依赖 scrapy 与 app.html_markdown，不继承任何项目级
通用爬虫基类。所有解析均使用 ``response.xpath(...)``，不使用 CSS 选择器。

真实结构（2026-12 探测，样本见 run_state/probe/131_pgjonline_com/）：

- sitemap：``/sitemap.xml``（urlset，约 5.6MB、24641 条 <loc>；覆盖
  ``/news/YYYY/<month>/<slug>`` 14146 篇与
  ``/magazine/YYYY/<issue>/<category>/<slug>`` 7942 篇，其余为栏目/期号/静态页）。
  月份既有 ``march`` 也有 ``12-dec`` / ``10`` 形态，因此文章正则允许字母、数字与连字符。
- 栏目：``/news``、``/magazine`` 与导航中的 ``/topics/...`` 页面。栏目列表卡片为
  ``//main//article[@itemscope]``，链接 ``.//a[@itemprop='url']/@href``，标题
  ``.//*[@itemprop='headline']``。
- 分页：栏目页 ``section[data-pagination]`` 携带 ``data-pagination-url="page"``、
  ``data-pagination-perpage``、``data-pagination-total``；``/news?page=2`` 实测返回
  第 2 页（total=14146, perpage=10）。脚本按该参数显式翻页，每栏目独立上限。
- 详情：主文章为 ``//article[@itemscope][.//h1]``；标题取主文章 ``h1``；发布时间只取
  主文章头部 ``section[1]`` 内 ``time[@itemprop='datePublished']`` 的可见文本（该站
  ``datetime`` 属性存在正文日期不一致的脏值，故文本优先）。推荐位/相关阅读卡片同样是
  ``article[@itemscope]`` 且带 ``datePublished``，因此不能对整个 ``article`` 做日期兜底，
  否则会把别的文章日期当成本文日期；旧杂志文章头部无日期时 publish_time 留空（或回退
  列表卡片日期），不编造。正文取主文章内 ``div[contains(@class,'rich-text')]``；页面
  无作者节点，author 输出空字符串，不编造。
"""
import gzip
import math
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import scrapy

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:(?:\s+|T)(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_US_DATE_RE = re.compile(
    r"(?:^|\D)(\d{1,2})/(\d{1,2})/(20\d{2})"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AP]M)?)?",
    re.I,
)
_EN_DATE_RE = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|"
    r"november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?"
    r"\s+(\d{1,2}),?\s+(20\d{2})"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AP]M)?)?",
    re.I,
)
_MONTHS = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

# 文章 URL：/news/YYYY/<month>/<slug> 或 /magazine/YYYY/<issue>/<category>/<slug>。
_NEWS_ARTICLE_RE = re.compile(r"^/news/20\d{2}/[a-z0-9][a-z0-9-]*/[^/]+$")
_MAGAZINE_ARTICLE_RE = re.compile(
    r"^/magazine/20\d{2}/[^/]+/[^/]+/[^/]+$"
)

_TRACKING_KEYS = {
    "spss", "spm", "share", "share_token", "wxshare", "from",
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref",
}
_TRACKING_PREFIXES = ("utm_",)

SITEMAP_URL = "https://pgjonline.com/sitemap.xml"

# 站点真实栏目（从 /news、/magazine 与站点头部导航枚举；均为 200 的可访问页面）。
SECTION_NAMES = {
    "https://pgjonline.com/news": "News",
    "https://pgjonline.com/magazine": "Magazine",
    "https://pgjonline.com/topics/projects-operations": "Projects & Operations",
    "https://pgjonline.com/topics/projects-operations/construction": "Construction",
    "https://pgjonline.com/topics/projects-operations/expansion": "Expansion",
    "https://pgjonline.com/topics/projects-operations/safety": "Safety",
    "https://pgjonline.com/topics/projects-operations/metering-measurement": "Metering & Measurement",
    "https://pgjonline.com/topics/projects-operations/monitoring": "Monitoring",
    "https://pgjonline.com/topics/projects-operations/corrosion": "Corrosion Control & Prevention",
    "https://pgjonline.com/topics/projects-operations/compression": "Compression",
    "https://pgjonline.com/topics/projects-operations/storage": "Storage",
    "https://pgjonline.com/topics/business-technology": "Business & Technology",
    "https://pgjonline.com/topics/technologyrd": "Technology/R&D",
    "https://pgjonline.com/topics/business-technology/natural-gas": "Natural gas",
    "https://pgjonline.com/topics/business-technology/processinglng": "Processing/LNG",
    "https://pgjonline.com/topics/business-technology/oil": "Oil",
    "https://pgjonline.com/topics/business-technology/offshore": "Offshore",
    "https://pgjonline.com/topics/business-technology/subsea": "Subsea",
    "https://pgjonline.com/topics/business-technology/hydrogen": "Hydrogen",
    "https://pgjonline.com/topics/peopleperspectives": "People/Perspectives",
    "https://pgjonline.com/topics/regulatory-environment": "Regulatory & Environment",
    "https://pgjonline.com/topics/regulation": "Regulatory",
    "https://pgjonline.com/topics/regulatory-environment/environment": "Environment",
    "https://pgjonline.com/topics/world": "World",
    "https://pgjonline.com/topics/world/north-america": "North America",
    "https://pgjonline.com/topics/world/central-south-america": "Central & South America",
    "https://pgjonline.com/topics/world/europe": "Europe",
    "https://pgjonline.com/topics/world/australia": "Australia",
    "https://pgjonline.com/topics/world/asiapacific": "Asia/Pacific",
    "https://pgjonline.com/topics/world/russia-cis": "Russia & CIS",
    "https://pgjonline.com/topics/world/middle-east": "Middle East",
    "https://pgjonline.com/topics/world/africa": "Africa",
}

# 列表卡片（/news、/magazine 当前期、/topics/* 同模板）。
LIST_ITEM_XPATH = "//main//article[@itemscope]"
LIST_LINK_XPATH = ".//a[@itemprop='url' and @href]/@href"
LIST_FALLBACK_LINK_XPATH = ".//a[@href]/@href"
LIST_TITLE_XPATH = ".//*[@itemprop='headline']//text()"
LIST_DATE_XPATH = (
    ".//time[@itemprop='datePublished']//text()",
    ".//*[contains(@class,'topic-item-date')]//text()",
)
PAGINATION_XPATH = "//*[@data-pagination]"

DETAIL_TITLE_XPATH = (
    "//article[@itemscope][.//h1]//h1",
    "//h1",
    "//meta[@property='og:title']/@content",
)
DETAIL_CONTENT_XPATH = (
    "//article[@itemscope][.//h1]//div[contains(@class,'rich-text')]",
    "//div[contains(@class,'rich-text')]",
)
# 仅取主文章头部 section 内的日期：推荐位卡片也带 datePublished，做整页兜底会串日期。
# 该站 <time datetime> 存在与可见文本不一致的脏值，故可见文本优先。
DETAIL_DATE_TEXT_XPATH = (
    "//article[@itemscope][.//h1]/section[1]//time[@itemprop='datePublished']//text()",
    "//h1/following-sibling::time[@itemprop='datePublished'][1]//text()",
)
DETAIL_DATE_META_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//article[@itemscope][.//h1]/section[1]//time[@itemprop='datePublished']/@datetime",
    "//h1/following-sibling::time[@itemprop='datePublished'][1]/@datetime",
)
DETAIL_AUTHOR_XPATH = (
    "//article[@itemscope][.//h1]//*[@itemprop='author']//text()",
    "//article[@itemscope][.//h1]//*[contains(@class,'author')]//text()",
    "//meta[@name='author']/@content",
    "//meta[@property='article:author']/@content",
)
DETAIL_HERO_IMG_XPATH = "//article[@itemscope][.//h1]/section//img"

# 正文片段中需要剔除的区块（只按标签/class/id，XPath）。
FRAGMENT_NOISE_XPATH = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//form",
    ".//aside",
    ".//nav",
    ".//footer",
    ".//comment()",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'advert')]",
    ".//*[contains(@id,'related')]",
    ".//*[contains(@id,'sidebar')]",
)

MIN_CONTENT_LEN = 80


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _first_string(response, xpaths):
    """取第一个非空结果；``string()`` 会合并节点内的全部文本节点。"""
    for xpath in xpaths:
        text = _clean(response.xpath(f"string({xpath})").get())
        if text:
            return text
    return ""


def _build_datetime(year, month, day, hour=0, minute=0, second=0):
    try:
        return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


_MAGAZINE_URL_RE = re.compile(r"/magazine/(\d{4})/([a-z]+)-\d{4}-vol-", re.I)


def _date_from_magazine_url(url):
    """旧杂志文章头部无日期时，用 URL 中的出版年月兜底（精确到月，不编造日）。"""
    match = _MAGAZINE_URL_RE.search(url or "")
    if not match:
        return ""
    month = _MONTHS.get(match.group(2).lower())
    if not month:
        return ""
    return _build_datetime(int(match.group(1)), month, 1)


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""

    match = _DATE_RE.search(text)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        hour = int(match.group(4) or 0)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
        return _build_datetime(year, month, day, hour, minute, second)

    # 美式 MM/DD/YYYY（站点列表与详情 <time> 文本），可带 12 小时制时间。
    us_match = _US_DATE_RE.search(text)
    if us_match:
        month, day, year = int(us_match.group(1)), int(us_match.group(2)), int(us_match.group(3))
        hour = int(us_match.group(4) or 0)
        minute = int(us_match.group(5) or 0)
        second = int(us_match.group(6) or 0)
        meridiem = (us_match.group(7) or "").upper()
        if meridiem == "PM" and hour < 12:
            hour += 12
        elif meridiem == "AM" and hour == 12:
            hour = 0
        return _build_datetime(year, month, day, hour, minute, second)

    # 英文月份："December 5, 2024" / "Dec. 5, 2024"。
    en_match = _EN_DATE_RE.search(text)
    if en_match:
        month = _MONTHS.get(en_match.group(1).lower(), 0)
        day = int(en_match.group(2))
        year = int(en_match.group(3))
        hour = int(en_match.group(4) or 0)
        minute = int(en_match.group(5) or 0)
        second = int(en_match.group(6) or 0)
        meridiem = (en_match.group(7) or "").upper()
        if meridiem == "PM" and hour < 12:
            hour += 12
        elif meridiem == "AM" and hour == 12:
            hour = 0
        if month:
            return _build_datetime(year, month, day, hour, minute, second)

    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _is_tracking_param(key):
    lowered = (key or "").lower()
    return lowered.startswith(_TRACKING_PREFIXES) or lowered in _TRACKING_KEYS


def _normalize_url(url):
    """去 fragment、去跟踪参数、统一主机名与末尾斜杠，用于去重。"""
    parts = urlsplit(url)
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query_pairs), "")
    )


def _drop_node(node):
    """安全删除 lxml 节点（并把 tail 文本还给前一个节点）。"""
    root = getattr(node, "root", None)
    if root is None:
        return
    parent = root.getparent()
    if parent is None:
        return
    tail = root.tail
    if tail:
        previous = root.getprevious()
        if previous is not None:
            previous.tail = (previous.tail or "") + tail
        else:
            parent.text = (parent.text or "") + tail
    parent.remove(root)


def _clean_fragment(html_fragment):
    """剔除正文片段中的脚本、导航、侧栏、推荐位、评论等噪声。"""
    if not html_fragment:
        return ""
    selector = scrapy.Selector(text=html_fragment)
    for xpath in FRAGMENT_NOISE_XPATH:
        for node in selector.xpath(xpath):
            _drop_node(node)
    roots = selector.xpath("/*")
    return roots[0].get() if roots else ""


_SYNCED_SECTION_URLS = [
    'https://pgjonline.com/topics/technologyrd#',
    'https://pgjonline.com/pages/e-newsletter-sign-up',
    'https://pgjonline.com/resources/webcasts#',
    'https://pgjonline.com/resources/whitepapers#',
    'https://pgjonline.com/podcasts',
    'https://pgjonline.com/special-reports#',
    'https://pgjonline.com/resources/videos',
    'https://pgjonline.com/events',
    'https://pgjonline.com/sitemap.xml',
    'https://pgjonline.com/topics/business-news',
    'https://pgjonline.com/topics/company-news',
]

class XPathPgjonlineComSpider(scrapy.Spider):
    name = "131_pgjonline_com"
    site_id = "pgjonline.com"
    site_name = "Pipeline & Gas Journal"
    site_type = "news"
    language = "en"
    source_title = "Pipeline & Gas Journal"
    source_name = "Pipeline & Gas Journal"
    source_category = "石油天然气"
    source_site = "https://pgjonline.com"
    allowed_domains = ["pgjonline.com"]
    entry_url = "https://pgjonline.com"
    section_urls = list(SECTION_NAMES)
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["pgjonline.com", "*.pgjonline.com"],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        # sitemap.xml 约 5.6MB 且生成较慢，25s 会必然超时。
        "DOWNLOAD_TIMEOUT": 300,
        # Scrapy 默认 DOWNLOAD_MAXSIZE=1MB，会直接丢弃该 sitemap。
        "DOWNLOAD_MAXSIZE": 20 * 1024 * 1024,
        "DOWNLOAD_WARNSIZE": 0,
        "RETRY_TIMES": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每栏目分页安全上限（各栏目独立计数，不共享全局 URL 预算）。
    max_pages_per_section = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_lists = set()
        self._seen_articles = set()
        self._seen_sitemaps = set()
        self._truncated_sections = set()

    async def start(self):
        for url in self.start_urls:
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                errback=self._on_list_error,
                meta={"section": SECTION_NAMES.get(url, self.source_category), "page": 1},
            )
        # sitemap 覆盖全站历史文章，优先级最高，尽早开始下载。
        yield scrapy.Request(
            SITEMAP_URL,
            callback=self.parse_sitemap,
            errback=self._on_sitemap_error,
            priority=10,
        )

    # ------------------------------------------------------------------ 列表页
    def parse_section(self, response):
        try:
            list_key = _normalize_url(response.url)
            if list_key in self._seen_lists:
                return
            self._seen_lists.add(list_key)
            self._inc("list_pages")

            section = _clean(response.meta.get("section")) or self.source_category
            for href, title, list_date in self._iter_list_items(response):
                request = self._article_request(
                    urljoin(response.url, href),
                    section=section,
                    title=title,
                    list_date=list_date,
                )
                if request is not None:
                    yield request

            yield from self._next_page_requests(response, section)
        except Exception as exc:  # 单页失败不得中断整站
            self._inc("list_errors")
            self.logger.exception("栏目列表解析失败: %s (%s)", response.url, exc)

    def _iter_list_items(self, response):
        for item in response.xpath(LIST_ITEM_XPATH):
            href = (item.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                # /topics/* 的卡片没有 itemprop=url，文章链接是卡片内第一个 <a>。
                href = (item.xpath(LIST_FALLBACK_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            title = _clean(" ".join(item.xpath(LIST_TITLE_XPATH).getall()))
            if not title:
                title = _clean(item.xpath(".//a[@href]/@title").get())
            date_parts = []
            for xpath in LIST_DATE_XPATH:
                date_parts.extend(item.xpath(xpath).getall())
            list_date = _clean(" ".join(date_parts))
            yield href, title, list_date

    def _next_page_requests(self, response, section):
        nodes = response.xpath(PAGINATION_XPATH)
        if not nodes:
            return
        node = nodes[0]
        total_raw = node.xpath("./@data-pagination-total").get()
        perpage_raw = node.xpath("./@data-pagination-perpage").get()
        param = _clean(node.xpath("./@data-pagination-url").get()) or "page"
        total = int(total_raw) if str(total_raw or "").isdigit() else 0
        perpage = int(perpage_raw) if str(perpage_raw or "").isdigit() else 0
        if total <= 0 or perpage <= 0:
            return
        total_pages = math.ceil(total / perpage)
        current = int(response.meta.get("page") or 1)
        if current >= total_pages:
            return
        next_page = current + 1
        if next_page > self.max_pages_per_section:
            if section not in self._truncated_sections:
                self._truncated_sections.add(section)
                self._inc("truncated_sections")
                self.logger.warning(
                    "栏目分页达到上限 %s 页，剩余 %s 页未抓取: %s",
                    self.max_pages_per_section,
                    total_pages - current,
                    section,
                )
                self._inc("truncated_pages", max(0, total_pages - current))
            return

        next_url = self._page_url(response.url, param, next_page)
        next_key = _normalize_url(next_url)
        if next_key in self._seen_lists:
            return
        yield scrapy.Request(
            next_url,
            callback=self.parse_section,
            errback=self._on_list_error,
            meta={"section": section, "page": next_page},
        )

    def _page_url(self, url, param, page):
        parts = urlsplit(url)
        pairs = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key != param
        ]
        pairs.append((param, str(page)))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), ""))

    # ------------------------------------------------------------------ sitemap
    def parse_sitemap(self, response):
        try:
            sitemap_key = _normalize_url(response.url)
            if sitemap_key in self._seen_sitemaps:
                return
            self._seen_sitemaps.add(sitemap_key)

            if response.status >= 400:
                self._inc("sitemap_errors")
                self.logger.warning("sitemap 返回 HTTP %s: %s", response.status, response.url)
                return

            body = response.body or b""
            if body[:2] == b"\x1f\x8b":  # .xml.gz 是真实 gzip 内容
                body = gzip.decompress(body)

            selector = scrapy.Selector(text=body.decode("utf-8", errors="replace"), type="xml")
            root_name = (selector.xpath("local-name(/*)").get() or "").lower()
            locs = selector.xpath("//*[local-name()='loc']/text()").getall()
            self._inc("sitemap_locs", len(locs))
            if not locs:
                self._inc("sitemap_empty")
                self.logger.warning("sitemap 未解析到 <loc>: %s (%s)", response.url, root_name)

            if root_name == "sitemapindex":
                for loc in locs:
                    child = urljoin(response.url, loc.strip())
                    if not child:
                        continue
                    child_key = _normalize_url(child)
                    if child_key in self._seen_sitemaps:
                        continue
                    yield scrapy.Request(
                        child,
                        callback=self.parse_sitemap,
                        errback=self._on_sitemap_error,
                    )
                return

            for loc in locs:
                url = urljoin(response.url, loc.strip())
                request = self._article_request(url)
                if request is not None:
                    yield request
        except Exception as exc:  # sitemap 失败不得中断其它入口
            self._inc("sitemap_errors")
            self.logger.exception("sitemap 解析失败: %s (%s)", response.url, exc)

    # ------------------------------------------------------------------ 详情页
    def parse_detail(self, response):
        try:
            title = _first_string(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )

            cleaned_html = self._content_html(response)
            if not cleaned_html:
                self._inc("detail_no_content")
                self.logger.warning("未命中正文容器: %s", response.url)
                return

            content = _node_text(scrapy.Selector(text=cleaned_html))
            if len(content) < MIN_CONTENT_LEN:
                self._inc("dropped_short_content")
                self.logger.warning(
                    "正文过短(%s < %s)，已丢弃: %s",
                    len(content),
                    MIN_CONTENT_LEN,
                    response.url,
                )
                return

            content_md = html_to_markdown(cleaned_html, response.url)
            if not content_md:
                self._inc("dropped_empty_markdown")
                self.logger.warning("Markdown 为空，已丢弃: %s", response.url)
                return

            images = html_images(cleaned_html, response.url)
            for hero in self._hero_images(response):
                if hero not in images:
                    images.append(hero)

            publish_time = (
                self._extract_date(response)
                or _normalize_date(response.meta.get("list_date"))
                or _date_from_magazine_url(response.url)
            )
            section = _clean(response.meta.get("section")) or self.source_category

            self._inc("detail_items")
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": _first_string(response, DETAIL_AUTHOR_XPATH),
                "source": self.source_name,
                "source_category": section,
                "source_site": self.source_site,
                "domain": (urlsplit(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:  # 单篇失败不得中断整站
            self._inc("detail_errors")
            self.logger.exception("详情页解析失败: %s (%s)", response.url, exc)

    def _content_html(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                cleaned = _clean_fragment(node.get() or "")
                if cleaned:
                    return cleaned
        return ""

    def _hero_images(self, response):
        parts = []
        for node in response.xpath(DETAIL_HERO_IMG_XPATH):
            parts.append(node.get() or "")
        return html_images("".join(parts), response.url) if parts else []

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_TEXT_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for xpath in DETAIL_DATE_META_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    # ------------------------------------------------------------------ 工具
    def _article_request(self, url, section="", title="", list_date=""):
        if not url or not self._same_host(url):
            return None
        path = urlsplit(url).path
        if _BINARY_EXT.search(path) or not self._is_article_url(url):
            return None
        key = _normalize_url(url)
        if key in self._seen_articles:
            return None
        self._seen_articles.add(key)
        self._inc("article_urls")
        return scrapy.Request(
            key,
            callback=self.parse_detail,
            errback=self._on_detail_error,
            meta={
                "section": section or self.source_category,
                "list_title": title,
                "list_date": list_date,
            },
        )

    def _is_article_url(self, url):
        path = urlsplit(url).path
        return bool(_NEWS_ARTICLE_RE.match(path) or _MAGAZINE_ARTICLE_RE.match(path))

    def _same_host(self, url):
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _on_detail_error(self, failure):
        self._inc("detail_errors")
        self.logger.warning("详情页请求失败: %s", failure.request.url)

    def _on_list_error(self, failure):
        self._inc("list_errors")
        self.logger.warning("栏目页请求失败: %s", failure.request.url)

    def _on_sitemap_error(self, failure):
        self._inc("sitemap_errors")
        self.logger.warning("sitemap 请求失败: %s", failure.request.url)

    def _inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None) if self.crawler else None
        if stats is not None:
            stats.inc_value(f"spider_{key}", count=count, spider=self.name)
