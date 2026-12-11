"""'民政部'（'政策机构'）独立 XPath 爬虫。

站点：'https://www.mca.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测，见 run_state/probe/088_xxgk_mca_gov_cn/）：

* 新闻中心栏目：n163 时政要闻、n164 民政要闻、n165 通知公告、n166 媒体报道、
  n167 业务动态、n168 地方动态。
* n164/n165/n166/n167/n168 列表页为 ``td.arlisttd``（标题在 ``a/@title``，
  日期在紧随其后的 ``td.timedefault``）；分页链接由页面底部
  ``<div style="display:none">`` 内的 ``index_<comp>_<N>.html`` 提供，
  分页响应是纯表格片段（AJAX fragment），仍可由 XPath 解析。
* n163 列表页为 ``ul.alist_ul > li > a.artitle + span``，无分页。
* 详情页正文容器为 ``div.artext div#zoom``，标题为 ``h3.mtitle``，
  时间/来源在 ``div.source > center``；站点无作者节点，author 输出空字符串。
* ``xxgk.mca.gov.cn`` 子域当前 DNS 不可解析，实际内容已迁移至
  ``www.mca.gov.cn``，故入口与栏目统一使用 www 主站。
"""

import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_TAG_RE = re.compile(r"<[^>]+>")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# 详情页 URL 形态：/n152/n164/c1662004999980015289/content.html
_ARTICLE_PATH_RE = re.compile(r"/c\d+/content\.html$", re.I)
# 分页链接形态：index_1284_1.html
_PAGE_HREF_RE = re.compile(r"index_\d+_\d+\.html$", re.I)
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "scm", "spss", "from", "source", "share_token", "gclid", "fbclid",
}

# ---- 列表选择器（实测结构）----
LIST_CELL_XPATH = "//td[contains(concat(' ', normalize-space(@class), ' '), ' arlisttd ')]"
LIST_DATE_XPATH = "following-sibling::td[contains(@class,'timedefault')]/text()"
N163_ITEM_XPATH = "//ul[contains(@class,'alist_ul')]/li[a[@href]]"
PAGE_LINK_XPATH = "//div[contains(@style,'display:none')]//a[contains(@href,'index_')]/@href"

# ---- 详情选择器（实测结构）----
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'artext')]//h3[contains(@class,'mtitle')]//text()",
    "//h3[contains(@class,'mtitle')]//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'artext')]//div[@id='zoom']",
    "//div[@id='zoom']",
    "//div[contains(@class,'artext')]",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'artext')]//div[contains(@class,'source')]//center//text()",
    "//div[contains(@class,'source')]//center//text()",
    "//div[contains(@class,'source')]//text()",
)
# 站点详情页没有作者节点；保留扩展位但绝不编造。
DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'artext')]//*[contains(@class,'author')]//text()",
)

DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//time/@datetime",
    "//time//text()",
)

# 正文容器内需要剔除的侧栏/分享/推荐/评论类节点。
NOISE_XPATH = (
    ".//script|.//style|.//noscript|.//nav|.//aside|.//footer|.//form"
    "|.//*[contains(@class,'share') or contains(@class,'related')"
    " or contains(@class,'recommend') or contains(@class,'comment')"
    " or contains(@class,'qrcode') or contains(@id,'qrcode')"
    " or contains(@class,'sjsm') or contains(@class,'dxzxiti')]"
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _strip_tags(value):
    return _clean(_TAG_RE.sub("", str(value or "")))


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


def _first_joined_text(response, xpaths):
    for xpath in xpaths:
        values = response.xpath(xpath).getall()
        text = _clean(" ".join(values))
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


def _canonicalize(url):
    """去 fragment、跟踪参数与末尾斜杠，降低重复入队。"""
    url = str(url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS and not key.lower().startswith("utm_")
    ]
    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            "",
            urlencode(query, doseq=True),
            "",
        )
    )


