"""'湖北省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：https://gzw.hubei.gov.cn/
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测，证据保存在
run_state/probe/097_gzw_hubei_gov_cn/）：

* 站点是瑞数（RiverSecurity）反爬：curl 直接请求 http/https 均返回 412 + JS 壳，
  必须用 PLAYWRIGHT_HOSTS 走真实浏览器渲染后才拿到正文，故 https 入口为该站唯一
  可用入口。
* 列表页：``li`` 内 ``a[href 匹配 /tYYYYMMDD_NNNNNNN.shtml]``，标题在 ``a/@title``，
  日期在同 ``li`` 的 ``span.date`` 或 ``span``；图片新闻栏目首链接无文本但有
  ``@title``，且同一 ``li`` 内还有 p>a 文本链接。
* 分页：JS ``createPageHTML(total, 0, "index", "shtml", ...)``，第 N+1 页地址为
  ``index_N.shtml``（N 从 1 开始），另提供“下一页”链接。
* 详情页：标题 ``meta[name=ArticleTitle]`` / ``div.article h2``；正文
  ``div#article-box`` 内的 ``div.view.TRS_UEDITOR``（个别页面无 article-box）；
  发布时间 ``meta[name=PubDate]``；来源 ``meta[name=ContentSource]``；
  作者 ``meta[name=Author]``（站点以主办单位署名，无独立作者字段时该 meta 缺失）。
  正文图片为 ``div#article-box`` 内相对地址 img，由 html_images 转绝对地址。

栏目枚举自首页、网站地图与政府信息公开目录，只收新闻/要闻/动态/公告/政策/解读/
统计/规划/财政/采购/招考/回应/会议/督查/建议提案等真实内容栏目；导航、办事服务、
互动交流、领导信息等非新闻导航不计入。
"""

import logging
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import scrapy
from scrapy.selector import Selector

from app.html_markdown import html_images, html_to_markdown

logger = logging.getLogger(__name__)

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_BINARY_EXT_RE = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
# 站点真实文章 URL：/gzyw/wxb_/202612/t20261211_6144828.shtml
_ARTICLE_URL_RE = re.compile(r"/t\d{8}_\d+\.shtml$", re.I)
_TOTAL_PAGES_RE = re.compile(r"createPageHTML\(\s*(\d+)")
_TITLE_SUFFIX_RE = re.compile(
    r"\s*[-_|]\s*湖北省(?:人民政府)?国有资产监督管理委员会\s*$"
)
# 跟踪参数：只保留业务查询参数，去掉 utm_/spss/分享来源等。
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share", "scene", "click_id")

# ---- 列表页（实测）----
LIST_ITEM_XPATH = "//li[.//a[contains(@href,'/t20') and contains(@href,'.shtml')]]"
LIST_ANCHOR_XPATH = ".//a[contains(@href,'/t20') and contains(@href,'.shtml')][1]"
LIST_DATE_XPATH = (
    ".//span[contains(@class,'date')]/text() "
    "| .//span//text() "
    "| .//em//text() "
    "| .//i//text() "
    "| .//font//text()"
)

# ---- 详情页（实测）----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//meta[@property='og:title']/@content",
    "//div[contains(@class,'article')]//h2//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='article-box']//div[contains(@class,'view') and contains(@class,'TRS_UEDITOR')]",
    "//div[contains(@class,'view') and contains(@class,'TRS_UEDITOR')]",
    "//div[@id='article-box']//div[contains(@class,'view')]",
    "//div[@id='article-box']",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//meta[@name='Source']/@content",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
    "//time/@datetime",
)
# 正文节点内部可能混入的模板区块，取文本/HTML 前统一剔除。
_BOILERPLATE_XPATH = (
    "//script|//style|//noscript|//nav|//aside|//footer"
    "|//*[contains(@class,'related') or contains(@class,'recommend')"
    " or contains(@class,'share') or contains(@class,'comment')"
    " or contains(@class,'sidebar') or contains(@class,'side-bar')"
    " or contains(@class,'print') or contains(@class,'prev-next')"
    " or contains(@id,'related') or contains(@id,'comment')]"
)
_CONTENT_TEXT_XPATH = (
    "//body//text()[not(ancestor::script) and not(ancestor::style) "
    "and not(ancestor::noscript)]"
)

