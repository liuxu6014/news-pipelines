"""'广东省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'https://gzw.gd.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

结构依据 2026-12-11 真实页面探测：
- 栏目列表页形如 ``/gzyw/index.html`` / ``/221/index.html``；
- 列表条目为 ``//ul[contains(@class,"list")]/li``，li 内 ``span`` 放日期、
  ``a`` 放详情链接与标题；
- 分页为 ``/gzyw/index_2.html`` … ``/gzyw/index_41.html``，页码条为
  ``//div[contains(@class,"page")]//a``，其中 ``a.next`` 指向下一页；
- 详情 URL 形如 ``/gzyw/content/post_4983255.html``；
- 详情正文容器为 ``//div[contains(@class,"content_info")]``；
- 标题在 ``//div[@class="title_info"]``（另有 meta ``ArticleTitle``）；
- 时间与文章来源在 ``//div[contains(@class,"title_info_sub")]``，形如
  ``发布时间：2026-11-20 17:39:54 文章来源：新华社``；
- 站点详情页不展示作者，author 固定输出空字符串，不做编造。
"""
import copy
import re
from datetime import datetime
from html import unescape as _html_unescape
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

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
_SOURCE_RE = re.compile(r"文章来源\s*[:：]\s*(\S+)")

# 跟踪参数：入队前统一剔除，避免同一文章被多次抓取。
_TRACKING_PARAMS = {
    "spss",
    "spm",
    "from",
    "source",
    "share",
    "eqid",
    "clicktime",
    "scene",
    "isappinstalled",
    "click_id",
}
_TRACKING_PREFIXES = ("utm_",)

# ---- 站点 XPath（均来自真实页面）----
LIST_ITEM_XPATH = '//ul[contains(@class,"list")]/li'
LIST_LINK_XPATH = ".//a/@href"
LIST_TITLE_XPATH = ".//a//text()"
LIST_DATE_XPATH = ".//span//text()"
PAGE_NEXT_XPATH = '//div[contains(@class,"page")]//a[contains(@class,"next")]/@href'

DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//div[@class='title_info']//text()",
)
DETAIL_CONTENT_XPATH = ("//div[contains(@class,'content_info')]",)
DETAIL_META_XPATH = ("//div[contains(@class,'title_info_sub')]//text()",)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'title_info_sub')]//text()",
    "//meta[@name='PubDate']/@content",
)
DETAIL_SOURCE_XPATH = ("//meta[@name='ContentSource']/@content",)
# 站点详情页没有作者字段（仅 发布时间 / 文章来源），保持空字符串。
DETAIL_AUTHOR_XPATH = ()
DETAIL_URL_PATTERNS = (r"/content/post_\d+\.html$", r"/content/post_\d+\.shtml$")

# 仅在站点专属正文容器缺失时才使用的兜底候选（按顺序取第一个非空节点，
# 不做“最长文本节点”选择）。
FALLBACK_CONTENT_XPATH = (
    "//div[contains(@class,'TRS_Editor')]",
    "//div[@id='UCAP-CONTENT']",
    "//div[@id='js_content']",
    "//div[@id='article_content']",
    "//div[@id='zoom']",
    "//div[@id='content']",
    "//article",
)

# 正文容器内需要剔除的模板噪音（相关链接/推荐/评论/侧栏等）。
_NOISE_CLASS_XPATH = (
    ".//*[contains(@class,'related') or contains(@class,'recommend') "
    "or contains(@class,'comment') or contains(@class,'share') "
    "or contains(@class,'sidebar')]"
)
_STRIP_TAGS_XPATH = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//form",
)
_NOISE_TEXT_PREFIXES = (
    "相关链接",
    "相关阅读",
    "相关推荐",
    "附件下载",
    "返回顶部",
    "上一篇",
    "下一篇",
)

MIN_CONTENT_LEN = 80
MAX_SECTION_PAGES = 200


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
            # meta 属性偶见二次转义（如 ``&mdash;``），统一还原为可读文本。
            text = _clean(_html_unescape(value))
            if text:
                return text
    return ""


