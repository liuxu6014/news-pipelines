"""ISA（isa.org）独立 XPath 爬虫。

站点：https://www.isa.org
栏目：https://www.isa.org/news（News & Updates，聚合 ISA News / Press Release /
Standards News 三类内容）

真实结构（2026-12 用真实响应确认）
---------------------------------
* 列表容器：``ul.isa-article-card-list`` 下的 ``li.isa-article-card``。
* 列表标题：``h3.isa-article-card__title > a``；列表日期：``span``
  ``.isa-article-card__meta-item--date``（如 ``04 November, 2026``）。
* 详情 URL 形态：``https://www.isa.org/article/<slug>``，slug 允许带子路径。
* 分页是 Liferay Search Portlet 的参数分页：
  ``https://www.isa.org/news?delta=100&start=N``，``start`` 为 1 起页码，
  ``delta`` 为每页条数；总数由 ``p.pagination-results`` 的
  ``Showing 1 to 12 of 283 entries.`` 解析；页数按响应中实际显示的每页条数
  推算（delta=100 被采纳时 283 条为 3 页，回落到默认 12 条时为 24 页）。
* 站点在 Cloudflare managed challenge 之后：普通下载器与 curl_cffi 都会拿到
  ``Just a moment...``，必须由 Playwright 真实浏览器渲染，因此
  ``custom_settings`` 只配置 ``PLAYWRIGHT_HOSTS``，不配置 ``CURL_CFFI_HOSTS``
  （后者同域先返回会短路 Playwright）。

正文解析策略
------------
* 标题优先取 ``#main-content`` 内的 ``h1``（站点主题的正文主标题），并拼接
  h1 内全部文本节点；其次 JSON-LD ``headline``、``og:title``。
* 日期优先 JSON-LD ``datePublished`` 与 meta 发布时间；详情页缺失时回退列表
  卡片上已验证的日期（``04 November, 2026``）。不扫描正文文本，避免把正文里
  提到的其他日期误当成发布时间。
* 作者取 JSON-LD ``author.name`` 或 meta ``author``；站点没有作者时输出空串，
  不编造。
* 正文容器按语义/主题优先级取第一个命中：``#main-content`` 内的 ``article``
  → ``main`` → ``#main-content``；不使用"宽泛候选里文本最长"的启发式。
  取文本/HTML 前统一剔除 ``nav/aside/footer/header/form`` 以及侧栏、相关阅读、
  推荐、分享、评论、面包屑、广告等区块。

本脚本自包含全部抓取/解析逻辑，只依赖 scrapy 与 app.html_markdown，
不继承任何项目级通用爬虫基类；全部解析均使用 XPath。
"""

import json
import re
from datetime import datetime
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import scrapy
from scrapy import Selector

from app.html_markdown import html_images, html_to_markdown

_LIST_URL = "https://www.isa.org/news"
_PAGE_SIZE = 100
_MAX_LIST_PAGES = 200

# ---- 以下是真实列表页确认过的 XPath（2026-12）----
LIST_ITEM_XPATH = "//li[contains(@class,'isa-article-card')]"
LIST_LINK_XPATH = ".//h3[contains(@class,'isa-article-card__title')]//a/@href"
LIST_TITLE_XPATH = ".//h3[contains(@class,'isa-article-card__title')]//a//text()"
LIST_DATE_XPATH = ".//span[contains(@class,'isa-article-card__meta-item--date')]/text()"
PAGINATION_TOTAL_XPATH = "//p[contains(@class,'pagination-results')]/text()"

# 正文容器：按优先级取第一个命中（同属站点主题 ``#main-content``），不做最长文本比较。
# 第一项是 Liferay 平台为 Web Content / Blog 文章固定生成的正文包装类
# （本站是 Liferay：portlet、``/o/``、``lfr-*`` 类均可证），页面上存在即优先使用；
# 其余为语义容器兜底。由于 Cloudflare 拦截，详情页 DOM 尚未能实测（见 issues）。
DETAIL_CONTENT_XPATHS = (
    "//*[@id='main-content']//*[contains(@class,'journal-content-article')]",
    "//*[@id='main-content']//article",
    "//*[@id='main-content']//main",
    "//*[@id='main-content']",
)
DETAIL_TITLE_XPATHS = (
    "//*[@id='main-content']//h1",
    "//h1",
)

