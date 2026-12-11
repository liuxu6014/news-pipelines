"""'onstream-pipeline.com'（'管道检测新技术有关专业网站'）独立 XPath 爬虫。

站点：'https://onstream-pipeline.com/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 探测，快照见 run_state/probe/149_onstream_pipeline_com/）：
- WordPress + BeTheme（mfn）企业站；``/wp-json/wp/v2/posts`` 返回 ``[]``，站点没有
  news/press 文章类型，也没有栏目列表页或翻页，全站只有 5 个页面。
- 权威 URL 来源为 Yoast sitemap：``sitemap_index.xml`` -> ``page-sitemap.xml``，
  当前 5 个 URL：``/``、``/company/``、``/solutions/``、``/careers/``、``/contact/``。
- 页面标题在 ``div#Subheader h5.title``，正文在
  ``div#Content div.entry-content[itemprop=mainContentOfPage]``。
- 发布时间只在页面 JSON-LD 的 ``datePublished`` 中；页面不展示作者，author 统一留空。

因此本脚本以 sitemap 作为“分页/全站枚举”机制：sitemap 出现新页面会被自动纳入，
不再用“整页所有链接 + 深度”猜测文章，避免把导航、页脚、外链当文章。
"""
import contextlib
import json
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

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
_TITLE_SUFFIX_RE = re.compile(r"\s*[-|–—]\s*ONSTREAM.*$", re.I | re.S)

# ---- 站点专属 XPath（依据 run_state/probe/149_onstream_pipeline_com/ 实际 HTML）----
# 页面标题：内页为 Subheader 中的 h5.title；首页没有 Subheader，回落到 og:title/title。
TITLE_XPATHS = (
    "//div[@id='Subheader']//h5[contains(concat(' ', normalize-space(@class), ' '), ' title ')]/text()",
    "//meta[@property='og:title']/@content",
    "//title/text()",
)
# 正文：BeTheme 的 entry-content（itemprop=mainContentOfPage），不含侧栏/导航/页脚。
CONTENT_XPATHS = (
    "//div[@id='Content']//div[contains(concat(' ', normalize-space(@class), ' '), ' entry-content ')]",
    "//div[@id='Content']//div[@itemprop='mainContentOfPage']",
    "//div[@itemprop='mainContentOfPage']",
)
# 正文内需要剔除的噪音块（侧栏/推荐/分享/评论等；entry-content 本身已不含导航页脚）。
NOISE_XPATH = (
    ".//script | .//style | .//noscript | .//nav | .//aside | .//footer | .//header"
    " | .//form | .//iframe"
    " | .//*[contains(concat(' ', normalize-space(@class), ' '), ' sidebar ')]"
    " | .//*[contains(@class,'sidebar')]"
    " | .//*[contains(@class,'widget')]"
    " | .//*[contains(@class,'related')]"
    " | .//*[contains(@class,'share')]"
    " | .//*[contains(@class,'comment')]"
    " | .//*[contains(@class,'cookie')]"
)
# 发布日期：JSON-LD 优先（站点唯一真实来源），meta/time 兜底。
DATE_XPATHS = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@property='dc:date']/@content",
    "//time/@datetime",
    "//time//text()",
)
# 作者：站点页面不展示作者；只接受 with real author 标记，取不到就留空，不编造。
AUTHOR_XPATHS = (
    "//meta[@name='author']/@content",
    "//a[@rel='author']/text()",
    "//*[@itemprop='author']//text()",
)

_TRACKING_KEYS = frozenset(
    {
        "spss", "from", "source", "ref", "share", "s",
        "gclid", "fbclid", "mc_cid", "mc_eid", "_ga", "yclid",
    }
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
    iso_text = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(iso_text)
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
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
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return ""


def _normalize_url(url, keep_query=True):
    """去 fragment、去跟踪参数、统一域名大小写与目录末尾斜杠。"""
    parsed = urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    scheme = parsed.scheme.lower()
    if scheme == "http":
        scheme = "https"
    host = parsed.netloc.lower()
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    query = ""
    if keep_query and parsed.query:
        kept = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key.lower() not in _TRACKING_KEYS and not key.lower().startswith("utm_")
        ]
        query = urlencode(kept)
    if path != "/" and not path.endswith("/") and not _BINARY_EXT.search(path):
        last_segment = path.rsplit("/", 1)[-1]
        if "." not in last_segment:
            path += "/"
    return urlunparse((scheme, host, path, "", query, ""))


