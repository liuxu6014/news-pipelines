"""网易新闻（163.com）独立 XPath 爬虫。

站点真实结构（2026-12 实测，样张保存在 ``run_state/probe/121_163_com/``）：

* 列表：各频道提供 JSONP 数据源
  ``https://temp.163.com/special/00804KVA/cm_<channel>.js``，返回
  ``data_callback([...])``，单页 70 条，字段 ``title`` / ``docurl`` /
  ``time``(MM/DD/YYYY HH:MM:SS) / ``source``；翻页为固定后缀
  ``cm_<channel>_02.js`` … ``cm_<channel>_10.js``（实测 guonei 等 8 页、
  sports 10 页、tech 3 页；缺失页返回 404，由 errback 终止该链）。编码
  为 GBK，响应头不带 charset，因此按字节自行解码。
* 频道页：``https://news.163.com/domestic/``、``/world/`` 的静态列表位于
  ``div.second_left`` 内（实测 50 条），无 index_N / next 静态翻页。
* 详情：``https://www.163.com/<channel>/article/<ID>.html``（含
  ``/dy/article/``、``/news/article/``）；正文容器为
  ``div.post_body``（父级 ``div.post_content``），标题 ``h1``，发布时间
  ``meta[property=article:published_time]`` 与 ``div.post_info`` 文本，
  署名在 ``div.post_info`` 的“来源: xxx”。旧的
  ``http://news.163.com/YY/MMDD/HH/ID.html`` 文章多数已 404，按失败统计
  跳过，不影响其他文章。

本脚本自包含，仅继承 ``scrapy.Spider``，全部解析使用 XPath。
"""
import copy
import json
import re
from datetime import datetime
from urllib.parse import urlparse, urlunparse

import scrapy
from lxml import etree

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_FEED_TIME_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?")
_SOURCE_RE = re.compile(r"来源\s*[:：]\s*([^\s　]+)")

# 新式详情：/<channel>/article/<ID>.html；旧式详情：/YY/MMDD/HH/<ID>.html
_ARTICLE_PATTERNS = (
    re.compile(r"/article/[A-Za-z0-9]{6,}\.html$"),
    re.compile(r"/\d{2}/\d{4}/\d{1,2}/[A-Za-z0-9]{6,}\.html$"),
)

FEED_BASE = "https://temp.163.com/special/00804KVA/{name}"

# (栏目名, 栏目页, 已实测存在的 JSONP 列表数据源)
SECTIONS = (
    ("国内", "https://news.163.com/domestic/", "cm_guonei.js"),
    ("国际", "https://news.163.com/world/", "cm_guoji.js"),
    ("军事", "https://war.163.com/", "cm_war.js"),
    ("科技", "https://tech.163.com/", "cm_tech.js"),
    ("财经", "https://money.163.com/", "cm_money.js"),
    ("体育", "https://sports.163.com/", "cm_sports.js"),
    ("娱乐", "https://ent.163.com/", "cm_ent.js"),
    ("汽车", "https://auto.163.com/", "cm_auto.js"),
    ("健康", "https://jiankang.163.com/", "cm_jiankang.js"),
    ("女性", "https://lady.163.com/", "cm_lady.js"),
)

# 只在实测过静态列表结构的频道页做 HTML 兜底解析（div.second_left）。
SECTION_HTML_PAGES = {
    "https://news.163.com/domestic/": "国内",
    "https://news.163.com/world/": "国际",
}
SECTION_ITEM_XPATH = "//div[contains(@class,'second_left')]//a[@href]"

DETAIL_TITLE_XPATH = (
    "//h1//text()",
    "//meta[@property='og:title']/@content",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'post_body')]",
    "//div[@id='endText']",
    "//div[contains(@class,'post_text')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//div[contains(@class,'post_info')]//text()",
)
DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'post_info')]/a[contains(@href,'/dy/media/')]//text()",
    "//div[contains(@class,'post_info')]/a[contains(@href,'/media/')]//text()",
)

