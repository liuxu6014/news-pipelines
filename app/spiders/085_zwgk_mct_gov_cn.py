"""'文化和旅游部'（'政策机构'）独立 XPath 爬虫。

站点：'https://zwgk.mct.gov.cn/'（政府信息公开目录）与 'https://www.mct.gov.cn/whzx/'（信息发布）。

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy、lxml 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测）：
- 入口 'https://zwgk.mct.gov.cn/' 只返回 JS ``location.replace("./zfxxgkml/")``，
  Scrapy 不会执行 JS，因此入口直接使用 ``/zfxxgkml/``。
- 政府信息公开列表：``/zfxxgkml/.../index_3081.html``，条目为
  ``ul.mesgopen2 > li > a`` + ``span.date``；分页 ``index_3081_N.html``。
- 政策法规子栏目：``/zfxxgkml/zcfg/{fl,xzfg,bmgz,gfxwj}/index.html``，条目为
  ``ul.r_content_2022 > li``（标题在 ``p.p1 a``），分页 ``index_N.html``。
- 文旅部信息发布：``/whzx/.../index.html|index.htm``，条目有两种模板：
  ``div.bt-mod-wzpb-05 li``（``span.list_time_h``）与 ``table tr > td.bt_time``；
  分页 ``index_N.html|htm``。
- 详情页三种模板：
  1) ``div.main_htmlcon``（部门规章/规范性文件等公文）；
  2) ``div.gsj_htmlcon_bot``（统计数据类政务信息）；
  3) ``div#zoom``（文旅部信息发布新闻）。
  标题：``div.sp_title`` / ``h2.xxgk_title`` / ``meta[name=ArticleTitle]``；
  发布时间：``meta[name=PubDate]`` / ``div.sp_time`` / ``p.pubtime``。
"""

import copy
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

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
# 真实详情页形态：/.../YYYYMM/tYYYYMMDD_NNNNNN.html|htm|shtml
_DETAIL_PATH_RE = re.compile(r"/t\d{8}_\d+\.(?:html?|shtml)$", re.I)
_PAGINATION_RE = re.compile(
    r'createPageHTML\(\s*(\d+)\s*,\s*0\s*,\s*"([^"]+)"\s*,\s*"([^"]+)"\s*\)'
)
_COUNT_PAGE_RE = re.compile(r"countPage\s*=\s*(\d+)")
_TRACKING_KEYS = {
    "spss",
    "spm",
    "_ga",
    "gclid",
    "fbclid",
    "yclid",
    "from",
    "source",
    "share_token",
    "isappinstalled",
    "scene",
}

# ---- 站点 XPath 选择器（均来自真实页面结构）----
LIST_LAYOUTS = (
    # 政府信息公开标准列表
    (
        "//ul[contains(@class,'mesgopen2')]/li",
        ".//a[@href]",
        ".//span[contains(@class,'date')]//text()",
    ),
    # 政策法规子栏目表格列表
    (
        "//ul[contains(@class,'r_content_2022')]/li",
        ".//p[contains(@class,'p1')]//a[@href]",
        "",
    ),
    # 文旅部信息发布 table 模板（焦点新闻/时政要闻/领导活动/图片新闻）
    (
        "//tr[td[contains(@class,'bt_time')]]",
        ".//a[@href]",
        ".//td[contains(@class,'bt_time')]//text()",
    ),
    # 文旅部信息发布 ul 模板（工作信息/直属单位/全国联播/专项工作）
    (
        "//div[contains(@class,'bt-mod-wzpb')]//li[.//a[@href]]",
        ".//a[@href]",
        ".//span[contains(@class,'list_time')]//text()",
    ),
)

DETAIL_TITLE_NODE_XPATH = (
    "//div[contains(@class,'sp_title')]",
    "//h2[contains(@class,'xxgk_title')]",
    "//h1",
)
DETAIL_TITLE_FALLBACK_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//title/text()",
)

# 站点真实正文容器，按优先级命中第一个，禁止用“最长文本节点”猜测。
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'main_htmlcon')]",
    "//div[contains(@class,'gsj_htmlcon_bot')]",
    "//div[@id='zoom']",
)

DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//div[contains(@class,'sp_time')]//text()",
    "//p[contains(@class,'pubtime')]//text()",
    "//div[contains(@class,'sp_time_phone')]//span[contains(@class,'phone_zt2')]//text()",
)

DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@property='dc:date']/@content",
    "//time/@datetime",
    "//time//text()",
)

# 站点当前没有“作者”字段；保留真实可用的 meta 兜底，缺失时输出空字符串。
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)

