"""m.energytrend.cn（集邦新能源网移动站）独立 XPath 爬虫。

站点：https://m.energytrend.cn
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown，直接继承
``scrapy.Spider``，不继承任何项目级通用爬虫基类；所有解析均使用 XPath。

真实结构（2026-12 实测）：
- 导航栏目：/news/ 产业资讯、/research/ 分析评论、/pricequotes/ 价格趋势、
  /interview/ 产业访谈、/event/ 展览会议、/features/ 专题报道。
- 列表页：``div.cyzx_main`` 为一条，标题在 ``span.title a``，时间在
  ``span.sort_right``；分页为 ``/xxx/list-N.html``，页尾 "下一页" 链接。
- 详情页：``div.cyzx_zw_main`` 下 ``span.title.text_title`` 为标题，
  ``div.timem`` 为日期，其余直接子节点为正文段落。
- 详情页无作者字段，author 统一输出空字符串，不编造。
"""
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

# 站点真实文章路径：/<section>/YYYYMMDD-NNNNNN.html
_ARTICLE_PATH_RE = re.compile(
    r"^/(?:news|research|pricequotes|interview|event|features)/\d{8}-\d+\.html$"
)

# 跟踪参数（入队前剔除）
_TRACKING_PARAMS = {
    "spss",
    "spm",
    "from",
    "source",
    "share",
    "ref",
    "referer",
    "_t",
    "timestamp",
}
_TRACKING_PREFIXES = ("utm_",)

# ---- 列表页 XPath ----
LIST_ITEM_XPATH = "//div[contains(@class,'cyzx_main')]"
LIST_LINK_XPATH = ".//span[contains(@class,'title')]/a"
LIST_TIME_XPATH = ".//span[contains(@class,'sort_right')]/text()"
NEXT_PAGE_XPATH = (
    "//div[contains(@class,'page')]//a[contains(normalize-space(string(.)), '下一页')]/@href"
)

# ---- 详情页 XPath（站点专属）----
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'cyzx_zw_main')]/span[contains(@class,'title')]//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'cyzx_zw_main')]/"
    "*[not(self::span) and not(self::div[contains(@class,'timem')])]"
)
DETAIL_CONTENT_FALLBACK_XPATH = "//div[contains(@class,'cyzx_zw_main')]/p"
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'cyzx_zw_main')]/div[contains(@class,'timem')]//text()",
)
DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
    "//time//text()",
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


def _nodes_text(nodes):
    parts = [_node_text(node) for node in nodes]
    return _clean(" ".join(part for part in parts if part))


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


def _normalize_url(base_url, href):
    """urljoin + 去 fragment/跟踪参数 + 目录末尾斜杠规范化。"""
    href = (href or "").strip()
    if not href:
        return ""
    url = urljoin(base_url or "", href)
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered in _TRACKING_PARAMS or lowered.startswith(_TRACKING_PREFIXES):
            continue
        query.append((key, value))
    path = parsed.path or "/"
    if path != "/":
        last = path.rsplit("/", 1)[-1]
        if "." not in last:
            # 栏目/列表目录统一保留末尾斜杠
            path = path.rstrip("/") + "/"
    return urlunparse(
        (parsed.scheme.lower(), parsed.netloc.lower(), path, "", urlencode(query), "")
    )


_SYNCED_SECTION_URLS = [
    'https://m.energytrend.cn/miservice/',
    'https://m.energytrend.cn',
    'https://www.energytrend.cn/news/',
    'https://www.energytrend.cn/research/',
    'https://www.energytrend.cn/pricequotes/',
    'https://www.energytrend.cn/interview/',
    'https://www.energytrend.cn/solars/',
    'https://www.energytrend.cn/battery/',
    'https://www.energytrend.cn/storage/',
    'https://www.energytrend.cn/features/',
    'https://www.energytrend.cn/event/',
    'https://www.energytrend.cn/show-report/',
    'https://www.energytrend.cn/knowledge/solar.html',
    'https://www.energytrend.cn/knowledge/battery.html',
    'https://www.energytrend.cn/knowledge/ev.html',
    'https://www.energytrend.cn/knowledge/windenergy.html',
]

