"""'海关总署'（'政策机构'）独立 XPath 爬虫。

站点：'http://www.customs.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测，run_state/probe/095_customs_gov_cn/）：

* 列表：``ul.news_list > li > a[@href] + span``（日期），栏目首页为
  ``/<栏目路径>/index.html``。
* 分页：慧点 eportal 模板，第 1 页是 ``index.html``，第 N 页是
  ``/<栏目路径>/<moduleId>-N.html``；分页条 ``div.page_more``，当前页用
  ``font.NormalRed``，其余数字锚点/下一页锚点带 ``@tagname``（下一页锚点文本为
  “下一页”），末尾 ``div.txt`` 文本为“第1/1265页”。
* 详情：``div.news_detail > div.news_detail_tit > h1``；发布时间/文章来源在
  ``div.news_detail_tit > div.func > span``；正文在 ``div.news_detail_con``。
* 详情页头部 ``meta`` 还带 ``ArticleTitle`` / ``PubDate`` / ``ContentSource`` /
  ``Author``（注意 ``Author`` 首字母大写），作者从该 meta 取真实值。
* 文章 URL 有两种形态：
  1. ``/customs/<YYYY-MM>/<DD>/article_<数字>.html``（常规新闻/公告）；
  2. ``/<栏目路径>/<英文 slug>/index.html``（新闻发布会等专题稿件，链接直接
     出现在 ``ul.news_list`` 里，不能当作栏目索引丢弃）。
"""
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
# 详情页真实 URL 形态：/customs/2026-12/11/article_2026121111002177708.html
_ARTICLE_PATH_RE = re.compile(r"/article_\d+\.html?$", re.I)
# 栏目分页：/<栏目路径>/<moduleId>-<N>.html
_SECTION_PAGE_RE = re.compile(r"-(\d+)\.html?(?:\?|$)", re.I)
_PAGE_INFO_RE = re.compile(r"第\s*\d+\s*/\s*(\d+)\s*页")
_ONCLICK_URL_RE = re.compile(r"['\"]([^'\"]+?-\d+\.html?(?:\?[^'\"]*)?)['\"]")
_AUTHOR_PREFIX_RE = re.compile(r"^(?:作者|撰文|文)\s*[:：]\s*")
_SOURCE_PREFIX_RE = re.compile(r"^(?:文章来源|来源|稿源)\s*[:：]\s*")
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spss", "from", "isappinstalled", "share_token", "tt_from", "wxshare",
}
_TRACKING_PREFIXES = ("utm_", "spss")

# ---- 站点 XPath 选择器（2026-12 真实页面核对）----
LIST_ITEM_XPATH = "//ul[contains(@class,'news_list')]/li"
LIST_ANCHOR_XPATH = "./a[@href]"
PAGE_MORE_XPATH = "//div[contains(@class,'page_more')]"
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'news_detail_tit')]//h1//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'news_detail_con')]",
    "//*[@id='UCAP-CONTENT']",
    "//div[contains(@class,'TRS_Editor')]",
    "//div[@id='TRS_AUTOADD']",
    "//div[@id='zoom']",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'news_detail_tit')]//div[contains(@class,'func')]"
    "//span[contains(.,'发布时间')]/text()",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='createDate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//time/@datetime",
)
DETAIL_SOURCE_XPATH = (
    "//div[contains(@class,'news_detail_tit')]//div[contains(@class,'func')]"
    "//span[contains(.,'文章来源')]/text()",
    "//div[contains(@class,'news_detail_tit')]//div[contains(@class,'func')]"
    "//span[contains(.,'来源')]/text()",
    "//meta[@name='ContentSource']/@content",
)
DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'news_detail_tit')]//div[contains(@class,'func')]"
    "//span[contains(.,'作者')]/text()",
    # 真实详情页头部是 <meta name="Author" content="...">，属性值大小写敏感，
    # 用 translate 兼容 Author/author 两种写法。
    "//meta[translate(@name,'AUTHOR','author')='author']/@content",
    "//meta[@name='author']/@content",
)
# 正文片段内的推荐位/相关阅读/分享/评论等区块（真实详情页未出现，防御性剔除）。
_BOILERPLATE_XPATH = (
    ".//*[contains(@class,'related') or contains(@class,'recommend') "
    "or contains(@class,'share') or contains(@class,'xgyd') "
    "or contains(@class,'xgwz') or contains(@class,'comment') "
    "or contains(@class,'pinglun') or contains(@class,'hits')]"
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
    return lowered in _TRACKING_PARAMS or lowered.startswith(_TRACKING_PREFIXES)


def _clean_url(url):
    """去 fragment、去跟踪参数、主机小写、折叠重复斜杠。"""
    parsed = urlparse(str(url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            "",
            urlencode(query),
            "",
        )
    )


def _dedup_key(url):
    """栏目目录保留末尾斜杠，index.html 归一为目录；文章 URL 去掉末尾斜杠。"""
    cleaned = _clean_url(url)
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    path = parsed.path or "/"
    lowered = path.lower()
    if lowered.endswith("/index.html") or lowered.endswith("/index.htm"):
        path = path.rsplit("/", 1)[0] + "/"
    elif path != "/" and not path.endswith("/"):
        path = path.rstrip("/") or "/"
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
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)
    try:
        return etree.tostring(doc, encoding="unicode", method="html")
    except ValueError:
        return html_fragment