# 正文内部必须剔除的标签与区块（视频脚本、推荐位、声明、评论等）。
_STRIP_TAGS = (
    "script",
    "style",
    "noscript",
    "iframe",
    "form",
    "nav",
    "aside",
    "footer",
    "button",
    "input",
    "select",
    "textarea",
    "svg",
    "canvas",
    "video",
    "audio",
    "object",
    "embed",
)
_STRIP_CLASS_TOKENS = (
    "video-wrapper",
    "post_recommend",
    "post_statement",
    "post_comment",
    "tie-area",
    "related",
    "recommend",
    "advert",
    "mod_js_ad",
    "ad_item",
)

# 站点模板资源（logo、图标、广告位）不是文章图片，直接过滤。
_IMAGE_EXCLUDE_RE = re.compile(
    r"^https?://static\.(?:ws\.126\.net|mediav\.com)/|/f2e/|/post_nodejs/static/logo",
    re.I,
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    )
    return _clean(" ".join(parts))


def _first_text(response, xpaths):
    for xpath in xpaths:
        values = response.xpath(xpath).getall()
        if values:
            text = _clean(" ".join(values))
            if text:
                return text
    return ""


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass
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


def _normalize_feed_time(value):
    """把列表接口的 ``12/11/2026 16:03:30``（M/D/YYYY）转成入库格式。"""
    text = _clean(value)
    if not text:
        return ""
    match = _FEED_TIME_RE.search(text)
    if match:
        month, day, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
        hour, minute = int(match.group(4)), int(match.group(5))
        second = int(match.group(6) or 0)
        try:
            return datetime(year, month, day, hour, minute, second).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except ValueError:
            return ""
    return _normalize_date(text)


def _decode_body(body):
    """列表接口是 GBK 且响应头无 charset，按字节尝试解码。"""
    for encoding in ("utf-8", "gb18030"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def _extract_feed_items(text):
    start = text.find("[")
    end = text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return []
    return [entry for entry in data if isinstance(entry, dict)]


def _canonical_url(url):
    """文章/列表 URL 规范化：去 fragment 与跟踪参数，统一 https 与主站主机。

    163 的裸域 ``163.com`` 会 301 到 ``http://www.163.com``，因此统一归一到
    ``https://www.163.com``，既避免多余跳转，也保证去重键稳定。
    """
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    host = parsed.netloc.lower()
    if host == "163.com":
        host = "www.163.com"
    path = re.sub(r"/+$", "", parsed.path) or "/"
    # 163 文章详情不依赖 query，spss/utm 等均为跟踪参数，直接丢弃。
    return urlunparse(("https", host, path, "", "", ""))


def _is_article_url(url):
    path = urlparse(url).path
    if not path or _BINARY_EXT.search(path):
        return False
    if "/special/" in path or "/v/video/" in path:
        return False
    return any(pattern.search(path) for pattern in _ARTICLE_PATTERNS)


def _feed_page_url(feed_name, page):
    if page <= 1:
        return FEED_BASE.format(name=feed_name)
    stem = feed_name[:-3] if feed_name.endswith(".js") else feed_name
    return FEED_BASE.format(name=f"{stem}_{page:02d}.js")


def _clean_content_node(node):
    """深拷贝正文节点并剔除视频脚本、推荐位、声明、评论等无关区块。"""
    cleaned = copy.deepcopy(node)
    etree.strip_elements(cleaned, *_STRIP_TAGS, with_tail=False)
    for element in cleaned.xpath(".//*[@class or @id]"):
        marker = f"{element.get('class') or ''} {element.get('id') or ''}".lower()
        if any(token in marker for token in _STRIP_CLASS_TOKENS):
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
    for image in list(cleaned.xpath(".//img")):
        src = image.get("src") or image.get("data-src") or image.get("original") or ""
        if _IMAGE_EXCLUDE_RE.search(src):
            image.drop_tree()
    return cleaned


def _content_html_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    )
    return _clean(" ".join(parts))


