"""ipcconference.com 独立 XPath 爬虫。

站点：https://www.ipcconference.com
自包含全部抓取/解析逻辑，仅依赖 scrapy、lxml（Scrapy 自带依赖）与
app.html_markdown，不继承任何项目级通用爬虫基类。

数据源状态（2026-12-11 实测，探测记录见 run_state/probe/129_ipcconference_com/）：
- ``nslookup ipcconference.com`` 与 ``nslookup www.ipcconference.com`` 均返回
  ``Non-existent domain``；``socket.getaddrinfo`` 返回 errno 11001。
- 公网 DoH、r.jina.ai、web.archive.org 在当前网络均不可达，仓库内也没有该站点
  的 ``.tmp_*`` 快照。
- 因此没有任何真实 DOM 可以固化选择器。本文件不凭栏目名或常识编造站点专属
  XPath，只保留按优先级命中的通用容器兜底，并用 ``unverified_site`` 统计标记；
  站点恢复后应重新探测、固化选择器后再投入长期采集。

抓取策略：
- 入口为首页；栏目从首页/栏目页的 nav/header/menu 锚点显式发现并入队。
- 每个栏目显式分页：rel=next / 下一页锚点，必要时按 index_N.html 递推；单栏目
  最多 ``max_pages_per_section`` 页，截断写入 stats，不使用全局 URL 预算。
- 正文按有序容器优先级命中（不是全页取最长文本），转 Markdown 前剔除导航、
  侧栏、页脚、相关推荐、分享、评论、广告等子树。
- ``author`` 始终作为键输出；站点无作者信息时为空字符串，不编造。
"""
import json
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2}|19\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_EN_DATE_RE = re.compile(
    r"(?:(?P<d1>\d{1,2})\s+(?P<m1>[A-Za-z]{3,9})\.?,?\s+(?P<y1>\d{4}))"
    r"|(?:(?P<m2>[A-Za-z]{3,9})\.?\s+(?P<d2>\d{1,2}),?\s+(?P<y2>\d{4}))"
)
_LABELED_DATE_RE = re.compile(
    r"(?<![A-Za-z])(?:发布时间|发布日期|日期|时间|Published|Posted(?:\s+on)?|Date)\b"
    r"\s*[:：]?\s*"
    r"("
    r"(?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?"
    r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?"
    r"|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}"
    r"|\d{1,2}\s+[A-Za-z]{3,9}\.?,?\s+\d{4}"
    r")",
    re.I,
)
_INDEX_PAGE_RE = re.compile(r"^(.*/)?index(?:_(\d+))?\.(?:s?html?|php|aspx?)$", re.I)
_ARTICLE_PATH_RE = re.compile(
    r"/(?:news|press|media|blog|article|articles|announcement|announcements|"
    r"update|updates|insight|insights|story|stories|post|posts)(?:/|$)",
    re.I,
)
_ARTICLE_ID_RE = re.compile(r"(?:content|art|article|news)[_-]?\d+", re.I)
_DATE_IN_PATH_RE = re.compile(r"/(?:19|20)\d{2}[/_-]?\d{0,2}[/_-]?\d{0,2}/")
_EXCLUDE_PATH_RE = re.compile(
    r"/(?:about|contact|register|registration|login|signin|signup|sponsor|sponsors|"
    r"exhibit|exhibition|exhibitor|exhibitors|expo|agenda|schedule|session|sessions|"
    r"workshop|workshops|abstract|abstracts|submission|submissions|program|programme|"
    r"speaker|speakers|venue|hotel|travel|membership|privacy|terms|faq|"
    r"committee|committees|call-for|call_for|download|downloads)(?:/|$)",
    re.I,
)
_JUNK_TOKEN_RE = re.compile(
    r"(?:^|[\s_-])(?:nav|menu|sidebar|side-bar|footer|related|recommend|share|sharing|"
    r"comment|comments|social|advert|advertisement|ads|sponsor|sponsored|breadcrumb|"
    r"pagination|pager|copyright|toolbar|qrcode|print)(?:$|[\s_-])",
    re.I,
)
_TRACKING_PARAMS = {"spss", "spm", "from", "share_token", "shareid", "share_id"}
_DROP_TAGS = {
    "script", "style", "noscript", "nav", "aside", "footer", "header", "form",
    "button", "iframe", "svg", "canvas", "video", "audio",
}
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# 列表项容器：按优先级取第一个非空容器，避免把整站所有链接当文章。
LIST_CONTAINER_XPATH_CANDIDATES = (
    "//div[contains(@class,'news-list')]//a[@href]",
    "//ul[contains(@class,'news-list')]//a[@href]",
    "//div[contains(@class,'article-list')]//a[@href]",
    "//div[contains(@class,'list')]//a[@href]",
    "//ul[contains(@class,'list')]//a[@href]",
    "//article//a[@href]",
    "//main//a[@href]",
)

