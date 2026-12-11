"""教育部（www.moe.gov.cn）独立 XPath 爬虫。

站点：http://www.moe.gov.cn/
本脚本自包含全部列表页抓取、分页、详情解析逻辑，只依赖 scrapy 与
app.html_markdown（HTML→Markdown），不继承任何项目级通用基类，全部使用
XPath 选择器。

真实结构（已在 run_state/probe/084_moe_gov_cn/ 抓样验证）：
- 频道列表：``//ul[@id="list"]/li``，每条 ``a[href]`` + ``span`` 日期；
  图解教育/图说新闻用 ``//div[@id="list"]//li``；教育部文件 WAS 检索页用
  ``//div[contains(@class,"gongkai_wenjian")]//li``。
- 静态分页：``index_1.html`` 起（第 2 页 = index_1.html），页码由页面内
  ``wcmid``/``wasid``/``recordCount``/``pageSize`` 或 ``countPage`` 决定。
- WAS 接口分页（第 26 页起或检索页）：``/was5/web/search``，
  ``channelid=wasid&chnlid=wcmid&page=N``；检索页为 ``?channelid=239993&page=N``。
- 详情正文：``div#downloadContent``（文件类）或 ``div.TRS_Editor``（新闻类），
  图片图集为 ``div.moe-pics-box``。
- 标题/作者/时间/来源：``meta[name=ArticleTitle|author|PubDate|publishdate|source]``。
"""
import math
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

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
_TEXT_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_ARTICLE_PATH_RE = re.compile(r"/t[0-9A-Za-z]+_\d+\.s?html?$", re.I)
_EXCLUDE_PATH_RE = re.compile(r"^/jyb_sy/(?:s363[0-9]|sy_wb)/", re.I)
_JS_REDIRECT_RE = re.compile(
    r"(?:window\.)?location(?:\.replace)?\s*\(\s*['\"]([^'\"]+)['\"]\s*\)"
    r"|location\.href\s*=\s*['\"]([^'\"]+)['\"]",
    re.I,
)
_RECORD_COUNT_RE = re.compile(r"recordCount\s*=\s*(\d+)")
_PAGE_SIZE_RE = re.compile(r"pageSize\s*=\s*(\d+)")
_COUNT_PAGE_RE = re.compile(r"countPage\s*=\s*(\d+)")
_WCMID_RE = re.compile(r"wcmid\s*=\s*(\d+)")
_WASID_RE = re.compile(r"wasid\s*=\s*(\d+)")

# 频道列表项（按真实模板，从具体到通用）。
LIST_ITEM_XPATHS = (
    '//ul[@id="list"]/li',
    '//div[@id="list"]//li',
    '//div[contains(@class,"gongkai_wenjian")]//li',
)
# 详情正文容器：文件类 / 新闻类 / 图集类，均为站点真实容器，不做“最长文本”猜测。
CONTENT_XPATHS = (
    '//div[@id="downloadContent"]',
    '//div[contains(@class,"TRS_Editor")]',
    '//div[@id="TRS_AUTOADD"]',
    '//div[@id="UCAP-CONTENT"]',
    '//div[contains(@class,"moe-pics-box")]',
)
TITLE_XPATHS = (
    "//meta[@name='ArticleTitle']/@content",
    "//h1//text()",
)
AUTHOR_XPATHS = (
    "//meta[@name='author']/@content",
    "//meta[@name='Author']/@content",
    "//meta[@name='article:author']/@content",
)
DATE_XPATHS = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='publishdate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
    "//time/@datetime",
    "//time//text()",
)
SOURCE_XPATHS = (
    "//meta[@name='source']/@content",
    "//meta[@name='Source']/@content",
)
# 正文容器内部需要剔除的噪声（分享、收藏、相关阅读、评论、面包屑等）。
JUNK_MARKERS = (
    "share",
    "shoucang",
    "favorites",
    "related",
    "recommend",
    "comment",
    "sidebar",
    "breadcrumb",
    "crumb",
    "moe-detail-shuxing",
    "jyb_pic_bigshow_num",
    "advert",
    "advertisement",
    "print-btn",
)
TRACKING_PARAMS = frozenset(
    {
        "spss",
        "from",
        "isappinstalled",
        "scene",
        "clicktime",
        "enterid",
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
    }
)
ALLOWED_HOSTS = frozenset({"www.moe.gov.cn", "moe.gov.cn"})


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


