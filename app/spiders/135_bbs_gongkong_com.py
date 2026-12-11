"""'bbs.gongkong.com'（'电气'）独立 XPath 爬虫。

站点：'https://bbs.gongkong.com/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测，样本见 run_state/probe/135_bbs_gongkong_com/）：
- 无需登录可访问的帖子列表为 6 个聚合栏目：
  ``/NewestUpdate.htm`` / ``/NewestTopic.htm`` / ``/NewestOptimization.htm`` /
  ``/NewestEssence.htm`` / ``/NewestResort.htm`` / ``/NewestScore.htm``。
  列表项为 ``ul.postcontent > li.postcontent-tab``，标题链接在
  ``div.titles > a[1]``，作者在 ``p.nickname > a``。
- 分页由 ``div.pagerbox`` 中的 ``a.next`` / ``a.anpager`` 给出，形如
  ``/NewestTopic-1_2.htm``；实测第 10 页仍可访问（页内 pagecount 不一定准确），
  因此按 next 链与 anpager 链接显式翻页，并设每栏目页数上限。
- 帖子地址形如 ``/d/202612/993740/993740_1.shtml``（四段）或
  ``/D/201508/632081_1.shtml``（三段），``_N`` 为帖内分页。
  每一页都会重复楼主正文 ``div#topicContent``，回复在 ``div#replyContent``；
  因此只抓 ``_1`` 页的楼主正文，跳过 ``_N``(N>1) 以免重复并规避评论楼层。
- 详情页标题 ``b#tTitle``；作者 ``p.use-name > a[1]``；发帖时间
  ``div.bInfo`` 文本（形如“发表于：2026-10-21 10:42:12”）。
- 版块列表页（``/plc/...``、``/management/...`` 等）会 302 到
  passport.gongkong.com 登录页，匿名不可抓；此处只覆盖公开聚合列表与首页。

robots.txt 对 ``User-agent: *`` 为 ``Disallow: /``，与现有注释所述 CDN 默认规则
一致；保留 ``ROBOTSTXT_OBEY=False``，并在启动日志中显式记录该决策。
"""
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# /d/202612/993740/993740_1.shtml  或  /D/201508/632081_1.shtml
_THREAD_PATH_RE = re.compile(
    r"^/d/(\d{6})/(?:(\d+)/)?(\d+)(?:_(\d+))?\.s?html$", re.I
)
# 分页页 /NewestTopic-1_2.htm；第 1 页无后缀
_NEWEST_PAGE_RE = re.compile(r"^/Newest[A-Za-z]+-1_(\d+)\.htm$", re.I)
_TITLE_SUFFIX_RE = re.compile(r"\s*[-_|—]\s*专业自动化论坛.*$")

# ---- 站点 XPath 选择器（基于真实页面结构）----
LIST_ROW_XPATH = "//ul[contains(@class,'postcontent')]/li[contains(@class,'postcontent-tab')]"
LIST_TITLE_LINK_XPATH = ".//div[contains(@class,'titles')]/a[1]"
LIST_AUTHOR_XPATH = ".//p[contains(@class,'nickname')]/a[1]/text()"
GLOBAL_ANCHOR_XPATH = "//a[@href]"

DETAIL_TITLE_XPATH = (
    "//b[@id='tTitle']//text()",
    "//meta[@property='og:title']/@content",
    "//title/text()",
)
# 只认楼主正文容器；回复楼层为 div#replyContent，明确不抓。
DETAIL_CONTENT_XPATH = ("//div[@id='topicContent']",)
DETAIL_AUTHOR_XPATH = (
    "(//p[contains(@class,'use-name')])[1]/a[1]/text()",
    "(//p[contains(@class,'use-name')])[1]//text()",
)
DETAIL_DATE_XPATH = (
    "(//div[contains(@class,'bInfo')])[1]/text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
    "//time//text()",
)
NEXT_PAGE_XPATHS = (
    "//div[contains(@class,'pagerbox')]//a[contains(concat(' ', normalize-space(@class), ' '), ' next ')]/@href",
    "//div[contains(@class,'pagerbox')]//a[@title='下1页']/@href",
    "//div[contains(@class,'pagerbox')]//a[contains(@class,'anpager')]/@href",
)

