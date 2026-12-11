"""'nengyuanjie.net'（中国能源网 / 新能源）独立 XPath 爬虫。

站点：'https://www.nengyuanjie.net/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 探测，快照见 run_state/probe/116_nengyuanjie_net/）：
- 栏目列表：``https://www.nengyuanjie.net/channel/<id>.html`` 与
  ``https://www.nengyuanjie.net/series/<slug>.html``（中国火电/风电等系列），
  列表项 ``div.channel-left > div.lists > div.li``，标题锚点 ``.//h3/a``；
  “能源界大讲堂”使用 ``div.video_list > ul.lists > li`` 布局。
- 分页：同一路径加 ``?page=N``（第 1 页无参数，``div.pagecode`` 给出总页数）。
- 详情：``https://www.nengyuanjie.net/article/<digits>.html``。
- 正文：``div.art-show > div.content``；标题 ``h1.art-title``；
  时间/来源在 ``div.art-show > span.desc`` 的首段文本里。
"""
import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

_BASE_HOST = "www.nengyuanjie.net"
_BASE_URL = "https://www.nengyuanjie.net/"

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)"
)
_ARTICLE_RE = re.compile(r"^/article/\d+\.html$")
_PAGE_PARAM_RE = re.compile(r"[?&]page=(\d+)")
_AUTHOR_RE = re.compile(r"作者\s*[:：]\s*([^\s&|｜,，；;]{1,40})")
_SOURCE_RE = re.compile(r"(?:来源|信息来源|稿源)\s*[:：]\s*([^\s&|｜]{1,80})")

# ---- 站点真实选择器（已用 run_state/probe/116_nengyuanjie_net/ 快照验证）----
LIST_ITEM_XPATHS = (
    "//div[contains(@class,'channel-left')]//div[@class='lists']/div[@class='li']",
    "//div[@class='lists']/div[@class='li']",
    # “能源界大讲堂”栏目为视频列表布局。
    "//div[contains(@class,'video_list')]//ul[contains(@class,'lists')]/li",
)
LIST_ANCHOR_XPATH = ".//h3/a[@href]"
LIST_FALLBACK_ANCHOR_XPATH = ".//a[contains(@href,'/article/')][@href]"

DETAIL_TITLE_XPATH = (
    "//h1[contains(@class,'art-title')]//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'art-show')]/div[@class='content']",
    "//div[@class='content']",
)
DETAIL_DESC_XPATH = (
    "//div[contains(@class,'art-show')]/span[contains(@class,'desc')]//text()",
    "//span[contains(@class,'desc')]//text()",
)
DETAIL_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='publishdate']/@content",
    "//meta[@name='PubDate']/@content",
    "//time/@datetime",
)
DETAIL_AUTHOR_META_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@name='Author']/@content",
)
DETAIL_SOURCE_META_XPATH = (
    "//meta[@name='source']/@content",
    "//meta[@name='ContentSource']/@content",
)

# 正文容器内需要剔除的模板/脚本/分享/推荐/评论节点。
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
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'tuijian')]",
    ".//*[contains(@class,'xgyd')]",
)

# 按叶子块级节点分段，避免正文被压平成一行。
_BLOCK_XPATH = (
    ".//*[self::p or self::div or self::li or self::tr or self::h1 or self::h2 "
    "or self::h3 or self::h4 or self::h5 or self::h6]"
    "[not(descendant::p) and not(descendant::div) and not(descendant::li) "
    "and not(descendant::tr) and not(descendant::h1) and not(descendant::h2) "
    "and not(descendant::h3) and not(descendant::h4) and not(descendant::h5) "
    "and not(descendant::h6)]"
)

