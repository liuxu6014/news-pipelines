"""'T.D. Williamson'（'管道检测新技术有关专业网站'）独立爬虫 —— sitemap + 栏目分页双通道。

站点：'https://www.tdwilliamson.com/'

抓取通道（两条通道互相补全，统一去重）：
1. ``sitemap.xml``：站点自身维护的全站 URL 清单，一次性拿到全部详情 URL。
2. 栏目列表页：``/resources/<section>``，Drupal Views 分页 ``?page=N``，
   ``rel="next"`` 指向下一页，逐页抓取以覆盖 sitemap 尚未收录的新文章。

站点真实结构（已按线上页面探测确认）：
- 详情页是 Drupal + Site Studio（Cohesion）服务端渲染 HTML。
- 文章标题在 ``<article>`` 内的 ``h3.coh-heading``，页面 ``<h1>`` 只是模板标签
  （"Media Release" / "Case Study" / "Fact Sheet" / "Video" / "Article"），不能当标题。
- 正文是 ``article`` 内 ``.coh-inline-element`` 包裹的富文本 ``div``。
- 日期在 ``article//time/@datetime``，部分页面只有 JSON-LD ``datePublished``。
- 站点没有个人署名 byline，JSON-LD ``author`` 是 Organization；作者字段留空，不编造。
- 列表页卡片链接为 ``a.tdw-filter-card-link``，分页器为 ``.pager a[rel=next]``。

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 Python 标准库，不继承任何项目级
通用爬虫基类。
"""

import json
import re
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import scrapy
from scrapy import Selector

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SITEMAP_URLS = ["https://www.tdwilliamson.com/sitemap.xml"]

# (URL 前缀, 栏目名)：按顺序匹配，详情页归属栏目 / source_category 后缀。
_SECTION_RULES = (
    ("/resources/news", "新闻"),
    ("/resources/case-studies", "案例研究"),
    ("/resources/papers", "技术论文"),
    ("/resources/webinars", "网络研讨会"),
    ("/resources/videos", "视频"),
    ("/resources/training", "培训"),
    ("/resources/product-bulletins", "产品公告"),
)
_SECTION_URLS = ["https://www.tdwilliamson.com" + prefix for prefix, _ in _SECTION_RULES]

# 单一前缀路径 = 栏目列表页，不是详情页。
_LIST_PATHS = {prefix for prefix, _ in _SECTION_RULES}

# 非内容型路径前缀（导航 / 解决方案 / 公司介绍 / 系统路径），不做详情抓取。
_NON_CONTENT_PREFIXES = (
    "/solutions",
    "/company",
    "/node",
    "/site-map",
    "/contact",
)

# 根路径下的固定页面（法律声明 / 站点功能页），不是文章。
_STATIC_ROOT_PATHS = {
    "/home",
    "/contact",
    "/site-map",
    "/site-maintenance",
    "/privacy-policy",
    "/terms-and-conditions",
    "/code-of-conduct",
    "/cookie-policy",
    "/accessibility",
    "/forcedlabourandhumantraffickingstatement",
}

_FILE_EXT_RE = re.compile(r"\.(?:pdf|jpe?g|png|gif|webp|svg|docx?|xlsx?|pptx?|zip|mp4|mp3)$", re.I)

# JSON-LD 中代表「内容型页面」的 @type；根路径页面只有命中这些类型才入库。
_ARTICLE_LD_TYPES = {"Article", "NewsArticle", "BlogPosting", "TechArticle", "VideoObject", "Report"}

# 模板 h1 标签 -> 栏目名（仅用于根路径文章兜底分类）。
_H1_SECTION_MAP = {
    "media release": "新闻",
    "news release": "新闻",
    "case study": "案例研究",
    "fact sheet": "技术论文",
    "white paper": "技术论文",
    "video": "视频",
    "webinar": "网络研讨会",
    "training": "培训",
    "product bulletin": "产品公告",
    "article": "文章",
}

