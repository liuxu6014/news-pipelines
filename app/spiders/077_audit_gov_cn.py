"""'审计署'（'政策机构'）独立 XPath 爬虫。

站点：'https://www.audit.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 抓取验证）：
- 栏目列表页形如 ``/n4/n18/index.html``，列表项为
  ``dl > dt.fl > a[@href][@title]``，图片栏目为 ``dl > a[@href][@title] > dt.fl``。
- 分页为服务端静态页 ``index_{组件号}_{N}.html``，页码从 1（最旧）到 N-1，
  ``index.html`` 为最新一页；脚本在 ``td[id^=pag_] > script`` 中给出 purl 与 maxPageNum。
- 详情页形如 ``/n4/n18/c10837223/content.html``（含更深层
  ``/n6/n36/n10083822/c10090468/content.html``），正文容器为 ``div#textSize``，
  标题为 ``div.con-article-title`` / ``meta[name=ArticleTitle]``，
  时间为 ``meta[name=PubDate]`` 或 ``dd.fb-time``，作者为 ``meta[name=Author]``。
"""
import copy
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# 去掉常见跟踪参数；站点正文 URL 本身不带 query。
_TRACKING_PARAM_RE = re.compile(
    r"^(?:utm_|spss|from$|source$|share$|wxshare|scene$|clicktime|timestamp$|_$)", re.I
)
# 审计署详情 URL 以 /c<数字>/content.html 结尾（可位于多层栏目路径下）。
_DETAIL_PATTERN = re.compile(r"/c\d+/content\.(?:html?|shtml)$", re.I)

# ---- 站点 XPath 选择器（均已用真实页面验证）----
# 普通列表：dl > dt.fl > a；图片列表：dl > a[title] > dt.fl。
LIST_ITEM_XPATH = (
    "//dl[.//dt[@class='fl']]/dt[@class='fl']/a[@href]"
    " | //dl[.//dt[@class='fl']]/a[@href][@title]"
)
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//div[contains(@class,'con-article-title')]//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='textSize']",
    "//div[contains(@class,'con-article-txt-box')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//div[contains(@class,'con-attribute-box')]//dd[contains(@class,'fb-time')]/text()",
)
DETAIL_AUTHOR_XPATH = ("//meta[@name='Author']/@content",)

# 已从首页导航与真实栏目页确认的新闻/公告/动态/政策/要闻栏目。
# 上述栏目均使用同一套列表结构（dl > dt.fl > a）与 index_{组件号}_{N} 分页。
# 首页“重点推荐”(n4/n10224811) 属推荐位、信息公开门户(n11/*)无非列表结构，均不纳入。
SECTION_URLS = (
    "https://www.audit.gov.cn/n4/n18/index.html",  # 时政要闻
    "https://www.audit.gov.cn/n4/n19/index.html",  # 审计要闻
    "https://www.audit.gov.cn/n4/n20/index.html",  # 审计动态
    "https://www.audit.gov.cn/n4/n21/index.html",  # 图文视频
    "https://www.audit.gov.cn/n4/n1542/index.html",  # 媒体视点
    "https://www.audit.gov.cn/n4/n24/index.html",  # 对外交流
    "https://www.audit.gov.cn/n5/n25/index.html",  # 审计署公告及解读
    "https://www.audit.gov.cn/n5/n26/index.html",  # 审计署报告及解读
    "https://www.audit.gov.cn/n6/n36/index.html",  # 法律法规
    "https://www.audit.gov.cn/n6/n38/index.html",  # 党建廉政
    # 审计之窗下的文章栏目（同为 /c<id>/content.html 详情与 dl/dt 列表结构）。
    "https://www.audit.gov.cn/n6/n40/index.html",  # 综合文苑
    "https://www.audit.gov.cn/n6/n570/index.html",  # 审计风采
    "https://www.audit.gov.cn/n6/n1560/index.html",  # 审计故事
    "https://www.audit.gov.cn/n6/n39/index.html",  # 审计科研
    "https://www.audit.gov.cn/n6/n37/index.html",  # 审计知识
    "https://www.audit.gov.cn/n6/n10019363/index.html",  # 审计融媒体
    # 通知通告 / 审计考试：站点公告类栏目。
    "https://www.audit.gov.cn/n8/n28/index.html",  # 通知通告
    "https://www.audit.gov.cn/n8/n29/index.html",  # 审计考试
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace("\u00a0", " ")).strip()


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


