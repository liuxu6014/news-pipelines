"""prci.org（Pipeline Research Council International）独立 XPath 爬虫。

站点：https://prci.org/（www.prci.org 301 到 prci.org）
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown，不继承任何
项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实页面结构（2026-10 Common Crawl 快照核对）：
- 新闻栏目：/news-and-info/（Divi 博客模块），分页 /news-and-info/page/N/?et_blog
- 新闻分类：/category/news-and-media/（分类归档），分页 /category/news-and-media/page/N/
- 列表项：div.et_pb_blog_grid 或 div#left-area 下的 article.et_pb_post，
  标题在 h2.entry-title > a，日期在 span.published
- 详情正文：div.et_pb_post_content（Divi 文章正文模块）
- 标题：div.et_pb_title_container > h1.entry-title
- 时间：meta[property=article:published_time]（ISO，带时区）
- 作者：meta[name=author]
"""
import copy
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import scrapy
from lxml import etree

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_EN_DATE_RE = re.compile(
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2}),?\s+(20\d{2})",
    re.I,
)
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# 站点真实 XPath（全部来自 2026-10 Common Crawl 快照）。
LIST_ITEM_XPATH = (
    "//div[contains(@class,'et_pb_blog_grid')]//article[contains(@class,'et_pb_post')]"
    " | //div[@id='left-area']//article[contains(@class,'et_pb_post')]"
)
LIST_TITLE_XPATH = ".//h2[contains(@class,'entry-title')]/a"
LIST_DATE_XPATH = ".//*[contains(@class,'published')]/text()"
PAGINATION_XPATH = (
    "//div[contains(@class,'pagination')]"
    "//a[contains(normalize-space(.), 'Older') or contains(normalize-space(.), '下一页')]"
)
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'et_pb_title_container')]//h1[contains(@class,'entry-title')]//text()",
    "//h1[contains(@class,'entry-title')]//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'et_pb_post_content')]",
    "//article[contains(@class,'et_pb_post')]//div[contains(@class,'et_pb_text_inner')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='publishdate']/@content",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
)
_JSONLD_DATE_RE = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')

# 正文内噪声区块（class/id 命中即整块剔除）。
_NOISE_RE = re.compile(
    r"(?:^|[\s_-])(nav|navbar|navigation|menu|sidebar|side-bar|aside|footer|header|"
    r"breadcrumb|related|recommend|recommended|share|sharing|social|comment|comments|"
    r"advert|advertisement|ads?|banner|popup|modal|subscribe|newsletter|pagination|"
    r"widget|tags?)(?:$|[\s_-])",
    re.I,
)
_BLOCK_MARKERS = (
    "cf-error-details",
    "web server is returning an unknown error",
    "just a moment",
    "attention required",
    "checking your browser",
    "incapsula",
    "request unsuccessful",
    "captcha",
    "access denied",
    "cloudflare ray id",
)
_BLOCK_STATUS = {202, 401, 403, 405, 412, 418, 429, 451, 503, 520, 521, 522, 523, 524}
_TRACKING_KEYS = {
    "spss", "fbclid", "gclid", "gclsrc", "msclkid", "mc_cid", "mc_eid",
    "_ga", "et_blog", "ref", "source",
}
_SECTION_PATH_MARKERS = (
    "/category/", "/author/", "/tag/", "/page/", "/wp-", "/feed",
    "/event/", "/events/", "/webinar/",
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
    """统一成 %Y-%m-%d %H:%M:%S 或 %Y-%m-%d。"""
    text = _clean(value)
    if not text:
        return ""
    iso = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(iso)
        if parsed.hour or parsed.minute or parsed.second:
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
        return parsed.strftime("%Y-%m-%d")
    except ValueError:
        pass
    match = _DATE_RE.search(text)
    if match:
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
    match = _EN_DATE_RE.search(text)
    if match:
        month = _MONTHS.get(match.group(1).lower()[:3])
        if month:
            try:
                return datetime(int(match.group(3)), month, int(match.group(2))).strftime(
                    "%Y-%m-%d"
                )
            except ValueError:
                return ""
    return ""


def _canonical_url(url):
    """去 fragment、去跟踪参数、统一 host 与末尾斜杠。"""
    parts = urlsplit(url.strip())
    scheme = (parts.scheme or "https").lower()
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ""
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if not path.startswith("/"):
        path = "/" + path
    last = path.rsplit("/", 1)[-1]
    if path != "/" and not path.endswith("/") and "." not in last:
        path += "/"
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_KEYS
    ]
    return urlunsplit((scheme, host, path, urlencode(query), ""))


