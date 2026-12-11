"""'ne21.com'（'世纪新能源网'）独立 XPath 爬虫。

站点：'https://www.ne21.com/'
本脚本自包含全部抓取/解析逻辑，只依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。所有解析均通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测）：

* 频道：/news/list-725.html（光伏）、1684（储能）、1683（风电）、1685（氢能）、
  1424（充电桩/换电站）、738（光热）、737（碳市场）、1173（智能电网）、
  1177（输配电）、1422（电池）、1169（配套产业），共 11 个新闻类父频道；
  各父频道搜索页左侧还有真实子频道（如 756 光伏头条、726 光伏政策、1699 储能要闻、
  2072 充换电政策等），已一并枚举，共约 120 个栏目。
* 频道落地页只展示最新约 10 条且不提供分页；站点的完整归档由站内搜索列表提供：
  ``/news/search.php?kw=&catid=<频道ID>&page=<N>``，每页 50 条，分页链接写在
  ``input#destoon_next`` / “下一页”锚点中，实测第 1/2 页条目不重复。
* 实测站点对未登录访客限制列表/搜索的第 4 页及以后（302 跳转
  ``/member/login.php?forward=...``），这是站点侧限制，非选择器问题；脚本仍按
  ``max_pages_per_section`` 尝试翻页，一旦命中登录墙即记录统计并停止该栏目，
  登录墙解除后可自动继续抓取更深分页。
* 列表项真实结构：``li.clearfix.info_list_item``，其中
  ``a.title[@href][@title]`` 为文章链接/标题，
  ``div.info_item_right_bottom_text > span`` 为 ``YYYY-MM-DD HH:MM``。
* 文章 URL 形态统一为 ``/news/show-<数字>.html``。
* 详情页统一模板：标题 ``h1#title``，时间 ``i.ui-ico-time``（实测只有日期），
  来源 ``i.ui-ico-info``（如“远景能源”“湖北省发展和改革委员会”），
  正文容器 ``div#content > div#article``，图片为懒加载
  ``img[src=lazy.gif][original=https://aimg.ne21.com/...]``。
* 站点文章页没有作者字段（实测多篇 meta 与 info 区均无作者），因此 author
  输出空字符串，不编造；``i.ui-ico-info`` 作为 source 输出。
"""

import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# 本站文章路径唯一形态：/news/show-<数字>.html
_ARTICLE_RE = re.compile(r"/news/show-\d+\.html$", re.I)
_TOTAL_PAGES_RE = re.compile(r"共\s*\d+\s*条\s*/\s*(\d+)\s*页")
_TRACKING_PREFIXES = ("utm_", "spss", "spm", "from", "isappinstalled", "share")

