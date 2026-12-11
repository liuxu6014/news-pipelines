"""油气储运网（youqichuyun.com）独立 XPath 爬虫。

站点为 Discuz! X3 门户，页面编码 GBK。栏目列表由
``portal.php?mod=list&catid=N`` 提供（catid=3 储运大学、4 储运导师、
5 石油新闻、6 石油公司），另有 ``/menhu/chuyunjieshao/`` 储运介绍栏目。
列表分页为 ``&page=K``；详情页规范地址为 ``/article-<aid>-1.html``。

全部解析均使用 ``response.xpath(...)``；不继承任何项目级爬虫基类。
真实页面结构证据见 ``run_state/probe/144_youqichuyun_com/``。
"""
import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_TOTAL_PAGES_RE = re.compile(r"(?:共\s*)?(\d+)\s*页")
_PAGE_NUM_RE = re.compile(r"[?&](?:amp;)?page=(\d+)")
_DETAIL_PATH_RE = re.compile(r"/article-(\d+)-1\.html$")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)

# 只剔除明确的跟踪参数，保留 Discuz 的 mod/catid/page/aid。
_TRACKING_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "spss", "scm", "share_source", "share_medium", "_t", "from",
}
# 正文内需要剔除的区块标签。
_JUNK_TAGS = ("script", "style", "noscript", "iframe", "nav", "footer", "aside", "form")
# 正文内需要剔除的 class / id 关键字（不含 "ad"，避免误伤 header）。
_JUNK_XPATH = (
    ".//*[contains(@class,'related') or contains(@class,'recommend')"
    " or contains(@class,'comment') or contains(@class,'share')"
    " or contains(@class,'advert') or contains(@class,'sidebar')"
    " or contains(@class,'copyright') or contains(@id,'comment')]"
)

# 列表项：dl.bbda > dt.xs2 > a；日期在 dd > span.xg1。
LIST_ITEM_XPATH = "//dl[contains(@class,'bbda')]"
LIST_LINK_XPATH = "./dt[contains(@class,'xs2')]/a/@href"
LIST_TITLE_XPATH = "./dt[contains(@class,'xs2')]/a//text()"
# 详情页真实结构（article-1-1.html / article-1185-1.html 均为同一模板）。
DETAIL_TITLE_XPATH = "//h1[contains(@class,'ph')][1]"
DETAIL_META_XPATH = "//div[contains(@class,'h') and contains(@class,'hm')]/p[contains(@class,'xg1')][1]"
DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'h') and contains(@class,'hm')]/p[contains(@class,'xg1')]"
    "//a[contains(@href,'space-uid-')]/text()",
    "//p[contains(@class,'xg1')]//a[contains(@href,'space-uid-')]/text()",
)
DETAIL_SUMMARY_XPATH = "//div[@class='s'][1]/div[1]"
# 正文容器按优先级命中，均来自真实页面；不做“全页最长节点”猜测。
DETAIL_CONTENT_XPATH = (
    "//td[@id='article_content'][1]",
    "//div[contains(@class,'d')]//td[@id='article_content'][1]",
)
# 仅在 td#article_content 缺失时兜底，取真实的正文外层 div.d（精确 class，避免命中 btda 等空节点）。
DETAIL_FALLBACK_CONTENT_XPATH = "//div[@class='d'][1]"
DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
)

# 栏目定义：(key, 栏目名, 列表页 URL)。分页由列表页内的 page=K 显式展开。
SECTIONS = (
    ("news", "石油新闻", "https://www.youqichuyun.com/portal.php?mod=list&catid=5"),
    ("company", "石油公司", "https://www.youqichuyun.com/portal.php?mod=list&catid=6"),
    ("university", "储运大学", "https://www.youqichuyun.com/portal.php?mod=list&catid=3"),
    ("mentor", "储运导师", "https://www.youqichuyun.com/portal.php?mod=list&catid=4"),
    ("intro", "储运介绍", "https://www.youqichuyun.com/menhu/chuyunjieshao/"),
    ("topic", "综合专题", "https://www.youqichuyun.com/menhu/chuyunzhuanti/"),
)
SECTION_URLS = tuple(url for _, _, url in SECTIONS)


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
    match = _DATE_RE.search(text)
    if not match:
        return ""
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    try:
        return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _canonical_url(url, base_url=""):
    """规范化 URL：去 fragment、去跟踪参数、aid 详情统一为 article-N-1.html。"""
    url = _clean(url).replace("&amp;", "&")
    if not url:
        return ""
    url = urljoin(base_url or "", url).split("#", 1)[0].strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    host = parsed.netloc.lower()
    path = parsed.path or "/"
    query = parse_qs(parsed.query, keep_blank_values=False)

    if path.rstrip("/").endswith("/portal.php") or path.rstrip("/") == "/portal.php":
        aid = (query.get("aid") or [""])[0]
        mod = (query.get("mod") or [""])[0]
        if aid.isdigit() and mod == "view":
            return f"{parsed.scheme}://{host}/article-{aid}-1.html"
        # 列表页统一去掉首尾多余参数，只保留 mod/catid/page。
        kept = {k: v for k, v in query.items() if k in ("mod", "catid", "page")}
        query = kept

    query = {k: v for k, v in query.items() if k.lower() not in _TRACKING_KEYS}
    qs = urlencode(sorted((k, vv) for k, values in query.items() for vv in values))
    if path != "/":
        path = path.rstrip("/")
    return urlunparse((parsed.scheme, host, path, "", qs, ""))


