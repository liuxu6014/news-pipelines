"""'山西省国有资产监督管理委员会'（山西国资网）独立 XPath 爬虫。

站点：http://gzw.shanxi.gov.cn/
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

已按真实页面结构确认（run_state/probe/079_gzw_shanxi_gov_cn/）：
- 列表页：``tr`` 内 ``a[class=f1235]`` + ``span.timestyle1235``；专题子栏目使用
  ``c1263``/``c1389`` + ``td.timestyle1263/1389``。
- 分页：页面 JS 暴露 ``countPage``/``currentPage``；第 N 页（N>=2）地址为
  ``<栏目目录>index_<N-1>.shtml``。
- 详情页：正文容器 ``div#vsb_content`` 内的 ``div.trs_editor_view``；标题取
  ``<title>``；页面无作者字段，作者输出空字符串；发布时间取列表日期或 URL 中的
  ``tYYYYMMDD_``，均为站点真实信息，不做编造。
"""
import logging
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

logger = logging.getLogger(__name__)

_SPACE_RE = re.compile(r"\s+")
_ARTICLE_RE = re.compile(r"/t(\d{8})_\d+\.shtml$", re.I)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_URL_DATE_RE = re.compile(r"/t(20\d{2})(\d{2})(\d{2})_")
_TITLE_SUFFIX_RE = re.compile(r"\s*[-_|]\s*山西国资网\s*$")
_TRACKING_KEYS = {
    "spss",
    "from",
    "scene",
    "click_id",
    "poc_token",
    "share_token",
    "isappinstalled",
    "timestamp",
}

# ---- 站点真实 XPath（基于 run_state/probe 下抓取的页面确认）----
# 旧栏目页存在“外层 tr 包住整张子表”的嵌套结构，这里只取含文章链接且不再嵌套
# 文章行的最内层 tr，保证一行对应一篇文章与一个日期。
LIST_ROW_XPATH = (
    "//tr[.//a[contains(@href,'/t20') and contains(@href,'.shtml')]]"
    "[not(.//tr[.//a[contains(@href,'/t20') and contains(@href,'.shtml')]])]"
)
LIST_LINK_XPATH = ".//a[contains(@href,'/t20') and contains(@href,'.shtml')][1]"
LIST_DATE_XPATH = (
    ".//span[contains(@class,'timestyle')]/text() "
    "| .//td[contains(@class,'timestyle')]/text()"
)
LIST_ANCHOR_FALLBACK_XPATH = "//a[contains(@href,'/t20') and contains(@href,'.shtml')]"

DETAIL_TITLE_XPATH = ("//title/text()",)
DETAIL_CONTENT_XPATH = (
    "//div[@id='vsb_content']//div[contains(@class,'trs_editor_view')]",
    "//div[@id='vsb_content']",
    "//div[contains(@class,'trs_editor_view')]",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@name='Author']/@content",
)
DETAIL_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
)


def _clean(value):
    text = str(value or "")
    text = text.replace(" ", " ").replace("​", "").replace("﻿", "")
    return _SPACE_RE.sub(" ", text).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) "
        "and not(ancestor::noscript) and not(ancestor::nav) "
        "and not(ancestor::aside) and not(ancestor::footer) "
        "and not(ancestor::*[contains(@class,'share')]) "
        "and not(ancestor::*[contains(@class,'related')]) "
        "and not(ancestor::*[contains(@class,'recommend')])]"
    ).getall()
    lines = []
    for part in parts:
        line = _clean(part)
        if line:
            lines.append(line)
    return "\n".join(lines)


def _node_html(node):
    if node is None:
        return ""
    return node.get() or ""


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    match = _DATE_RE.search(text)
    if not match:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return ""
        if parsed.hour or parsed.minute or parsed.second:
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
        return parsed.strftime("%Y-%m-%d")
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    has_time = match.group(4) is not None
    try:
        parsed = datetime(
            year,
            month,
            day,
            int(match.group(4) or 0),
            int(match.group(5) or 0),
            int(match.group(6) or 0),
        )
    except ValueError:
        return ""
    if has_time:
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    return parsed.strftime("%Y-%m-%d")