_BASE_URL = "https://www.ne21.com"
# (频道名, 频道ID, 子频道)；均取自首页/新闻中心真实导航与频道搜索页的分类筛选，
# 实测 list-<ID>.html 与 search.php?catid=<ID> 均返回 200。父频道搜索已包含子频道
# 文章，仍单独枚举子频道以扩大各子频道归档窗口，URL 去重后不会重复入库。
_SECTION_TREE = (
    (
        "光伏",
        725,
        (
            ("光伏头条", 756),
            ("光伏人物", 734),
            ("光伏政策", 726),
            ("光伏财经", 727),
            ("光伏数据", 728),
            ("光伏分析", 729),
            ("光伏技术", 735),
            ("光伏项目", 731),
            ("光伏动态", 1441),
            ("光伏会议", 1009),
        ),
    ),
    (
        "储能",
        1684,
        (
            ("储能要闻", 1699),
            ("储能人物", 1700),
            ("储能政策", 1701),
            ("储能评论", 1702),
            ("储能技术", 1703),
            ("储能市场", 1704),
            ("储能企业", 1705),
            ("储能项目", 1706),
            ("储能数据", 1707),
            ("储能会议", 1708),
        ),
    ),
    (
        "风电",
        1683,
        (
            ("风电头条", 1687),
            ("海上风电", 1696),
            ("风电运维", 1697),
            ("风电项目", 1692),
            ("风电政策", 1688),
            ("风电人物", 1690),
            ("风电技术", 1693),
            ("风电评论", 1694),
            ("风电财经", 1695),
            ("风电会议", 1698),
        ),
    ),
    (
        "氢能",
        1685,
        (
            ("氢能头条", 1709),
            ("氢能人物", 1710),
            ("氢能政策", 1711),
            ("氢能评论", 1712),
            ("氢能技术", 1713),
            ("氢能市场", 1714),
            ("氢能企业", 1715),
            ("氢能项目", 1716),
            ("氢能数据", 1717),
            ("氢能会议", 1718),
        ),
    ),
    (
        "充电桩/换电站",
        1424,
        (
            ("充换电政策", 2072),
            ("充换电数据", 2073),
            ("充换电产品/技术", 2074),
            ("充换电动态", 2075),
            ("充换电市场分析", 2076),
            ("充换电招投标", 2077),
            ("充换电项目", 2078),
            ("充换电活动", 2079),
        ),
    ),
    (
        "光热",
        738,
        (
            ("光热头条", 1737),
            ("光热人物", 1738),
            ("光热政策", 1739),
            ("光热财经", 1740),
            ("光热数据", 1741),
            ("光热分析", 1742),
            ("光热技术", 1743),
            ("光热项目", 1744),
            ("光热会议", 1745),
            ("光热其他", 1746),
        ),
    ),
    (
        "碳市场",
        737,
        (
            ("碳要闻", 1767),
            ("碳市场", 1768),
            ("碳政策", 1769),
            ("碳项目", 1770),
            ("碳招标", 1771),
            ("碳金融", 1772),
            ("碳标准", 1773),
            ("碳技术", 1774),
            ("碳评论", 1775),
            ("碳数据", 1776),
        ),
    ),
    (
        "智能电网",
        1173,
        (
            ("智能电网要闻", 1747),
            ("智能电网政策", 1748),
            ("智能电网项目", 1749),
            ("智能电网观点", 1750),
            ("智能电网动态", 1751),
            ("智能电网控制", 1752),
            ("智能电网招投标", 1753),
            ("智能电网技术", 1754),
            ("智能电网数据", 1755),
            ("智能电网会议", 1756),
        ),
    ),
    (
        "输配电",
        1177,
        (
            ("输配电要闻", 1757),
            ("输配电动态", 1758),
            ("输配电政策", 1759),
            ("输配电评论", 1760),
            ("输配电工程", 1761),
            ("输配电招投标", 1762),
            ("输配电技术", 1763),
            ("输配电数据", 1765),
        ),
    ),
    (
        "电池",
        1422,
        (
            ("电池要闻", 1777),
            ("电池市场", 1778),
            ("电池政策", 1779),
            ("电池评论", 1780),
            ("电池项目", 1781),
            ("电池招标", 1782),
            ("电池标准", 1783),
            ("电池技术", 1784),
            ("电池数据", 1785),
            ("电池财经", 1786),
        ),
    ),
    (
        "配套产业",
        1169,
        (
            ("综合能源服务", 2034),
            ("热泵", 2033),
            ("地热", 2039),
            ("核电", 2035),
            ("环保", 1027),
            ("火电", 2036),
            ("水电", 2037),
            ("生物质", 2038),
            ("海洋能发电", 2040),
            ("电采暖", 1686),
            ("半导体", 1172),
        ),
    ),
)


def _build_sections():
    for parent, parent_id, children in _SECTION_TREE:
        yield parent, parent_id
        yield from children


_SECTIONS = tuple(_build_sections())
_SECTION_URLS = [
    f"{_BASE_URL}/news/list-{catid}.html" for _name, catid in _SECTIONS
]
_SEARCH_PAGE_URL = f"{_BASE_URL}/news/search.php?kw=&catid={{catid}}&page={{page}}"