# 站点真实正文容器：article 内 .coh-inline-element 自身或其一层的富文本 div。
_BODY_NODE_XPATHS = (
    "//article//*[contains(@class,'coh-inline-element')]"
    "[p or h2 or h3 or h4 or ul or ol or blockquote or img]",
    "//article//*[contains(@class,'coh-inline-element')]/div"
    "[p or h2 or h3 or h4 or ul or ol or blockquote or img]",
    # 网络研讨会详情页：正文（作者信息 + 描述）在 .webinar-content 的子 div 内，
    # 同级的 h3.webinar-title 与日期 div 不进入正文。
    "//article//div[contains(@class,'webinar-content')]/div[.//p or .//ul or .//ol]",
)

# 正文之外的功能区块类名（咨询横幅、表单、推荐、分享、导航等），命中即剔除。
_BOILERPLATE_CLASS_RE = re.compile(
    r"(enquiry|form[-_]panel|teaser|related|share|newsletter|promo|cookie|social|breadcrumb|accordion)",
    re.I,
)
# Pardot 表单占位节点（<p id="pardotform_availability">1</p>）不属于正文。
_BOILERPLATE_ID_RE = re.compile(r"(pardot|form[-_]?availability)", re.I)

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

_LIST_QUERY_KEYS = {"page"}

_SPACE_RE = re.compile(r"\s+")

MAX_PAGES_PER_SECTION = 200
MAX_SITEMAP_DEPTH = 3
MIN_CONTENT_LEN = 80


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _abs_url(url, base_url):
    url = (url or "").strip()
    if not url or url.startswith(("data:", "javascript:", "about:", "#")):
        return ""
    return urljoin(base_url or "", url)


def _normalize_url(url, keep_query=()):
    """去 fragment、去跟踪参数、统一末尾斜杠，用于栏目 / 文章 URL 去重。"""
    url = (url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    scheme = (parts.scheme or "https").lower()
    netloc = parts.netloc.lower()
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    kept = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key in keep_query]
    return urlunsplit((scheme, netloc, path, urlencode(kept), ""))


def _section_of(url):
    path = urlsplit(url).path.rstrip("/")
    for prefix, label in _SECTION_RULES:
        if path.startswith(prefix + "/"):
            return label
    return ""


def _is_detail(url):
    """按真实 sitemap URL 形态判断是否为内容详情页。"""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower()
    if host not in ("tdwilliamson.com", "www.tdwilliamson.com"):
        return False
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    path = path.rstrip("/")
    if not path or path == "/" or path in _STATIC_ROOT_PATHS:
        return False
    if _FILE_EXT_RE.search(parts.path):
        return False
    if path in _LIST_PATHS:
        return False
    for prefix, _ in _SECTION_RULES:
        if path.startswith(prefix + "/"):
            return bool(path[len(prefix) + 1:])
    if path.startswith(_NON_CONTENT_PREFIXES):
        return False
    # 根路径单段 slug：/removing-guesswork、/mdspro 等；解析阶段再用 JSON-LD 类型校验。
    return "/" not in path[1:]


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


_SYNCED_SECTION_URLS = [
    'https://www.tdwilliamson.com/in-service-welding',
    'https://www.tdwilliamson.com/manufacturing',
    'https://www.tdwilliamson.com/code-of-conduct',
]