_SYNCED_SECTION_URLS = [
    'https://www.mca.gov.cn/n152/n162/index.html',
    'https://www.mca.gov.cn/n152/n170/index.html',
    'https://www.mca.gov.cn/n156/n2679/index.html',
    'https://www.mca.gov.cn/n156/n188/index.html',
    'https://www.mca.gov.cn/gdnps/pc/index.jsp?mtype=1',
    'https://www.mca.gov.cn/gdnps/pc/index.jsp?mtype=4',
    'https://www.mca.gov.cn/gdnps/pc/gzk/index.jsp',
    'https://www.mca.gov.cn/gdnps/pc/gfxwj/index.jsp',
    'https://www.mca.gov.cn/gdnps/pc/index.jsp?mtype=6',
    'https://www.mca.gov.cn/gdnps/pc/index.jsp?mtype=7',
]

class XPathXxgkMcaGovCnSpider(scrapy.Spider):
    name = '088_xxgk_mca_gov_cn'
    site_id = 'www.mca.gov.cn'
    site_name = '民政部'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '民政部'
    source_name = '民政部'
    source_category = '政策机构'
    source_site = 'https://www.mca.gov.cn/'
    allowed_domains = ['mca.gov.cn']
    entry_url = 'https://www.mca.gov.cn/'
    section_urls = [
        'https://www.mca.gov.cn/n152/n163/index.html',  # 时政要闻（无分页）
        'https://www.mca.gov.cn/n152/n164/index.html',  # 民政要闻
        'https://www.mca.gov.cn/n152/n165/index.html',  # 通知公告
        'https://www.mca.gov.cn/n152/n166/index.html',  # 媒体报道
        'https://www.mca.gov.cn/n152/n167/index.html',  # 业务动态
        'https://www.mca.gov.cn/n152/n168/index.html',  # 地方动态
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['mca.gov.cn', '*.mca.gov.cn'],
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

    # 每栏目分页安全上限（含第一页）；超出部分记录并在日志中告警。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._truncated_pages = {}
        self._stats = {
            "list_errors": 0,
            "detail_errors": 0,
            "too_short": 0,
            "non_html": 0,
            "duplicates": 0,
        }

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            canonical = _canonicalize(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section": canonical, "page": 0, "is_first_page": True},
            )

    def parse_list(self, response):
        section = response.meta.get("section") or _canonicalize(response.url)
        try:
            for href, title, list_date in self._iter_list_items(response):
                absolute = urljoin(response.url, href)
                if not self._is_article(absolute):
                    continue
                canonical = _canonicalize(absolute)
                if not canonical:
                    continue
                if canonical in self._seen_articles:
                    self._stats["duplicates"] += 1
                    continue
                self._seen_articles.add(canonical)
                yield scrapy.Request(
                    absolute,
                    callback=self.parse_detail,
                    errback=self.on_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section": section,
                    },
                )
        except Exception as exc:  # 单页失败不影响后续栏目
            self._stats["list_errors"] += 1
            self.logger.exception("parse_list failed url=%s error=%s", response.url, exc)

        if not response.meta.get("is_first_page"):
            return
        try:
            yield from self._iter_pagination(response, section)
        except Exception as exc:
            self._stats["list_errors"] += 1
            self.logger.exception("pagination failed url=%s error=%s", response.url, exc)

    def _iter_pagination(self, response, section):
        page_links = []
        seen = set()
        for href in response.xpath(PAGE_LINK_XPATH).getall():
            href = _clean(href)
            if not href or not _PAGE_HREF_RE.search(href) or href in seen:
                continue
            seen.add(href)
            page_links.append(href)
        if not page_links:
            return
        limit = max(self.max_pages_per_section - 1, 0)
        if len(page_links) > limit:
            self._truncated_pages[section] = len(page_links) - limit
            self.logger.warning(
                "pagination truncated section=%s total=%d kept=%d (newest pages kept; "
                "index_N 越大越新，首页 index.html 最新)",
                section,
                len(page_links),
                limit,
            )
            # 本站在隐藏 div 中按“旧→新”顺序列出 index_1...index_N，index.html 为最新页；
            # 截断时保留末尾（最新）的页码，避免只抓到最老的存量页。
            kept_links = page_links[-limit:] if limit > 0 else []
        else:
            kept_links = page_links
        for index, href in enumerate(kept_links, start=1):
            url = urljoin(response.url, href)
            canonical = _canonicalize(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section": section, "page": index, "is_first_page": False},
            )

    def _iter_list_items(self, response):
        """先从 td.arlisttd 取列表，再兼容 n163 的 ul.alist_ul/li 结构。"""
        for node in response.xpath(LIST_CELL_XPATH):
            anchors = node.xpath(".//a[@href]")
            if not anchors:
                continue
            href = (anchors[0].xpath("@href").get() or "").strip()
            title = (
                anchors[0].xpath("@title").get()
                or _node_text(anchors[0])
                or node.xpath(".//text()").get()
            )
            date_text = " ".join(node.xpath(LIST_DATE_XPATH).getall())
            if href and _strip_tags(title):
                yield href, _strip_tags(title), _clean(date_text)
        for node in response.xpath(N163_ITEM_XPATH):
            anchors = node.xpath("./a[@href]")
            if not anchors:
                continue
            href = (anchors[0].xpath("@href").get() or "").strip()
            title = (
                anchors[0].xpath("@title").get()
                or _node_text(anchors[0])
                or node.xpath("./a[@href]/text()").get()
            )
            date_text = " ".join(node.xpath("./span//text()").getall())
            if href and _strip_tags(title):
                yield href, _strip_tags(title), _clean(date_text)

    def parse_detail(self, response):
        try:
            if not isinstance(response, scrapy.http.TextResponse):
                self._stats["non_html"] += 1
                self.logger.warning("skip non-text response url=%s", response.url)
                return
            title = _first_joined_text(response, DETAIL_TITLE_XPATH) or _strip_tags(
                response.meta.get("list_title")
            )
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._stats["too_short"] += 1
                self.logger.warning("no content node url=%s", response.url)
                return
            self._strip_noise(content_node)
            content_html = content_node.get() or ""
            content = html_plain_text(content_html)
            if not content or len(content) < self.min_content_length:
                self._stats["too_short"] += 1
                self.logger.warning(
                    "content too short (%d) url=%s", len(content or ""), response.url
                )
                return
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = (
                self._extract_date(response) or _normalize_date(response.meta.get("list_date"))
            )
            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            domain = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
            yield {
                "title": _clean(title)[:300],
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
                "domain": domain,
            }
        except Exception as exc:  # 单篇失败不影响后续
            self._stats["detail_errors"] += 1
            self.logger.exception("parse_detail failed url=%s error=%s", response.url, exc)

    def _extract_content_node(self, response):
        """按站点专属选择器顺序命中首个非空节点；不做“最长文本”比较。"""
        for xpath in DETAIL_CONTENT_XPATH:
            node = response.xpath(xpath)
            if not node:
                continue
            candidate = node[0]
            if _node_text(candidate):
                return candidate
        return None

    def _strip_noise(self, node):
        try:
            noise = node.xpath(NOISE_XPATH)
        except Exception:
            return
        for item in noise:
            try:
                item.root.drop_tree()
            except Exception:
                continue

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH + DEFAULT_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        try:
            text = response.text or ""
        except Exception:
            return ""
        for match in re.finditer(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            text[:30000],
        ):
            normalized = _normalize_date(match.group(1))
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

    def _is_article(self, url):
        parsed = urlparse(url)
        path = parsed.path
        if _BINARY_EXT.search(path):
            return False
        if not _ARTICLE_PATH_RE.search(path):
            return False
        host = (parsed.hostname or "").lower()
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def on_error(self, failure):
        self._stats["detail_errors"] += 1
        request = failure.request
        self.logger.error("request failed url=%s error=%s", request.url, failure.value)

    def closed(self, reason):
        self.logger.info(
            "088_xxgk_mca_gov_cn closed reason=%s stats=%s truncated_pages=%s",
            reason,
            self._stats,
            self._truncated_pages,
        )
