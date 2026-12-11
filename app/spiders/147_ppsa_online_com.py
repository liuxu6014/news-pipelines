"""'ppsa-online.com'（'管道检测新技术有关专业网站'）独立 XPath 爬虫。

站点：'https://www.ppsa-online.com/'

已按线上页面探测确认真实结构（2026-12 探测，快照保存于
``run_state/probe/147_ppsa_online_com/``）：

- 新闻栏目只有一个：``/newsletter``。该页展示最新一期（页面
  ``<h2 class='yellow-title'>Issue - October 2026</h2>``）的文章列表，
  并在下方 ``ul.list-unstyled`` / ``#older-issues`` 中列出全部历史期号。
- 期号归档 URL 形如 ``/newsletter/2026-05``，每期页面同样用
  ``ul.newsletter-contents > li > a`` 列出本期文章。
- 最新一期的列表链接是 ``newsletter/<序号>_<slug>``（不带月份），
  历史期号页面的链接是 ``newsletter/<YYYY-MM>/<序号>_<slug>``；两者
  都能访问，脚本统一规范化为带月份的
  ``/newsletter/<YYYY-MM>/<序号>_<slug>`` 作为唯一文章 URL。
- 详情页真实正文容器是 ``div.newsletter-article``，标题是其中的
  ``h1``；署名是其中的 ``h2``（形如 ``By Neil Mackay, STATS Group``
  或 ``Authors: A, B``）；正文图片是容器内 ``img.img-responsive-newsletter``，
  页面使用 ``<base href='/'>``，相对图片/链接需按站点根解析。
- 站点没有逐篇发布时间，只有期号月份（如 ``Issue - May 2026``）。
  因此 ``publish_time`` 统一写成该月 1 日 ``YYYY-MM-01``，不编造具体日/时。
- 站点没有数字分页（``?page=2`` 返回与首页相同内容），"分页"即历史
  期号归档；脚本显式枚举并抓取每个期号页，再抓取该期全部文章。

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy、lxml（Scrapy 自带）与
``app.html_markdown``，不继承任何项目级通用爬虫基类。解析全部通过
``response.xpath(...)`` 完成。
"""

import re
from urllib.parse import urljoin, urlsplit

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SITE = "https://www.ppsa-online.com"
_SITE_ROOT = _SITE + "/"
_NEWSLETTER_URL = _SITE + "/newsletter"

_SPACE_RE = re.compile(r"\s+")
_ISSUE_PATH_RE = re.compile(r"^/newsletter/(\d{4})-(\d{2})$")
_ARTICLE_PATH_RE = re.compile(r"^/newsletter/(?:(\d{4})-(\d{2})/)?([^/]+)_(.+)$")
_ISSUE_FROM_URL_RE = re.compile(r"/newsletter/(\d{4})-(\d{2})(?:/|$)")

_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
_MONTH_NAME_RE = re.compile(
    r"\b(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\s+(\d{4})\b",
    re.I,
)

# 列表页真实结构：最新期与历史期号页都用同一容器。
_ARTICLE_LINK_XPATH = (
    "//ul[contains(concat(' ', normalize-space(@class), ' '), ' newsletter-contents ')]"
    "/li/a[@href]"
)

# 详情页真实正文容器（精确 class，命中即使用；不做"最长候选"猜测）。
_CONTENT_XPATHS = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' newsletter-article ')]",
    "//div[contains(@class,'newsletter-article')]",
)

# 标题：正文容器内的第一个 h1。
_TITLE_XPATHS = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' newsletter-article ')]"
    "/h1[1]//text()",
    "//div[contains(@class,'newsletter-article')]/h1[1]//text()",
)

# 站点期号标题："Issue - May 2026"。
_ISSUE_TITLE_XPATHS = ("//h2[contains(@class,'yellow-title')]//text()",)

_BYLINE_RE = re.compile(
    r"^\s*(?:by|authors?|words\s+by|written\s+by)\b[\s:：\-–—]*",
    re.I,
)

# 正文内需要剔除的装饰/推荐/广告区块 class 关键词。
_BOILERPLATE_CLASS_RE = re.compile(
    r"(?:advert|related|recommend|share|comment|sidebar|promo|cookie|subscribe|social|breadcrumb)",
    re.I,
)

