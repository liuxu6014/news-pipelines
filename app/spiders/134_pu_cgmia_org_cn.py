"""'pu.cgmia.org.cn'（中国通用机械工业协会泵业分会）独立 XPath 爬虫。

站点：'https://pu.cgmia.org.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。所有页面解析均通过 ``response.xpath(...)``。

站点真实结构（2026-12 实测）：
- 列表页：``div.ny_news > ul > li``，链接在 ``div.nw_text a``，日期在
  ``div.nw_time span``（日）与 ``div.nw_time em``（年-月）。
- 分页：``div.ly_page``，第 2 页为 ``?pageindex=1``（pageindex 从 0 开始）。
- 详情页：标题 ``div.detail_title``，时间 ``div.detail_time``，正文
  ``div.detail_con``（新闻/协会/国际/图片新闻共用）；会议展览详情正文在
  ``div.hyxq_con``；公告详情在 ``div.ab_con``（多为 PDF 下载链接，无正文）。
- 详情页没有作者/来源节点，``author`` 按契约输出空字符串，不编造。
"""
import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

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
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_TITLE_SUFFIX_RE = re.compile(r"\s*[-—|]\s*中国通用机械工业协会\s*$")

# 站点真实详情 URL 形态（大小写不敏感；IIS 站点路径可能混用大小写）。
# /Picture/Detail 与新闻详情共用 detail_title/detail_time/detail_con 模板，属图片新闻正文；
# /Product/Detail 与 /Product/TechniqueDetail 为同一批文章 ID，已由技术前沿栏目覆盖，不重复抓取。
DETAIL_PATTERNS = (
    re.compile(r"/(?:news|association|international|exhibitions)/detail/\d+", re.I),
    re.compile(r"/about/notice/\d+", re.I),
    re.compile(r"/picture/detail/\d+", re.I),
    re.compile(r"/product/techniquedetail/\d+", re.I),
)

# 栏目 -> 分类名。栏目均来自导航与真实列表页验证。
SECTION_LABELS = {
    "https://pu.cgmia.org.cn/": "首页",
    "https://pu.cgmia.org.cn/News/Index/9": "政策法规",
    "https://pu.cgmia.org.cn/News/Index/10": "行业信息",
    "https://pu.cgmia.org.cn/News/Index/11": "市场动态",
    "https://pu.cgmia.org.cn/Association/List/2": "分会新闻",
    "https://pu.cgmia.org.cn/Association/List/3": "会员新闻",
    "https://pu.cgmia.org.cn/International/Index/2": "标准与培训",
    "https://pu.cgmia.org.cn/Product/TechniqueIndex/18": "技术前沿",
    "https://pu.cgmia.org.cn/Exhibitions/Index": "会议展览",
}

LIST_NEWS_XPATH = "//div[contains(concat(' ', normalize-space(@class), ' '), ' ny_news ')]"
LIST_ITEM_XPATH = "./ul/li"
LIST_LINK_XPATH = ".//div[contains(@class,'nw_text')]//a/@href"
LIST_LINK_FALLBACK_XPATH = ".//a/@href"
LIST_TITLE_XPATH = ".//div[contains(@class,'nw_text')]//a//text()"
LIST_DAY_XPATH = ".//div[contains(@class,'nw_time')]/span/text()"
LIST_MONTH_XPATH = ".//div[contains(@class,'nw_time')]/em/text()"

EXHIB_LIST_XPATH = "//div[contains(concat(' ', normalize-space(@class), ' '), ' hyzl_list ')]"
EXHIB_FEATURE_LINK_XPATH = ".//div[contains(@class,'hyzl_top_text')]//a[contains(@class,'hyzl_top_name')]"
EXHIB_ITEM_LINK_XPATH = "./ul/li/a"

PAGINATION_XPATH = "//div[contains(concat(' ', normalize-space(@class), ' '), ' ly_page ')]"

