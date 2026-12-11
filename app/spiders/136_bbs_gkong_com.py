"""'bbs.gkong.com'（工控论坛 / 电气）独立 XPath 爬虫。

站点：http://bbs.gkong.com/
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实页面结构（2026-12 实测）：
- 入口 http://bbs.gkong.com/ 的 ``#boardBodys`` / ``#boradTree`` 面板列出全部论坛板块，
  板块链接形如 ``list.aspx?Boardid=2``（品牌论坛写作 ``companyForum.aspx?id=36&boardId=103``）。
- 列表页 ``list.aspx?Boardid=2&page=N`` 中，帖子项为 ``div.lnk > a[href]``，
  标题为 a 文本，href 指向 ``archive.aspx?id=NNN``；总页数在
  ``div.topicCount`` 的“共 N 页”里，分页参数是 ``page``。
- 详情页 ``archive.aspx?id=NNN``：首帖容器为 ``#topic > div.topic[1]``，
  标题 ``div.tTitle h1``，作者 ``.artist .name``，发布于 ``.bInfo``，
  正文 ``.body.lz``（回复楼层是 ``.body`` 且没有 ``lz``，不采集）。
- 正文图片使用 ``lazysrc`` / ``data-img-tsrc`` 懒加载属性，本脚本在转 Markdown 前
  将 ``lazysrc`` 还原成 ``src``，保证 images 字段可取到真实地址。
"""
import re
from datetime import datetime
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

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
_LAZY_IMG_SRC_RE = re.compile(r'(<img\b[^>]*?)\s+lazysrc\s*=\s*(["\'])(.+?)\2', re.I | re.S)

# ---- 站点 XPath 选择器（基于 bbs.gkong.com 真实页面）----
LIST_ITEM_XPATH = "//div[contains(concat(' ', normalize-space(@class), ' '), ' lnk ')]/a[@href]"
LIST_TOTAL_PAGE_XPATH = "//div[contains(@class,'topicCount')]//b[last()]/text()"
LIST_TOTAL_TEXT_XPATH = "//div[contains(@class,'topicCount')]//text()"
LIST_NEXT_PAGE_XPATH = (
    "//div[contains(@class,'page')]//a[contains(normalize-space(.),'下一页')]/@href"
)

DETAIL_TITLE_XPATH = ("//div[@id='topicbar']//div[contains(@class,'tTitle')]//h1//text()",)
DETAIL_CONTENT_XPATH = (
    "//div[@id='topic']/div[contains(@class,'topic')][1]"
    "//div[contains(@class,'body') and contains(@class,'lz')]",
)
DETAIL_AUTHOR_XPATH = (
    "//div[@id='topic']/div[contains(@class,'topic')][1]"
    "//div[contains(@class,'artist')]//div[contains(@class,'name')]/text()",
)
DETAIL_DATE_XPATH = (
    "//div[@id='topic']/div[contains(@class,'topic')][1]//div[contains(@class,'bInfo')]//text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@property='dc:date']/@content",
    "//time/@datetime",
    "//time//text()",
)