_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = {"spss", "click_id", "from", "scene", "isappinstalled", "share_token", "_t", "timestamp"}
_BOILERPLATE_TOKENS = (
    "related",
    "recommend",
    "comment",
    "sidebar",
    "share",
    "xglj",
    "zebian",
    "erweima",
    "fenxiang",
    "reward",
    "dashang",
)
_BOILERPLATE_XPATH = ".//*[" + " or ".join(
    f"contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'{token}')"
    for token in _BOILERPLATE_TOKENS
) + "]"


def _clean(value):
    return _SPACE_RE.sub(
        " ", str(value or "").replace(" ", " ").replace("﻿", "")
    ).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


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
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    try:
        return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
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
    cleaned = _clean_url(url)
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    path = (parsed.path or "/").rstrip("/") or "/"
    return urlunparse((parsed.scheme, parsed.netloc, path, "", parsed.query, ""))


def _strip_boilerplate(html_fragment):
    """剔除正文片段内的导航/侧栏/相关阅读/推荐/评论/打赏等区块。"""
    if not html_fragment:
        return ""
    try:
        doc = lxml_html.fromstring(html_fragment)
    except (etree.ParserError, ValueError):
        return re.sub(r"<!--.*?-->", "", html_fragment, flags=re.S)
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
    for comment in doc.xpath("//comment()"):
        parent = comment.getparent()
        if parent is not None:
            parent.remove(comment)
    try:
        return etree.tostring(doc, encoding="unicode", method="html")
    except ValueError:
        return html_fragment


_SYNCED_SECTION_URLS = [
    'http://bbs.gongkong.com/',
    'http://bbs.gongkong.com/NewestUpdate.htm',
    'http://bbs.gongkong.com/NewestTopic.htm',
    'http://bbs.gongkong.com/NewestOptimization.htm',
    'http://bbs.gongkong.com/NewestEssence.htm',
    'http://bbs.gongkong.com/NewestResort.htm',
    'http://www.gongkong.com/news/list/0_1.html',
    'http://www.gongkong.com/news/list/1_1.html',
    'http://www.gongkong.com/news/list/2_1.html',
    'http://www.gongkong.com/news/list/6_1.html',
    'http://www.gongkong.com/Manufacturing/Consult',
    'http://www.gongkong.com/Manufacturing/Policy',
    'http://www.gongkong.com/Manufacturing/Example',
]

