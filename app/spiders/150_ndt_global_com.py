"""'NDT Global'（'管道检测新技术有关专业网站'）独立爬虫 —— sitemap + 栏目列表双通道。

站点：'https://www.ndt-global.com/'

抓取通道（两条通道互相补全，统一去重）：
1. ``sitemap.xml``：sitemap index -> 子 sitemap -> 全部详情 URL。站点当前只有一个
   子 sitemap（``/sitemap/sitemap-0.xml``），脚本按索引递归处理，并设置子 sitemap
   数量上限，超限记录截断统计。
2. 栏目列表页：``/resources/<section>/`` 使用 ``section.resources-listing`` 内的
   ``a.card`` 卡片链接；当前页面没有服务端分页器，但脚本仍显式处理 ``rel=next``
   / ``aria-label=next`` 分页链接，便于站点后续增加分页。

站点真实结构（已按线上页面探测确认）：
- 详情页是 Gatsby 服务端渲染 HTML，正文容器按资源类型不同：
  * blog / news: ``section.article-content-module``
  * case-study: 多个 ``section.primary-content-module``（The Challenge / Solution / Results）
  * white-paper / flyer: ``section.download-module`` 内 ``div.download-description``
  * event: ``section.event-details`` 内 ``div.about-the-event``
- 标题为详情页 ``h1``（hero 区域）。
- 时间：blog 的 JSON-LD ``datePublished`` 优先；event 为 hero/event-details 内
  ``time@datetime``；news 正文首段带 ``September 29, 2026 —`` 形式的日期行。
  case-study / white-paper 页面没有可见日期，留空，不编造。
- 正文中的 ``span.glossary-term-autolink-popover`` 是术语悬浮定义，不属于正文，
  解析前剔除；正文图片为 contentful 图片，保留原始地址。
- 站点没有个人署名 byline，JSON-LD ``author`` 是 Organization（NDT Global 自身），
  作者字段留空，不编造。

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 Python 标准库，不继承任何项目级
通用爬虫基类。
"""

import copy
import html
import json
import re
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import scrapy
from lxml import etree
from scrapy import Selector

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_ENTRY_URL = "https://www.ndt-global.com/"
_SITEMAP_URLS = ["https://www.ndt-global.com/sitemap.xml"]

# 站点真实存在的栏目列表页（资源中心 + 各资源类型），同时用于 section_urls / start_urls。
_SECTION_URLS = (
    "https://www.ndt-global.com/resources/",
    "https://www.ndt-global.com/resources/blogs/",
    "https://www.ndt-global.com/resources/news/",
    "https://www.ndt-global.com/resources/case-studies/",
    "https://www.ndt-global.com/resources/events/",
    "https://www.ndt-global.com/resources/flyers/",
    "https://www.ndt-global.com/resources/webinars/",
    "https://www.ndt-global.com/resources/white-papers/",
)

# 真实 sitemap 中的详情路径族（单数形式） -> source_category 后缀。
_DETAIL_FAMILIES = {
    "blog": "博客",
    "news": "新闻",
    "case-study": "案例研究",
    "white-paper": "白皮书",
    "flyer": "产品资料",
    "event": "活动",
}

# /resources/news/<slug>/ 中这 4 个 slug 是分类列表页，不是详情页。
_NEWS_CATEGORY_SLUGS = {
    "inline-inspection-ultrasonic-technology",
    "inline-inspection-magnetic-flux-leakage",
    "integrity-management",
    "subsea-and-robotics",
}

# 站点真实正文容器（按详情类型优先，最后是站点通用模块兜底）。
_BODY_XPATHS = {
    "blog": (
        "//section[contains(@class,'article-content-module')]",
    ),
    "news": (
        "//section[contains(@class,'article-content-module')]",
    ),
    "case-study": (
        "//section[contains(@class,'primary-content-module')]",
    ),
    "white-paper": (
        "//section[contains(@class,'download-module')]//div[contains(@class,'download-description')]",
    ),
    "flyer": (
        "//section[contains(@class,'download-module')]//div[contains(@class,'download-description')]",
    ),
    "event": (
        "//section[contains(@class,'event-details')]//div[contains(@class,'about-the-event')]",
    ),
}
_BODY_XPATHS_FALLBACK = (
    "//section[contains(@class,'article-content-module')]",
    "//section[contains(@class,'primary-content-module')]",
    "//section[contains(@class,'download-module')]//div[contains(@class,'download-description')]",
    "//section[contains(@class,'event-details')]//div[contains(@class,'about-the-event')]",
)