# ---- 列表页：站点真实列表容器 ----
LIST_ITEM_XPATH = "//li[contains(concat(' ', normalize-space(@class), ' '), ' info_list_item ')]"
LIST_LINK_XPATH = ".//a[contains(@class,'title')]/@href"
LIST_TITLE_XPATH = ".//a[contains(@class,'title')]/@title"
LIST_TITLE_TEXT_XPATH = ".//a[contains(@class,'title')]//text()"
LIST_DATE_XPATH = ".//div[contains(@class,'info_item_right_bottom_text')]//span/text()"
NEXT_PAGE_INPUT_XPATH = "//input[@id='destoon_next']/@value"
NEXT_PAGE_ANCHOR_XPATH = "//div[contains(@class,'pages')]//a[contains(text(),'下一页')]/@href"

# ---- 详情页：站点真实模板 ----
DETAIL_TITLE_XPATH = (
    "//h1[@id='title']//text()",
    "//h1[contains(@class,'title')]//text()",
    "//meta[@property='og:title']/@content",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='content']/div[@id='article']",
    "//div[@id='article']",
    "//div[@id='content']",
)
DETAIL_DATE_XPATH = (
    "//i[contains(@class,'ui-ico-time')]/text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//time/@datetime",
)
# 站点无作者字段；保留 meta 钩子，未命中写空字符串。
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
    "//*[@id='author']//text()",
)
DETAIL_SOURCE_XPATH = ("//i[contains(@class,'ui-ico-info')]/text()",)
DETAIL_SUMMARY_XPATH = ("//meta[@name='description']/@content",)

# 正文容器内需要剔除的模板/分享/推荐/评论/侧栏节点。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//header",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'relevant')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'tuijian')]",
    ".//*[contains(@class,'xgyd')]",
    ".//*[contains(@class,'statement')]",
)
_NOISE_STARTS = ("相关阅读", "相关新闻", "相关链接", "推荐阅读", "延伸阅读")

# 按叶子块级节点分段，避免正文被压平成一行。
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


def _pick_publish_time(detail_time, list_time):
    """详情页只有日期时，用列表页同一篇文章的“日期 时分”补足时间部分。"""
    detail = _normalize_date(detail_time)
    listed = _normalize_date(list_time)
    if (
        detail
        and listed
        and detail[:10] == listed[:10]
        and detail.endswith("00:00:00")
        and not listed.endswith("00:00:00")
    ):
        return listed
    return detail or listed