DETAIL_TITLE_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' detail_title ')]//text()",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' hyxq_con ')]//b[1]//text()",
)
# 站点专属正文容器，按优先级命中即用；不做宽泛候选“取最长”。
DETAIL_CONTENT_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' detail_con ')]",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' hyxq_con ')]",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' ab_con ')]",
)
DETAIL_DATE_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' detail_time ')]//text()",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' hyxq_con ')]//span//text()",
)
DETAIL_AUTHOR_XPATH = (
    "//*[contains(concat(' ', normalize-space(@class), ' '), ' detail_author ')]//text()",
    "//*[contains(concat(' ', normalize-space(@class), ' '), ' detail_source ')]//text()",
)
DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
    "//time//text()",
)

_NOISE_TAGS = (
    "script", "style", "noscript", "nav", "aside", "footer", "form", "iframe",
    "button", "input", "select", "textarea",
)
_NOISE_TAG_PREDICATE = " or ".join(f"self::{tag}" for tag in _NOISE_TAGS)
_NOISE_CLASS_TOKENS = {
    "related", "recommend", "recommended", "sidebar", "comment", "comments",
    "share", "advert", "advertisement", "banner",
}
_NOISE_CLASS_PREFIXES = ("related", "recommend", "sidebar", "comment", "advert", "banner")
_TRACKING_PREFIXES = ("utm_", "spss", "spm")
_TRACKING_KEYS = {"from", "ref", "referer", "share", "source", "_t", "timestamp", "ts"}


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _join_text(values):
    return _clean(" ".join(str(v or "") for v in values))


def _node_html(node):
    if node is None:
        return ""
    return node.get() or ""


def _prune_noise_html(fragment):
    """Drop nav/aside/footer/相关阅读/推荐/评论 before text & Markdown extraction."""
    if not fragment:
        return ""
    try:
        root = lxml_html.fromstring(fragment)
    except (etree.ParserError, ValueError):
        return fragment
    for bad in root.xpath(f".//*[{_NOISE_TAG_PREDICATE}]"):
        bad.drop_tree()
    for bad in root.xpath(".//*[@class]"):
        tokens = (bad.get("class") or "").lower().split()
        if any(token in _NOISE_CLASS_TOKENS for token in tokens) or any(
            token.startswith(_NOISE_CLASS_PREFIXES) for token in tokens
        ):
            bad.drop_tree()
    try:
        return lxml_html.tostring(root, encoding="unicode", method="html")
    except (etree.ParserError, ValueError):
        return fragment


def _html_text(fragment):
    if not fragment:
        return ""
    try:
        root = lxml_html.fromstring(fragment)
    except (etree.ParserError, ValueError):
        return ""
    return _clean(" ".join(root.itertext()))


def _first_text(response, xpaths):
    for xpath in xpaths:
        text = _join_text(response.xpath(xpath).getall())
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


def _is_tracking_param(key):
    lowered = (key or "").lower()
    return lowered in _TRACKING_KEYS or lowered.startswith(_TRACKING_PREFIXES)


def _normalize_url(url, keep_query=True):
    """去 fragment / 跟踪参数 / 统一末尾斜杠，返回规范化绝对 URL。"""
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    query = ""
    if keep_query:
        pairs = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if not _is_tracking_param(key)
        ]
        query = urlencode(pairs, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def _page_url(section_url, page):
    """站点分页参数：第 N 页（N>=2）为 ?pageindex=N-1。"""
    parts = urlsplit(section_url)
    pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() != "pageindex" and not _is_tracking_param(key)
    ]
    if page > 1:
        pairs.append(("pageindex", str(page - 1)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs, doseq=True), ""))


_SYNCED_SECTION_URLS = [
    'https://pu.cgmia.org.cn/Association/Index',
    'https://pu.cgmia.org.cn/MemberShop/Index?MemberID=2793',
    'https://pu.cgmia.org.cn/Exhibitions/ExhibitionsList/4',
    'https://pu.cgmia.org.cn/Exhibitions/ExhibitionsList/3',
]