_DROP_TAG_XPATH = ".//nav|.//aside|.//footer|.//form|.//script|.//style|.//noscript"


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _node_html(node):
    if node is None:
        return ""
    return node.get() or ""


def _joined_text(response, xpaths):
    """把一组 XPath 命中的全部文本节点拼接后返回（避免只取第一个节点而截断）。"""
    for xpath in xpaths:
        text = _clean(" ".join(response.xpath(xpath).getall()))
        if text:
            return text
    return ""


def _normalize_url(url):
    """规范化 URL：去掉 fragment、查询串与末尾斜杠，统一小写 scheme/host。"""
    text = str(url or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if path != "/":
        path = path.rstrip("/")
    return f"{parts.scheme.lower()}://{host}{path}"


def _absolute_url(href):
    """页面声明 ``<base href='/'>``，所有相对链接都按站点根解析。"""
    return _normalize_url(urljoin(_SITE_ROOT, str(href or "").strip()))


def _canonical_issue_url(href):
    absolute = _absolute_url(href)
    if not absolute:
        return ""
    parts = urlsplit(absolute)
    match = _ISSUE_PATH_RE.match(parts.path)
    if not match:
        return ""
    return f"{parts.scheme}://{parts.netloc}/newsletter/{match.group(1)}-{match.group(2)}"


def _canonical_article_url(href, issue_month=""):
    absolute = _absolute_url(href)
    if not absolute:
        return ""
    parts = urlsplit(absolute)
    match = _ARTICLE_PATH_RE.match(parts.path)
    if not match:
        return ""
    year, month, number, slug = match.groups()
    if not (year and month):
        if not issue_month:
            # 拿不到期号月份时退回站点可访问的不带月份 URL。
            return absolute
        year, month = issue_month.split("-", 1)
    return f"{parts.scheme}://{parts.netloc}/newsletter/{year}-{month}/{number}_{slug}"


def _issue_month_from_text(text):
    match = _MONTH_NAME_RE.search(_clean(text))
    if not match:
        return ""
    month = _MONTHS[match.group(1).lower()]
    return f"{int(match.group(2)):04d}-{month:02d}"


def _issue_month_from_response(response):
    for xpath in _ISSUE_TITLE_XPATHS:
        month = _issue_month_from_text(" ".join(response.xpath(xpath).getall()))
        if month:
            return month
    return ""


def _issue_month_from_url(url):
    match = _ISSUE_FROM_URL_RE.search(urlsplit(url).path)
    if not match:
        return ""
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return ""
    return f"{int(match.group(1)):04d}-{month:02d}"


def _month_to_publish_date(month):
    match = re.match(r"^(\d{4})-(\d{2})$", month or "")
    if not match:
        return ""
    year, number = int(match.group(1)), int(match.group(2))
    if not 1 <= number <= 12:
        return ""
    # 站点只公开期号月份，具体日/时不清，统一记为该月 1 日。
    return f"{year:04d}-{number:02d}-01"


_SYNCED_SECTION_URLS = [
    'https://www.ppsa-online.com/buyers-guide',
    'https://www.ppsa-online.com/conference',
    'https://www.ppsa-online.com/webinar',
    'https://www.ppsa-online.com/papers',
    'https://www.ppsa-online.com/ypp',
    'https://www.ppsa-online.com/golf',
    'https://www.ppsa-online.com/calendar',
    'https://www.ppsa-online.com/joining-ppsa',
    'https://www.ppsa-online.com/publications',
    'https://www.ppsa-online.com/case-studies',
    'https://www.ppsa-online.com/terminology',
    'https://www.ppsa-online.com/buyers-guide/pig-mand_Mandrel-Pigs',
    'https://www.ppsa-online.com/buyers-guide/pig-sphere_Spheres',
    'https://www.ppsa-online.com/buyers-guide/pig-foam_Foam-Pigs',
    'https://www.ppsa-online.com/buyers-guide/pig-hyp_Hyperbaric-Spheres',
    'https://www.ppsa-online.com/buyers-guide/pig-cast_Solid-Cast-Pigs',
    'https://www.ppsa-online.com/buyers-guide/comp-trapbarrel_Pig-Trap-barrel',
    'https://www.ppsa-online.com/buyers-guide/comp-stees_Sphere-Flow-Tees',
    'https://www.ppsa-online.com/buyers-guide/comp-traps_Pig-Sphere-Traps',
    'https://www.ppsa-online.com/buyers-guide/comp-valves_Pig-Valves',
    'https://www.ppsa-online.com/buyers-guide/comp-div_Diverters',
    'https://www.ppsa-online.com/buyers-guide/comp-conv_Convergers-Wyes',
    'https://www.ppsa-online.com/buyers-guide/comp-slift_Sphere-Lifters',
    'https://www.ppsa-online.com/buyers-guide/serv-test_Testing',
    'https://www.ppsa-online.com/buyers-guide/serv-cleangen_Cleaning-General',
    'https://www.ppsa-online.com/buyers-guide/serv-decom_Decommissioning',
    'https://www.ppsa-online.com/buyers-guide/serv-dry_Drying',
    'https://www.ppsa-online.com/buyers-guide/serv-hottap_Hot-Tapping',
    'https://www.ppsa-online.com/buyers-guide/serv-comm_Commissioning',
    'https://www.ppsa-online.com/buyers-guide/serv-gel_Gel-Pigging',
    'https://www.ppsa-online.com/buyers-guide/serv-rep_Pipeline-Repair',
]

class XPathPpsaOnlineComSpider(scrapy.Spider):
    name = '147_ppsa_online_com'
    site_id = 'ppsa-online.com'
    site_name = '清管产品与服务协会'
    site_type = 'inspect'
    language = 'en'
    source_title = 'ppsa-online.com'
    source_name = 'ppsa-online.com'
    source_category = '管道检测新技术有关专业网站'
    source_site = 'https://www.ppsa-online.com/'
    allowed_domains = ['ppsa-online.com']
    entry_url = 'https://www.ppsa-online.com/'
    section_urls = [_NEWSLETTER_URL]
    start_urls = [_NEWSLETTER_URL]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['ppsa-online.com', '*.ppsa-online.com'],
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

    # 历史期号归档上限（当前约 70 余期），记录截断数，不用全局 URL 预算。
    max_issue_pages = 200
    min_content_chars = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._list_seen = set()
        self._issue_seen = set()
        self._article_seen = set()
        self._issue_truncated_logged = False

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            normalized = _normalize_url(url)
            if normalized in self._list_seen:
                continue
            self._list_seen.add(normalized)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"issue_month": ""},
                dont_filter=True,
            )

    def on_error(self, failure):
        self._stat_inc("request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    def _stat_inc(self, key, value=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, value)

    # ---------- 列表页 / 期号页 ----------

    def parse_list(self, response):
        try:
            self._stat_inc("list_pages")
            issue_month = _issue_month_from_response(response)
            yield from self._parse_listing(response, issue_month)
        except Exception:
            self._stat_inc("list_errors")
            self.logger.exception("parse_list failed: %s", response.url)

    def parse_issue(self, response):
        try:
            self._stat_inc("issue_pages")
            issue_month = response.meta.get("issue_month") or _issue_month_from_response(response)
            if not issue_month:
                issue_month = _issue_month_from_url(response.url)
            yield from self._parse_listing(response, issue_month)
        except Exception:
            self._stat_inc("issue_errors")
            self.logger.exception("parse_issue failed: %s", response.url)

    def _parse_listing(self, response, issue_month):
        seen_hrefs = set()
        for anchor in response.xpath(_ARTICLE_LINK_XPATH):
            href = anchor.xpath("./@href").get() or ""
            if not href or href in seen_hrefs:
                continue
            seen_hrefs.add(href)
            title = _node_text(anchor)
            url = _canonical_article_url(href, issue_month)
            if not url:
                continue
            if url in self._article_seen:
                self._stat_inc("article_url_duplicates")
                continue
            self._article_seen.add(url)
            self._stat_inc("article_urls")
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self.on_error,
                meta={"list_title": title, "issue_month": issue_month},
            )

        yield from self._issue_requests(response)

    def _issue_requests(self, response):
        current = _normalize_url(response.url)
        for href in response.xpath("//a[@href]/@href").getall():
            issue_url = _canonical_issue_url(href)
            if not issue_url or issue_url == current or issue_url in self._issue_seen:
                continue
            if len(self._issue_seen) >= self.max_issue_pages:
                self._stat_inc("issue_pages_truncated")
                if not self._issue_truncated_logged:
                    self._issue_truncated_logged = True
                    self.logger.warning(
                        "issue archive truncated at %s pages: %s",
                        self.max_issue_pages,
                        response.url,
                    )
                return
            self._issue_seen.add(issue_url)
            self._stat_inc("issue_urls")
            yield scrapy.Request(
                issue_url,
                callback=self.parse_issue,
                errback=self.on_error,
                meta={"issue_month": _issue_month_from_url(issue_url)},
            )

    # ---------- 详情页 ----------

    def parse_detail(self, response):
        url = _normalize_url(response.meta.get("url") or response.url)
        try:
            title = _joined_text(response, _TITLE_XPATHS)
            if not title:
                title = _clean(response.meta.get("list_title"))
            if not title:
                self._stat_inc("detail_dropped_no_title")
                self.logger.info("drop article without title: %s", url)
                return

            content_html = self._extract_content_html(response)
            if not content_html:
                self._stat_inc("detail_missing_container")
                self.logger.warning("newsletter-article container not found: %s", url)
                return

            content = html_plain_text(content_html)
            if len(content) < self.min_content_chars:
                self._stat_inc("detail_dropped_short_content")
                self.logger.info("drop short content (%s chars): %s", len(content), url)
                return

            # 页面使用 <base href='/'>，相对图片/链接按站点根解析。
            base_url = _SITE_ROOT
            content_md = html_to_markdown(content_html, base_url)
            images = html_images(content_html, base_url)
            self._stat_inc("detail_items")
            yield {
                'title': title[:300],
                'url': url,
                'content': content,
                'content_md': content_md,
                'summary': content[:400],
                'images': images,
                'image_url': images[0] if images else '',
                'publish_time': self._extract_publish_time(response),
                'author': self._extract_author(response),
                'source': self.source_name,
                'source_site': self.source_site,
                'source_category': self.source_category,
                'domain': (urlsplit(url).hostname or 'ppsa-online.com').lower().removeprefix('www.'),
            }
        except Exception:
            self._stat_inc("detail_errors")
            self.logger.exception("parse_detail failed: %s", url)

    def _extract_content_html(self, response):
        node = None
        for xpath in _CONTENT_XPATHS:
            found = response.xpath(xpath)
            if found:
                node = found[0]
                break
        if node is None:
            return ""
        raw_html = _node_html(node)
        if not raw_html:
            return ""
        try:
            doc = lxml_html.fromstring(raw_html)
        except (etree.ParserError, ValueError):
            return raw_html

        # 标题与署名单独入库，正文中移除，避免重复。
        for element in doc.xpath(".//h1"):
            self._drop_element(element)
        headings = doc.xpath(".//h2")
        if headings and _BYLINE_RE.match(_clean(" ".join(headings[0].itertext()))):
            self._drop_element(headings[0])

        for element in doc.xpath(_DROP_TAG_XPATH):
            self._drop_element(element)
        for element in list(doc.xpath(".//*[@class]")):
            if _BOILERPLATE_CLASS_RE.search(element.get("class") or ""):
                self._drop_element(element)

        return lxml_html.tostring(doc, encoding="unicode")

    @staticmethod
    def _drop_element(element):
        parent = element.getparent()
        if parent is not None:
            parent.remove(element)

    def _extract_author(self, response):
        byline = _joined_text(
            response,
            ("//div[contains(@class,'newsletter-article')]//h2[1]//text()",),
        )
        if byline:
            match = _BYLINE_RE.match(byline)
            if match:
                author = byline[match.end():].strip(" :-–—")
                if author:
                    return author[:200]
        for xpath in (
            "//meta[@name='author']/@content",
            "//meta[@property='article:author']/@content",
        ):
            value = _clean(response.xpath(xpath).get() or "")
            if value:
                return value[:200]
        return ""

    def _extract_publish_time(self, response):
        month = _issue_month_from_response(response) or _issue_month_from_url(response.url)
        return _month_to_publish_date(month)

    def closed(self, reason):
        self.logger.info(
            "147_ppsa_online_com closed (%s): list_seen=%d issue_seen=%d article_seen=%d",
            reason,
            len(self._list_seen),
            len(self._issue_seen),
            len(self._article_seen),
        )
