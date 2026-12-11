"""ROSEN Group（rosen-group.com）独立 XPath 爬虫。

站点为 Next.js 服务端渲染企业站。真实结构（已核实，见
``run_state/probe/145_rosen_group_com/``）：

- 栏目列表页 ``/en/media-and-events/news-and-media``、``/en/media-and-events/events``、
  ``/en/expertise/experience-center`` 均为客户端渲染，服务端 HTML 里没有文章链接，
  因此不能用列表页翻页。站点自身提供 ``https://www.rosen-group.com/sitemap.xml``，
  其中列出全部 1827 个 URL（含英文 356 个），这是本站唯一稳定、完整的文章清单。
  本爬虫显式以 sitemap 作为发现/分页机制：支持 ``sitemapindex`` 递归子 sitemap，
  并对 ``<url>`` 逐条解析，不使用“整页所有链接 + max_depth”，也不设全局 URL 预算。
- 详情页正文由 ``div.component.intro`` 内的 ``div.intro__content``（导语）和紧随其后
  ``div.component.fullwidth-container`` 内的 ``div.component.rich-text`` / 正文配图
  ``div.component.image`` 组成；``contact-card``（作者卡）、``related-content``、
  ``social-sharing`` 等不属于正文，显式排除。
- 发布时间：``.topic-meta-data__date`` 文本或 ``meta[name=content_publishing_date]``；
  blog / case study 无发布时间时回退 sitemap ``<lastmod>``，绝不从正文/URL 猜日期。
- 作者：``.contact-card__subtitle`` 为 ``Author`` 的卡片标题，或正文中
  ``<p><strong>Author</strong>: ...</p>``，或 ``<head>`` 的
  ``meta[name=content_authors]``（blog/webinar）；无作者时输出空字符串。

全部解析只用 ``response.xpath(...)`` / ``Selector.xpath(...)``，CSS 选择器为零；
本文件自包含，直接继承 ``scrapy.Spider``，不继承任何项目级爬虫基类。
"""
import contextlib
import html
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree
from lxml import html as lxml_html
from scrapy import Selector

from app.html_markdown import html_images, html_to_markdown

# sitemap 是本站的文章发现入口；list 页为客户端渲染，无法从 HTML 取链接。
_SITEMAP_URLS = ["https://www.rosen-group.com/sitemap.xml"]

# 详情 URL：仅英文站的真实内容型栏目（均可从 sitemap 路径核实）。
_DETAIL_PATH_RES = (
    re.compile(r"^/en/media-and-events/news-and-media/news/[^/]+$"),
    re.compile(r"^/en/media-and-events/news-and-media/press-release/[^/]+$"),
    re.compile(r"^/en/expertise/experience-center/blog/[^/]+$"),
    re.compile(r"^/en/expertise/experience-center/case-studies/[^/]+$"),
    re.compile(r"^/en/expertise/experience-center/webinars/[^/]+$"),
    re.compile(r"^/en/media-and-events/events/[^/]+$"),
)

# (URL 路径前缀, 栏目名)：用于 source_category。
_SECTION_RULES = (
    (re.compile(r"^/en/media-and-events/news-and-media/press-release/"), "新闻稿"),
    (re.compile(r"^/en/media-and-events/news-and-media/news/"), "新闻"),
    (re.compile(r"^/en/expertise/experience-center/blog/"), "博客"),
    (re.compile(r"^/en/expertise/experience-center/case-studies/"), "案例研究"),
    (re.compile(r"^/en/expertise/experience-center/webinars/"), "网络研讨会"),
    (re.compile(r"^/en/media-and-events/events/"), "活动"),
)

_BINARY_EXT_RE = re.compile(
    r"\.(pdf|jpe?g|png|gif|svg|webp|docx?|xlsx?|pptx?|zip|rar|mp4|mp3)(\?.*)?$",
    re.I,
)

# 只剔除明确跟踪参数；本站详情 URL 本身无 query。
_TRACKING_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spss", "spm", "scm", "gclid", "fbclid", "mc_cid", "mc_eid", "_t",
}

# 正文片段内需要剔除的标签/区块（站点真实正文内不会出现，防御性处理）。
_JUNK_TAGS = ("script", "style", "noscript", "iframe", "nav", "footer", "aside", "form", "svg", "button")
_JUNK_XPATH = (
    ".//*[contains(@class,'related') or contains(@class,'recommend')"
    " or contains(@class,'comment') or contains(@class,'share')"
    " or contains(@class,'social') or contains(@class,'sidebar')"
    " or contains(@class,'breadcrumb') or contains(@class,'contact-card')"
    " or contains(@class,'advert') or contains(@class,'cookie')"
    " or contains(@class,'newsletter') or contains(@id,'comment')]"
)