# 栏目导航容器：只从导航/菜单发现栏目，不从正文链接做全站泛爬。
SECTION_CONTAINER_XPATH_CANDIDATES = (
    "//nav//a[@href]",
    "//header//a[@href]",
    "//div[contains(@class,'menu')]//a[@href]",
    "//div[contains(@class,'nav')]//a[@href]",
    "//ul[contains(@class,'menu')]//a[@href]",
)

# 显式分页：rel=next、next 类名/文案、中文“下一页”。
NEXT_XPATH_CANDIDATES = (
    "//a[@rel='next']/@href",
    "//link[@rel='next']/@href",
    "//a[contains(@class,'next')]/@href",
    "//a[contains(normalize-space(.),'Next')]/@href",
    "//a[contains(normalize-space(.),'next')]/@href",
    "//a[contains(normalize-space(.),'下一页')]/@href",
    "//a[contains(normalize-space(.),'下页')]/@href",
)

# 详情页容器：按优先级命中即用，不是“宽泛候选里取最长文本”。
# 不使用 //main、//body 这类整页容器；仅保留有明确正文语义/命名的容器。
CONTENT_XPATH_CANDIDATES = (
    "//article[not(ancestor::aside)]",
    "//div[contains(@class,'TRS_Editor')]",
    "//div[contains(@class,'entry-content')]",
    "//div[contains(@class,'post-content')]",
    "//div[contains(@class,'article-body')]",
    "//div[contains(@class,'article-content')]",
    "//div[contains(@class,'article_content')]",
    "//div[contains(@class,'article-con')]",
    "//div[contains(@class,'news-content')]",
    "//div[contains(@class,'news_content')]",
    "//div[contains(@class,'content-body')]",
    "//div[contains(@class,'detail-content')]",
    "//div[contains(@class,'detail_con')]",
    "//div[contains(@class,'main-content')]",
    "//div[contains(@class,'page-content')]",
    "//div[@id='js_content']",
    "//div[@id='UCAP-CONTENT']",
    "//div[@id='content']",
    "//div[@id='main-content']",
    "//div[@id='content-main']",
    "//div[contains(@id,'article_content')]",
)

TITLE_META_XPATH_CANDIDATES = (
    "//meta[@property='og:title']/@content",
    "//meta[@name='twitter:title']/@content",
    "//h1//text()",
)

AUTHOR_META_XPATH_CANDIDATES = (
    "//meta[@name='author']/@content",
    "//meta[@property='article:author']/@content",
    "//meta[@name='citation_author']/@content",
)
AUTHOR_NODE_XPATH_CANDIDATES = (
    "//*[contains(@class,'author')]//text()",
    "//*[contains(@class,'byline')]//text()",
)

DATE_XPATH_CANDIDATES = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@property='dc:date']/@content",
    "//time/@datetime",
    "//time//text()",
)

_AUTHOR_PREFIX_RE = re.compile(r"^(?:作者|撰文|文|By|Author)\s*[:：]?\s*", re.I)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _normalize_url(url, base_url=""):
    """规范化 URL：补全相对路径、去 fragment、去跟踪参数、统一末尾斜杠。"""
    if not url:
        return ""
    absolute = urljoin(base_url or "", str(url).strip())
    parsed = urlparse(absolute)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    netloc = host
    if parsed.port:
        netloc = f"{host}:{parsed.port}"
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and not re.search(r"\.[A-Za-z0-9]{1,8}$", path):
        path = path.rstrip("/") or "/"
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
        ]
    )
    return urlunparse((parsed.scheme, netloc, path, "", query, ""))


def _normalize_author(value):
    text = _clean(value)
    if not text:
        return ""
    text = _AUTHOR_PREFIX_RE.sub("", text).strip()
    if not text or len(text) > 200:
        return ""
    return text


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    iso_text = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.hour or parsed.minute or parsed.second:
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
        return parsed.strftime("%Y-%m-%d")

    match = _DATE_RE.search(text)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        hour = int(match.group(4) or 0)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
        try:
            if hour or minute or second:
                return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
            return datetime(year, month, day).strftime("%Y-%m-%d")
        except ValueError:
            return ""

    english = _EN_DATE_RE.search(text)
    if english:
        if english.group("d1"):
            day = int(english.group("d1"))
            month = _MONTHS.get(english.group("m1")[:3].lower())
            year = int(english.group("y1"))
        else:
            month = _MONTHS.get(english.group("m2")[:3].lower())
            day = int(english.group("d2"))
            year = int(english.group("y2"))
        if month:
            try:
                return datetime(year, month, day).strftime("%Y-%m-%d")
            except ValueError:
                return ""
    return ""