def _prune_content(node):
    """复制正文节点并剔除导航/侧栏/相关阅读/分享/评论等噪声区块。"""
    el = copy.deepcopy(node.root)
    for tag in ("nav", "aside", "footer", "header", "form", "iframe", "script", "style", "noscript", "button"):
        etree.strip_elements(el, tag, with_tail=False)
    for child in el.xpath(".//*[@class or @id]"):
        marker = f"{child.get('class') or ''} {child.get('id') or ''}".strip()
        if marker and _NOISE_RE.search(marker):
            parent = child.getparent()
            if parent is not None:
                parent.remove(child)
    return el


_SYNCED_SECTION_URLS = [
    'https://www.prci.org/events#conferences',
    'https://www.prci.org/prci-academy/',
    'https://www.prci.org/',
    'https://prci.org/research-report-library/',
]

class XPathPrciOrgSpider(scrapy.Spider):
    name = '143_prci_org'
    site_id = 'prci.org'
    site_name = '国际管道研究委员会'
    site_type = 'ip'
    language = 'en'
    source_title = 'prci.org'
    source_name = 'prci.org'
    source_category = '知识产权与对外交流'
    source_site = 'https://prci.org/'
    allowed_domains = ['prci.org']
    entry_url = 'https://prci.org/'
    section_urls = [
        'https://prci.org/news-and-info/',
        'https://prci.org/category/news-and-media/',
    ]
    start_urls = [
        'https://prci.org/news-and-info/',
        'https://prci.org/category/news-and-media/',
    ]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['prci.org', '*.prci.org'],
        # 瑞数/Incapsula/JS 壳等反爬，用 Playwright 真实浏览器渲染。
        "PLAYWRIGHT_HOSTS": ['prci.org', '*.prci.org'],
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

    # 每个栏目最多翻 200 页；不使用全局 URL 预算截断分页。
    max_list_pages = 200
    max_blocked_retries = 1

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._local_counts = {}

    async def start(self):
        for url in self.start_urls:
            canonical = _canonical_url(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                canonical,
                callback=self.parse_list,
                meta={"page": 1, "section": canonical},
            )

    # ---------- 列表页 ----------
    def parse_list(self, response):
        try:
            if self._is_blocked(response):
                yield from self._retry_blocked(response, self.parse_list)
                return
            if not self._is_html(response):
                self._inc("prci/list_non_html")
                self.logger.warning("列表页非 HTML，跳过：%s (%s)", response.url, response.status)
                return

            page = int(response.meta.get("page", 1))
            section = response.meta.get("section") or response.url
            nodes = response.xpath(LIST_ITEM_XPATH)
            self._inc("prci/list_pages")
            if not nodes:
                self._inc("prci/list_empty")
                self.logger.warning(
                    "列表页未命中 article.et_pb_post，可能是反爬或模板变更：%s", response.url
                )
                return

            for node in nodes:
                title = _clean(
                    " ".join(node.xpath(LIST_TITLE_XPATH + "//text()").getall())
                )
                href = (
                    node.xpath(LIST_TITLE_XPATH + "/@href").get()
                    or node.xpath(".//a[@href]/@href").get()
                    or ""
                ).strip()
                if not href:
                    continue
                url = _canonical_url(urljoin(response.url, href))
                if not url or not self._same_host(url) or not self._is_article_url(url):
                    continue
                if url in self._seen_articles:
                    continue
                self._seen_articles.add(url)
                list_date = _clean(" ".join(node.xpath(LIST_DATE_XPATH).getall()))
                self._inc("prci/articles_enqueued")
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section": section,
                    },
                )

            # 显式分页：只跟随“Older Entries”，超出上限记录截断。
            next_href = response.xpath(PAGINATION_XPATH + "/@href").get()
            if not next_href:
                self._inc("prci/list_last_page")
                self.logger.info("栏目已到最后一页：%s (page=%s)", response.url, page)
                return
            next_raw = urljoin(response.url, next_href).split("#", 1)[0]
            next_url = _canonical_url(next_raw)
            if not next_url:
                return
            if page >= self.max_list_pages:
                self._inc("prci/list_pages_truncated")
                self.logger.warning(
                    "栏目分页达到上限 %s，后续页被截断：%s", self.max_list_pages, response.url
                )
                return
            if next_url in self._seen_sections:
                return
            self._seen_sections.add(next_url)
            # 请求保留站点原始分页 URL（Divi 的 ?et_blog 不参与去重，但请求时要保留）。
            yield scrapy.Request(
                next_raw,
                callback=self.parse_list,
                meta={"page": page + 1, "section": section},
            )
        except Exception:  # 单页失败不能拖垮整站
            self._inc("prci/list_errors")
            self.logger.exception("解析列表页失败：%s", response.url)

    # ---------- 详情页 ----------
    def parse_detail(self, response):
        try:
            if self._is_blocked(response):
                yield from self._retry_blocked(response, self.parse_detail)
                return
            if not self._is_html(response):
                self._inc("prci/detail_non_html")
                return

            content_nodes = []
            for xpath in DETAIL_CONTENT_XPATH:
                content_nodes = response.xpath(xpath)
                if content_nodes:
                    break
            if not content_nodes:
                self._inc("prci/detail_no_content")
                self.logger.warning("详情页未命中正文容器：%s", response.url)
                return

            pruned = _prune_content(content_nodes[0])
            content_html = etree.tostring(pruned, encoding="unicode", method="html")
            content = _clean(" ".join(pruned.itertext()))
            if len(content) < 80:
                self._inc("prci/detail_too_short")
                self.logger.warning(
                    "正文过短(%s字)，丢弃：%s", len(content), response.url
                )
                return

            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)

            title = _first_text(response, DETAIL_TITLE_XPATH)
            if not title:
                title = _clean(response.xpath("//meta[@property='og:title']/@content").get())
                title = re.sub(r"\s*[-|]\s*PRCI\s*$", "", title, flags=re.I)
            if not title:
                title = _clean(response.meta.get("list_title"))

            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            publish_time = self._extract_date(response)
            if not publish_time:
                publish_time = _normalize_date(response.meta.get("list_date"))

            self._inc("prci/items_scraped")
            yield {
                "title": title[:300],
                "url": response.url,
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
                "domain": (urlsplit(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception:  # 单篇失败不能拖垮整站
            self._inc("prci/detail_errors")
            self.logger.exception("解析详情页失败：%s", response.url)

    # ---------- 工具 ----------
    def _is_blocked(self, response):
        if response.status in _BLOCK_STATUS:
            return True
        # Playwright 中间件会把挑战页包装成 200，必须靠正文特征识别。
        head = (response.text or "")[:8000].lower()
        return any(marker in head for marker in _BLOCK_MARKERS)

    def _retry_blocked(self, response, callback):
        retry = int(response.meta.get("blocked_retry", 0))
        self._inc("prci/blocked_pages")
        self.logger.warning(
            "命中反爬/挑战页：%s status=%s retry=%s", response.url, response.status, retry
        )
        if retry >= self.max_blocked_retries:
            self._inc("prci/blocked_give_up")
            return
        meta = dict(response.meta)
        meta["blocked_retry"] = retry + 1
        yield scrapy.Request(
            response.url, callback=callback, dont_filter=True, meta=meta
        )

    @staticmethod
    def _is_html(response):
        content_type = (response.headers.get("Content-Type") or b"").decode("latin-1").lower()
        return not content_type or "html" in content_type

    def _same_host(self, url):
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == d.removeprefix("www.") or host.endswith("." + d.removeprefix("www."))
            for d in self.allowed_domains
        )

    @staticmethod
    def _is_article_url(url):
        path = urlsplit(url).path
        if not path or path == "/" or _BINARY_EXT.search(path):
            return False
        if any(marker in path for marker in _SECTION_PATH_MARKERS):
            return False
        return bool(re.search(r"/[^/]+/?$", path))

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for script in response.xpath("//script[@type='application/ld+json']/text()").getall():
            match = _JSONLD_DATE_RE.search(script)
            if match:
                normalized = _normalize_date(match.group(1))
                if normalized:
                    return normalized
        return ""

    def _inc(self, key, count=1):
        try:
            self.crawler.stats.inc_value(key, count=count)
        except Exception:  # crawler 尚未挂载时退回本地计数
            self._local_counts[key] = self._local_counts.get(key, 0) + count

    def _stat(self, key):
        """优先读 Crawler 统计（运行期计数在 stats），离线/未挂载时回落本地计数。"""
        try:
            value = self.crawler.stats.get_value(key)
        except Exception:  # crawler 尚未挂载
            value = None
        if value is None:
            return self._local_counts.get(key, 0)
        return value

    def closed(self, reason):
        summary = {
            "list_pages": self._stat("prci/list_pages"),
            "articles_enqueued": self._stat("prci/articles_enqueued"),
            "items_scraped": self._stat("prci/items_scraped"),
            "detail_too_short": self._stat("prci/detail_too_short"),
            "blocked_pages": self._stat("prci/blocked_pages"),
            "list_errors": self._stat("prci/list_errors"),
            "detail_errors": self._stat("prci/detail_errors"),
        }
        self.logger.info("143_prci_org 抓取统计：%s reason=%s", summary, reason)
