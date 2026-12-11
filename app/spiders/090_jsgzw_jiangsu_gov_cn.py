"""'江苏省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'http://jsgzw.jiangsu.gov.cn/index.html'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` /
``Selector.xpath(...)`` 完成，不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测）：

* 栏目列表页把整页数据内嵌在 ``<script type="text/xml">`` 的 ``<datastore>``
  XML 中，每条 ``<record>`` 的 CDATA 是 ``<li><a href="/art/..."
  title="...">…</a><span class="fr">YYYY-MM-DD</span></li>``；
* 分页不是 ``index_N.html``，而是 ``<nextgroup>`` 中的
  ``/module/web/jpage/dataproxy.jsp?page=N&columnid=...&unitid=...``；
  每页约 300 条，沿 ``nextgroup`` 链式翻页直到没有下一页；
* 文章详情两种模板：
  - 新闻/企业动态：正文 ``div#zoom``，标题 ``div.sp_title``；
  - 政策文件：正文 ``div.con div.main-txt``，标题 ``p.con-title``；
  两种模板都有 ``meta[name=ArticleTitle]`` / ``meta[name=PubDate]`` /
  ``meta[name=Author]`` / ``meta[name=ContentSource]``。

因此正文不做“候选容器里取最长文本”的猜测，只按上述站点专属容器命中即用。
"""

import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from scrapy.selector import Selector

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_ARTICLE_PATH_RE = re.compile(r"^/art/\d{4}/\d{1,2}/\d{1,2}/art_\d+_\d+\.html$")
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share")

_BASE_URL = "http://jsgzw.jiangsu.gov.cn"

# 实测自首页导航/内容模块枚举出的新闻、要闻、动态、政策、公告类栏目。
# 导航落地页、办事服务、互动交流、专题广告不计入。
_SECTION_COLUMNS = (
    # 首页要闻模块
    ("时政要闻", "11717"),
    ("国资要闻", "61527"),
    ("江苏要闻", "61475"),
    # 国资监管
    ("法治建设", "11769"),
    ("运营监测", "11768"),
    ("产权管理", "11777"),
    ("发展改革", "11776"),
    ("考核分配", "11775"),
    ("领导班子和人才建设", "11773"),
    ("党建工作", "11772"),
    ("宣传工作", "11771"),
    ("督查监察", "11770"),
    ("机关建设", "11778"),
    # 省属企业
    ("省属企业", "11779"),
    ("国信集团", "11788"),
    ("交通控股", "11787"),
    ("东部机场", "11790"),
    ("苏豪控股", "11792"),
    ("中江集团", "11791"),
    ("江苏农垦", "11782"),
    ("徐矿集团", "11781"),
    ("沿海集团", "11784"),
    ("港口集团", "11804"),
    ("铁路集团", "63902"),
    ("环保集团", "78882"),
    ("苏盐集团", "11785"),
    ("苏粮集团", "11794"),
    ("江苏高投", "11795"),
    ("金陵饭店", "11796"),
    ("钟山宾馆", "11797"),
    ("江苏水源", "11799"),
    ("体产集团", "11793"),
    ("国投集团", "79061"),
    ("规划设计", "80301"),
    ("数据集团", "75066"),
    # 市县国资
    ("市县国资", "11701"),
    ("南京市", "11704"),
    ("无锡市", "11703"),
    ("徐州市", "11702"),
    ("常州市", "11708"),
    ("苏州市", "11707"),
    ("南通市", "11706"),
    ("连云港市", "11705"),
    ("淮安市", "11711"),
    ("盐城市", "11712"),
    ("扬州市", "11713"),
    ("镇江市", "11714"),
    ("泰州市", "11709"),
    ("宿迁市", "11710"),
    # 政务公开中的政策/公告栏
    ("政策文件", "85683"),
    ("政策解读", "85618"),
    ("规章制度", "85617"),
    ("公告公示", "85624"),
    ("人事任免", "85622"),
)

_SECTION_URLS = [f"{_BASE_URL}/col/col{cid}/index.html" for _, cid in _SECTION_COLUMNS]

# ---- 列表页：内嵌 datastore XML（实测）----
DATASTORE_SCRIPT_XPATH = "//script[@type='text/xml'][contains(.,'datastore')]/text()"