class TdwilliamsonComSpider(scrapy.Spider):
    name = '146_tdwilliamson_com'
    site_id = 'tdwilliamson.com'
    site_name = 'T.D.威廉森'
    site_type = 'inspect'
    language = 'en'
    source_title = 'T.D. Williamson'
    source_name = 'T.D. Williamson'
    source_category = '管道检测新技术有关专业网站'
    source_site = 'https://www.tdwilliamson.com/'
    allowed_domains = ['tdwilliamson.com']
    entry_url = 'https://www.tdwilliamson.com/'
    section_urls = list(_SECTION_URLS)
    start_urls = list(_SECTION_URLS) + list(_SITEMAP_URLS)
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
        "SSRF_ALLOWED_HOSTS": ['tdwilliamson.com', '*.tdwilliamson.com'],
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
            self._sitemap_seen.add(normalized)
            yield scrapy.Request(
                url,
                callback=self.parse_sitemap,
                errback=self.on_error,
                meta={"depth": 0},
                dont_filter=True,
            )
        for url in _SECTION_URLS:
            normalized = _normalize_url(url, keep_query=_LIST_QUERY_KEYS)
            self._list_seen.add(normalized)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"page": 0, "section": _section_of(url)},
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

    def _detail_request(self, url, section_hint=""):
        if not url or url in self._detail_seen:
            if url:
                self._stat_inc("detail_url_duplicates")
            return
        self._detail_seen.add(url)
        yield scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.on_error,
            meta={"url": url, "section_hint": section_hint},
        )

    def parse_sitemap(self, response):
        try:
            selector = Selector(text=response.text, type="xml")
            depth = int(response.meta.get("depth") or 0)
            subs = [
                _normalize_url(loc)
                for loc in selector.xpath(
                    "//*[local-name()='sitemap']/*[local-name()='loc']/text()"
                ).getall()
            ]
            subs = [sub for sub in subs if sub]
            if subs:
                if depth >= MAX_SITEMAP_DEPTH:
                    self._stat_inc("sitemap_depth_truncated")
                    self.logger.warning("sitemap index too deep: %s", response.url)
                    return
                for sub in subs:
                    if sub in self._sitemap_seen:
                        continue
                    self._sitemap_seen.add(sub)
                    yield scrapy.Request(
                        sub,
                        callback=self.parse_sitemap,
                        errback=self.on_error,
                        meta={"depth": depth + 1},
                    )
                return
            for loc in selector.xpath("//*[local-name()='url']/*[local-name()='loc']/text()").getall():
                url = _normalize_url(loc)
                if not url:
                    continue
                self._stat_inc("sitemap_urls")
                if _is_detail(url):
                    yield from self._detail_request(url, _section_of(url))
        except Exception:
            self._stat_inc("sitemap_errors")
            self.logger.exception("parse_sitemap failed: %s", response.url)

    def parse_list(self, response):
        section_hint = response.meta.get("section") or _section_of(response.url)
        page = int(response.meta.get("page") or 0)
        try:
            hrefs = []
            for xpath in (
                "//a[contains(@class,'tdw-filter-card-link')]/@href",
                "//*[contains(@class,'tdw-filter-card')]//a/@href",
                # 网络研讨会 / 培训栏目使用各自的卡片模板，不是 tdw-filter-card。
                "//article[contains(@class,'webinar-featured') or contains(@class,'webinar-teaser')]//a/@href",
                "//a[contains(@class,'tdw-register-now-training')]/@href",
            ):
                hrefs.extend(response.xpath(xpath).getall())
            for href in hrefs:
                url = _normalize_url(urljoin(response.url, href))
                if url and _is_detail(url):
                    yield from self._detail_request(url, section_hint)

            nexts = response.xpath("//*[contains(@class,'pager')]//a[@rel='next']/@href").getall()
            if not nexts:
                nexts = response.xpath("//a[@rel='next' and contains(@class,'button')]/@href").getall()
            if not nexts:
                return
            if page + 1 >= MAX_PAGES_PER_SECTION:
                self._stat_inc("section_pages_truncated")
                self.logger.warning(
                    "section pagination truncated at %s pages: %s", page + 1, response.url
                )
                return
            next_url = _normalize_url(urljoin(response.url, nexts[0]), keep_query=_LIST_QUERY_KEYS)
            if not next_url or next_url in self._list_seen:
                return
            self._list_seen.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"page": page + 1, "section": section_hint},
            )
        except Exception:
            self._stat_inc("list_errors")
            self.logger.exception("parse_list failed: %s", response.url)

    def parse_detail(self, response):
        url = _normalize_url(response.meta.get("url") or response.url)
        try:
            ld = self._json_ld(response)
            section = _section_of(url) or response.meta.get("section_hint") or ""
            if not _section_of(url):
                # 根路径页面：只有 JSON-LD 明确声明为内容页（Article/NewsArticle/...）才入库。
                if ld.get("type") not in _ARTICLE_LD_TYPES:
                    self._stat_inc("detail_skipped_non_article")
                    self.logger.debug("skip non-article page: %s", url)
                    return
                section = (
                    response.meta.get("section_hint")
                    or self._section_from_heading(response)
                    or "文章"
                )

            title = self._extract_title(response, ld)
            html_fragment = self._extract_body_html(response)
            content = html_plain_text(html_fragment)
            if len(content) < MIN_CONTENT_LEN:
                self._stat_inc("detail_dropped_short_content")
                self.logger.info("drop short content (%s chars): %s", len(content), url)
                return

            content_md = html_to_markdown(html_fragment, url)
            images = html_images(html_fragment, url)
            if not images:
                hero = self._hero_image(response)
                if hero:
                    images = [hero]
                    content_md = f"![{title or section}]({hero})\n\n{content_md}".strip()

            yield {
                "title": (title or content[:80])[:300],
                "url": url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_date(response, ld),
                "author": self._extract_author(response, ld),
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": f"{self.source_category}·{section}",
                "domain": (urlsplit(url).hostname or "tdwilliamson.com").lower().removeprefix("www."),
            }
        except Exception:
            self._stat_inc("detail_errors")
            self.logger.exception("parse_detail failed: %s", url)

    # ---------- 详情页解析 ----------

    def _json_ld(self, response):
        info = {"type": "", "headline": "", "date": "", "author": None, "image": ""}
        for raw in response.xpath("//script[@type='application/ld+json']/text()").getall():
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            items = (
                data["@graph"]
                if isinstance(data, dict) and isinstance(data.get("@graph"), list)
                else [data]
            )
            for item in items:
                if not isinstance(item, dict):
                    continue
                raw_type = item.get("@type")
                types = raw_type if isinstance(raw_type, list) else [raw_type]
                matched = next((t for t in types if t in _ARTICLE_LD_TYPES), "")
                if not matched:
                    continue
                if not info["type"]:
                    info["type"] = matched
                if not info["headline"]:
                    info["headline"] = _clean(item.get("headline") or item.get("name") or "")
                if not info["date"]:
                    info["date"] = _clean(item.get("datePublished") or item.get("dateModified") or "")
                if info["author"] is None and item.get("author"):
                    info["author"] = item.get("author")
                if not info["image"] and item.get("image"):
                    info["image"] = self._ld_image_url(item.get("image"))
        return info

    @staticmethod
    def _ld_image_url(image):
        if isinstance(image, str):
            return _clean(image)
        if isinstance(image, dict):
            return _clean(image.get("url") or "")
        if isinstance(image, list) and image:
            first = image[0]
            if isinstance(first, str):
                return _clean(first)
            if isinstance(first, dict):
                return _clean(first.get("url") or "")
        return ""

    @staticmethod
    def _extract_title(response, ld):
        if ld.get("headline"):
            return ld["headline"][:300]
        for xpath in (
            # 培训等页面的真实标题在 article 内的 h1.coh-heading；
            # 其余栏目的 h1 只是模板标签（Media Release / Video / Webinar...），需跳过。
            "//article//h1[contains(@class,'coh-heading')]//text()",
            "//article//h3[contains(@class,'webinar-title')]//text()",
            "//article//h3[contains(@class,'coh-heading')]//text()",
            "//main//h3[contains(@class,'coh-heading')]//text()",
        ):
            text = _clean(" ".join(response.xpath(xpath).getall()))
            if text and text.lower() not in _H1_SECTION_MAP:
                return text[:300]
        og_title = response.xpath("//meta[@property='og:title']/@content").get()
        if og_title:
            return re.sub(r"^\s*T\.D\.\s*Williamson\s*[-|:]\s*", "", og_title, flags=re.I).strip()[:300]
        return _clean(response.xpath("//title/text()").get() or "")[:300]

    @staticmethod
    def _is_boilerplate(element):
        for candidate in [element, *element.xpath(".//*[@id]")]:
            element_id = candidate.get("id") or ""
            if element_id and _BOILERPLATE_ID_RE.search(element_id):
                return True
        node = element
        while node is not None and node.tag not in (None, "html"):
            if node.tag in ("nav", "aside", "footer"):
                return True
            classes = node.get("class") or ""
            if classes and _BOILERPLATE_CLASS_RE.search(classes):
                return True
            if node.tag == "article":
                break
            node = node.getparent()
        return False

    def _extract_body_html(self, response):
        selected = []
        seen_ids = set()
        for xpath in _BODY_NODE_XPATHS:
            for selector in response.xpath(xpath):
                element = selector.root
                if element is None or id(element) in seen_ids:
                    continue
                if self._is_boilerplate(element):
                    continue
                seen_ids.add(id(element))
                selected.append((element, selector))
        if not selected:
            return ""
        # 保留最外层命中的节点，避免父子容器重复拼接正文。
        selected.sort(key=lambda pair: len(list(pair[0].iterancestors())))
        kept = []
        kept_ids = set()
        for element, selector in selected:
            if any(id(ancestor) in kept_ids for ancestor in element.iterancestors()):
                continue
            kept.append(selector)
            kept_ids.add(id(element))
        return "\n".join(sel.get() for sel in kept)

    def _hero_image(self, response):
        for xpath in (
            "//article//img[contains(@class,'tdw-img-responsive')]/@src",
            "//article//img[contains(@class,'tdw-img-responsive')]/@data-src",
            # 视频 / 网络研讨会等无正文图片的页面，用站点提供的 og:image 作为封面。
            "//meta[@property='og:image']/@content",
        ):
            for value in response.xpath(xpath).getall():
                url = _abs_url(value, response.url)
                if url:
                    return url
        return ""

    @staticmethod
    def _extract_date(response, ld):
        for xpath in ("//article//time/@datetime", "//main//time/@datetime", "//time/@datetime"):
            for value in response.xpath(xpath).getall():
                parsed = _parse_datetime(value)
                if parsed:
                    return parsed
        parsed = _parse_datetime(ld.get("date") or "")
        if parsed:
            return parsed
        for xpath in (
            "//meta[@property='article:published_time']/@content",
            "//meta[@name='date']/@content",
            "//meta[@itemprop='datePublished']/@content",
        ):
            for value in response.xpath(xpath).getall():
                parsed = _parse_datetime(value)
                if parsed:
                    return parsed
        return ""

    def _extract_author(self, response, ld):
        for xpath in (
            "//meta[@name='author']/@content",
            "//meta[@property='article:author']/@content",
            "//*[contains(@class,'byline')]//text()",
            "//*[contains(@class,'author-name')]//text()",
        ):
            for value in response.xpath(xpath).getall():
                text = _clean(value)
                if text:
                    return text[:100]
        author = ld.get("author")
        if isinstance(author, dict) and str(author.get("@type")) == "Person":
            return _clean(author.get("name") or "")[:100]
        if isinstance(author, list):
            names = [
                _clean(item.get("name") or "")
                for item in author
                if isinstance(item, dict) and str(item.get("@type")) == "Person"
            ]
            names = [name for name in names if name]
            if names:
                return " / ".join(names)[:100]
        # 站点的 JSON-LD author 是 Organization（T.D. Williamson 本身），不是个人署名。
        return ""

    @staticmethod
    def _section_from_heading(response):
        for heading in response.xpath("//main//h1//text() | //article//h1//text()").getall():
            label = _H1_SECTION_MAP.get(_clean(heading).lower())
            if label:
                return label
        return ""
