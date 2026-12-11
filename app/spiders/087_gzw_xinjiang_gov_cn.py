"""'新疆维吾尔自治区国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'http://gzw.xinjiang.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测，见 run_state/probe/087_gzw_xinjiang_gov_cn/）：

* 栏目页为 ``/gzw/<栏目>/list_tj.shtml``（如 ``/gzw/gzyw/list_tj.shtml``、
  ``/gzw/gsgg/list_tj.shtml``），列表项为
  ``ul.list > li > a[@href]``，标题取 ``a/@title``，日期在同级 ``span``。
* 分页由页面内联脚本提供：
  ``createPageHTML('page_div', 6, 1, 'list_tj', 'shtml', 114)``，
  静态页形如 ``list_tj_2.shtml``（已实测 ``/gzw/gsgg/list_tj_2.shtml`` 返回 200）。
* 详情页正文容器为 ``div#NewsContent``（class ``content_p``），标题为
  ``div.contentbox > h3``，元信息在 ``div.subtitle``：
  ``span.bm``（作者，本站实测为空）、``span.date``（日期，秒分隔符为全角 ``∶``）、
  ``span.from``（来源）。
* 详情 URL 形态：``/gzw/<栏目>/<yyyymm>/<hash>.shtml``。
"""

import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_TAG_RE = re.compile(r"<[^>]+>")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# 详情页：/gzw/<栏目>/<yyyymm>/<hash>.shtml
_ARTICLE_PATH_RE = re.compile(r"^/gzw/(?:[^/]+/)*\d{6}/[^/]+\.s?html?$", re.I)
# 栏目列表页：/gzw/gzyw/list_tj.shtml 或 /gzw/gzyw/list_tj_2.shtml
_SECTION_PATH_RE = re.compile(r"^/gzw/([a-z0-9]+)/list_[a-z]+(?:_\d+)?\.s?html?$", re.I)
# createPageHTML('page_div', 6, 1, 'list_tj', 'shtml', 114)
_CREATE_PAGE_RE = re.compile(
    r"createPageHTML\(\s*['\"][^'\"]*['\"]\s*,\s*(\d+)\s*,\s*(\d+)\s*,"
    r"\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]"
)
_AUTHOR_PREFIX_RE = re.compile(r"^\s*作\s*者\s*[:：]\s*")
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "scm", "spss", "from", "source", "share_token", "gclid", "fbclid",
}

# 新闻/公告/动态/政策/要闻类栏目（导航、办事服务、专题广告、下载、视频不在此列）。
SECTION_SEGMENTS = frozenset(
    {"gzyw", "gsgg", "zcwj", "zcjd", "jjyxqk", "ghjh", "zwyw", "qyzc"}
)

# ---- 列表选择器（实测结构：ul.list > li > a + span）----
LIST_ITEM_XPATH = (
    "//ul[contains(concat(' ', normalize-space(@class), ' '), ' list ')]/li[a[@href]]"
)
LIST_ITEM_FALLBACK_XPATH = (
    "//div[contains(@class,'newslist')]//li[a[@href]]"
    "|//ul[contains(@class,'news_list')]/li[a[@href]]"
)
# 静态“下一页”兜底（本站分页主要靠 createPageHTML）。
PAGE_LINK_XPATH = (
    "//a[contains(normalize-space(.),'下一页')]/@href"
    "|//a[contains(@class,'next')]/@href"
)

# ---- 详情选择器（实测结构）----
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'contentbox')]/h3//text()",
    "(//h3)[1]//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='NewsContent']",
    "//div[@id='news_content']",
    "//div[contains(@class,'content_p')]",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'subtitle')]//span[contains(@class,'date')]//text()",
    "//span[contains(@class,'date')]//text()",
)
DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'subtitle')]//span[contains(@class,'bm')]//text()",
    "//div[contains(@class,'subtitle')]//span[contains(@class,'author')]//text()",
)
DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//time/@datetime",
    "//time//text()",
)

# 正文容器内需要剔除的侧栏/分享/推荐/评论类节点。
NOISE_XPATH = (
    ".//script|.//style|.//noscript|.//nav|.//aside|.//footer|.//form"
    "|.//*[contains(@class,'share') or contains(@class,'related')"
    " or contains(@class,'recommend') or contains(@class,'comment')"
    " or contains(@class,'qrcode') or contains(@id,'qrcode')"
    " or contains(@class,'print') or contains(@class,'bdshare')]"
)


def _clean(value):
    return _SPACE_RE.sub(
        " ", str(value or "").replace(" ", " ").replace("　", " ")
    ).strip()


def _strip_tags(value):
    return _clean(_TAG_RE.sub("", str(value or "")))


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


def _first_joined_text(response, xpaths):
    for xpath in xpaths:
        values = response.xpath(xpath).getall()
        text = _clean(" ".join(values))
        if text:
            return text
    return ""


def _normalize_date(value):
    # 本站日期时分分隔符可能是全角“∶”（U+2236）。
    text = _clean(value).replace("∶", ":").replace("：", ":")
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


def _clean_author(value):
    text = _AUTHOR_PREFIX_RE.sub("", _clean(value))
    if text in ("作者", "作者:", "作者："):
        return ""
    return text