def _strip_tracking(url):
    parsed = urlparse(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith(("utm_", "spss"))
        and key.lower() not in _TRACKING_KEYS
    ]
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            parsed.params,
            urlencode(query),
            "",
        )
    )


def _dedupe_key(url):
    parsed = urlparse(_strip_tracking(url))
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    key = f"{parsed.scheme}://{parsed.netloc}{path}"
    if parsed.query:
        key = f"{key}?{parsed.query}"
    return key


_SYNCED_SECTION_URLS = [
    'http://gzw.shanxi.gov.cn/jgqyml/',
    'http://gzw.shanxi.gov.cn/xxgk/',
    'http://gzw.shanxi.gov.cn/gzcy/',
    'http://gzw.shanxi.gov.cn/xxgk/fdzdgknr/',
    'http://gzw.shanxi.gov.cn/xxgk/ssqyxxgk/',
    'http://gzw.shanxi.gov.cn/zxhrdgz/',
    'http://gzw.shanxi.gov.cn/bsxt/gpjzsctsjb/',
    'http://gzw.shanxi.gov.cn/wzxg/nmgwqdh/',
    'https://gzw.shanxi.gov.cn/xwfb/gzyw/',
    'https://gzw.shanxi.gov.cn/xwfb/szdt/',
    'https://gzw.shanxi.gov.cn/xwfb/tzgg/',
    'https://gzw.shanxi.gov.cn/xwfb/wbjy/',
    'https://gzw.shanxi.gov.cn/xwfb/rcgz/',
    'https://gzw.shanxi.gov.cn/xwfb/qydj/',
    'https://gzw.shanxi.gov.cn/xwfb/qyfz/',
    'https://gzw.shanxi.gov.cn/zxhrdgz/fzyd/zywj/',
    'https://gzw.shanxi.gov.cn/zxhrdgz/fzyd/qyfzdt/',
    'https://gzw.shanxi.gov.cn/zxhrdgz/aqschyjgl/',
    'https://gzw.shanxi.gov.cn/xxgk/fdzdgknr/aztfl/gfxwj/',
    'https://gzw.shanxi.gov.cn/xxgk/fdzdgknr/aztfl/gzdt_5397/',
    'https://gzw.shanxi.gov.cn/xxgk/fdzdgknr/aztfl/jytabl/',
    'https://gzw.shanxi.gov.cn/xxgk/fdzdgknr/aztfl/czxx/czyjs_5403/',
    'https://gzw.shanxi.gov.cn/xxgk/fdzdgknr/atcfl/ww/',
    'https://gzw.shanxi.gov.cn/xxgk/fdzdgknr/atcfl/wh/',
    'https://gzw.shanxi.gov.cn/xxgk/fdzdgknr/atcfl/qt/',
    'https://gzw.shanxi.gov.cn/xxgk/gknb/',
    'http://gzw.shanxi.gov.cn/',
]

