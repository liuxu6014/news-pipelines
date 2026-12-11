"""'std.samr.gov.cn'（国家标准信息公共服务平台）国家标准公告爬虫。

站点真实结构（2026-12 探测）：

- 栏目页：``https://std.samr.gov.cn/noc/nocGB`` 为“国家标准公告”列表页，
  页面用 bootstrap-table 以 AJAX 方式请求下面的 JSON 接口；
- 列表接口：``https://std.samr.gov.cn/noc/search/nocGBPage?pageNumber=N&pageSize=M``
  返回 ``application/json``，字段 ``total`` / ``pageNumber`` / ``rows``，
  每行含 ``CODE``（公告号）、``TITLE``（公告标题）、``NOTICE_DATE``（发布日期）、
  ``PID``（详情主键）、``id``；
- 详情页：``https://std.sacinfo.org.cn/gnoc/queryInfo?id=<PID>`` 服务端渲染 HTML，
  正文容器为 ``div.notice-content``，其中 ``p.ntitle`` 为标题、
  ``p.zhengwen`` 为正文、``p.luokuan`` 为落款单位与成文日期；批量批准/废止类
  公告的标准清单表格位于其紧邻兄弟节点 ``div.std-list``（桌面端 ``table`` 为正文主体，
  移动端 ``div.m-box`` 是同一批数据的重复版本，需跳过）。

因此本爬虫：1) 从栏目页对应的 JSON 接口分页抓取公告列表；2) 逐条请求详情页，
按真实容器解析标题/作者/时间/正文（含标准清单表格）/图片；3) 交给 Markdown 管线。
"""
import json
import re
from datetime import datetime
from html import escape as _html_escape
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# 部分旧版公告页把落款机关写在 p.zhengwen 末尾（p.luokuan 为空），
# 仅识别正文最后一句里以机关后缀结尾的落款，避免把普通正文误当作者。
_ISSUER_RE = re.compile(
    r"(?:国家市场监督管理总局|国家标准化管理委员会|国家质量监督检验检疫总局|"
    r"国家质量技术监督局|卫生部|国务院|[一-龥]{2,15}(?:部|委|局|总局|委员会))"
)

# ---- 站点常量（真实栏目 / 接口 / 详情地址）----
SITE_HOST = 'std.samr.gov.cn'
ENTRY_URL = 'https://std.samr.gov.cn/'
SECTION_NOC_GB = 'https://std.samr.gov.cn/noc/nocGB'
LIST_API = 'https://std.samr.gov.cn/noc/search/nocGBPage'
DETAIL_URL = 'https://std.sacinfo.org.cn/gnoc/queryInfo?id={pid}'

# ---- 详情页真实 XPath（服务端渲染）----
DETAIL_CONTAINER_XPATH = '//div[contains(@class,"notice-content")]'
DETAIL_TITLE_XPATH = '//div[contains(@class,"notice-content")]//p[contains(@class,"ntitle")]'
DETAIL_LUOKUAN_XPATH = '//div[contains(@class,"notice-content")]//p[contains(@class,"luokuan")]'
# 正文 = 容器内除标题(p.ntitle)、落款(p.luokuan)外的所有块级子节点（p.zhengwen/表格/图片等）。
DETAIL_BODY_XPATH = './*[not(contains(@class,"ntitle")) and not(contains(@class,"luokuan"))]'
# 批量批准/废止公告的标准清单表格：notice-content 的兄弟节点 div.std-list 下的桌面端 table。
DETAIL_STD_LIST_XPATH = '../div[contains(@class,"std-list")]/table'
DETAIL_DATE_META_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
)