_SPACE_RE = re.compile(r"\s+")
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DATE_TEXT_RE = re.compile(
    r"(?:(?P<y1>20\d{2})[-/.](?P<m1>\d{1,2})[-/.](?P<d1>\d{1,2}))"
    r"|(?:(?P<d2>\d{1,2})\s+(?P<mon2>[A-Za-z]{3,9})\.?,?\s+(?P<y2>20\d{2}))"
    r"|(?:(?P<mon3>[A-Za-z]{3,9})\.?\s+(?P<d3>\d{1,2}),?\s+(?P<y3>20\d{2}))"
)
_AUTHOR_RE = re.compile(r"^\s*Author\s*[:\-]\s*(.+)$", re.I)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _canonical_url(url, base_url=""):
    """规范化 URL：去 fragment、去跟踪参数、统一路径末尾斜杠。"""
    url = _clean(url).replace("&amp;", "&")
    if not url:
        return ""
    url = urljoin(base_url or "", url).split("#", 1)[0].strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    host = parsed.netloc.lower()
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/":
        path = path.rstrip("/")
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if key.lower() not in _TRACKING_KEYS
    ]
    qs = urlencode(sorted(query))
    return urlunparse((parsed.scheme, host, path, "", qs, ""))


def _normalize_date(value):
    """把站点日期文本统一成 %Y-%m-%d；无法确认为真实日期时返回空串。"""
    text = _clean(value)
    if not text:
        return ""
    match = _DATE_TEXT_RE.search(text)
    if not match:
        return ""
    if match.group("y1"):
        year, month, day = int(match.group("y1")), int(match.group("m1")), int(match.group("d1"))
    elif match.group("y2"):
        year, day = int(match.group("y2")), int(match.group("d2"))
        month = _MONTHS.get(match.group("mon2")[:3].lower(), 0)
    else:
        year, day = int(match.group("y3")), int(match.group("d3"))
        month = _MONTHS.get(match.group("mon3")[:3].lower(), 0)
    if not (1 <= month <= 12 and 1 <= day <= 31 and 1990 <= year <= 2100):
        return ""
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _clean_content_html(html_fragment):
    """剔除正文片段内的脚本/导航/推荐等节点，返回 (cleaned_html, plain_text)。"""
    html_fragment = (html_fragment or "").strip()
    if not html_fragment:
        return "", ""
    try:
        root = lxml_html.fromstring(html_fragment)
    except (etree.ParserError, ValueError):
        return html_fragment, _clean(re.sub(r"<[^>]+>", " ", html_fragment))
    for tag in _JUNK_TAGS:
        etree.strip_elements(root, tag, with_tail=False)
    for node in root.xpath(_JUNK_XPATH):
        parent = node.getparent()
        if parent is not None:
            parent.remove(node)
    text = _clean(" ".join(root.itertext()))
    try:
        cleaned = lxml_html.tostring(root, encoding="unicode")
    except (etree.SerialisationError, ValueError):
        cleaned = html_fragment
    return cleaned, text


_SYNCED_SECTION_URLS = [
    'https://www.rosen-group.com/en',
    'https://www.rosen-group.com/blog/',
    'https://www.rosen-group.com/news/',
    'https://www.rosen-group.com/media-and-events/',
]

