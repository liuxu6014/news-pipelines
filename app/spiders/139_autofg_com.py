"""'autofg.com'（'电气'）独立 XPath 爬虫。

站点：'https://www.autofg.com/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实页面结构（2026-12 探测，证据见 run_state/probe/139_autofg_com/）：
- 资讯首页：https://www.autofg.com/news/
- 12 个资讯栏目：/news/<slug>/，列表项为 ``div.unv-list > ul > li > div > a``
- 栏目分页：/news/<slug>/ 为第 1 页，/news/<slug>/<n>.html 为第 n 页；
  页脚 ``div.pages`` 内 ``<cite>共N条/M页</cite>`` 给出末页。
- 文章详情：/news/<数字>/<数字>.html，标题在 ``h1``；
  元信息在 ``div.other``：``<span>发布日期：</span><strong>...``、
  ``<span>来源：</span>...``、``<span>作者：</span><strong>...``（部分文章无作者/来源）；
  正文容器为 ``div#article``（其外层 div#content 含推荐图文，不能直接取）。
"""

import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import html as lxml_html

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")

# /news/1/2639.html 是本类站点唯一可确认的文章详情形态。
_ARTICLE_PATH_RE = re.compile(r"^/news/\d+/\d+\.html/?$")
_SECTION_PATH_RE = re.compile(r"^/news/([A-Za-z][A-Za-z0-9_]*)/(?:(\d+)\.html)?/?$")
_LAST_PAGE_RE = re.compile(r"共\s*\d+\s*条\s*/\s*(\d+)\s*页")
# 部分旧文章的 div.other 把来源写成纯文本节点：“来源: tescom专营店 >>进入该品牌展台”。
_SOURCE_TEXT_RE = re.compile(r"来源\s*[:：]\s*(\S.*?)(?:\s*>>|\s*进入|$)")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_BINARY_EXT_RE = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)

# 站点导航/网站地图确认的 12 个资讯栏目（sitemap 与 /news/ 导航一致）。
SECTION_NAMES = {
    "dianzishuma": "企业新闻",
    "shehuijujiao": "新品速递",
    "IThulianwang": "行业趋势",
    "hetongyangben": "技术专题",
    "jishujiaoliu": "企业动态",
    "caifugushi": "产品应用",
    "dianzishangwu": "时政要闻",
    "wangluoyingyong": "前沿科技",
    "touzilicai": "方案应用",
    "shehuicaijing": "人物专访",
    "xingyezixun": "行业资讯",
    "yingxiaotuiguang": "展会新闻",
}

BASE_URL = "https://www.autofg.com"
NEWS_INDEX_URL = BASE_URL + "/news/"
SECTION_URLS = [f"{BASE_URL}/news/{slug}/" for slug in SECTION_NAMES]

# 详情页元信息：站点专属节点优先，meta 兜底。
TITLE_XPATHS = (
    "//div[contains(@class,'info-detail')]//h1//text()",
    "//h1//text()",
    "//meta[@property='og:title']/@content",
    "//title/text()",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'other')]//span[contains(normalize-space(.),'发布日期')]"
    "/following-sibling::strong[1]//text()",
    "//div[contains(@class,'other')]//span[contains(normalize-space(.),'发布时间')]"
    "/following-sibling::strong[1]//text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//time/@datetime",
)
AUTHOR_XPATH = (
    "//div[contains(@class,'other')]//span[contains(normalize-space(.),'作者')]"
    "/following-sibling::strong[1]//text()",
    "//div[contains(@class,'other')]//span[contains(normalize-space(.),'作者')]"
    "/following-sibling::a[1]//text()",
)
SOURCE_XPATH = (
    "//div[contains(@class,'other')]//span[contains(normalize-space(.),'来源')]"
    "/following-sibling::a[1]//text()",
    "//div[contains(@class,'other')]//span[contains(normalize-space(.),'来源')]"
    "/following-sibling::strong[1]//text()",
)

# 正文容器：只认站点真实容器，禁止在宽泛候选里按文本长度挑选。
CONTENT_XPATH = (
    "//div[@id='article']",
    "//div[contains(@class,'info-detail')]//div[@id='article']",
)