# URL 去重时剔除的跟踪参数。
_TRACKING_PARAMS = {
    "spss", "from", "source", "share", "share_token", "isappinstalled", "scene",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
}


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _to_int(value):
    """安全转换接口里的 total（可能带千分位逗号或为非数字）。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(str(value or "").replace(",", "").strip())
    except (TypeError, ValueError):
        return 0


def _normalize_url(url):
    """规范化 URL：去 fragment、去跟踪参数、去末尾斜杠、主机小写。"""
    url = str(url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return url
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS and not key.lower().startswith("utm_")
    ]
    path = parsed.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return urlunparse(
        (parsed.scheme.lower(), parsed.netloc.lower(), path, "", urlencode(query, doseq=True), "")
    )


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


def _extract_std_list(container):
    """提取公告主体中的标准清单表格，返回 ``(表格 HTML, 表格纯文本)``。

    公告的标准列表在 ``div.notice-content`` 的兄弟节点 ``div.std-list`` 内：
    桌面端 ``table`` 是正文主体，移动端 ``div.m-box`` 是同一批数据的重复版本；
    且标准名单元格同时含可见 ``a.a1`` 与隐藏 ``a.a2``（文本重复）。这里只读取
    桌面表格并重建为纯文本表格，避免正文缺失（只抓到开头摘要）或整段重复。
    """
    html_tables = []
    text_lines = []
    for table in container.xpath(DETAIL_STD_LIST_XPATH):
        rows_html = []
        for tr in table.xpath('.//tr'):
            cells = []
            for cell in tr.xpath('./th|./td'):
                visible = cell.xpath('.//a[contains(@class,"a1")]')
                text = (
                    _clean(" ".join(visible[0].xpath('.//text()').getall()))
                    if visible
                    else _node_text(cell)
                )
                cells.append(text)
            if not any(cells):
                continue
            rows_html.append(
                "<tr>" + "".join(f"<td>{_html_escape(cell)}</td>" for cell in cells) + "</tr>"
            )
            text_lines.append(" ".join(cell for cell in cells if cell))
        if rows_html:
            html_tables.append("<table>" + "".join(rows_html) + "</table>")
    return "".join(html_tables), "\n".join(text_lines)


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


_SYNCED_SECTION_URLS = [
    'https://std.samr.gov.cn/org',
    'https://std.samr.gov.cn/gb',
    'https://std.samr.gov.cn/gb/gbOpinion',
    'https://std.samr.gov.cn/gb/withdrawnReview',
    'https://std.samr.gov.cn/gb/gbSuggestionPlan',
    'https://std.samr.gov.cn/gfs/gfsSuggestionPlan',
    'https://std.samr.gov.cn/gsm/gsmPlanPublic',
    'https://std.samr.gov.cn/gb/gbqSuggestion',
    'https://std.samr.gov.cn/gb/gbPlanDraft',
    'https://std.samr.gov.cn/qbprop/introduce',
    'https://std.samr.gov.cn/noc/nocHB',
    'https://std.samr.gov.cn/noc/nocDB',
    'https://std.samr.gov.cn/noc/nocCMR',
    'https://std.samr.gov.cn/noc/nocPlan',
    'https://std.samr.gov.cn/gb/gbProcessInfo',
    'https://std.samr.gov.cn/gb/gbzProcessInfo',
    'https://std.samr.gov.cn/gb/gbQuery',
    'https://std.samr.gov.cn/org/orgTcQuery',
    'https://std.samr.gov.cn/gsm/query',
    'https://std.samr.gov.cn/gfs/query',
    'https://std.samr.gov.cn/gj',
    'https://std.samr.gov.cn/gj/news?op=ISO',
    'https://std.samr.gov.cn/gj/orgCn?type=ISO',
    'https://std.samr.gov.cn/gj/std?op=ISO',
    'https://std.samr.gov.cn/gw',
    'https://std.samr.gov.cn/gw/news?channelId=89',
    'https://std.samr.gov.cn/gj/news?op=IEC',
    'https://std.samr.gov.cn/gw/news?channelId=88',
    'https://std.samr.gov.cn/gw/news?channelId=90',
    'https://std.samr.gov.cn/gw/news?channelId=91',
    'https://std.samr.gov.cn/gw/news?channelId=92',
]

class XPathStdSamrGovCnSpider(scrapy.Spider):
    name = '133_std_samr_gov_cn'
    site_id = 'std.samr.gov.cn'
    site_name = '全国标准信息公共服务平台'
    site_type = 'standard'
    language = 'zh-CN'
    source_title = '国家标准公告'
    source_name = '国家标准信息公共服务平台'
    source_category = '标准化管理'
    source_site = 'https://std.samr.gov.cn/'
    allowed_domains = ['samr.gov.cn', 'sacinfo.org.cn']
    entry_url = ENTRY_URL
    # 站点唯一的新闻/公告类栏目就是“国家标准公告”，导航里的标准类型与办事服务不算栏目。
    section_urls = [SECTION_NOC_GB]
    start_urls = [SECTION_NOC_GB]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    PAGE_SIZE = 100
    MAX_PAGES = 200  # 安全上限，防止接口异常时无限翻页；被截断会记 stats。
    MIN_CONTENT_LENGTH = 80

    custom_settings = {
        # 公告详情页由 std.sacinfo.org.cn（标准信息查询服务）服务端渲染，需显式放行。
        "SSRF_ALLOWED_HOSTS": ['samr.gov.cn', '*.samr.gov.cn', 'sacinfo.org.cn', '*.sacinfo.org.cn'],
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_pids = set()       # 文章去重（PID）
        self._seen_article_urls = set()  # 文章 URL 去重（规范化后的详情 URL）
        self._seen_sections = set()   # 栏目 URL 去重

    # ---------- 基础设施 ----------
    def _stat(self, key, count=1):
        stats = getattr(self.crawler, "stats", None) if getattr(self, "crawler", None) else None
        if stats is not None:
            stats.inc_value(key, count=count)

    def _page_url(self, page):
        return f"{LIST_API}?pageNumber={page}&pageSize={self.PAGE_SIZE}"

    # ---------- 列表 ----------
    async def start(self):
        sections = list(self.section_urls or []) or list(self.start_urls or []) or [SECTION_NOC_GB]
        for section in sections:
            section_url = _normalize_url(section)
            if not section_url:
                continue
            if section_url in self._seen_sections:
                self._stat("std_samr/duplicate_sections")
                continue
            self._seen_sections.add(section_url)
            request_url = (
                section_url if "nocgbpage" in section_url.lower() else self._page_url(1)
            )
            yield scrapy.Request(
                request_url,
                callback=self.parse_list,
                errback=self.handle_error,
                meta={"page": 1, "fetched": 0, "section": section_url},
                dont_filter=True,
            )

    def parse_list(self, response):
        """解析公告列表 JSON，逐条请求详情并基于实际返回行数推进分页。"""
        page = int(response.meta.get("page") or 1)
        fetched = int(response.meta.get("fetched") or 0)
        try:
            data = json.loads(response.text)
            if not isinstance(data, dict):
                raise ValueError("list payload is not a JSON object")
            rows = data.get("rows")
            if not isinstance(rows, list):
                rows = []
            total = _to_int(data.get("total"))
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self._stat("std_samr/list_parse_errors")
            self.logger.warning("list JSON parse failed page=%s url=%s: %s", page, response.url, exc)
            return

        self._stat("std_samr/list_pages")
        self._stat("std_samr/list_rows", len(rows))
        new_rows = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            pid = _clean(row.get("PID"))
            if not pid:
                continue
            pid_key = pid.upper()
            detail_url = DETAIL_URL.format(pid=pid)
            article_key = _normalize_url(detail_url)
            if pid_key in self._seen_pids or article_key in self._seen_article_urls:
                self._stat("std_samr/duplicate_articles")
                continue
            self._seen_pids.add(pid_key)
            self._seen_article_urls.add(article_key)
            new_rows += 1
            yield scrapy.Request(
                detail_url,
                callback=self.parse_detail,
                errback=self.handle_error,
                meta={
                    "list_title": _clean(row.get("TITLE")),
                    "notice_date": _clean(row.get("NOTICE_DATE")),
                    "notice_code": _clean(row.get("CODE")),
                    "source_category": self.source_category,
                },
            )

        fetched += len(rows)
        if not rows:
            self._stat("std_samr/empty_pages")
            return
        # 接口忽略 pageNumber、每页都返回同一批数据时终止，避免无意义翻页。
        if new_rows == 0 and page > 1:
            self._stat("std_samr/pagination_stalled")
            self.logger.info("pagination stalled at page=%s, stop.", page)
            return
        if total > 0 and fetched >= total:
            return
        if page >= self.MAX_PAGES:
            self._stat("std_samr/pagination_truncated")
            self.logger.warning("reach MAX_PAGES=%s, stop pagination.", self.MAX_PAGES)
            return
        yield scrapy.Request(
            self._page_url(page + 1),
            callback=self.parse_list,
            errback=self.handle_error,
            meta={"page": page + 1, "fetched": fetched, "section": response.meta.get("section", "")},
            dont_filter=True,
        )

    # ---------- 详情 ----------
    def parse_detail(self, response):
        try:
            title = self._extract_title(response) or _clean(response.meta.get("list_title"))
            if not title:
                self._stat("std_samr/detail_missing_title")
                self.logger.warning("detail missing title: %s", response.url)
                return

            containers = response.xpath(DETAIL_CONTAINER_XPATH)
            if not containers:
                self._stat("std_samr/detail_no_container")
                self.logger.warning("detail container not found: %s", response.url)
                return

            container = containers[0]
            body_nodes = container.xpath(DETAIL_BODY_XPATH)
            if not body_nodes:
                body_nodes = container.xpath('./p[contains(@class,"zhengwen")]')
            body_text = "\n".join(
                text for text in (_node_text(node) for node in body_nodes) if text
            )
            # 标准清单表格是公告正文主体（只抓 notice-content 会只剩开头摘要）。
            list_html, list_text = _extract_std_list(container)
            content_html = "".join(node.get() or "" for node in body_nodes) + list_html
            content = "\n".join(part for part in (body_text, list_text) if part)
            if not content:
                content = _node_text(container)
            content = content.strip()
            if len(content) < self.MIN_CONTENT_LENGTH:
                self._stat("std_samr/content_too_short")
                self.logger.info(
                    "content too short (%s chars), dropped: %s", len(content), response.url
                )
                return

            content_md = html_to_markdown(content_html, response.url) or content
            images = html_images(content_html, response.url)
            author = self._extract_author(response) or self._extract_author_from_body(
                body_nodes, body_text
            )
            publish_time = (
                _normalize_date(response.meta.get("notice_date"))
                or self._extract_date(response)
            )

            self._stat("std_samr/detail_ok")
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
                "domain": SITE_HOST,
            }
        except Exception:
            self._stat("std_samr/detail_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_title(self, response):
        for node in response.xpath(DETAIL_TITLE_XPATH):
            text = node.xpath("string(.)").get()
            cleaned = _clean(text)
            if cleaned:
                return cleaned
        # 批量标准公告页的 p.ntitle 为空，用落款日期生成可区分的标题，
        # 避免整页因缺标题被丢弃；日期来自页面真实落款，不编造。
        for node in response.xpath(DETAIL_LUOKUAN_XPATH):
            text = _node_text(node)
            match = _DATE_RE.search(text)
            if match:
                return _clean(f"国家标准公告 {match.group(0)}")
        return ""

    def _extract_author(self, response):
        """作者取落款单位（p.luokuan 中非日期的那一行），站点无作者则返回空串。"""
        for node in response.xpath(DETAIL_LUOKUAN_XPATH):
            text = _node_text(node)
            if text and not _DATE_RE.search(text):
                return text
        return _first_text(
            response,
            (
                "//meta[@name='author']/@content",
                "//meta[@property='article:author']/@content",
            ),
        )

    def _extract_author_from_body(self, body_nodes, content):
        """旧版详情页的落款机关可能落在正文末尾，取最后一句中以机关后缀结尾的文本。"""
        for node in body_nodes:
            text = _node_text(node)
            if not text:
                continue
            tail = text.rsplit("。", 1)[-1].strip() if "。" in text else ""
            if tail and len(tail) <= 60 and _ISSUER_RE.search(tail):
                return tail
        tail = content.rsplit("。", 1)[-1].strip() if "。" in content else ""
        if tail and len(tail) <= 60 and _ISSUER_RE.search(tail):
            return tail
        return ""

    def _extract_date(self, response):
        for node in response.xpath(DETAIL_LUOKUAN_XPATH):
            text = _node_text(node)
            if _DATE_RE.search(text):
                normalized = _normalize_date(text)
                if normalized:
                    return normalized
        for xpath in DETAIL_DATE_META_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    # ---------- 错误兜底 ----------
    def handle_error(self, failure):
        self._stat("std_samr/request_errors")
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))