DETAIL_DATE_TEXT_RE = re.compile(
    r"(?:发布时间|发布日期|发表时间|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)"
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


def _node_html(node):
    if node is None:
        return ""
    return node.get() or ""


def _first_text(response, xpaths):
    for xpath in xpaths:
        for value in response.xpath(xpath).getall():
            text = _clean(value)
            if text:
                return text
    return ""


def _first_node(response, xpaths):
    for xpath in xpaths:
        nodes = response.xpath(xpath)
        if nodes:
            return nodes[0]
    return None


def _materialize_lazy_images(html):
    """把论坛首帖的 ``lazysrc`` 懒加载地址还原成 ``src``，供 html_images 读取。"""
    if not html:
        return ""
    return _LAZY_IMG_SRC_RE.sub(r"\1 src=\2\3\2", html)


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


_SYNCED_SECTION_URLS = [
    'https://www.gkong.com/news/news_more.asp?news_class=000',
    'https://www.gkong.com/news/news_more.asp?news_class=001',
    'https://www.gkong.com/news/news_more.asp?news_class=016',
    'https://www.gkong.com/news/news_more.asp?news_class=023',
    'https://www.gkong.com/news/news_more.asp?news_class=009',
    'https://www.gkong.com/news/news_more.asp?news_class=002',
    'https://www.gkong.com/news/news_more.asp?news_class=004',
    'https://www.gkong.com/news/news_more.asp?news_class=010',
    'https://www.gkong.com/news/news_more.asp?news_class=011',
    'https://www.gkong.com/news/news_more.asp?news_class=007',
    'https://www.gkong.com/news/news_more.asp?news_class=008',
    'https://www.gkong.com/news/news_more.asp?news_class=012',
    'https://www.gkong.com/news/news_more.asp?news_class=014',
    'https://bbs.gkong.com/list.aspx?Boardid=49',
    'https://bbs.gkong.com/list.aspx?Boardid=25',
    'https://bbs.gkong.com/list.aspx?Boardid=65',
    'https://bbs.gkong.com/list.aspx?Boardid=104',
    'https://bbs.gkong.com/list.aspx?Boardid=4',
    'https://bbs.gkong.com/list.aspx?Boardid=81',
    'https://bbs.gkong.com/list.aspx?Boardid=8',
    'https://bbs.gkong.com/list.aspx?Boardid=33',
    'https://bbs.gkong.com/list.aspx?Boardid=83',
    'https://bbs.gkong.com/list.aspx?Boardid=56',
    'https://bbs.gkong.com/list.aspx?Boardid=29',
    'https://bbs.gkong.com/list.aspx?Boardid=9',
    'https://bbs.gkong.com/list.aspx?Boardid=76',
    'https://bbs.gkong.com/list.aspx?Boardid=72',
    'https://bbs.gkong.com/list.aspx?Boardid=5',
    'https://bbs.gkong.com/list.aspx?Boardid=78',
    'https://bbs.gkong.com/list.aspx?Boardid=6',
    'https://bbs.gkong.com/list.aspx?Boardid=7',
    'https://bbs.gkong.com/list.aspx?Boardid=50',
    'https://bbs.gkong.com/list.aspx?Boardid=37',
    'https://bbs.gkong.com/list.aspx?Boardid=88',
    'https://bbs.gkong.com/list.aspx?Boardid=44',
    'https://bbs.gkong.com/list.aspx?Boardid=77',
    'https://bbs.gkong.com/list.aspx?Boardid=71',
    'https://bbs.gkong.com/list.aspx?Boardid=86',
    'https://bbs.gkong.com/list.aspx?Boardid=3',
    'https://bbs.gkong.com/list.aspx?Boardid=10',
    'https://bbs.gkong.com/list.aspx?Boardid=15',
    'https://bbs.gkong.com/list.aspx?Boardid=57',
    'https://bbs.gkong.com/list.aspx?Boardid=58',
    'https://bbs.gkong.com/list.aspx?Boardid=101',
    'https://bbs.gkong.com/list.aspx?Boardid=103',
    'https://bbs.gkong.com/list.aspx?Boardid=105',
    'https://bbs.gkong.com/list.aspx?Boardid=106',
    'https://bbs.gkong.com/list.aspx?Boardid=122',
    'https://bbs.gkong.com/list.aspx?Boardid=164',
    'https://bbs.gkong.com/list.aspx?Boardid=166',
]

class XPathBbsGkongComSpider(scrapy.Spider):
    name = '136_bbs_gkong_com'
    site_id = 'bbs.gkong.com'
    site_name = '工控网论坛'
    site_type = 'elec'
    language = 'zh-CN'
    source_title = 'bbs.gkong.com'
    source_name = 'bbs.gkong.com'
    source_category = '电气'
    source_site = 'http://bbs.gkong.com/'
    allowed_domains = ['gkong.com']
    entry_url = 'http://bbs.gkong.com/'
    # 核心论坛板块；入口页还会从 #boardBodys 动态发现其余全部板块。
    section_urls = [
        'http://bbs.gkong.com/list.aspx?Boardid=2',   # PLC论坛
        'http://bbs.gkong.com/list.aspx?Boardid=49',  # 三菱
        'http://bbs.gkong.com/list.aspx?Boardid=36',  # 西门子
        'http://bbs.gkong.com/list.aspx?Boardid=25',  # 欧姆龙
        'http://bbs.gkong.com/list.aspx?Boardid=65',  # 罗克韦尔
        'http://bbs.gkong.com/list.aspx?Boardid=4',   # 变频器论坛
        'http://bbs.gkong.com/list.aspx?Boardid=44',  # DCS论坛
        'http://bbs.gkong.com/list.aspx?Boardid=8',   # 电工技术
        'http://bbs.gkong.com/list.aspx?Boardid=29',  # 工控软件
        'http://bbs.gkong.com/list.aspx?Boardid=33',  # 运动控制
        'http://bbs.gkong.com/list.aspx?Boardid=83',  # 机器人论坛
        'http://bbs.gkong.com/list.aspx?Boardid=77',  # 工控机
    ]
    start_urls = [entry_url, *section_urls]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['gkong.com', '*.gkong.com'],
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

    # 每个板块的安全分页上限，超出部分记录到 gkong/pages_truncated。
    max_pages_per_section = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 预登记静态栏目，避免入口页再次发现同一栏目造成重复请求。
        self._seen_sections = {
            section
            for section in (self._canonical_section(url) for url in self.section_urls)
            if section
        }
        self._seen_articles = set()
        self._seen_pages = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``（旧版 ``start_requests`` 已不再被调用）。
        for url in self.start_urls:
            yield scrapy.Request(
                url, callback=self.parse, errback=self._errback, meta={"page": 1}
            )

    def parse(self, response):
        try:
            if self._canonical_article(response.url):
                yield from self.parse_detail(response)
                return
            if self._section_board_id(response.url):
                yield from self.parse_section(response)
                return
            yield from self.parse_entry(response)
        except Exception as exc:
            self._inc("gkong/parse_errors")
            self.logger.warning("parse failed url=%s error=%s", response.url, exc)

    def parse_entry(self, response):
        """从首页板块树发现全部论坛板块，统一规范成 list.aspx?Boardid=N。"""
        try:
            seen_here = set()
            for href in response.xpath("//a[@href]/@href").getall():
                section = self._canonical_section(urljoin(response.url, href))
                if not section or section in seen_here or section in self._seen_sections:
                    continue
                seen_here.add(section)
                self._seen_sections.add(section)
                self._inc("gkong/sections")
                yield scrapy.Request(
                    section,
                    callback=self.parse,
                    errback=self._errback,
                    meta={"section": section, "page": 1},
                )
        except Exception as exc:
            self._inc("gkong/parse_errors")
            self.logger.warning("entry parse failed url=%s error=%s", response.url, exc)

    def parse_section(self, response):
        """解析板块列表页：抓取帖子链接，并按真实页数显式翻页。"""
        try:
            section = self._canonical_section(response.url) or response.meta.get("section") or ""
            if not section:
                return
            page = self._page_number(response.url)
            self._inc("gkong/list_pages")

            for node in response.xpath(LIST_ITEM_XPATH):
                href = _clean(node.xpath("@href").get())
                if not href:
                    continue
                url = self._canonical_article(urljoin(response.url, href))
                if not url or url in self._seen_articles:
                    continue
                self._seen_articles.add(url)
                self._inc("gkong/articles_enqueued")
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self._errback,
                    meta={"list_title": _node_text(node), "section": section},
                )

            yield from self._schedule_pages(response, section, page)
        except Exception as exc:
            self._inc("gkong/parse_errors")
            self.logger.warning("list parse failed url=%s error=%s", response.url, exc)

    def _schedule_pages(self, response, section, page):
        try:
            total = self._total_pages(response)
            cap = self.max_pages_per_section
            next_pages = []
            if total:
                if page > 1:
                    return
                last = min(total, cap)
                if total > cap:
                    self._inc("gkong/pages_truncated", total - cap)
                    self.logger.warning(
                        "section=%s total_pages=%s truncated_to=%s", section, total, cap
                    )
                next_pages = list(range(page + 1, last + 1))
            else:
                # 页数文本缺失时，按页面上的“下一页”链接显式前进。
                href = response.xpath(LIST_NEXT_PAGE_XPATH).get()
                if href:
                    next_url = urljoin(response.url, href)
                    next_page = self._page_number(next_url)
                    if next_page and next_page <= cap:
                        next_pages = [next_page]

            for next_page in next_pages:
                key = (section, next_page)
                if key in self._seen_pages:
                    continue
                self._seen_pages.add(key)
                yield scrapy.Request(
                    self._page_url(section, next_page),
                    callback=self.parse,
                    errback=self._errback,
                    meta={"section": section, "page": next_page},
                )
        except Exception as exc:
            self._inc("gkong/parse_errors")
            self.logger.warning("pager failed url=%s error=%s", response.url, exc)

    def parse_detail(self, response):
        """解析归档页首帖：标题/作者/发布时间/正文/图片。回复楼层不采集。"""
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            if not title:
                self._inc("gkong/dropped_no_title")
                self.logger.warning("drop no title url=%s", response.url)
                return

            content_node = _first_node(response, DETAIL_CONTENT_XPATH)
            if content_node is None:
                self._inc("gkong/dropped_no_content")
                self.logger.warning("drop no content url=%s", response.url)
                return

            content_html = _materialize_lazy_images(_node_html(content_node))
            content = _node_text(content_node)
            images = html_images(content_html, response.url)
            # 纯图片帖（正文只有附件图片）没有足够文字，但图片就是有效正文，不能当短文丢弃。
            if len(content) < 80 and not images:
                self._inc("gkong/dropped_short")
                self.logger.warning("drop short content len=%s url=%s", len(content), response.url)
                return

            content_md = html_to_markdown(content_html, response.url)
            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            self._inc("gkong/items")

            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_date(response),
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:
            self._inc("gkong/detail_errors")
            self.logger.warning("detail parse failed url=%s error=%s", response.url, exc)

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in DETAIL_DATE_TEXT_RE.finditer(response.text[:30000]):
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

    def _total_pages(self, response):
        for value in response.xpath(LIST_TOTAL_PAGE_XPATH).getall():
            text = _clean(value)
            if text.isdigit() and int(text) > 0:
                return int(text)
        text = _clean(" ".join(response.xpath(LIST_TOTAL_TEXT_XPATH).getall()))
        match = re.search(r"共\s*(\d+)\s*页", text)
        if match:
            return int(match.group(1))
        return 0

    def _page_number(self, url):
        query = parse_qs(urlparse(url).query)
        for key in ("page", "Page"):
            value = (query.get(key) or [""])[0]
            if value.isdigit():
                return int(value)
        return 1

    def _page_url(self, section, page):
        parsed = urlparse(section)
        board_id = self._section_board_id(section)
        return urlunparse(
            (
                parsed.scheme or "http",
                parsed.netloc,
                "/list.aspx",
                "",
                f"Boardid={board_id}&page={page}",
                "",
            )
        )

    def _section_board_id(self, url):
        parsed = urlparse(url)
        if not self._host_allowed(parsed.hostname):
            return ""
        path = parsed.path.lower()
        if not path.rstrip("/").endswith(
            ("list.aspx", "schneider.aspx", "companyforum.aspx")
        ):
            return ""
        query = parse_qs(parsed.query)
        for key in ("Boardid", "boardId", "boardid"):
            value = (query.get(key) or [""])[0]
            if value.isdigit() and int(value) > 0:
                return value
        return ""

    def _canonical_section(self, url):
        board_id = self._section_board_id(url)
        if not board_id:
            return ""
        parsed = urlparse(url)
        return f"{parsed.scheme or 'http'}://{parsed.netloc.lower()}/list.aspx?Boardid={board_id}"

    def _canonical_article(self, url):
        parsed = urlparse(url)
        if not self._host_allowed(parsed.hostname):
            return ""
        if _BINARY_EXT.search(parsed.path):
            return ""
        if not parsed.path.lower().rstrip("/").endswith("archive.aspx"):
            return ""
        article_id = (parse_qs(parsed.query).get("id") or [""])[0]
        if not article_id.isdigit():
            return ""
        return f"{parsed.scheme or 'http'}://{parsed.netloc.lower()}/archive.aspx?id={article_id}"

    def _host_allowed(self, hostname):
        host = (hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _errback(self, failure):
        self._inc("gkong/request_errors")
        self.logger.warning(
            "request failed url=%s error=%s",
            getattr(failure.request, "url", ""),
            failure.value,
        )

    def _inc(self, key, count=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)
