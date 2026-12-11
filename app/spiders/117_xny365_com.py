"""'xny365.com'（'全球新能源网'）独立 XPath 爬虫。

站点：'https://www.xny365.com/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` /
``selector.xpath(...)`` 完成，不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测，快照见 run_state/probe/117_xny365_com/）：

* 首页导航栏目：``/news/``、``/green-car/``、``/huanbao/``、``/taiyangneng/``、
  ``/zhengcefagui/``、``/speciality/``、``/zhuanjia/``，另有电报栏目 ``/dianbao/``；
  同域名子站 ``libattery.xny365.com``、``intelligence.xny365.com``、
  ``hbsb.xny365.com`` 也是独立新闻列表（同一套模板）。
* 列表项统一为 ``div.news-card``，标题在 ``div.news-title > a``（``@title`` 为准），
  列表时间在 ``div.time-info > div.time``。
* 分页为静态 ``index_N.html``（第 1 页就是栏目目录本身），分页块位于同时包含
  ``a[title='Total record']`` 的 ``div.card`` 中，链接形如
  ``https://www.xny365.com/news/index_2.html``；``index_11.html`` 实测 404，
  最大页码取分页块中的最大 ``index_N``。
* 详情页统一模板：标题 ``div.img-content > p``（源码是 ``h1 > p``，浏览器/lxml
  会把非法嵌套的 ``p`` 移出 ``h1``，故按 ``div.img-content > p`` 取）；作者/时间
  在 ``div.img-title`` 内的 ``来源：`` / ``时间：`` 文本；正文
  ``div.medium-editor-content``（外层 ``div.articles > div.cont``）；摘要
  ``div.article-abstract > p.text``；图片在正文内。
* 站点详情页没有作者字段（实测多栏目均无“作者”），``author`` 输出空字符串，
  不拿“来源”冒充作者。
"""

import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_ZW_RE = re.compile("[​‌‍﻿⁠]")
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

_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share", "ref")

# 实测可访问的新闻/资讯/政策/问答/电报栏目；导航落地页、企业黄页、产品百科、
# 专题聚合页（/zt-*.html、/zhaobiao/）不计入。
_SECTION_URLS = [
    "https://www.xny365.com/news/",
    "https://www.xny365.com/green-car/",
    "https://www.xny365.com/huanbao/",
    "https://www.xny365.com/taiyangneng/",
    "https://www.xny365.com/zhengcefagui/",
    "https://www.xny365.com/speciality/",
    "https://www.xny365.com/zhuanjia/",
    "https://www.xny365.com/dianbao/",
    "https://libattery.xny365.com/",
    "https://intelligence.xny365.com/",
    "https://hbsb.xny365.com/",
]

# 站点文章路径唯一形态：/<栏目>/article-N.html（子站为 /article-N.html）。
_ARTICLE_RE = re.compile(r"/article-\d+\.html$", re.I)
_INDEX_PAGE_RE = re.compile(r"/index_(\d+)\.html$", re.I)

# ---- 列表页：站点真实列表结构 ----
LIST_ITEM_XPATH = "//div[contains(@class,'news-card')]"
LIST_TITLE_XPATH = ".//div[contains(@class,'news-title')]//a"
LIST_DATE_XPATH = ".//div[contains(@class,'time-info')]//div[contains(@class,'time')]/text()"
# 分页块：同一 div.card 内既有 Total record 又有 index_N.html 链接。
PAGINATION_XPATH = (
    "//div[contains(@class,'card')][.//a[contains(@title,'Total')]]"
    "//a[contains(@href,'index_')]/@href"
)

# ---- 详情页：站点真实模板 ----
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'img-content')]/p//text()",
    "//div[contains(@class,'img-content')]//h1//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'medium-editor-content')]",
    "//div[contains(@class,'articles')]//div[contains(@class,'cont')]",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'img-title')]//div/text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//time/@datetime",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@name='Author']/@content",
)
DETAIL_SOURCE_XPATH = (
    "//div[contains(@class,'img-title')]//div[contains(.,'来源')]/text()",
)
SUMMARY_XPATH = (
    "//div[contains(@class,'article-abstract')]//p[contains(@class,'text')]//text()",
)