class XPathMEnergytrendCnSpider(scrapy.Spider):
    name = '113_m_energytrend_cn'
    site_id = 'm.energytrend.cn'
    site_name = '集邦新能源网'
    site_type = 'energy'
    language = 'zh-CN'
    source_title = 'm.energytrend.cn'
    source_name = 'm.energytrend.cn'
    source_category = '新能源'
    source_site = 'https://m.energytrend.cn'
    allowed_domains = ['energytrend.cn']
    entry_url = 'https://m.energytrend.cn/'
    section_urls = [
        'https://m.energytrend.cn/news/',
        'https://m.energytrend.cn/research/',
        'https://m.energytrend.cn/pricequotes/',
        'https://m.energytrend.cn/interview/',
        'https://m.energytrend.cn/event/',
        'https://m.energytrend.cn/features/',
        # 页头产品分类页（太阳能/锂电池/储能），同样是带分页的文章列表，非服务页。
        'https://m.energytrend.cn/solars.html',
        'https://m.energytrend.cn/battery.html',
        'https://m.energytrend.cn/storage.html',
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['energytrend.cn', '*.energytrend.cn'],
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

    # 每个栏目最多跟进的分页数。站点列表页实测可翻到 2000+ 页（/news/list-2000.html
    # 仍带“下一页”），此处仅作防无限分页的安全上限，不用于截断正常归档。
    max_pages_per_section = 10000
    # 正文过短阈值
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._truncated_sections = set()

    async def start(self):
        for url in self.start_urls:
            normalized = _normalize_url(url, url)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse_section,
                meta={"section": normalized, "page": 1},
                dont_filter=True,
            )

    def parse_section(self, response):
        try:
            section = response.meta.get("section") or _normalize_url(response.url, response.url)
            page_no = int(response.meta.get("page", 1))
            for url, title, list_time in self._iter_list_items(response):
                normalized = _normalize_url(response.url, url)
                if not normalized or not self._same_host(normalized):
                    continue
                if not self._is_article(normalized):
                    continue
                if normalized in self._seen_articles:
                    continue
                self._seen_articles.add(normalized)
                self.crawler.stats.inc_value("articles/enqueued")
                yield scrapy.Request(
                    normalized,
                    callback=self.parse_detail,
                    meta={"list_title": title, "list_time": list_time},
                    dont_filter=True,
                )

            next_href = response.xpath(NEXT_PAGE_XPATH).get()
            if not next_href:
                return
            next_url = _normalize_url(response.url, next_href)
            if not next_url or not self._same_host(next_url):
                return
            if page_no >= self.max_pages_per_section:
                if section not in self._truncated_sections:
                    self._truncated_sections.add(section)
                    self.crawler.stats.inc_value("pagination/truncated_sections")
                    self.logger.warning(
                        "pagination truncated: section=%s page=%s next=%s cap=%s",
                        section,
                        page_no,
                        next_url,
                        self.max_pages_per_section,
                    )
                return
            if next_url in self._seen_sections:
                return
            self._seen_sections.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse_section,
                meta={"section": section, "page": page_no + 1},
                dont_filter=True,
            )
        except Exception:
            self.crawler.stats.inc_value("parse/section_errors")
            self.logger.exception("parse_section failed: %s", response.url)

    def parse_detail(self, response):
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH)
            if not title:
                title = _clean(response.meta.get("list_title"))
            content_nodes = response.xpath(DETAIL_CONTENT_XPATH)
            if not content_nodes:
                content_nodes = response.xpath(DETAIL_CONTENT_FALLBACK_XPATH)
            content = _nodes_text(content_nodes)
            if len(content) < self.min_content_length:
                self.crawler.stats.inc_value("articles/dropped_too_short")
                self.logger.warning(
                    "dropped too short: %s len=%s title=%s",
                    response.url,
                    len(content),
                    title[:60],
                )
                return
            content_html = "".join(node.get() or "" for node in content_nodes)
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response)
            if not publish_time:
                publish_time = _normalize_date(response.meta.get("list_time"))
            if not publish_time:
                self.crawler.stats.inc_value("articles/missing_publish_time")
                self.logger.warning(
                    "missing publish_time: %s title=%s", response.url, title[:60]
                )
            # 站点详情页没有作者字段（已检查 h1/span/meta，无 author/byline），
            # 按真实结构输出空字符串，不编造。
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": "",
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
            self.crawler.stats.inc_value("articles/yielded")
        except Exception:
            self.crawler.stats.inc_value("parse/detail_errors")
            self.logger.exception("parse_detail failed: %s", response.url)

    def _iter_list_items(self, response):
        for item in response.xpath(LIST_ITEM_XPATH):
            links = item.xpath(LIST_LINK_XPATH)
            if not links:
                continue
            href = (links[0].xpath("./@href").get() or "").strip()
            if not href:
                continue
            title = _clean(links[0].xpath("./@title").get() or _node_text(links[0]))
            if not title:
                continue
            list_time = _clean(item.xpath(LIST_TIME_XPATH).get())
            yield href, title, list_time

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.match(path))

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for xpath in DEFAULT_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in re.finditer(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            response.text[:30000],
        ):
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