def _canonical_url(url):
    """去掉 fragment、跟踪参数与末尾斜杠，用于统一去重。"""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not _TRACKING_PARAM_RE.match(key)
        ]
    )
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", query, ""))


def _content_html(node):
    """复制正文节点并剔除“关闭/打印”表格，避免模板噪声混入正文。"""
    if node is None:
        return ""
    root = copy.deepcopy(node.root)
    for table in root.xpath(".//table[contains(., '关闭') and contains(., '打印')]"):
        parent = table.getparent()
        if parent is not None:
            parent.remove(table)
    return etree.tostring(root, encoding="unicode", method="html")


def _html_text(html_fragment):
    """按段落还原纯文本，保留段落换行。"""
    if not html_fragment:
        return ""
    selector = scrapy.Selector(text=html_fragment)
    blocks = []
    for node in selector.xpath("//p | //h1 | //h2 | //h3 | //h4 | //h5 | //li"):
        text = _node_text(node)
        if text:
            blocks.append(text)
    if blocks:
        return "\n".join(blocks)
    return _node_text(selector)


_SYNCED_SECTION_URLS = [
    'https://www.audit.gov.cn/n4/index.html',
    'https://www.audit.gov.cn/n4/n10224811/index.html',
    'https://www.audit.gov.cn/n5/index.html',
    'https://www.audit.gov.cn/n11/n535/index.html',
    'https://www.audit.gov.cn/gdnps/html/',
    'https://www.audit.gov.cn/n6/index.html',
    'https://www.audit.gov.cn/n7/index.html',
    'https://www.audit.gov.cn/n7/n33/index.html',
    'https://www.audit.gov.cn/n7/n1011/index.html',
    'https://www.audit.gov.cn/n7/n34/index.html',
    'https://www.audit.gov.cn/n10018889/index.html',
    'https://www.audit.gov.cn/n10017770/index.html',
    'https://www.audit.gov.cn/',
    'https://www.audit.gov.cn/n4/n20/n524/index.html',
    'https://www.audit.gov.cn/n4/n20/n526/index.html',
    'https://www.audit.gov.cn/n5/n521/index.html',
    'https://www.audit.gov.cn/n6/n36/n10083873/index.html',
    'https://www.audit.gov.cn/n6/n36/n10083973/index.html',
    'https://www.audit.gov.cn/n6/n36/n10084122/index.html',
    'https://www.audit.gov.cn/n11/n562/index.html',
]