# 首页、网站地图与政府信息公开目录中枚举出的真实内容栏目（实测均使用同一列表模板）。
_SECTION_URLS = [
    # 新闻 / 要闻 / 动态
    "https://gzw.hubei.gov.cn/gzyw/",
    "https://gzw.hubei.gov.cn/fbjd/gzdt/",
    "https://gzw.hubei.gov.cn/ttgz/",
    "https://gzw.hubei.gov.cn/tpxw/",
    # 公告 / 政策
    "https://gzw.hubei.gov.cn/zfxxgk/zc/qtzdgkwj/",
    "https://gzw.hubei.gov.cn/zfxxgk/zc/zcjd/",
    # 政府信息公开内容栏目
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/tjxx/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/ghxx/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/czzj/czyjs/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/zfcg/jzcg/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/zkly/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/gysyjs_GK2020/fp_GK2020/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/qtzdgknr/jcygk/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/qtzdgknr/jytabl/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/qtzdgknr/zwdc/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/qtzdgknr/zfhy/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/qtzdgknr/hygq/",
    "https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/qtzdgknr/khyxc/",
    # 专题专栏中的真实新闻/学习动态栏目
    "https://gzw.hubei.gov.cn/tjzt/xxgcddesjwzqhjs/jjwzqh/",
    "https://gzw.hubei.gov.cn/tjzt/xxgcddesjwzqhjs/xxdt/",
]


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _strip_title_suffix(value):
    return _TITLE_SUFFIX_RE.sub("", _clean(value)).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) "
        "and not(ancestor::noscript) and not(ancestor::nav) "
        "and not(ancestor::aside) and not(ancestor::footer) "
        "and not(ancestor::*[contains(@class,'related')]) "
        "and not(ancestor::*[contains(@class,'recommend')]) "
        "and not(ancestor::*[contains(@class,'share')]) "
        "and not(ancestor::*[contains(@class,'comment')])]"
    ).getall()
    return _clean(" ".join(parts))


def _first_text(response, xpaths):
    for xpath in xpaths:
        for value in response.xpath(xpath).getall():
            text = _clean(value)
            if text:
                return text
    return ""


def _html_text(html_fragment):
    if not html_fragment:
        return ""
    selector = Selector(text=html_fragment)
    parts = [_clean(value) for value in selector.xpath(_CONTENT_TEXT_XPATH).getall()]
    return _clean(" ".join(part for part in parts if part))


def _clean_content_html(html_fragment):
    """剔除正文片段内的导航/侧栏/相关阅读/分享/评论等模板区块。"""
    if not html_fragment:
        return ""
    selector = Selector(text=html_fragment)
    for node in selector.xpath(_BOILERPLATE_XPATH):
        node.drop()
    return "".join(selector.xpath("//body/node()").getall())


def _normalize_date(value):
    text = _clean(value).replace("T", " ")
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


def _is_tracking_param(key):
    lowered = (key or "").strip().lower()
    return any(lowered.startswith(prefix) for prefix in _TRACKING_PREFIXES)


def _normalize_url(url, section=False):
    """规范化 URL：去 fragment、去跟踪参数、统一 gzw 站点为 https。"""
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    scheme = "https" if host == "gzw.hubei.gov.cn" else (parsed.scheme or "https")
    netloc = host
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{host}:{port}"
    path = parsed.path or "/"
    if section and not path.endswith("/"):
        last_segment = path.rsplit("/", 1)[-1]
        if "." not in last_segment:
            path += "/"
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not _is_tracking_param(key)
        ]
    )
    return urlunsplit((scheme, netloc, path, query, ""))


_SYNCED_SECTION_URLS = [
    'http://gzw.hubei.gov.cn/',
    'https://gzw.hubei.gov.cn/gzyw/qtxx/',
    'https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/qtzdgknr/',
    'https://gzw.hubei.gov.cn/tjzt/zwzsk/',
    'https://gzw.hubei.gov.cn/zfxxgk/zfxxgkgzndbg/',
    'https://gzw.hubei.gov.cn/zfxxgk/zfwzjgndbb/',
    'https://gzw.hubei.gov.cn/zfxxgk/fdzdgknr/qzqd/',
]

