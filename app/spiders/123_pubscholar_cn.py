"""'pubscholar.cn'（'智能化'）独立 XPath 爬虫。

站点：'https://pubscholar.cn/'（Vue SPA，必须由 Playwright 渲染后再解析）

2026-12-11 用真实渲染页面探测确认的结构：

- 科技头条列表  https://pubscholar.cn/headlines
  列表卡片为 ``article.HeadlineDigestCard``，卡片内条目是 ``button``（Vue 点击跳转，
  不带 href）；页面首屏直接暴露的详情链接只出现在首页“更多”区块，形如
  ``/headlines/<slug>``。
- 科技头条详情  https://pubscholar.cn/headlines/<slug>
  标题 ``h1.SummaryTitle``；日期 ``.SummaryDescription__time``（2026/12/11）；
  编辑/审核 ``.Headline__user``；正文由 5 个 ``div.SummaryCard__content`` 组成，
  每个含中文标题 ``h3``、中文摘要、英文原题 ``p.HeadlineItem__article`` 与
  期刊来源 ``.HeadlineItem__articleSource``；封面 ``.SummaryCard__cover img``。
- 平台公告/说明  https://pubscholar.cn/news/<slug>
  标题 ``div.Resources__title``；日期 ``div.Resources__meta``（2026-04-01）；
  正文 ``div.NewsRichText``（含图片，无作者字段）。
- 期刊公告  https://pubscholar.cn/journal/notice/<slug>
  标题 ``div.Resources__title``；正文 ``div.Resources__content``（无日期/作者）。

说明：站点的列表/详情数据接口（``/hky/open/api``）对独立请求要求浏览器内动态生成的
``x-finger/timestamp/signature/nonce`` 签名头，普通 HTTP 客户端无法直接调用；因此本脚本
只解析 Playwright 渲染后的真实 DOM 中可用的链接与正文，不伪造接口参数。

本脚本自包含抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown，不继承项目级基类；
全部解析均通过 XPath 完成。
"""
import html as html_lib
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

# 真实详情 URL 形态（2026-12-11 探测确认）
_HEADLINE_DETAIL_RE = re.compile(r"^/headlines/[0-9a-fA-F]{32,}/?$")
_NEWS_DETAIL_RE = re.compile(r"^/news/[A-Za-z0-9_-]{8,}/?$")
_NOTICE_DETAIL_RE = re.compile(r"^/journal/notice/[A-Za-z0-9_-]{4,}/?$")

# 内容栏目（导航、检索、资源介绍、关于我们、页脚不在此列）
SECTION_URLS = [
    "https://pubscholar.cn/headlines",  # 科技头条
]

# 列表/首页里真正指向文章的链接（XR 精确匹配，避免导航/侧栏噪音）
_ARTICLE_LINK_XPATH = (
    "//a[contains(@href,'/headlines/')]"
    " | //a[contains(@href,'/news/')]"
    " | //a[contains(@href,'/journal/notice/')]"
)
_PAGER_LINK_XPATH = (
    "//*[contains(@class,'pagination')]//a[@href]"
    " | //*[contains(@class,'pager')]//a[@href]"
    " | //a[contains(text(),'下一页') or contains(text(),'下页')]"
)

# 科技头条详情（真实结构）
HEADLINE_TITLE_XPATH = (
    "//h1[contains(@class,'SummaryTitle')]//text()",
    "//*[contains(@class,'SummaryTitle')]//text()",
)
HEADLINE_DATE_XPATH = (
    "//*[contains(@class,'SummaryDescription__time')]//text()",
)
HEADLINE_CARD_XPATH = "//div[contains(@class,'SummaryCard__content')]"
HEADLINE_AUTHOR_XPATH = (
    "//*[contains(concat(' ', normalize-space(@class), ' '), ' Headline__user ')]"
)

# 平台公告详情（真实结构）
NEWS_TITLE_XPATH = ("//div[contains(@class,'Resources__title')]//text()",)
NEWS_DATE_XPATH = ("//div[contains(@class,'Resources__meta')]//text()",)
NEWS_CONTENT_XPATH = ("//div[contains(@class,'NewsRichText')]",)

