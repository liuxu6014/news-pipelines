"""'pipesurveyinternational.com'（'管道检测新技术有关专业网站'）独立 XPath 爬虫。

站点：'https://pipesurveyinternational.com/'

已按线上页面探测确认真实结构（2026-12 探测，IPv4 抓取，快照保存于
``run_state/probe/148_pipesurveyinternational_com/``）：

- 双语站点各有一个新闻/公告栏目：英文 ``/en/news/`` 与西语
  ``/es/noticias/``（导航真实链接）。``/en/sitemap_index.xml`` 仅含
  ``page-sitemap.xml`` 与 ``attachment-sitemap.xml``，没有 post-sitemap，
  即站点不存在逐篇文章页。
- 两个新闻栏目都不是文章列表页，而是把历年新闻按年份
  （``<p><strong>2020</strong></p>``）直接写在页面正文里的单页；
  页面没有分页控件（无 ``?page=N`` / ``rel=next`` / pagination 容器）。
  因此栏目页本身就是正文页，脚本将其作为一条稿件产出。
- 真实正文容器是 ``div#primary > main#main > article``；``<article>``
  内只有 ``<header><h1>News</h1></header>`` 与新闻段落，
  ``div.service__grid``（Our solutions）在 ``#primary`` 之外，不会混入正文。
- 站点没有作者/署名节点（无 byline、无 ``meta[name=author]``），
  因此 ``author`` 统一写空字符串，不编造。
- 站点没有 ``article:published_time``；唯一可用的真实时间是
  ``meta[property='article:modified_time']``（2020-06-26T12:46:50+00:00），
  作为 ``publish_time`` 的最优兜底；若出现 ``published_time`` 则优先使用。
- 新闻页正文内没有 ``<img>``，``images`` 按真实结构为空，不抓 og:image
  这类分享图/站点截图。

兼容性说明：若站点日后新增 ``/en/news/<slug>/`` 或
``/es/noticias/<slug>/`` 文章页，脚本会通过 ``#primary`` 内的真实链接
自动发现并按详情页解析；当前无此类页面时，直接把栏目页正文作为稿件产出。
分页解析显式实现（分页容器 / rel=next / ``?page=N``），当前站点无分页，
故不会额外抓取。

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy、lxml（Scrapy 自带）与
``app.html_markdown``，不继承任何项目级通用爬虫基类。解析全部通过
``response.xpath(...)`` 完成。
"""

import re
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SITE = "https://pipesurveyinternational.com"
_SITE_ROOT = _SITE + "/"
_EN_NEWS_URL = _SITE + "/en/news/"
_ES_NEWS_URL = _SITE + "/es/noticias/"

_SPACE_RE = re.compile(r"\s+")

# ---- URL 规则（基于真实站点结构）----
# 双语站点各有一个新闻栏目；当前均无逐篇文章页，仅预留 /<栏目>/<slug>/ 形态。
_DETAIL_PATH_RE = re.compile(r"^/(?:en/news|es/noticias)/[^/]+/?$")
_SECTION_PATHS = ("/en/news", "/es/noticias")
# 跟踪参数：去掉 utm_ / spss 等，但保留 page 等有效查询参数。
_TRACKING_PARAM_RE = re.compile(
    r"^(?:utm_|spss|gclid|fbclid|yclid|mc_cid|mc_eid|_ga|_gl|pk_campaign|pk_kwd)",
    re.I,
)
# 分页 URL 形态：<栏目>/page/2/ 或 <栏目>?page=2。
_PAGE_QUERY_KEYS = frozenset({"page", "paged", "p", "start", "offset"})

# ---- 站点真实选择器 ----
# 列表/详情链接：只在正文区域 #primary 内发现，避免导航/页脚污染。
_LINK_REGION_XPATHS = (
    "//div[@id='primary']",
    "//main[@id='main']",
)

