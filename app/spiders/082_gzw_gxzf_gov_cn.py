"""'广西壮族自治区国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'http://gzw.gxzf.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

结构依据 2026-12-11 真实页面探测（见 run_state/probe/082_gzw_gxzf_gov_cn/）：
- 栏目列表页形如 ``/xwzx/gzdt/``、``/xwzx/gzgg/``、``/xxgk/gknr/zfcggg/``、
  ``/xxgk/gknr/zfcgjg/``、``/qyxx/qyzpxx/``、``/dsgzzx/``、``/xxgk/gknr/zcjd/``，
  以及 ``/xxgk/gknr/`` 下法定主动公开内容的全部文章栏目（规划计划、统计信息、
  权责清单、出资企业办事指南、人事信息、财务信息、建议提案、网站工作报表、
  现行有效的规范性文件、法治政府建设）；
- 列表条目为 ``//ul[contains(@class,"more-list")]/li``，li 内 ``span`` 放日期，
  ``a`` 的 ``title`` 属性与文本为标题，``href`` 为详情链接；
- 分页由内联脚本 ``createPageHTML(总页数, 当前页, "index","shtml", 总条数)``
  声明，翻页 URL 为同目录 ``index_1.shtml`` … ``index_(总页数-1).shtml``
  （静态页无分页 a 标签，首页为 ``index.shtml``）；
- 详情 URL 形如 ``/xwzx/gzdt/t28347895.shtml``（t + 至少 6 位数字）；
- 详情正文容器为 ``//div[contains(@class,"article-con")]`` 内的
  ``//div[contains(@class,"trs_editor_view")]``；
- 标题在 meta ``ArticleTitle``（另有 ``h1``）；
- 发布时间在 meta ``PubDate``（形如 ``2026-12-09 12:00``），另有隐藏节点
  ``NewsArticlePubDay``；
- 文章来源在隐藏节点 ``NewsArticleSource``（形如 ``来源：...`` 的展示区）；
- 多数详情页 meta Author 与 NewsArticleAuthor 为空；有值时按原值输出，无值时
  author 输出空字符串，不做编造。
"""
import copy
import re
from datetime import datetime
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
# createPageHTML(总页数, 当前页, "index", "shtml", 总条数)
_TOTAL_PAGES_RE = re.compile(r"createPageHTML\(\s*(\d+)\s*,\s*(\d+)")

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
    "clickid",
    "ref",
}
_TRACKING_PREFIXES = ("utm_",)

# ---- 站点 XPath（均来自真实页面）----
LIST_ITEM_XPATH = '//ul[contains(@class,"more-list")]/li'
LIST_LINK_XPATH = ".//a/@href"
LIST_TITLE_XPATH = (".//a/@title", ".//a//text()")
LIST_DATE_XPATH = ".//span//text()"
PAGE_SCRIPT_XPATH = "//div[contains(@class,'more-page')]//script/text()"

DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//div[contains(@class,'article')]//h1//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'article-con')]//div[contains(@class,'trs_editor_view')]",
    "//div[contains(@class,'article-con')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//div[@id='NewsArticlePubDay']/text()",
    "//div[contains(@class,'article-inf-left')]//text()",
)
# 站点多数详情页无作者字段，两个选择器为空是站点真实情况；有值时按原值输出。
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//div[@id='NewsArticleAuthor']/text()",
)
DETAIL_SOURCE_XPATH = ("//div[@id='NewsArticleSource']/text()",)
DETAIL_URL_PATTERNS = (r"/t\d{6,}\.shtml$",)

# 仅在站点专属正文容器缺失时才使用的兜底候选（同一 TRS 站群模板内的精确容器，
# 按顺序取第一个非空节点，不做“最长文本节点”选择，也不使用 //main、//article
# 这类宽泛兜底）。
FALLBACK_CONTENT_XPATH = (
    "//div[contains(@class,'TRS_Editor')]",
    "//div[@id='TRS_AUTOADD']",
    "//div[@id='UCAP-CONTENT']",
)

# 正文容器内需要剔除的模板噪音（附件/下载/相关链接/分享/评论/侧栏等）。
_NOISE_XPATH = (
    ".//*[@id='downloadfile' or @id='relfile' or @id='article-file' or @id='relative-file']",
    ".//*[contains(@class,'downloadfile') or contains(@class,'article-file')]",
    ".//*[contains(@class,'related') or contains(@class,'recommend') "
    "or contains(@class,'comment') or contains(@class,'share') "
    "or contains(@class,'sidebar') or contains(@class,'favorite')]",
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
    "文件下载",
    "关联文件",
    "附件下载",
    "返回顶部",
    "上一篇",
    "下一篇",
)

# 站点图标/附件类型图标等非正文图片，不计入 images。
_IMAGE_NOISE_RE = re.compile(
    r"(fileTypeImages|/imagesq/|icon_|un-collect|favicon|logo|qrcode|qr_code|share)",
    re.I,
)