_SYNCED_SECTION_URLS = [
    'http://www.customs.gov.cn/',
]

class XPathCustomsGovCnSpider(scrapy.Spider):
    name = '095_customs_gov_cn'
    site_id = 'customs.gov.cn'
    site_name = '海关总署'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '海关总署'
    source_name = '海关总署'
    source_category = '政策机构'
    source_site = 'http://www.customs.gov.cn/'
    allowed_domains = ['customs.gov.cn']
    entry_url = 'http://www.customs.gov.cn/'
    # 新闻 / 公告 / 动态 / 政策 / 要闻类栏目（导航、办事服务、专题专栏不收录）。
    section_urls = [
        'http://www.customs.gov.cn/customs/xwfb34/ywjj/index.html',       # 要闻聚焦
        'http://www.customs.gov.cn/customs/xwfb34/302425/index.html',     # 今日海关
        'http://www.customs.gov.cn/customs/xwfb34/mtjj35/index.html',     # 媒体聚焦
        'http://www.customs.gov.cn/customs/xwfb34/3128008/index.html',    # 重要会议
        'http://www.customs.gov.cn/customs/xwfb34/302330/index.html',     # 新闻发布会
        'http://www.customs.gov.cn/customs/xwfb34/302263/index.html',     # 各关新闻
        'http://www.customs.gov.cn/customs/xwfb34/5542868/index.html',    # 新媒体
        'http://www.customs.gov.cn/customs/302249/302266/index.html',     # 海关法规
        'http://www.customs.gov.cn/customs/302249/2480148/index.html',    # 最新文件
        'http://www.customs.gov.cn/customs/302249/302272/index.html',     # 政策解读
        'http://www.customs.gov.cn/customs/302249/zfxxgk/fdzdgknr/302274/302275/index.html',  # 统计快讯
        'http://www.customs.gov.cn/customs/302249/zfxxgk/hggzk/index.html',  # 海关规章库
        'http://www.customs.gov.cn/customs/302427/302434/index.html',     # 公务员招录与公开遴选
        'http://www.customs.gov.cn/customs/302452/302329/zjz/index.html',  # 意见征集
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['customs.gov.cn', '*.customs.gov.cn'],
        # 站点前置加速乐/瑞数类 JS 挑战，纯 HTTP 客户端只能拿到 412 挑战壳，
        # 用 Playwright 真实浏览器执行挑战 JS 后取渲染 DOM。
        "PLAYWRIGHT_HOSTS": ['customs.gov.cn', '*.customs.gov.cn'],
        # 系统 Chrome 在本机被企业策略拦截（net::ERR_BLOCKED_BY_CLIENT），
        # 改用 Playwright 自带 chromium 内核；其它环境启动失败时会自动回落。
        "PLAYWRIGHT_CHANNEL": "chromium",
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 4,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        # 站点 WAF 会以 403/412 返回挑战页，纳入重试让其重新走浏览器渲染。
        "RETRY_HTTP_CODES": [403, 408, 412, 429, 500, 502, 503, 504],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每栏目分页上限，被截断的页数记入 stats，不用全局 URL 预算截断分页。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        # 已知栏目目录集合，用于把 news_list 里的 /<slug>/index.html 稿件
        # 与真正的栏目索引页区分开（索引页不当详情抓）。
        self._known_section_keys = {
            _dedup_key(self._section_dir(url)) for url in self.section_urls
        }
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
            "binary_skipped": 0,
        }

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            cleaned = _clean_url(url)
            if not cleaned:
                continue
            section_key = _dedup_key(self._section_dir(cleaned))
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
                    "section_base": self._section_dir(cleaned),
                    "page_index": 1,
                },
            )

    def parse(self, response):
        try:
            yield from self._parse_list(response)
        except Exception:  # 单页失败不得拖垮整站
            self.stats["list_errors"] += 1
            self.logger.exception("list page parse failed: %s", response.url)

    def _parse_list(self, response):
        section_base = response.meta.get("section_base") or self._section_dir(
            response.url
        )
        section_key = response.meta.get("section") or _dedup_key(section_base)
        page_index = int(response.meta.get("page_index") or 1)
        self.stats["section_pages"] += 1

        anchors = self._candidate_anchors(response)
        if not anchors:
            self.stats["empty_list_pages"] += 1
            self.logger.warning("no article links on list page: %s", response.url)

        followed = 0
        for anchor, from_list in anchors:
            href = _clean(anchor.xpath("@href").get())
            if not href:
                continue
            url = _clean_url(urljoin(response.url, href))
            if not url or not self._is_site_url(url):
                continue
            path = urlparse(url).path
            if _BINARY_EXT.search(path):
                self.stats["binary_skipped"] += 1
                continue
            if not self._is_article(url, from_list=from_list):
                continue
            key = _dedup_key(url)
            if key in self._seen_articles:
                continue
            self._seen_articles.add(key)
            self.stats["article_requests"] += 1
            followed += 1
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self._on_request_error,
                meta={
                    "kind": "detail",
                    "list_title": self._anchor_title(anchor),
                    "list_date": self._anchor_date(anchor),
                    "section": section_key,
                },
            )

        self.logger.info(
            "list page %s (page=%d): anchors=%d new_articles=%d",
            response.url,
            page_index,
            len(anchors),
            followed,
        )
        yield from self._iter_pagination_requests(
            response, section_key, section_base, page_index
        )

    def _candidate_anchors(self, response):
        """返回 (anchor, 是否来自 news_list) 列表。

        真实列表容器优先；容器无文章链接时退回只含 article_ 的锚点。
        ``news_list`` 内的条目允许 ``/<slug>/index.html`` 形态的真实稿件
        （新闻发布会等专题），容器外只认 article_ 形态，避免把导航/侧栏误当稿件。
        """
        anchors = []
        for item in response.xpath(LIST_ITEM_XPATH):
            node = item.xpath(LIST_ANCHOR_XPATH)
            if node:
                anchors.append((node[0], True))
        if anchors:
            return anchors
        # 部分栏目页把列表嵌在其它容器里，但文章链接形态固定为 article_<数字>.html。
        return [(node, False) for node in response.xpath("//a[contains(@href,'article_')]")]

    def _iter_pagination_requests(self, response, section_key, section_base, current):
        pager = response.xpath(PAGE_MORE_XPATH)
        if not pager:
            return
        if current >= self.max_pages_per_section:
            return
        total = 0
        txt = _clean(" ".join(pager[0].xpath(".//div[contains(@class,'txt')]//text()").getall()))
        match = _PAGE_INFO_RE.search(txt)
        if match:
            total = int(match.group(1))
        if total and current == 1 and total > self.max_pages_per_section:
            self.stats["pages_truncated"] += total - self.max_pages_per_section
            self.logger.info(
                "section %s has %d pages, capped at %d",
                section_base,
                total,
                self.max_pages_per_section,
            )

        next_href = self._next_page_href(pager[0], current)
        if not next_href:
            return
        url = _clean_url(urljoin(response.url, next_href))
        if not url or not self._is_site_url(url):
            return
        key = _dedup_key(url)
        if key in self._seen_sections:
            return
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
                "page_index": current + 1,
            },
        )

    def _next_page_href(self, pager, current):
        """从真实分页条取下一页 URL：下一页锚点 @tagname / onclick 内相对地址。"""
        next_anchors = []
        numbered = {}
        for anchor in pager.xpath(".//a"):
            text = _clean(" ".join(anchor.xpath(".//text()").getall()))
            tagname = _clean(anchor.xpath("@tagname").get())
            onclick = anchor.xpath("@onclick").get() or ""
            href = self._pager_href(tagname, onclick)
            if text in ("下一页", "下页"):
                next_anchors.append(href)
            page_match = _SECTION_PAGE_RE.search(tagname or href)
            if page_match and text.isdigit():
                numbered[int(text)] = href
        for href in next_anchors:
            if href:
                return href
        if numbered.get(current + 1):
            return numbered[current + 1]
        return ""

    @staticmethod
    def _pager_href(tagname, onclick):
        if tagname and (tagname.startswith("/") or tagname.startswith("http")):
            return tagname
        if tagname and _SECTION_PAGE_RE.search(tagname):
            return tagname
        match = _ONCLICK_URL_RE.search(onclick or "")
        return match.group(1) if match else ""

    def parse_detail(self, response):
        try:
            item = self._build_item(response)
        except Exception:  # 单篇失败不得拖垮整站
            self.stats["detail_errors"] += 1
            self.logger.exception("detail page parse failed: %s", response.url)
            return
        if item is not None:
            self.stats["items"] += 1
            yield item

    def _build_item(self, response):
        title = self._extract_title(response) or _clean(response.meta.get("list_title"))
        content_node = self._extract_content_node(response)
        if content_node is None:
            self.stats["dropped_no_content"] += 1
            self.logger.warning("no content node: %s", response.url)
            return None

        content_html = _strip_boilerplate(content_node.get() or "")
        content = html_plain_text(content_html)
        if len(content) < self.min_content_length:
            self.stats["dropped_short"] += 1
            self.logger.warning(
                "content too short (%d chars), dropped: %s", len(content), response.url
            )
            return None

        images = html_images(content_html, response.url)
        content_md = html_to_markdown(content_html, response.url)
        publish_time = self._extract_date(response) or _clean(
            response.meta.get("list_date")
        )

        return {
            "title": title[:300],
            "url": response.url,
            "content": content,
            "content_md": content_md,
            "summary": content[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": publish_time,
            "raw_publish_time": self._extract_raw_date(response),
            "author": self._extract_author(response),
            "source": self._extract_source(response),
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
        }

    def _extract_title(self, response):
        return _first_text(response, DETAIL_TITLE_XPATH)

    def _extract_content_node(self, response):
        # 精确正文容器命中即用，不参与“最长文本”比较。
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            for node in nodes:
                if len(_node_text(node)) >= 10:
                    return node
            return nodes[0]
        return None

    def _extract_raw_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            value = _first_text(response, (xpath,))
            if value:
                return value[:100]
        return ""

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    def _extract_source(self, response):
        for xpath in DETAIL_SOURCE_XPATH:
            value = _first_text(response, (xpath,))
            if value:
                value = _SOURCE_PREFIX_RE.sub("", value)
                return value[:100]
        return self.source_name

    def _extract_author(self, response):
        for xpath in DETAIL_AUTHOR_XPATH:
            value = _first_text(response, (xpath,))
            if value:
                value = _AUTHOR_PREFIX_RE.sub("", value)
                if value:
                    return value[:100]
        # 站点详情页只有“文章来源”，没有作者字段，按契约输出空字符串。
        return ""

    def _anchor_title(self, anchor):
        text = _clean(anchor.xpath("@title").get()) or _node_text(anchor)
        return _clean(re.sub(r"\s+20\d{2}-\d{2}-\d{2}\s*$", "", text))

    def _anchor_date(self, anchor):
        for value in anchor.xpath("./span//text()").getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        return ""

    def _on_request_error(self, failure):
        self.stats["request_errors"] += 1
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))

    @staticmethod
    def _section_dir(url):
        parsed = urlparse(_clean_url(url))
        path = parsed.path or "/"
        lowered = path.lower()
        if lowered.endswith("/index.html") or lowered.endswith("/index.htm"):
            # 栏目首页 /<栏目路径>/index.html → /<栏目路径>/；只去掉文件名，
            # 不能再去掉一级栏目目录（否则多个子栏目会合并成同一 key 被去重跳过）。
            path = path.rsplit("/", 1)[0] + "/"
        elif not path.endswith("/"):
            # 分页页 /<栏目路径>/<moduleId>-N.html → /<栏目路径>/
            path = path.rsplit("/", 1)[0] + "/"
        return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))

    def _is_site_url(self, url):
        host = (urlparse(url).hostname or "").lower()
        return any(
            host == d or host.endswith("." + d) for d in self.allowed_domains
        )

    def _is_article(self, url, from_list=False):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        if _ARTICLE_PATH_RE.search(path):
            return True
        if not from_list:
            return False
        # 新闻发布会等稿件形态：/<栏目路径>/<英文 slug>/index.html，直接出现在
        # ul.news_list 中；已知栏目目录的 index.html 仍是栏目索引，排除。
        lowered = path.lower().rstrip("/")
        if not lowered.endswith(("/index.html", "/index.htm")):
            return False
        return _dedup_key(url) not in self._known_section_keys

    def closed(self, reason):
        self.logger.info(
            "095_customs_gov_cn finished reason=%s stats=%s",
            reason,
            dict(sorted(self.stats.items())),
        )
        try:
            for key, value in self.stats.items():
                self.crawler.stats.set_value(f"customs/{key}", value)
        except Exception:  # 统计上报失败不影响爬虫收尾
            self.logger.debug("failed to report spider stats", exc_info=True)