# 期刊公告详情（真实结构）
NOTICE_TITLE_XPATH = ("//div[contains(@class,'Resources__title')]//text()",)
NOTICE_CONTENT_XPATH = ("//div[contains(@class,'Resources__content')]",)

# 通用时间兜底（仅在站点专属节点缺失时使用）
DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
)

# 正文内需要剔除的模板区块（侧栏/推荐/分享/评论/导航等）
_JUNK_TAGS = (
    "script",
    "style",
    "noscript",
    "iframe",
    "form",
    "nav",
    "aside",
    "footer",
    "header",
    "button",
    "svg",
)
_JUNK_ATTR_RE = re.compile(
    r"(?:^|[-_ ])(?:side|sidebar|related|recommend|recom|comment|share|footer|nav|"
    r"banner|advert|ad|qrcode|wechat|vote|toolbar|copy)(?:$|[-_ ])",
    re.I,
)
_TRACKING_KEYS = {"spss", "spm", "gclid", "fbclid", "from", "source", "ref", "_ga", "share_token"}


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
            return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        datetime(year, month, day)
    except ValueError:
        return ""
    if match.group(4) is None:
        return f"{year:04d}-{month:02d}-{day:02d}"
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    try:
        return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _canonical_url(url, base=""):
    """URL 规范化：去 fragment、去跟踪参数、统一末尾斜杠后用于去重。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(urljoin(base, raw) if base else raw)
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host != "pubscholar.cn":
        return ""
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_KEYS
    ]
    return urlunparse(("https", "pubscholar.cn", path, "", urlencode(query), ""))


def _sanitize_html(fragment):
    """从正文 HTML 中剔除导航/侧栏/推荐/分享/评论等模板区块。"""
    if not fragment:
        return ""
    try:
        root = lxml_html.fromstring(fragment)
    except (etree.ParserError, ValueError):
        return fragment
    etree.strip_elements(root, *_JUNK_TAGS, with_tail=False)
    for element in list(root.iter()):
        if element is root:
            continue
        attrs = f"{element.get('class') or ''} {element.get('id') or ''}"
        attrs = attrs.replace("data-v-", "")
        if attrs.strip() and _JUNK_ATTR_RE.search(attrs):
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
    return etree.tostring(root, encoding="unicode", method="html")


class XPathPubscholarCnSpider(scrapy.Spider):
    name = '123_pubscholar_cn'
    site_id = 'pubscholar.cn'
    site_name = 'PubScholar公益学术平台'
    site_type = 'smart'
    language = 'zh-CN'
    source_title = 'pubscholar.cn'
    source_name = 'pubscholar.cn'
    source_category = '智能化'
    source_site = 'https://pubscholar.cn/'
    allowed_domains = ['pubscholar.cn']
    entry_url = 'https://pubscholar.cn/'
    section_urls = list(SECTION_URLS)
    start_urls = [entry_url, *SECTION_URLS]

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['pubscholar.cn', '*.pubscholar.cn'],
        # 纯 Vue SPA，正文与列表依赖 JS 渲染，必须用 Playwright 真实浏览器。
        "PLAYWRIGHT_HOSTS": ['pubscholar.cn', '*.pubscholar.cn'],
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

    # 每栏目分页安全上限（超出时记录 truncated 统计，不用全局 URL 预算截断）。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_pages = set()

    def _bump(self, key, count=1):
        stats = getattr(self.crawler, "stats", None) if getattr(self, "crawler", None) else None
        if stats is not None:
            stats.inc_value(key, count=count)

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 start()。
        for url in self.start_urls:
            canonical = _canonical_url(url)
            if not canonical or canonical in self._seen_pages:
                continue
            self._seen_pages.add(canonical)
            yield scrapy.Request(
                canonical,
                callback=self.parse_listing,
                errback=self._on_error,
                meta={"section": canonical, "page": 1},
            )

    def _on_error(self, failure):
        self._bump("request_errors")
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))

    # ------------------------------------------------------------------ 列表页
    def parse_listing(self, response):
        try:
            self._bump("list_pages")
            yield from self._article_requests(response)
            next_url = self._next_page_url(response)
            if next_url:
                section = response.meta.get("section") or _canonical_url(response.url)
                page = int(response.meta.get("page", 1)) + 1
                if page <= self.max_pages_per_section:
                    self._seen_pages.add(next_url)
                    yield scrapy.Request(
                        next_url,
                        callback=self.parse_listing,
                        errback=self._on_error,
                        meta={"section": section, "page": page},
                    )
                else:
                    self._bump("listing_truncated_pages")
                    self.logger.warning(
                        "section %s truncated at page %s (limit %s): %s",
                        section,
                        page,
                        self.max_pages_per_section,
                        next_url,
                    )
        except Exception as exc:  # 单页失败不影响其它栏目
            self._bump("list_errors")
            self.logger.warning("parse_listing failed: %s (%s)", response.url, exc)

    def _article_requests(self, response):
        emitted = set()
        anchors = response.xpath(_ARTICLE_LINK_XPATH)
        self._bump("list_links", len(anchors))
        for anchor in anchors:
            href = (anchor.xpath("@href").get() or "").strip()
            url = _canonical_url(href, response.url)
            if not url or url in emitted or url in self._seen_articles:
                continue
            if not self._is_article(url):
                continue
            emitted.add(url)
            self._seen_articles.add(url)
            title = _node_text(anchor) or _clean(response.meta.get("list_title"))
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self._on_error,
                meta={"list_title": title},
            )

    def _next_page_url(self, response):
        current = int(response.meta.get("page", 1))
        for anchor in response.xpath(_PAGER_LINK_XPATH):
            url = _canonical_url(anchor.xpath("@href").get(), response.url)
            if url and url not in self._seen_pages and re.search(r"[?&]page=\d+", url):
                match = re.search(r"[?&]page=(\d+)", url)
                if match and int(match.group(1)) > current:
                    return url
        return ""

    # ---------------------------------------------------------------- 详情分类
    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(
            _HEADLINE_DETAIL_RE.match(path)
            or _NEWS_DETAIL_RE.match(path)
            or _NOTICE_DETAIL_RE.match(path)
        )

    def parse_detail(self, response):
        try:
            path = urlparse(response.url).path
            if _HEADLINE_DETAIL_RE.match(path):
                item = self._parse_headline_detail(response)
            elif _NEWS_DETAIL_RE.match(path):
                item = self._parse_news_detail(response)
            elif _NOTICE_DETAIL_RE.match(path):
                item = self._parse_notice_detail(response)
            else:
                self._bump("detail_unmatched")
                return
            if item is not None:
                self._bump("detail_ok")
                yield item
        except Exception as exc:  # 单篇失败不影响后续文章
            self._bump("detail_errors")
            self.logger.warning("parse_detail failed: %s (%s)", response.url, exc)

    def _parse_headline_detail(self, response):
        """科技头条详情：一页 5 篇论文摘要的每日聚合正文。"""
        title = _first_text(response, HEADLINE_TITLE_XPATH) or _clean(
            response.meta.get("list_title")
        )
        publish_time = self._extract_date(response, HEADLINE_DATE_XPATH)
        author = self._extract_headline_author(response)

        cards = response.xpath(HEADLINE_CARD_XPATH)
        if not cards:
            self._bump("detail_empty")
            self.logger.warning("headline content cards missing: %s", response.url)
            return None

        text_parts = []
        html_parts = []
        for card in cards:
            cn_title = _node_text(card.xpath("./h3[1]"))
            summary_nodes = card.xpath(
                "./p[not(contains(@class,'HeadlineItem__article'))]"
            )
            summary = _node_text(summary_nodes[-1]) if len(summary_nodes) > 1 else ""
            original = _node_text(
                card.xpath("./p[contains(@class,'HeadlineItem__article')][1]")
            )
            source = _node_text(
                card.xpath(".//*[contains(@class,'HeadlineItem__articleSource')][1]")
            )
            block_text = "\n".join(x for x in (cn_title, summary, original, source) if x)
            if block_text:
                text_parts.append(block_text)
            block_html = "".join(
                (
                    f"<h3>{html_lib.escape(cn_title)}</h3>" if cn_title else "",
                    f"<p>{html_lib.escape(summary)}</p>" if summary else "",
                    f"<p><em>{html_lib.escape(original)}</em></p>" if original else "",
                    f"<p>{html_lib.escape(source)}</p>" if source else "",
                )
            )
            if block_html:
                html_parts.append(block_html)

        content = "\n".join(text_parts)
        if len(content) < self.min_content_length:
            self._bump("dropped_short")
            self.logger.warning("headline content too short (%s): %s", len(content), response.url)
            return None

        content_html = "".join(html_parts)
        content_md = html_to_markdown(content_html, response.url)
        images = self._headline_images(response)
        if not images:
            images = html_images(content_html, response.url)

        return self._build_item(response, title, content, content_md, images, publish_time, author)

    def _parse_news_detail(self, response):
        """平台公告/说明详情：Resources__title + Resources__meta + NewsRichText。"""
        title = _first_text(response, NEWS_TITLE_XPATH) or _clean(
            response.meta.get("list_title")
        )
        publish_time = self._extract_date(response, NEWS_DATE_XPATH)
        content_node = self._first_node(response, NEWS_CONTENT_XPATH)
        if content_node is None:
            self._bump("detail_empty")
            self.logger.warning("news content container missing: %s", response.url)
            return None
        content_html = _sanitize_html(content_node.get() or "")
        content = _clean(html_plain_text(content_html))
        if len(content) < self.min_content_length:
            self._bump("dropped_short")
            self.logger.warning("news content too short (%s): %s", len(content), response.url)
            return None
        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)
        # 平台公告页面没有作者字段，按要求保留空字符串，不编造。
        return self._build_item(response, title, content, content_md, images, publish_time, "")

    def _parse_notice_detail(self, response):
        """期刊公告详情：Resources__title + Resources__content（无日期/作者）。"""
        title = _first_text(response, NOTICE_TITLE_XPATH) or _clean(
            response.meta.get("list_title")
        )
        content_node = self._first_node(response, NOTICE_CONTENT_XPATH)
        if content_node is None:
            self._bump("detail_empty")
            self.logger.warning("notice content container missing: %s", response.url)
            return None
        content_html = _sanitize_html(content_node.get() or "")
        content = _clean(html_plain_text(content_html))
        if len(content) < self.min_content_length:
            self._bump("dropped_short")
            self.logger.warning("notice content too short (%s): %s", len(content), response.url)
            return None
        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)
        return self._build_item(response, title, content, content_md, images, "", "")

    # ------------------------------------------------------------------ 工具
    def _first_node(self, response, xpaths):
        for xpath in xpaths:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    def _headline_images(self, response):
        covers = response.xpath("//*[contains(@class,'SummaryCard__cover')]//img")
        if not covers:
            return []
        fragment = "".join(node.get() or "" for node in covers)
        return html_images(fragment, response.url)

    def _extract_headline_author(self, response):
        fallback = ""
        for node in response.xpath(HEADLINE_AUTHOR_XPATH):
            text = _node_text(node)
            if not text:
                continue
            match = re.match(r"^(?:编辑|作者|撰文|审核)\s*[:：]\s*(.+)$", text)
            if match:
                name = _clean(match.group(1))
                if text.startswith("编辑") and name:
                    return name[:100]
                if name and not fallback:
                    fallback = name
            elif not fallback:
                fallback = text
        return _clean(fallback)[:100]

    def _extract_date(self, response, specific_xpaths):
        for xpath in (*specific_xpaths, *DEFAULT_DATE_XPATH):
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

    def _build_item(self, response, title, content, content_md, images, publish_time, author):
        host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
        return {
            "title": (title or "")[:300],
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
            "domain": host,
        }