# 真实栏目页与栏目名（首页导航与 /xxgk/gknr/ 栏目树逐个核对，均为带
# more-list 列表与 createPageHTML 分页的叶子文章栏目；导航、企业名录、专题、
# 文件中心等非文章页不纳入）。
SECTION_NAMES = {
    # 新闻中心
    "http://gzw.gxzf.gov.cn/xwzx/gzdt/": "国资国企动态",
    "http://gzw.gxzf.gov.cn/xwzx/gzgg/": "国资公告",
    # 法定主动公开内容：政府采购
    "http://gzw.gxzf.gov.cn/xxgk/gknr/zfcggg/": "政府采购公告",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/zfcgjg/": "政府采购结果",
    # 法定主动公开内容：政策解读
    "http://gzw.gxzf.gov.cn/xxgk/gknr/zcjd/": "政策解读",
    # 法定主动公开内容：规划计划（两个子栏目）
    "http://gzw.gxzf.gov.cn/xxgk/gknr/ghjh/zqjh/": "规划计划-年度计划及进展情况",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/ghjh/ldjj/": "规划计划-中长期规划",
    # 法定主动公开内容：统计信息（按年份分栏）
    "http://gzw.gxzf.gov.cn/xxgk/gknr/tjxx/2020tjxx/": "统计信息-2020年",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/tjxx/2021tjxx/": "统计信息-2021年",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/tjxx/2022tjxx/": "统计信息-2022年",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/tjxx/2023tjxx/": "统计信息-2023年",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/tjxx/2024tjxx/": "统计信息-2024年",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/tjxx/2025tjxx/": "统计信息-2025年",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/tjxx/2026tjxx/": "统计信息-2026年",
    # 法定主动公开内容：其他文章栏目
    "http://gzw.gxzf.gov.cn/xxgk/gknr/qzqd/": "权责清单",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/bszn/": "出资企业办事指南",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/wzgzbbfb/": "网站工作报表发布",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/jyta/": "建议提案",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/cwxx/jsgk/": "财务信息-决算公开",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/cwxx/ysgk/": "财务信息-预算公开",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/rsxx/": "人事信息",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/xxyxdgfxwj/": "现行有效的规范性文件",
    "http://gzw.gxzf.gov.cn/xxgk/gknr/zjzfjs/": "法治政府建设",
    # 企业信息 / 地市国资
    "http://gzw.gxzf.gov.cn/qyxx/qyzpxx/": "企业招聘信息",
    "http://gzw.gxzf.gov.cn/dsgzzx/": "地市国资资讯",
}

# 人事任免等通知类正文本身很短（实测最短约 80 字），阈值过低才丢正文。
MIN_CONTENT_LEN = 20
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
            text = _clean(value)
            if text:
                return text
    return ""


def _first_node_text(node, xpaths):
    for xpath in xpaths:
        for value in node.xpath(xpath).getall():
            text = _clean(value)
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
    return urlunsplit((parts.scheme, host, path, urlencode(query), ""))


def _page_url(section_url, page_no):
    """同目录分页 URL：``<section>/index_<N>.shtml``。"""
    return f"{section_url.rstrip('/')}/index_{page_no}.shtml"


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
    """复制正文节点并剔除脚本/导航/附件/分享/相关链接等模板噪音。"""
    if node is None:
        return None
    # response.xpath() 返回 parsel.Selector；copy 需要底层 lxml 元素。
    element = getattr(node, "root", node)
    clone = copy.deepcopy(element)
    for xpath in _STRIP_TAGS_XPATH:
        for bad in clone.xpath(xpath):
            bad.drop_tree()
    for xpath in _NOISE_XPATH:
        for bad in clone.xpath(xpath):
            bad.drop_tree()
    # 注释节点会被 Markdown 转换器当作文本（如“视频 s/正文s”），先移除。
    for comment in clone.xpath(".//comment()"):
        parent = comment.getparent()
        if parent is not None:
            parent.remove(comment)
    for block in clone.xpath(".//p|.//div|.//span"):
        text = _clean(block.text_content())
        if text.startswith(_NOISE_TEXT_PREFIXES):
            block.drop_tree()
    # 附件类型图标 / 站点 UI 图标不属于文章配图。
    for img in clone.xpath(".//img"):
        src = (
            img.get("src")
            or img.get("data-src")
            or img.get("data-original")
            or img.get("original")
            or ""
        )
        if _IMAGE_NOISE_RE.search(src):
            img.drop_tree()
    return scrapy.Selector(root=clone)