def _tag_name(node):
    tag = node.tag
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _clean_fragment(fragment):
    """剔除导航/侧栏/页脚/推荐/分享/评论/广告等子树后返回正文 HTML。"""
    if not fragment:
        return ""
    try:
        root = lxml_html.fragment_fromstring(fragment, create_parent="div")
    except (etree.ParserError, ValueError):
        return fragment
    drop_nodes = []
    for node in root.iter():
        if _tag_name(node) in _DROP_TAGS:
            drop_nodes.append(node)
            continue
        tokens = f"{node.get('class', '')} {node.get('id', '')}".strip()
        if tokens and _JUNK_TOKEN_RE.search(tokens):
            drop_nodes.append(node)
    for node in drop_nodes:
        if node.getparent() is not None:
            node.drop_tree()
    # 序列化整个容器，保留 root.text（容器自身的直接文本），避免丢失首段正文。
    return lxml_html.tostring(root, encoding="unicode")


def _fragment_text(fragment):
    if not fragment:
        return ""
    try:
        root = lxml_html.fragment_fromstring(fragment, create_parent="div")
    except (etree.ParserError, ValueError):
        return _clean(fragment)
    parts = root.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    )
    return _clean(" ".join(parts))


def _jsonld_objects(response):
    """解析页面 JSON-LD，返回所有 dict 节点（含 @graph）。"""
    objects = []
    for raw in response.xpath("//script[contains(@type,'ld+json')]/text()").getall():
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                objects.append(item)
                graph = item.get("@graph")
                if isinstance(graph, list):
                    stack.extend(graph)
            elif isinstance(item, list):
                stack.extend(item)
    return objects


def _jsonld_value(objects, *keys):
    for obj in objects:
        for key in keys:
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return _clean(value)
            if isinstance(value, dict):
                name = value.get("name") or value.get("@id")
                if isinstance(name, str) and name.strip():
                    return _clean(name)
            if isinstance(value, list):
                names = [
                    item.get("name") if isinstance(item, dict) else item
                    for item in value
                ]
                joined = ", ".join(_clean(name) for name in names if _clean(name))
                if joined:
                    return joined
    return ""


def _infer_next_index_page(url, inferred_count, max_inferred):
    """无显式 next 链接时，按 index_N.html 递推下一页；有上限防死链。"""
    if inferred_count >= max_inferred:
        return ""
    parsed = urlparse(url)
    if parsed.query:
        return ""
    match = _INDEX_PAGE_RE.match(parsed.path)
    if not match:
        return ""
    prefix = match.group(1) or "/"
    next_index = int(match.group(2) or 0) + 1
    extension = parsed.path.rsplit(".", 1)[-1]
    next_path = f"{prefix}index_{next_index}.{extension}"
    return urlunparse((parsed.scheme, parsed.netloc, next_path, "", "", ""))


_SYNCED_SECTION_URLS = [
    'https://www.ipceyyc.com/media/news/',
]

