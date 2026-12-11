"""'山东省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'http://gzw.shandong.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测）：
- 频道页 ``/channels/chNNNNN/`` 的列表项位于 ``table.pagedContent`` 内，
  每条为 ``<td>...<a href="/articles/chNNNNN/YYYYMM/uuid.html" title="...">``。
- 分页为服务端分块：频道页内嵌 ``pageUrl[N]=".../index_N.html"`` 与
  ``totalCount`` / ``pageSize``，第 1 块为 index.html，之后依次 index_1.html。
- 详情页标题在 ``<meta name="ArticleTitle">``，发布时间在
  ``<meta name="PubDate">`` 与正文上方的“发布时间：”行，正文容器为
  ``<table id="content">``；页面没有作者字段（meta Author 为空），故 author 输出 ""。
"""
import math
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_ARTICLE_PATH_RE = re.compile(r"/articles/ch\d+/\d{6}/[\w-]+\.s?html?$", re.I)
_PAGE_URL_RE = re.compile(r"""pageUrl\[\s*(\d+)\s*\]\s*=\s*["']([^"']+)["']""")
_TOTAL_COUNT_RE = re.compile(r"totalCount\s*=\s*(\d+)")
_PAGE_SIZE_RE = re.compile(r"pageSize\s*=\s*(\d+)")

# ---- 站点 XPath 选择器（基于真实页面结构）----
LIST_ITEM_XPATH = '//table[contains(@class,"pagedContent")]//a[contains(@href,"/articles/")]'
LIST_FALLBACK_XPATH = '//a[contains(@href,"/articles/")]'
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    # 规范性文件模板（/articles/ch06086/*.shtml）：<td><strong>标　　题：</strong>标题</td>
    "//td[strong[contains(.,'标') and contains(.,'题')]]/text()",
    "//td[contains(@style,'font-size:22pt')]//text()",
    "//h1//text()",
)
# 正文容器：普通新闻模板为 ``<table id="content"><tr><td>正文…``，
# 规范性文件模板为 ``<div class="wz_zoom scroll_cont">``（均已用真实页面验证）。
# 取内层 td 可让 content_md 按段落输出而不是整篇表格；表格本身作最后兜底。
DETAIL_CONTENT_XPATH = (
    "//table[@id='content']//td",
    "//table[@id='content']",
    "//div[contains(@class,'wz_zoom')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
    # 规范性文件模板元数据表：<td><strong>发布日期：</strong>2011-12-17</td>
    "//td[strong[contains(.,'发布日期')]]/text()",
    "//td[strong[contains(.,'成文日期')]]/text()",
    "//td[contains(text(),'发布时间')]/text()",
    "//*[contains(text(),'发布时间')]/text()",
    "//time/@datetime",
)
DETAIL_AUTHOR_XPATH = ("//meta[@name='Author']/@content",)

_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = {"spss", "click_id", "from", "_t", "timestamp"}