# 正文内需要剔除的模板区块（导航、侧栏、相关阅读、分享、评论等）。
_PRUNE_XPATHS = (
    ".//nav",
    ".//aside",
    ".//footer",
    ".//header",
    ".//form",
    ".//script",
    ".//style",
    ".//noscript",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'social')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'breadcrumb')]",
    ".//*[contains(@class,'newsletter')]",
    ".//*[contains(@class,'advert')]",
    ".//*[contains(@class,'cookie')]",
    ".//*[contains(@class,'pagination')]",
)

_SPACE_RE = re.compile(r"\s+")
_CHALLENGE_RE = re.compile(
    r"just a moment|请稍候|__cf_chl|cf_chl_opt|challenge-platform|cf-browser-verification",
    re.I,
)
_BINARY_EXT_RE = re.compile(
    r"\.(?:pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpe?g|png|gif|svg|webp|"
    r"mp4|mp3|wav|ico|css|js)(?:\?.*)?$",
    re.I,
)
_ARTICLE_PATH_RE = re.compile(r"^/article/[^/]+(?:/[^/]+)*/?$", re.I)
_NUMERIC_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_MONTH_PATTERN = (
    r"(January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
)
_TEXT_DATE_RE = re.compile(
    r"(\d{1,2})\s+" + _MONTH_PATTERN + r"\s*,?\s+(20\d{2})"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?",
    re.I,
)
_TEXT_DATE_MONTH_FIRST_RE = re.compile(
    _MONTH_PATTERN + r"\s+(\d{1,2})\s*,\s*(20\d{2})"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?",
    re.I,
)
_MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _normalize_date(value):
    """把 "04 November, 2026" / "2026-11-04 10:30" / ISO 串统一成入库格式。"""
    text = _clean(value)
    if not text:
        return ""
    match = _NUMERIC_DATE_RE.search(text)
    if match:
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
    match = _TEXT_DATE_RE.search(text)
    if match:
        day = int(match.group(1))
        month = _MONTHS.get(match.group(2).lower(), 0)
        year = int(match.group(3))
        hour = int(match.group(4) or 0)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
    else:
        match = _TEXT_DATE_MONTH_FIRST_RE.search(text)
        if match:
            month = _MONTHS.get(match.group(1).lower(), 0)
            day = int(match.group(2))
            year = int(match.group(3))
            hour = int(match.group(4) or 0)
            minute = int(match.group(5) or 0)
            second = int(match.group(6) or 0)
        else:
            month = 0
    if month:
        try:
            return datetime(year, month, day, hour, minute, second).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except ValueError:
            return ""
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        return ""


