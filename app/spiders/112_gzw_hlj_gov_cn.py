"""'黑龙江省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'https://gzw.hlj.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

已按站点真实结构校准（2026-12 实测）：

* 列表页由 ``ul.listul > li > a[title]`` 渲染，日期在 ``span.date``；
* 列表分页不是静态 HTML，页面脚本 ``listpage.js`` 调用
  ``/common/search/{channelId}?_isAgg=...&_isJson=true&_pageSize=...&page=N`` 返回
  JSON（``data.total`` / ``data.results[].title|url|publishedTimeStr``）；
  channelId 取自栏目页 ``meta[name=channelId]``（zfxxgk 页为 ``meta[id=channelId]``）；
* 详情页标题为 ``h1.article_title``，日期为 ``div.article_attr span.date > b``，
  来源为 ``span.ly > b``，正文容器为 ``div#zoomcon.article_content``；
* 文章 URL 形态为 ``/gzw/<栏目>/YYYYMM/c00_<id>.shtml``（访谈等栏目目录名可为字母）；
* 站点不提供作者字段，``author`` 输出空字符串，不做编造。
"""

import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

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
_ARTICLE_RE = re.compile(r"/gzw/[a-z0-9]+/\d{6}/c\d+_\d+\.shtml$", re.I)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share", "gclid", "yclid")
_SITE_SUFFIX = "_省国有资产监督管理委员会"

# 实测自首页导航与各栏目页：新闻 / 动态 / 公告 / 党建子栏目 / 政策 / 预决算 / 访谈。
# (栏目 URL, 是否聚合子栏目)；专题专栏（c104284）为专题广告、国企风采为外链目录，
# 政务服务/政民互动/导航/页脚均不作为采集栏目，故不列入。
SECTION_CONFIGS = (
    ("https://gzw.hlj.gov.cn/gzw/c104193/common_list.shtml", False),  # 国资要闻
    ("https://gzw.hlj.gov.cn/gzw/c104194/common_list.shtml", False),  # 工作动态
    ("https://gzw.hlj.gov.cn/gzw/c104198/common_list.shtml", False),  # 企业动态
    ("https://gzw.hlj.gov.cn/gzw/c104199/common_list.shtml", False),  # 通知公告
    ("https://gzw.hlj.gov.cn/gzw/c104203/common_list.shtml", False),  # 机关党建（党建之窗）
    ("https://gzw.hlj.gov.cn/gzw/c104204/common_list.shtml", False),  # 企业党建
    ("https://gzw.hlj.gov.cn/gzw/c104205/common_list.shtml", False),  # 人才建设
    ("https://gzw.hlj.gov.cn/gzw/c104206/common_list.shtml", False),  # 群团工作
    ("https://gzw.hlj.gov.cn/gzw/c104270/common_list.shtml", False),  # 数据下载
    ("https://gzw.hlj.gov.cn/gzw/c104272/common_list.shtml", False),  # 招聘信息
    ("https://gzw.hlj.gov.cn/gzw/zxft/common_olist.shtml", False),  # 在线访谈
    ("https://gzw.hlj.gov.cn/gzw/c104211/zfxxgk.shtml?tab=gkzc", False),  # 规范性文件
    ("https://gzw.hlj.gov.cn/gzw/c104212/zfxxgk.shtml?tab=qtwj", False),  # 其它文件
    ("https://gzw.hlj.gov.cn/gzw/c104213/zfxxgk.shtml?tab=zcjd", True),  # 政策解读（聚合子栏目）
    ("https://gzw.hlj.gov.cn/gzw/c104237/zfxxgk.shtml?tab=czyjs", True),  # 预决算公开（聚合子栏目）
    ("https://gzw.hlj.gov.cn/gzw/c104234/zfxxgk.shtml?tab=", False),  # 建议提案办理
)

_SEARCH_API = (
    "/common/search/{channel_id}?_isAgg={agg}&_isJson=true"
    "&_pageSize={page_size}&_template=index&_rangeTimeGte=&_channelName=&page={page}"
)