# 正文容器：精确命中即用，不做"最长候选"猜测。
_CONTENT_XPATHS = (
    "//div[@id='primary']//article[1]",
    "//main[@id='main']//article[1]",
    "//div[@id='primary']//main[1]",
    "//main[@id='main'][1]",
)

_TITLE_XPATHS = (
    "//div[@id='primary']//article[1]/header/h1[1]//text()",
    "//main[@id='main']//article[1]//h1[1]//text()",
    "//div[@id='primary']//h1[1]//text()",
    "//main[@id='main']//h1[1]//text()",
    "//meta[@property='og:title']/@content",
)

# 作者：站点专属优先；没有就空字符串，不编造。
_AUTHOR_XPATHS = (
    "//div[@id='primary']//*[contains(@class,'author')]//text()",
    "//main[@id='main']//*[contains(@class,'author')]//text()",
    "//div[@id='primary']//*[contains(@class,'byline')]//text()",
    "//meta[@name='author']/@content",
    "//meta[@property='article:author']/@content",
)

# 时间：站点专属 meta 优先，再通用 meta/time。
_DATE_XPATHS = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@property='article:modified_time']/@content",
    "//meta[@property='og:updated_time']/@content",
    "//meta[@name='date']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@name='pubdate']/@content",
    "//time/@datetime",
)

# 分页：只在正文区域内找分页控件，避免把顶部导航当成翻页。
_PAGINATION_XPATHS = (
    "//div[@id='primary']//*[contains(@class,'pagination')]//a[@href]/@href",
    "//div[@id='primary']//*[contains(@class,'pager')]//a[@href]/@href",
    "//div[@id='primary']//a[@rel='next']/@href",
    "//link[@rel='next']/@href",
)

# 正文内需要剔除的模板区块。
_DROP_TAG_XPATH = (
    ".//nav|.//aside|.//footer|.//form|.//header|"
    ".//script|.//style|.//noscript|.//iframe"
)
_BOILERPLATE_CLASS_RE = re.compile(
    r"(?:advert|related|recommend|share|comment|sidebar|promo|cookie|subscribe|social|breadcrumb)",
    re.I,
)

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
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
# "26 June 2020" / "June 26, 2020"
_DMY_RE = re.compile(rf"\b(\d{{1,2}})\s+({_MONTH_ALT})\.?,?\s+(\d{{4}})\b", re.I)
_MDY_RE = re.compile(rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})\b", re.I)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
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


def _node_html(node):
    if node is None:
        return ""
    return node.get() or ""


def _joined_text(response, xpaths):
    """拼接一组 XPath 命中的全部文本节点，避免只取首节点而截断。"""
    for xpath in xpaths:
        text = _clean(" ".join(response.xpath(xpath).getall()))
        if text:
            return text
    return ""