class XPathIpcconferenceComSpider(scrapy.Spider):
    name = '129_ipcconference_com'
    site_id = 'ipcconference.com'
    site_name = '国际管道会议'
    site_type = 'robot'
    language = 'en'
    source_title = 'ipcconference.com'
    source_name = 'ipcconference.com'
    source_category = '机器人'
    source_site = 'https://www.ipceyyc.com/'
    allowed_domains = ['ipceyyc.com']
    entry_url = 'https://www.ipceyyc.com/'
    # 仅保留已确认的入口；栏目在运行时从首页导航显式发现，不编造栏目 URL。
    section_urls = ['https://www.ipceyyc.com/media/news/']
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['ipceyyc.com', '*.ipceyyc.com'],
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

    # 以下配置均在本文件内被实际消费。
    max_pages_per_section = 200
    max_inferred_pages = 20
    max_sections = 60
    min_content_length = 80
    unverified_site = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_lists = set()
        self._seen_details = set()

    async def start(self):
        if self.unverified_site:
            self._stat("unverified_site")
            self.logger.warning(
                "ipcconference.com 当前 DNS 不可达（NXDOMAIN），本脚本选择器为通用兜底，"
                "未基于真实 DOM 验证，请勿据此判断站点结构。"
            )
        for url in self.start_urls:
            normalized = _normalize_url(url) or url
            section_key = self._section_key(normalized)
            self._seen_sections.add(section_key)
            self._seen_lists.add(self._page_key(normalized))
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self._on_list_error,
                dont_filter=True,
                meta={"page": 0, "section": section_key, "inferred": 0},
            )

    def parse(self, response):
        try:
            yield from self._parse_list(response)
        except Exception:
            self._stat("list_errors")
            self.logger.exception("列表页解析失败: %s", response.url)

    def _parse_list(self, response):
        self._stat("list_pages")
        page = int(response.meta.get("page", 0) or 0)
        section = response.meta.get("section") or self._section_key(response.url)

        found_details = 0
        for href, title in self._iter_list_anchors(response):
            url = _normalize_url(href, response.url)
            if not url or not self._same_host(url) or not self._is_article(url):
                continue
            if url in self._seen_details:
                continue
            self._seen_details.add(url)
            self._stat("details_seen")
            found_details += 1
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self._on_detail_error,
                dont_filter=True,
                meta={"list_title": title, "section": section},
            )

        if page == 0:
            yield from self._discover_sections(response)
        yield from self._next_page_requests(
            response, page, section, found_details, int(response.meta.get("inferred", 0) or 0)
        )

    def _iter_list_anchors(self, response):
        for xpath in LIST_CONTAINER_XPATH_CANDIDATES:
            anchors = response.xpath(xpath)
            if not anchors:
                continue
            for anchor in anchors:
                href = _clean(anchor.xpath("@href").get())
                title = _node_text(anchor)
                if href and title:
                    yield href, title
            return

    def _discover_sections(self, response):
        # 合并 nav/header/menu 多个候选容器，按 URL 去重，避免只取到第一个导航块而漏栏目。
        seen_on_page = set()
        for xpath in SECTION_CONTAINER_XPATH_CANDIDATES:
            for anchor in response.xpath(xpath):
                href = _clean(anchor.xpath("@href").get())
                title = _node_text(anchor)
                url = _normalize_url(href, response.url)
                if not url or not self._same_host(url) or url in seen_on_page:
                    continue
                seen_on_page.add(url)
                if self._is_article(url):
                    if url in self._seen_details:
                        continue
                    self._seen_details.add(url)
                    self._stat("details_seen")
                    yield scrapy.Request(
                        url,
                        callback=self.parse_detail,
                        errback=self._on_detail_error,
                        dont_filter=True,
                        meta={"list_title": title, "section": self._section_key(response.url)},
                    )
                    continue
                path = urlparse(url).path
                if _BINARY_EXT.search(path) or _EXCLUDE_PATH_RE.search(path):
                    continue
                key = self._section_key(url)
                if key in self._seen_sections:
                    continue
                if len(self._seen_sections) >= self.max_sections:
                    self._stat("section_limit_reached")
                    self.logger.warning(
                        "已达到栏目数量上限 %s，未入队: %s", self.max_sections, url
                    )
                    return
                self._seen_sections.add(key)
                self._seen_lists.add(self._page_key(url))
                self._stat("sections_discovered")
                yield scrapy.Request(
                    url,
                    callback=self.parse,
                    errback=self._on_list_error,
                    dont_filter=True,
                    meta={"page": 0, "section": key, "inferred": 0},
                )

    def _next_page_requests(self, response, page, section, found_details, inferred_count):
        if page + 1 >= self.max_pages_per_section:
            self._stat("truncated_sections")
            self.logger.warning(
                "栏目分页达到上限 %s 页，剩余页未抓取: %s",
                self.max_pages_per_section,
                response.url,
            )
            return

        next_url = ""
        for xpath in NEXT_XPATH_CANDIDATES:
            for href in response.xpath(xpath).getall():
                candidate = _normalize_url(href, response.url)
                if candidate and self._same_host(candidate) and candidate != response.url:
                    next_url = candidate
                    break
            if next_url:
                break

        next_inferred = inferred_count
        if not next_url and found_details:
            next_url = _infer_next_index_page(
                response.url, inferred_count, self.max_inferred_pages
            )
            if next_url:
                next_inferred = inferred_count + 1

        if not next_url:
            return
        key = self._page_key(next_url)
        if key in self._seen_lists:
            return
        self._seen_lists.add(key)
        yield scrapy.Request(
            next_url,
            callback=self.parse,
            errback=self._on_list_error,
            dont_filter=True,
            meta={"page": page + 1, "section": section, "inferred": next_inferred},
        )

    def parse_detail(self, response):
        try:
            item = self._build_item(response)
        except Exception:
            self._stat("detail_errors")
            self.logger.exception("详情页解析失败: %s", response.url)
            return
        if item is not None:
            yield item

    def _build_item(self, response):
        self._stat("detail_pages")
        objects = _jsonld_objects(response)
        title = self._extract_title(response, objects)
        author = self._extract_author(response, objects)
        publish_time = self._extract_date(response, objects)
        if not title:
            self._stat("missing_title")
        if not author:
            self._stat("missing_author")
        if not publish_time:
            self._stat("missing_publish_time")
        fragment, text = self._extract_content(response)
        if len(text) < self.min_content_length:
            self._stat("dropped_short")
            self.logger.warning("正文过短（%s 字符），丢弃: %s", len(text), response.url)
            return None
        markdown = html_to_markdown(fragment, response.url).strip()
        if not markdown:
            self._stat("empty_markdown")
            markdown = text
        images = html_images(fragment, response.url)
        url = _normalize_url(response.url) or response.url
        return {
            "title": title[:300],
            "url": url,
            "content": text,
            "content_md": markdown,
            "summary": text[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": publish_time,
            "author": author,
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": (urlparse(url).hostname or "").lower().removeprefix("www."),
        }

    def _extract_title(self, response, objects):
        for xpath in TITLE_META_XPATH_CANDIDATES:
            for value in response.xpath(xpath).getall():
                title = _clean(value)
                if title:
                    return title
        title = _jsonld_value(objects, "headline")
        if title:
            return title
        return _clean(response.meta.get("list_title"))

    def _extract_author(self, response, objects):
        for xpath in AUTHOR_META_XPATH_CANDIDATES:
            for value in response.xpath(xpath).getall():
                author = _normalize_author(value)
                if author:
                    return author
        author = _normalize_author(_jsonld_value(objects, "author", "creator"))
        if author:
            return author
        for xpath in AUTHOR_NODE_XPATH_CANDIDATES:
            for value in response.xpath(xpath).getall():
                author = _normalize_author(value)
                if author:
                    return author
        return ""

    def _extract_date(self, response, objects):
        for xpath in DATE_XPATH_CANDIDATES:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        normalized = _normalize_date(
            _jsonld_value(objects, "datePublished", "dateCreated", "dateModified")
        )
        if normalized:
            return normalized
        for match in _LABELED_DATE_RE.finditer(response.text[:50000]):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return ""

    def _extract_content(self, response):
        for xpath in CONTENT_XPATH_CANDIDATES:
            for node in response.xpath(xpath):
                fragment = _clean_fragment(node.get() or "")
                text = _fragment_text(fragment)
                if len(text) >= self.min_content_length:
                    return fragment, text
        # 无命中只记录统计，不回退 //body 整页文本（会混入导航/侧栏/推荐）。
        self._stat("content_container_missing")
        return "", ""

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.lower().removeprefix("www.")
            or host.endswith("." + domain.lower().removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path) or _EXCLUDE_PATH_RE.search(path):
            return False
        if _INDEX_PAGE_RE.match(path):
            return False
        # 栏目根路径（/news、/press 等）本身是列表页，不是文章。
        if re.fullmatch(
            r"/(?:news|press|media|blog|article|articles|announcement|announcements|"
            r"update|updates|insight|insights|story|stories|post|posts)/?",
            path,
            re.I,
        ):
            return False
        if _ARTICLE_PATH_RE.search(path) or _ARTICLE_ID_RE.search(path):
            return True
        if _DATE_IN_PATH_RE.search(path):
            return True
        return bool(
            re.search(r"\.(?:s?html?|php|aspx?)$", path, re.I)
            and re.search(r"(?:^|/)\d{3,}(?:[_-]\d+)*\.(?:s?html?|php|aspx?)$", path, re.I)
        )

    @staticmethod
    def _section_key(url):
        parsed = urlparse(url)
        path = re.sub(r"/{2,}", "/", parsed.path or "/").rstrip("/") or "/"
        return f"{(parsed.hostname or '').lower()}{path}"

    @staticmethod
    def _page_key(url):
        parsed = urlparse(url)
        return urlunparse(
            ("", (parsed.hostname or "").lower(), parsed.path or "/", "", parsed.query, "")
        )

    def _on_list_error(self, failure):
        self._stat("list_errors")
        self.logger.warning("列表页请求失败: %s (%s)", failure.request.url, failure.value)

    def _on_detail_error(self, failure):
        self._stat("detail_errors")
        self.logger.warning("详情页请求失败: %s (%s)", failure.request.url, failure.value)

    def _stat(self, key, value=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(f"129_ipcconference_com/{key}", value)