def _search_int(pattern, text):
    match = pattern.search(text or "")
    return int(match.group(1)) if match else 0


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


def _drop_element(element):
    parent = element.getparent()
    if parent is not None:
        parent.remove(element)


def _clean_content_html(html_fragment):
    """剔除正文容器内的脚本/导航/分享/推荐等噪声，返回干净的 HTML 片段。"""
    if not html_fragment:
        return ""
    try:
        root = lxml_html.fromstring(html_fragment)
    except (etree.ParserError, ValueError):
        return html_fragment
    strip_tags = (
        ".//script|.//style|.//noscript|.//iframe|.//form|.//button|.//input"
        "|.//nav|.//aside|.//footer"
    )
    for element in root.xpath(strip_tags):
        _drop_element(element)
    for element in root.xpath(".//*[@class or @id]"):
        marker = ((element.get("class") or "") + " " + (element.get("id") or "")).lower()
        if any(token in marker for token in JUNK_MARKERS):
            _drop_element(element)
    return etree.tostring(root, encoding="unicode", method="html")


_SYNCED_SECTION_URLS = [
    'http://www.moe.gov.cn/jyb_zzjg/moe_349/',
    'http://www.moe.gov.cn/jyb_sy/China_Language/',
    'http://www.moe.gov.cn/jyb_zzjg/moe_347/',
    'http://www.moe.gov.cn/s78/A25/',
    'http://www.moe.gov.cn/jyb_xwfb/',
    'http://www.moe.gov.cn/jyb_xwfb/xw_fbh/',
    'http://www.moe.gov.cn/jyb_xwfb/xw_zt/',
    'http://www.moe.gov.cn/jyb_xxgk/',
    'http://www.moe.gov.cn/jyb_xxgk/xxgk/zhinan/',
    'http://www.moe.gov.cn/jyb_hygq/',
    'http://www.moe.gov.cn/jyb_sjzl/',
    'http://www.moe.gov.cn/jyb_xxgk/gk_gbgg/moe_0/',
    'http://www.moe.gov.cn/jyb_sjzl/moe_560/',
    'http://www.moe.gov.cn/jyb_sy/shizheng/',
    'http://www.moe.gov.cn/s78/A01/',
    'http://www.moe.gov.cn/s78/A02/',
    'http://www.moe.gov.cn/s78/A03/',
    'http://www.moe.gov.cn/s78/A27/',
    'http://www.moe.gov.cn/s78/A04/',
    'http://www.moe.gov.cn/s78/A05/',
    'http://www.moe.gov.cn/jyb_xxgk/s5743/s5744/',
    'http://www.moe.gov.cn/jyb_xxgk/xxgk/neirong/caizheng/',
    'http://www.moe.gov.cn/jyb_xxgk/xxgk/neirong/renshi/jiangli/',
    'http://www.moe.gov.cn/jyb_xxgk/xxgk/neirong/guihua/jyfzgh_fzghbz/',
    'http://www.moe.gov.cn/jyb_xxgk/xxgk/neirong/tongji/jytj_lxsj/',
]