# 正文中需要剔除的模板噪声（导航、分享、附件、相关阅读、推荐位）。
_JUNK_TAGS = (
    "script",
    "style",
    "noscript",
    "iframe",
    "form",
    "header",
    "nav",
    "aside",
    "footer",
    "button",
    "input",
    "select",
    "textarea",
    "svg",
    "canvas",
    "video",
    "audio",
    "object",
    "embed",
    "link",
    "meta",
    "title",
)
_JUNK_NODE_XPATHS = (
    ".//div[contains(@class,'nyb_fj')]",
    ".//div[contains(@class,'fenxiang')]",
    ".//div[contains(@class,'pages-date')]",
    ".//div[contains(@class,'sxp')]",
    ".//div[contains(@class,'share')]",
    ".//div[contains(@class,'related')]",
    ".//div[contains(@class,'recommend')]",
    ".//div[contains(@class,'comment')]",
    ".//div[contains(@class,'sidebar')]",
)

# (列表页 URL, 栏目名)。栏目均来自首页/栏目页真实导航，导航/办事服务/专题广告未列入。
# 入口 /zfxxgkml/ 本身只是导航门户（右栏“最新发布”是各子栏目聚合），不解析，避免重复归类。
_SECTIONS = (
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/463/index_3081.html", "政策解读"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/464/index_3081.html", "规划计划"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/465/index_3081.html", "统计信息"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/466/468/index_3081.html", "行政许可"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/466/470/index_3081.html", "行政事业性收费项目"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/471/index_3081.html", "行业标准"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/472/475/index_3081.html", "政务公开"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/472/476/index_3081.html", "建议提案答复"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/480/481/index_3081.html", "公务员招考录用"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/480/482/index_3081.html", "人才管理"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/483/484/index_3081.html", "预算决算"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/483/486/index_3081.html", "政府集中采购"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/488/index_3081.html", "文艺事业"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/489/index_3081.html", "公共服务"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/490/index_3081.html", "科技教育"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/491/index_3081.html", "非物质文化遗产"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/494/index_3081.html", "产业发展"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/495/index_3081.html", "资源开发"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/496/index_3081.html", "市场管理"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/522/index_3081.html", "文化市场综合执法"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/518/index_3081.html", "交流合作"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/447/521/index_3081.html", "其他"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/504/index_3081.html", "决议决定"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/505/index_3081.html", "部令"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/506/index_3081.html", "公报"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/507/index_3081.html", "公告"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/508/index_3081.html", "通告"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/509/index_3081.html", "意见"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/510/index_3081.html", "通知"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/511/index_3081.html", "通报"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/512/index_3081.html", "报告"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/513/index_3081.html", "批复"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/514/index_3081.html", "函"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/503/515/index_3081.html", "其他"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/zcfg/fl/", "法律"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/zcfg/xzfg/", "行政法规"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/zcfg/bmgz/", "部门规章"),
    ("https://zwgk.mct.gov.cn/zfxxgkml/zcfg/gfxwj/", "规范性文件"),
    ("https://www.mct.gov.cn/whzx/szyw/", "时政要闻"),
    ("https://www.mct.gov.cn/whzx/whyw/", "焦点新闻"),
    ("https://www.mct.gov.cn/whzx/ldhd/", "领导活动"),
    ("https://www.mct.gov.cn/whzx/bnsj/", "工作信息"),
    ("https://www.mct.gov.cn/whzx/zsdw/", "直属单位"),
    ("https://www.mct.gov.cn/whzx/qgwhxxlb/", "全国联播"),
    ("https://www.mct.gov.cn/whzx/tpxw/", "图片新闻"),
    ("https://www.mct.gov.cn/whzx/zxgz/", "专项工作"),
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


def _first_text(selector, xpaths):
    for xpath in xpaths:
        for value in selector.xpath(xpath).getall():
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
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    try:
        return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _is_tracking_key(key):
    key = (key or "").lower()
    return key.startswith("utm_") or key in _TRACKING_KEYS


def _normalize_url(url):
    """规范化 URL：https、去 fragment、去跟踪参数、压缩重复斜杠、去末尾斜杠。"""
    if not url:
        return ""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    host = parts.netloc.lower()
    scheme = "https" if host.endswith("mct.gov.cn") else parts.scheme
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    query = urlencode(
        [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking_key(key)]
    )
    return urlunsplit((scheme, host, path, query, ""))


def _sanitize_fragment(node):
    """复制正文节点并剔除脚本/导航/分享/附件/推荐位，返回 (纯文本, HTML)。"""
    if node is None:
        return "", ""
    try:
        root = copy.deepcopy(node.root)
    except Exception:  # 深拷贝失败时退回原始节点
        return _node_text(node), (node.get() or "")
    etree.strip_elements(root, *_JUNK_TAGS, with_tail=False)
    # 被注释掉的模板（如 <!-- <script>…</script> -->）以注释节点留在树里，
    # html_to_markdown 会把注释文本当成正文输出，必须在转 Markdown 前删除。
    for child in list(root.iter()):
        if not isinstance(child.tag, str):
            parent = child.getparent()
            if parent is not None:
                parent.remove(child)
    for xpath in _JUNK_NODE_XPATHS:
        for junk in root.xpath(xpath):
            parent = junk.getparent()
            if parent is not None:
                parent.remove(junk)
    text = _clean(" ".join(root.itertext()))
    fragment = etree.tostring(root, method="html", encoding="unicode")
    return text, fragment


_SYNCED_SECTION_URLS = [
    'https://zwgk.mct.gov.cn/',
    'https://www.mct.gov.cn/hdjl/xwfbh/',
    'https://zwgk.mct.gov.cn/zfxxgkml/447/518/519/index_3081.html',
    'https://zwgk.mct.gov.cn/zfxxgkml/447/518/520/index_3081.html',
]

class XPathZwgkMctGovCnSpider(scrapy.Spider):
    name = "085_zwgk_mct_gov_cn"
    site_id = "zwgk.mct.gov.cn"
    site_name = "文化和旅游部"
    site_type = "gov"
    language = "zh-CN"
    source_title = "文化和旅游部"
    source_name = "文化和旅游部"
    source_category = "政策机构"
    source_site = "https://zwgk.mct.gov.cn/"
    allowed_domains = ["mct.gov.cn"]
    entry_url = "https://zwgk.mct.gov.cn/zfxxgkml/"
    section_urls = [url for url, _name in _SECTIONS]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["mct.gov.cn", "*.mct.gov.cn"],
        # 实测 www.mct.gov.cn 会按 TLS 指纹直接断开 Twisted 连接，curl_cffi 指纹可正常 200；
        # zwgk.mct.gov.cn 用默认下载器可正常访问，无需走 curl_cffi。
        "CURL_CFFI_HOSTS": ["www.mct.gov.cn"],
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

    # 每个栏目显式分页上限；超过时记录被截断页数，不使用全局 URL 预算。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_pages = set()
        self._seen_articles = set()
        self._section_titles = {_normalize_url(url): name for url, name in _SECTIONS}
        self._counters = {}

    def _inc(self, key, value=1):
        self._counters[key] = self._counters.get(key, 0) + value
        stats = getattr(getattr(self, "crawler", None), "stats", None)
        if stats is not None:
            stats.inc_value(f"zwgk_mct/{key}", value)

    def closed(self, reason):
        self.logger.info("085_zwgk_mct_gov_cn finished (%s): %s", reason, self._counters)

    async def start(self):
        for url, section in _SECTIONS:
            key = _normalize_url(url)
            if key in self._seen_pages:
                continue
            self._seen_pages.add(key)
            yield scrapy.Request(url, callback=self.parse, meta={"section": section, "depth": 0})

    def parse(self, response):
        section = response.meta.get("section") or self._section_name(response.url)
        try:
            self._inc("list_pages")
            for href, title, list_date in self._iter_list_items(response):
                try:
                    url = _normalize_url(urljoin(response.url, href))
                    if not url:
                        self._inc("invalid_links")
                        continue
                    if not self._same_host(url):
                        self._inc("external_links")
                        continue
                    if not self._is_article(url):
                        continue
                    if url in self._seen_articles:
                        self._inc("article_duplicates")
                        continue
                    self._seen_articles.add(url)
                    self._inc("article_enqueued")
                    yield scrapy.Request(
                        url,
                        callback=self.parse_detail,
                        meta={"section": section, "list_title": title, "list_date": list_date},
                    )
                except Exception:  # 单条记录失败不影响整页
                    self._inc("list_item_errors")
                    self.logger.exception("list item failed on %s", response.url)
            yield from self._enqueue_pages(response, section)
        except Exception:  # 单页失败不影响其它栏目
            self._inc("list_page_errors")
            self.logger.exception("list page failed: %s", response.url)

    def parse_detail(self, response):
        try:
            self._inc("detail_pages")
            title = self._extract_title(response)
            if not title:
                title = _clean(response.meta.get("list_title"))
            if not title:
                self._inc("dropped_no_title")
                self.logger.warning("no title: %s", response.url)
                return

            content_text, content_html = self._extract_content(response)
            if not content_html:
                self._inc("dropped_no_content")
                self.logger.warning("no content container: %s", response.url)
                return
            if len(content_text) < self.min_content_length:
                self._inc("dropped_short_content")
                self.logger.warning("short content (%d chars): %s", len(content_text), response.url)
                return

            content_md = html_to_markdown(content_html, response.url)
            if not content_md.strip():
                content_md = content_text
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(response.meta.get("list_date"))
            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            section = response.meta.get("section") or self._section_name(response.url)
            domain = (urlsplit(response.url).hostname or "").lower().removeprefix("www.")

            self._inc("items_scraped")
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content_text,
                "content_md": content_md,
                "summary": content_text[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": f"{self.source_category}·{section}" if section else self.source_category,
                "domain": domain,
            }
        except Exception:  # 单篇失败不影响后续文章
            self._inc("detail_errors")
            self.logger.exception("detail page failed: %s", response.url)

    def _iter_list_items(self, response):
        """按真实列表模板解析 (href, title, list_date)；命中一种模板即停止。"""
        for item_xpath, link_xpath, date_xpath in LIST_LAYOUTS:
            nodes = response.xpath(item_xpath)
            if not nodes:
                continue
            for node in nodes:
                links = node.xpath(link_xpath)
                if not links:
                    continue
                link = links[0]
                href = (link.xpath("@href").get() or "").strip()
                title = _clean(link.xpath("@title").get() or _node_text(link))
                date_text = _first_text(node, (date_xpath,)) if date_xpath else ""
                if href and title:
                    yield href, title, date_text
            return

    def _enqueue_pages(self, response, section):
        """显式分页：解析 createPageHTML 的页数/文件名/扩展名，生成 index_N 页面。"""
        count, base, ext = self._pagination_info(response)
        if count <= 1 or not base or not ext:
            return
        limit = min(count, self.max_pages_per_section)
        if count > self.max_pages_per_section:
            self._inc("sections_truncated")
            self.logger.warning(
                "pagination truncated at %d/%d pages: %s", limit, count, response.url
            )
        parts = urlsplit(response.url)
        directory = parts.path.rsplit("/", 1)[0] + "/"
        for page in range(1, limit):
            page_url = urlunsplit(
                (parts.scheme, parts.netloc, f"{directory}{base}_{page}.{ext}", "", "")
            )
            key = _normalize_url(page_url)
            if not key or key in self._seen_pages:
                continue
            self._seen_pages.add(key)
            self._inc("pagination_enqueued")
            yield scrapy.Request(
                page_url,
                callback=self.parse,
                meta={"section": section, "depth": response.meta.get("depth", 0) + 1},
            )

    @staticmethod
    def _pagination_info(response):
        text = response.text or ""
        match = _PAGINATION_RE.search(text)
        if match:
            return int(match.group(1)), match.group(2), match.group(3)
        match = _COUNT_PAGE_RE.search(text)
        if not match:
            return 0, "", ""
        filename = urlsplit(response.url).path.rsplit("/", 1)[-1]
        name_match = re.match(r"^(.*?)(?:_\d+)?\.(html?|shtml)$", filename, re.I)
        if not name_match:
            return 0, "", ""
        return int(match.group(1)), name_match.group(1), name_match.group(2).lower()

    @staticmethod
    def _extract_title(response):
        # sp_title 等标题节点可能把后半句放在嵌套 div 里，必须取节点全文而不是首个文本节点。
        for xpath in DETAIL_TITLE_NODE_XPATH:
            for node in response.xpath(xpath):
                text = _node_text(node)
                if text:
                    return text
        for xpath in DETAIL_TITLE_FALLBACK_XPATH:
            for value in response.xpath(xpath).getall():
                text = _clean(value)
                if text:
                    return text
        return ""

    def _extract_content(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                text, fragment = _sanitize_fragment(node)
                if len(text) >= 40 and fragment.strip():
                    return text, fragment
        return "", ""

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH + DEFAULT_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        visible = " ".join(
            response.xpath(
                "//body//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
            ).getall()
        )
        for match in re.finditer(
            r"(?:发布时间|发布日期|发布于|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            visible,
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

    def _section_name(self, url):
        return self._section_titles.get(_normalize_url(url), "")

    def _same_host(self, url):
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    @staticmethod
    def _is_article(url):
        path = urlsplit(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_DETAIL_PATH_RE.search(path))