# 正文内需要剔除的噪声标签与标记（导航/侧栏/相关推荐/评论/广告等）。
_NOISE_TAG_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//form",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//header",
    ".//button",
)
_NOISE_MARKER_RE = re.compile(
    r"related|recommend|share|comment|advert|sidebar|tuijian|xiangguan|"
    r"pinglun|guanggao|prev[-_]?next|hot[-_]?list",
    re.I,
)

# URL 跟踪参数，入队前剔除。
_TRACKING_PARAM_PREFIXES = ("utm_", "spss", "spm", "from", "ref", "source")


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


def _strip_site_suffix(title):
    return _clean(re.sub(r"\s*[-_|]\s*自动化网.*$", "", title or ""))


def _extract_source(response):
    """Return the article source; fall back to plain-text “来源: xxx” in div.other."""
    text = _first_text(response, SOURCE_XPATH)
    if text:
        return text
    for raw in response.xpath(
        "//div[contains(@class,'other')]/text()[contains(.,'来源')]"
    ).getall():
        match = _SOURCE_TEXT_RE.search(_clean(raw))
        if match:
            value = _clean(match.group(1))
            if value:
                return value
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


def _normalize_url(url, base_url=""):
    """Return a canonical https://www.autofg.com URL, or "" for foreign/empty URLs."""
    raw = _clean(url)
    if not raw:
        return ""
    parsed = urlparse(urljoin(base_url or NEWS_INDEX_URL, raw))
    host = (parsed.hostname or "").lower()
    if host != "autofg.com" and not host.endswith(".autofg.com"):
        return ""
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if _ARTICLE_PATH_RE.match(path):
        path = path.rstrip("/")
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith(_TRACKING_PARAM_PREFIXES)
    ]
    return urlunparse(
        ("https", "www.autofg.com", path, "", urlencode(query_pairs), "")
    )


def _is_article_path(path):
    return bool(_ARTICLE_PATH_RE.match(path or ""))


def _clean_article_html(html_fragment):
    """Drop boilerplate inside the article body and return (clean_html, plain_text)."""
    if not html_fragment:
        return "", ""
    root = lxml_html.fromstring(html_fragment)
    for expression in _NOISE_TAG_XPATHS:
        for element in root.xpath(expression):
            if element.getparent() is not None:
                element.drop_tree()
    for element in root.xpath(".//*[@class or @id]"):
        marker = f'{element.get("class") or ""} {element.get("id") or ""}'
        if _NOISE_MARKER_RE.search(marker) and element.getparent() is not None:
            element.drop_tree()
    clean_html = lxml_html.tostring(root, encoding="unicode", method="html")
    plain_text = _clean(" ".join(root.itertext()))
    return clean_html, plain_text


_SYNCED_SECTION_URLS = [
    'http://www.autofg.com/news/',
]

