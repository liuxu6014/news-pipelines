"""'西藏自治区人民政府'（'政府门户'）独立 XPath 爬虫。

站点：'https://www.xizang.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

已按站点真实结构校准（2026-12 实测）：

* 新闻栏目页列表容器为 ``ul.news > li > a.text``，日期在 ``span.data``；
  政务公开栏目页列表容器为 ``ul.zwyw_list > li > a[title]``，日期在 ``span``；
* 分页由页面脚本 ``createPageHTML(N,0,"index","html")`` 给出，真实翻页地址为
  ``index_1.html`` … ``index_{N-1}.html``（第 0 页即栏目 URL）；
* 详情页正文容器为 ``div.view.TRS_UEDITOR``；新闻模板标题在 ``div.xl-title-box``，
  政策/文件模板标题在 ``meta[name=ArticleTitle]``；
* 发布时间取 ``meta[name=PubDate]``（新闻模板另有 ``div.detail > span`` 中文日期），
  作者取 ``meta[name=Author]`` 或详情 ``作者：`` 标签，站点没有作者时输出空串；
* 文章 URL 统一为 ``/…/YYYYMM/tYYYYMMDD_ID.html``。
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
_ARTICLE_RE = re.compile(r"/t20\d{6}_\d+\.html?$", re.I)
_PAGE_COUNT_RE = re.compile(r"createPageHTML\(\s*(\d+)\s*,")
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share")

# ---- 列表页（实测：ul.news / ul.zwyw_list > li > a + span 日期）----
LIST_ITEM_XPATH = (
    '//ul[contains(@class,"news") or contains(@class,"zwyw_list")]/li'
)
LIST_FALLBACK_ITEM_XPATH = '//li[.//a[@href]]'
LIST_LINK_XPATH = ".//a[@href]/@href"
LIST_TITLE_XPATH = ".//a/@title"
LIST_DATE_XPATH = ".//span/text()"

# ---- 详情页（实测：div.view.TRS_UEDITOR / meta ArticleTitle、PubDate、Author）----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//div[contains(@class,'xl-title-box')]//div[contains(@class,'title')]/text()",
    "//h1//text()",
    "//title/text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'TRS_UEDITOR')]",
    "//div[contains(@class,'xl-content')]//div[contains(@class,'view')]",
    "//div[contains(@class,'vw-art-list')]//div[contains(@class,'view')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//div[contains(@class,'xl-title-box')]//div[contains(@class,'detail')]/span[1]/text()",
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
    "//div[contains(@class,'xl-title-box')]//div[contains(@class,'detail')]/span[contains(.,'作者')]/text()",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
)
DETAIL_CATEGORY_XPATH = (
    "//meta[@name='ColumnName']/@content",
)

# 正文内需要剔除的模板节点（脚本、分享、相关阅读、推荐、评论、编辑署名）。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'comment')]",
    ".//div[contains(@class,'fjxz')]",
    ".//p[contains(.,'责任编辑')]",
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
    'https://www.xizang.gov.cn/xwzx_406/',
    'https://www.xizang.gov.cn/zwgk/',
    'https://www.xizang.gov.cn/zmhd/',
    'https://www.xizang.gov.cn/rsxz/',
    'https://www.xizang.gov.cn/zwgk/xxgk_424/zxxxgk/',
    'https://www.xizang.gov.cn/zwgk/xxfb/',
    'https://www.xizang.gov.cn/zwgk/zdxxlygk/',
    'https://www.xizang.gov.cn/zwgk/ldzc/',
    'https://www.xizang.gov.cn/zwgk/zfsj/',
    'https://www.xizang.gov.cn/zwgk/zfxxgk/',
    'https://www.xizang.gov.cn/zwgk/xxgk_424/ysqgk/',
    'https://www.xizang.gov.cn/zmhd/hygq/',
    'https://www.xizang.gov.cn/zmhd/zxft_483/',
    'https://www.xizang.gov.cn/zwgk/zfxxgk/fdzdgknr/zc/gz/',
    'https://www.xizang.gov.cn/zwgk/zdxxlygk/czyjsgk/',
    'https://www.xizang.gov.cn/zwgk/zfsj/tjfx/',
    'https://www.xizang.gov.cn/zmhd/yjzj/',
    'https://www.xizang.gov.cn/rsxz/gmjjhshfztjgb/',
]

class XPathXizangGovCnSpider(scrapy.Spider):
    name = '104_xizang_gov_cn'
    site_id = 'xizang.gov.cn'
    site_name = '西藏自治区人民政府'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '西藏自治区人民政府'
    source_name = '西藏自治区人民政府'
    source_category = '政府门户'
    source_site = 'https://www.xizang.gov.cn/'
    allowed_domains = ['xizang.gov.cn']
    entry_url = 'https://www.xizang.gov.cn/'

    # 实测自 /xwzx_406/ 与 /zwgk/ 导航：新闻、要闻、公告、政策、文件、会议等栏目。
    # 专题专栏（ztzl_416）、导航、办事服务、页脚不作为采集栏目。
    section_urls = [
        'https://www.xizang.gov.cn/xwzx_406/syttxw/',      # 头条新闻
        'https://www.xizang.gov.cn/xwzx_406/dzygwy/',      # 党中央国务院
        'https://www.xizang.gov.cn/xwzx_406/zwyw/',        # 自治区党委政府（政务要闻）
        'https://www.xizang.gov.cn/xwzx_406/bmkx/',        # 部门快讯
        'https://www.xizang.gov.cn/xwzx_406/dsdt/',        # 地市动态
        'https://www.xizang.gov.cn/xwzx_406/qxxw/',        # 区县新闻
        'https://www.xizang.gov.cn/xwzx_406/tpxw/',        # 图片头条
        'https://www.xizang.gov.cn/xwzx_406/tpxw_412/',    # 图片新闻
        'https://www.xizang.gov.cn/xwzx_406/spxw/',        # 视频新闻
        'https://www.xizang.gov.cn/xwzx_406/xwrp/',        # 新闻热评
        'https://www.xizang.gov.cn/xwzx_406/dwjl/',        # 对外交流
        'https://www.xizang.gov.cn/zwgk/xxfb/gsgg_428/',   # 公示公告
        'https://www.xizang.gov.cn/zwgk/xxfb/zcjd_435/',   # 政策解读
        'https://www.xizang.gov.cn/zwgk/xxfb/zfwj/',       # 政府文件
        'https://www.xizang.gov.cn/zwgk/xxfb/zbwj/',       # 政办文件
        'https://www.xizang.gov.cn/zwgk/xxfb/gwywj/',      # 国务院文件
        'https://www.xizang.gov.cn/zwgk/xxfb/ghjh_431/',   # 规划计划
        'https://www.xizang.gov.cn/zwgk/xxfb/rsxx_434/',   # 人事信息
        'https://www.xizang.gov.cn/zwgk/xxfb/xwfbh/',      # 新闻发布会
        'https://www.xizang.gov.cn/zwgk/xxfb/zfhy/',       # 政府会议
        'https://www.xizang.gov.cn/zwgk/xxfb/zfgzbg/',     # 政府工作报告
        'https://www.xizang.gov.cn/zwgk/zfxxgk/fdzdgknr/zc/xzgfxwj/',  # 行政规范性文件
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['xizang.gov.cn', '*.xizang.gov.cn'],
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

    # 单栏目分页安全上限；超出部分计入 stats，不使用全局 URL 预算截断分页。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()
        self._reported_truncation = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            section = self._normalize_url(url, is_section=True)
            if not section or section in self._seen_lists:
                continue
            self._seen_lists.add(section)
            yield scrapy.Request(section, callback=self.parse, errback=self.errback)

    def errback(self, failure):
        self._stat_inc("xizang_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("xizang_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        section = self._section_of(response)
        found = 0
        for node in self._list_nodes(response):
            href = (node.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            url = self._normalize_url(urljoin(response.url, href))
            if not url or not self._is_same_site(url):
                continue
            if not self._is_article(url):
                continue
            if url in self._seen_articles:
                continue
            self._seen_articles.add(url)

            title = _clean(node.xpath(LIST_TITLE_XPATH).get())
            if not title:
                title = _text_of(node.xpath(".//a")[0] if node.xpath(".//a") else None)
            list_date = _clean(node.xpath(LIST_DATE_XPATH).get())

            found += 1
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self.errback,
                meta={"list_title": title, "list_date": list_date, "section": section},
            )

        if found == 0:
            self._stat_inc("xizang_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        yield from self._queue_section_pages(response, section)

    def _list_nodes(self, response):
        nodes = response.xpath(LIST_ITEM_XPATH)
        if nodes:
            return nodes
        self._stat_inc("xizang_list_fallback_xpath")
        return response.xpath(LIST_FALLBACK_ITEM_XPATH)

    def _queue_section_pages(self, response, section):
        """从 createPageHTML 脚本读取页数，显式生成 index_N.html 翻页地址。"""
        page_urls = []
        count_match = _PAGE_COUNT_RE.search(response.text or "")
        if count_match:
            page_count = int(count_match.group(1))
            max_index = min(page_count - 1, self.max_pages_per_section - 1)
            if page_count - 1 > max_index and section not in self._reported_truncation:
                self._reported_truncation.add(section)
                self._stat_inc(
                    "xizang_section_pages_truncated", page_count - 1 - max_index
                )
                self.logger.warning(
                    "section %s truncated: keep %s of %s pages",
                    section,
                    max_index + 1,
                    page_count,
                )
            base = section if section.endswith("/") else section + "/"
            for index in range(1, max_index + 1):
                page_urls.append(urljoin(base, f"index_{index}.html"))
        else:
            self._stat_inc("xizang_list_pages_without_pagination")
            for node in response.xpath("//a[@href]"):
                href = (node.xpath("@href").get() or "").strip()
                if not href:
                    continue
                text = _clean(_text_of(node))
                if (
                    "下一页" in text
                    or "下页" in text
                    or "next" in text.lower()
                    or re.search(r"index_\d+\.html", href)
                ):
                    page_urls.append(urljoin(response.url, href))

        for page_url in page_urls:
            normalized = self._normalize_url(page_url)
            if not normalized or not self._is_same_site(normalized):
                continue
            if normalized in self._seen_lists:
                continue
            self._seen_lists.add(normalized)
            yield scrapy.Request(normalized, callback=self.parse, errback=self.errback)

    def parse_detail(self, response):
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            if title and title.endswith("_西藏自治区人民政府"):
                title = _clean(title[: -len("_西藏自治区人民政府")])
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("xizang_dropped_no_content")
                self.logger.warning("no content container: %s", response.url)
                return

            content = _block_text(content_node)
            if len(content) < self.min_content_length:
                self._stat_inc("xizang_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = _strip_label(_first_text(response, DETAIL_AUTHOR_XPATH), ("作者",))
            source = (
                _strip_label(_first_text(response, DETAIL_SOURCE_XPATH), ("来源", "信息来源"))
                or self.source_name
            )
            category = _first_text(response, DETAIL_CATEGORY_XPATH) or self.source_category
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
            self._stat_inc("xizang_articles")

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
                "source_category": category,
                "domain": host,
            }
        except Exception:
            self._stat_inc("xizang_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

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

    def _section_of(self, response):
        section = response.meta.get("section")
        if section:
            return section
        path = response.url.split("?")[0]
        if path.endswith("/"):
            return path
        return path.rsplit("/", 1)[0] + "/"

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
        if is_section:
            if not path.endswith("/"):
                path += "/"
        elif len(path) > 1:
            path = path.rstrip("/")
        return urlunparse((parsed.scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