class XPathPuCgmiaOrgCnSpider(scrapy.Spider):
    name = '134_pu_cgmia_org_cn'
    site_id = 'pu.cgmia.org.cn'
    site_name = '中国通用机械工业协会泵业分会'
    site_type = 'industry_association'
    language = 'zh-CN'
    source_title = '中国通用机械工业协会泵业分会'
    source_name = 'pu.cgmia.org.cn'
    source_category = '泵业分会'
    source_site = 'https://pu.cgmia.org.cn/'
    allowed_domains = ['cgmia.org.cn']
    entry_url = 'https://pu.cgmia.org.cn/'
    section_urls = [
        'https://pu.cgmia.org.cn/News/Index/9',      # 政策法规
        'https://pu.cgmia.org.cn/News/Index/10',     # 行业信息
        'https://pu.cgmia.org.cn/News/Index/11',     # 市场动态
        'https://pu.cgmia.org.cn/Association/List/2',    # 分会新闻
        'https://pu.cgmia.org.cn/Association/List/3',    # 会员新闻
        'https://pu.cgmia.org.cn/International/Index/2', # 标准与培训
        'https://pu.cgmia.org.cn/Product/TechniqueIndex/18',  # 技术前沿
        'https://pu.cgmia.org.cn/Exhibitions/Index',     # 会议展览
    ]
    start_urls = [*section_urls, entry_url]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['cgmia.org.cn', '*.cgmia.org.cn'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 3,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._section_last_keys = {}

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``（旧版 ``start_requests`` 已不再被调用）。
        for url in self.start_urls:
            normalized = _normalize_url(url, keep_query=True)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            section_url = _normalize_url(url, keep_query=False)
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self.handle_request_error,
                meta={
                    "section_url": section_url,
                    "section_name": SECTION_LABELS.get(section_url, ""),
                    "page": 1,
                    "is_homepage": section_url == _normalize_url(self.entry_url, keep_query=False),
                },
            )

    def parse(self, response):
        try:
            section_url = response.meta.get("section_url") or _normalize_url(
                response.url, keep_query=False
            )
            section_name = response.meta.get("section_name") or SECTION_LABELS.get(section_url, "")
            page = int(response.meta.get("page") or 1)
            self._bump("list_pages")

            page_keys = set()
            for href, title, list_date in self._iter_list_items(response):
                url = _normalize_url(urljoin(response.url, href), keep_query=False)
                if not url or not self._is_article(url):
                    continue
                page_keys.add(url)
                if url in self._seen_articles:
                    continue
                self._seen_articles.add(url)
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self.handle_request_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section_name": section_name,
                    },
                )

            if not page_keys:
                return

            previous = self._section_last_keys.get(section_url)
            if previous == page_keys:
                # 翻页参数失效（返回同一页）或已到末页，停止该栏目。
                return
            self._section_last_keys[section_url] = page_keys

            if not response.xpath(PAGINATION_XPATH):
                return  # 单页栏目，不做无意义翻页。
            if page >= self.max_pages_per_section:
                self._bump("truncated_sections")
                self.logger.warning(
                    "section %s reached max_pages_per_section=%s",
                    section_url,
                    self.max_pages_per_section,
                )
                return

            next_url = _page_url(section_url, page + 1)
            next_key = _normalize_url(next_url, keep_query=True)
            if not next_key or next_key in self._seen_sections:
                return
            self._seen_sections.add(next_key)
            yield scrapy.Request(
                next_url,
                callback=self.parse,
                errback=self.handle_request_error,
                meta={
                    "section_url": section_url,
                    "section_name": section_name,
                    "page": page + 1,
                },
            )
        except Exception as exc:  # 单页失败不得拖垮整站
            self._bump("list_errors")
            self.logger.warning("parse list failed: %s (%s)", response.url, exc)

    def parse_detail(self, response):
        try:
            title = self._extract_title(response) or _clean(response.meta.get("list_title"))
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._bump("dropped_no_content")
                self.logger.warning("detail without content container: %s", response.url)
                return

            content_html = _prune_noise_html(_node_html(content_node))
            content = _html_text(content_html)
            if not content:
                self._bump("dropped_no_content")
                return
            if len(content) < self.min_content_length:
                self._bump("dropped_short_content")
                self.logger.debug(
                    "dropped short content (%s chars): %s", len(content), response.url
                )
                return

            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response)
            if not publish_time:
                publish_time = _normalize_date(response.meta.get("list_date"))
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": self._extract_author(response),
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": response.meta.get("section_name") or self.source_category,
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:  # 单篇失败不得拖垮整站
            self._bump("detail_errors")
            self.logger.warning("parse detail failed: %s (%s)", response.url, exc)

    def handle_request_error(self, failure):
        self._bump("request_errors")
        request = failure.request
        self.logger.warning("request failed: %s (%s)", request.url, failure.value)

    def _bump(self, key, value=1):
        with contextlib.suppress(Exception):  # 统计不可用时不影响抓取
            self.crawler.stats.inc_value(f"pu_cgmia/{key}", value)

    def _iter_list_items(self, response):
        containers = response.xpath(LIST_NEWS_XPATH)
        if containers:
            for item in containers[0].xpath(LIST_ITEM_XPATH):
                href = item.xpath(LIST_LINK_XPATH).get() or item.xpath(
                    LIST_LINK_FALLBACK_XPATH
                ).get()
                if not href:
                    continue
                title = _join_text(item.xpath(LIST_TITLE_XPATH).getall())
                day = _clean(item.xpath(LIST_DAY_XPATH).get())
                month = _clean(item.xpath(LIST_MONTH_XPATH).get())
                list_date = f"{month}-{day.zfill(2)}" if month and day else ""
                yield href, title, list_date
            return

        exhibits = response.xpath(EXHIB_LIST_XPATH)
        if exhibits:
            for container in exhibits:
                link_selector_groups = (
                    container.xpath(EXHIB_FEATURE_LINK_XPATH),
                    container.xpath(EXHIB_ITEM_LINK_XPATH),
                )
                for link_group in link_selector_groups:
                    for link in link_group:
                        href = (link.xpath("@href").get() or "").strip()
                        if not href:
                            continue
                        title = _join_text(link.xpath("./text()").getall()) or _join_text(
                            link.xpath(".//text()[not(ancestor::span)]").getall()
                        )
                        list_date = _normalize_date(
                            _join_text(link.xpath("./span//text()").getall())
                        )
                        yield href, title, list_date
            return

        if not response.meta.get("is_homepage"):
            return

        # 首页：只提取真实详情 URL（新闻/公告等），不递归导航。
        for link in response.xpath("//a[@href]"):
            href = (link.xpath("@href").get() or "").strip()
            if not href:
                continue
            url = _normalize_url(urljoin(response.url, href), keep_query=False)
            if not url or not self._is_article(url):
                continue
            yield href, _join_text(link.xpath(".//text()").getall()), ""

    def _is_article(self, url):
        path = urlparse(url).path
        if not path or _BINARY_EXT.search(path):
            return False
        return any(pattern.search(path) for pattern in DETAIL_PATTERNS)

    def _extract_title(self, response):
        title = _first_text(response, DETAIL_TITLE_XPATH)
        if title:
            return title
        page_title = _join_text(response.xpath("//title/text()").getall())
        return _TITLE_SUFFIX_RE.sub("", page_title).strip()

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            node = nodes[0]
            if _html_text(_prune_noise_html(_node_html(node))):
                return node
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH + DEFAULT_DATE_XPATH:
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

    def _extract_author(self, response):
        # 实测该站详情页没有作者/来源节点，返回空字符串，不编造。
        return _first_text(response, DETAIL_AUTHOR_XPATH)