# ---- 详情页：两套站点真实模板 ----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//meta[@name='article:title']/@content",
    "//div[contains(@class,'sp_title')]//text()",
    "//p[contains(@class,'con-title')]//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='zoom']",
    "//div[contains(@class,'con')]//div[contains(@class,'main-txt')]",
    "//div[contains(@class,'main-txt')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='Maketime']/@content",
    "//meta[@property='article:published_time']/@content",
    "//div[contains(@class,'sp_time')]//font[contains(@readlabel,'发布日期')]/@readlabel",
    "//div[contains(@class,'sp_time')]//font[contains(.,'发布日期')]/text()",
    "//span[contains(@class,'date')]/text()",
    "//time/@datetime",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
    "//div[contains(@class,'sp_time')]//font[contains(.,'作者')]/text()",
    "//span[contains(@class,'author')]/text()",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//div[contains(@class,'sp_time')]//font[contains(.,'来源')]/text()",
)

# 正文容器内需要剔除的模板/分享/推荐/评论节点。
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
    # TRS 模板注释（<!--<$[信息内容]>begin--> 等）会被序列化进 content_md，需剔除。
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
    'http://jsgzw.jiangsu.gov.cn/col/col11767/index.html',
    'https://jsgzw.jiangsu.gov.cn/col/col11717/index.html',
    'https://jsgzw.jiangsu.gov.cn/col/col61527/index.html',
    'http://jsgzw.jiangsu.gov.cn/col/col92215/index.html',
    'http://jsgzw.jiangsu.gov.cn/col/col85621/index.html',
    'http://jsgzw.jiangsu.gov.cn/col/col85623/index.html',
    'http://jsgzw.jiangsu.gov.cn/col/col85611/index.html',
    'http://jsgzw.jiangsu.gov.cn/col/col88349/index.html',
    'http://jsgzw.jiangsu.gov.cn/col/col90773/index.html',
    'http://jsgzw.jiangsu.gov.cn/col/col93829/index.html',
    'http://jsgzw.jiangsu.gov.cn/col/col11716/index.html',
]