class XPathMoeGovCnSpider(scrapy.Spider):
    name = "084_moe_gov_cn"
    site_id = "moe.gov.cn"
    site_name = "教育部"
    site_type = "gov"
    language = "zh-CN"
    source_title = "教育部"
    source_name = "教育部"
    source_category = "政策机构"
    source_site = "http://www.moe.gov.cn/"
    # 仅放行 www.moe.gov.cn / moe.gov.cn，en/ru/jp/de/fr 等外语子站不抓。
    allowed_domains = ["moe.gov.cn"]
    entry_url = "http://www.moe.gov.cn/"
    # 新闻、公告、动态、政策、要闻类栏目（来自站点 sitemap 与真实频道页探测）。
    section_urls = [
        "http://www.moe.gov.cn/jyb_xwfb/gzdt_gzdt/",  # 工作动态
        "http://www.moe.gov.cn/jyb_sy/sy_jyyw/",  # 教育要闻
        "http://www.moe.gov.cn/jyb_xwfb/s5147/",  # 媒体聚焦
        "http://www.moe.gov.cn/jyb_xwfb/s5148/",  # 教育评论
        "http://www.moe.gov.cn/jyb_xwfb/s6192/s222/",  # 地方工作动态（战线联播）
        "http://www.moe.gov.cn/jyb_xwfb/xw_ggqy/",  # 改革前沿
        "http://www.moe.gov.cn/jyb_zzjg/huodong/",  # 领导活动
        "http://www.moe.gov.cn/jyb_xwfb/s7600/",  # 图解教育
        "http://www.moe.gov.cn/jyb_xwfb/s5984/",  # 图说新闻
        "http://www.moe.gov.cn/jyb_xwfb/s271/",  # 政策解读
        "http://www.moe.gov.cn/jyb_hygq/s248/",  # 征求意见
        "http://www.moe.gov.cn/jyb_xxgk/s5743/",  # 公告公示
        "http://www.moe.gov.cn/jyb_xxgk/moe_1777/moe_1778/",  # 中央文件
        "http://www.moe.gov.cn/jyb_sjzl/sjzl_zcfg/zcfg_jyfl/",  # 教育法律
        "http://www.moe.gov.cn/jyb_sjzl/sjzl_zcfg/zcfg_jyxzfg/",  # 教育行政法规
        "http://www.moe.gov.cn/jyb_sjzl/sjzl_zcfg/zcfg_jybmgz/",  # 教育部门规章
        "http://www.moe.gov.cn/jyb_sjzl/sjzl_zcfg/zcfg_gdxxzch/",  # 高等学校章程
        "http://www.moe.gov.cn/jyb_sjzl/s6008/",  # 教育部令
        "http://www.moe.gov.cn/jyb_sjzl/s3165/",  # 教育部简报
        "http://www.moe.gov.cn/jyb_sjzl/sjzl_fztjgb/",  # 教育发展统计公报
        "http://www.moe.gov.cn/jyb_sjzl/sjzl_jfzxgg/",  # 教育经费执行公告
        "http://www.moe.gov.cn/jyb_sy/sy_rdjj/",  # 热点聚焦
        "http://www.moe.gov.cn/jyb_xwfb/s6052/",  # 时政要闻（页面会 JS 跳转 moe_838）
        "http://www.moe.gov.cn/was5/web/search?channelid=239993",  # 最新文件（教育部文件）
    ]
    start_urls = section_urls
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["moe.gov.cn", "*.moe.gov.cn"],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 30,
        "RETRY_TIMES": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每栏目分页安全上限；达到上限记录被截断页数。
    max_pages_per_section = 200
    # 该模板第 2~25 页为静态 index_N.html，第 26 页起走 WAS 接口。
    static_page_limit = 25
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._paginated_sections = set()

    async def start(self):
        for url in self.start_urls:
            normalized = self._normalize_url(url, is_section=True)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self.on_error,
                meta={"section_url": normalized, "page": 1},
            )

    def on_error(self, failure):
        self._inc("moe/request_errors")
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))

    def parse(self, response):
        section_url = response.meta.get("section_url") or self._normalize_url(
            response.url, is_section=True
        )
        page = int(response.meta.get("page", 1))
        try:
            self._inc("moe/list_pages")

            # 少数频道返回 <script>window.location.replace('./moe_838/')</script>。
            redirect = self._js_redirect(response)
            if redirect and len(response.body) < 2000 and not response.meta.get("redirect_followed"):
                target = urljoin(response.url, redirect)
                if self._same_host(target):
                    yield scrapy.Request(
                        target,
                        callback=self.parse,
                        errback=self.on_error,
                        meta={
                            "section_url": section_url,
                            "page": page,
                            "redirect_followed": True,
                        },
                    )
                    return

            for href, title, list_date in self._iter_list_items(response):
                try:
                    article_url = self._normalize_url(urljoin(response.url, href))
                    if not self._is_article_url(article_url):
                        continue
                    if article_url in self._seen_articles:
                        continue
                    self._seen_articles.add(article_url)
                    # 先发详情请求，再排分页，避免大批分页把详情挤到超时之后。
                    yield scrapy.Request(
                        article_url,
                        callback=self.parse_detail,
                        errback=self.on_error,
                        priority=10,
                        meta={"list_title": title, "list_date": list_date},
                    )
                except Exception:
                    self._inc("moe/item_parse_errors")
                    self.logger.exception("list item failed: %s", response.url)

            if page == 1 and not response.meta.get("from_pagination"):
                yield from self._schedule_pagination(response, section_url)
        except Exception:
            self._inc("moe/parse_errors")
            self.logger.exception("parse failed: %s", response.url)

    def parse_detail(self, response):
        try:
            self._inc("moe/detail_pages")
            node = self._extract_content_node(response)
            if node is None:
                self._inc("moe/dropped_no_content")
                self.logger.warning("no content container: %s", response.url)
                return
            cleaned_html = _clean_content_html(node.get() or "")
            content = html_plain_text(cleaned_html)
            if len(content) < self.min_content_length:
                self._inc("moe/dropped_short_content")
                self.logger.warning("short content (%d chars): %s", len(content), response.url)
                return
            title = self._extract_title(response)
            if not title:
                self._inc("moe/dropped_no_title")
                self.logger.warning("no title: %s", response.url)
                return
            content_md = html_to_markdown(cleaned_html, response.url)
            images = html_images(cleaned_html, response.url)
            host = (urlsplit(response.url).hostname or "").lower()
            self._inc("moe/items_yielded")
            yield {
                "title": title,
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_publish_time(response),
                "author": self._extract_author(response),
                "source": self._extract_source(response),
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": host.removeprefix("www."),
            }
        except Exception:
            self._inc("moe/detail_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    # -- 列表与分页 ---------------------------------------------------------

    def _iter_list_items(self, response):
        if response.meta.get("from_api"):
            nodes = response.xpath("//li[.//a[@href]]")
        else:
            nodes = []
            for xpath in LIST_ITEM_XPATHS:
                nodes = response.xpath(xpath)
                if nodes:
                    break
            if not nodes:
                nodes = response.xpath("//li[.//a[@href]]")
        seen_local = set()
        for node in nodes:
            link = (node.xpath(".//a/@href").get() or "").strip()
            if not link or link in seen_local:
                continue
            seen_local.add(link)
            title = _clean(
                node.xpath(".//a/@title").get()
                or node.xpath(".//img/@alt").get()
                or node.xpath(".//a//text()").get()
                or _node_text(node)
            )
            list_date = _clean(
                node.xpath("./span/text()").get() or node.xpath(".//span/text()").get() or ""
            )
            yield link, title, list_date

    def _schedule_pagination(self, response, section_url):
        key = self._normalize_url(section_url, is_section=True)
        if key in self._paginated_sections:
            return
        self._paginated_sections.add(key)

        html = response.text or ""
        record_count = _search_int(_RECORD_COUNT_RE, html)
        page_size = _search_int(_PAGE_SIZE_RE, html) or 20
        count_page = _search_int(_COUNT_PAGE_RE, html)
        if not count_page and record_count:
            count_page = max(1, math.ceil(record_count / max(page_size, 1)))
        if count_page <= 1:
            return

        total_pages = min(count_page, self.max_pages_per_section)
        if count_page > total_pages:
            self._inc("moe/truncated_pages", count_page - total_pages)
            self._inc("moe/sections_truncated")
            self.logger.warning(
                "section truncated: %s pages %d/%d", section_url, total_pages, count_page
            )

        wcmid = _search_int(_WCMID_RE, html)
        wasid = _search_int(_WASID_RE, html)
        # 有些栏目首页是 <script> 跳转到子目录或 WAS 检索页，分页必须相对
        # 最终落地的 response.url 构造；section_url 仅作为去重/统计的栏目键。
        base_url = response.url or section_url
        query_mode = "channelid=" in base_url and "chnlid=" not in base_url

        for page in range(2, total_pages + 1):
            from_api = False
            if wcmid and wasid:
                if page <= self.static_page_limit:
                    target = urljoin(base_url, f"index_{page - 1}.html")
                else:
                    target = urljoin(
                        base_url,
                        f"/was5/web/search?channelid={wasid}&chnlid={wcmid}&page={page}",
                    )
                    from_api = True
            elif query_mode:
                target = self._add_page_param(base_url, page)
            else:
                target = urljoin(base_url, f"index_{page - 1}.html")

            normalized = self._normalize_url(target, is_section=True)
            if normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                target,
                callback=self.parse,
                errback=self.on_error,
                # 详情优先；分页越低页越先，避免 LIFO 队列先啃最老的分页。
                priority=-10 - min(page, 190),
                meta={
                    "section_url": key,
                    "page": page,
                    "from_pagination": True,
                    "from_api": from_api,
                },
            )

    @staticmethod
    def _add_page_param(url, page):
        parts = urlsplit(url)
        params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "page"]
        params.append(("page", str(page)))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), ""))

    @staticmethod
    def _js_redirect(response):
        match = _JS_REDIRECT_RE.search(response.text or "")
        if not match:
            return ""
        return (match.group(1) or match.group(2) or "").strip()

    # -- URL 规范化与判定 ---------------------------------------------------

    def _normalize_url(self, url, is_section=False):
        if not url:
            return ""
        parts = urlsplit(url.strip())
        scheme = parts.scheme or "http"
        path = parts.path or "/"
        last_segment = path.rsplit("/", 1)[-1]
        if is_section and not path.endswith("/") and "." not in last_segment and "search" not in path:
            path += "/"
        query = urlencode(
            [
                (key, value)
                for key, value in parse_qsl(parts.query, keep_blank_values=True)
                if key.lower() not in TRACKING_PARAMS and not key.lower().startswith("utm_")
            ],
            doseq=True,
        )
        return urlunsplit((scheme, parts.netloc, path, query, ""))

    def _same_host(self, url):
        host = (urlsplit(url).hostname or "").lower()
        return host in ALLOWED_HOSTS

    def _is_article_url(self, url):
        if not self._same_host(url):
            return False
        path = urlsplit(url).path
        if not path or path == "/" or _BINARY_EXT.search(path):
            return False
        if _EXCLUDE_PATH_RE.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.search(path))

    # -- 详情字段 -----------------------------------------------------------

    def _extract_content_node(self, response):
        for xpath in CONTENT_XPATHS:
            for node in response.xpath(xpath):
                if _node_text(node):
                    return node
        return None

    def _extract_title(self, response):
        title = _first_text(response, TITLE_XPATHS) or _clean(response.meta.get("list_title"))
        if not title:
            title = _clean(response.xpath("//title/text()").get())
        title = re.split(r"\s*[-–—]\s*中华人民共和国教育部", title)[0].strip()
        return title[:300]

    def _extract_author(self, response):
        return _first_text(response, AUTHOR_XPATHS)

    def _extract_source(self, response):
        return _first_text(response, SOURCE_XPATHS) or self.source_name

    def _extract_publish_time(self, response):
        for xpath in DATE_XPATHS:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        normalized = _normalize_date(response.meta.get("list_date", ""))
        if normalized:
            return normalized
        for match in _TEXT_DATE_RE.finditer((response.text or "")[:30000]):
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

    def _inc(self, key, count=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)