def _normalize_url(url, strip_trailing=True):
    """规范化 URL：统一 scheme/host、折叠重复斜杠、去 fragment 与跟踪参数。

    ``strip_trailing=True`` 用于入队/去重，把 ``/x/`` 与 ``/x`` 视为同一资源；
    产出字段时传 ``False``，保留站点 301 后的规范尾斜杠。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if strip_trailing and path != "/":
        path = path.rstrip("/")
    query = ""
    if parts.query:
        kept = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if not _TRACKING_PARAM_RE.match(key)
        ]
        if kept:
            kept.sort()
            query = "?" + urlencode(kept)
    return f"{parts.scheme.lower() or 'https'}://{host}{path}{query}"


def _absolute_url(href, base_url):
    return _normalize_url(urljoin(base_url or _SITE_ROOT, str(href or "").strip()))


def _is_detail_path(path):
    normalized = re.sub(r"/{2,}", "/", path or "/")
    if normalized.rstrip("/") in _SECTION_PATHS:
        return False
    return bool(_DETAIL_PATH_RE.match(normalized))


def _is_pagination_url(url, current_url):
    """只接受"同栏目"的分页 URL：同路径 + page 查询参数，或 <栏目>/page/N/。"""
    parts = urlsplit(url)
    current = urlsplit(current_url)
    if not parts.hostname or not current.hostname:
        return False
    if parts.hostname.lower().removeprefix("www.") != current.hostname.lower().removeprefix("www."):
        return False
    path = parts.path.rstrip("/")
    current_path = current.path.rstrip("/")
    if path == current_path:
        keys = {key.lower() for key, _ in parse_qsl(parts.query, keep_blank_values=True)}
        return bool(keys & _PAGE_QUERY_KEYS)
    pager_prefix = current_path + "/page/"
    if path.startswith(pager_prefix):
        return path[len(pager_prefix):].isdigit()
    return False


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    # ISO 8601（含 +00:00 / Z）优先，保留到秒。
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
        return parsed.strftime("%Y-%m-%d %H:%M:%S")

    match = _DMY_RE.search(text)
    if match:
        day, month, year = int(match.group(1)), _MONTHS[match.group(2).lower()], int(match.group(3))
        try:
            return datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            pass
    match = _MDY_RE.search(text)
    if match:
        month, day, year = _MONTHS[match.group(1).lower()], int(match.group(2)), int(match.group(3))
        try:
            return datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            pass
    match = _DATE_RE.search(text)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        hour = int(match.group(4) or 0)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
        try:
            return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
    return ""


_SYNCED_SECTION_URLS = [
    'http://www.pipesurveyinternational.com/en/news/',
]

class XPathPipesurveyinternationalComSpider(scrapy.Spider):
    name = '148_pipesurveyinternational_com'
    site_id = 'pipesurveyinternational.com'
    site_name = '管道测量国际'
    site_type = 'inspect'
    language = 'en'
    source_title = 'pipesurveyinternational.com'
    source_name = 'pipesurveyinternational.com'
    source_category = '管道检测新技术有关专业网站'
    source_site = 'https://pipesurveyinternational.com/'
    allowed_domains = ['pipesurveyinternational.com']
    entry_url = 'https://pipesurveyinternational.com/en/'
    section_urls = [_EN_NEWS_URL, _ES_NEWS_URL]
    start_urls = [_EN_NEWS_URL, _ES_NEWS_URL]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['pipesurveyinternational.com', '*.pipesurveyinternational.com'],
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

    # 分页安全上限（当前站点无分页）；只限制栏目/分页，不设文章 URL 预算。
    max_section_pages = 200
    min_content_chars = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._section_seen = set()
        self._article_seen = set()
        self._section_truncated_logged = False

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            normalized = _normalize_url(url)
            if not normalized or normalized in self._section_seen:
                continue
            self._section_seen.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self.on_error,
                dont_filter=True,
            )

    def on_error(self, failure):
        self._stat_inc('request_errors')
        request = getattr(failure, 'request', None)
        self.logger.warning("request failed: %s (%s)", getattr(request, 'url', ''), failure.value)

    def _stat_inc(self, key, value=1):
        crawler = getattr(self, 'crawler', None)
        stats = getattr(crawler, 'stats', None)
        if stats is not None:
            stats.inc_value(f"148_pipesurveyinternational_com/{key}", value)

    # ---------- 栏目页 / 单页正文 ----------

    def parse(self, response):
        try:
            self._stat_inc('section_pages')
            detail_links = list(self._iter_detail_links(response))
            if detail_links:
                for url, title in detail_links:
                    if url in self._article_seen:
                        self._stat_inc('article_url_duplicates')
                        continue
                    self._article_seen.add(url)
                    self._stat_inc('article_urls')
                    yield scrapy.Request(
                        url,
                        callback=self.parse_detail,
                        errback=self.on_error,
                        meta={"list_title": title},
                    )
            else:
                # 当前站点 /en/news/ 自身就是正文页，没有逐篇详情 URL。
                item = self._build_item(response)
                if item is not None:
                    yield item
            yield from self._pagination_requests(response)
        except Exception:
            self._stat_inc('section_errors')
            self.logger.exception("parse failed: %s", response.url)

    def _iter_detail_links(self, response):
        anchors = []
        for region in _LINK_REGION_XPATHS:
            roots = response.xpath(region)
            for root in roots:
                anchors.extend(root.xpath(".//a[@href]"))
            if anchors:
                break
        seen = set()
        for anchor in anchors:
            href = anchor.xpath("./@href").get() or ""
            url = _absolute_url(href, response.url)
            if not url or url in seen:
                continue
            parts = urlsplit(url)
            if not self._same_host(parts.hostname):
                continue
            if not _is_detail_path(parts.path):
                continue
            seen.add(url)
            yield url, _node_text(anchor)

    def _pagination_requests(self, response):
        current = _normalize_url(response.url)
        seen = set()
        for xpath in _PAGINATION_XPATHS:
            for href in response.xpath(xpath).getall():
                url = _absolute_url(href, response.url)
                if not url or url == current or url in seen or url in self._section_seen:
                    continue
                if not self._same_host(urlsplit(url).hostname):
                    continue
                if not _is_pagination_url(url, response.url):
                    continue
                if len(self._section_seen) >= self.max_section_pages:
                    self._stat_inc('section_pages_truncated')
                    if not self._section_truncated_logged:
                        self._section_truncated_logged = True
                        self.logger.warning(
                            "section pagination truncated at %s pages: %s",
                            self.max_section_pages,
                            response.url,
                        )
                    return
                seen.add(url)
                self._section_seen.add(url)
                self._stat_inc('pagination_urls')
                yield scrapy.Request(
                    url,
                    callback=self.parse,
                    errback=self.on_error,
                )

    # ---------- 详情页 ----------

    def parse_detail(self, response):
        url = _normalize_url(response.url)
        try:
            self._stat_inc('detail_pages')
            item = self._build_item(response, fallback_title=response.meta.get("list_title"))
            if item is not None:
                yield item
        except Exception:
            self._stat_inc('detail_errors')
            self.logger.exception("parse_detail failed: %s", url)

    def _build_item(self, response, fallback_title=""):
        # response.url 是跟随 301 后的规范地址，保留站点尾斜杠供入库使用。
        url = _normalize_url(response.url, strip_trailing=False)
        title = self._extract_title(response) or _clean(fallback_title)
        if not title:
            self._stat_inc('detail_dropped_no_title')
            self.logger.info("drop page without title: %s", url)
            return None

        content_html = self._extract_content_html(response)
        if not content_html:
            self._stat_inc('detail_missing_container')
            self.logger.warning("content container not found: %s", url)
            return None

        content = html_plain_text(content_html)
        if len(content) < self.min_content_chars:
            self._stat_inc('detail_dropped_short_content')
            self.logger.info("drop short content (%s chars): %s", len(content), url)
            return None

        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)
        self._stat_inc('detail_items')
        domain = (urlsplit(url).hostname or 'pipesurveyinternational.com').lower().removeprefix('www.')
        return {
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
            'domain': domain,
        }

    def _extract_title(self, response):
        return _joined_text(response, _TITLE_XPATHS)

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

        # 标题、模板区块、推荐/评论/社交等无关内容在转正文前剔除。
        for element in doc.xpath(".//h1"):
            self._drop_element(element)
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
        byline = _joined_text(response, _AUTHOR_XPATHS)
        if byline:
            return byline[:200]
        return ""

    def _extract_publish_time(self, response):
        for xpath in _DATE_XPATHS:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    def _same_host(self, host):
        host = (host or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def closed(self, reason):
        self.logger.info(
            "148_pipesurveyinternational_com closed (%s): section_seen=%d article_seen=%d",
            reason,
            len(self._section_seen),
            len(self._article_seen),
        )