def _normalize_url(url, base_url=""):
    """规范化 URL：解析相对路径、去 fragment、去跟踪参数、统一末尾斜杠。"""
    absolute = urljoin(base_url or "", str(url or "").strip())
    if not absolute:
        return ""
    parts = urlsplit(absolute)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    # 站点全站支持 https；站内列表偶有 http 绝对链接，统一升级避免同一文章
    # 因协议不同被重复入队。
    scheme = "https"
    host = parts.netloc.lower()
    if host.endswith(":80"):
        host = host[:-3]
    elif host.endswith(":443"):
        host = host[:-4]
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered in _TRACKING_PARAMS or lowered.startswith(_TRACKING_PREFIXES):
            continue
        query.append((key, value))
    query.sort()
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urlunsplit((scheme, host, path, urlencode(query), ""))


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


def _pruned_copy(node):
    """复制正文节点并剔除脚本/导航/侧栏/相关链接等模板噪音。"""
    if node is None:
        return None
    # response.xpath() 返回 parsel.Selector；copy 需要底层 lxml 元素。
    element = getattr(node, "root", node)
    clone = copy.deepcopy(element)
    for xpath in _STRIP_TAGS_XPATH:
        for bad in clone.xpath(xpath):
            bad.drop_tree()
    for bad in clone.xpath(_NOISE_CLASS_XPATH):
        bad.drop_tree()
    for block in clone.xpath(".//p|.//div|.//span"):
        text = _clean(block.text_content())
        if text.startswith(_NOISE_TEXT_PREFIXES):
            block.drop_tree()
    return scrapy.Selector(root=clone)


_SYNCED_SECTION_URLS = [
    'http://gzw.gd.gov.cn/hdjlpt',
    'https://gzw.gd.gov.cn/tzgg/',
    'https://gzw.gd.gov.cn/gzyw/',
    'https://gzw.gd.gov.cn/dsgz/',
    'https://gzw.gd.gov.cn/qydt/',
    'https://gzw.gd.gov.cn/dfjs/',
    'https://gzw.gd.gov.cn/zcfg/',
    'https://gzw.gd.gov.cn/zcjd/',
    'https://gzw.gd.gov.cn/xwfbh/',
    'https://gzw.gd.gov.cn/ywzsk/',
    'https://gzw.gd.gov.cn/jcgk/',
    'https://gzw.gd.gov.cn/zxgk/',
    'https://gzw.gd.gov.cn/glgk/',
    'https://gzw.gd.gov.cn/fwgk/',
    'https://gzw.gd.gov.cn/jggk/',
    'https://gzw.gd.gov.cn/zwgk/sjfb/',
    'https://gzw.gd.gov.cn/zwgk/ygzw/',
    'https://gzw.gd.gov.cn/gzndbg/',
    'https://gzw.gd.gov.cn/czyjs/',
    'https://gzw.gd.gov.cn/tjsj/',
    'https://gzw.gd.gov.cn/zdxm/',
    'https://gzw.gd.gov.cn/czyzb/',
    'https://gzw.gd.gov.cn/yjkh/',
    'https://gzw.gd.gov.cn/jshdt/',
    'https://gzw.gd.gov.cn/rmxx/',
]

