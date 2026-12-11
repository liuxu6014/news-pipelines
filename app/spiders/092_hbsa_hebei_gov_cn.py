"""'河北省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'http://hbsa.hebei.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12-11 实测，快照见 run_state/probe/092_hbsa_hebei_gov_cn/）：
- 栏目页：``/<栏目目录>/art_pageN.html``，例如 /GZDT347/art_page1.html。
- 列表项：``//div[contains(@class,'common-list')]//li``，
  ``./a/@href`` + ``./a/@title`` + ``./span//text()``（日期）。
- 分页文本：``第1页/共711页``，页码形如 ``./art_page2.html``。
- 详情页：``/<栏目目录>/<10位以上数字>.html``，例如
  http://hbsa.hebei.gov.cn//TZGG197/1782178229138.html。
- 正文容器：``//div[contains(@class,'section-content')]``，内部依次为
  ``h1``（标题）、``h6``（文章来源/发布时间）、无 class 的 ``div``（正文）、
  ``div.files``（附件）、可选的 ``div.author``（作者）。
"""
import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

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

# ---- 真实站点 XPath 选择器 ----
LIST_ITEM_XPATH = "//div[contains(@class,'common-list')]//li"
LIST_LINK_XPATH = "./a/@href"
LIST_TITLE_XPATH = "./a/@title"
LIST_DATE_XPATH = "./span//text()"
LIST_PAGE_TEXT_XPATH = "//div[contains(@class,'page')]//text()"
LIST_PAGE_LINK_XPATH = "//div[contains(@class,'page')]//a/@href"
DETAIL_SECTION_XPATH = "//div[contains(@class,'section-content')]"
DETAIL_TITLE_XPATH = "./h1//text()"
DETAIL_BODY_XPATH = "./div[not(@class)][1]"
DETAIL_BODY_FALLBACK_XPATH = (
    "./div[not(contains(@class,'files')) and not(contains(@class,'author'))][1]"
)
DETAIL_AUTHOR_XPATH = "./div[contains(@class,'author')]//text()"
# /GZDT347/1796957121659.html、/TZGG197/1782178229138.html
DETAIL_PATTERNS = (r"/[A-Za-z]{2,}\d+/\d{6,}\.html$",)
# 标题、导航、侧栏、推荐、评论等非正文区块（详情正文容器内兜底剔除）。
NOISE_MARKERS = (
    "files",
    "author",
    "share",
    "related",
    "recommend",
    "comment",
    "sidebar",
    "breadcrumb",
    "nav",
    "footer",
    "advert",
)

DATE_META_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubDate']/@content",
    "//meta[@name='publishdate']/@content",
    "//meta[@name='publish_time']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@itemprop='datePublished']/@content",
)

_TOTAL_PAGE_RE = re.compile(r"第\s*\d+\s*页\s*/\s*共\s*(\d+)\s*页")
_ART_PAGE_RE = re.compile(r"art_page(\d+)\.html", re.I)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace("\u00a0", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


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


def _normalize_author(value):
    text = _clean(value)
    if not text:
        return ""
    text = re.sub(r"^(?:作者|撰稿|文|编辑|责任编辑)\s*[:：]\s*", "", text)
    return text.strip(" \t\r\n　（）()【】[]")


def _canonical_url(url):
    """去 fragment、去跟踪参数、合并重复斜杠、去掉默认 :80 端口。"""
    parts = urlsplit(url)
    scheme = "http" if parts.scheme in ("http", "https") else parts.scheme
    netloc = (parts.netloc or "").lower()
    if netloc.endswith(":80"):
        netloc = netloc[:-3]
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
        and key.lower() not in ("spss", "from", "source", "share_token")
    ]
    return urlunsplit((scheme, netloc, path, urlencode(query), ""))


_SYNCED_SECTION_URLS = [
    'http://hbsa.hebei.gov.cn//GZJG419/art_page1.html',
    'http://hbsa.hebei.gov.cn//GQGG418/art_page1.html',
    'http://hbsa.hebei.gov.cn//GZYY380/art_page1.html',
    'http://hbsa.hebei.gov.cn/',
    'http://hbsa.hebei.gov.cn/SZYW590/art_page1.html',
    'http://hbsa.hebei.gov.cn/xxgk/GFXWJ',
    'http://hbsa.hebei.gov.cn/xxgk/ZCJD',
    'http://hbsa.hebei.gov.cn/xxgk/QTWJ',
    'http://hbsa.hebei.gov.cn/xxgk/GHZJ',
    'http://hbsa.hebei.gov.cn/xxgk/GZXX',
    'http://hbsa.hebei.gov.cn/xxgk/CZCW',
    'http://hbsa.hebei.gov.cn/xxgk/QT',
    'http://hbsa.hebei.gov.cn/xxgk/gknb',
]