# 正文之外的模板区块，命中即从正文 HTML 中剔除。
_BOILERPLATE_XPATHS = (
    ".//nav",
    ".//aside",
    ".//footer",
    ".//header",
    ".//*[contains(@class,'glossary-term-autolink-popover')]",
    ".//*[contains(@class,'related-resources')]",
    ".//*[contains(@class,'resource-cards')]",
    ".//*[contains(@class,'cta-arrows-module')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'social')]",
    ".//*[contains(@class,'newsletter')]",
    ".//*[contains(@class,'breadcrumb')]",
)

_JSON_LD_TYPES = {"BlogPosting", "NewsArticle", "Article", "TechArticle", "Report", "Event"}

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%B %d, %Y",
    "%b %d, %Y",
    "%B %d %Y",
    "%b %d %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%d %B, %Y",
    "%d %b, %Y",
)
_DATE_TEXT_RE = re.compile(
    r"(?:(?:January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+"
    r"\d{1,2}(?:st|nd|rd|th)?,?\s+20\d{2}|"
    r"\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"[a-z]*\.?\s+20\d{2}|20\d{2}[-/.]\d{1,2}[-/.]\d{1,2})"
)

_TRACKING_PREFIXES = ("utm_", "spss", "gclid", "fbclid", "mc_cid", "mc_eid")
_TRACKING_KEYS = {"spss", "gclid", "fbclid", "mc_cid", "mc_eid"}
_FILE_EXT_RE = re.compile(
    r"\.(?:pdf|jpe?g|png|gif|webp|svg|xml|html?|docx?|xlsx?|pptx?|zip|mp4|mp3)$",
    re.I,
)
_SPACE_RE = re.compile(r"\s+")

MAX_SECTION_PAGES = 200
MAX_SITEMAP_DEPTH = 3
MAX_SITEMAP_DOCS = 50
MIN_CONTENT_LEN = 80


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _abs_url(url, base_url):
    url = (url or "").strip()
    if not url or url.startswith(("data:", "javascript:", "about:", "#")):
        return ""
    return urljoin(base_url or "", url)


def _host_ok(host):
    return bool(host) and (host == "ndt-global.com" or host.endswith(".ndt-global.com"))


def _normalize_url(url):
    """统一域名/协议/末尾斜杠，去 fragment 与跟踪参数，用于栏目与文章 URL 去重。"""
    url = _clean(url)
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return ""
    host = (parts.hostname or "").lower()
    if not _host_ok(host):
        return ""
    netloc = "www.ndt-global.com" if host in ("ndt-global.com", "www.ndt-global.com") else host
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if not path.startswith("/"):
        path = "/" + path
    if not _FILE_EXT_RE.search(path) and not path.endswith("/"):
        path += "/"
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith(_TRACKING_PREFIXES) and key.lower() not in _TRACKING_KEYS
    ]
    return urlunsplit(("https", netloc, path, urlencode(sorted(query)), ""))


def _path_segments(url):
    return [segment for segment in urlsplit(url).path.split("/") if segment]


def _detail_family(url):
    """按真实 sitemap 形态判断详情类型；列表页 / 分类页返回空串。"""
    segments = _path_segments(url)
    if len(segments) < 3 or segments[0] != "resources":
        return ""
    family = segments[1]
    if family not in _DETAIL_FAMILIES:
        return ""
    if _FILE_EXT_RE.search(urlsplit(url).path):
        return ""
    if family == "news" and len(segments) == 3 and segments[2] in _NEWS_CATEGORY_SLUGS:
        return ""
    return family


def _parse_datetime(raw):
    text = _clean(raw)
    if not text:
        return ""
    has_time = ("T" in text) or (":" in text)
    iso = text.replace("Z", "+00:00")
    iso = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", iso)
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        dt = None
    if dt is not None:
        if dt.tzinfo is not None:
            dt = dt.astimezone(UTC).replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M:%S") if has_time else dt.strftime("%Y-%m-%d")
    cleaned = re.sub(r"\b(st|nd|rd|th)\b", "", text, flags=re.I)
    cleaned = re.sub(r"([A-Za-z]{3,9})\.", r"\1", cleaned)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def _date_from_text(raw):
    parsed = _parse_datetime(raw)
    if parsed:
        return parsed
    match = _DATE_TEXT_RE.search(_clean(raw))
    if match:
        return _parse_datetime(match.group(0))
    return ""