def _canonicalize(url):
    """去 fragment、跟踪参数与末尾斜杠，降低重复入队。"""
    url = str(url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS and not key.lower().startswith("utm_")
    ]
    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            "",
            urlencode(query, doseq=True),
            "",
        )
    )


_SYNCED_SECTION_URLS = [
    'https://gzw.xinjiang.gov.cn/gzw/gzyw/list_tj.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/zwyw/list_tj.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/jjyxqk/list_tj.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/zcwj/list_tj.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/zcjd/list_tj.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/gsgg/list_tj.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/ghjh/list_tj.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/xxgkml/zfxxgk_xxgkzd.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/mlgfxwj/zfxxgk_xxgkzd.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/mltjxx/zfxxgk_xxgkzd.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/mlczysjs/zfxxgk_xxgkzd.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/mlgzdt/zfxxgk_xxgkzd.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/mlqt/zfxxgk_xxgkzd.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/xxgknb/zfxxgk_xxgkzd.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/xxgkzd/zfxxgk_xxgkzd.shtml',
    'https://gzw.xinjiang.gov.cn/gzw/qyzc/list_tj.shtml',
]

class XPathGzwXinjiangGovCnSpider(scrapy.Spider):
    name = '087_gzw_xinjiang_gov_cn'
    site_id = 'gzw.xinjiang.gov.cn'
    site_name = '新疆维吾尔自治区国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '新疆维吾尔自治区国有资产监督管理委员会'
    source_name = '新疆维吾尔自治区国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'http://gzw.xinjiang.gov.cn/'
    allowed_domains = ['gzw.xinjiang.gov.cn']
    entry_url = 'http://gzw.xinjiang.gov.cn/'
    section_urls = [
        'http://gzw.xinjiang.gov.cn/gzw/gzyw/list_tj.shtml',    # 国资动态
        'http://gzw.xinjiang.gov.cn/gzw/gsgg/list_tj.shtml',    # 公示公告
        'http://gzw.xinjiang.gov.cn/gzw/zcwj/list_tj.shtml',    # 政策文件
        'http://gzw.xinjiang.gov.cn/gzw/zcjd/list_tj.shtml',    # 政策解读
        'http://gzw.xinjiang.gov.cn/gzw/jjyxqk/list_tj.shtml',  # 经济运行情况
        'http://gzw.xinjiang.gov.cn/gzw/ghjh/list_tj.shtml',    # 规划计划
        'http://gzw.xinjiang.gov.cn/gzw/zwyw/list_tj.shtml',    # 政务要闻
        'http://gzw.xinjiang.gov.cn/gzw/qyzc/list_tj.shtml',    # 企业之窗
    ]
    start_urls = [entry_url, *section_urls]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['gzw.xinjiang.gov.cn'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        "RETRY_HTTP_CODES": [403, 412, 429, 500, 502, 503, 504],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每栏目分页安全上限（含第一页）；超出部分记录并在日志中告警。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._truncated_pages = {}
        self._stats = {
            "list_errors": 0,
            "detail_errors": 0,
            "too_short": 0,
            "non_html": 0,
            "duplicates": 0,
        }

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            canonical = _canonicalize(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section": canonical, "is_first_page": True},
            )

    def parse_list(self, response):
        section = response.meta.get("section") or _canonicalize(response.url)
        try:
            for href, title, list_date in self._iter_list_items(response):
                absolute = urljoin(response.url, href)
                if not self._is_article(absolute):
                    continue
                canonical = _canonicalize(absolute)
                if not canonical:
                    continue
                if canonical in self._seen_articles:
                    self._stats["duplicates"] += 1
                    continue
                self._seen_articles.add(canonical)
                yield scrapy.Request(
                    absolute,
                    callback=self.parse_detail,
                    errback=self.on_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section": section,
                    },
                )
        except Exception as exc:  # 单页失败不影响后续栏目
            self._stats["list_errors"] += 1
            self.logger.exception("parse_list failed url=%s error=%s", response.url, exc)

        if not response.meta.get("is_first_page"):
            return
        try:
            yield from self._iter_pagination(response, section)
        except Exception as exc:
            self._stats["list_errors"] += 1
            self.logger.exception("pagination failed url=%s error=%s", response.url, exc)
        try:
            yield from self._iter_sections(response)
        except Exception as exc:
            self._stats["list_errors"] += 1
            self.logger.exception("section discovery failed url=%s error=%s", response.url, exc)

    def _iter_list_items(self, response):
        """列表项：ul.list > li > a[@href] + span 日期。"""
        seen = set()
        for xpath in (LIST_ITEM_XPATH, LIST_ITEM_FALLBACK_XPATH):
            for node in response.xpath(xpath):
                anchors = node.xpath("./a[@href]")
                if not anchors:
                    continue
                anchor = anchors[0]
                href = (anchor.xpath("@href").get() or "").strip()
                title = anchor.xpath("@title").get() or _node_text(anchor)
                title = _strip_tags(title)
                date_text = " ".join(node.xpath("./span//text()").getall())
                if not href or not title or (href, title) in seen:
                    continue
                seen.add((href, title))
                yield href, title, _clean(date_text)

    def _iter_pagination(self, response, section):
        """显式解析 createPageHTML 分页，静态页为 <base>_<N>.<ext>。"""
        total_pages = 0
        base_name = ""
        ext = ""
        try:
            text = response.text or ""
        except Exception:
            text = ""
        match = _CREATE_PAGE_RE.search(text)
        if match:
            total_pages = int(match.group(1) or 0)
            base_name = match.group(3) or ""
            ext = match.group(4) or ""

        if total_pages > 1 and base_name and ext:
            last_page = min(total_pages, self.max_pages_per_section)
            if total_pages > last_page:
                self._truncated_pages[section] = total_pages - last_page
                self.logger.warning(
                    "pagination truncated section=%s total=%d kept=%d",
                    section,
                    total_pages,
                    last_page,
                )
            for page_no in range(2, last_page + 1):
                url = urljoin(response.url, f"{base_name}_{page_no}.{ext}")
                canonical = _canonicalize(url)
                if not canonical or canonical in self._seen_sections:
                    continue
                self._seen_sections.add(canonical)
                yield scrapy.Request(
                    url,
                    callback=self.parse_list,
                    errback=self.on_error,
                    meta={"section": section, "is_first_page": False},
                )

        # 兜底：页面若直接给出“下一页”链接也跟随（不与上面的生成页重复）。
        for href in response.xpath(PAGE_LINK_XPATH).getall():
            href = _clean(href)
            if not href:
                continue
            url = urljoin(response.url, href)
            canonical = _canonicalize(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section": section, "is_first_page": False},
            )

    def _iter_sections(self, response):
        """从首页/栏目页发现新闻类栏目列表 URL（导航、办事服务链接被白名单过滤）。"""
        for href in response.xpath("//a[@href]/@href").getall():
            href = _clean(href)
            if not href:
                continue
            absolute = urljoin(response.url, href)
            parsed = urlparse(absolute)
            if not self._same_host(absolute):
                continue
            match = _SECTION_PATH_RE.match(parsed.path or "")
            if not match or match.group(1).lower() not in SECTION_SEGMENTS:
                continue
            canonical = _canonicalize(absolute)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                absolute,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section": canonical, "is_first_page": True},
            )

    def parse_detail(self, response):
        try:
            if not isinstance(response, scrapy.http.TextResponse):
                self._stats["non_html"] += 1
                self.logger.warning("skip non-text response url=%s", response.url)
                return
            title = _first_joined_text(response, DETAIL_TITLE_XPATH) or _strip_tags(
                response.meta.get("list_title")
            )
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._stats["too_short"] += 1
                self.logger.warning("no content node url=%s", response.url)
                return
            self._strip_noise(content_node)
            content_html = content_node.get() or ""
            content = html_plain_text(content_html)
            if not content or len(content) < self.min_content_length:
                self._stats["too_short"] += 1
                self.logger.warning(
                    "content too short (%d) url=%s", len(content or ""), response.url
                )
                return
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = (
                self._extract_date(response) or _normalize_date(response.meta.get("list_date"))
            )
            author = self._extract_author(response)
            domain = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
            yield {
                "title": _clean(title)[:300],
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
                "domain": domain,
            }
        except Exception as exc:  # 单篇失败不影响后续
            self._stats["detail_errors"] += 1
            self.logger.exception("parse_detail failed url=%s error=%s", response.url, exc)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“最长文本节点”比较。"""
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            candidate = nodes[0]
            if _node_text(candidate):
                return candidate
        return None

    def _strip_noise(self, node):
        try:
            noise = node.xpath(NOISE_XPATH)
        except Exception:
            return
        for item in noise:
            try:
                item.root.drop_tree()
            except Exception:
                continue

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH + DEFAULT_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        try:
            text = response.text or ""
        except Exception:
            return ""
        for match in re.finditer(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            text[:30000],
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
        for xpath in DETAIL_AUTHOR_XPATH:
            text = _clean_author(" ".join(response.xpath(xpath).getall()))
            if text:
                return text
        # 部分页面作者值写在 span 之外：作者：张三，日期：...
        subtitle = _first_text(
            response, ("//div[contains(@class,'subtitle')]//text()",)
        )
        match = re.search(
            r"作\s*者\s*[:：]\s*(?!(?:日期|来源|点击|字体|分享)\s*)([^\s，,|]{1,40})",
            subtitle,
        )
        return _clean(match.group(1)) if match else ""

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain.lower() or host.endswith("." + domain.lower())
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        parsed = urlparse(url)
        path = parsed.path or ""
        if _BINARY_EXT.search(path):
            return False
        if not _ARTICLE_PATH_RE.match(path):
            return False
        return self._same_host(url)

    def on_error(self, failure):
        self._stats["detail_errors"] += 1
        request = failure.request
        self.logger.error("request failed url=%s error=%s", request.url, failure.value)

    def closed(self, reason):
        self.logger.info(
            "087_gzw_xinjiang_gov_cn closed reason=%s stats=%s truncated_pages=%s",
            reason,
            self._stats,
            self._truncated_pages,
        )