class XPathHbsaHebeiGovCnSpider(scrapy.Spider):
    name = '092_hbsa_hebei_gov_cn'
    site_id = 'hbsa.hebei.gov.cn'
    site_name = '河北省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '河北省国有资产监督管理委员会'
    source_name = '河北省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'http://hbsa.hebei.gov.cn/'
    allowed_domains = ['hbsa.hebei.gov.cn']
    entry_url = 'http://hbsa.hebei.gov.cn/'

    # 站点地图（http://hbsa.hebei.gov.cn/web_map.html）与首页导航实测栏目。
    section_urls = [
        'http://hbsa.hebei.gov.cn/GZDT347/art_page1.html',   # 国资动态
        'http://hbsa.hebei.gov.cn/GZJG419/art_page1.html',   # 国资监管
        'http://hbsa.hebei.gov.cn/GQGG418/art_page1.html',   # 国企改革
        'http://hbsa.hebei.gov.cn/GZYY380/art_page1.html',   # 国资运营
        'http://hbsa.hebei.gov.cn/GQDJ123/art_page1.html',   # 国企党建
        'http://hbsa.hebei.gov.cn/GZYW357/art_page1.html',   # 国资要闻
        'http://hbsa.hebei.gov.cn/JGQY377/art_page1.html',   # 监管企业
        'http://hbsa.hebei.gov.cn/SYDW382/art_page1.html',   # 事业单位
        'http://hbsa.hebei.gov.cn/DSGZ383/art_page1.html',   # 地市国资
        'http://hbsa.hebei.gov.cn/AQSC402/art_page1.html',   # 安全生产
        'http://hbsa.hebei.gov.cn/DQGZ420/art_page1.html',   # 党群工作
        'http://hbsa.hebei.gov.cn/WQYW360/art_page1.html',   # 往期要闻
        'http://hbsa.hebei.gov.cn/TZGG197/art_page1.html',   # 通知公告
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['hbsa.hebei.gov.cn'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        # 站点响应很慢（实测连接常需 20s 以上），降低并发并延长超时与重试。
        "CONCURRENT_REQUESTS": 4,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
        "DOWNLOAD_DELAY": 1.0,
        "DOWNLOAD_TIMEOUT": 45,
        "RETRY_TIMES": 3,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 单栏目安全上限：覆盖实测最大栏目 GZDT347 的 711 页，仅用于防止页码
    # 解析异常时无限入队；正常栏目不会被截断，超出仍计入 stats 并告警。
    max_pages_per_section = 1000
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()

    async def start(self):
        for url in self.start_urls:
            normalized = _canonical_url(url)
            if normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse_list,
                errback=self._on_request_error,
                priority=20,
                meta={"section_url": normalized, "page": 1},
            )

    def parse_list(self, response):
        try:
            section_url = response.meta.get("section_url") or response.url
            page = int(response.meta.get("page", 1))
            self._inc("hbsa/list_pages")
            if page == 1:
                yield from self._schedule_pagination(response, section_url)
            for item in self._iter_list_items(response):
                url = _canonical_url(urljoin(response.url, item["link"]))
                if not self._is_article(url):
                    continue
                if url in self._seen_articles:
                    continue
                self._seen_articles.add(url)
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self._on_request_error,
                    # 详情优先于分页，避免慢站点在超时前只抓列表不出条目。
                    priority=50,
                    meta={
                        "list_title": item["title"],
                        "list_date": item["date"],
                        "section_url": section_url,
                    },
                )
        except Exception as exc:  # 单页解析失败不拖垮整站
            self._inc("hbsa/errors")
            self.logger.exception("parse_list failed: %s (%s)", response.url, exc)

    def parse_detail(self, response):
        try:
            self._inc("hbsa/detail_pages")
            section = self._extract_section(response)
            if section is None:
                self._inc("hbsa/dropped_no_section")
                self.logger.warning("detail section not found: %s", response.url)
                return

            title_parts = section.xpath(DETAIL_TITLE_XPATH).getall()
            title = _clean(" ".join(title_parts)) or _clean(response.meta.get("list_title"))
            if not title:
                self._inc("hbsa/dropped_no_title")
                self.logger.warning("detail title not found: %s", response.url)
                return

            body = self._extract_body(section)
            if body is None:
                self._inc("hbsa/dropped_no_body")
                self.logger.warning("detail body not found: %s", response.url)
                return
            self._strip_noise(body)

            content = _node_text(body)
            if len(content) < self.min_content_length:
                self._inc("hbsa/dropped_short")
                self.logger.warning(
                    "detail content too short (%s chars): %s", len(content), response.url
                )
                return

            content_html = _node_html(body)
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(section, response) or _clean(
                response.meta.get("list_date")
            )
            author = _normalize_author(" ".join(section.xpath(DETAIL_AUTHOR_XPATH).getall()))
            source = self._extract_source(section)

            self._inc("hbsa/items")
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
                "source": source or self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlsplit(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:  # 单篇失败只记统计
            self._inc("hbsa/errors")
            self.logger.exception("parse_detail failed: %s (%s)", response.url, exc)

    def _schedule_pagination(self, response, section_url):
        total_pages = self._total_pages(response)
        if total_pages <= 1:
            return
        last_page = min(total_pages, self.max_pages_per_section)
        if total_pages > last_page:
            self._inc("hbsa/truncated_sections")
            self._inc("hbsa/truncated_pages", total_pages - last_page)
            self.logger.warning(
                "section truncated at %s/%s pages: %s", last_page, total_pages, response.url
            )
        for number in range(2, last_page + 1):
            url = _canonical_url(urljoin(response.url, f"art_page{number}.html"))
            if url in self._seen_sections:
                continue
            self._seen_sections.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self._on_request_error,
                priority=0,
                meta={"section_url": section_url, "page": number},
            )

    def _total_pages(self, response):
        page_text = _clean(" ".join(response.xpath(LIST_PAGE_TEXT_XPATH).getall()))
        match = _TOTAL_PAGE_RE.search(page_text)
        if match:
            return int(match.group(1))
        numbers = []
        for value in response.xpath(LIST_PAGE_LINK_XPATH).re(_ART_PAGE_RE.pattern):
            if value.isdigit():
                numbers.append(int(value))
        return max(numbers) if numbers else 1

    def _iter_list_items(self, response):
        for node in response.xpath(LIST_ITEM_XPATH):
            link = _clean(node.xpath(LIST_LINK_XPATH).get())
            title = _clean(node.xpath(LIST_TITLE_XPATH).get())
            if not title:
                title = _node_text(node.xpath("./a")[0]) if node.xpath("./a") else ""
            date = _normalize_date(" ".join(node.xpath(LIST_DATE_XPATH).getall()))
            if link and title:
                yield {"link": link, "title": title, "date": date}

    def _extract_section(self, response):
        nodes = response.xpath(DETAIL_SECTION_XPATH)
        return nodes[0] if nodes else None

    def _extract_body(self, section):
        nodes = section.xpath(DETAIL_BODY_XPATH)
        if not nodes:
            nodes = section.xpath(DETAIL_BODY_FALLBACK_XPATH)
        return nodes[0] if nodes else None

    def _strip_noise(self, body):
        # body 是 Selector：先取底层 lxml 元素，才能读写 class/id 和摘除节点。
        for node in body.xpath(".//*[@class or @id]"):
            element = node.root
            marker = " ".join(
                filter(None, [element.get("class"), element.get("id")])
            ).lower()
            if not marker:
                continue
            if any(keyword in marker for keyword in NOISE_MARKERS):
                try:
                    element.drop_tree()
                except AttributeError:
                    parent = element.getparent()
                    if parent is not None:
                        parent.remove(element)

    def _extract_date(self, section, response):
        for value in section.xpath("./h6//span/text()").getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        for value in section.xpath("./h6//text()").getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        for xpath in DATE_META_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    def _extract_source(self, section):
        for value in section.xpath("./h6/span[1]/text()").getall():
            text = _clean(value)
            if text and not _DATE_RE.search(text):
                return text
        return ""

    def _is_article(self, url):
        parts = urlsplit(url)
        if parts.hostname and parts.hostname.lower() != "hbsa.hebei.gov.cn":
            return False
        path = parts.path
        if _BINARY_EXT.search(path):
            return False
        return any(re.search(pattern, path) for pattern in DETAIL_PATTERNS)

    def _on_request_error(self, failure):
        self._inc("hbsa/request_errors")
        self.logger.warning(
            "request failed: %s (%s)", failure.request.url, failure.getErrorMessage()
        )

    def _inc(self, key, value=1):
        with contextlib.suppress(AttributeError, TypeError):
            self.crawler.stats.inc_value(key, value)