class XPathJsgzwJiangsuGovCnSpider(scrapy.Spider):
    name = '090_jsgzw_jiangsu_gov_cn'
    site_id = 'jsgzw.jiangsu.gov.cn'
    site_name = '江苏省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '江苏省国有资产监督管理委员会'
    source_name = '江苏省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'http://jsgzw.jiangsu.gov.cn/index.html'
    allowed_domains = ['jsgzw.jiangsu.gov.cn']
    entry_url = 'http://jsgzw.jiangsu.gov.cn/index.html'
    section_urls = _SECTION_URLS
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        # 站点只对本机开放 80 端口，443 连接超时；白名单收敛到本站。
        "SSRF_ALLOWED_HOSTS": ['jsgzw.jiangsu.gov.cn'],
        "LOG_LEVEL": "INFO",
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
    # 短正文仅告警、不丢弃（人事任免/通知类文章正文可能很短）。
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            self._seen_lists.add(url)
            yield scrapy.Request(url, callback=self.parse, errback=self.errback)

    def errback(self, failure):
        self._stat_inc("jsgzw_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("jsgzw_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        found = 0
        records = 0
        for href, title, list_date in self._iter_datastore_records(response):
            records += 1
            request = self._article_request(response, href, title, list_date)
            if request is not None:
                found += 1
                yield request

        if records == 0:
            # 少数落地页/兼容模板没有 datastore，退化为只抓本页 /art/ 链接。
            for request in self._fallback_anchor_links(response):
                found += 1
                yield request

        if records == 0 and found == 0:
            self._stat_inc("jsgzw_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        next_url = self._nextgroup_url(response)
        if next_url and next_url not in self._seen_lists:
            self._seen_lists.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse_proxy_page,
                errback=self.errback,
                meta={"page": 1, "column": response.meta.get("column", "")},
            )

    def parse_proxy_page(self, response):
        """dataproxy.jsp 分页：沿 nextgroup 链式翻页，单栏目上限 max_pages_per_column。"""
        try:
            page = int(response.meta.get("page", 1))
            records = 0
            for href, title, list_date in self._iter_datastore_records(response):
                records += 1
                request = self._article_request(response, href, title, list_date)
                if request is not None:
                    yield request

            # 注意：这里只按“本页是否有 datastore 记录”判断，不能按“是否产生了
            # 新文章请求”判断。跨栏目重复文章会被去重成 0 请求，但后面仍有分页。
            if records == 0:
                self._stat_inc("jsgzw_dataproxy_empty")
                self.logger.warning("empty dataproxy page %s: %s", page, response.url)
                return

            next_url = self._nextgroup_url(response)
            if not next_url:
                return
            if page >= self.max_pages_per_column:
                self._stat_inc("jsgzw_column_pages_truncated")
                self.logger.warning(
                    "column page cap reached at %s pages: %s", page, response.url
                )
                return
            if next_url in self._seen_lists:
                return
            self._seen_lists.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse_proxy_page,
                errback=self.errback,
                meta={"page": page + 1, "column": response.meta.get("column", "")},
            )
        except Exception:
            self._stat_inc("jsgzw_list_parse_errors")
            self.logger.exception("dataproxy parse failed: %s", response.url)

    def _fallback_anchor_links(self, response):
        for anchor in response.xpath("//a[@href]"):
            href = (anchor.xpath("@href").get() or "").strip()
            title = _clean(anchor.xpath("@title").get()) or _clean(
                anchor.xpath("normalize-space(.)").get()
            )
            if not href or not title:
                continue
            request = self._article_request(response, href, title, "")
            if request is not None:
                yield request

    def _article_request(self, response, href, title, list_date):
        url = self._normalize_url(urljoin(response.url, href))
        if not url or not self._is_same_site(url):
            self._stat_inc("jsgzw_non_site_links")
            return None
        if not self._is_article(url):
            self._stat_inc("jsgzw_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("jsgzw_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            meta={"list_title": title, "list_date": list_date},
        )

    # ---- datastore 解析 ----
    def _datastore_selector(self, response):
        text = response.text or ""
        stripped = text.lstrip()
        if "<datastore" in stripped[:200]:
            try:
                return Selector(text=text, type="xml")
            except Exception:
                self._stat_inc("jsgzw_datastore_parse_errors")
                return None
        raw = response.xpath(DATASTORE_SCRIPT_XPATH).get()
        if not raw or not raw.strip():
            return None
        try:
            return Selector(text=raw, type="xml")
        except Exception:
            self._stat_inc("jsgzw_datastore_parse_errors")
            self.logger.warning("datastore XML parse failed: %s", response.url)
            return None

    def _iter_datastore_records(self, response):
        selector = self._datastore_selector(response)
        if selector is None:
            return
        for record in selector.xpath("//record"):
            inner = (record.xpath("string(.)").get() or "").strip()
            if not inner:
                continue
            fragment = Selector(text=inner)
            href = (fragment.xpath("//a/@href").get() or "").strip()
            if not href:
                continue
            title = _clean(fragment.xpath("//a/@title").get()) or _clean(
                fragment.xpath("normalize-space(//a)").get()
            )
            list_date = _clean(fragment.xpath("//span[@class='fr']/text()").get())
            yield href, title, list_date

    def _nextgroup_url(self, response):
        selector = self._datastore_selector(response)
        if selector is None:
            return ""
        fragment_text = selector.xpath("string(//nextgroup)").get() or ""
        if not fragment_text.strip():
            return ""
        href = Selector(text=fragment_text).xpath("//a/@href").get() or ""
        href = href.replace("&amp;", "&").strip()
        if not href:
            return ""
        next_url = urljoin(response.url, href)
        # 末页的 nextgroup 可能指向 javascript:; / # 等无效地址，必须挡掉。
        if not next_url.startswith(("http://", "https://")):
            return ""
        if not self._is_same_site(next_url):
            return ""
        return next_url

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode(
                "latin1"
            ).lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                self._stat_inc("jsgzw_non_html_detail")
                self.logger.warning(
                    "skip non-HTML detail (%s): %s", content_type, response.url
                )
                return

            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            if not title:
                self._stat_inc("jsgzw_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("jsgzw_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return

            content = _block_text(content_node)
            if not content:
                self._stat_inc("jsgzw_empty_content")
                self.logger.warning("empty content: %s", response.url)
                return
            if len(content) < self.min_content_length:
                # 命中站点正文容器即视为真实正文，短通知/任免类文章也保留。
                self._stat_inc("jsgzw_short_content_kept")
                self.logger.warning(
                    "short content kept (%s chars): %s", len(content), response.url
                )

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = _strip_label(_first_text(response, DETAIL_AUTHOR_XPATH), ("作者",))
            source = _strip_label(
                _first_text(response, DETAIL_SOURCE_XPATH), ("信息来源", "来源")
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
            self._stat_inc("jsgzw_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“最长文本节点”猜测。

        只要容器内有非空文本就采用；长度阈值只在 parse_detail 里告警，用于
        保留“人事任免/短通知”这类正文本身就很短的真实文章。
        """
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                if _block_text(node).strip():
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

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        scheme = "http" if host == "jsgzw.jiangsu.gov.cn" else parsed.scheme
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        return urlunparse((scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "jsgzw.jiangsu.gov.cn"

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.match(path))