def _clean_content_html(html_fragment):
    """剔除正文片段内的脚本/导航/推荐/评论等节点，返回 (html, text)。"""
    html_fragment = (html_fragment or "").strip()
    if not html_fragment:
        return "", ""
    try:
        root = lxml_html.fromstring(html_fragment)
    except (etree.ParserError, ValueError):
        return html_fragment, ""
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
    'https://www.youqichuyun.com/portal.php',
]

class XPathYouqichuyunComSpider(scrapy.Spider):
    name = "144_youqichuyun_com"
    site_id = "youqichuyun.com"
    site_name = "油气储运网"
    site_type = "news"
    language = "zh-CN"
    source_title = "油气储运网"
    source_name = "油气储运网"
    source_category = "石油新闻"
    source_site = "https://www.youqichuyun.com/"
    allowed_domains = ["youqichuyun.com"]
    entry_url = "https://www.youqichuyun.com/"
    section_urls = list(SECTION_URLS)
    start_urls = list(SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["youqichuyun.com", "*.youqichuyun.com"],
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

    # 每个栏目最多展开 200 页；超出部分记录截断，绝不使用全局 URL 预算截断分页。
    max_pages_per_section = 200
    _SECTION_BY_URL = {url: (key, name) for key, name, url in SECTIONS}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_detail = set()
        self._seen_list = set()

    async def start(self):
        for url in self.start_urls:
            section_key, section_name = self._SECTION_BY_URL.get(url, ("", ""))
            yield scrapy.Request(
                url,
                callback=self.parse,
                meta={"page": 1, "section_key": section_key, "section_name": section_name},
                dont_filter=True,
            )

    def parse(self, response):
        """栏目列表页：解析文章链接并按真实 page=K 显式展开分页。"""
        try:
            if response.status != 200:
                self._inc("list_bad_status")
                self.logger.warning("list bad status %s url=%s", response.status, response.url)
                return
            page = int(response.meta.get("page", 1))
            section_key = response.meta.get("section_key", "")
            section_name = response.meta.get("section_name", "") or self.source_category
            base_url = self._section_base_url(response, section_key)

            for url, title in self._iter_list_items(response):
                canonical = _canonical_url(url, response.url)
                if not canonical or not self._same_host(canonical):
                    continue
                if not self._is_detail_url(canonical):
                    continue
                if canonical in self._seen_detail:
                    self._inc("detail_duplicate")
                    continue
                self._seen_detail.add(canonical)
                yield scrapy.Request(
                    canonical,
                    callback=self.parse_detail,
                    meta={"list_title": title, "section_name": section_name},
                )

            if page != 1 or not base_url:
                return
            total = self._discover_total_pages(response)
            cap = int(self.max_pages_per_section)
            if total > cap:
                self._inc("list_pages_truncated", total - cap)
                self.logger.warning(
                    "section %s has %s pages, truncated to %s", section_name, total, cap
                )
            total = min(total, cap)
            for next_page in range(2, total + 1):
                list_url = self._page_url(base_url, next_page)
                if not list_url or list_url in self._seen_list:
                    continue
                self._seen_list.add(list_url)
                yield scrapy.Request(
                    list_url,
                    callback=self.parse,
                    meta={
                        "page": next_page,
                        "section_key": section_key,
                        "section_name": section_name,
                    },
                )
        except Exception as exc:
            self._inc("list_parse_errors")
            self.logger.warning("list parse failed url=%s err=%r", response.url, exc)

    def parse_detail(self, response):
        """详情页：标题/作者/时间/完整正文/图片。"""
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

            title = self._extract_title(response)
            content_node = self._extract_content_node(response)
            content_html, content = _clean_content_html(content_node.get() if content_node else "")
            if len(content) < 80:
                self._inc("detail_dropped_short")
                self.logger.debug("detail too short (%s) url=%s", len(content), response.url)
                return

            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            summary = self._extract_summary(response) or content[:400]
            author = self._extract_author(response)
            section_name = response.meta.get("section_name") or self.source_category
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
            self._inc("detail_ok")
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": summary[:500],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_date(response),
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": section_name,
                "domain": host,
            }
        except Exception as exc:
            self._inc("detail_parse_errors")
            self.logger.warning("detail parse failed url=%s err=%r", response.url, exc)

    # ---- 列表 ----
    def _iter_list_items(self, response):
        nodes = response.xpath(LIST_ITEM_XPATH)
        if nodes:
            for node in nodes:
                href = (node.xpath(LIST_LINK_XPATH).get() or "").strip()
                title = _clean(" ".join(node.xpath(LIST_TITLE_XPATH).getall()))
                if href:
                    yield href, title
            return
        # 兜底：页面若改版为普通 article 链接列表。
        for anchor in response.xpath("//a[contains(@href,'article-')]"):
            href = (anchor.xpath("@href").get() or "").strip()
            title = _node_text(anchor)
            if href:
                yield href, title

    def _section_base_url(self, response, section_key):
        for key, _, url in SECTIONS:
            if key == section_key:
                return url
        return ""

    def _page_url(self, base_url, page):
        if page <= 1:
            return _canonical_url(base_url, base_url)
        return _canonical_url(f"{base_url}{'&' if '?' in base_url else '?'}page={page}", base_url)

    def _discover_total_pages(self, response):
        pg_hrefs = response.xpath("//div[contains(@class,'pg')]//a/@href").getall()
        numbers = [int(n) for n in _PAGE_NUM_RE.findall(" ".join(pg_hrefs))]
        total = max(numbers) if numbers else 1
        text = _clean(" ".join(response.xpath("//div[contains(@class,'pg')]//text()").getall()))
        match = _TOTAL_PAGES_RE.search(text)
        if match:
            total = max(total, int(match.group(1)))
        if total <= 1:
            next_href = response.xpath(
                "//div[contains(@class,'pg')]//a[contains(@class,'nxt')]/@href"
            ).get()
            if next_href:
                match = _PAGE_NUM_RE.search(next_href)
                total = int(match.group(1)) if match else 2
        return max(total, 1)

    # ---- 详情 ----
    def _extract_title(self, response):
        node = response.xpath(DETAIL_TITLE_XPATH)
        if node:
            title = _clean(" ".join(node[0].xpath(".//text()").getall()))
            if title:
                return title
        meta_title = _first_text(response, ("//meta[@property='og:title']/@content",))
        return meta_title or _clean(response.meta.get("list_title"))

    def _extract_author(self, response):
        for xpath in DETAIL_AUTHOR_XPATH:
            for value in response.xpath(xpath).getall():
                author = _clean(value)
                if author:
                    return author
        meta_text = _clean(" ".join(response.xpath(DETAIL_META_XPATH + "//text()").getall()))
        match = re.search(r"发布者\s*[:：]\s*([^\s|]+)", meta_text)
        return _clean(match.group(1)) if match else ""

    def _extract_date(self, response):
        for value in response.xpath(DETAIL_META_XPATH + "//text()").getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        for xpath in DEFAULT_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        body_text = response.text[:30000] if hasattr(response, "text") else ""
        match = re.search(
            r"(?:发布时间|发布日期|日期|时间|发布者)[^\d]{0,20}"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            body_text,
        )
        return _normalize_date(match.group(1)) if match else ""

    def _extract_summary(self, response):
        node = response.xpath(DETAIL_SUMMARY_XPATH)
        if not node:
            return ""
        text = _node_text(node[0])
        return _clean(re.sub(r"^摘要\s*[:：]\s*", "", text))

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            node = response.xpath(xpath)
            if node and len(_node_text(node[0])) >= 80:
                return node[0]
        node = response.xpath(DETAIL_FALLBACK_CONTENT_XPATH)
        if node and len(_node_text(node[0])) >= 80:
            return node[0]
        return None

    # ---- 工具 ----
    def _is_detail_url(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_DETAIL_PATH_RE.search(path))

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _inc(self, key, value=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            with contextlib.suppress(Exception):
                stats.inc_value(key, value)