# 正文容器内需要剔除的模板/分享/相关推荐/评论节点。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//form",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//header",
    ".//canvas",
    ".//*[contains(@class,'article-tags')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'comment')]",
)

_NOISE_STARTS = ("相关阅读", "相关新闻", "相关链接", "推荐阅读", "延伸阅读")

# 按叶子块级节点分段，保留段落换行。
_BLOCK_XPATH = (
    ".//*[self::p or self::div or self::li or self::tr or self::h1 or self::h2 "
    "or self::h3 or self::h4 or self::h5 or self::h6]"
    "[not(descendant::p) and not(descendant::div) and not(descendant::li) "
    "and not(descendant::tr) and not(descendant::h1) and not(descendant::h2) "
    "and not(descendant::h3) and not(descendant::h4) and not(descendant::h5) "
    "and not(descendant::h6)]"
)


def _clean(value):
    text = str(value or "").replace(" ", " ").replace("　", " ")
    return _SPACE_RE.sub(" ", _ZW_RE.sub("", text)).strip()


def _text_of(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean("".join(parts))


def _block_text(node):
    """按块级节点提取正文纯文本，保留段落换行。"""
    if node is None:
        return ""
    lines = []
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


def _sanitize_author(value):
    text = _clean(value)
    if not text:
        return ""
    if _DATE_RE.search(text):
        return ""
    if any(marker in text for marker in ("来源", "编辑", "责任编辑", "发布时间", "时间")):
        return ""
    if len(text) > 40:
        return ""
    if not re.search(r"[一-鿿A-Za-z]", text):
        return ""
    return text


def _sanitize_source(value):
    text = _clean(value)
    text = re.sub(r"^来源\s*[:：]\s*", "", text)
    if not text or _DATE_RE.search(text) or len(text) > 40:
        return ""
    return text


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


def _drop_boilerplate(node):
    """删除正文容器内的模板/分享/相关推荐/评论节点，返回同一节点。"""
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    for block in node.xpath(".//p | .//div"):
        text = _clean("".join(block.xpath("./text()").getall()))
        if text and text.startswith(_NOISE_STARTS):
            root = getattr(block, "root", None)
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
    'https://www.xny365.com/baike/',
    'http://www.xny365.com/zt-光伏.html',
]