class RosenGroupComSpider(scrapy.Spider):
    name = "145_rosen_group_com"
    site_id = "rosen-group.com"
    site_name = "rosen-group.com"
    site_type = "inspect"
    language = "en"
    source_title = "rosen-group.com"
    source_name = "rosen-group.com"
    source_category = "管道检测新技术有关专业网站"
    source_site = "https://www.rosen-group.com/en"
    allowed_domains = ["rosen-group.com"]
    entry_url = "https://www.rosen-group.com/en"
    # 真实新闻/内容栏目入口（均存在于站点 sitemap）；列表页客户端渲染，仅作栏目登记。
    section_urls = [
        "https://www.rosen-group.com/en/media-and-events/news-and-media",
        "https://www.rosen-group.com/en/media-and-events/events",
        "https://www.rosen-group.com/en/expertise/experience-center",
        "https://www.rosen-group.com/en/media-and-events",
    ]
    # 实际请求入口：sitemap 是本站唯一完整的文章发现/分页机制。
    start_urls = list(_SITEMAP_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # sitemap index 递归的安全上限；超出会记录截断统计，不静默丢失。
    max_sitemap_files = 50

    custom_settings = {
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        # 本站仅请求自身 sitemap 与详情页；在 fake-IP 代理环境下，域名解析到
        # 198.18.x.x / fd00:: 保留段，会被 SSRF 中间件误判，故显式放行本站域。
        "SSRF_ALLOWED_HOSTS": ["rosen-group.com", "*.rosen-group.com"],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 栏目 URL 与文章 URL 分开去重（栏目去重用于 sitemap/子 sitemap 入口）。
        self._seen_sections = set()
        self._seen_detail = set()
        self._sitemap_file_count = 0

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            key = _canonical_url(url)
            if not key or key in self._seen_sections:
                continue
            self._seen_sections.add(key)
            self._sitemap_file_count += 1
            yield scrapy.Request(
                key, callback=self.parse_sitemap, meta={"sitemap": True}, dont_filter=True
            )

    # ---- sitemap：显式文章发现与分页 ----
    def parse_sitemap(self, response):
        try:
            if response.status != 200:
                self._inc("sitemap_bad_status")
                self.logger.warning("sitemap bad status %s url=%s", response.status, response.url)
                return
            text = response.text if hasattr(response, "text") else response.body.decode("utf-8", "replace")
            selector = Selector(text=text, type="xml")

            sub_urls = selector.xpath("//*[local-name()='sitemap']/*[local-name()='loc']/text()").getall()
            if sub_urls:
                for raw in sub_urls:
                    sub = _canonical_url(raw, response.url)
                    if not sub or not self._same_host(sub) or sub in self._seen_sections:
                        continue
                    if self._sitemap_file_count >= self.max_sitemap_files:
                        self._inc("sitemap_truncated_files")
                        self.logger.warning("sitemap file cap %s reached", self.max_sitemap_files)
                        return
                    self._seen_sections.add(sub)
                    self._sitemap_file_count += 1
                    yield scrapy.Request(sub, callback=self.parse_sitemap, meta={"sitemap": True}, dont_filter=True)
                return

            url_nodes = selector.xpath("//*[local-name()='url']")
            if not url_nodes:
                self._inc("sitemap_empty")
                preview = _clean(text[:200])
                self.logger.warning("sitemap has no <url> nodes url=%s preview=%r", response.url, preview)
                return

            for node in url_nodes:
                loc = node.xpath("./*[local-name()='loc']/text()").get() or ""
                lastmod = node.xpath("./*[local-name()='lastmod']/text()").get() or ""
                canonical = _canonical_url(loc, response.url)
                if not canonical or not self._same_host(canonical):
                    continue
                if not self._is_detail_url(canonical):
                    continue
                if canonical in self._seen_detail:
                    self._inc("detail_duplicate")
                    continue
                self._seen_detail.add(canonical)
                self._inc("detail_enqueued")
                yield scrapy.Request(
                    canonical,
                    callback=self.parse_detail,
                    meta={
                        "url": canonical,
                        "lastmod": _clean(lastmod),
                        "section": self._section_for_url(canonical),
                    },
                    dont_filter=True,
                )
        except Exception as exc:
            self._inc("sitemap_parse_errors")
            self.logger.warning("sitemap parse failed url=%s err=%r", response.url, exc)

    # ---- 详情 ----
    def parse_detail(self, response):
        try:
            if response.status != 200:
                self._inc("detail_bad_status")
                self.logger.warning("detail bad status %s url=%s", response.status, response.url)
                return
            content_type = (response.headers.get(b"Content-Type", b"") or b"").decode(
                "latin1", "ignore"
            ).lower()
            if content_type and "html" not in content_type and "text" not in content_type:
                self._inc("detail_non_html")
                self.logger.warning("detail non-html %s url=%s", content_type, response.url)
                return

            selector = Selector(response=response)
            url = _canonical_url(response.meta.get("url") or response.url, response.url)
            title = self._extract_title(selector)
            content_html, content = _clean_content_html(self._extract_content_html(selector))
            if not title:
                self._inc("detail_missing_title")
                self.logger.debug("detail missing title url=%s", url)
                return
            if len(content) < 80:
                self._inc("detail_dropped_short")
                self.logger.debug("detail too short (%s) url=%s", len(content), url)
                return

            content_md = html_to_markdown(content_html, url)
            images = html_images(content_html, url)
            section = response.meta.get("section") or self._section_for_url(url)
            host = (urlparse(url).hostname or "rosen-group.com").lower().removeprefix("www.")
            self._inc("detail_ok")
            yield {
                "title": title[:300],
                "url": url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_date(selector, response.meta.get("lastmod", "")),
                "author": self._extract_author(selector),
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": f"{self.source_category}·{section}",
                "domain": host,
            }
        except Exception as exc:
            self._inc("detail_parse_errors")
            self.logger.warning("detail parse failed url=%s err=%r", response.url, exc)

    # ---- 详情字段 ----
    def _extract_title(self, selector):
        for xpath in (
            "//h1[contains(concat(' ',normalize-space(@class),' '),' intro__title ')][1]",
            "//h1[1]",
        ):
            for node in selector.xpath(xpath):
                title = _clean(html.unescape(" ".join(node.xpath(".//text()").getall())))
                if title:
                    return title
        for xpath in ("//meta[@property='og:title']/@content", "//title/text()"):
            for value in selector.xpath(xpath).getall():
                title = _clean(html.unescape(value))
                if title:
                    return title
        return ""

    def _extract_author(self, selector):
        # 1) 站点作者卡：subtitle 明确写 Author 的 contact-card。
        for value in selector.xpath(
            "//*[contains(concat(' ',normalize-space(@class),' '),' contact-card__subtitle ')]"
            "[contains(normalize-space(.),'Author')]"
            "/following-sibling::*[contains(concat(' ',normalize-space(@class),' '),' contact-card__title ')][1]//text()"
        ).getall():
            author = _clean(value)
            if author:
                return author
        # 2) 正文段落 ``<p><strong>Author</strong>: Name</p>``（blog 页面真实结构）。
        for node in selector.xpath(
            "//div[contains(concat(' ',normalize-space(@class),' '),' rich-text ')]"
            "//p[strong[contains(normalize-space(.),'Author')]]"
        ):
            match = _AUTHOR_RE.match(_node_text(node))
            if match:
                author = _clean(match.group(1))
                if author:
                    return author
        # 3) 站点内容头 meta：blog/webinar 页面在 <head> 提供 content_authors。
        for value in selector.xpath("//meta[@name='content_authors']/@content").getall():
            author = _clean(html.unescape(value))
            if author:
                return author
        # 4) 通用 meta 兜底；站点没有作者时返回空字符串，不编造。
        for value in selector.xpath("//meta[@name='author']/@content").getall():
            author = _clean(value)
            if author:
                return author
        return ""

    def _extract_date(self, selector, lastmod=""):
        for value in selector.xpath("//*[contains(@class,'topic-meta-data__date')]/text()").getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        for value in selector.xpath("//meta[@name='content_publishing_date']/@content").getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        topic_text = " ".join(selector.xpath("//*[contains(@class,'topic-meta-data')]//text()").getall())
        normalized = _normalize_date(topic_text)
        if normalized:
            return normalized
        # blog / case study 页面无发布时间节点；sitemap lastmod 是站点自报的真实日期。
        return _normalize_date(lastmod)

    def _extract_content_html(self, selector):
        """拼接真实正文：intro 导语 + fullwidth 容器内的 rich-text / 正文配图。"""
        parts = []
        intro = selector.xpath(
            "(//div[contains(concat(' ',normalize-space(@class),' '),' component ')"
            " and contains(concat(' ',normalize-space(@class),' '),' intro ')])[1]"
            "//*[contains(concat(' ',normalize-space(@class),' '),' intro__content ')][1]"
        )
        if intro:
            parts.append(intro[0].get() or "")

        body = selector.xpath(
            "(//div[contains(concat(' ',normalize-space(@class),' '),' component ')"
            " and contains(concat(' ',normalize-space(@class),' '),' intro ')])[1]"
            "/following-sibling::div[contains(concat(' ',normalize-space(@class),' '),' fullwidth-container ')][1]"
        )
        if body:
            for node in body[0].xpath(
                ".//div[contains(concat(' ',normalize-space(@class),' '),' component ')"
                " and (contains(concat(' ',normalize-space(@class),' '),' rich-text ')"
                " or contains(concat(' ',normalize-space(@class),' '),' image '))]"
            ):
                classes = " " + " ".join((node.attrib.get("class") or "").split()) + " "
                if " image-logo " in classes:
                    continue
                fragment = node.get() or ""
                if fragment:
                    parts.append(fragment)
        return "\n".join(parts)

    # ---- 工具 ----
    def _is_detail_url(self, url):
        path = urlparse(url).path
        if _BINARY_EXT_RE.search(path):
            return False
        return any(pattern.match(path) for pattern in _DETAIL_PATH_RES)

    def _section_for_url(self, url):
        path = urlparse(url).path
        for pattern, label in _SECTION_RULES:
            if pattern.match(path):
                return label
        return "其他"

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _inc(self, key, value=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            with contextlib.suppress(Exception):
                stats.inc_value(key, value)
