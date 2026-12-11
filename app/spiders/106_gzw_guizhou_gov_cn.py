"""'贵州省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'http://gzw.guizhou.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测，抓取样本保存在
``run_state/probe/106_gzw_guizhou_gov_cn/``）：

* 新闻栏目 ``/xwzx/{sxll,szyw,gzdt,qyzc,tzgg}/`` 列表模板：
  ``div.lright > ul > li``；链接写在 ``<script>`` 的 ``var str_1 = "./YYYYMM/t...html"``
  中（``<a>`` 自身无 href，由 ``document.write`` 输出），标题是 ``<a>`` 的文本，
  日期在 ``<span class="fbsj">[2026-12-11]</span>``；
* 信息公开/政策栏目 ``/zwgk/xxgkml/{zcwj,zcjd,ghjh,rsxx,zjxx,gpxd,tjsj,qlqdhzrqd,``
  ``jyta,tpgj,sthb,zdlyxx}/`` 是 ``iframe ./alist.html``；列表模板为
  ``tbody#idData > tr``，链接在 ``td.tits > a``，日期在最后一个 ``td``；
* 两套模板的分页都由页面脚本 ``createPageHTML(总页数, 当前页, "index|alist", "html")``
  生成：新闻栏目为 ``index_N.html``，信息公开栏目为 ``alist_N.html``；
* 文章 URL 形态统一为 ``.../YYYYMM/tYYYYMMDD_NNNNNNN.html``；
* 详情页公共模板：
  ``meta[name=ArticleTitle]`` 为标题，``meta[name=PubDate]`` 为发布时间，
  ``meta[name=ContentSource]`` 为来源，``meta[name=Author]`` 为站点声明作者；
  正文容器为 ``div.body_content // font#Zoom``（内部 ``div.trs_editor_view``），
  与之并列的 ``div.information``（相关信息）、``div.page``（上一篇/下一篇）和
  ``div.KeysList``（返回顶部）都在 ``body_content`` 之外或已明确不取；
  作者/来源还写在 ``div.toolbar`` 的 ``var zz='...'`` / ``var wzly='...'`` 脚本里；
* 站点 ``robots.txt`` 实测返回 404（https 亦为 nginx 404），无抓取限制。

站点文章页大多没有真实个人作者（``var zz`` 为空），此时退回
``meta[name=Author]``（站点声明作者）；两者都没有时输出空字符串，不编造。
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
# 贵州国资站文章路径唯一形态：/YYYYMM/tYYYYMMDD_NNNNNNN.html
_ARTICLE_RE = re.compile(r"/t20\d{6}_\d+\.html?$", re.I)
# createPageHTML(25, 0, "index", "html")
_CREATE_PAGE_RE = re.compile(
    r"createPageHTML\(\s*(\d+)\s*,\s*(\d+)\s*,\s*[\"']([^\"']+)[\"']\s*,\s*[\"']([^\"']+)[\"']\s*\)"
)
# index.html / index_24.html / alist.html / alist_7.html
_PAGE_FILE_RE = re.compile(r"^(?P<prefix>[A-Za-z0-9_]+?)(?:_(?P<num>\d+))?\.(?P<ext>html?)$", re.I)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|发文日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_TRACKING_PREFIXES = ("utm_", "spss", "isappinstalled", "share", "click_id", "scene")

_BASE_URL = "http://gzw.guizhou.gov.cn"

# 从首页导航与信息公开目录实测枚举出的新闻/公告/动态/政策/要闻类栏目（均返回 200）。
# 导航落地页、办事服务、互动交流、专题广告、机构职能静态页不计入。
_SECTION_URLS = [
    # 新闻发布
    f"{_BASE_URL}/xwzx/sxll/",  # 思想理论
    f"{_BASE_URL}/xwzx/szyw/",  # 时政要闻
    f"{_BASE_URL}/xwzx/gzdt/",  # 国资动态
    f"{_BASE_URL}/xwzx/qyzc/",  # 企业之窗
    f"{_BASE_URL}/xwzx/tzgg/",  # 通知公告
    # 政策文件（父栏目聚合三类子栏目，同时抓子栏目防父栏目分页裁剪）
    f"{_BASE_URL}/zwgk/xxgkml/zcwj/alist.html",  # 政策文件（聚合）
    f"{_BASE_URL}/zwgk/xxgkml/zcwj/hyzcfg/alist.html",  # 国资监管类
    f"{_BASE_URL}/zwgk/xxgkml/zcwj/bmwj/alist.html",  # 党建工作类
    f"{_BASE_URL}/zwgk/xxgkml/zcwj/wjxgfzqk/alist.html",  # 文件修改废止情况
    f"{_BASE_URL}/zwgk/xxgkml/zcjd/alist.html",  # 政策解读
    # 信息公开 / 公告类
    f"{_BASE_URL}/zwgk/xxgkml/ghjh/alist.html",  # 规划计划
    f"{_BASE_URL}/zwgk/xxgkml/rsxx/alist.html",  # 人事信息
    f"{_BASE_URL}/zwgk/xxgkml/zjxx/alist.html",  # 资金信息
    f"{_BASE_URL}/zwgk/xxgkml/gpxd/alist.html",  # 国聘行动
    # 信息公开目录下其余内容型栏目（实测同为 iframe ./alist.html + tbody#idData 表格模板）
    f"{_BASE_URL}/zwgk/xxgkml/tjsj/alist.html",  # 统计数据
    f"{_BASE_URL}/zwgk/xxgkml/qlqdhzrqd/alist.html",  # 权力清单和责任清单
    f"{_BASE_URL}/zwgk/xxgkml/jyta/alist.html",  # 建议提案
    f"{_BASE_URL}/zwgk/xxgkml/tpgj/alist.html",  # 乡村振兴
    f"{_BASE_URL}/zwgk/xxgkml/sthb/alist.html",  # 生态环保
    f"{_BASE_URL}/zwgk/xxgkml/zdlyxx/alist.html",  # 重点领域信息（聚合子栏目）
]

# ---- 列表页：站点真实列表容器 ----
# 新闻栏目：li 内 <script> 写入 str_1 链接，标题为 <a> 文本，日期在 span.fbsj。
LRIGHT_ITEM_XPATH = "//div[contains(@class,'lright')]/ul/li[.//a or .//script]"
# 信息公开栏目：表格行，链接在 td.tits > a。
TABLE_ITEM_XPATH = "//tbody[@id='idData']/tr[.//a[@href]]"

# ---- 详情页：站点真实模板 ----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//div[contains(@class,'body_content')]//div[contains(@class,'title')]//h1//text()",
    "//div[contains(@class,'body_content')]//h1//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'body_content')]//font[@id='Zoom']",
    "//div[contains(@class,'body_content')]//div[contains(@class,'trs_editor_view')]",
    "//div[@id='Zoom']",
    "//div[contains(@class,'trs_editor_view')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='publishdate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
    "//time/@datetime",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//meta[@name='Source']/@content",
    "//meta[@name='source']/@content",
)

# 正文容器内需要剔除的模板/分享/推荐/评论节点。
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

# 按叶子块级节点分段，保留段落换行，避免正文被压平成一行。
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


def _sanitize_author(value):
    """只接受像姓名/机构的短文本；日期、栏目标签、超长文本按无作者处理为空。"""
    text = _clean(value)
    if not text:
        return ""
    if _DATE_RE.search(text):
        return ""
    if any(marker in text for marker in ("来源", "编辑", "责任编辑", "发布时间", "发布日期")):
        return ""
    if len(text) > 40:
        return ""
    if not re.search(r"[一-鿿A-Za-z]", text):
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
    'http://gzw.guizhou.gov.cn/xwzx/',
    'http://gzw.guizhou.gov.cn/zwgk/',
    'http://gzw.guizhou.gov.cn/gzcy/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkml/zcwj/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkml/zcjd/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkml/ghjh/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkml/rsxx/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkml/zjxx/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkml/gpxd/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkzn/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkml/',
    'http://gzw.guizhou.gov.cn/zwgk/ysqgk/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkxgzd/',
    'http://gzw.guizhou.gov.cn/zwgk/xxgkyjx/',
    'http://gzw.guizhou.gov.cn/zfxxgk/',
    'http://gzw.guizhou.gov.cn/gzcy/zwxx/xxxz/',
    'http://gzw.guizhou.gov.cn/gzcy/zwxx/wyxx/',
    'http://gzw.guizhou.gov.cn/gzcy/zwxx/xjcx/',
    'http://gzw.guizhou.gov.cn/gzcy/zxft/',
    'http://gzw.guizhou.gov.cn/gzcy/zjdc/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/zcwj/bmwj/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/zcwj/hyzcfg/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/zcwj/wjxgfzqk/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/tjsj/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/tpgj/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/sthb/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/jyta/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/zdlyxx/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/zdlyxx/gyqyxx/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/zdlyxx/gzyy/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/zdlyxx/gyccgll/index.html',
    'https://gzw.guizhou.gov.cn/zwgk/xxgkml/qlqdhzrqd/',
    'https://gzw.guizhou.gov.cn/zwgk/xxgknb/',
    'https://gzw.guizhou.gov.cn/gzcy/rdhy/',
    'https://gzw.guizhou.gov.cn/ztzl/dqzt/tzzx/',
    'https://gzw.guizhou.gov.cn/ztzl/dqzt/fxzl/index.html',
    'https://gzw.guizhou.gov.cn/ztzl/dqzt/gzsgyzcjdglyjhfwzx/zxfb/index.html',
    'https://gzw.guizhou.gov.cn/ztzl/dqzt/gzsgyzcjdglyjhfwzx/gzcg/yjgz/',
    'https://gzw.guizhou.gov.cn/ztzl/dqzt/gzsgyzcjdglyjhfwzx/gzcg/jjyxck/',
    'https://gzw.guizhou.gov.cn/ztzl/dqzt/gzsgyzcjdglyjhfwzx/gzcg/wbds/',
    'https://gzw.guizhou.gov.cn/syqt/wznb/',
    'https://gzw.guizhou.gov.cn/ztzl/wqzt/gqdj/',
]

class XPathGzwGuizhouGovCnSpider(scrapy.Spider):
    name = '106_gzw_guizhou_gov_cn'
    site_id = 'gzw.guizhou.gov.cn'
    site_name = '贵州省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '贵州省国有资产监督管理委员会'
    source_name = '贵州省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'http://gzw.guizhou.gov.cn/'
    allowed_domains = ['gzw.guizhou.gov.cn']
    entry_url = 'http://gzw.guizhou.gov.cn/'
    section_urls = _SECTION_URLS
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['guizhou.gov.cn', '*.guizhou.gov.cn'],
        "LOG_LEVEL": "INFO",
        # 实测 robots.txt 为 nginx 404（https 同），无抓取限制，保留合规开关。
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

    # 单栏目分页安全上限；超限时记 stats 并 log，不使用全局 URL 预算。
    max_pages_per_column = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        # 栏目入口固定：dont_filter 避免 resume 时被旧 JOBDIR 过滤，去重由本类负责。
        for url in self.section_urls:
            normalized = self._normalize_url(url)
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
        self._stat_inc("gzw_guizhou_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("gzw_guizhou_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        if not self._is_html_response(response):
            self._stat_inc("gzw_guizhou_non_html_list")
            self.logger.warning("skip non-HTML list: %s", response.url)
            return

        parsed = 0
        for href, title, list_date in self._iter_list_items(response):
            request = self._article_request(response, href, title, list_date)
            if request is None:
                continue
            parsed += 1
            yield request

        if parsed == 0:
            self._stat_inc("gzw_guizhou_list_pages_without_items")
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

    def _iter_list_items(self, response):
        """按站点真实的两套列表模板产出 (href, title, list_date)。"""
        # 新闻栏目：div.lright > ul > li，链接在 script 的 var str_1。
        for li in response.xpath(LRIGHT_ITEM_XPATH):
            href = self._lright_href(li)
            if not href:
                continue
            title = _clean("".join(li.xpath(".//a/text()").getall()))
            if not title:
                title = self._script_var(li, "str_5")
            if not title:
                title = _clean("".join(li.xpath(".//a/@title").getall()))
            list_date = _clean("".join(li.xpath(".//span[contains(@class,'fbsj')]/text()").getall()))
            if title:
                yield href, title, list_date

        # 信息公开栏目：tbody#idData > tr，链接在 td.tits > a。
        for tr in response.xpath(TABLE_ITEM_XPATH):
            anchors = tr.xpath("./td[contains(@class,'tits')]/a[@href]")
            if not anchors:
                anchors = tr.xpath("./td[1]/a[@href]")
            if not anchors:
                continue
            anchor = anchors[0]
            href = (anchor.xpath("@href").get() or "").strip()
            if not href:
                continue
            title = _clean("".join(anchor.xpath(".//text()").getall())) or _clean(
                anchor.xpath("@title").get()
            )
            if not title:
                continue
            list_date = _clean("".join(tr.xpath("./td[last()]/text()").getall()))
            if not list_date:
                list_date = _clean(
                    "".join(tr.xpath("./td[contains(@class,'tits')]//div[contains(@class,'tbc')]//td[1]/text()").getall())
                )
            yield href, title, list_date

    def _lright_href(self, li):
        script_text = " ".join(li.xpath(".//script/text()").getall())
        match = re.search(r"str_1\s*=\s*[\"']([^\"']+)[\"']", script_text)
        if match:
            return match.group(1).strip()
        return (li.xpath(".//a/@href").get() or "").strip()

    def _script_var(self, node, var_name):
        script_text = " ".join(node.xpath(".//script/text()").getall())
        match = re.search(rf"var\s+{re.escape(var_name)}\s*=\s*[\"']([^\"']*)[\"']", script_text)
        return _clean(match.group(1)) if match else ""

    def _article_request(self, response, href, title, list_date):
        url = self._normalize_url(urljoin(response.url, href))
        if not url or not self._is_same_site(url):
            self._stat_inc("gzw_guizhou_non_site_links")
            return None
        if not self._is_article(url):
            self._stat_inc("gzw_guizhou_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("gzw_guizhou_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            meta={"list_title": title, "list_date": list_date},
        )

    # ---- 分页：index_N.html / alist_N.html（由 createPageHTML 声明总页数）----
    def _next_page_url(self, response):
        match = _CREATE_PAGE_RE.search(response.text or "")
        if not match:
            self._stat_inc("gzw_guizhou_page_meta_missing")
            return ""
        try:
            total = int(match.group(1))
        except ValueError:
            return ""
        if total <= 1:
            return ""

        prefix, suffix = match.group(3), match.group(4)
        path = urlparse(response.url).path or "/"
        file_match = _PAGE_FILE_RE.search(path.rsplit("/", 1)[-1])
        try:
            current = int(file_match.group("num") or 0) if file_match else 0
        except ValueError:
            current = int(match.group(2) or 0)
        next_page = current + 1
        if next_page >= total:
            return ""
        if next_page >= self.max_pages_per_column:
            self._stat_inc("gzw_guizhou_column_pages_truncated")
            self.logger.warning(
                "column page cap reached (%s) at %s", self.max_pages_per_column, response.url
            )
            return ""

        dir_path = path.rsplit("/", 1)[0] + "/"
        return urljoin(_BASE_URL, f"{dir_path}{prefix}_{next_page}.{suffix}")

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            if not self._is_html_response(response):
                self._stat_inc("gzw_guizhou_non_html_detail")
                self.logger.warning("skip non-HTML detail: %s", response.url)
                return

            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            if not title:
                self._stat_inc("gzw_guizhou_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node, content = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("gzw_guizhou_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return
            if len(content) < self.min_content_length:
                self._stat_inc("gzw_guizhou_dropped_short_content")
                self.logger.warning("short content (%s chars): %s", len(content), response.url)
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = self._extract_author(response)
            source = (
                _strip_label(_first_text(response, DETAIL_SOURCE_XPATH), ("来源", "文章来源"))
                or _strip_label(self._script_var(response, "wzly"), ("来源", "文章来源"))
                or self.source_name
            )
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
            self._stat_inc("gzw_guizhou_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“候选容器取最长文本”的猜测。"""
        fallback = None
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                text = _block_text(node)
                if len(text) >= self.min_content_length:
                    return node, text
                if fallback is None and text:
                    fallback = (node, text)
        if fallback is not None:
            return fallback
        return None, ""

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized

        script_date = _normalize_date(self._script_var(response, "pubdata"))
        if script_date:
            return script_date

        for match in _LABEL_DATE_RE.finditer(response.text[:50000]):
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

    def _extract_author(self, response):
        # 站点作者字段：toolbar 的 var zz（多为空），其次 meta[name=Author]。
        author = _strip_label(self._script_var(response, "zz"), ("作者",))
        if author:
            return _sanitize_author(author)
        return _sanitize_author(_strip_label(_first_text(response, DETAIL_AUTHOR_XPATH), ("作者",)))

    # ---- 工具 ----
    @staticmethod
    def _is_html_response(response):
        content_type = (response.headers.get("Content-Type") or b"").decode("latin1").lower()
        return not content_type or "html" in content_type or "xml" in content_type

    def _stat_inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(urljoin(_BASE_URL, url))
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
        if path != "/":
            last = path.rsplit("/", 1)[-1]
            if "." not in last:
                path = path.rstrip("/") + "/"
        return urlunparse(
            (parsed.scheme, parsed.netloc.lower(), path, "", urlencode(query), "")
        )

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain or host.endswith("." + domain)
            for domain in self.allowed_domains
        )

    @staticmethod
    def _is_article(url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