class XPathXny365ComSpider(scrapy.Spider):
    name = '117_xny365_com'
    site_id = 'xny365.com'
    site_name = '全球新能源网'
    site_type = 'energy'
    language = 'zh-CN'
    source_title = '全球新能源网'
    source_name = '全球新能源网'
    source_category = '新能源'
    source_site = 'https://www.xny365.com/'
    allowed_domains = ['xny365.com']
    entry_url = 'https://www.xny365.com/'
    section_urls = _SECTION_URLS
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['xny365.com', '*.xny365.com'],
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

    # 单栏目分页安全上限；超限时记录截断，不使用全局 URL 预算。
    max_pages_per_column = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_sections = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        # 栏目入口固定且数量有限：dont_filter 避免 resume 时被旧 JOBDIR 过滤掉。
        for url in self.section_urls:
            normalized = self._normalize_url(url)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"section_root": normalized},
            )

    def errback(self, failure):
        self._stat_inc("xny365_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("xny365_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        parsed = 0
        seen_hrefs = set()
        for card in response.xpath(LIST_ITEM_XPATH):
            item = self._item_from_card(card)
            if item is None:
                continue
            href, title, list_date = item
            link_key = (href, title)
            if link_key in seen_hrefs:
                continue
            seen_hrefs.add(link_key)
            request = self._article_request(response, href, title, list_date)
            if request is not None:
                parsed += 1
                yield request

        if parsed == 0:
            self._stat_inc("xny365_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        next_url = self._next_page_url(response)
        if next_url and next_url not in self._seen_sections:
            self._seen_sections.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"section_root": response.meta.get("section_root", "")},
            )

    def _item_from_card(self, card):
        """在一个列表卡片内选择真实文章锚点，返回 (href, title, list_date)。"""
        chosen = None
        for anchor in card.xpath(LIST_TITLE_XPATH):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href or not _ARTICLE_RE.search(urlparse(href).path):
                continue
            title = _clean(anchor.xpath("@title").get()) or _clean(
                "".join(anchor.xpath(".//text()").getall())
            )
            if not title:
                continue
            chosen = (href, title)
            break
        if chosen is None:
            return None
        href, title = chosen
        list_date = ""
        for value in card.xpath(LIST_DATE_XPATH).getall():
            list_date = _normalize_date(value)
            if list_date:
                break
        return href, title, list_date

    def _article_request(self, response, href, title, list_date):
        url = self._normalize_url(urljoin(response.url, href))
        if not url or not self._is_same_site(url):
            self._stat_inc("xny365_non_site_links")
            return None
        if not self._is_article(url):
            self._stat_inc("xny365_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("xny365_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            meta={"list_title": title, "list_date": list_date},
        )

    # ---- 分页：栏目目录为第 1 页，后续为 index_2.html ... index_N.html ----
    def _next_page_url(self, response):
        max_page = self._max_page(response)
        current = self._current_page(response.url)
        if max_page <= current:
            return ""
        next_page = current + 1
        if next_page > self.max_pages_per_column:
            self._stat_inc("xny365_column_pages_truncated", max_page - self.max_pages_per_column)
            self.logger.warning(
                "column page cap reached (%s) at %s", self.max_pages_per_column, response.url
            )
            return ""

        section_root = response.meta.get("section_root") or response.url
        parsed = urlparse(section_root)
        dir_path = parsed.path or "/"
        if not dir_path.endswith("/"):
            dir_path = dir_path.rsplit("/", 1)[0] + "/"
        return urlunparse(
            ("https", parsed.netloc, f"{dir_path}index_{next_page}.html", "", "", "")
        )

    def _max_page(self, response):
        pages = [1]
        for href in response.xpath(PAGINATION_XPATH).getall():
            path = urlparse(urljoin(response.url, href)).path
            match = _INDEX_PAGE_RE.search(path or "")
            if match:
                pages.append(int(match.group(1)))
        return max(pages)

    def _current_page(self, url):
        match = _INDEX_PAGE_RE.search(urlparse(url).path or "")
        if match:
            try:
                return max(1, int(match.group(1)))
            except ValueError:
                return 1
        return 1

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode(
                "latin1"
            ).lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                self._stat_inc("xny365_non_html_detail")
                self.logger.warning(
                    "skip non-HTML detail (%s): %s", content_type, response.url
                )
                return

            title = _first_text(response, DETAIL_TITLE_XPATH)
            if not title:
                title = _clean(response.meta.get("list_title"))
            if not title:
                self._stat_inc("xny365_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node, content = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("xny365_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return

            if len(content) < self.min_content_length:
                self._stat_inc("xny365_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            summary = _first_text(response, SUMMARY_XPATH) or content[:400]
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = _sanitize_author(_first_text(response, DETAIL_AUTHOR_XPATH))
            source = _first_text(response, DETAIL_SOURCE_XPATH)
            source = _sanitize_source(source) or self.source_name
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

            yield {
                "title": title[:300],
                "url": self._normalize_url(response.url) or response.url,
                "content": content,
                "content_md": content_md,
                "summary": summary[:400],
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
            self._stat_inc("xny365_detail_parse_errors")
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
        for match in _LABEL_DATE_RE.finditer(response.text[:50000]):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return ""

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        stats = getattr(getattr(self, "crawler", None), "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        joined = urljoin(self.entry_url, url)
        parsed = urlparse(joined)
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        if not self._is_same_site(joined):
            return ""
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if path != "/":
            last = path.rsplit("/", 1)[-1]
            path = path.rstrip("/") if "." in last else path.rstrip("/") + "/"
        return urlunparse(("https", parsed.netloc.lower(), path, "", urlencode(query), ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain or host.endswith("." + domain)
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
