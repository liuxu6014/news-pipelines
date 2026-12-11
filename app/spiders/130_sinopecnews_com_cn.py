"""中国石化新闻网（sinopecnews.com.cn）独立 XPath 爬虫。

站点：http://www.sinopecnews.com.cn
自包含全部抓取/解析逻辑，只依赖 scrapy 与 app.html_markdown，不继承任何项目级
通用爬虫基类。所有页面解析均使用 ``response.xpath(...)``，不使用 CSS 选择器。

真实结构（2026-12 探测，样本见 run_state/probe/130_sinopecnews_com_cn/）：

- 栏目列表：``/xnews/node_<id>.html``，条目为 ``//li[contains(@class,'list-item')]``，
  标题 ``.//h1/a/text()``，链接 ``.//h1/a/@href``，日期 ``.//span[@class='date']``。
- 分页：``<ul class='pages' pages='10' current='1'>``，第 N 页为
  ``/xnews/node_<id>_N.html``，末尾带 ``li.page-next``。本脚本按 pages/current
  显式拼出下一页，每栏目设安全上限并记录截断页数。
- 详情：``/xnews/content/YYYY-MM/DD/content_<id>.html``，标题
  ``//div[contains(@class,'cont-title')]//h1[contains(@class,'title')]``，
  来源 ``span.source``，时间 ``span.time``，正文 ``div.contreal``；
  作者与精确日期在 ``<!--enpproperty ...-->`` 注释的 ``<author>``/``<date>`` 中。
- HTTPS 在该站探测时超时不可用，因此入口与 source_site 保持可访问的 http。
"""
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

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
_ARTICLE_PATH_RE = re.compile(r"^/(?:xnews|zhuanti)/content/(?:[^/]+/)*content_\d+\.html$")
_LIST_PAGE_RE = re.compile(r"^(?P<base>/xnews/node_\d+)(?:_\d+)?\.html$")
_TRACKING_KEYS = {"spss", "spm", "share", "share_token", "wxshare", "from"}
_TRACKING_PREFIXES = ("utm_", "spss")
# 详情页正文常见开头：“本报讯 记者张三 李四报道：...”，仅在站点元数据无作者时兜底。
_BYLINE_RE = re.compile(
    r"^[^。]{0,40}?记者\s*"
    r"([一-龥A-Za-z·]{1,6}(?:\s+[一-龥A-Za-z·]{1,6}){0,4})"
    r"\s*(?:报道|摄影|摄)"
)

# 栏目（真实首页枚举，均为可访问 200 的新闻/动态/观察类 node 页）。
SECTION_NAMES = {
    "http://www.sinopecnews.com.cn/xnews/node_61036.html": "头条",
    "http://www.sinopecnews.com.cn/xnews/node_61039.html": "热点关注",
    "http://www.sinopecnews.com.cn/xnews/node_61040.html": "高层动态",
    "http://www.sinopecnews.com.cn/xnews/node_61043.html": "企业动态",
    "http://www.sinopecnews.com.cn/xnews/node_60990.html": "党建政工",
    "http://www.sinopecnews.com.cn/xnews/node_200429.html": "科技人力",
    "http://www.sinopecnews.com.cn/xnews/node_200441.html": "热点聚焦",
    "http://www.sinopecnews.com.cn/xnews/node_200438.html": "供应保障",
    "http://www.sinopecnews.com.cn/xnews/node_200439.html": "装备工程",
    "http://www.sinopecnews.com.cn/xnews/node_200440.html": "新能源",
    "http://www.sinopecnews.com.cn/xnews/node_200444.html": "观察分析",
    "http://www.sinopecnews.com.cn/xnews/node_200435.html": "产销竞合",
    "http://www.sinopecnews.com.cn/xnews/node_200436.html": "综合服务",
    "http://www.sinopecnews.com.cn/xnews/node_200437.html": "品牌看台",
    "http://www.sinopecnews.com.cn/xnews/node_200443.html": "热点透视",
    "http://www.sinopecnews.com.cn/xnews/node_200432.html": "他山之石",
    "http://www.sinopecnews.com.cn/xnews/node_200433.html": "国际博览",
    "http://www.sinopecnews.com.cn/xnews/node_200434.html": "境外经营",
    "http://www.sinopecnews.com.cn/xnews/node_200430.html": "管理法治",
    "http://www.sinopecnews.com.cn/xnews/node_200431.html": "文化生活",
    "http://www.sinopecnews.com.cn/xnews/node_74016.html": "编读往来",
    "http://www.sinopecnews.com.cn/xnews/node_200420.html": "融媒作品",
}

LIST_ITEM_XPATH = "//li[contains(@class,'list-item')]"
LIST_LINK_XPATH = ".//h1/a/@href"
LIST_TITLE_XPATH = ".//h1/a//text()"
LIST_DATE_XPATH = ".//span[contains(@class,'date')]//text()"
PAGES_UL_XPATH = "//ul[contains(@class,'pages')]"

DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'cont-title')]//h1[contains(@class,'title')]//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = "//div[contains(@class,'contreal')]"
# contreal 命中即用；仅在整页缺失时才尝试的站点级兜底，不做“最长文本”比较，
# 也不使用宽泛的 //main、//article 等整页容器。
DETAIL_CONTENT_FALLBACK_XPATH = ("//div[@id='content']",)
DETAIL_SOURCE_XPATH = (
    "//div[contains(@class,'cont-title')]//span[contains(@class,'source')]//text()",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'cont-title')]//span[contains(@class,'time')]//text()",
)
DETAIL_META_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//time/@datetime",
)
DETAIL_AUTHOR_META_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@property='article:author']/@content",
)

# 正文片段中需要剔除的区块（只按标签/class/id，XPath）。
FRAGMENT_NOISE_XPATH = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//form",
    ".//aside",
    ".//nav",
    ".//footer",
    ".//comment()",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@id,'related')]",
    ".//*[contains(@id,'sidebar')]",
)

MIN_CONTENT_LEN = 80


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


def _normalize_url(url):
    """去 fragment、去跟踪参数、统一主机名与末尾斜杠，用于去重。"""
    parts = urlsplit(url)
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query_pairs), "")
    )


def _is_tracking_param(key):
    lowered = (key or "").lower()
    return lowered.startswith(_TRACKING_PREFIXES) or lowered in _TRACKING_KEYS


def _drop_node(node):
    """安全删除 lxml 节点（并把 tail 文本还给前一个节点）。"""
    root = getattr(node, "root", None)
    if root is None:
        return
    parent = root.getparent()
    if parent is None:
        return
    tail = root.tail
    if tail:
        previous = root.getprevious()
        if previous is not None:
            previous.tail = (previous.tail or "") + tail
        else:
            parent.text = (parent.text or "") + tail
    parent.remove(root)


def _clean_fragment(html_fragment):
    """剔除正文片段中的脚本、导航、侧栏、推荐位、评论等噪声。"""
    if not html_fragment:
        return ""
    selector = scrapy.Selector(text=html_fragment)
    for xpath in FRAGMENT_NOISE_XPATH:
        for node in selector.xpath(xpath):
            _drop_node(node)
    roots = selector.xpath("/*")
    return roots[0].get() if roots else ""


_SYNCED_SECTION_URLS = [
    'http://www.sinopecnews.com.cn',
    'http://www.sinopecnews.com.cn/xnews/node_200421.html',
    'http://www.sinopecnews.com.cn/xnews/node_200470.html',
    'http://www.sinopecnews.com.cn/zhuanti/node_200488.html',
    'http://www.sinopecnews.com.cn/zhuanti/node_201298.html',
    'http://www.sinopecnews.com.cn/zhuanti/node_201023.html',
]

