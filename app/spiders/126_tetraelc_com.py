"""'tetraelc.com'（'机器人'）独立 XPath 爬虫。

站点：'https://www.tetraelc.com'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy、lxml 与 app.html_markdown
（HTML→Markdown 转换），不继承任何项目级通用爬虫基类。所有解析均通过
``response.xpath(...)`` 完成。

真实结构（2026-12 实测，快照见 run_state/probe/126_tetraelc_com/）：
- 全站唯一的新闻栏目是「公司动态」``/lists/64.html``（首页另有产品/方案/合作/
  关于我们/招聘/ESG 等导航栏目，均非新闻，故不纳入 ``section_urls``）。
- 列表页条目：``//li[a[contains(@href,'/article/')]]``，标题在
  ``p.fyxwbt``（首页为 ``p.xwbt``），链接形如 ``/article/64/256.html``。
- 分页是 AJAX：列表页内 ``var cat_id = "64"``，点击「加载更多」时
  ``$.post('/home/ajax/getnewslists.html', {'cat_id': cat_id, 'page': page})``，
  page 从 2 递增；返回 JSON ``{"msg":1,"lists":[{id,title,url,push_time,
  content,author,thumb,...}]}``，page 超出范围时 ``{"msg":0,"lists":[]}``。
- 详情页：标题 ``//div[contains(@class,'fyxwxqbt')]//h1``，正文
  ``//div[contains(@class,'fyxwbjq')]``，日期 ``//p[contains(text(),'发布日期')]``
  （形如「发布日期：2026-12-09」）。详情页没有作者/来源节点，AJAX JSON 的
  ``author`` 也恒为空，因此 author 按站点事实输出空字符串，不编造。
- robots.txt 为 ``User-agent: *`` / ``Disallow:``（空），无 sitemap。

分页请求还携带 AJAX JSON 中的正文作为单篇失败时的兜底：AJAX 正文与详情页
``div.fyxwbjq`` 实测逐字一致（如 /article/64/244.html），所以详情页 404/超时
时仍可产出完整文章。
"""
import html as html_lib
import json
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_to_markdown

_SITE_URL = "https://www.tetraelc.com"
_AJAX_PATH = "/home/ajax/getnewslists.html"

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_ARTICLE_PATH_RE = re.compile(r"^/article/(\d+)/(\d+)\.html$")
_CAT_ID_RE = re.compile(r'var\s+cat_id\s*=\s*"(\d+)"')
_SECTION_PATH_RE = re.compile(r"^/lists/\d+\.html$")

# ---- 站点真实结构对应的 XPath（仅消费这些选择器，不做“最长文本节点”兜底）----
LIST_ITEM_XPATH = "//li[a[contains(@href,'/article/')]]"
LIST_LINK_XPATH = ".//a[contains(@href,'/article/')]/@href"
LIST_TITLE_XPATH = (
    ".//p[contains(@class,'fyxwbt') or contains(@class,'xwbt')]//text()"
)
SECTION_LINK_XPATH = "//a[contains(@href,'/lists/')]"
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'fyxwxqbt')]//h1//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'fyxwbjq')]",
    "//div[contains(@class,'fybjq')]",
)
DETAIL_DATE_XPATH = (
    "//p[contains(normalize-space(.),'发布日期')]//text()",
    "//p[contains(normalize-space(.),'发布时间')]//text()",
)
DATE_META_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='publishdate']/@content",
    "//meta[@name='dc.date']/@content",
    "//time/@datetime",
)
AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@name='Author']/@content",
    "//meta[@property='article:author']/@content",
    "//p[contains(text(),'作者')]/text()",
    "//span[contains(text(),'作者')]/text()",
)

# 首页/栏目页锚文本命中这些词才认为是新闻类栏目（产品、方案、招聘、表单不抓）。
NEWS_SECTION_KEYWORDS = (
    "新闻",
    "动态",
    "公告",
    "要闻",
    "资讯",
    "政策",
    "媒体",
    "报道",
    "press",
    "news",
    "update",
    "announcement",
)

# 正文清洗：剔除脚本与导航/推荐/侧栏/评论等无关区块。
_JUNK_TAGS = (
    "script",
    "style",
    "noscript",
    "iframe",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "button",
    "svg",
    "canvas",
    "object",
    "embed",
)
_JUNK_TOKENS = frozenset(
    {
        "related",
        "recommend",
        "recommendation",
        "sidebar",
        "comment",
        "comments",
        "share",
        "breadcrumb",
        "footer",
        "nav",
        "navbar",
        "advert",
        "advertisement",
        "tuijian",
        "copyright",
        "pagination",
        "pager",
    }
)