class XPathAutofgComSpider(scrapy.Spider):
    name = '139_autofg_com'
    site_id = 'autofg.com'
    site_name = '自动化网'
    site_type = 'elec'
    language = 'zh-CN'
    source_title = 'autofg.com'
    source_name = 'autofg.com'
    source_category = '电气'
    source_site = 'http://www.autofg.com/'
    allowed_domains = ['autofg.com']
    entry_url = NEWS_INDEX_URL
    section_urls = SECTION_URLS
    start_urls = SECTION_URLS
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['autofg.com', '*.autofg.com'],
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

    # 每栏目最多跟进 200 页（站点实测最大 14 页），超出部分记录截断。
    max_pages_per_section = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_sections = set()
        self._planned_sections = set()

    async def start(self):
        # Scrapy 2.13+ 使用 async 生成器 ``start()``。
        for url in self.start_urls:
            normalized = _normalize_url(url)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse_section,
                errback=self.errback_request,
                meta={"section_page": 1},
            )

    # ---- 栏目列表页 ----
    def parse_section(self, response):
        try:
            slug = self._section_slug(response.url)
            if not slug:
                self._inc("autofg/unexpected_section_page")
                return
            section_name = SECTION_NAMES.get(slug, slug)
            # 先安排分页，避免某一页列表解析异常导致后续分页丢失。
            yield from self._iter_pagination(response, slug)
            for title, url in self._iter_section_items(response):
                if url in self._seen_articles:
                    self._inc("autofg/duplicate_article_url")
                    continue
                self._seen_articles.add(url)
                self._inc("autofg/articles_enqueued")
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self.errback_request,
                    meta={"list_title": title, "section_name": section_name},
                )
        except Exception as exc:
            self._inc("autofg/parse_section_errors")
            self.logger.warning("parse_section failed: %s (%s)", response.url, exc)

    def _iter_section_items(self, response):
        # 只认列表容器，避免把导航、侧栏、推荐位里的 /news/ 链接当成文章。
        for item in response.xpath("//div[@class='unv-list']/ul/li"):
            for anchor in item.xpath(".//a[@href]"):
                url = _normalize_url(anchor.xpath("@href").get(), response.url)
                if not url or not _is_article_path(urlparse(url).path):
                    continue
                title = _clean(anchor.xpath("@title").get()) or _node_text(anchor)
                if title:
                    yield title, url
                break

    def _iter_pagination(self, response, slug):
        if slug in self._planned_sections:
            return
        last_page = self._last_page(response)
        if last_page <= 1:
            # 兜底：页面未给出总页数时，跟随“下一页”。
            next_url = response.xpath(
                "//div[@class='pages']//input[@id='destoon_next']/@value"
            ).get()
            if next_url:
                url = _normalize_url(next_url, response.url)
                if url and url not in self._seen_sections:
                    self._seen_sections.add(url)
                    yield scrapy.Request(
                        url,
                        callback=self.parse_section,
                        errback=self.errback_request,
                        meta={"section_page": 2},
                    )
            return
        self._planned_sections.add(slug)
        cap = min(last_page, self.max_pages_per_section)
        if last_page > cap:
            self._inc("autofg/pagination_truncated_pages", last_page - cap)
            self.logger.warning(
                "section %s has %s pages, capped at %s", slug, last_page, cap
            )
        for page in range(2, cap + 1):
            url = _normalize_url(
                f"{BASE_URL}/news/{slug}/{page}.html", response.url
            )
            if not url or url in self._seen_sections:
                continue
            self._seen_sections.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                errback=self.errback_request,
                meta={"section_page": page},
            )

    def _last_page(self, response):
        cite = response.xpath("//div[@class='pages']//cite/text()").get() or ""
        match = _LAST_PAGE_RE.search(cite)
        if match:
            return int(match.group(1))
        numbers = [
            int(value)
            for value in response.xpath("//div[@class='pages']/a/@href").re(
                r"/(\d+)\.html"
            )
        ]
        return max(numbers) if numbers else 1

    @staticmethod
    def _section_slug(url):
        match = _SECTION_PATH_RE.match(urlparse(url).path or "")
        if not match:
            return ""
        return match.group(1)

    # ---- 文章详情页 ----
    def parse_detail(self, response):
        try:
            title = _strip_site_suffix(_first_text(response, TITLE_XPATHS))
            if not title:
                title = _clean(response.meta.get("list_title"))

            node = self._content_node(response)
            if node is None:
                self._inc("autofg/dropped_missing_content")
                self.logger.warning("no article container: %s", response.url)
                return
            clean_html, content = _clean_article_html(node.get() or "")
            if len(content) < 80:
                self._inc("autofg/dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            images = html_images(clean_html, response.url)
            # 列表页已确认的文章栏目名（真实页面标题），没有则用站点默认分类。
            section_name = _clean(response.meta.get("section_name")) or self.source_category
            item = {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": html_to_markdown(clean_html, response.url),
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_date(response),
                # 站点仅部分文章提供“作者：”，没有则留空，不编造。
                "author": _first_text(response, AUTHOR_XPATH),
                "source": _extract_source(response) or self.source_name,
                "source_site": self.source_site,
                "source_category": section_name,
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
            self._inc("autofg/articles_parsed")
            yield item
        except Exception as exc:
            self._inc("autofg/parse_detail_errors")
            self.logger.warning("parse_detail failed: %s (%s)", response.url, exc)

    @staticmethod
    def _content_node(response):
        for xpath in CONTENT_XPATH:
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
        return ""

    # ---- 公共 ----
    def errback_request(self, failure):
        self._inc("autofg/request_failed")
        self.logger.warning(
            "request failed: %s (%s)", failure.request.url, failure.value
        )

    def _inc(self, key, count=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)