class XPathSinopecnewsComCnSpider(scrapy.Spider):
    name = "130_sinopecnews_com_cn"
    site_id = "sinopecnews.com.cn"
    site_name = "中国石化新闻网"
    site_type = "news"
    language = "zh-CN"
    source_title = "中国石化新闻网"
    source_name = "中国石化新闻网"
    source_category = "石油化工"
    source_site = "http://www.sinopecnews.com.cn"
    allowed_domains = ["sinopecnews.com.cn"]
    entry_url = "http://www.sinopecnews.com.cn"
    section_urls = list(SECTION_NAMES)
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["sinopecnews.com.cn", "*.sinopecnews.com.cn"],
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

    # 每栏目分页安全上限（不与其它栏目共享全局 URL 预算）。
    max_pages_per_section = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_lists = set()
        self._seen_articles = set()
        self._truncated_sections = set()

    async def start(self):
        for url in self.start_urls:
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                meta={"section": SECTION_NAMES.get(url, self.source_category), "page": 1},
            )

    def parse_list(self, response):
        try:
            if not self._is_html(response):
                self._inc("skipped_non_html_lists")
                return
            list_key = _normalize_url(response.url)
            if list_key in self._seen_lists:
                return
            self._seen_lists.add(list_key)
            self._inc("list_pages")

            section = _clean(response.meta.get("section")) or self._section_from_title(response)
            section = section or self.source_category

            for href, title, list_date in self._iter_list_items(response):
                article_url = urljoin(response.url, href)
                if not self._same_host(article_url):
                    continue
                if _BINARY_EXT.search(urlsplit(article_url).path):
                    continue
                if not self._is_article_url(article_url):
                    continue
                article_key = _normalize_url(article_url)
                if article_key in self._seen_articles:
                    continue
                self._seen_articles.add(article_key)
                self._inc("list_items")
                yield scrapy.Request(
                    article_key,
                    callback=self.parse_detail,
                    errback=self._on_detail_error,
                    meta={
                        "section": section,
                        "list_title": title,
                        "list_date": list_date,
                    },
                )

            yield from self._next_page_requests(response, section)
        except Exception as exc:  # 单页失败不得中断整站
            self._inc("list_errors")
            self.logger.exception("栏目列表解析失败: %s (%s)", response.url, exc)

    def parse_detail(self, response):
        try:
            if not self._is_html(response):
                self._inc("skipped_non_html_details")
                return
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            content_node = self._content_node(response)
            if content_node is None:
                self._inc("detail_no_content")
                self.logger.warning("未命中正文容器: %s", response.url)
                return

            cleaned_html = _clean_fragment(content_node.get() or "")
            content = _node_text(scrapy.Selector(text=cleaned_html)) if cleaned_html else ""
            if len(content) < MIN_CONTENT_LEN:
                self._inc("dropped_short_content")
                self.logger.warning(
                    "正文过短(%s< %s)，已丢弃: %s", len(content), MIN_CONTENT_LEN, response.url
                )
                return

            content_md = html_to_markdown(cleaned_html, response.url)
            if not content_md:
                self._inc("dropped_empty_markdown")
                self.logger.warning("Markdown 为空，已丢弃: %s", response.url)
                return

            images = html_images(cleaned_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            section = _clean(response.meta.get("section")) or self.source_category
            source = self._extract_source(response)

            self._inc("detail_items")
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": self._extract_author(response, content),
                "source": source or self.source_name,
                "source_category": section,
                "source_site": self.source_site,
                "domain": (urlsplit(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:  # 单篇失败不得中断整站
            self._inc("detail_errors")
            self.logger.exception("详情页解析失败: %s (%s)", response.url, exc)

    def _on_detail_error(self, failure):
        self._inc("detail_errors")
        self.logger.warning("详情页请求失败: %s", failure.request.url)

    def _iter_list_items(self, response):
        for item in response.xpath(LIST_ITEM_XPATH):
            href = (item.xpath(LIST_LINK_XPATH).get() or "").strip()
            title = _clean(" ".join(item.xpath(LIST_TITLE_XPATH).getall()))
            list_date = _clean(" ".join(item.xpath(LIST_DATE_XPATH).getall()))
            if href and title:
                yield href, title, list_date

    def _next_page_requests(self, response, section):
        pages_ul = response.xpath(PAGES_UL_XPATH)
        if not pages_ul:
            return
        total_raw = pages_ul[0].xpath("./@pages").get()
        current_raw = pages_ul[0].xpath("./@current").get()
        total = int(total_raw) if str(total_raw or "").isdigit() else 0
        current = int(current_raw) if str(current_raw or "").isdigit() else 1
        next_page = current + 1

        if total and next_page > total:
            return
        if next_page > self.max_pages_per_section:
            if section not in self._truncated_sections:
                self._truncated_sections.add(section)
                self._inc("truncated_sections")
                self.logger.warning(
                    "栏目分页达到上限 %s 页，剩余页未抓取: %s", self.max_pages_per_section, section
                )
            if total:
                self._inc("truncated_pages", max(0, total - current))
            return

        next_url = self._list_page_url(response.url, next_page)
        if not next_url:
            return
        next_key = _normalize_url(next_url)
        if next_key in self._seen_lists:
            return
        yield scrapy.Request(
            next_url,
            callback=self.parse_list,
            meta={"section": section, "page": next_page},
        )

    def _list_page_url(self, url, page):
        parts = urlsplit(url)
        match = _LIST_PAGE_RE.match(parts.path)
        if not match:
            return ""
        path = f"{match.group('base')}_{page}.html"
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))

    def _content_node(self, response):
        nodes = response.xpath(DETAIL_CONTENT_XPATH)
        if nodes:
            return nodes[0]
        for xpath in DETAIL_CONTENT_FALLBACK_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    def _extract_author(self, response, content=""):
        comment = response.xpath("//comment()[contains(., 'enpproperty')]").get() or ""
        match = re.search(r"<author>(.*?)</author>", comment, re.S | re.I)
        if match:
            author = _clean(re.sub(r"<[^>]+>", " ", match.group(1)))
            if author:
                return author
        author = _first_text(response, DETAIL_AUTHOR_META_XPATH)
        if author:
            return author
        byline = _BYLINE_RE.search(content[:200])
        return _clean(byline.group(1)) if byline else ""

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        comment = response.xpath("//comment()[contains(., 'enpproperty')]").get() or ""
        match = re.search(r"<date>(.*?)</date>", comment, re.S | re.I)
        if match:
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        for xpath in DETAIL_META_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    def _extract_source(self, response):
        parts = []
        for xpath in DETAIL_SOURCE_XPATH:
            parts.extend(response.xpath(xpath).getall())
        raw = _clean(" ".join(parts))
        match = re.match(r"来源\s*[:：]\s*(.*)", raw)
        return _clean(match.group(1)) if match else raw

    def _section_from_title(self, response):
        raw = _clean(" ".join(response.xpath("//title/text()").getall()))
        if " - " in raw:
            raw = raw.split(" - ", 1)[0]
        raw = raw.replace("- 中国石化新闻网", "")
        return _clean(raw)

    def _same_host(self, url):
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _is_article_url(self, url):
        path = urlsplit(url).path
        return bool(_ARTICLE_PATH_RE.match(path))

    def _is_html(self, response):
        content_type = (response.headers.get(b"Content-Type") or b"").decode("latin-1").lower()
        return not content_type or "html" in content_type or "xml" in content_type

    def _inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None) if self.crawler else None
        if stats is not None:
            stats.inc_value(f"spider_{key}", count=count, spider=self.name)
