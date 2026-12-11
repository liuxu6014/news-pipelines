"""'辽宁省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'https://gzw.ln.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测，证据见 run_state/probe/107_gzw_ln_gov_cn/）：

* 栏目列表页（EasySite 模板）：
  ``div.tab-list-page > ul > li > a[href]``，日期在 ``span.list-page-time``；
  列表项可能指向站外（时政要闻/国资要闻/央地新闻/国资研究/招聘信息公开的近期条目
  均为微信公众号转载），站外链接一律不入队；这些栏目历史分页中仍有站内文章，
  因此分页照常抓取，不因首屏全为站外链接而提前截断。
* 分页为 JS ``jumpToPage(event,this,'总页数','当前页','/gzw/.../<模块前缀>-%1.shtml')``，
  第 1 页即栏目 ``index.shtml``，第 N 页把 ``%1`` 替换为 N，例如
  ``/gzw/wzsy/tzgg/f7517183-2.shtml``；每栏目独立页数上限，不用全局 URL 预算。
* 文章 URL 形态：``/<19 位数字时间戳>/index.shtml`` 或
  ``/<32 位十六进制>/index.shtml``，如
  ``/gzw/wzsy/tzgg/2026120710460797661/index.shtml``。
* 文章详情模板：
  - 标题：``div.govxlTitleBox p.govxlTText``，``meta[name=ArticleTitle]`` 兜底；
  - 发文信息：``div.govxlTitleBox`` 内 ``文章来源：X 发布时间：YYYY年MM月DD日``；
  - 正文：``div.govxlTextBox > div.TRS_Editor``（附件下载 ``div.fjxz`` 在正文外，不取）；
  - ``meta[name=Author]`` 是 CMS 账号（实测“辽宁省国资委管理员”），不是文章作者，
    页面也无“作者”字段，因此 ``author`` 输出空字符串，不编造。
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
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
# 文章详情目录：19 位数字（YYYYMMDDHHMMSSmmm）或 32 位十六进制。
_ARTICLE_RE = re.compile(r"/(?:20\d{17}|[0-9A-Fa-f]{32})/index\.shtml$")
_JUMP_RE = re.compile(
    r"jumpToPage\(\s*event\s*,\s*this\s*,\s*'(\d+)'\s*,\s*'(\d+)'\s*,\s*'([^']+)'"
)
_SOURCE_RE = re.compile(r"(?:文章来源|信息来源|来源)\s*[:：]\s*([^\s]+)")
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share", "channel")

_BASE_URL = "https://gzw.ln.gov.cn"
_BASE_HOST = "gzw.ln.gov.cn"

# 实测全部返回 200 的新闻/要闻/公告/政策/监管/党建/数据栏目（导航与专题、办事、
# 互动、机构、下载等非新闻栏目不计入）。时政要闻、国资要闻虽整栏为微信转载，
# 仍是站点的正式新闻栏目，保留在 section_urls 中（站外文章不入队）。
_SECTION_URLS = [
    # 新闻 / 要闻 / 研究
    f"{_BASE_URL}/gzw/wzsy/szyw/index.shtml",          # 时政要闻（微信转载，站外跳过）
    f"{_BASE_URL}/gzw/wzsy/gzyw/index.shtml",          # 国资要闻（微信转载，站外跳过）
    f"{_BASE_URL}/gzw/wzsy/gzgj/ydxw/index.shtml",     # 央地新闻（近期微信转载）
    f"{_BASE_URL}/gzw/wzsy/gzgj/gzyj/index.shtml",     # 国资研究（近期微信转载）
    f"{_BASE_URL}/gzw/wzsy/twxx/tp/index.shtml",       # 图片新闻
    # 通知 / 公告 / 人事
    f"{_BASE_URL}/gzw/wzsy/tzgg/index.shtml",          # 通知公告
    f"{_BASE_URL}/gzw/wzsy/rs/zp/index.shtml",         # 招聘公告
    f"{_BASE_URL}/gzw/xxgk/rs/zp/index.shtml",         # 招聘（近期微信转载，历史页有站内文章）
    f"{_BASE_URL}/gzw/xxgk/rs/rm/index.shtml",         # 任免
    f"{_BASE_URL}/gzw/xxgk/rs/px/index.shtml",         # 培训
    # 政策
    f"{_BASE_URL}/gzw/xxgk/zc/zcfb/index.shtml",       # 政策发布
    f"{_BASE_URL}/gzw/xxgk/zc/zcjd/index.shtml",       # 政策解读
    # 国资监管
    f"{_BASE_URL}/gzw/gzjg/gqgg/index.shtml",          # 国企改革
    f"{_BASE_URL}/gzw/gzjg/zbyy/index.shtml",          # 资本运营
    f"{_BASE_URL}/gzw/gzjg/cqgl/index.shtml",          # 产权管理
    f"{_BASE_URL}/gzw/gzjg/khpj/index.shtml",          # 考核评价
    f"{_BASE_URL}/gzw/gzjg/jdxc/index.shtml",          # 监督巡察
    f"{_BASE_URL}/gzw/gzjg/jgjs/index.shtml",          # 机关建设
    # 党建
    f"{_BASE_URL}/gzw/gqdj/zzgz/index.shtml",          # 组织工作
    f"{_BASE_URL}/gzw/gqdj/xctz/index.shtml",          # 宣传统战
    # 数据 / 产权交易
    f"{_BASE_URL}/gzw/xxgk/sj/sqsj/index.shtml",       # 省企数据
    f"{_BASE_URL}/gzw/xxgk/sj/gssj/index.shtml",       # 各市数据
    f"{_BASE_URL}/gzw/xxgk/ggzypz/gycqjy/index.shtml",  # 国有产权交易
]

# 栏目列表项（实测 div.tab-list-page > ul > li）。
LIST_ITEM_XPATHS = (
    "//div[contains(@class,'tab-list-page')]/ul/li",
    "//div[contains(@class,'tab-list-page')]//li",
)
LIST_DATE_XPATHS = (
    ".//span[contains(@class,'list-page-time')]/text()",
    ".//span[contains(@class,'time')]/text()",
)

# 详情页（实测模板），命中即用，不做“候选容器取最长文本”的猜测。
DETAIL_TITLE_XPATHS = (
    "//div[contains(@class,'govxlTitleBox')]//p[contains(@class,'govxlTText')]/text()",
    "//meta[@name='ArticleTitle']/@content",
    "//title/text()",
)
DETAIL_HEADER_XPATHS = (
    "//div[contains(@class,'govxlTitleBox')]//text()[contains(.,'发布时间')]",
    "//div[contains(@class,'govxlwords')]//text()[contains(.,'发布时间')]",
    "//div[contains(@class,'govxlTitleBox')]//text()",
)
DETAIL_CONTENT_XPATHS = (
    "//div[contains(@class,'govxlTextBox')]//div[contains(@class,'TRS_Editor')]",
    "//div[contains(@class,'govxlTextBox')]",
    "//div[contains(@class,'TRS_Editor')]",
)
DETAIL_DATE_XPATHS = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@property='article:published_time']/@content",
)

# 正文容器内需要剔除的模板区块。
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
    return node


_SYNCED_SECTION_URLS = [
    'https://gzw.ln.gov.cn/gzw/wzsy/xglj/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/xglj/gwygzw/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/xglj/gsgzw/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/xglj/yqlj/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/xglj/gsgzw40/index.shtml',
    'https://gzw.ln.gov.cn/gzw/xxgk/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/zfxx/zfxxgk/index.shtml',
    'https://gzw.ln.gov.cn/gzw/xxgk/zfxxgk/xxgkzn/index.shtml',
    'https://gzw.ln.gov.cn/gzw/xxgk/zfxxgk/xxgkml/index.shtml',
    'https://gzw.ln.gov.cn/gzw/xxgk/ggzypz/index.shtml',
    'https://gzw.ln.gov.cn/gzw/gzjg/index.shtml',
    'https://gzw.ln.gov.cn/gzw/gqdj/index.shtml',
    'https://gzw.ln.gov.cn/gzw/jlhd/index.shtml',
    'https://gzw.ln.gov.cn/gzw/jlhd/jqfqfkyjx/index.shtml',
    'https://gzw.ln.gov.cn/gzw/bsfw/zlxz/index.shtml',
    'https://gzw.ln.gov.cn/gzw/bsfw/sqml/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/tzgg/',
    'https://gzw.ln.gov.cn/gzw/wzsy/zfxx/zfxxnb/lzyj/bbmgfxwj/index.shtml',
    'https://gzw.ln.gov.cn/gzw/xxgk/zfxxgk/xxgknb/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/zfxx/zfxxgkzd/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/zfxx/zfxxnb/ys/js/czys/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/zfxx/zfxxnb/ys/js/czys84/index.shtml',
    'https://gzw.ln.gov.cn/gzw/ztzl/srgczybxgdjsxxjy/index.shtml',
    'https://gzw.ln.gov.cn/gzw/ztzl/xxxcgcddesjszqhjs89/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/sxsm/gqgg/index.shtml',
    'https://gzw.ln.gov.cn/gzw/wzsy/sxsm/gzjg-gqgg/index.shtml',
    'https://gzw.ln.gov.cn/',
]

class XPathGzwLnGovCnSpider(scrapy.Spider):
    name = '107_gzw_ln_gov_cn'
    site_id = 'gzw.ln.gov.cn'
    site_name = '辽宁省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '辽宁省国有资产监督管理委员会'
    source_name = '辽宁省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'https://gzw.ln.gov.cn/'
    allowed_domains = ['gzw.ln.gov.cn']
    entry_url = 'https://gzw.ln.gov.cn/'
    section_urls = list(_SECTION_URLS)
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['gzw.ln.gov.cn', '*.gzw.ln.gov.cn', 'ln.gov.cn', '*.ln.gov.cn'],
        "LOG_LEVEL": "INFO",
        # 站点 robots.txt 是软 404 HTML（返回 404 页），Scrapy 视为无规则，不影响抓取。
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
                meta={"section": normalized, "page": 1},
            )

    def errback(self, failure):
        self._stat_inc("gzw_ln_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("gzw_ln_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        items = []
        for item_xpath in LIST_ITEM_XPATHS:
            items = response.xpath(item_xpath)
            if items:
                break

        parsed = 0
        emitted = 0
        seen_hrefs = set()
        for li in items:
            parsed += 1
            item = self._item_from_li(li)
            if item is None:
                continue
            href, title, list_date = item
            key = (href, title)
            if key in seen_hrefs:
                continue
            seen_hrefs.add(key)
            request = self._article_request(response, href, title, list_date)
            if request is not None:
                emitted += 1
                yield request

        if parsed == 0:
            self._stat_inc("gzw_ln_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)
        elif emitted == 0:
            self._stat_inc("gzw_ln_list_pages_without_site_articles")
            self.logger.info("no on-site article links on list page: %s", response.url)

        next_url = self._next_page_url(response)
        if next_url:
            yield scrapy.Request(
                next_url,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={
                    "section": response.meta.get("section", ""),
                    "page": int(response.meta.get("page", 1)) + 1,
                },
            )

    def _item_from_li(self, li):
        """在一个列表项内选择真实文章锚点，返回 (href, title, list_date)。"""
        for anchor in li.xpath(".//a[@href]"):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href:
                continue
            path = urlparse(href).path
            if not _ARTICLE_RE.search(path):
                continue
            title = _clean(anchor.xpath("@title").get()) or _clean(
                "".join(anchor.xpath(".//text()").getall())
            )
            if not title:
                title = _clean("".join(li.xpath(".//text()").getall()))
            list_date = ""
            for xpath in LIST_DATE_XPATHS:
                list_date = _clean(li.xpath(xpath).get())
                if list_date:
                    break
            return href, title, list_date
        return None

    def _article_request(self, response, href, title, list_date):
        url = self._normalize_url(urljoin(response.url, href))
        if not url:
            return None
        if not self._is_same_site(url):
            self._stat_inc("gzw_ln_offsite_links")
            return None
        if not self._is_article(url):
            self._stat_inc("gzw_ln_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("gzw_ln_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            meta={"list_title": title, "list_date": list_date},
        )

    # ---- 分页：jumpToPage 模板 <模块前缀>-%1.shtml ----
    def _next_page_url(self, response):
        total, current, template = self._pagination_info(response)
        if total <= 1 or current <= 0 or current >= total:
            return ""
        next_page = current + 1
        if next_page > self.max_pages_per_column:
            self._stat_inc("gzw_ln_column_pages_truncated")
            self.logger.warning(
                "column page cap reached (%s) at %s", self.max_pages_per_column, response.url
            )
            return ""
        if "%1" not in template:
            return ""
        next_url = self._normalize_url(urljoin(response.url, template.replace("%1", str(next_page))))
        if not next_url or not self._is_same_site(next_url):
            return ""
        if next_url in self._seen_lists:
            return ""
        self._seen_lists.add(next_url)
        return next_url

    def _pagination_info(self, response):
        """从页面 JS jumpToPage(...) 读取 (总页数, 当前页, 分页 URL 模板)。"""
        candidates = []
        for node in response.xpath("//*[@onkeydown][contains(@onkeydown,'jumpToPage')]"):
            match = _JUMP_RE.search(node.xpath("@onkeydown").get() or "")
            if not match:
                continue
            try:
                total = int(match.group(1))
                current = int(match.group(2))
            except ValueError:
                continue
            candidates.append((total, current, match.group(3).strip()))
        if not candidates:
            return 0, 0, ""
        # 若页面存在多个分页组件，优先目录与当前栏目路径一致的那个。
        directory = urlparse(response.url).path.rsplit("/", 1)[0] + "/"
        for total, current, template in candidates:
            if template.startswith(directory):
                return total, current, template
        return candidates[0]

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode("latin1").lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                self._stat_inc("gzw_ln_non_html_detail")
                self.logger.warning("skip non-HTML detail (%s): %s", content_type, response.url)
                return

            title = _first_text(response, DETAIL_TITLE_XPATHS) or _clean(
                response.meta.get("list_title")
            )
            if not title:
                self._stat_inc("gzw_ln_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node, content = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("gzw_ln_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return
            if len(content) < self.min_content_length:
                self._stat_inc("gzw_ln_dropped_short_content")
                self.logger.warning("short content (%s chars): %s", len(content), response.url)
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            header_text = _clean(" ".join(response.xpath(DETAIL_HEADER_XPATHS[0]).getall()))
            if not header_text:
                header_text = _clean(" ".join(response.xpath(DETAIL_HEADER_XPATHS[1]).getall()))
            source = self._extract_source(header_text)
            # 站点文章页没有作者字段；meta[name=Author] 是 CMS 账号，不采用。
            author = ""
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
            self._stat_inc("gzw_ln_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“候选容器取最长文本”的猜测。"""
        fallback = None
        for xpath in DETAIL_CONTENT_XPATHS:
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
        for xpath in DETAIL_DATE_XPATHS:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for xpath in DETAIL_HEADER_XPATHS:
            for value in response.xpath(xpath).getall():
                match = _LABEL_DATE_RE.search(_clean(value))
                if match:
                    normalized = _normalize_date(match.group(1))
                    if normalized:
                        return normalized
        for match in _LABEL_DATE_RE.finditer(response.text[:50000]):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return ""

    def _extract_source(self, header_text):
        match = _SOURCE_RE.search(_clean(header_text))
        if not match:
            return self.source_name
        source = _clean(match.group(1))
        # 文章来源为空时页面文本是“文章来源： 发布时间：...”，不能把发布时间误当来源。
        source = re.split(r"(?:发布时间|发布日期|作者|来源|时间)\s*[:：]", source)[0].strip()
        if not source or _DATE_RE.search(source):
            return self.source_name
        return source

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(urljoin(_BASE_URL, url or ""))
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        scheme = "https" if host == _BASE_HOST else parsed.scheme
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if path != "/" and not path.endswith((".shtml", ".html", ".htm")):
            path = path.rstrip("/") + "/"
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
