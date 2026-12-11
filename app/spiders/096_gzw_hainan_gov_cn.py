"""'海南省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'https://gzw.hainan.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实页面结构校准（2026-12 抓取 run_state/probe/096_gzw_hainan_gov_cn/）：

* 要闻动态栏目：``/zxdt_27423/`` 及其子栏目 ``zwdt/``（海南国资动态）、``tpxw/``
  （图片新闻）、``gwygzyw/``（国务院国资委要闻）、``gsgg/``（省属企业公告）、
  ``rczp/``（省属企业招聘）。
* 信息公开栏目：``/zwgk_23509/gkbz/zfxxgkml/newxxgk_index.html``（政府信息公开
  目录）、``/zwgk_23509/zfwj/xzgfxwj/``（行政规范性文件）、
  ``/zwgk_23509/zwgkgzyd/gqgg/index.html``（国企改革/公告）。
* 列表模板一（``list_div``）：``div.list_div > div.list-right_title > a``，日期在
  ``td.time``（“发布时间：YYYY-MM-DD”）。
* 列表模板二（``tab-li``）：``div.tab-li-t-m > a``，日期在 ``div.tab-li-x``
  （“公布日期：YYYY年MM月DD日”）。
* 列表模板三（``lby-lm2``）：``div.lby-lm2 li > a``，日期在 ``em``。
* 分页由列表页内联脚本 ``createPageHTML(总数, 页数, 当前页, "index", "html")``
  驱动，实际地址为同目录 ``index_N.html``（N 从 1 开始），不是“下一页”链接。
* 详情模板一（新闻）：标题 ``div.title_cen``，正文 ``div#zoom``，时间
  ``meta[name=PubDate]``，来源 ``meta[name=ContentSource]``。
* 详情模板二（信息公开）：标题 ``h1``，正文 ``div.TRS_UEDITOR``，时间
  ``meta[name=PubDate]``，可见日期“发布日期：YYYY年MM月DD日”。
* 站点绝大多数“海南国资动态/图片新闻”条目的 href 指向 mp.weixin.qq.com，本站
  只抓 gzw.hainan.gov.cn 内的详情页，站外链接计入跳过统计。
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
# 站点详情页统一为 /YYYYMM/tYYYYMMDD_数字.html（实测）。
_ARTICLE_PATH_RE = re.compile(r"/t20\d{6}_\d+\.s?html?$", re.I)
_URL_DATE_RE = re.compile(r"/t(20\d{6})_\d+\.s?html?$", re.I)
# 列表页内联分页脚本：createPageHTML(总数, 页数, 当前页, "index", "html")。
_PAGER_RE = re.compile(
    r"createPageHTML\(\s*\d+\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*['\"]index['\"]\s*,\s*['\"]html['\"]\s*\)"
)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|成文日期|公布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_LABEL_AUTHOR_RE = re.compile(r"(?:作者|撰稿)\s*[:：]\s*([^\s，。；【<]{1,20})")
_LABEL_SOURCE_RE = re.compile(r"来源\s*[:：]\s*([^\s【<]{1,30})")
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share", "gclid", "fbclid")
# 正文尾部模板文案，命中后截断。
_CONTENT_TAIL_MARKERS = (
    "扫一扫在手机打开当前页",
    "【字体：",
    "打印本页",
    "关闭窗口",
    "分享到：",
    "责任编辑：",
)
_TITLE_SUFFIX_RE = re.compile(r"\s*(?:---|--|—)\s*海南省国有资产监督管理委员会.*$")

_BASE_URL = "https://gzw.hainan.gov.cn"

# 实测自首页导航 / 要闻动态 / 信息公开栏目枚举出的新闻、公告、动态、政策类栏目。
# 领导信息、机构职能、办事服务、互动交流、专题广告、站外链接不计入。
_SECTION_URLS = (
    f"{_BASE_URL}/",
    f"{_BASE_URL}/zxdt_27423/",
    f"{_BASE_URL}/zxdt_27423/zwdt/",
    f"{_BASE_URL}/zxdt_27423/tpxw/",
    f"{_BASE_URL}/zxdt_27423/gwygzyw/",
    f"{_BASE_URL}/zxdt_27423/gsgg/",
    f"{_BASE_URL}/zxdt_27423/rczp/",
    f"{_BASE_URL}/zwgk_23509/gkbz/zfxxgkml/newxxgk_index.html",
    f"{_BASE_URL}/zwgk_23509/gkbz/zfxxgkml/newxxgkzl.html",
    f"{_BASE_URL}/zwgk_23509/zfwj/xzgfxwj/index.html",
    f"{_BASE_URL}/zwgk_23509/zwgkgzyd/gqgg/index.html",
)

# 列表条目容器：(容器 XPath, 链接 XPath, 日期 XPath)。
_LIST_CONTAINERS = (
    (
        "//div[contains(@class,'list_div')]",
        ".//div[contains(@class,'list-right_title')]//a[@href and not(@href='#')]",
        ".//td[contains(@class,'time')]",
    ),
    (
        "//div[contains(@class,'tab-li')][.//div[contains(@class,'tab-li-t-m')]//a[@href]]",
        ".//div[contains(@class,'tab-li-t-m')]//a[@href]",
        ".//div[contains(@class,'tab-li-x')]",
    ),
    (
        "//div[contains(@class,'lby-lm2')]//li",
        ".//a[@href]",
        ".//em",
    ),
)

# ---- 详情页站点真实模板（实测）----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//meta[@name='article:title']/@content",
    "//div[contains(@class,'title_cen')]",
    "//h1",
    "//h2[not(contains(.,'首页'))]",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='zoom']",
    "//div[contains(@class,'TRS_UEDITOR')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='PubTime']/@content",
    "//meta[@name='pubtime']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
    "//*[contains(@class,'author')]//text()",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//meta[@name='contentSource']/@content",
)

# 正文容器内需要剔除的模板/分享/推荐/侧栏/评论节点。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//meta",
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
    ".//*[contains(@class,'print')]",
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


def _first_node_text(response, xpaths):
    """按优先级返回第一个命中元素的完整文本（兼容 meta/@content 属性结果）。"""
    for xpath in xpaths:
        for node in response.xpath(xpath):
            text = (
                _clean(node.get())
                if isinstance(getattr(node, "root", None), str)
                else _text_of(node)
            )
            if text:
                return text
    return ""


def _first_value(response, xpaths):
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


def _date_from_url(url):
    match = _URL_DATE_RE.search(urlparse(url).path)
    if not match:
        return ""
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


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


def _response_meta(response):
    request = getattr(response, "request", None)
    return request.meta if request is not None else {}


def _is_generic_title(value):
    text = _clean(value)
    if not text:
        return True
    if text in ("海南省国有资产监督管理委员会", "首页", "信息公开"):
        return True
    return any(
        marker in text
        for marker in ("政府信息公开目录", "信息公开专栏", "当前位置", "首页 >")
    )


def _truncate_tail(text):
    cut = len(text)
    for marker in _CONTENT_TAIL_MARKERS:
        pos = text.find(marker)
        if pos >= 0:
            cut = min(cut, pos)
    return text[:cut].rstrip()


def _strip_leading_title(content, title):
    """去掉正文容器开头重复的标题，容忍标题与正文之间的空白/换行差异。

    站点不少详情模板会把标题再输出一次到正文容器首行，且标题里的换行、空格
    与正文排版不完全一致（如 ``div#zoom``），精确 startswith 匹配不到，会
    把标题残留进 content/content_md。
    """
    compact_title = _SPACE_RE.sub("", _clean(title))
    if not compact_title:
        return content
    pattern = re.compile(r"\s*".join(re.escape(char) for char in compact_title))
    match = pattern.match(content)
    if match is None:
        return content
    return content[match.end():].lstrip("：:，,。.-— \t\r\n")


_SYNCED_SECTION_URLS = [
    'https://gzw.hainan.gov.cn/jbxxgk/',
    'https://gzw.hainan.gov.cn/tttj/',
    'https://gzw.hainan.gov.cn/zwgk_23509/newxxgk_index.html',
    'https://gzw.hainan.gov.cn/zwgk_23509/zfwj/',
    'https://gzw.hainan.gov.cn/zwgk_23509/zwgkgzyd/',
    'https://gzw.hainan.gov.cn/jdhy/',
    'https://gzw.hainan.gov.cn/jdhy/zcjd/zxjd/',
    'https://gzw.hainan.gov.cn/jdhy/zcjd/sptj/',
    'https://gzw.hainan.gov.cn/jdhy/hygq/',
    'https://gzw.hainan.gov.cn/jdhy/xwfbh/',
    'https://gzw.hainan.gov.cn/zxfw_27525/qymd/',
    'https://gzw.hainan.gov.cn/gzhd_27503/',
    'https://gzw.hainan.gov.cn/gzhd_27503/zxdc/',
    'https://gzw.hainan.gov.cn/gzhd_27503/zjjgfk/',
    'https://gzw.hainan.gov.cn/gzhd_27503/ywzsk/',
    'https://gzw.hainan.gov.cn/gzgz/',
    'https://gzw.hainan.gov.cn/zwgk_23509/gkbz/zfxxgkml/?ClassInfoId=2523',
    'https://gzw.hainan.gov.cn/jbxxgk/ldxx/',
    'https://gzw.hainan.gov.cn/zxfw_27525/qymd/zdjgqyml/',
    'https://gzw.hainan.gov.cn/zxfw_27525/qymd/ssqywxjz/',
    'http://gzw.hainan.gov.cn/rdzt_27541/gzgqcjd/index.html',
    'http://gzw.hainan.gov.cn/rdzt_27541/yqft/',
    'http://gzw.hainan.gov.cn/rdzt_27541/kgzxchr/',
    'http://gzw.hainan.gov.cn/rdzt_27541/gzxf/',
    'https://gzw.hainan.gov.cn/gzgz/qydj/',
    'https://gzw.hainan.gov.cn/gzgz/gqggzc/',
    'https://gzw.hainan.gov.cn/gzgz/zhgl/',
    'https://gzw.hainan.gov.cn/gzgz/gszl/',
    'https://gzw.hainan.gov.cn/gzgz/hggl/',
    'https://gzw.hainan.gov.cn/gzgz/rcgz/',
    'https://gzw.hainan.gov.cn/gzgz/dshjs/',
    'https://gzw.hainan.gov.cn/gzgz/zshz/',
    'https://gzw.hainan.gov.cn/rdzt_27541/fpgj/',
    'https://gzw.hainan.gov.cn/zwgk_23509/zfwj/bmwj/',
    'https://gzw.hainan.gov.cn/zwgk_23509/gzsj/',
    'https://gzw.hainan.gov.cn/zwgk_23509/gkbz/zfxxgkml/1893/1998/list.html',
    'https://gzw.hainan.gov.cn/zwgk_23509/gkbz/zfxxgkml/1893/1901/list.html',
    'https://gzw.hainan.gov.cn/zwgk_23509/gkbz/zfxxgkml/1893/2529/list.html',
    'https://gzw.hainan.gov.cn/zwgk_23509/gkbz/zfxxgkml/1893/2530/list.html',
    'https://gzw.hainan.gov.cn/zwgk_23509/gkbz/zfxxgkml/1893/2531/list.html',
    'https://gzw.hainan.gov.cn/zwgk_23509/gkbz/zfxxgkml/1893/1898/list.html',
    'https://gzw.hainan.gov.cn/zwgk_23509/sjkf/',
    'https://gzw.hainan.gov.cn/zwgk_23509/gkbz/zfxxgkxgzd/newxxgk_index.html',
]

class XPathGzwHainanGovCnSpider(scrapy.Spider):
    name = '096_gzw_hainan_gov_cn'
    site_id = 'gzw.hainan.gov.cn'
    site_name = '海南省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '海南省国有资产监督管理委员会'
    source_name = '海南省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'https://gzw.hainan.gov.cn/'
    allowed_domains = ['gzw.hainan.gov.cn']
    entry_url = 'https://gzw.hainan.gov.cn/'
    section_urls = list(_SECTION_URLS)
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        # 站点只从 gzw 子域取数；站外（微信/国务院国资委）链接跳过。
        "SSRF_ALLOWED_HOSTS": ['gzw.hainan.gov.cn'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 30,
        "RETRY_TIMES": 3,
        "RETRY_HTTP_CODES": [408, 429, 403, 412, 500, 502, 503, 504, 522, 524],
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
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            normalized = self._normalize_url(url)
            if not normalized or normalized in self._seen_lists:
                continue
            self._seen_lists.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,  # 固定 JOBDIR + resume 时种子页仍需重新解析。
                meta={"page": 0},
            )

    def errback(self, failure):
        self._stat_inc("gzw_hainan_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("gzw_hainan_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        rows = list(self._iter_list_rows(response))
        for href, title, list_date in rows:
            request = self._article_request(response, href, title, list_date)
            if request is not None:
                yield request

        # 部分栏目把条目放在树形导航或非标准容器里，按详情 URL 形态补充全页链接；
        # _seen_articles 保证与上面的容器解析结果去重。
        for href, title, list_date in self._iter_anchor_rows(response):
            request = self._article_request(response, href, title, list_date)
            if request is not None:
                yield request

        if not rows:
            self._stat_inc("gzw_hainan_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        next_request = self._next_page_request(response)
        if next_request is not None:
            yield next_request

    def _iter_list_rows(self, response):
        seen = set()
        for container_xpath, link_xpath, date_xpath in _LIST_CONTAINERS:
            for container in response.xpath(container_xpath):
                anchors = container.xpath(link_xpath)
                if not anchors:
                    continue
                href = (anchors[0].attrib.get("href") or "").strip()
                if not href or href.startswith("#"):
                    continue
                title = _clean(anchors[0].attrib.get("title")) or _clean(
                    " ".join(anchors[0].xpath(".//text()").getall())
                )
                list_date = ""
                if date_xpath:
                    date_nodes = container.xpath(date_xpath)
                    if date_nodes:
                        list_date = _clean(" ".join(date_nodes[0].xpath(".//text()").getall()))
                key = (href, title)
                if key in seen:
                    continue
                seen.add(key)
                yield href, title, list_date

    def _iter_anchor_rows(self, response):
        for anchor in response.xpath("//a[@href]"):
            href = (anchor.attrib.get("href") or "").strip()
            title = _clean(anchor.attrib.get("title")) or _clean(
                " ".join(anchor.xpath(".//text()").getall())
            )
            if href and title and not href.startswith("#"):
                yield href, title, ""

    def _article_request(self, response, href, title, list_date):
        url = self._normalize_url(urljoin(response.url, href))
        if not url:
            return None
        if not self._is_same_site(url):
            self._stat_inc("gzw_hainan_offsite_links")
            return None
        if not self._is_article(url):
            self._stat_inc("gzw_hainan_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("gzw_hainan_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            meta={"list_title": title, "list_date": list_date},
        )

    def _next_page_request(self, response):
        """按 createPageHTML 的 index_N.html 机制链式翻页。

        即使当前页没有解析到条目也继续翻页，避免把“首页全是站外微信链接、
        内页才有站内文章”的栏目截断；单栏目最多 ``max_pages_per_column`` 页。
        """
        if not self._is_paginated_url(response.url):
            return None
        matches = list(_PAGER_RE.finditer(response.text or ""))
        if not matches:
            return None
        total_pages = int(matches[-1].group(1))
        current_page = int(matches[-1].group(2))
        next_page = current_page + 1
        if next_page >= total_pages:
            return None
        current_index = int(response.meta.get("page", 0))
        if current_index + 1 >= self.max_pages_per_column:
            self._stat_inc("gzw_hainan_column_pages_truncated")
            self.logger.warning(
                "column page cap reached at %s pages: %s",
                self.max_pages_per_column,
                response.url,
            )
            return None
        next_url = self._normalize_url(urljoin(response.url, f"index_{next_page}.html"))
        if not next_url or next_url in self._seen_lists:
            return None
        self._seen_lists.add(next_url)
        return scrapy.Request(
            next_url,
            callback=self.parse,
            errback=self.errback,
            meta={"page": current_index + 1},
        )

    def _is_paginated_url(self, url):
        path = urlparse(url).path.lower()
        if path.endswith("/") or path.endswith("/index.html") or path.endswith("/index.shtml"):
            return True
        return bool(re.search(r"/index_\d+\.s?html?$", path))

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode(
                "latin1"
            ).lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                self._stat_inc("gzw_hainan_non_html_detail")
                self.logger.warning(
                    "skip non-HTML detail (%s): %s", content_type, response.url
                )
                return

            title = self._extract_title(response)
            if not title:
                self._stat_inc("gzw_hainan_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("gzw_hainan_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return

            content = self._extract_content_text(content_node, title)
            if not title and content:
                title = content.split("\n", 1)[0][:120]
            if len(content) < self.min_content_length:
                self._stat_inc("gzw_hainan_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response)
            author = self._extract_author(response)
            source = self._extract_source(response)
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
            self._stat_inc("gzw_hainan_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_title(self, response):
        list_title = _clean(_response_meta(response).get("list_title"))
        title = _first_node_text(response, DETAIL_TITLE_XPATH)
        if _is_generic_title(title):
            page_title = _TITLE_SUFFIX_RE.sub(
                "", _clean(" ".join(response.xpath("//title//text()").getall()))
            )
            if not _is_generic_title(page_title):
                title = page_title
            elif list_title:
                title = list_title
        if not title:
            title = list_title
        return title

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“最长文本节点”猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                if len(_block_text(node)) >= self.min_content_length:
                    return node
        return None

    def _extract_content_text(self, node, title):
        content = _truncate_tail(_block_text(node)).strip()
        if title:
            content = _strip_leading_title(content, title)
        return _truncate_tail(content).strip()

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in _LABEL_DATE_RE.finditer(response.text[:80000]):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return _date_from_url(response.url) or _normalize_date(
            _response_meta(response).get("list_date")
        )

    def _extract_author(self, response):
        value = _first_value(response, DETAIL_AUTHOR_XPATH)
        if value:
            return _strip_label(value, ("作者", "撰稿"))
        match = _LABEL_AUTHOR_RE.search(response.text[:80000])
        return _clean(match.group(1)) if match else ""

    def _extract_source(self, response):
        value = _first_value(response, DETAIL_SOURCE_XPATH)
        if value:
            return _strip_label(value, ("信息来源", "来源"))
        match = _LABEL_SOURCE_RE.search(response.text[:80000])
        return _clean(match.group(1)) if match else self.source_name

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if not host:
            return ""
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        # 目录型栏目保留末尾斜杠，保证 index_N.html 相对地址拼接正确。
        path = parsed.path or "/"
        return urlunparse(
            ("https", host, path, "", urlencode(query), "")
        )

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        return host == "gzw.hainan.gov.cn"

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.search(path))