class XPathOnstreamPipelineComSpider(scrapy.Spider):
    name = '149_onstream_pipeline_com'
    site_id = 'onstream-pipeline.com'
    site_name = '昂斯特林管道'
    site_type = 'inspect'
    language = 'en'
    source_title = 'onstream-pipeline.com'
    source_name = 'onstream-pipeline.com'
    source_category = '管道检测新技术有关专业网站'
    source_site = 'https://onstream-pipeline.com/'
    allowed_domains = ['onstream-pipeline.com']
    entry_url = 'https://onstream-pipeline.com/'
    # 站点没有栏目列表页/文章类型，权威页面清单来自 page-sitemap.xml；下列 5 个 URL
    # 与 sitemap 完全一致，既作为栏目入口也作为详情页入口（都是真实内容页）。
    section_urls = [
        'https://onstream-pipeline.com/',
        'https://onstream-pipeline.com/company/',
        'https://onstream-pipeline.com/solutions/',
        'https://onstream-pipeline.com/careers/',
        'https://onstream-pipeline.com/contact/',
    ]
    start_urls = section_urls
    sitemap_url = 'https://onstream-pipeline.com/sitemap_index.xml'

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['onstream-pipeline.com', '*.onstream-pipeline.com'],
        # 实测普通 HTTP 请求直接返回 200 完整 HTML，没有 JS 挑战，故不启用 Playwright。
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        # 站点 WAF 会直接断开完整 Chrome UA 的请求（实测），Firefox UA 可正常返回 200。
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:115.0) "
            "Gecko/20100101 Firefox/115.0"
        ),
    }

    # 站点无列表分页；max_pages 只限制详情页数量，防止未来 sitemap 异常膨胀。
    max_pages = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_pages = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        sitemap_key = _normalize_url(self.sitemap_url, keep_query=False)
        if sitemap_key:
            self._seen_sections.add(sitemap_key)
            yield scrapy.Request(
                sitemap_key,
                callback=self.parse_sitemap,
                errback=self.errback,
                meta={"section": "sitemap"},
            )
        for url in self.section_urls:
            key = _normalize_url(url, keep_query=False)
            if not key or key in self._seen_pages:
                continue
            self._seen_pages.add(key)
            yield scrapy.Request(
                key,
                callback=self.parse,
                errback=self.errback,
                meta={"section": "page"},
            )

    def parse(self, response):
        """栏目/种子页入口（与详情页同一套解析，异常不影响后续）。"""
        try:
            yield from self._parse_page(response)
        except Exception as exc:  # 单页失败不能拖垮整站
            self._inc("page_errors")
            self.logger.warning("parse failed %s: %r", response.url, exc)

    def parse_detail(self, response):
        """sitemap 发现的详情页入口。"""
        try:
            yield from self._parse_page(response)
        except Exception as exc:
            self._inc("page_errors")
            self.logger.warning("parse_detail failed %s: %r", response.url, exc)

    def parse_sitemap(self, response):
        """解析 Yoast sitemap：先跟进子 sitemap，再把页面 URL 入队。"""
        try:
            locs = response.xpath("//*[local-name()='loc']/text()").getall()
            self._inc("sitemap_documents")
            for raw in locs:
                loc = _clean(raw)
                if not loc or not self._same_host(loc):
                    continue
                if urlparse(loc).path.lower().endswith(".xml"):
                    key = _normalize_url(loc, keep_query=False)
                    if not key or key in self._seen_sections:
                        continue
                    self._seen_sections.add(key)
                    yield scrapy.Request(
                        key,
                        callback=self.parse_sitemap,
                        errback=self.errback,
                        meta={"section": "sitemap"},
                    )
                    continue
                self._inc("sitemap_pages_found")
                yield from self._enqueue_page(loc, section="sitemap")
        except Exception as exc:
            self._inc("sitemap_errors")
            self.logger.warning("parse_sitemap failed %s: %r", response.url, exc)

    def errback(self, failure):
        self._inc("request_failed")
        self.logger.warning(
            "request failed %s: %s",
            getattr(getattr(failure, "request", None), "url", ""),
            failure.value,
        )

    def _parse_page(self, response):
        title = self._extract_title(response)
        content_node = self._extract_content_node(response)
        if content_node is None:
            self._inc("pages_dropped_no_content")
            self.logger.warning("no content container: %s", response.url)
            return
        self._drop_noise(content_node)
        content = _node_text(content_node)
        if len(content) < 80:
            self._inc("pages_dropped_short")
            self.logger.warning("content too short (%d): %s", len(content), response.url)
            return
        content_html = content_node.get() or ""
        content_md = html_to_markdown(content_html, response.url)
        images = self._extract_images(content_html, response.url)
        publish_time = self._extract_date(response)
        author = _first_text(response, AUTHOR_XPATHS)
        canonical_url = _normalize_url(response.url, keep_query=False) or response.url
        self._inc("pages_ok")
        yield {
            "title": title[:300],
            "url": canonical_url,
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
            "domain": (urlparse(canonical_url).hostname or "").lower().removeprefix("www."),
        }

    def _enqueue_page(self, url, section=""):
        if self._binary_or_forbidden(url):
            self._inc("urls_skipped")
            return
        key = _normalize_url(url, keep_query=False)
        if not key or key in self._seen_pages:
            self._inc("pages_duplicate")
            return
        if len(self._seen_pages) >= self.max_pages:
            self._inc("pages_truncated")
            self.logger.warning("max_pages=%d reached, skip %s", self.max_pages, key)
            return
        self._seen_pages.add(key)
        yield scrapy.Request(
            key,
            callback=self.parse_detail,
            errback=self.errback,
            meta={"section": section},
        )

    def _extract_title(self, response):
        raw = _first_text(response, TITLE_XPATHS)
        return _clean(_TITLE_SUFFIX_RE.sub("", raw)) or _clean(raw)

    def _extract_content_node(self, response):
        for xpath in CONTENT_XPATHS:
            for node in response.xpath(xpath):
                if _node_text(node):
                    return node
        return None

    def _drop_noise(self, node):
        try:
            node.xpath(NOISE_XPATH).drop()
        except Exception as exc:  # 清理失败不应丢文章
            self.logger.debug("drop noise failed: %r", exc)

    def _extract_images(self, content_html, base_url):
        images = []
        seen = set()
        for image in html_images(content_html, base_url):
            image = _clean(image)
            if image and image not in seen:
                seen.add(image)
                images.append(image)
        return images

    def _extract_date(self, response):
        for script_text in response.xpath("//script[@type='application/ld+json']/text()").getall():
            try:
                payload = json.loads(script_text)
            except (TypeError, ValueError):
                payload = None
            if payload:
                for value in self._iter_date_published(payload):
                    normalized = _normalize_date(value)
                    if normalized:
                        return normalized
            match = re.search(r'"datePublished"\s*:\s*"([^"]+)"', script_text or "")
            if match:
                normalized = _normalize_date(match.group(1))
                if normalized:
                    return normalized
        for xpath in DATE_XPATHS:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    def _iter_date_published(self, payload):
        if isinstance(payload, dict):
            value = payload.get("datePublished")
            if isinstance(value, str):
                yield value
            for child in payload.values():
                yield from self._iter_date_published(child)
        elif isinstance(payload, list):
            for child in payload:
                yield from self._iter_date_published(child)

    def _binary_or_forbidden(self, url):
        parsed = urlparse(url)
        path = parsed.path.lower()
        if _BINARY_EXT.search(path):
            return True
        if any(token in path for token in ("/wp-json/", "/wp-content/", "/wp-admin/", "/feed/", "/cdn-cgi/")):
            return True
        return "s=" in (parsed.query or "")

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == d.removeprefix("www.") or host.endswith("." + d.removeprefix("www."))
            for d in self.allowed_domains
        )

    def _inc(self, key, value=1):
        with contextlib.suppress(Exception):
            self.crawler.stats.inc_value(key, value)