class XPathAuditGovCnSpider(scrapy.Spider):
    name = '077_audit_gov_cn'
    site_id = 'audit.gov.cn'
    site_name = '审计署'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '审计署'
    source_name = '审计署'
    source_category = '政策机构'
    source_site = 'https://www.audit.gov.cn/'
    allowed_domains = ['audit.gov.cn']
    entry_url = 'https://www.audit.gov.cn/'
    section_urls = list(SECTION_URLS)
    start_urls = list(SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # 每个栏目最多翻 200 页（含 index.html 首页），超出部分记录 stats，不做全局 URL 预算。
    max_pages_per_section = 200
    min_content_chars = 80

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['audit.gov.cn', '*.audit.gov.cn'],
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_list_pages = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.section_urls:
            canonical = _canonical_url(url) or url
            self._seen_list_pages.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                errback=self.errback_list,
                meta={"section_url": url, "list_page": 0},
                priority=0,
            )

    # ------------------------------------------------------------------ 列表
    def parse_section(self, response):
        section_url = response.meta.get("section_url") or response.url
        try:
            self._bump("audit/sections_seen")
            yield from self._iter_article_requests(response, section_url)
        except Exception:  # 单页失败不影响整站
            self._bump("audit/list_parse_failed")
            self.logger.exception("section parse failed: %s", response.url)
        try:
            yield from self._iter_pagination_requests(response, section_url)
        except Exception:
            self._bump("audit/pagination_parse_failed")
            self.logger.exception("pagination parse failed: %s", response.url)

    def parse_list_page(self, response):
        section_url = response.meta.get("section_url") or response.url
        try:
            self._bump("audit/list_pages")
            yield from self._iter_article_requests(response, section_url)
        except Exception:
            self._bump("audit/list_parse_failed")
            self.logger.exception("list page parse failed: %s", response.url)

    def _iter_article_requests(self, response, section_url):
        for anchor in response.xpath(LIST_ITEM_XPATH):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href:
                continue
            title = _clean(anchor.xpath("@title").get() or _node_text(anchor))
            url = urljoin(response.url, href)
            if not self._same_host(url):
                continue
            path = urlparse(url).path
            if _BINARY_EXT.search(path) or not _DETAIL_PATTERN.search(path):
                continue
            canonical = _canonical_url(url)
            if not canonical:
                continue
            if canonical in self._seen_articles:
                self._bump("audit/duplicate_articles")
                continue
            self._seen_articles.add(canonical)
            self._bump("audit/articles_enqueued")
            yield scrapy.Request(
                canonical,
                callback=self.parse_detail,
                errback=self.errback_detail,
                meta={"list_title": title, "section_url": section_url},
                priority=10,
            )

    def _iter_pagination_requests(self, response, section_url):
        script = (
            response.xpath(
                "//table[contains(@class,'page-box')]//td[starts-with(@id,'pag_')]/script/text()"
            ).get()
            or ""
        )
        purl_match = re.search(r'var purl="([^"]+)"', script)
        page_numbers = [int(value) for value in re.findall(r"maxPageNum\s*=\s*(\d+)", script)]
        if not purl_match or not page_numbers:
            return
        # maxPageNum 含 index.html 本身；片段页编号为 1 .. total-1，编号越大越新。
        total_pages = max(page_numbers)
        fragment_total = total_pages - 1
        if fragment_total <= 0:
            return
        base = urljoin(response.url, purl_match.group(1).strip())
        if not base:
            return
        cap = max(1, self.max_pages_per_section - 1)
        limit = min(fragment_total, cap)
        truncated = fragment_total - limit
        if truncated > 0:
            self._bump("audit/list_pages_truncated", truncated)
            self.logger.warning(
                "section %s pagination truncated: %d of %d fragment pages skipped",
                section_url,
                truncated,
                fragment_total,
            )
        for page_no in range(fragment_total, fragment_total - limit, -1):
            page_url = f"{base}_{page_no}.html"
            canonical = _canonical_url(page_url)
            if not canonical or canonical in self._seen_list_pages:
                continue
            self._seen_list_pages.add(canonical)
            yield scrapy.Request(
                canonical,
                callback=self.parse_list_page,
                errback=self.errback_list,
                meta={"section_url": section_url, "list_page": page_no},
                priority=0,
            )

    # ------------------------------------------------------------------ 详情
    def parse_detail(self, response):
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            if not title:
                self._bump("audit/detail_missing_title")
                self.logger.warning("detail without title: %s", response.url)
                return

            content_node = self._extract_content_node(response)
            if content_node is None:
                self._bump("audit/detail_missing_content")
                self.logger.warning("detail without content node: %s", response.url)
                return

            content_html = _content_html(content_node)
            content = _html_text(content_html)
            if len(content) < self.min_content_chars:
                self._bump("audit/detail_dropped_short")
                self.logger.info(
                    "detail dropped (content too short, %d chars): %s", len(content), response.url
                )
                return

            content_md = html_to_markdown(content_html, response.url) or content
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response)
            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            self._bump("audit/articles_yielded")
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": _clean(content)[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception:  # 单篇失败不影响后续
            self._bump("audit/detail_parse_failed")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                if _node_text(node):
                    return node
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    # ------------------------------------------------------------------ 工具
    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def _bump(self, key, count=1):
        stats = getattr(self, "crawler", None)
        if stats is not None and getattr(stats, "stats", None) is not None:
            stats.stats.inc_value(key, count)

    def errback_list(self, failure):
        self._bump("audit/list_request_failed")
        self.logger.warning("list request failed: %s", getattr(failure.request, "url", failure))

    def errback_detail(self, failure):
        self._bump("audit/detail_request_failed")
        self.logger.warning(
            "detail request failed: %s", getattr(failure.request, "url", failure)
        )