def _canonical_article_url(url):
    """文章 URL 规范化：去 fragment、去 query、统一 host，末尾斜杠去掉。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if path != "/":
        path = path.rstrip("/")
    return urlunsplit(("https", host, path, "", ""))


def _canonical_list_url(url, page):
    """栏目分页 URL 规范化：只保留 delta/start 两个有意义参数。"""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower() or "www.isa.org"
    path = parts.path or "/news"
    query = urlencode({"delta": _PAGE_SIZE, "start": page})
    return urlunsplit(("https", host, path, query, ""))


_SYNCED_SECTION_URLS = [
    'https://www.isa.org/standards/catalog',
    'http://www.isa.org/news?contentType=8708269',
    'https://www.isa.org/webinars',
    'https://www.isa.org/membership/isa-connect',
    'https://www.isa.org/membership/mentorship',
    'https://www.isa.org/membership/recognition',
    'https://www.isa.org/membership/students',
    'https://www.isa.org/podomation',
    'https://www.isa.org/books',
    'https://www.isa.org/store/standards',
    'https://www.isa.org/store/books',
    'https://www.isa.org/news-press-releases',
]

class XPathIsaOrgSpider(scrapy.Spider):
    name = "138_isa_org"
    site_id = "isa.org"
    site_name = "ISA"
    site_type = "elec"
    language = "en"
    source_title = "ISA News & Updates"
    source_name = "ISA"
    source_category = "电气"
    source_site = "https://www.isa.org/"
    allowed_domains = ["isa.org"]
    entry_url = _LIST_URL
    section_urls = [_LIST_URL]
    start_urls = [_LIST_URL]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        # 站点在 Cloudflare managed challenge 后，只有真实浏览器能通过。
        # 不同时配置 CURL_CFFI_HOSTS，避免 curl_cffi 先返回挑战页短路 Playwright。
        "PLAYWRIGHT_HOSTS": ["isa.org", "*.isa.org"],
        "PLAYWRIGHT_CONCURRENCY_PER_HOST": 1,
        "SSRF_ALLOWED_HOSTS": ["isa.org", "*.isa.org"],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 45,
        "RETRY_TIMES": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        for section in self.section_urls or [self.entry_url]:
            url = _canonical_list_url(section, 1)
            if url in self._seen_lists:
                continue
            self._seen_lists.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self.parse_error,
                meta={"list_page": 1},
                dont_filter=True,
            )

    # ------------------------------------------------------------------ helpers
    def _inc(self, key, value=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, value)

    def parse_error(self, failure):
        self._inc("request_errors")
        self.logger.warning("请求失败：%s（%r）", failure.request.url, failure.value)

    @staticmethod
    def _is_challenge(response):
        """Playwright 渲染后仍是 Cloudflare 挑战页时返回 True。"""
        return bool(_CHALLENGE_RE.search(response.text[:20000]))

    # --------------------------------------------------------------- list pages
    def parse(self, response):
        try:
            yield from self._parse_list(response)
        except Exception as exc:  # 单页失败不拖垮整站
            self._inc("list_parse_errors")
            self.logger.warning("列表页解析失败 %s：%r", response.url, exc)

    def _parse_list(self, response):
        if self._is_challenge(response):
            self._inc("antibot_challenge_pages")
            self.logger.warning(
                "Cloudflare 挑战页，未拿到真实列表内容：%s", response.url
            )
            return
        page = int(response.meta.get("list_page") or 1)
        for item in response.xpath(LIST_ITEM_XPATH):
            href = (item.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            url = _canonical_article_url(urljoin(response.url, href))
            if not url or url in self._seen_articles:
                continue
            if not self._is_article_url(url):
                continue
            title = _clean(" ".join(item.xpath(LIST_TITLE_XPATH).getall()))
            list_date = _normalize_date(item.xpath(LIST_DATE_XPATH).get())
            self._seen_articles.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self.parse_error,
                meta={"list_title": title, "list_date": list_date},
            )

        total_pages = self._total_pages(response)
        if total_pages <= 0:
            self._inc("pagination_unknown")
            return
        if total_pages > _MAX_LIST_PAGES:
            if page == 1:
                self._inc("pagination_truncated_pages", total_pages - _MAX_LIST_PAGES)
                self.logger.warning(
                    "分页 %d 页超过安全上限 %d 页，截断 %d 页",
                    total_pages,
                    _MAX_LIST_PAGES,
                    total_pages - _MAX_LIST_PAGES,
                )
            total_pages = _MAX_LIST_PAGES
        if page >= total_pages:
            return
        for next_page in range(page + 1, total_pages + 1):
            next_url = _canonical_list_url(response.url, next_page)
            if next_url in self._seen_lists:
                continue
            self._seen_lists.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse,
                errback=self.parse_error,
                meta={"list_page": next_page},
                dont_filter=True,
            )

    @staticmethod
    def _total_pages(response):
        text = _clean("".join(response.xpath(PAGINATION_TOTAL_XPATH).getall()))
        # 以页面实际显示的 "Showing 1 to N of TOTAL entries" 推算每页条数：
        # 若服务端未采纳 delta=100（回落到默认 12），仍能算出正确的总页数。
        match = re.search(
            r"showing\s+(\d+)\s+to\s+(\d+)\s+of\s+([\d,]+)\s+entr", text, re.I
        )
        if match:
            first = int(match.group(1))
            last = int(match.group(2))
            total = int(match.group(3).replace(",", ""))
            per_page = last - first + 1
        else:
            fallback = re.search(r"of\s+([\d,]+)\s+entr", text, re.I)
            if not fallback:
                return 0
            total = int(fallback.group(1).replace(",", ""))
            per_page = _PAGE_SIZE
        if total <= 0 or per_page <= 0:
            return 0
        return (total + per_page - 1) // per_page

    @staticmethod
    def _is_article_url(url):
        path = urlsplit(url).path
        if _BINARY_EXT_RE.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.match(path))

    # ---------------------------------------------------------------- detail page
    def parse_detail(self, response):
        try:
            item = self._parse_detail(response)
        except Exception as exc:  # 单篇失败不拖垮整站
            self._inc("detail_parse_errors")
            self.logger.warning("详情页解析失败 %s：%r", response.url, exc)
            return
        if item is not None:
            yield item

    def _parse_detail(self, response):
        if self._is_challenge(response):
            self._inc("antibot_challenge_pages")
            self.logger.warning(
                "Cloudflare 挑战页，未拿到真实详情内容：%s", response.url
            )
            return None
        main = response.xpath("//*[@id='main-content']")
        title = self._extract_title(response, main)
        content_node = self._extract_content_node(response)
        content_html = self._pruned_html(content_node)
        content = _clean(
            " ".join(
                Selector(text=content_html).xpath(
                    "//text()[not(ancestor::script) and not(ancestor::style)]"
                ).getall()
            )
        ) if content_html else ""
        if len(content) < 80:
            self._inc("detail_dropped_short_content")
            self.logger.debug("正文过短，丢弃：%s", response.url)
            return None
        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)
        article_data = self._json_ld_article(response)
        publish_time = self._extract_date(response, article_data)
        author = self._extract_author(response, article_data)
        return {
            "title": title[:300],
            "url": response.url,
            "content": content,
            "content_md": content_md,
            "summary": content[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": publish_time,
            "author": author,
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": (urlsplit(response.url).hostname or "").lower().removeprefix("www."),
        }

    @staticmethod
    def _json_ld_article(response):
        for raw in response.xpath("//script[@type='application/ld+json']/text()").getall():
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            candidates = data if isinstance(data, list) else [data]
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                node_type = candidate.get("@type")
                types = node_type if isinstance(node_type, list) else [node_type]
                if any(t in ("Article", "NewsArticle", "BlogPosting") for t in types):
                    return candidate
        return {}

    @staticmethod
    def _extract_title(response, main):
        for scope in (main, response):
            for xpath in DETAIL_TITLE_XPATHS:
                for node in scope.xpath(xpath):
                    text = _clean(" ".join(node.xpath(".//text()").getall()))
                    # 列表页 h1 是栏目名 "News"；详情页若沿用栏目 h1 则不能当标题。
                    if text and text.lower() not in ("news", "news & updates", "news and updates"):
                        return text
        article_data = XPathIsaOrgSpider._json_ld_article(response)
        if article_data.get("headline"):
            return _clean(article_data["headline"])
        meta = response.xpath("//meta[@property='og:title']/@content").get()
        if _clean(meta):
            return _clean(meta)
        doc_title = _clean(response.xpath("//title/text()").get())
        if doc_title:
            return re.sub(r"\s*[|\-–]\s*ISA.*$", "", doc_title, flags=re.I).strip()
        return _clean(response.meta.get("list_title"))

    @staticmethod
    def _extract_content_node(response):
        fallback = None
        for xpath in DETAIL_CONTENT_XPATHS:
            for node in response.xpath(xpath):
                if fallback is None:
                    fallback = node
                if len(_node_text(node)) >= 80:
                    return node
        return fallback

    @staticmethod
    def _pruned_html(node):
        if node is None or not node.get():
            return ""
        bodies = Selector(text=node.get()).xpath("//body")
        if not bodies:
            return ""
        clone = bodies[0]
        for xpath in _PRUNE_XPATHS:
            for block in clone.xpath(xpath):
                parent = block.root.getparent()
                if parent is not None:
                    parent.remove(block.root)
        return "".join(clone.xpath("//body/*").getall())

    @staticmethod
    def _extract_date(response, article_data):
        candidates = []
        if article_data.get("datePublished"):
            candidates.append(article_data["datePublished"])
        candidates.extend(
            response.xpath(
                "//meta[@property='article:published_time']/@content"
                " | //meta[@name='article:published_time']/@content"
                " | //meta[@name='PubDate']/@content"
                " | //meta[@name='pubdate']/@content"
                " | //meta[@itemprop='datePublished']/@content"
                " | //meta[@name='dc.date']/@content"
                " | //meta[@name='DC.date']/@content"
                " | //time/@datetime"
            ).getall()
        )
        # 详情页无发布时间元数据时，用列表卡片上已验证的日期兜底；
        # 不扫描正文文本，避免把正文中提到的其他日期误当发布时间。
        list_date = _normalize_date(response.meta.get("list_date"))
        if list_date:
            candidates.append(list_date)
        if article_data.get("dateModified"):
            candidates.append(article_data["dateModified"])
        for value in candidates:
            normalized = _normalize_date(value)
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

    @staticmethod
    def _extract_author(response, article_data):
        author = article_data.get("author")
        if isinstance(author, dict):
            name = author.get("name")
            if name:
                return _clean(name)
        elif isinstance(author, list):
            names = []
            for entry in author:
                if isinstance(entry, dict) and entry.get("name"):
                    names.append(_clean(entry["name"]))
                elif isinstance(entry, str):
                    names.append(_clean(entry))
            if names:
                return ", ".join(name for name in names if name)
        elif isinstance(author, str) and author.strip():
            return _clean(author)
        return _clean(response.xpath("//meta[@name='author']/@content").get())