_SYNCED_SECTION_URLS = [
    'http://gzw.gxzf.gov.cn/gxgq/',
    'http://gzw.gxzf.gov.cn/dsgz/',
    'http://gzw.gxzf.gov.cn/wsbs1/',
    'http://gzw.gxzf.gov.cn/qyxx/',
    'http://gzw.gxzf.gov.cn/ldry/index.shtml',
    'http://gzw.gxzf.gov.cn/jbpt/t5085612.shtml',
    'http://gzw.gxzf.gov.cn/xxgk/',
    'http://gzw.gxzf.gov.cn/xxgk/gknr/ldjjjfg/',
    'http://gzw.gxzf.gov.cn/xxgk/xxgkzn/',
    'http://gzw.gxzf.gov.cn/xxgk/gknr/zfxxgkjbml/',
    'http://gzw.gxzf.gov.cn/hdjl/',
    'http://gzw.gxzf.gov.cn/hdjl/myzj/',
    'http://gzw.gxzf.gov.cn/hdjl/spdb/',
    'http://gzw.gxzf.gov.cn/hdjl/zlxz/',
    'http://gzw.gxzf.gov.cn/xwzx/',
    'http://gzw.gxzf.gov.cn/xxgk/gknr/cwxx/',
    'http://gzw.gxzf.gov.cn/xxgk/gknr/ghjh/',
    'http://gzw.gxzf.gov.cn/xxgk/zfxxgkgzndbg/',
    'http://gzw.gxzf.gov.cn/wjzx/2026nwj/',
    'http://gzw.gxzf.gov.cn/ztzl/rdzt/tjqlgqjs_1/',
    'http://gzw.gxzf.gov.cn/ztzl/rdzt/tjqljgjs_1/',
    'http://gzw.gxzf.gov.cn/xxgk/gknr/tjxx/',
]

class XPathGzwGxzfGovCnSpider(scrapy.Spider):
    name = "082_gzw_gxzf_gov_cn"
    site_id = "gzw.gxzf.gov.cn"
    site_name = "广西壮族自治区国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "广西壮族自治区国有资产监督管理委员会"
    source_name = "广西壮族自治区国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = "http://gzw.gxzf.gov.cn/"
    allowed_domains = ["gzw.gxzf.gov.cn"]
    entry_url = "http://gzw.gxzf.gov.cn/"
    # 真实栏目页（新闻/动态/公告/采购/招聘/政策解读），分页由 index_N.shtml 显式跟进。
    section_urls = list(SECTION_NAMES)
    start_urls = list(SECTION_NAMES)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gzw.gxzf.gov.cn"],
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

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 ``start()``。
        for raw_url in self.start_urls:
            url = _normalize_url(raw_url)
            if not url or url in self._seen_sections:
                continue
            self._seen_sections.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self._on_error,
                meta={
                    "section": SECTION_NAMES.get(raw_url, ""),
                    "section_url": url,
                    "page_no": 0,
                },
            )

    def parse(self, response):
        """解析栏目列表页：抽取详情链接并显式跟进 index_N.shtml 分页。"""
        section = response.meta.get("section") or ""
        section_url = response.meta.get("section_url") or _normalize_url(response.url)
        page_no = int(response.meta.get("page_no", 0))
        try:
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
                if not url or not self._same_host(url) or not self._is_article(url):
                    continue
                if url in self._seen_articles:
                    self._bump("gzw/duplicate_articles")
                    continue
                self._seen_articles.add(url)
                title = _first_node_text(item, LIST_TITLE_XPATH)
                list_date = _normalize_date(" ".join(item.xpath(LIST_DATE_XPATH).getall()))
                self._bump("gzw/articles_enqueued")
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self._on_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section": section,
                    },
                )

            # 只在栏目首页解析一次总页数，显式生成 index_N.shtml。
            if page_no == 0:
                total_pages = self._total_pages(response)
                limit = min(total_pages, self.max_section_pages)
                if total_pages > limit:
                    self._bump("gzw/pages_truncated", total_pages - limit)
                    self.logger.warning(
                        "section pagination truncated: section=%s total=%s limit=%s",
                        section,
                        total_pages,
                        limit,
                    )
                for next_no in range(1, limit):
                    next_url = _page_url(section_url, next_no)
                    if next_url in self._seen_sections:
                        continue
                    self._seen_sections.add(next_url)
                    yield scrapy.Request(
                        next_url,
                        callback=self.parse,
                        errback=self._on_error,
                        meta={
                            "section": section,
                            "section_url": section_url,
                            "page_no": next_no,
                        },
                    )
        except Exception as exc:  # 单页失败不拖垮整站
            self._bump("gzw/parse_errors")
            self.logger.exception("parse failed url=%s error=%s", response.url, exc)

    def parse_detail(self, response):
        """解析详情页，输出字段契约要求的所有键（含 author）。"""
        try:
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
            images = [
                url
                for url in html_images(content_html, response.url)
                if not _IMAGE_NOISE_RE.search(url)
            ]
            publish_time = (
                self._extract_date(response)
                or _normalize_date(response.meta.get("list_date"))
            )
            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            source = _first_text(response, DETAIL_SOURCE_XPATH) or self.source_name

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

    def _on_error(self, failure):
        self._bump("gzw/request_errors")
        request = getattr(failure, "request", None)
        self.logger.warning(
            "request failed url=%s error=%s",
            getattr(request, "url", ""),
            failure.value,
        )

    # -- helpers ---------------------------------------------------------
    def _bump(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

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

    def _total_pages(self, response):
        for script in response.xpath(PAGE_SCRIPT_XPATH).getall():
            match = _TOTAL_PAGES_RE.search(script or "")
            if match:
                try:
                    total = int(match.group(1))
                except ValueError:
                    continue
                if total > 0:
                    return total
        return 1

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