# 首页导航/右侧分类导航中出现的全部内容栏目（频道 id 5~54，剔除空号）。
_SECTION_IDS = (
    5, 6, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 28,
    33, 34, 35, 45, 46, 48, 49, 50, 51, 52, 53, 54,
)
# 首页导航的“系列”栏目（真实列表页，结构与频道页一致，均带 ?page=N 分页）。
_SERIES_SLUGS = (
    "chuneng", "dianwang", "fengdian", "guangfu", "guangre", "hedian",
    "huanbao", "huodian", "jieneng", "meitan", "nengyuanhulianwang",
    "nengyuanjinrong", "qingneng", "shuidian", "xinnengyuanqiche", "youqi",
)
_SECTION_URLS = [
    f"https://www.nengyuanjie.net/channel/{channel_id}.html"
    for channel_id in _SECTION_IDS
] + [
    f"https://www.nengyuanjie.net/series/{slug}.html"
    for slug in _SERIES_SLUGS
]


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _text_of(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean("".join(parts))


def _block_text(node):
    """按块级节点提取正文纯文本，保留段落换行（含容器首段直出文本）。"""
    if node is None:
        return ""
    lines = []
    direct = node.xpath(
        "./text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    direct_text = _clean("".join(direct))
    if direct_text:
        lines.append(direct_text)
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


def _sanitize_author(value):
    text = _clean(value)
    if not text:
        return ""
    if _DATE_RE.search(text) or re.search(r"\d{1,2}月\d{1,2}日", text):
        return ""
    if any(marker in text for marker in ("来源", "编辑", "责任编辑", "发布时间", "浏览")):
        return ""
    if len(text) > 40:
        return ""
    if not re.search(r"[一-鿿A-Za-z]", text):
        return ""
    return text


def _drop_boilerplate(node):
    """删除正文容器内的模板/分享/推荐/评论节点，返回同一节点。"""
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    for comment in list(node.xpath(".//comment()")):
        root = getattr(comment, "root", None)
        if root is None:
            continue
        parent = root.getparent()
        if parent is not None:
            with contextlib.suppress(AttributeError, AssertionError, ValueError):
                parent.remove(root)
    return node


_SYNCED_SECTION_URLS = [
    'http://www.nengyuanjie.net/series/youqi.html',
    'http://www.nengyuanjie.net/series/meitan.html',
    'http://www.nengyuanjie.net/series/huodian.html',
    'http://www.nengyuanjie.net/series/dianwang.html',
    'http://www.nengyuanjie.net/series/chuneng.html',
    'http://www.nengyuanjie.net/series/jieneng.html',
    'http://www.nengyuanjie.net/series/huanbao.html',
    'http://www.nengyuanjie.net/series/hedian.html',
    'http://www.nengyuanjie.net/series/fengdian.html',
    'http://www.nengyuanjie.net/series/guangfu.html',
    'http://www.nengyuanjie.net/series/guangre.html',
    'http://www.nengyuanjie.net/series/shuidian.html',
    'http://www.nengyuanjie.net/series/nengyuanhulianwang.html',
    'http://www.nengyuanjie.net/series/xinnengyuanqiche.html',
    'http://www.nengyuanjie.net/series/nengyuanjinrong.html',
    'http://www.nengyuanjie.net/series/qingneng.html',
    'https://www.nengyuanjie.net/',
    'https://www.nengyuanjie.net/tag/105.html',
    'https://www.nengyuanjie.net/tag/106.html',
    'https://www.nengyuanjie.net/tag/145.html',
    'https://www.nengyuanjie.net/tag/260.html',
    'https://www.nengyuanjie.net/tag/296.html',
]

class XPathNengyuanjieNetSpider(scrapy.Spider):
    name = '116_nengyuanjie_net'
    site_id = 'nengyuanjie.net'
    site_name = '能源界'
    site_type = 'energy'
    language = 'zh-CN'
    source_title = 'nengyuanjie.net'
    source_name = 'nengyuanjie.net'
    source_category = '新能源'
    source_site = 'https://www.nengyuanjie.net/'
    allowed_domains = ['nengyuanjie.net']
    entry_url = 'https://www.nengyuanjie.net/'
    section_urls = list(_SECTION_URLS)
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['nengyuanjie.net', '*.nengyuanjie.net'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        "RETRY_HTTP_CODES": [408, 429, 403, 412, 500, 502, 503, 504, 522, 524],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 单栏目分页安全上限（站点最深栏目实测 4422 页）；超限时记录截断，
    # 不使用全局 URL 预算，避免旧模板“全站 80 条”式截断。
    max_pages_per_column = 5000
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        # 栏目入口固定且数量有限：dont_filter 避免 resume 时被旧 JOBDIR 过滤掉。
        for url in self.section_urls:
            normalized = self._normalize_url(url, keep_page=True)
            if not normalized or normalized in self._seen_lists:
                continue
            self._seen_lists.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"section": normalized},
            )

    def errback(self, failure):
        self._stat_inc("nengyuanjie_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("nengyuanjie_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        parsed = 0
        seen_hrefs = set()
        for item_xpath in LIST_ITEM_XPATHS:
            for li in response.xpath(item_xpath):
                item = self._item_from_li(li)
                if item is None:
                    continue
                href, title = item
                if href in seen_hrefs:
                    continue
                seen_hrefs.add(href)
                parsed += 1
                request = self._article_request(response, href, title)
                if request is not None:
                    yield request
            if parsed:
                break

        if parsed == 0:
            self._stat_inc("nengyuanjie_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        next_url = self._next_page_url(response)
        if next_url and next_url not in self._seen_lists:
            self._seen_lists.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"section": response.meta.get("section", "")},
            )

    def _item_from_li(self, li):
        """从一个真实列表项中取出 (href, title)。"""
        chosen = None
        for anchor in li.xpath(LIST_ANCHOR_XPATH):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href:
                continue
            title = _clean(anchor.xpath("@title").get()) or _clean(
                "".join(anchor.xpath(".//text()").getall())
            )
            chosen = (href, title)
            if title:
                break
        if chosen is None:
            for anchor in li.xpath(LIST_FALLBACK_ANCHOR_XPATH):
                href = (anchor.xpath("@href").get() or "").strip()
                if not href:
                    continue
                title = _clean(anchor.xpath("@title").get()) or _clean(
                    "".join(anchor.xpath(".//text()").getall())
                )
                chosen = (href, title)
                if title:
                    break
        if chosen is None:
            return None
        href, title = chosen
        if not title:
            title = _clean("".join(li.xpath(".//text()").getall()))
        return href, title

    def _article_request(self, response, href, title):
        url = self._normalize_url(urljoin(response.url, href))
        if not url or not self._is_same_site(url):
            self._stat_inc("nengyuanjie_non_site_links")
            return None
        if not self._is_article(url):
            self._stat_inc("nengyuanjie_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("nengyuanjie_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            meta={"list_title": title},
        )

    # ---- 分页：?page=N ----
    def _next_page_url(self, response):
        current = 1
        match = _PAGE_PARAM_RE.search(response.url or "")
        if match:
            try:
                current = max(1, int(match.group(1)))
            except ValueError:
                current = 1

        max_page = 0
        for href in response.xpath(
            "//div[contains(@class,'pagecode')]//a[contains(@href,'page=')]/@href"
        ).getall():
            page_match = _PAGE_PARAM_RE.search(href or "")
            if not page_match:
                continue
            try:
                max_page = max(max_page, int(page_match.group(1)))
            except ValueError:
                continue

        next_page = current + 1
        if max_page and next_page > max_page:
            return ""
        if not max_page:
            next_hrefs = response.xpath(
                "//div[contains(@class,'pagecode')]//a[contains(text(),'下一页')]/@href"
            ).getall()
            if not any(_PAGE_PARAM_RE.search(href or "") for href in next_hrefs):
                return ""
        if next_page > self.max_pages_per_column:
            self._stat_inc("nengyuanjie_column_pages_truncated")
            self.logger.warning(
                "column page cap reached (%s) at %s",
                self.max_pages_per_column,
                response.url,
            )
            return ""

        path = urlparse(response.url).path or "/"
        page_url = urlunparse(("https", _BASE_HOST, path, "", f"page={next_page}", ""))
        return self._normalize_url(page_url, keep_page=True)

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode(
                "latin1"
            ).lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                self._stat_inc("nengyuanjie_non_html_detail")
                self.logger.warning(
                    "skip non-HTML detail (%s): %s", content_type, response.url
                )
                return

            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            if not title:
                self._stat_inc("nengyuanjie_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node, content = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("nengyuanjie_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return
            if len(content) < self.min_content_length:
                self._stat_inc("nengyuanjie_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response)
            author = self._extract_author(response)
            source = self._extract_source(response) or self.source_name
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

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
                "source": source,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": host,
            }
        except Exception:
            self._stat_inc("nengyuanjie_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“候选容器取最长文本”的猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                text = _block_text(node)
                if text:
                    return node, text
        return None, ""

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        # 站点真实页面：时间与“来源/浏览”同在 span.desc 的首段文本。
        for xpath in DETAIL_DESC_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in _LABEL_DATE_RE.finditer(response.text[:50000]):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return ""

    def _extract_author(self, response):
        value = _first_text(response, DETAIL_AUTHOR_META_XPATH)
        if value:
            sanitized = _sanitize_author(value)
            if sanitized:
                return sanitized
        for xpath in DETAIL_DESC_XPATH:
            for raw in response.xpath(xpath).getall():
                match = _AUTHOR_RE.search(_clean(raw))
                if match:
                    sanitized = _sanitize_author(match.group(1))
                    if sanitized:
                        return sanitized
        # 站点多数稿件没有作者字段，未命中时按契约写空字符串，不编造。
        return ""

    def _extract_source(self, response):
        value = _first_text(response, DETAIL_SOURCE_META_XPATH)
        if value:
            return value
        for xpath in DETAIL_DESC_XPATH:
            for raw in response.xpath(xpath).getall():
                match = _SOURCE_RE.search(_clean(raw))
                if match:
                    return _clean(match.group(1))
        return ""

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url, keep_page=False):
        parsed = urlparse(urljoin(_BASE_URL, url))
        if not parsed.scheme or not parsed.netloc:
            return ""
        if not self._is_same_site(urljoin(_BASE_URL, url)):
            return ""
        path = parsed.path or "/"
        if path != "/" and not path.endswith(".html"):
            path = path.rstrip("/") or "/"
        query = ""
        if keep_page:
            for key, value in parse_qsl(parsed.query, keep_blank_values=True):
                if key == "page":
                    query = urlencode({"page": value})
                    break
        return urlunparse(("https", _BASE_HOST, path, "", query, ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.match(path))