class XPathGzwShanxiGovCnSpider(scrapy.Spider):
    name = '079_gzw_shanxi_gov_cn'
    site_id = 'gzw.shanxi.gov.cn'
    site_name = '山西省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '山西省国有资产监督管理委员会'
    source_name = '山西省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'http://gzw.shanxi.gov.cn/'
    allowed_domains = ['gzw.shanxi.gov.cn']
    entry_url = 'http://gzw.shanxi.gov.cn/'

    # 真实新闻/公告/动态/政策类栏目（首页与新闻发布页导航确认）。
    section_urls = [
        'http://gzw.shanxi.gov.cn/xwfb/gzyw/',
        'http://gzw.shanxi.gov.cn/xwfb/szdt/',
        'http://gzw.shanxi.gov.cn/xwfb/tzgg/',
        'http://gzw.shanxi.gov.cn/xwfb/wbjy/',
        'http://gzw.shanxi.gov.cn/xwfb/dflzjs/',
        'http://gzw.shanxi.gov.cn/xwfb/jgjs/',
        'http://gzw.shanxi.gov.cn/xwfb/rcgz/',
        'http://gzw.shanxi.gov.cn/xwfb/gqzp/',
        'http://gzw.shanxi.gov.cn/xwfb/qydj/',
        'http://gzw.shanxi.gov.cn/xwfb/qyfz/',
        'http://gzw.shanxi.gov.cn/zxhrdgz/wjjd/',
        # 以下聚合页只展示各分块最新若干条，“更多”指向的独立栏目才是完整列表，
        # 例如 fzyd 页 <<更多>> href="./zywj/"、"./qyfzdt/"，
        # xxgcxjpdjsx 页 <<更多>> href="./jsjd/"、"./xtdt/"（probe 页面确认）。
        'http://gzw.shanxi.gov.cn/zxhrdgz/fzyd/',
        'http://gzw.shanxi.gov.cn/zxhrdgz/fzyd/zywj/',
        'http://gzw.shanxi.gov.cn/zxhrdgz/fzyd/qyfzdt/',
        'http://gzw.shanxi.gov.cn/zxhrdgz/aqschyjgl/',
        'http://gzw.shanxi.gov.cn/zxhrdgz/xxgcxjpdjsx/',
        'http://gzw.shanxi.gov.cn/zxhrdgz/xxgcxjpdjsx/jsjd/',
        'http://gzw.shanxi.gov.cn/zxhrdgz/xxgcxjpdjsx/xtdt/',
    ]
    start_urls = section_urls
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['shanxi.gov.cn', '*.shanxi.gov.cn'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.8,
        "DOWNLOAD_TIMEOUT": 30,
        "RETRY_TIMES": 3,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每个栏目最多翻页数；超出部分记入 section_pages_truncated 统计。
    max_section_pages = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()

    async def start(self):
        for url in self.start_urls:
            key = _dedupe_key(url)
            if key in self._seen_sections:
                continue
            self._seen_sections.add(key)
            yield scrapy.Request(
                _strip_tracking(url),
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section_key": key, "page": 1},
            )

    def parse_list(self, response):
        try:
            yield from self._handle_list(response)
        except Exception as exc:  # 单页失败不能拖垮整站
            self._inc("parse_list_errors")
            logger.warning("list parse failed %s: %s", response.url, exc)

    def parse_detail(self, response):
        try:
            item = self._build_item(response)
        except Exception as exc:  # 单篇失败不能拖垮整站
            self._inc("parse_detail_errors")
            logger.warning("detail parse failed %s: %s", response.url, exc)
            return
        if item is not None:
            yield item

    def on_error(self, failure):
        self._inc("request_errors")
        request = getattr(failure, "request", None)
        logger.warning("request failed: %s", getattr(request, "url", failure))

    # ---- 列表页 ----

    def _handle_list(self, response):
        section_key = response.meta.get("section_key") or _dedupe_key(response.url)
        rows = response.xpath(LIST_ROW_XPATH)
        if rows:
            for row in rows:
                href = (row.xpath(LIST_LINK_XPATH + "/@href").get() or "").strip()
                if not href:
                    continue
                title = _clean(" ".join(row.xpath(LIST_LINK_XPATH + "//text()").getall()))
                date = _clean(" ".join(row.xpath(LIST_DATE_XPATH).getall()))
                yield from self._enqueue_article(response, href, title, date, section_key)
        else:
            # 少数专题页没有 timestyle 行结构，退化为按真实文章 URL 形态定位锚点。
            for anchor in response.xpath(LIST_ANCHOR_FALLBACK_XPATH):
                href = (anchor.xpath("@href").get() or "").strip()
                if not href:
                    continue
                title = _clean(" ".join(anchor.xpath(".//text()").getall()))
                yield from self._enqueue_article(response, href, title, "", section_key)

        yield from self._enqueue_pagination(response, section_key)

    def _enqueue_article(self, response, href, title, date, section_key):
        url = _strip_tracking(urljoin(response.url, href))
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return
        if not self._same_host(url):
            return
        if not _ARTICLE_RE.search(parsed.path):
            return
        key = _dedupe_key(url)
        if key in self._seen_articles:
            self._inc("article_duplicates")
            return
        self._seen_articles.add(key)
        yield scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.on_error,
            meta={
                "list_title": title,
                "list_date": date,
                "section_key": section_key,
            },
        )

    def _enqueue_pagination(self, response, section_key):
        count_page, current_page = self._page_meta(response)
        # 只在栏目第一页生成分页，避免 index_N 页重复展开。
        if current_page != 0 or count_page <= 1:
            return
        if count_page > self.max_section_pages:
            self._inc("section_pages_truncated", count_page - self.max_section_pages)
        total = min(count_page, self.max_section_pages)
        for page_no in range(1, total):
            page_url = _strip_tracking(urljoin(response.url, f"index_{page_no}.shtml"))
            key = _dedupe_key(page_url)
            if key in self._seen_sections:
                continue
            self._seen_sections.add(key)
            yield scrapy.Request(
                page_url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section_key": section_key, "page": page_no + 1},
            )

    @staticmethod
    def _page_meta(response):
        text = response.text or ""
        count_match = re.search(r"var\s+countPage\s*=\s*(\d+)", text)
        current_match = re.search(r"var\s+currentPage\s*=\s*(\d+)", text)
        count_page = int(count_match.group(1)) if count_match else 0
        current_page = int(current_match.group(1)) if current_match else -1
        return count_page, current_page

    # ---- 详情页 ----

    def _build_item(self, response):
        content_node = self._extract_content_node(response)
        if content_node is None:
            self._inc("detail_missing_content")
            logger.info("no content container: %s", response.url)
            return None
        content = _node_text(content_node)
        if len(content) < self.min_content_length:
            self._inc("dropped_short_content")
            logger.info("content too short (%d): %s", len(content), response.url)
            return None

        content_html = _node_html(content_node)
        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)

        title = self._extract_title(response, response.meta.get("list_title"))
        if not title:
            self._inc("missing_title")
            return None

        host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
        return {
            "title": title[:300],
            "url": _strip_tracking(response.url),
            "content": content,
            "content_md": content_md,
            "summary": _clean(content)[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": self._extract_publish_time(response, response.meta.get("list_date")),
            "author": self._extract_author(response, content),
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": host,
        }

    @staticmethod
    def _extract_content_node(response):
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    @staticmethod
    def _extract_title(response, fallback):
        for value in response.xpath(DETAIL_TITLE_XPATH[0]).getall():
            title = _clean(_TITLE_SUFFIX_RE.sub("", _clean(value)))
            if title:
                return title
        for value in response.xpath("//h1//text()").getall():
            title = _clean(_TITLE_SUFFIX_RE.sub("", _clean(value)))
            if title:
                return title
        return _clean(fallback)

    @staticmethod
    def _extract_publish_time(response, list_date):
        normalized = _normalize_date(list_date)
        if normalized:
            return normalized
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        url_match = _URL_DATE_RE.search(urlparse(response.url).path)
        if url_match:
            try:
                return datetime(
                    int(url_match.group(1)),
                    int(url_match.group(2)),
                    int(url_match.group(3)),
                ).strftime("%Y-%m-%d")
            except ValueError:
                pass
        for match in re.finditer(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            (response.text or "")[:30000],
        ):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return ""

    @staticmethod
    def _extract_author(response, content):
        for xpath in DETAIL_AUTHOR_XPATH:
            for value in response.xpath(xpath).getall():
                author = _clean(value)
                if author:
                    return author[:100]
        match = re.search(r"作者\s*[:：]\s*([^\s，,。;；]{2,30})", content[:4000])
        if match:
            return match.group(1).strip()
        return ""

    # ---- 通用 ----

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.")
            or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count)