# URL 规范化时移除的跟踪参数。
_TRACKING_PARAMS = frozenset(
    {"from", "source", "share", "spm", "ref", "referrer", "spss", "channel"}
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


def _fragment_text(fragment):
    if not fragment:
        return ""
    try:
        doc = lxml_html.fromstring(fragment)
    except (etree.ParserError, ValueError):
        return _clean(re.sub(r"<[^>]+>", " ", str(fragment)))
    parts = doc.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    )
    return _clean(" ".join(parts))


def _clean_fragment(fragment, unescape=False):
    """Strip scripts / nav / related / comment blocks from an HTML fragment."""
    text = str(fragment or "")
    if unescape:
        text = html_lib.unescape(text)
    text = text.strip()
    if not text:
        return ""
    try:
        doc = lxml_html.fromstring(f"<div data-tetraelc-root='1'>{text}</div>")
    except (etree.ParserError, ValueError):
        return text
    for tag in _JUNK_TAGS:
        etree.strip_elements(doc, tag, with_tail=False)
    for node in list(doc.iter()):
        if node is doc or node.getparent() is None:
            continue
        marker = f"{node.get('class') or ''} {node.get('id') or ''}".lower()
        tokens = {token for token in re.split(r"[^a-z0-9]+", marker) if token}
        if tokens & _JUNK_TOKENS:
            node.drop_tree()
    for node in doc.xpath(
        ".//p[not(normalize-space()) and not(.//img)]"
        " | .//div[not(normalize-space()) and not(.//img)]"
    ):
        if node.getparent() is not None:
            node.drop_tree()
    return etree.tostring(doc, encoding="unicode")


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
        return datetime(year, month, day, hour, minute, second).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        return ""


def _normalize_epoch(value):
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return ""
    if timestamp <= 0:
        return ""
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