_BOILERPLATE_XPATH = (
    ".//*[contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
    "'abcdefghijklmnopqrstuvwxyz'),'related')"
    " or contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
    "'abcdefghijklmnopqrstuvwxyz'),'recommend')"
    " or contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
    "'abcdefghijklmnopqrstuvwxyz'),'comment')"
    " or contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
    "'abcdefghijklmnopqrstuvwxyz'),'sidebar')"
    " or contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
    "'abcdefghijklmnopqrstuvwxyz'),'share')]"
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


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


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    match = _DATE_RE.search(text)
    if not match:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except ValueError:
            return ""
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    try:
        return datetime(year, month, day, hour, minute, second).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        return ""


def _is_tracking_param(name):
    lowered = (name or "").lower()
    return lowered in _TRACKING_PARAMS or lowered.startswith(_TRACKING_PARAM_PREFIXES)


def _clean_url(url):
    """去 fragment、去跟踪参数、主机小写；不改变请求语义。"""
    parsed = urlparse(str(url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path or "/",
            parsed.params,
            urlencode(query),
            "",
        )
    )


def _dedup_key(url):
    """统一末尾斜杠：``/channels/chN/`` 与 ``/channels/chN/index.html`` 视为同一栏目页。"""
    cleaned = _clean_url(url)
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    path = parsed.path
    if path.endswith("/"):
        path += "index.html"
    path = path.rstrip("/")
    return urlunparse((parsed.scheme, parsed.netloc, path, "", parsed.query, ""))


def _strip_boilerplate(html_fragment):
    """剔除正文片段内的导航/侧栏/相关阅读/推荐/评论等区块。"""
    if not html_fragment:
        return ""
    try:
        doc = lxml_html.fromstring(html_fragment)
    except (etree.ParserError, ValueError):
        return html_fragment
    etree.strip_elements(
        doc,
        "nav",
        "aside",
        "footer",
        "script",
        "style",
        "noscript",
        "form",
        "iframe",
        with_tail=False,
    )
    for bad in doc.xpath(_BOILERPLATE_XPATH):
        bad.drop_tree()
    try:
        return etree.tostring(doc, encoding="unicode", method="html")
    except ValueError:
        return html_fragment


_SYNCED_SECTION_URLS = [
    'http://gzw.shandong.gov.cn/channels/ch00063/',
    'http://gzw.shandong.gov.cn/channels/ch04619/',
    'http://gzw.shandong.gov.cn/channels/ch00030/',
    'http://gzw.shandong.gov.cn/channels/ch00065/',
    'http://gzw.shandong.gov.cn/channels/ch00069/',
    'http://gzw.shandong.gov.cn/channels/ch00084/',
    'http://gzw.shandong.gov.cn/channels/ch00099/',
    'http://gzw.shandong.gov.cn/channels/ch08215/',
    'http://gzw.shandong.gov.cn/channels/ch06086/',
    'http://gzw.shandong.gov.cn/channels/ch06088/',
    'http://gzw.shandong.gov.cn/channels/ch06139/',
    'http://gzw.shandong.gov.cn/channels/ch06113/',
    'http://gzw.shandong.gov.cn/channels/ch06090/',
    'http://gzw.shandong.gov.cn/channels/ch06392/',
    'http://gzw.shandong.gov.cn/channels/ch06131/',
    'http://gzw.shandong.gov.cn/channels/ch06126/',
    'http://gzw.shandong.gov.cn/channels/ch00037/',
    'http://gzw.shandong.gov.cn/channels/ch00234/',
    'http://gzw.shandong.gov.cn/channels/ch00236/',
    'http://gzw.shandong.gov.cn/channels/ch00230/',
    'http://gzw.shandong.gov.cn/channels/ch07398/',
    'http://gzw.shandong.gov.cn/channels/ch00221/',
    'http://gzw.shandong.gov.cn/channels/ch06941/',
    'http://gzw.shandong.gov.cn/channels/ch08024/',
    'http://gzw.shandong.gov.cn/channels/ch08108/',
    'http://gzw.shandong.gov.cn/channels/ch08274/',
    'http://gzw.shandong.gov.cn/channels/ch08298/',
    'http://gzw.shandong.gov.cn/channels/ch08306/',
    'http://gzw.shandong.gov.cn/channels/ch08627/',
    'http://gzw.shandong.gov.cn/channels/ch08817/',
    'http://gzw.shandong.gov.cn/channels/ch08902/',
    'http://gzw.shandong.gov.cn/channels/ch08906/',
    'http://gzw.shandong.gov.cn/channels/ch08953/',
    'http://gzw.shandong.gov.cn/channels/ch08955/',
    'http://gzw.shandong.gov.cn/channels/ch08684/',
    'http://gzw.shandong.gov.cn/channels/ch06128/',
    'http://gzw.shandong.gov.cn/channels/ch06092/',
    'http://gzw.shandong.gov.cn/channels/ch06124/',
    'http://gzw.shandong.gov.cn/channels/ch06100/',
    'http://gzw.shandong.gov.cn/channels/ch06102/',
    'http://gzw.shandong.gov.cn/channels/ch00039/',
]

class XPathGzwShandongGovCnSpider(scrapy.Spider):
    name = '078_gzw_shandong_gov_cn'
    site_id = 'gzw.shandong.gov.cn'
    site_name = '山东省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '山东省国有资产监督管理委员会'
    source_name = '山东省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'http://gzw.shandong.gov.cn/'
    allowed_domains = ['shandong.gov.cn']
    entry_url = 'http://gzw.shandong.gov.cn/'

    # 新闻 / 公告 / 动态 / 要闻 / 政策类频道（导航、办事服务、专题广告不收录）。
    section_urls = [
        'http://gzw.shandong.gov.cn/channels/ch00041/',  # 新闻中心
        'http://gzw.shandong.gov.cn/channels/ch00021/',  # 通知公告
        'http://gzw.shandong.gov.cn/channels/ch00047/',  # 时政新闻
        'http://gzw.shandong.gov.cn/channels/ch00043/',  # 国资要闻
        'http://gzw.shandong.gov.cn/channels/ch00045/',  # 市县国资
        'http://gzw.shandong.gov.cn/channels/ch00049/',  # 国企动态
        'http://gzw.shandong.gov.cn/channels/ch00282/',  # 国企党建
        'http://gzw.shandong.gov.cn/channels/ch03850/',  # 社会责任
        'http://gzw.shandong.gov.cn/channels/ch04565/',  # 媒体视角
        'http://gzw.shandong.gov.cn/channels/ch04567/',  # 青春国资
        'http://gzw.shandong.gov.cn/channels/ch00223/',  # 招聘专栏
        'http://gzw.shandong.gov.cn/channels/ch00081/',  # 图片新闻
        'http://gzw.shandong.gov.cn/channels/ch08093/',  # 政务公开
        'http://gzw.shandong.gov.cn/channels/ch00028/',  # 政府信息公开
        'http://gzw.shandong.gov.cn/channels/ch00226/',  # 驻委纪检监察组
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['shandong.gov.cn', '*.shandong.gov.cn'],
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

    # 每个栏目的分块页上限（站点每块约 1000 条，200 块足够覆盖全站）。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self.stats = {
            "section_requests": 0,
            "section_pages": 0,
            "article_requests": 0,
            "items": 0,
            "dropped_short": 0,
            "dropped_no_content": 0,
            "empty_list_pages": 0,
            "list_errors": 0,
            "detail_errors": 0,
            "request_errors": 0,
            "pages_truncated": 0,
        }

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            cleaned = _clean_url(url)
            if not cleaned:
                continue
            section_base = self._section_base(cleaned)
            section_key = _dedup_key(section_base)
            if section_key in self._seen_sections:
                continue
            self._seen_sections.add(section_key)
            self.stats["section_requests"] += 1
            yield scrapy.Request(
                cleaned,
                callback=self.parse,
                errback=self._on_request_error,
                meta={
                    "kind": "section",
                    "section": section_key,
                    "section_base": section_base,
                    "page_index": 1,
                },
            )

    def parse(self, response):
        try:
            yield from self._parse_list(response)
        except Exception:
            self.stats["list_errors"] += 1
            self.logger.exception("list page parse failed: %s", response.url)

    def _parse_list(self, response):
        section_base = response.meta.get("section_base") or self._section_base(response.url)
        section_key = response.meta.get("section") or _dedup_key(section_base)
        page_index = int(response.meta.get("page_index") or 1)
        self.stats["section_pages"] += 1

        anchors = response.xpath(LIST_ITEM_XPATH)
        used_fallback = False
        if not anchors:
            anchors = response.xpath(LIST_FALLBACK_XPATH)
            used_fallback = bool(anchors)
        if not anchors:
            self.stats["empty_list_pages"] += 1
            self.logger.warning("no article links on list page: %s", response.url)

        followed = 0
        for anchor in anchors:
            href = _clean(anchor.xpath("@href").get())
            if not href:
                continue
            url = _clean_url(urljoin(response.url, href))
            if not url or not self._is_site_url(url) or not self._is_article(url):
                continue
            key = _dedup_key(url)
            if key in self._seen_articles:
                continue
            self._seen_articles.add(key)
            title = _clean(anchor.xpath("@title").get()) or _node_text(anchor)
            self.stats["article_requests"] += 1
            followed += 1
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self._on_request_error,
                meta={
                    "kind": "detail",
                    "list_title": title,
                    "section": section_key,
                },
            )

        self.logger.info(
            "list page %s (page=%d): anchors=%d followed=%d fallback=%s",
            response.url,
            page_index,
            len(anchors),
            followed,
            used_fallback,
        )

        yield from self._iter_pagination_requests(response, section_key, section_base)

    def _iter_pagination_requests(self, response, section_key, section_base):
        pages = []
        for raw_index, raw_url in _PAGE_URL_RE.findall(response.text or ""):
            try:
                index = int(raw_index)
            except ValueError:
                continue
            if index <= 1:
                continue
            pages.append((index, raw_url))

        # 用页面内嵌的 totalCount/pageSize 补齐分块页 index_{n}.html；
        # 即使 pageUrl 只给出部分页码，也能覆盖到最后一页（去重后不会重复请求）。
        total_match = _TOTAL_COUNT_RE.search(response.text or "")
        size_match = _PAGE_SIZE_RE.search(response.text or "")
        if total_match and size_match:
            try:
                total = int(total_match.group(1))
                size = int(size_match.group(1))
            except ValueError:
                total, size = 0, 0
            if total > 0 and size > 0:
                page_count = math.ceil(total / size)
                known = {index for index, _ in pages}
                for index in range(2, page_count + 1):
                    if index not in known:
                        pages.append((index, f"index_{index - 1}.html"))

        for index, raw_url in sorted(pages):
            if index > self.max_pages_per_section:
                self.stats["pages_truncated"] += 1
                continue
            url = _clean_url(urljoin(section_base or response.url, raw_url))
            if not url or not self._is_site_url(url):
                continue
            key = _dedup_key(url)
            if key in self._seen_sections:
                continue
            self._seen_sections.add(key)
            self.stats["section_requests"] += 1
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self._on_request_error,
                meta={
                    "kind": "section",
                    "section": section_key,
                    "section_base": section_base,
                    "page_index": index,
                },
            )

    def parse_detail(self, response):
        try:
            item = self._build_item(response)
        except Exception:
            self.stats["detail_errors"] += 1
            self.logger.exception("detail page parse failed: %s", response.url)
            return
        if item is not None:
            self.stats["items"] += 1
            yield item

    def _build_item(self, response):
        title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
            response.meta.get("list_title")
        )
        content_node = self._extract_content_node(response)
        if content_node is None:
            self.stats["dropped_no_content"] += 1
            self.logger.warning("no content node: %s", response.url)
            return None

        content_html = _strip_boilerplate(content_node.get() or "")
        content = html_plain_text(content_html).replace(" ", " ")
        images = html_images(content_html, response.url)

        if len(content) < self.min_content_length and not images:
            self.stats["dropped_short"] += 1
            self.logger.warning(
                "content too short (%d chars), dropped: %s", len(content), response.url
            )
            return None

        content_md = html_to_markdown(content_html, response.url).replace(" ", " ")
        publish_time = self._extract_date(response)
        author = self._extract_author(response)

        return {
            "title": title[:300],
            "url": response.url,
            "content": content,
            "content_md": content_md,
            "summary": content[:400] or title[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": publish_time,
            "author": author,
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
        }

    def _extract_content_node(self, response):
        # 只使用站点已验证的正文容器，命中即用；不再用 //article 等宽泛兜底。
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        # 定向扫描“发布时间/发布日期”标签，避免命中导航或相关文章日期。
        head = response.text or ""
        match = re.search(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            head[:60000],
        )
        if match:
            return _normalize_date(match.group(1))
        return ""

    def _extract_author(self, response):
        for xpath in DETAIL_AUTHOR_XPATH:
            value = _first_text(response, (xpath,))
            if value:
                return value[:100]
        # 站点详情页没有作者字段，按契约输出空字符串，不编造。
        return ""

    def _on_request_error(self, failure):
        self.stats["request_errors"] += 1
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))

    def _section_base(self, url):
        parsed = urlparse(_clean_url(url))
        path = parsed.path or "/"
        if not path.endswith("/"):
            path = path.rsplit("/", 1)[0] + "/"
        return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))

    def _is_site_url(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "gzw.shandong.gov.cn" or host.endswith(".gzw.shandong.gov.cn")

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.search(path))

    def closed(self, reason):
        self.logger.info(
            "078_gzw_shandong_gov_cn finished reason=%s stats=%s",
            reason,
            dict(sorted(self.stats.items())),
        )
        try:
            for key, value in self.stats.items():
                self.crawler.stats.set_value(f"gzw/{key}", value)
        except Exception:
            self.logger.debug("failed to report spider stats", exc_info=True)