_SYNCED_SECTION_URLS = [
    'https://www.ndt-global.com/gas-pipelines/',
    'https://www.ndt-global.com/technologies/cigma-x/',
    'https://www.ndt-global.com/technologies/proton-phased-array-ultrasonic-service/',
    'https://www.ndt-global.com/platforms/evo-platform/',
    'https://www.ndt-global.com/applications/pipeline-cracks/',
    'https://www.ndt-global.com/applications/pipeline-movement/',
    'https://www.ndt-global.com/glossary/ultrasonic-technology',
    'https://www.ndt-global.com/glossary/acoustic-resonance-technology',
    'https://www.ndt-global.com/glossary/risk/',
    'https://www.ndt-global.com/glossary/integrity/',
    'https://www.ndt-global.com/applications/',
    'https://www.ndt-global.com/asset-class/',
    'https://www.ndt-global.com/resources/blog/',
    'https://www.ndt-global.com/resources/case-study/',
    'https://www.ndt-global.com/resources/white-paper/',
    'https://www.ndt-global.com/resources/event/',
]

class NdtGlobalComSpider(scrapy.Spider):
    name = '150_ndt_global_com'
    site_id = 'ndt-global.com'
    site_name = 'NDT全球'
    site_type = 'inspect'
    language = 'en'
    source_title = 'NDT Global'
    source_name = 'NDT Global'
    source_category = '管道检测新技术有关专业网站'
    source_site = _ENTRY_URL
    allowed_domains = ['ndt-global.com']
    entry_url = _ENTRY_URL
    section_urls = list(_SECTION_URLS)
    start_urls = list(_SITEMAP_URLS) + list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        # 本站仅请求自身 sitemap、栏目页与详情页；在 fake-IP 代理环境下，域名解析到
        # 198.18.x.x / fd00:: 保留段，会被 SSRF 中间件误判，故显式放行本站域。
        "SSRF_ALLOWED_HOSTS": ['ndt-global.com', '*.ndt-global.com'],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._detail_seen = set()
        self._list_seen = set()
        self._sitemap_seen = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in _SITEMAP_URLS:
            normalized = _normalize_url(url)
            if not normalized or normalized in self._sitemap_seen:
                continue
            self._sitemap_seen.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse_sitemap,
                errback=self.on_error,
                meta={"sitemap_depth": 0},
                dont_filter=True,
            )
        for url in _SECTION_URLS:
            normalized = _normalize_url(url)
            if not normalized or normalized in self._list_seen:
                continue
            self._list_seen.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse_section,
                errback=self.on_error,
                meta={"page": 1},
                dont_filter=True,
            )

    def on_error(self, failure):
        self._stat_inc("request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    def _stat_inc(self, key, value=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(f"150_ndt_global_com/{key}", value)

    def _detail_request(self, url, family):
        if not url:
            return
        if url in self._detail_seen:
            self._stat_inc("detail_url_duplicates")
            return
        self._detail_seen.add(url)
        yield scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.on_error,
            meta={"article_url": url, "family": family},
        )

    def parse_sitemap(self, response):
        try:
            selector = Selector(text=response.text, type="xml")
            depth = int(response.meta.get("sitemap_depth") or 0)
            subs = [
                loc.strip()
                for loc in selector.xpath(
                    "//*[local-name()='sitemap']/*[local-name()='loc']/text()"
                ).getall()
                if loc.strip()
            ]
            if subs:
                if depth >= MAX_SITEMAP_DEPTH:
                    self._stat_inc("sitemap_depth_truncated")
                    self.logger.warning("sitemap index too deep: %s", response.url)
                    return
                for sub in subs:
                    sub_url = _normalize_url(urljoin(response.url, sub))
                    if not sub_url or sub_url in self._sitemap_seen:
                        continue
                    if len(self._sitemap_seen) >= MAX_SITEMAP_DOCS:
                        self._stat_inc("sitemap_docs_truncated")
                        self.logger.warning("sitemap doc limit reached: %s", sub_url)
                        continue
                    self._sitemap_seen.add(sub_url)
                    yield scrapy.Request(
                        sub_url,
                        callback=self.parse_sitemap,
                        errback=self.on_error,
                        meta={"sitemap_depth": depth + 1},
                    )
                return

            for loc in selector.xpath("//*[local-name()='url']/*[local-name()='loc']/text()").getall():
                url = _normalize_url(loc)
                if not url:
                    continue
                self._stat_inc("sitemap_urls")
                family = _detail_family(url)
                if not family:
                    self._stat_inc("sitemap_non_detail")
                    continue
                yield from self._detail_request(url, family)
        except Exception:
            self._stat_inc("sitemap_errors")
            self.logger.exception("parse_sitemap failed: %s", response.url)

    def parse_section(self, response):
        try:
            page = int(response.meta.get("page") or 1)
            self._stat_inc("section_pages")
            hrefs = response.xpath(
                "//section[contains(@class,'resources-listing')]//a[contains(@class,'card')]/@href"
            ).getall()
            if not hrefs:
                hrefs = response.xpath("//a[contains(@class,'card')]/@href").getall()
            for href in hrefs:
                url = _normalize_url(urljoin(response.url, href))
                family = _detail_family(url) if url else ""
                if not family:
                    continue
                yield from self._detail_request(url, family)

            nexts = response.xpath(
                "//a[@rel='next']/@href"
                " | //a[contains(translate(@aria-label,'NEXT','next'),'next')]/@href"
                " | //*[contains(@class,'pagination')]"
                "//a[contains(translate(normalize-space(.),'NEXT','next'),'next')]/@href"
            ).getall()
            if not nexts:
                return
            if page >= MAX_SECTION_PAGES:
                self._stat_inc("section_pages_truncated")
                self.logger.warning(
                    "section pagination truncated at %s pages: %s", page, response.url
                )
                return
            next_url = _normalize_url(urljoin(response.url, nexts[0]))
            if not next_url or next_url in self._list_seen:
                return
            self._list_seen.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse_section,
                errback=self.on_error,
                meta={"page": page + 1},
            )
        except Exception:
            self._stat_inc("section_errors")
            self.logger.exception("parse_section failed: %s", response.url)

    def parse_detail(self, response):
        url = _normalize_url(response.meta.get("article_url") or response.url) or response.url
        try:
            family = response.meta.get("family") or _detail_family(url)
            ld = self._json_ld(response)
            title = self._extract_title(response, ld)
            body_html = self._extract_body_html(response, family)
            content = html_plain_text(body_html)
            if not title or len(content) < MIN_CONTENT_LEN:
                self._stat_inc("detail_dropped_short_content")
                self.logger.info(
                    "drop detail (title=%r, content=%s chars): %s", title, len(content), url
                )
                return

            content_md = html_to_markdown(body_html, url)
            images = html_images(body_html, url)
            if not images:
                hero = self._hero_image(response)
                if hero:
                    images = [hero]
                    content_md = f"![{title}]({hero})\n\n{content_md}".strip()

            section = _DETAIL_FAMILIES.get(family, "")
            yield {
                "title": title[:300],
                "url": url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_date(response, ld, family),
                "author": self._extract_author(response, ld),
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": f"{self.source_category}·{section}" if section else self.source_category,
                "domain": (urlsplit(url).hostname or "ndt-global.com").lower().removeprefix("www."),
            }
            self._stat_inc("items_yielded")
        except Exception:
            self._stat_inc("detail_errors")
            self.logger.exception("parse_detail failed: %s", url)

    # ---------- 详情页解析 ----------

    def _json_ld(self, response):
        info = {"type": "", "headline": "", "date": "", "author": None}
        for raw in response.xpath("//script[@type='application/ld+json']/text()").getall():
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict):
                graph = data.get("@graph")
                items = graph if isinstance(graph, list) else [data]
            elif isinstance(data, list):
                items = data
            else:
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                raw_type = item.get("@type")
                types = raw_type if isinstance(raw_type, list) else [raw_type]
                matched = next((item_type for item_type in types if item_type in _JSON_LD_TYPES), "")
                if not matched:
                    continue
                if not info["type"]:
                    info["type"] = matched
                if not info["headline"]:
                    info["headline"] = _clean(item.get("headline") or item.get("name") or "")
                if not info["date"]:
                    info["date"] = _clean(
                        item.get("datePublished")
                        or item.get("startDate")
                        or item.get("dateModified")
                        or ""
                    )
                if info["author"] is None and item.get("author") is not None:
                    info["author"] = item.get("author")
        return info

    @staticmethod
    def _extract_title(response, ld):
        for node in response.xpath("//section[contains(@class,'hero')]//h1 | //h1"):
            text = _node_text(node)
            if text:
                return html.unescape(text)[:300]
        if ld.get("headline"):
            return html.unescape(ld["headline"])[:300]
        og_title = response.xpath("//meta[@property='og:title']/@content").get()
        if og_title:
            text = re.sub(r"\s*\|\s*NDT Global\s*$", "", _clean(og_title), flags=re.I)
            if text:
                return html.unescape(text)[:300]
        return html.unescape(_clean(response.xpath("//title/text()").get() or ""))[:300]

    def _extract_body_html(self, response, family):
        candidates = list(_BODY_XPATHS.get(family, ())) + list(_BODY_XPATHS_FALLBACK)
        selected = []
        seen_ids = set()
        for xpath in candidates:
            for node in response.xpath(xpath):
                element = node.root
                if element is None or id(element) in seen_ids:
                    continue
                seen_ids.add(id(element))
                selected.append(element)
            if selected:
                total = sum(len("".join(element.itertext())) for element in selected)
                if total >= MIN_CONTENT_LEN:
                    break
        if not selected:
            return ""

        # 保留最外层命中节点，避免父子容器重复拼接正文。
        selected.sort(key=lambda element: len(list(element.iterancestors())))
        kept = []
        kept_ids = set()
        for element in selected:
            if any(id(ancestor) in kept_ids for ancestor in element.iterancestors()):
                continue
            kept.append(element)
            kept_ids.add(id(element))

        fragments = []
        for element in kept:
            clone = copy.deepcopy(element)
            for xpath in _BOILERPLATE_XPATHS:
                for bad in clone.xpath(xpath):
                    parent = bad.getparent()
                    if parent is not None:
                        parent.remove(bad)
            etree.strip_elements(
                clone, "script", "style", "noscript", "iframe", "form", with_tail=False
            )
            fragments.append(etree.tostring(clone, encoding="unicode", method="html"))
        return "\n".join(fragments)

    @staticmethod
    def _hero_image(response):
        for xpath in (
            "//section[contains(@class,'hero')]//img/@src",
            "//section[contains(@class,'hero')]//img/@data-src",
        ):
            for value in response.xpath(xpath).getall():
                url = _abs_url(value, response.url)
                if url:
                    return url
        return ""

    @staticmethod
    def _extract_date(response, ld, family):
        parsed = _parse_datetime(ld.get("date") or "")
        if parsed:
            return parsed
        for xpath in (
            "//section[contains(@class,'hero')]//time/@datetime",
            "//*[contains(@class,'hero-timestamp')]//text()",
            "//section[contains(@class,'event-details')]//time/@datetime",
            "//span[contains(@class,'dates')]//time/@datetime",
        ):
            for value in response.xpath(xpath).getall():
                parsed = _date_from_text(value)
                if parsed:
                    return parsed
        for xpath in (
            "//meta[@property='article:published_time']/@content",
            "//meta[@property='article:modified_time']/@content",
            "//meta[@name='date']/@content",
            "//meta[@itemprop='datePublished']/@content",
        ):
            for value in response.xpath(xpath).getall():
                parsed = _date_from_text(value)
                if parsed:
                    return parsed
        if family == "news":
            # news 正文首段以 "September 29, 2026 —" 形式给出发布日期。
            for value in response.xpath(
                "//section[contains(@class,'article-content-module')]"
                "//div[contains(@class,'text')]/p[1]//text()"
            ).getall():
                parsed = _date_from_text(value)
                if parsed:
                    return parsed
        return ""

    @staticmethod
    def _extract_author(response, ld):
        for xpath in (
            "//meta[@name='author']/@content",
            "//meta[@property='article:author']/@content",
            "//*[contains(@class,'byline')]//text()",
            "//*[contains(@class,'author-name')]//text()",
            "//*[contains(@class,'article-author')]//text()",
            "//*[contains(@class,'post-author')]//text()",
        ):
            text = _clean(" ".join(response.xpath(xpath).getall()))
            if text and len(text) <= 80:
                return text[:100]
        author = ld.get("author")
        candidates = author if isinstance(author, list) else [author]
        names = []
        for item in candidates:
            if isinstance(item, dict) and str(item.get("@type")) == "Person":
                name = _clean(item.get("name") or "")
                if name:
                    names.append(name)
        if names:
            return " / ".join(names)[:100]
        # 站点的 JSON-LD author 是 Organization（NDT Global 本身），不是个人署名。
        return ""

    def closed(self, reason):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is None:
            return
        summary = {key: value for key, value in stats.get_stats().items() if key.startswith("150_ndt_global_com/")}
        self.logger.info("spider closed reason=%s stats=%s", reason, summary)