class XPathGzwHubeiGovCnSpider(scrapy.Spider):
    name = "097_gzw_hubei_gov_cn"
    site_id = "gzw.hubei.gov.cn"
    site_name = "湖北省国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "湖北省国有资产监督管理委员会"
    source_name = "湖北省国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = "https://gzw.hubei.gov.cn/"
    allowed_domains = ["gzw.hubei.gov.cn"]
    entry_url = "https://gzw.hubei.gov.cn/"
    section_urls = list(_SECTION_URLS)
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # 站点真实 URL 规则，由 _is_article 读取，避免死配置。
    article_url_pattern = _ARTICLE_URL_RE
    binary_ext_pattern = _BINARY_EXT_RE
    # 单栏目分页安全上限；超过部分计入 stats 并告警，不做全局 URL 预算截断。
    max_pages_per_section = 200
    # 正文短于该长度按 dropped 统计，不再静默丢弃。
    min_content_length = 80

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gzw.hubei.gov.cn"],
        # 瑞数反爬：curl 直接请求 412 + JS 壳，必须走真实浏览器渲染。
        "PLAYWRIGHT_HOSTS": ["gzw.hubei.gov.cn"],
        "PLAYWRIGHT_CONCURRENCY_PER_HOST": 1,
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 4,
        # 实测该站对同主机并发敏感，并发过高会出现 ERR_CONNECTION_CLOSED。
        "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
        "DOWNLOAD_DELAY": 1.0,
        # Playwright 渲染（挑战 JS + 滚动 + 等待）单页可能超过 25 秒。
        "DOWNLOAD_TIMEOUT": 60,
        "RETRY_TIMES": 3,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_pages = set()
        self._seen_articles = set()

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 start()。列表页 dont_filter=True，
        # 避免默认 resume + 固定 JOBDIR 时第二轮首页请求被 dupefilter 过滤导致 0 篇。
        for url in self.start_urls:
            page_url = _normalize_url(url, section=True)
            if not page_url or page_url in self._seen_pages:
                continue
            self._seen_pages.add(page_url)
            yield self._page_request(page_url, page_url, 0)

    def _page_request(self, page_url, section_url, page_no):
        return scrapy.Request(
            page_url,
            callback=self.parse,
            errback=self._on_error,
            dont_filter=True,
            meta={"section_url": section_url, "page": page_no},
        )

    def parse(self, response):
        """栏目列表页：提取文章链接并显式展开分页。"""
        try:
            section_url = response.meta.get("section_url") or _normalize_url(
                response.url, section=True
            )
            page_no = int(response.meta.get("page") or 0)
            found = 0
            for href, title, list_date in self._iter_list_items(response):
                url = _normalize_url(urljoin(response.url, href))
                if not url or not self._is_article(url) or url in self._seen_articles:
                    continue
                self._seen_articles.add(url)
                found += 1
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self._on_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section_url": section_url,
                    },
                    # 详情优先于列表分页，避免大栏目分页把文章产出拖到最后。
                    priority=10,
                )
            self._inc("list_pages")
            self._inc("article_links", found)
            if found == 0:
                self._inc("empty_list_pages")
                logger.info("列表页未发现文章链接：%s", response.url)
            yield from self._pagination_requests(response, section_url, page_no)
        except Exception:  # 单页失败不得中断整站
            self._inc("list_page_errors")
            logger.exception("列表页解析失败：%s", getattr(response, "url", ""))

    def _pagination_requests(self, response, section_url, page_no):
        """按 createPageHTML 总页数构造 index_N.shtml，并以“下一页”兜底。"""
        cap = self.max_pages_per_section
        total_pages = self._total_pages(response)
        if page_no == 0 and total_pages:
            if total_pages > cap:
                truncated = total_pages - cap
                self._inc("pages_truncated", truncated)
                logger.warning(
                    "栏目分页超过上限，截断 %d 页：%s（总 %d 页）",
                    truncated,
                    section_url,
                    total_pages,
                )
            for index in range(1, min(total_pages, cap)):
                page_url = _normalize_url(
                    urljoin(section_url, f"index_{index}.shtml"), section=False
                )
                if not page_url or page_url in self._seen_pages:
                    continue
                self._seen_pages.add(page_url)
                yield self._page_request(page_url, section_url, index)

        next_href = response.xpath(
            "//a[contains(normalize-space(.),'下一页')]/@href"
        ).get()
        if not next_href:
            return
        next_no = page_no + 1
        if next_no >= cap:
            if total_pages is None:
                self._inc("pagination_capped_pages")
                logger.warning("分页达到上限 %d 页：%s", cap, response.url)
            return
        next_url = _normalize_url(urljoin(response.url, next_href))
        if not next_url or next_url in self._seen_pages:
            return
        self._seen_pages.add(next_url)
        yield self._page_request(next_url, section_url, next_no)

    def parse_detail(self, response):
        """文章详情页：站点专属容器命中即用，失败计入 stats 不中断。"""
        try:
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._inc("detail_content_missing")
                logger.warning("未找到正文容器：%s", response.url)
                return
            content_html = _clean_content_html(content_node.get() or "")
            content = _html_text(content_html)
            if len(content) < self.min_content_length:
                self._inc("dropped_short_content")
                logger.warning("正文过短(%d 字)，丢弃：%s", len(content), response.url)
                return
            content_md = html_to_markdown(content_html, response.url) or content
            images = html_images(content_html, response.url)
            title = self._extract_title(response)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            domain = (urlsplit(response.url).hostname or "").lower().removeprefix("www.")
            item = {
                "title": title[:300],
                "url": _normalize_url(response.url),
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": self._extract_author(response),
                "source": self._extract_source(response),
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": domain,
            }
            self._inc("detail_pages")
            self._inc("images_found", len(images))
            yield item
        except Exception:  # 单篇失败不得中断整站
            self._inc("detail_page_errors")
            logger.exception("详情页解析失败：%s", getattr(response, "url", ""))

    # ---- 列表解析 -------------------------------------------------------------
    def _iter_list_items(self, response):
        for item in response.xpath(LIST_ITEM_XPATH):
            anchor = item.xpath(LIST_ANCHOR_XPATH)
            href = (anchor.xpath("@href").get() or "").strip()
            if not href:
                continue
            title = _clean(anchor.xpath("@title").get()) or _node_text(anchor)
            if not title:
                for fallback in item.xpath(".//a[contains(@href,'.shtml')]"):
                    candidate = _clean(fallback.xpath("@title").get()) or _node_text(fallback)
                    if candidate:
                        title = candidate
                        break
            yield href, title, self._item_date(item)

    @staticmethod
    def _item_date(item):
        for value in item.xpath(LIST_DATE_XPATH).getall():
            if _DATE_RE.search(value or ""):
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    def _total_pages(self, response):
        match = _TOTAL_PAGES_RE.search(response.text or "")
        if not match:
            return None
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            return None

    def _is_article(self, url):
        path = urlsplit(url).path
        if self.binary_ext_pattern.search(path):
            return False
        return bool(self.article_url_pattern.search(path))

    # ---- 详情解析 -------------------------------------------------------------
    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                if _node_text(node):
                    return node
        return None

    def _extract_title(self, response):
        for xpath in DETAIL_TITLE_XPATH:
            for value in response.xpath(xpath).getall():
                title = _strip_title_suffix(value)
                if title:
                    return title
        for value in response.xpath("//title/text()").getall():
            title = _strip_title_suffix(value)
            if title:
                return title
        return _clean(response.meta.get("list_title"))

    @staticmethod
    def _extract_author(response):
        # 站点无独立作者字段时 meta Author 缺失，此时如实输出空字符串。
        return _first_text(response, DETAIL_AUTHOR_XPATH)

    def _extract_source(self, response):
        return _first_text(response, DETAIL_SOURCE_XPATH) or self.source_name

    @staticmethod
    def _extract_date(response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in _LABEL_DATE_RE.finditer((response.text or "")[:30000]):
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

    def _on_error(self, failure):
        request = getattr(failure, "request", None)
        url = getattr(request, "url", "")
        self._inc("request_errors")
        logger.warning("请求失败：%s | %r", url, failure.value)

    def _inc(self, key, value=1):
        stats = getattr(getattr(self, "crawler", None), "stats", None)
        if stats is not None:
            stats.inc_value(key, value)