_SYNCED_SECTION_URLS = [
    'https://news.163.com/',
    'https://news.163.com/shehui/',
    'https://news.163.com/air/',
    'https://tech.163.com/smart/',
    'https://tech.163.com/it/',
    'https://tech.163.com/internet/',
    'https://tech.163.com/telecom/',
    'https://tech.163.com/5g/',
    'https://tech.163.com/special/S1554800475317/',
    'https://money.163.com/stock/',
    'https://money.163.com/special/00252G50/macro.html',
    'https://money.163.com/special/00252C1E/gjcj.html',
    'https://money.163.com/hkstock/',
    'https://money.163.com/ipo/',
    'https://money.163.com/special/caijingyuanchuang/',
    'https://edu.163.com/',
    'https://digi.163.com/',
    'https://mobile.163.com/',
    'https://gov.163.com/',
]

class XPath163ComSpider(scrapy.Spider):
    name = "121_163_com"
    site_id = "163.com"
    site_name = "网易新闻"
    site_type = "portal"
    language = "zh-CN"
    source_title = "网易新闻"
    source_name = "网易"
    source_category = "新闻"
    source_site = "https://news.163.com/"
    allowed_domains = ["163.com"]
    entry_url = "https://news.163.com/"
    section_urls = [section[1] for section in SECTIONS]
    start_urls = [section[1] for section in SECTIONS]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["163.com", "*.163.com"],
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

    # 每个频道 JSONP 列表最多翻 12 页（实测 guonei 等 8 页、sports 10 页、
    # tech 3 页；缺失页返回 404 由 errback 终止，不会用全局 URL 预算截断分页）。
    max_feed_pages = 12
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        # 栏目页 / JSONP 列表页单独去重，和文章 URL 分桶。
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for section, _page_url, feed_name in SECTIONS:
            feed_url = _feed_page_url(feed_name, 1)
            if not self._first_seen_list(feed_url):
                continue
            yield scrapy.Request(
                feed_url,
                callback=self.parse_feed,
                errback=self.handle_feed_error,
                meta={"section": section, "feed": feed_name, "page": 1},
            )
        for page_url, section in SECTION_HTML_PAGES.items():
            if not self._first_seen_list(page_url):
                continue
            yield scrapy.Request(
                page_url,
                callback=self.parse_section,
                errback=self.handle_page_error,
                meta={"section": section},
            )

    def _first_seen_list(self, url):
        """列表/栏目 URL 去重；返回 True 表示首次入队。"""
        canonical = _canonical_url(url)
        if not canonical:
            return False
        if canonical in self._seen_lists:
            self._stat("spider/duplicate_lists")
            return False
        self._seen_lists.add(canonical)
        return True

    # ------------------------------------------------------------------ 列表
    def parse_feed(self, response):
        try:
            section = response.meta.get("section") or self.source_category
            feed_name = response.meta["feed"]
            page = int(response.meta.get("page", 1))
            self._stat("spider/feed_pages_ok")
            items = _extract_feed_items(_decode_body(response.body))
            if not items:
                self._stat("spider/feed_empty")
                self.logger.info("Feed empty/unparseable: %s", response.url)
                return

            new_count = 0
            for entry in items:
                url = _canonical_url(entry.get("docurl"))
                if not url or not _is_article_url(url):
                    continue
                if url in self._seen_articles:
                    self._stat("spider/duplicate_articles")
                    continue
                self._seen_articles.add(url)
                new_count += 1
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self.handle_detail_error,
                    meta={
                        "section": section,
                        "list_title": _clean(entry.get("title")),
                        "list_time": _normalize_feed_time(entry.get("time")),
                        "list_source": _clean(entry.get("source")),
                    },
                )
            self.logger.debug(
                "Feed %s page %s: %s items, %s new", feed_name, page, len(items), new_count
            )

            # 显式翻页：_02 起，上限 max_feed_pages；404/异常由 errback 终止该链。
            if items and page < self.max_feed_pages:
                next_path = _feed_page_url(feed_name, page + 1)
                if self._first_seen_list(next_path):
                    yield scrapy.Request(
                        next_path,
                        callback=self.parse_feed,
                        errback=self.handle_feed_error,
                        meta={"section": section, "feed": feed_name, "page": page + 1},
                    )
            elif page >= self.max_feed_pages:
                self._stat("spider/feed_pages_truncated")
        except Exception:
            self._stat("spider/parse_feed_errors")
            self.logger.exception("parse_feed failed: %s", response.url)

    def parse_section(self, response):
        try:
            section = response.meta.get("section") or self.source_category
            for anchor in response.xpath(SECTION_ITEM_XPATH):
                url = _canonical_url(anchor.xpath("@href").get())
                if not url or not _is_article_url(url):
                    continue
                if url in self._seen_articles:
                    self._stat("spider/duplicate_articles")
                    continue
                self._seen_articles.add(url)
                title = _node_text(anchor)
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self.handle_detail_error,
                    meta={"section": section, "list_title": title},
                )
        except Exception:
            self._stat("spider/parse_section_errors")
            self.logger.exception("parse_section failed: %s", response.url)

    # ------------------------------------------------------------------ 详情
    def parse_detail(self, response):
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH)
            if not title:
                title = _clean(response.meta.get("list_title"))
            if not title:
                self._stat("spider/detail_dropped_no_title")
                self.logger.warning("Drop detail without title: %s", response.url)
                return

            content_node = self._content_node(response)
            if content_node is None:
                self._stat("spider/detail_dropped_no_content")
                self.logger.warning("Drop detail without content node: %s", response.url)
                return

            cleaned = _clean_content_node(content_node)
            content = _content_html_text(cleaned)
            if len(content) < self.min_content_length:
                self._stat("spider/detail_dropped_short")
                self.logger.warning(
                    "Drop detail with short content (%s chars): %s", len(content), response.url
                )
                return

            content_html = etree.tostring(cleaned, encoding="unicode")
            content_md = html_to_markdown(content_html, response.url)
            images = [
                url
                for url in html_images(content_html, response.url)
                if not _IMAGE_EXCLUDE_RE.search(url)
            ]
            publish_time = self._extract_date(response)
            author = self._extract_author(response)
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
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": response.meta.get("section") or self.source_category,
                "domain": host,
            }
            self._stat("spider/detail_ok")
        except Exception:
            self._stat("spider/parse_detail_errors")
            self.logger.exception("parse_detail failed: %s", response.url)

    def _content_node(self, response):
        # 站点真实正文容器命中即用，不参与“最长节点”比较。
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0].root
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        list_time = response.meta.get("list_time")
        if list_time:
            normalized = _normalize_feed_time(list_time)
            if normalized:
                return normalized
        # URL 日期兜底：/n1/2026/1211/cxxx.html 或 /2026/12/11/xxx.html 等
        m = re.search(r"/(20\d{2})/(\d{2})(\d{2})/", response.url)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        m = re.search(r"/(20\d{2})[-/](\d{1,2})[-/](\d{1,2})/", response.url)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        # t20261123 / 20261123 形式（年+月+日 8 位）
        m = re.search(r"(?:t|/)(20\d{2})(\d{2})(\d{2})[_/]", response.url)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
        return ""

    def _extract_author(self, response):
        # 163 无独立个人署名；“来源: xxx”是站点提供的署名/来源信息。
        author = _first_text(response, DETAIL_AUTHOR_XPATH)
        if author:
            return author
        info = _first_text(
            response,
            ("//div[contains(@class,'post_info')]//text()",),
        )
        match = _SOURCE_RE.search(info)
        if match:
            return _clean(match.group(1))
        return ""

    # ----------------------------------------------------------------- 错误
    def handle_feed_error(self, failure):
        page = int(failure.request.meta.get("page", 1) or 1)
        if page <= 1:
            # 首屏接口失败会影响整条频道链，明确告警。
            self._stat("spider/feed_first_page_failed")
            self.logger.warning(
                "Feed first page failed: %s (%s)", failure.request.url, failure.value
            )
            return
        self._stat("spider/feed_pages_failed")
        # 翻页越界返回 404 属于正常终止，只记 info。
        self.logger.info("Feed page unavailable (pagination stop): %s", failure.request.url)

    def handle_page_error(self, failure):
        self._stat("spider/list_page_failed")
        self.logger.warning("List page failed: %s (%s)", failure.request.url, failure.value)

    def handle_detail_error(self, failure):
        self._stat("spider/detail_failed")
        self.logger.warning("Detail failed: %s (%s)", failure.request.url, failure.value)

    def _stat(self, key, count=1):
        stats = getattr(getattr(self, "crawler", None), "stats", None)
        if stats:
            stats.inc_value(key, count=count)
