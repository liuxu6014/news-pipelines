"""'生态环境部'（'政策机构'）独立 XPath 爬虫。

站点：'https://www.mee.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测）：

* 栏目列表页有两套模板：
  - 要闻类：``ul.cjcx_danduimg_list > li > dl > dt > a.cjcx_biaobnan`` +
    ``span.cjcx_shijian``；
  - 政策/公告/党建类：``div.mobile_list``（或 ``ul#div``）下的 ``li``，日期在
    ``span.cjcx_shijian`` / ``span.date`` 中；
* 分页为 ``index_N.shtml``，页数写在页面脚本 ``var countPage = N;`` 中
  （第 0 页是 ``index.shtml``，末页为 ``index_{countPage-1}.shtml``）；
* 文章详情有两种模板：
  - 常规/政策：``meta[name=ArticleTitle]`` / ``meta[name=PubDate]``，标题
    ``h2.neiright_Title`` 或 ``h1.cjcs_phone_title``，正文 ``div.TRS_Editor``；
  - 信息公开（xxgk2018）：标题 ``h1.cjcs_phone_title``，正文
    ``div.content_body_box``（其外还有相关阅读 ``content_box_xg``，不取）；
* 文章 URL 形态统一为 ``.../YYYYMM/tYYYYMMDD_NNNNNNN.shtml|.html``；
* 站点文章页没有作者字段（``meta[name=Author]`` 为空，页面无“作者”标签），
  因此 author 输出空字符串，不编造；``meta[name=author]`` 是页面责任编辑，
  不是文章作者，不采用。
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
# MEE 文章路径唯一形态：/YYYYMM/tYYYYMMDD_NNNNNNN.shtml|.html
_ARTICLE_RE = re.compile(r"/t20\d{6}_\d+\.(?:shtml|html)$", re.I)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_COUNT_PAGE_RE = re.compile(r"countPage\s*=\s*(\d+)")
_INDEX_PAGE_RE = re.compile(r"index(?:_(\d+))?\.s?html?$", re.I)
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share")

_BASE_HOST = "www.mee.gov.cn"
_BASE_URL = "https://www.mee.gov.cn"

# 实测自首页/栏目聚合页枚举出的新闻、要闻、动态、公告、政策类栏目（均已返回 200）。
# 导航落地页、办事服务、互动交流、专题广告不计入。
_SECTION_URLS = [
    # 要闻动态
    f"{_BASE_URL}/ywdt/hjywnews/",       # 环境要闻
    f"{_BASE_URL}/ywdt/szyw/",           # 时政要闻
    f"{_BASE_URL}/ywdt/xwfb/",           # 新闻发布
    f"{_BASE_URL}/ywdt/dfnews/",         # 地方快讯
    f"{_BASE_URL}/ywdt/spxw/",           # 视频新闻
    f"{_BASE_URL}/ywdt/zbft/",           # 直播访谈
    f"{_BASE_URL}/ywdt/gsgg/",           # 公示公告（聚合页，无分页）
    f"{_BASE_URL}/ywdt/gsgg/tz/",        # 公告区（有分页）
    f"{_BASE_URL}/ywdt/gsgg/gongshi/gsq/",  # 公示区
    f"{_BASE_URL}/ywdt/gsgg/gongshi/wqgs_1/",  # 往期公示（有分页）
    f"{_BASE_URL}/ywdt/bgt/tb/",         # 通报
    f"{_BASE_URL}/ywdt/bgt/xzcf/",       # 行政处理
    f"{_BASE_URL}/ywdt/bgt/zfxx/",       # 执法信息
    # 政策文件
    f"{_BASE_URL}/zcwj/zyygwj/",         # 中央有关文件
    f"{_BASE_URL}/zcwj/gwywj/",          # 国务院有关文件
    f"{_BASE_URL}/zcwj/bwj/wj/",         # 部文件
    f"{_BASE_URL}/zcwj/bwj/gg/",         # 部公告
    f"{_BASE_URL}/zcwj/bwj/ling/",       # 部令
    f"{_BASE_URL}/zcwj/bwj/han/",        # 部函
    f"{_BASE_URL}/zcwj/bgtwj/wj/",       # 办公厅文件
    f"{_BASE_URL}/zcwj/bgtwj/han/",      # 办公厅函
    f"{_BASE_URL}/zcwj/xzspwj/",         # 行政审批文件
    f"{_BASE_URL}/zcwj/haqjwj/wj/",      # 核安全局文件
    f"{_BASE_URL}/zcwj/haqjwj/han/",     # 核安全局函
    f"{_BASE_URL}/zcwj/zcjd/",           # 政策解读
    f"{_BASE_URL}/zcwj/qt/",             # 其他政策文件（聚合页，无分页）
    f"{_BASE_URL}/zcwj/qt/sh/",          # 其他政策文件-司函
    f"{_BASE_URL}/zcwj/qt/qhjdwtdbh/",   # 其他政策文件-强化监督问题督办函
    f"{_BASE_URL}/zcwj/qt/jstafw/",      # 其他政策文件-建议提案复文
    f"{_BASE_URL}/zcwj/qt/lhfw/",        # 其他政策文件-联合发文
    f"{_BASE_URL}/zcwj/qt/qt/",          # 其他政策文件-其他
    # 业务公告/典型案例
    f"{_BASE_URL}/ywgz/hjyxpj/jsxmhjyxpj/xmslqk/",    # 环评项目受理情况
    f"{_BASE_URL}/ywgz/hjyxpj/jsxmhjyxpj/nscxmgs/",   # 环评拟审查项目公示
    f"{_BASE_URL}/ywgz/hjyxpj/jsxmhjyxpj/ypzxmgg/",  # 已批准项目公告
    f"{_BASE_URL}/ywgz/gtfwyhxpgl/hxphjgl/xhxwz/",   # 新化学物质
    f"{_BASE_URL}/ywgz/zrstbh/stwmsfcj/",             # 生态文明示范创建
    f"{_BASE_URL}/ywgz/sthjzf/zfzdyxzcf/",            # 执法制度与行政处罚
    f"{_BASE_URL}/ywgz/zysthjbhdc/dcjl/",             # 督察管理
    # 机关党建
    f"{_BASE_URL}/djgz/jgdj/",
]

# ---- 列表页：站点真实列表容器（两套模板 + 聚合页）----
LIST_ITEM_XPATHS = (
    "//ul[contains(@class,'cjcx_danduimg_list')]/li",
    "//div[contains(@class,'mobile_list')]//li[.//a]",
    "//ul[@id='div']/li[.//a]",
    "//div[contains(@class,'ll_xxgk_gsq_list')]//li[.//a]",
    "//div[contains(@class,'cjcs_nidyour')]//li[.//a]",
    "//div[contains(@class,'wzlb')]//li[.//a]",
)
LIST_DATE_XPATHS = (
    ".//span[contains(@class,'cjcx_shijian')]/text()",
    ".//span[contains(@class,'date')]/text()",
    ".//span[contains(@class,'time')]/text()",
)

# ---- 详情页：站点真实模板 ----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//h2[contains(@class,'neiright_Title')]//text()",
    "//h1[contains(@class,'cjcs_phone_title')]//text()",
    "//div[contains(@class,'content_body')]//h1//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@class='TRS_Editor']",
    "//div[contains(@class,'TRS_Editor')]",
    "//div[contains(@class,'content_body_box')]",
    "//div[contains(@class,'neiright_JPZ_GK_CP')]//div[contains(@class,'Custom_UnionStyle')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='publishdate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//span[contains(@class,'xqLyPc') and contains(@class,'time')]/text()",
    "//p[contains(@class,'ydLyZzBox')]/span[1]/text()",
    "//div[contains(@class,'wjkFontBox')]//em[contains(.,'发布时间')]/text()",
    "//time/@datetime",
)
# 站点文章页没有作者字段；保留该钩子，命中才写，未命中写空字符串。
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//*[contains(@class,'author')]//text()",
    "//*[contains(text(),'作者：')]/text()",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//meta[@name='source']/@content",
    "//span[contains(@class,'xqLyPc')][contains(.,'来源')]/text()",
    "//p[contains(@class,'ydLyZzBox')]//span[contains(.,'来源')]/text()",
    "//em[contains(.,'来源')]/text()",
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
    """MEE 的 meta[name=Author] 有时被 CMS 填入日期片段（实测 '6月8日'），

    只接受看起来像姓名/机构的短文本，其余按“站点无作者”处理为空字符串。
    """
    text = _clean(value)
    if not text:
        return ""
    if _DATE_RE.search(text) or re.search(r"\d{1,2}月\d{1,2}日", text):
        return ""
    if any(marker in text for marker in ("来源", "编辑", "责任编辑", "发布时间")):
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
    'https://www.mee.gov.cn/zjhb/ldzc/sjl/',
    'https://www.mee.gov.cn/zjhb/ldzc/hrq/',
    'https://www.mee.gov.cn/zjhb/ldzc/gf/',
    'https://www.mee.gov.cn/zjhb/ldzc/lxy/',
    'https://www.mee.gov.cn/zjhb/ldzc/dbt/',
    'https://www.mee.gov.cn/zjhb/ldzc/lg/',
    'https://www.mee.gov.cn/zjhb/ldzc/xbj/',
    'https://www.mee.gov.cn/zjhb/zyzz/',
    'https://www.mee.gov.cn/zjhb?name=0',
    'https://www.mee.gov.cn/zcwj/bwj/',
    'https://www.mee.gov.cn/zcwj/bgtwj/',
    'https://www.mee.gov.cn/zcwj/haqjwj/',
    'https://www.mee.gov.cn/wjk/',
    'https://www.mee.gov.cn/gzk/',
    'https://www.mee.gov.cn/hjzl/sthjzk/',
    'https://www.mee.gov.cn/hjzl/sthjzk/zghjzkgb/',
    'https://www.mee.gov.cn/hjzl/sthjzk/hjzywr/',
    'https://www.mee.gov.cn/hjzl/sthjzk/jagb/',
    'https://www.mee.gov.cn/hjzl/shj/',
    'https://www.mee.gov.cn/hjzl/shj/qgdbszlzk/',
    'https://www.mee.gov.cn/hjzl/shj/hsycszzb/',
    'https://www.mee.gov.cn/hjzl/shj/dbsszyb/',
    'https://www.mee.gov.cn/hjzl/dqhj/',
    'https://www.mee.gov.cn/hjzl/dqhj/qgkqzlzk/',
    'https://www.mee.gov.cn/',
    'https://www.mee.gov.cn/xxgk2018/xxgk/xzgfxwj/',
    'https://www.mee.gov.cn/xxgk/bmyjsgl/',
    'https://www.mee.gov.cn/xxgk2018/160/167/183/index_6700.html',
    'https://www.mee.gov.cn/ywgz/zysthjbhdc/',
    'https://www.mee.gov.cn/ywgz/fgbz/',
    'https://www.mee.gov.cn/ywgz/zcghtjdd/',
    'https://www.mee.gov.cn/ywgz/kjycw/',
    'https://www.mee.gov.cn/ywgz/zrstbh/',
    'https://www.mee.gov.cn/ywgz/ssthjbh/',
    'https://www.mee.gov.cn/ywgz/hysthjbh/',
    'https://www.mee.gov.cn/ywgz/dqhjbh/',
    'https://www.mee.gov.cn/ywgz/ydqhbh/',
    'https://www.mee.gov.cn/ywgz/trsthjbh/',
    'https://www.mee.gov.cn/ywgz/gtfwyhxpgl/',
    'https://www.mee.gov.cn/ywgz/pwxkgl/',
    'https://www.mee.gov.cn/ywgz/sthjjcgl/',
    'https://www.mee.gov.cn/ywgz/sthjzf/',
    'https://www.mee.gov.cn/ywgz/gjjlhz/',
    'https://www.mee.gov.cn/ywgz/xcjy/',
    'https://www.mee.gov.cn/ywgz/hjyj/',
    'https://www.mee.gov.cn/ywgz/hjyxpj/',
    'https://www.mee.gov.cn/ywgz/hjyxpj/jsxmhjyxpj/',
    'https://www.mee.gov.cn/ywgz/hjyxpj/qyyghhjyxpj/',
    'https://www.mee.gov.cn/ywgz/xztzyrs/',
    'https://www.mee.gov.cn/ywgz/xztzyrs/rcgl/',
    'https://www.mee.gov.cn/hdjl/yjzj/',
    'https://www.mee.gov.cn/hjzl/sthjzk/sthjtjnb/',
    'https://www.mee.gov.cn/hjzl/sthjzk/ydyhjgl/',
    'https://www.mee.gov.cn/hjzl/dqhj/cskqzlzkyb/',
    'https://www.mee.gov.cn/hjzl/dqhj/kqzlyb/',
]

class XPathMeeGovCnSpider(scrapy.Spider):
    name = '100_mee_gov_cn'
    site_id = 'mee.gov.cn'
    site_name = '生态环境部'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '生态环境部'
    source_name = '生态环境部'
    source_category = '政策机构'
    source_site = 'https://www.mee.gov.cn/'
    allowed_domains = ['mee.gov.cn']
    entry_url = 'https://www.mee.gov.cn/'
    section_urls = _SECTION_URLS
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['mee.gov.cn', '*.mee.gov.cn'],
        "LOG_LEVEL": "INFO",
        # 站点 robots.txt 返回首页 HTML（软 404），Scrapy 视为无规则，不影响抓取。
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

    # 单栏目分页安全上限；超限时记录截断，不使用全局 URL 预算。
    max_pages_per_column = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        # 栏目入口固定且数量有限：dont_filter 避免 resume 时被旧 JOBDIR 过滤掉。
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
        self._stat_inc("mee_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("mee_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        parsed = 0
        seen_hrefs = set()
        for item_xpath in LIST_ITEM_XPATHS:
            for li in response.xpath(item_xpath):
                item = self._item_from_li(li)
                if item is None:
                    continue
                href, title, list_date = item
                key = (href, title)
                if key in seen_hrefs:
                    continue
                seen_hrefs.add(key)
                parsed += 1
                request = self._article_request(response, href, title, list_date)
                if request is not None:
                    yield request

        if parsed == 0:
            self._stat_inc("mee_list_pages_without_items")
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

    def _item_from_li(self, li):
        """在一个列表项内选择真实文章锚点，返回 (href, title, list_date)。"""
        chosen = None
        for anchor in li.xpath(".//a[@href]"):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href or not _ARTICLE_RE.search(href.split("?")[0].split("#")[0]):
                continue
            title = _clean(anchor.xpath("@title").get()) or _clean(
                "".join(anchor.xpath(".//text()").getall())
            )
            if chosen is None:
                chosen = (href, title)
            if title:
                chosen = (href, title)
                break
        if chosen is None:
            return None
        href, title = chosen
        if not title:
            title = _clean("".join(li.xpath(".//text()").getall()))
        list_date = ""
        for xpath in LIST_DATE_XPATHS:
            list_date = _clean(li.xpath(xpath).get())
            if list_date:
                break
        return href, title, list_date

    def _article_request(self, response, href, title, list_date):
        url = self._normalize_url(urljoin(response.url, href))
        if not url or not self._is_same_site(url):
            self._stat_inc("mee_non_site_links")
            return None
        if not self._is_article(url):
            self._stat_inc("mee_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("mee_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            meta={"list_title": title, "list_date": list_date},
        )

    # ---- 分页：index_N.shtml ----
    def _next_page_url(self, response):
        match = _COUNT_PAGE_RE.search(response.text or "")
        if not match:
            return ""
        try:
            count_page = int(match.group(1))
        except ValueError:
            return ""
        if count_page <= 1:
            return ""

        path = urlparse(response.url).path or "/"
        page_match = _INDEX_PAGE_RE.search(path)
        current = int(page_match.group(1) or 0) if page_match else 0
        next_page = current + 1
        if next_page >= count_page:
            return ""
        if next_page >= self.max_pages_per_column:
            self._stat_inc("mee_column_pages_truncated")
            self.logger.warning(
                "column page cap reached (%s) at %s", self.max_pages_per_column, response.url
            )
            return ""

        dir_path = path if path.endswith("/") else path.rsplit("/", 1)[0] + "/"
        return urlunparse(
            ("https", _BASE_HOST, f"{dir_path}index_{next_page}.shtml", "", "", "")
        )

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode(
                "latin1"
            ).lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                self._stat_inc("mee_non_html_detail")
                self.logger.warning(
                    "skip non-HTML detail (%s): %s", content_type, response.url
                )
                return

            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            if not title:
                self._stat_inc("mee_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node, content = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("mee_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return
            if len(content) < self.min_content_length:
                self._stat_inc("mee_dropped_short_content")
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
            author = _sanitize_author(
                _strip_label(_first_text(response, DETAIL_AUTHOR_XPATH), ("作者",))
            )
            source = _strip_label(
                _first_text(response, DETAIL_SOURCE_XPATH), ("来源", "信息来源")
            ) or self.source_name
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
            self._stat_inc("mee_detail_parse_errors")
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
        for match in _LABEL_DATE_RE.finditer(response.text[:50000]):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return ""

    # ---- 工具 ----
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
        is_mee = host == "mee.gov.cn" or host.endswith(".mee.gov.cn")
        scheme = "https" if is_mee else parsed.scheme
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if path != "/":
            last = path.rsplit("/", 1)[-1]
            path = path.rstrip("/") if "." in last else path.rstrip("/") + "/"
        return urlunparse((scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))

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