class XPathTetraelcComSpider(scrapy.Spider):
    name = '126_tetraelc_com'
    site_id = 'tetraelc.com'
    site_name = '天创机器人'
    site_type = 'robot'
    language = 'zh-CN'
    source_title = 'tetraelc.com'
    source_name = 'tetraelc.com'
    source_category = '机器人'
    source_site = 'https://www.tetraelc.com'
    allowed_domains = ['tetraelc.com']
    entry_url = 'https://www.tetraelc.com'
    # 新闻栏目实测只有「公司动态」；其余导航栏目（产品/方案/合作/招聘/ESG/表单）
    # 不是新闻。首页作为入口，运行时仍按锚文本关键词发现新闻栏目。
    section_urls = ['https://www.tetraelc.com/lists/64.html']
    start_urls = ['https://www.tetraelc.com', 'https://www.tetraelc.com/lists/64.html']

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['tetraelc.com', '*.tetraelc.com'],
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

    # 每栏目分页安全上限（cat 64 实测 19 页即结束），超过时计入 stats 并告警。
    max_pages_per_section = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            key = self._canonical_url(url)
            if not key or key in self._seen_sections:
                continue
            self._seen_sections.add(key)
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self._on_list_error,
                dont_filter=True,
                meta={"depth": 0},
            )

    def parse(self, response):
        try:
            yield from self._parse_page(response)
        except Exception:
            self._stat("list_errors")
            self.logger.exception("列表页解析失败: %s", response.url)

    def _parse_page(self, response):
        self._stat("list_pages")
        # 首页/栏目页导航里只取新闻类栏目，其余导航（产品、方案、招聘、表单）不抓。
        for section_url in self._discover_sections(response):
            request = self._section_request(section_url)
            if request is not None:
                yield request
        for href, title in self._iter_list_items(response):
            request = self._article_request(
                urljoin(response.url, href), title, fallback=None
            )
            if request is not None:
                yield request
        cat_id = self._extract_cat_id(response)
        if cat_id:
            yield from self._pager_request(response, cat_id, page=2)

    def _discover_sections(self, response):
        for node in response.xpath(SECTION_LINK_XPATH):
            href = _clean(node.xpath("@href").get())
            label = _node_text(node)
            if not href or not label:
                continue
            lowered = label.lower()
            if not any(keyword in lowered for keyword in NEWS_SECTION_KEYWORDS):
                continue
            url = self._canonical_url(urljoin(response.url, href))
            if not url or not self._same_host(url):
                continue
            if not _SECTION_PATH_RE.match(urlparse(url).path):
                continue
            yield url

    def _section_request(self, url):
        key = self._canonical_url(url)
        if not key or key in self._seen_sections:
            return None
        self._seen_sections.add(key)
        self._stat("sections_seen")
        return scrapy.Request(
            key,
            callback=self.parse,
            errback=self._on_list_error,
            meta={"depth": 0},
        )

    def _iter_list_items(self, response):
        for node in response.xpath(LIST_ITEM_XPATH):
            href = _clean(node.xpath(LIST_LINK_XPATH).get())
            title = _clean(" ".join(node.xpath(LIST_TITLE_XPATH).getall()))
            if not title:
                title = _clean(node.xpath(".//img/@alt").get() or "")
            if href and title:
                yield href, title

    def _extract_cat_id(self, response):
        for node in response.xpath("//script/text()[contains(., 'cat_id')]"):
            text = node.get() or ""
            match = _CAT_ID_RE.search(text)
            if match:
                return match.group(1)
        return ""

    def _pager_request(self, response, cat_id, page):
        cat_id = str(cat_id or "").strip()
        if not cat_id:
            return
        page = int(page)
        if page > self.max_pages_per_section:
            self._stat("pagination_truncated")
            self.logger.warning(
                "栏目分页达到上限 %s 页，后续页未抓取: cat_id=%s",
                self.max_pages_per_section,
                cat_id,
            )
            return
        yield scrapy.Request(
            urljoin(response.url, _AJAX_PATH),
            method="POST",
            body=urlencode({"cat_id": cat_id, "page": str(page)}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            callback=self.parse_ajax,
            errback=self._on_ajax_error,
            dont_filter=True,
            meta={"cat_id": cat_id, "page": page},
        )

    def parse_ajax(self, response):
        try:
            yield from self._parse_ajax_page(response)
        except Exception:
            self._stat("ajax_errors")
            self.logger.exception("AJAX 分页解析失败: %s", response.url)

    def _parse_ajax_page(self, response):
        meta = getattr(response, "meta", None) or {}
        cat_id = str(meta.get("cat_id") or "")
        page = int(meta.get("page") or 0)
        try:
            payload = json.loads(response.text)
        except (TypeError, ValueError):
            self._stat("ajax_invalid_json")
            self.logger.warning(
                "AJAX 返回非 JSON: cat_id=%s page=%s", cat_id, page
            )
            return
        lists = payload.get("lists") if isinstance(payload, dict) else None
        if not lists:
            self._stat("ajax_end")
            return
        self._stat("ajax_pages")
        for entry in lists:
            if not isinstance(entry, dict):
                continue
            href = _clean(entry.get("url"))
            if not href and entry.get("cat_id") and entry.get("id"):
                href = f"/article/{entry.get('cat_id')}/{entry.get('id')}.html"
            if not href:
                self._stat("ajax_item_missing_url")
                continue
            fallback = {
                "title": _clean(entry.get("title")),
                "content_html": entry.get("content") or "",
                "author": _clean(entry.get("author")),
                "push_time": entry.get("push_time"),
                "thumb": _clean(entry.get("thumb")),
            }
            request = self._article_request(
                urljoin(response.url, href),
                _clean(entry.get("title")),
                fallback=fallback,
            )
            if request is not None:
                yield request
        yield from self._pager_request(response, cat_id, page=page + 1)

    def _article_request(self, url, title, fallback):
        canonical = self._canonical_url(url)
        if not canonical or not self._same_host(canonical):
            return None
        if not _ARTICLE_PATH_RE.match(urlparse(canonical).path):
            return None
        if canonical in self._seen_articles:
            self._stat("articles_duplicate")
            return None
        self._seen_articles.add(canonical)
        self._stat("articles_seen")
        return scrapy.Request(
            canonical,
            callback=self.parse_detail,
            errback=self._on_detail_error,
            meta={
                "list_title": _clean(title),
                "fallback": fallback or {},
            },
        )

    def parse_detail(self, response):
        meta = getattr(response, "meta", None) or {}
        try:
            item = self._build_item(
                response,
                meta.get("list_title") or "",
                meta.get("fallback") or {},
            )
        except Exception:
            self._stat("detail_errors")
            self.logger.exception("详情页解析失败: %s", response.url)
            return
        if item is not None:
            yield item

    def _build_item(self, response, list_title, fallback):
        url = self._canonical_url(response.url) or response.url
        title = (
            _first_text(response, DETAIL_TITLE_XPATH)
            or _clean(list_title)
            or _clean(fallback.get("title"))
        )
        if not title:
            self._stat("dropped_no_title")
            self.logger.warning("详情页缺少标题，已丢弃: %s", response.url)
            return None

        candidates = []
        raw_detail = self._extract_content_html(response)
        if raw_detail:
            candidates.append((raw_detail, False))
        raw_fallback = fallback.get("content_html") or ""
        if raw_fallback:
            candidates.append((raw_fallback, True))

        cleaned = ""
        text = ""
        for fragment, unescape in candidates:
            candidate_html = _clean_fragment(fragment, unescape=unescape)
            candidate_text = _fragment_text(candidate_html)
            if len(candidate_text) > len(text):
                cleaned, text = candidate_html, candidate_text
        if len(text) < 80:
            self._stat("dropped_short_content")
            self.logger.warning(
                "正文过短(%s 字符)，已丢弃: %s", len(text), response.url
            )
            return None

        markdown = html_to_markdown(cleaned, url).strip() or text
        images = [
            image
            for image in html_images(cleaned, url)
            if image.startswith(("http://", "https://"))
        ]
        thumb = _clean(fallback.get("thumb"))
        if not images and thumb.startswith(("http://", "https://")):
            images = [thumb]
        publish_time = self._extract_date(response, fallback)
        author = self._extract_author(response, fallback)
        return {
            "title": title[:300],
            "url": url,
            "content": text,
            "content_md": markdown,
            "summary": text[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": publish_time,
            "author": author,
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": (urlparse(url).hostname or "").lower().removeprefix("www."),
        }

    def _extract_content_html(self, response):
        first_match = ""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                raw = node.get() or ""
                if not raw:
                    continue
                if not first_match:
                    first_match = raw
                cleaned = _clean_fragment(raw)
                if len(_fragment_text(cleaned)) >= 80:
                    return raw
        return first_match

    def _extract_date(self, response, fallback):
        for xpath in DETAIL_DATE_XPATH + DATE_META_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        head = response.text[:30000] if response.text else ""
        for match in re.finditer(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            head,
        ):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return _normalize_epoch(fallback.get("push_time"))

    def _extract_author(self, response, fallback):
        for xpath in AUTHOR_XPATH:
            for value in response.xpath(xpath).getall():
                text = _clean(value)
                if not text:
                    continue
                match = re.search(r"作者\s*[:：]\s*([^|｜\s]{1,40})", text)
                if match:
                    text = match.group(1)
                text = text.strip(" |｜,，;；")
                if text and len(text) <= 40 and "发布" not in text and "来源" not in text:
                    return text
        return _clean(fallback.get("author"))

    def _after_detail_failure(self, failure):
        request = failure.request
        self._stat("detail_errors")
        self.logger.warning(
            "详情页请求失败: %s (%s)", request.url, failure.value
        )
        fallback = (request.meta or {}).get("fallback") or {}
        raw_fallback = fallback.get("content_html") or ""
        if not raw_fallback:
            return None
        title = _clean((request.meta or {}).get("list_title")) or _clean(
            fallback.get("title")
        )
        if not title:
            self._stat("dropped_no_title")
            return None
        cleaned = _clean_fragment(raw_fallback, unescape=True)
        text = _fragment_text(cleaned)
        if len(text) < 80:
            self._stat("dropped_short_content")
            return None
        url = self._canonical_url(request.url) or request.url
        markdown = html_to_markdown(cleaned, url).strip() or text
        images = [
            image
            for image in html_images(cleaned, url)
            if image.startswith(("http://", "https://"))
        ]
        thumb = _clean(fallback.get("thumb"))
        if not images and thumb.startswith(("http://", "https://")):
            images = [thumb]
        return {
            "title": title[:300],
            "url": url,
            "content": text,
            "content_md": markdown,
            "summary": text[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": _normalize_epoch(fallback.get("push_time")),
            "author": _clean(fallback.get("author")),
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": (urlparse(url).hostname or "").lower().removeprefix("www."),
        }

    def _on_detail_error(self, failure):
        item = self._after_detail_failure(failure)
        if item is not None:
            yield item

    def _on_list_error(self, failure):
        self._stat("list_errors")
        self.logger.warning(
            "列表页请求失败: %s (%s)", failure.request.url, failure.value
        )

    def _on_ajax_error(self, failure):
        self._stat("ajax_errors")
        self.logger.warning(
            "AJAX 分页请求失败: %s (%s)", failure.request.url, failure.value
        )

    @staticmethod
    def _canonical_url(url):
        if not url:
            return ""
        absolute = urljoin(_SITE_URL, str(url).strip())
        parsed = urlparse(absolute)
        scheme = (parsed.scheme or "https").lower()
        if scheme not in ("http", "https"):
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        netloc = host
        if parsed.port:
            netloc = f"{host}:{parsed.port}"
        path = re.sub(r"/{2,}", "/", parsed.path or "/")
        if path != "/":
            path = path.rstrip("/")
        query = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            lowered = key.lower()
            if lowered.startswith("utm_") or lowered in _TRACKING_PARAMS:
                continue
            query.append((key, value))
        query.sort()
        return urlunparse(
            (scheme, netloc, path, "", urlencode(query, doseq=True), "")
        )

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.")
            or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _stat(self, key, value=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(f"126_tetraelc_com/{key}", value)