def _drop_boilerplate(node):
    """删除正文容器内的模板/分享/推荐/评论节点，返回同一节点。"""
    if node is None:
        return None
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    for block in node.xpath(".//p | .//div"):
        text = _clean("".join(block.xpath("./text()").getall()))
        if text and text.startswith(_NOISE_STARTS):
            root = getattr(block, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    return node


_SYNCED_SECTION_URLS = [
    'https://www.ne21.com/news/',
]

class XPathNe21ComSpider(scrapy.Spider):
    name = '114_ne21_com'
    site_id = 'ne21.com'
    site_name = '世纪新能源网'
    site_type = 'energy'
    language = 'zh-CN'
    source_title = '世纪新能源网'
    source_name = '世纪新能源网'
    source_category = '新能源'
    source_site = 'https://www.ne21.com/'
    allowed_domains = ['ne21.com']
    entry_url = 'https://www.ne21.com/'
    section_urls = _SECTION_URLS
    start_urls = [
        _SEARCH_PAGE_URL.format(catid=catid, page=1) for _name, catid in _SECTIONS
    ]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['ne21.com', '*.ne21.com'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        "RETRY_HTTP_CODES": [408, 429, 500, 502, 503, 504, 522, 524],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 单栏目分页安全上限；超限时记录截断页数，不使用全局 URL 预算。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()
        self._truncation_logged = set()
        self._login_wall_logged = set()
        self._section_total_pages = {}

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        # 每个频道从站内归档搜索第 1 页开始，逐页显式翻页。
        for name, catid in _SECTIONS:
            url = _SEARCH_PAGE_URL.format(catid=catid, page=1)
            normalized = self._normalize_url(url)
            if not normalized or normalized in self._seen_lists:
                continue
            self._seen_lists.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"section": name, "catid": catid, "page": 1},
            )

    def errback(self, failure):
        url = getattr(failure.request, "url", "")
        # 站点把第 4 页及以后 302 到 /member/login.php；robots.txt 禁止 /member/，
        # Scrapy 会在跳转后拦截，因此登录墙在这里以 errback 形式出现。
        if "/member/login.php" in url:
            self._log_login_wall(failure.request.meta, url)
            return
        self._stat_inc("ne21_request_errors")
        self.logger.warning("request failed: %s", url)

    # ---- 栏目归档列表页 ----
    def parse(self, response):
        if self._is_login_wall(response):
            self._log_login_wall(response.meta, response.url)
            return
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("ne21_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    @staticmethod
    def _is_login_wall(response):
        if "/member/login.php" in (response.url or ""):
            return True
        return any(
            "/member/login.php" in str(url)
            for url in response.meta.get("redirect_urls", [])
        )

    def _log_login_wall(self, meta, url):
        self._stat_inc("ne21_login_wall_pages")
        section = (meta or {}).get("section", "")
        if section in self._login_wall_logged:
            return
        self._login_wall_logged.add(section)
        catid = (meta or {}).get("catid", 0)
        total = self._section_total_pages.get(catid, 0)
        self.logger.warning(
            "login wall at %s (section=%s catid=%s, total_pages=%s): "
            "site requires login beyond guest pagination, stop this section",
            url,
            section,
            catid,
            total or "unknown",
        )

    def _parse_list_page(self, response):
        self._stat_inc("ne21_list_pages")
        section = response.meta.get("section", "")
        catid = response.meta.get("catid", 0)
        page = int(response.meta.get("page", 1))

        parsed = 0
        seen_hrefs = set()
        for li in response.xpath(LIST_ITEM_XPATH):
            href = _clean(li.xpath(LIST_LINK_XPATH).get())
            if not href:
                continue
            title = _clean(li.xpath(LIST_TITLE_XPATH).get()) or _clean(
                " ".join(li.xpath(LIST_TITLE_TEXT_XPATH).getall())
            )
            list_date = _clean(li.xpath(LIST_DATE_XPATH).get())
            key = (href, title)
            if key in seen_hrefs:
                continue
            seen_hrefs.add(key)
            parsed += 1
            request = self._article_request(response, href, title, list_date, section)
            if request is not None:
                yield request

        self._stat_inc("ne21_list_items", parsed)
        if parsed == 0:
            self._stat_inc("ne21_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        self._maybe_log_truncation(response, section, catid)
        next_url = self._next_page_url(response)
        if not next_url:
            return
        if next_url in self._seen_lists:
            self._stat_inc("ne21_duplicate_list_pages")
            return
        next_page = self._page_from_url(next_url)
        if next_page and next_page > self.max_pages_per_section:
            self._stat_inc("ne21_truncated_pages")
            self.logger.warning(
                "section %s (%s) truncated at page %s (max_pages_per_section=%s)",
                section,
                catid,
                self.max_pages_per_section,
                self.max_pages_per_section,
            )
            return
        self._seen_lists.add(next_url)
        yield scrapy.Request(
            next_url,
            callback=self.parse,
            errback=self.errback,
            dont_filter=True,
            meta={
                "section": section,
                "catid": catid,
                "page": next_page or page + 1,
            },
        )

    def _maybe_log_truncation(self, response, section, catid):
        match = _TOTAL_PAGES_RE.search(response.text or "")
        if match:
            with contextlib.suppress(TypeError, ValueError):
                self._section_total_pages[int(catid)] = int(match.group(1))
        if catid in self._truncation_logged or not match:
            return
        total_pages = int(match.group(1))
        if total_pages > self.max_pages_per_section:
            self._truncation_logged.add(catid)
            self._stat_inc("ne21_sections_truncated")
            self._stat_inc("ne21_total_pages_available", total_pages)
            self.logger.warning(
                "section %s (%s) has %s pages, capped at %s; remaining pages skipped",
                section,
                catid,
                total_pages,
                self.max_pages_per_section,
            )

    def _article_request(self, response, href, title, list_date, section):
        url = self._normalize_url(urljoin(response.url, href))
        if not url or not self._is_same_site(url):
            self._stat_inc("ne21_non_site_links")
            return None
        if not _ARTICLE_RE.search(urlparse(url).path):
            self._stat_inc("ne21_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("ne21_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            meta={
                "list_title": title,
                "list_date": list_date,
                "section": section,
            },
        )

    def _next_page_url(self, response):
        href = _clean(response.xpath(NEXT_PAGE_INPUT_XPATH).get())
        if not href:
            href = _clean(response.xpath(NEXT_PAGE_ANCHOR_XPATH).get())
        if not href:
            return ""
        return self._normalize_url(urljoin(response.url, href))

    @staticmethod
    def _page_from_url(url):
        for key, value in parse_qsl(urlparse(url).query, keep_blank_values=True):
            if key == "page":
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return 0
        return 0

    def _normalize_url(self, url):
        if not url:
            return ""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        netloc = host
        if parsed.port:
            netloc = f"{host}:{parsed.port}"
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        return urlunparse(
            (parsed.scheme, netloc, path, "", urlencode(query, doseq=True), "")
        )

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        return any(
            host == d.lower().removeprefix("www.")
            or host.endswith("." + d.lower().removeprefix("www."))
            for d in self.allowed_domains
        )

    # ---- 文章详情页 ----
    def parse_detail(self, response):
        try:
            item = self._build_item(response)
        except Exception:
            self._stat_inc("ne21_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)
            return
        if item is not None:
            yield item

    def _build_item(self, response):
        self._stat_inc("ne21_detail_pages")
        title = _clean(_first_text(response, DETAIL_TITLE_XPATH)) or _clean(
            response.meta.get("list_title")
        )
        if not title:
            title = _clean(response.xpath("//title/text()").get())
            title = re.split(r"[_\-|]", title, maxsplit=1)[0].strip()
        if not title:
            self._stat_inc("ne21_detail_dropped_no_title")
            self.logger.warning("no title: %s", response.url)
            return None

        content_node = self._extract_content_node(response)
        _drop_boilerplate(content_node)
        content = _block_text(content_node)
        if len(content) < self.min_content_length:
            self._stat_inc("ne21_detail_dropped_short")
            self.logger.warning(
                "content too short (%s chars), dropped: %s", len(content), response.url
            )
            return None

        content_html = content_node.get() or ""
        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)

        detail_date = _first_text(response, DETAIL_DATE_XPATH)
        publish_time = _pick_publish_time(detail_date, response.meta.get("list_date"))
        if not publish_time:
            self._stat_inc("ne21_detail_missing_publish_time")
            self.logger.warning("no publish time: %s", response.url)

        author = _clean(_first_text(response, DETAIL_AUTHOR_XPATH))
        source = _clean(_first_text(response, DETAIL_SOURCE_XPATH)) or self.source_name
        summary = _clean(_first_text(response, DETAIL_SUMMARY_XPATH)) or content[:400]
        section = response.meta.get("section") or self.source_category

        return {
            "title": title[:300],
            "url": response.url,
            "content": content,
            "content_md": content_md,
            "summary": summary,
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": publish_time,
            "author": author,
            "source": source,
            "source_site": self.source_site,
            "source_category": section,
            "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
        }

    @staticmethod
    def _extract_content_node(response):
        """命中站点真实正文容器即返回，不做“最长文本节点”宽泛兜底。"""
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    def _stat_inc(self, key, value=1):
        with contextlib.suppress(Exception):
            self.crawler.stats.inc_value(f"spider/{self.name}/{key}", value)