class XPathBbsGongkongComSpider(scrapy.Spider):
    name = '135_bbs_gongkong_com'
    site_id = 'bbs.gongkong.com'
    site_name = '工控论坛'
    site_type = 'elec'
    language = 'zh-CN'
    source_title = 'bbs.gongkong.com'
    source_name = 'bbs.gongkong.com'
    source_category = '电气'
    source_site = 'https://bbs.gongkong.com/'
    allowed_domains = ['bbs.gongkong.com']
    entry_url = 'https://bbs.gongkong.com/'

    # 匿名可访问的聚合栏目（最新更新 / 主题 / 优选 / 精华 / 求助 / 悬赏）。
    # 版块列表页 /plc/... /management/... 会跳转登录，匿名不可采集，不列入。
    section_urls = [
        'https://bbs.gongkong.com/NewestUpdate.htm',      # 最新更新
        'https://bbs.gongkong.com/NewestTopic.htm',       # 最新主题
        'https://bbs.gongkong.com/NewestOptimization.htm',  # 最新优选
        'https://bbs.gongkong.com/NewestEssence.htm',     # 最新精华
        'https://bbs.gongkong.com/NewestResort.htm',      # 最新求助
        'https://bbs.gongkong.com/NewestScore.htm',       # 最新悬赏
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['gongkong.com', '*.gongkong.com'],
        "LOG_LEVEL": "INFO",
        # 公开论坛内容；robots.txt 为 CDN 默认 "Disallow: /"，并非真实限制，
        # 关闭遵循以正常采集（启动时会在日志中记录该决策）。
        "ROBOTSTXT_OBEY": False,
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

    # 每栏目分页上限；被截断的页数记入 stats，不用全局 URL 预算截断分页。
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
            "thread_page_skipped": 0,
        }

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        self.logger.info(
            "robots decision: ROBOTSTXT_OBEY=False; %s robots.txt disallows "
            "generic bots as a CDN default; collecting public forum pages.",
            self.source_site,
        )
        for url in self.start_urls:
            cleaned = _clean_url(url)
            if not cleaned:
                continue
            key = _dedup_key(cleaned)
            if key in self._seen_sections:
                continue
            self._seen_sections.add(key)
            self.stats["section_requests"] += 1
            yield scrapy.Request(
                cleaned,
                callback=self.parse,
                errback=self._on_request_error,
                meta={"kind": "section", "section": key, "page_index": 1},
            )
        entry = _clean_url(self.entry_url)
        if entry:
            key = _dedup_key(entry)
            if key not in self._seen_sections:
                self._seen_sections.add(key)
                yield scrapy.Request(
                    entry,
                    callback=self.parse_home,
                    errback=self._on_request_error,
                    meta={"kind": "home"},
                )

    # ---------- 列表页 ----------
    def parse(self, response):
        try:
            yield from self._parse_list(response)
        except Exception:  # 单页失败不得拖垮整站
            self.stats["list_errors"] += 1
            self.logger.exception("list page parse failed: %s", response.url)

    def _parse_list(self, response):
        page_index = int(response.meta.get("page_index") or 1)
        self.stats["section_pages"] += 1

        rows = response.xpath(LIST_ROW_XPATH)
        raw = 0
        new_threads = 0
        for row in rows:
            anchor = row.xpath(LIST_TITLE_LINK_XPATH)
            href = _clean(anchor.xpath("@href").get())
            if not href:
                continue
            raw += 1
            title = self._anchor_title(anchor)
            author = _clean(row.xpath(LIST_AUTHOR_XPATH).get())
            request = self._make_detail_request(response.url, href, title, author)
            if request is not None:
                new_threads += 1
                yield request

        if raw == 0:
            # 部分列表模板没有 ul.postcontent，退回全页锚点按帖子正则过滤。
            for anchor in response.xpath(GLOBAL_ANCHOR_XPATH):
                href = _clean(anchor.xpath("@href").get())
                if not href:
                    continue
                raw += 1
                title = self._anchor_title(anchor)
                request = self._make_detail_request(response.url, href, title, "")
                if request is not None:
                    new_threads += 1
                    yield request

        self.logger.info(
            "list page %s: raw=%d new_threads=%d page=%d",
            response.url,
            raw,
            new_threads,
            page_index,
        )

        if raw == 0:
            self.stats["empty_list_pages"] += 1
            self.logger.warning("no thread links on list page: %s", response.url)
            return

        if page_index > 1 and new_threads == 0:
            # 站点翻到末尾后可能重复返回同一批帖子，停止继续翻页。
            self.logger.info("no new threads on page %d, stop pagination: %s", page_index, response.url)
            return

        yield from self._iter_pagination_requests(response)

    def parse_home(self, response):
        """首页含跨版块帖子链接，作为聚合栏目之外的补充入口。"""
        try:
            count = 0
            for anchor in response.xpath(GLOBAL_ANCHOR_XPATH):
                href = _clean(anchor.xpath("@href").get())
                if not href:
                    continue
                request = self._make_detail_request(response.url, href, self._anchor_title(anchor), "")
                if request is not None:
                    count += 1
                    yield request
            self.logger.info("home page %s: queued=%d threads", response.url, count)
        except Exception:
            self.stats["list_errors"] += 1
            self.logger.exception("home page parse failed: %s", response.url)

    def _iter_pagination_requests(self, response):
        page_index = int(response.meta.get("page_index") or 1)
        pages = {}
        for xpath in NEXT_PAGE_XPATHS:
            for href in response.xpath(xpath).getall():
                url = _clean_url(urljoin(response.url, href))
                if not url or not self._is_site_url(url):
                    continue
                match = _NEWEST_PAGE_RE.match(urlparse(url).path)
                if not match:
                    continue
                try:
                    index = int(match.group(1))
                except ValueError:
                    continue
                if index <= page_index:
                    # /NewestXxx.htm 与 /NewestXxx-1_1.htm 是同一列表；
                    # 跳过当前页与更早页，避免重复抓第 1 页或向后回溯。
                    continue
                if index > self.max_pages_per_section:
                    self.stats["pages_truncated"] += 1
                    self.logger.warning(
                        "pagination truncated at page %d (cap %d): %s",
                        index,
                        self.max_pages_per_section,
                        response.url,
                    )
                    continue
                pages.setdefault(index, url)

        for index in sorted(pages):
            url = pages[index]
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
                    "section": response.meta.get("section") or _dedup_key(response.url),
                    "page_index": index,
                },
            )

    def _anchor_title(self, anchor):
        text = _clean(anchor.xpath("@title").get()) or _node_text(anchor)
        return _clean(_TITLE_SUFFIX_RE.sub("", text))

    # ---------- 详情页 ----------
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
            self.logger.warning("no content node (topicContent): %s", response.url)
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
        publish_time = self._extract_date(response)

        return {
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
            "source_category": self.source_category,
            "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
        }

    def _extract_title(self, response):
        for xpath in DETAIL_TITLE_XPATH:
            values = response.xpath(xpath).getall()
            if values:
                title = _clean(" ".join(values))
                if title:
                    return _clean(_TITLE_SUFFIX_RE.sub("", title))
        return ""

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    def _extract_author(self, response):
        for xpath in DETAIL_AUTHOR_XPATH:
            value = _clean(response.xpath(xpath).get())
            if value:
                return value[:100]
        # 帖子详情页结构变化时退回列表页作者；仍无则按契约输出空字符串。
        return _clean(response.meta.get("list_author"))[:100]

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        match = re.search(
            r"(?:发表于|发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            (response.text or "")[:60000],
        )
        if match:
            return _normalize_date(match.group(1))
        return ""

    # ---------- 链接处理 ----------
    def _make_detail_request(self, base_url, href, title, author):
        url = _clean_url(urljoin(base_url, href))
        if not url or not self._is_site_url(url):
            return None
        match = _THREAD_PATH_RE.match(urlparse(url).path)
        if not match:
            return None
        page = match.group(4)
        if page is not None and page != "1":
            # 帖内分页 _N(N>1) 会重复楼主正文并夹带回复楼层，跳过。
            self.stats["thread_page_skipped"] += 1
            return None
        key = f"/d/{match.group(1).lower()}/{match.group(3)}"
        if key in self._seen_articles:
            return None
        self._seen_articles.add(key)
        self.stats["article_requests"] += 1
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self._on_request_error,
            meta={"kind": "detail", "list_title": title, "list_author": author},
        )

    def _is_site_url(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "bbs.gongkong.com"

    def _on_request_error(self, failure):
        self.stats["request_errors"] += 1
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))

    def closed(self, reason):
        self.logger.info(
            "135_bbs_gongkong_com finished reason=%s stats=%s",
            reason,
            dict(sorted(self.stats.items())),
        )
        try:
            for key, value in self.stats.items():
                self.crawler.stats.set_value(f"bbs_gongkong/{key}", value)
        except Exception:  # 统计上报失败不影响爬虫收尾
            self.logger.debug("failed to report spider stats", exc_info=True)