# ---- 列表页（实测：ul.listul > li > a[title] + span.date）----
LIST_ITEM_XPATH = "//ul[contains(concat(' ', normalize-space(@class), ' '), ' listul ')]/li"
LIST_LINK_XPATH = ".//a/@href"
LIST_TITLE_XPATH = ".//a/@title"
LIST_DATE_XPATH = ".//span[contains(@class,'date')]/text()"

# ---- 详情页（实测：h1.article_title / span.date > b / span.ly > b / div#zoomcon）----
DETAIL_TITLE_XPATH = (
    "//h1[contains(@class,'article_title')]/text()",
    "//meta[@name='ArticleTitle']/@content",
    "//h1//text()",
    "//title/text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='zoomcon']",
    "//div[contains(@class,'article_content')]",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'article_attr')]//span[contains(@class,'date')]/b/text()",
    "//span[contains(@class,'date')]/b/text()",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@name='dc.date']/@content",
    "//time/@datetime",
    "//time//text()",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//span[contains(@class,'ly')]/b/text()",
)
DETAIL_CATEGORY_XPATH = (
    "//meta[@name='ColumnName']/@content",
)

# 正文内需要剔除的模板节点：脚本/分享/相关阅读/推荐/评论/打印。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'print')]",
)

# 取正文纯文本时按叶子块级节点分段，避免整页文本压平成一行。
_BLOCK_XPATH = (
    ".//*[self::p or self::div or self::li or self::tr or self::h1 or self::h2 "
    "or self::h3 or self::h4 or self::h5 or self::h6]"
    "[not(descendant::p) and not(descendant::div) and not(descendant::li) "
    "and not(descendant::tr) and not(descendant::h1) and not(descendant::h2) "
    "and not(descendant::h3) and not(descendant::h4) and not(descendant::h5) "
    "and not(descendant::h6)]"
)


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


def _strip_label(value, labels):
    text = _clean(value)
    for label in labels:
        for sep in ("：", ":"):
            prefix = label + sep
            if text.startswith(prefix):
                return _clean(text[len(prefix):])
    return text


def _clean_meta(value):
    """把站点用字符串 "null"/"none" 占位的空值视为空串。"""
    text = _clean(value)
    return "" if text.lower() in ("null", "none", "undefined") else text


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
    """删除正文容器内的模板/推荐/分享节点，返回同一节点。"""
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
            else:
                parent = getattr(root, "getparent", lambda: None)()
                if parent is not None:
                    with contextlib.suppress(AttributeError, ValueError):
                        parent.remove(root)
    return node


_SYNCED_SECTION_URLS = [
    'https://gzw.hlj.gov.cn/gzw/c103550/common_list.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104239/common_olist.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104240/common_olist.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104242/common_olist.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104243/common_olist.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104238/common_lists.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104241/common_lists.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104211/zfxxgk.shtml?tab=gfxwj',
    'https://gzw.hlj.gov.cn/gzw/c104212/zfxxgk.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104216/zfxxgk.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104226/zfxxgk.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104234/zfxxgk.shtml',
    'https://gzw.hlj.gov.cn/gzw/gknb/zfxxgk.shtml?tab=gknd',
    'https://gzw.hlj.gov.cn/gzw/c104259/zfxxgk.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104260/zfxxgk.shtml',
    'https://gzw.hlj.gov.cn/gzw/c104209/zfxxgk.shtml?tab=gkzc',
]