class XPathGzwGdGovCnSpider(scrapy.Spider):
    name = "081_gzw_gd_gov_cn"
    site_id = "gzw.gd.gov.cn"
    site_name = "广东省国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "广东省国有资产监督管理委员会"
    source_name = "广东省国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = "https://gzw.gd.gov.cn/"
    allowed_domains = ["gzw.gd.gov.cn"]
    entry_url = "https://gzw.gd.gov.cn/"
    # 真实栏目页（新闻/动态/公告/政策/公开/专题），分页由 index_N.html 显式跟进。
    # 全部栏目均实测 200 且列表条目为 ul.list > li > a[href*="content/post_"]。
    section_urls = [
        "https://gzw.gd.gov.cn/gzyw/index.html",        # 国资要闻
        "https://gzw.gd.gov.cn/qydt/index.html",        # 企业动态
        "https://gzw.gd.gov.cn/tzgg/index.html",        # 通知公告
        "https://gzw.gd.gov.cn/zcfg/index.html",        # 政策法规
        "https://gzw.gd.gov.cn/dfjs/index.html",        # 党风党建
        "https://gzw.gd.gov.cn/dsgz/index.html",        # 地市国资
        "https://gzw.gd.gov.cn/czyjs/index.html",       # 财政预决算
        "https://gzw.gd.gov.cn/czyzb/index.html",       # 重组与资本运营
        "https://gzw.gd.gov.cn/tjsj/index.html",        # 经济运行情况
        "https://gzw.gd.gov.cn/zdxm/index.html",        # 重大项目与招商引资
        "https://gzw.gd.gov.cn/yjkh/index.html",        # 企业经营业绩考核
        "https://gzw.gd.gov.cn/gwykl/index.html",       # 公务员考录
        "https://gzw.gd.gov.cn/zcjd/index.html",        # 政策解读
        "https://gzw.gd.gov.cn/xwfbh/index.html",       # 新闻发布会
        "https://gzw.gd.gov.cn/ywzsk/index.html",       # 业务知识库（聚合子栏目）
        "https://gzw.gd.gov.cn/ywzsk/gzbk/index.html",  # 业务知识库-国资百科
        "https://gzw.gd.gov.cn/ywzsk/bmg/index.html",   # 业务知识库-保密观
        "https://gzw.gd.gov.cn/ywzsk/dagl/index.html",  # 业务知识库-档案管理
        "https://gzw.gd.gov.cn/gzndbg/index.html",      # 工作年度报告
        "https://gzw.gd.gov.cn/ysqgkml/index.html",     # 依申请公开信息
        "https://gzw.gd.gov.cn/zwgk/index.html",        # 政务公开（要闻聚合）
        "https://gzw.gd.gov.cn/zwgk/sjfb/index.html",   # 数据发布
        "https://gzw.gd.gov.cn/zwgk/jytabl/index.html", # 建议提案办理结果
        "https://gzw.gd.gov.cn/zwgk/ygzw/index.html",   # 阳光政务
        "https://gzw.gd.gov.cn/zwgk/zdhyzl/index.html", # 重大会议专栏
        "https://gzw.gd.gov.cn/201/index.html",         # 品牌新力量
        "https://gzw.gd.gov.cn/202/index.html",         # “百千万工程”
        "https://gzw.gd.gov.cn/203/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/204/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/205/index.html",         # 打造“策源地” 激发新动能
        "https://gzw.gd.gov.cn/206/index.html",         # 广东数字新国企
        "https://gzw.gd.gov.cn/207/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/208/index.html",         # 国资国企社会价值
        "https://gzw.gd.gov.cn/209/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/210/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/211/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/212/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/213/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/214/index.html",         # 百万英才汇南粤
        "https://gzw.gd.gov.cn/215/index.html",         # 谋新质 开新局
        "https://gzw.gd.gov.cn/216/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/217/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/218/index.html",         # 专题栏目
        "https://gzw.gd.gov.cn/219/index.html",         # 两业融合 国企领航
        "https://gzw.gd.gov.cn/220/index.html",         # 国资国企乡村振兴
        "https://gzw.gd.gov.cn/221/index.html",         # 瞰粤企
        "https://gzw.gd.gov.cn/222/index.html",         # 节气话国企
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gzw.gd.gov.cn"],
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

    max_section_pages = MAX_SECTION_PAGES

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._section_pages = {}

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 ``start()``。
        for raw_url in self.start_urls:
            url = _normalize_url(raw_url)
            if not url or url in self._seen_sections:
                continue
            self._seen_sections.add(url)
            yield scrapy.Request(url, callback=self.parse, meta={"section": self._section_key(url)})

    def parse(self, response):
        """解析栏目列表页：抽取详情链接并显式跟进下一页。"""
        section = response.meta.get("section") or self._section_key(response.url)
        try:
            page_no = self._section_pages.get(section, 0) + 1
            self._section_pages[section] = page_no
            if page_no > self.max_section_pages:
                self._bump("gzw/pages_truncated")
                self.logger.warning(
                    "section page cap reached: section=%s page=%s url=%s",
                    section,
                    page_no,
                    response.url,
                )
                return
            self._bump("gzw/list_pages")

            for item in response.xpath(LIST_ITEM_XPATH):
                href = (item.xpath(LIST_LINK_XPATH).get() or "").strip()
                if not href:
                    continue
                url = _normalize_url(href, response.url)
                if not url or not self._same_host(url):
                    continue
                if self._is_article(url):
                    if url in self._seen_articles:
                        self._bump("gzw/duplicate_articles")
                        continue
                    self._seen_articles.add(url)
                    title = _clean(" ".join(item.xpath(LIST_TITLE_XPATH).getall()))
                    list_date = _normalize_date(
                        " ".join(item.xpath(LIST_DATE_XPATH).getall())
                    )
                    self._bump("gzw/articles_enqueued")
                    yield scrapy.Request(
                        url,
                        callback=self.parse_detail,
                        meta={
                            "list_title": title,
                            "list_date": list_date,
                            "section": section,
                        },
                    )
                elif self._is_section(url):
                    if url in self._seen_sections:
                        self._bump("gzw/duplicate_sections")
                        continue
                    self._seen_sections.add(url)
                    yield scrapy.Request(
                        url,
                        callback=self.parse,
                        meta={"section": self._section_key(url)},
                    )

            next_href = (response.xpath(PAGE_NEXT_XPATH).get() or "").strip()
            if next_href:
                next_url = _normalize_url(next_href, response.url)
                if next_url and self._same_host(next_url) and next_url not in self._seen_sections:
                    self._seen_sections.add(next_url)
                    yield scrapy.Request(
                        next_url,
                        callback=self.parse,
                        meta={"section": section},
                    )
        except Exception as exc:  # 单页失败不拖垮整站
            self._bump("gzw/parse_errors")
            self.logger.exception("parse failed url=%s error=%s", response.url, exc)

    def parse_detail(self, response):
        """解析详情页，输出字段契约要求的所有键（含 author）。"""
        try:
            meta_text = _first_text(response, DETAIL_META_XPATH)
            title = (
                _first_text(response, DETAIL_TITLE_XPATH)
                or _clean(response.meta.get("list_title"))
            )
            raw_node = self._extract_content_node(response)
            if raw_node is None:
                self._bump("gzw/articles_dropped_no_content")
                self.logger.warning("detail without content container: %s", response.url)
                return
            content_node = _pruned_copy(raw_node)
            content = _node_text(content_node)
            if len(content) < MIN_CONTENT_LEN:
                self._bump("gzw/articles_dropped_short")
                self.logger.info(
                    "detail content too short (%s): %s", len(content), response.url
                )
                return

            content_html = _node_html(content_node)
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = (
                self._extract_date(response)
                or _normalize_date(response.meta.get("list_date"))
            )
            source = self._extract_source(response, meta_text) or self.source_name
            author = _first_text(response, DETAIL_AUTHOR_XPATH)

            self._bump("gzw/articles_yielded")
            yield {
                "title": title[:300],
                "url": _normalize_url(response.url, response.url),
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": source,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlsplit(response.url).hostname or "").lower(),
            }
        except Exception as exc:  # 单篇失败不影响后续
            self._bump("gzw/detail_errors")
            self.logger.exception("parse_detail failed url=%s error=%s", response.url, exc)

    # -- helpers ---------------------------------------------------------
    def _bump(self, key):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key)

    def _section_key(self, url):
        parts = [part for part in urlsplit(url).path.split("/") if part]
        # /zwgk/sjfb/index.html -> "zwgk/sjfb"；/gzyw/index.html -> "gzyw"；
        # 根路径 -> "root"。按完整目录区分栏目，避免多个子栏目共用同一分页计数。
        if parts and "." in parts[-1]:
            parts = parts[:-1]
        return "/".join(parts) if parts else "root"

    def _same_host(self, url):
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            return False
        for domain in self.allowed_domains:
            domain = domain.lower()
            if host == domain or host.endswith("." + domain):
                return True
        return False

    def _is_article(self, url):
        path = urlsplit(url).path
        if _BINARY_EXT.search(path):
            return False
        return any(re.search(pattern, path) for pattern in DETAIL_URL_PATTERNS)

    def _is_section(self, url):
        path = urlsplit(url).path
        if _BINARY_EXT.search(path):
            return False
        if path.endswith(("index.html", "index.shtml")):
            return True
        return path.endswith("/") or path == ""

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes and _node_text(nodes[0]):
                return nodes[0]
        for xpath in FALLBACK_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes and _node_text(nodes[0]):
                return nodes[0]
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    def _extract_source(self, response, meta_text):
        source = _first_text(response, DETAIL_SOURCE_XPATH)
        if source:
            return source
        match = _SOURCE_RE.search(meta_text)
        if match:
            return _clean(match.group(1))
        return ""