class XPathGzwHljGovCnSpider(scrapy.Spider):
    name = '112_gzw_hlj_gov_cn'
    site_id = 'gzw.hlj.gov.cn'
    site_name = '黑龙江省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '黑龙江省国有资产监督管理委员会'
    source_name = '黑龙江省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'https://gzw.hlj.gov.cn/'
    allowed_domains = ['gzw.hlj.gov.cn']
    entry_url = 'https://gzw.hlj.gov.cn/'
    section_urls = [url for url, _ in SECTION_CONFIGS]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['gzw.hlj.gov.cn'],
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

    # 单栏目分页安全上限；超出部分计入 stats，不用全局 URL 预算截断分页。
    page_size = 50
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_sections = set()
        self._reported_truncation = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for section_url, is_agg in SECTION_CONFIGS:
            normalized = self._normalize_url(section_url, is_section=True)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse_section,
                errback=self.errback,
                dont_filter=True,
                meta={"section_url": normalized, "is_agg": is_agg},
            )

    def errback(self, failure):
        self._stat_inc("hlj_gzw_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    def parse_section(self, response):
        try:
            yield from self._parse_section_page(response)
        except Exception:
            self._stat_inc("hlj_gzw_section_parse_errors")
            self.logger.exception("section parse failed: %s", response.url)

    def _parse_section_page(self, response):
        section_url = response.meta.get("section_url") or response.url
        is_agg = bool(response.meta.get("is_agg"))
        channel_id = (
            response.xpath("//meta[@name='channelId']/@content").get()
            or response.xpath("//meta[@id='channelId']/@content").get()
            or ""
        ).strip()

        # 普通栏目页自带的静态列表作为兜底；zfxxgk 页的静态列表属于其它 tab，不能直接采。
        if "/zfxxgk.shtml" not in section_url:
            yield from self._yield_static_list_items(response, section_url)

        if not channel_id:
            self._stat_inc("hlj_gzw_section_without_channel")
            self.logger.warning("no channelId meta: %s", section_url)
            return

        page_url = self._build_search_url(section_url, channel_id, is_agg, 1)
        yield scrapy.Request(
            page_url,
            callback=self.parse_json_page,
            errback=self.errback,
            dont_filter=True,
            headers={
                "Referer": section_url,
                "Accept": "application/json, text/javascript, */*; q=0.01",
            },
            meta={
                "section_url": section_url,
                "is_agg": is_agg,
                "channel_id": channel_id,
                "page": 1,
            },
        )

    def _yield_static_list_items(self, response, section_url):
        for node in response.xpath(LIST_ITEM_XPATH):
            href = (node.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            title = _clean(node.xpath(LIST_TITLE_XPATH).get())
            if not title:
                paragraph = node.xpath(".//a/p")
                title = _text_of(paragraph[0]) if paragraph else _text_of(node.xpath(".//a")[0] if node.xpath(".//a") else None)
            list_date = _clean(node.xpath(LIST_DATE_XPATH).get())
            request = self._make_detail_request(href, title, list_date, section_url)
            if request is not None:
                yield request

    def parse_json_page(self, response):
        try:
            yield from self._parse_json_page(response)
        except Exception:
            self._stat_inc("hlj_gzw_json_parse_errors")
            self.logger.exception("json list parse failed: %s", response.url)

    def _parse_json_page(self, response):
        section_url = response.meta.get("section_url") or response.url
        channel_id = response.meta.get("channel_id") or ""
        is_agg = bool(response.meta.get("is_agg"))
        page = int(response.meta.get("page") or 1)

        try:
            payload = response.json()
        except (ValueError, TypeError):
            self._stat_inc("hlj_gzw_json_decode_errors")
            self.logger.warning("json decode failed: page=%s %s", page, section_url)
            return

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            self._stat_inc("hlj_gzw_json_without_data")
            self.logger.warning("json without data: page=%s %s", page, response.url)
            return

        results = data.get("results") or []
        total = int(data.get("total") or 0)
        rows = int(data.get("rows") or self.page_size) or self.page_size

        if page == 1:
            page_count = (total + rows - 1) // rows if total else 1
            max_pages = min(page_count, self.max_pages_per_section)
            if page_count > max_pages and section_url not in self._reported_truncation:
                self._reported_truncation.add(section_url)
                self._stat_inc("hlj_gzw_section_pages_truncated", page_count - max_pages)
                self.logger.warning(
                    "section truncated: keep %s of %s pages: %s",
                    max_pages,
                    page_count,
                    section_url,
                )
            for next_page in range(2, max_pages + 1):
                yield scrapy.Request(
                    self._build_search_url(section_url, channel_id, is_agg, next_page),
                    callback=self.parse_json_page,
                    errback=self.errback,
                    dont_filter=True,
                    headers={
                        "Referer": section_url,
                        "Accept": "application/json, text/javascript, */*; q=0.01",
                    },
                    meta={
                        "section_url": section_url,
                        "is_agg": is_agg,
                        "channel_id": channel_id,
                        "page": next_page,
                    },
                )

        if not results:
            self._stat_inc("hlj_gzw_json_pages_without_items")
            self.logger.warning("json page without items: page=%s %s", page, response.url)
            return

        for row in results:
            if not isinstance(row, dict):
                continue
            href = str(row.get("url") or "").strip()
            title = _clean(row.get("title"))
            list_date = _clean(row.get("publishedTimeStr"))
            request = self._make_detail_request(href, title, list_date, section_url)
            if request is not None:
                yield request

    def _make_detail_request(self, href, title, list_date, section_url):
        absolute = urljoin(section_url or self.entry_url, href)
        url = self._normalize_url(absolute)
        if not url or not self._is_same_site(url):
            return None
        if not self._is_article(url):
            return None
        if url in self._seen_articles:
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            headers={"Referer": section_url or self.entry_url},
            meta={
                "list_title": title,
                "list_date": list_date,
                "section_url": section_url,
            },
        )

    def parse_detail(self, response):
        try:
            item = self._parse_detail_item(response)
            if item is not None:
                yield item
        except Exception:
            self._stat_inc("hlj_gzw_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _parse_detail_item(self, response):
        title = self._extract_title(response)
        content_node = self._extract_content_node(response)
        if content_node is None:
            self._stat_inc("hlj_gzw_dropped_no_content")
            self.logger.warning("no content container: %s", response.url)
            return None

        content = _block_text(content_node)
        if len(content) < self.min_content_length:
            self._stat_inc("hlj_gzw_dropped_short_content")
            self.logger.warning("short content (%s chars): %s", len(content), response.url)
            return None

        content_html = content_node.get() or ""
        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)
        publish_time = self._extract_date(response) or _normalize_date(
            response.meta.get("list_date")
        )
        author = _clean_meta(
            _strip_label(_first_text(response, DETAIL_AUTHOR_XPATH), ("作者",))
        )
        source = (
            _clean_meta(
                _strip_label(
                    _first_text(response, DETAIL_SOURCE_XPATH), ("来源", "信息来源")
                )
            )
            or self.source_name
        )
        category = (
            _clean_meta(_first_text(response, DETAIL_CATEGORY_XPATH))
            or self.source_category
        )
        host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
        self._stat_inc("hlj_gzw_articles")

        return {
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
            "source_category": category,
            "domain": host,
        }

    def _extract_title(self, response):
        title = _first_text(response, DETAIL_TITLE_XPATH)
        if not title:
            title = _clean(response.meta.get("list_title"))
        if title.endswith(_SITE_SUFFIX):
            title = _clean(title[: -len(_SITE_SUFFIX)])
            title = _clean(re.sub(r"_[^_]+$", "", title))
        return title

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“最长文本节点”猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                if len(_block_text(node)) >= self.min_content_length:
                    return node
        return None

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

    def _build_search_url(self, section_url, channel_id, is_agg, page):
        path = _SEARCH_API.format(
            channel_id=channel_id,
            agg="true" if is_agg else "false",
            page_size=self.page_size,
            page=page,
        )
        return urljoin(section_url, path)

    def _stat_inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url, is_section=False):
        parsed = urlparse((url or "").strip())
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if not is_section and len(path) > 1:
            path = path.rstrip("/")
        return urlunparse((parsed.scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        return any(
            host == domain.lower().removeprefix("www.")
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
