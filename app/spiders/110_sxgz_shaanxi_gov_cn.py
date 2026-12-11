"""陕西省人民政府国有资产监督管理委员会（政策机构）独立 XPath 爬虫。

站点：https://sxgz.shaanxi.gov.cn/
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测，证据保存在
run_state/probe/110_sxgz_shaanxi_gov_cn/）：

* 列表页：``li.list-item > a``，标题在 ``div.text``，日期在 ``div.time``；
  政策解读栏为 ``li.clearfix > a`` + ``span.date``；行政规范性文件栏为
  ``div.table-item`` + ``div.fbsj-content``。文章链接统一为
  ``.../YYYYMM/tYYYYMMDD_NNNNNNN.html``。
* 分页：页面尾部 JS ``createPage(总页数, 当前页, "index", "html")``，
  第 N+1 页地址为同目录 ``index_N.html``（N 从 1 开始，index.html 为首页）。
  实测 index_1.html 可访问且列表结构一致。
* 详情页：标题 ``meta[name=ArticleTitle]``；发布时间 ``meta[name=PubDate]``；
  来源 ``meta[name=ContentSource]``；正文为 ``div.view.TRS_UEDITOR``；
  正文图片为相对地址 img（如 ``./W020...jpg``），由 html_images 转绝对地址。
  站点没有独立的作者字段（``meta[name=author]`` 填的是主办单位，正文也无
  “作者：”标注），故 author 如实输出空字符串，不把主办单位当作者。
* 纯视频稿（/sy/spxw/）正文容器只有 iframe、没有文字，按 detail_content_missing
  统计并跳过；书画类图片稿以图片为主，正文通常仍有作者署名，只要含有文字或
  图片就保留并输出 images。
* http://www.gov.cn / news.cn 的外链要闻（/sy/yw/、/sy/gwyxx/）和省政府信息
  （/sy/szfxx/）不是本站稿件，allowed_domains 与 URL 规则会将其过滤，故不纳入
  栏目清单；专题广告、导航、互动交流、领导信息等非新闻栏目不计入。
"""

import logging
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import scrapy
from scrapy.selector import Selector

from app.html_markdown import html_images, html_to_markdown

logger = logging.getLogger(__name__)

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_BINARY_EXT_RE = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
# 站点真实文章 URL：/sy/gzyw/202611/t20261127_3729180.html
_ARTICLE_URL_RE = re.compile(r"/t\d{8}_\d+\.html$", re.I)
_ARTICLE_HREF_RE = re.compile(r"t\d{8}_\d+\.html", re.I)
_TITLE_SUFFIX_RE = re.compile(
    r"\s*[-_|]\s*陕西省(?:人民政府)?国有资产监督管理委员会\s*$"
)
_TOTAL_PAGES_RE = re.compile(r"createPage\(\s*(\d+)\s*,\s*\d+")
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share", "scene", "click_id")

# ---- 列表页（实测三种模板，统一按“含文章链接的锚点”取）----
LIST_ANCHOR_XPATH = "//a[contains(@href,'t20') and contains(@href,'.html')]"
LIST_TITLE_XPATH = (
    "@title",
    ".//div[contains(@class,'text')][1]//text()",
    ".//div[contains(@class,'title-content')][1]//text()",
    ".//text()[not(ancestor::div[contains(@class,'time')])]",
)
LIST_DATE_XPATH = (
    ".//div[contains(@class,'time')]/text()",
    ".//span[contains(@class,'date')]/text()",
    ".//div[contains(@class,'fbsj')]/text()",
)

# ---- 详情页（实测）----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//meta[@property='og:title']/@content",
    # public-title-nav 内还含“时间/来源”，只取第一个 title 节点，避免拼进杂项。
    "(//div[contains(@class,'public-title-nav')]//div[contains(@class,'title')])[1]//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'view') and contains(@class,'TRS_UEDITOR')]",
    "//div[contains(@class,'TRS_UEDITOR')]",
    "//div[contains(@class,'xwdt-detail')]//div[contains(@class,'view')]",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//meta[@name='Source']/@content",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
    "//div[contains(@class,'detail-title')]//span[contains(@class,'time')]//text()",
    "//time/@datetime",
)
# 正文片段内可能混入的模板区块，取文本/HTML 前统一剔除。
_BOILERPLATE_XPATH = (
    "//script|//style|//noscript|//nav|//aside|//footer"
    "|//*[contains(@class,'related') or contains(@class,'recommend')"
    " or contains(@class,'share') or contains(@class,'comment')"
    " or contains(@class,'sidebar') or contains(@class,'side-bar')"
    " or contains(@class,'print') or contains(@class,'prev-next')"
    " or contains(@id,'related') or contains(@id,'comment')]"
)
_CONTENT_TEXT_XPATH = (
    "//body//text()[not(ancestor::script) and not(ancestor::style) "
    "and not(ancestor::noscript)]"
)

# 首页与网站地图（/ggqy/wzdt/）中枚举出的本站真实内容栏目，均实测存在列表与分页。
_SECTION_URLS = [
    # 新闻 / 要闻 / 动态
    "https://sxgz.shaanxi.gov.cn/sy/ttxw/",          # 头条新闻
    "https://sxgz.shaanxi.gov.cn/sy/gzyw/",          # 国资要闻
    "https://sxgz.shaanxi.gov.cn/sy/xwdt/",          # 新闻动态（多栏目聚合页）
    "https://sxgz.shaanxi.gov.cn/sy/tzgg/",          # 通知公告
    "https://sxgz.shaanxi.gov.cn/sy/sqdt/",          # 市区动态
    "https://sxgz.shaanxi.gov.cn/sy/mtgz/",          # 媒体关注
    "https://sxgz.shaanxi.gov.cn/sy/spxw/",          # 视频新闻
    "https://sxgz.shaanxi.gov.cn/sy/gzyj/",          # 国资研究
    # 国企之窗
    "https://sxgz.shaanxi.gov.cn/sy/gqzc/qydt/",     # 企业动态
    "https://sxgz.shaanxi.gov.cn/sy/gqzc/gqdj/",     # 国企党建
    "https://sxgz.shaanxi.gov.cn/sy/gqzc/xxyd/",     # 学习园地
    # 驻委纪检监察组
    "https://sxgz.shaanxi.gov.cn/sy/zwjjjcz/lzyw/",  # 廉政要闻
    "https://sxgz.shaanxi.gov.cn/sy/zwjjjcz/gzjl/",  # 工作交流
    "https://sxgz.shaanxi.gov.cn/sy/zwjjjcz/ljwh/sh/",   # 廉洁文化
    "https://sxgz.shaanxi.gov.cn/sy/zwjjjcz/jzzm/jsal/",  # 警钟长鸣
    # 政策
    "https://sxgz.shaanxi.gov.cn/zfxxgk/zc/zcjd/",       # 政策解读
    "https://sxgz.shaanxi.gov.cn/zfxxgk/zc/xzgfxwj/",    # 行政规范性文件
]

_ENTRY_URL = "https://sxgz.shaanxi.gov.cn/"


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _strip_title_suffix(value):
    return _TITLE_SUFFIX_RE.sub("", _clean(value)).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) "
        "and not(ancestor::noscript) and not(ancestor::nav) "
        "and not(ancestor::aside) and not(ancestor::footer) "
        "and not(ancestor::*[contains(@class,'time')])]"
    ).getall()
    return _clean(" ".join(parts))


def _first_text(response, xpaths):
    for xpath in xpaths:
        for value in response.xpath(xpath).getall():
            text = _clean(value)
            if text:
                return text
    return ""


def _html_text(html_fragment):
    if not html_fragment:
        return ""
    selector = Selector(text=html_fragment)
    parts = [_clean(value) for value in selector.xpath(_CONTENT_TEXT_XPATH).getall()]
    return _clean(" ".join(part for part in parts if part))


def _clean_content_html(html_fragment):
    """剔除正文片段内的导航/侧栏/相关阅读/分享/评论等模板区块。"""
    if not html_fragment:
        return ""
    selector = Selector(text=html_fragment)
    for node in selector.xpath(_BOILERPLATE_XPATH):
        node.drop()
    return "".join(selector.xpath("//body/node()").getall())


def _normalize_date(value):
    text = _clean(value).replace("T", " ")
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
    # 列表页只有日期时不补 00:00:00，避免虚构具体时刻。
    fmt = "%Y-%m-%d %H:%M:%S" if match.group(4) is not None else "%Y-%m-%d"
    try:
        return datetime(year, month, day, hour, minute, second).strftime(fmt)
    except ValueError:
        return ""


def _is_tracking_param(key):
    lowered = (key or "").strip().lower()
    return any(lowered.startswith(prefix) for prefix in _TRACKING_PREFIXES)


def _normalize_url(url, section=False):
    """规范化 URL：仅保留本站、统一 https、去 fragment/跟踪参数。"""
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if host != "sxgz.shaanxi.gov.cn":
        return ""
    netloc = host
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and port not in (80, 443):
        netloc = f"{host}:{port}"
    path = parsed.path or "/"
    if section and not path.endswith("/"):
        last_segment = path.rsplit("/", 1)[-1]
        if "." not in last_segment:
            path += "/"
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not _is_tracking_param(key)
        ]
    )
    return urlunsplit(("https", netloc, path, query, ""))


_SYNCED_SECTION_URLS = [
    'https://sxgz.shaanxi.gov.cn/hdjl/zwxmt/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/',
    'https://sxgz.shaanxi.gov.cn/sy/zwjjjcz/',
    'https://sxgz.shaanxi.gov.cn/hdjl/',
    'https://sxgz.shaanxi.gov.cn/sy/yw/',
    'https://sxgz.shaanxi.gov.cn/hdjl/govmsgbox/',
    'https://sxgz.shaanxi.gov.cn/hdjl/opinion/',
    'https://sxgz.shaanxi.gov.cn/sy/gqzc/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/fdzdgk/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/zc/qtwj/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/fdzdgk/rsxx/rm/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/fdzdgk/ysjs/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/fdzdgk/jyta/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/fdzdgk/ssqyjjyxqk/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/zfxxgknb/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/srxxgcxjpdjsx/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/ddesjwzqhjsxxzl/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/shgzgqgg/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/gzxtqgwmdwfczb/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/sgzxtqgwmdwtmdw/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/dzbbzhgfhjsyxal/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/cseskxjdlfjpxp/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/zwmfcsgzbg/',
    'https://sxgz.shaanxi.gov.cn/sy/szfxx/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/fdzdgk/zdly/',
    'https://sxgz.shaanxi.gov.cn/zfxxgk/fdzdgk/zfwzgzndbb/',
    'https://sxgz.shaanxi.gov.cn/sy/ztzl/sgzwxtqyqxldmffc/',
]

class XPathSxgzShaanxiGovCnSpider(scrapy.Spider):
    name = "110_sxgz_shaanxi_gov_cn"
    site_id = "sxgz.shaanxi.gov.cn"
    site_name = "陕西省人民政府国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "陕西省人民政府国有资产监督管理委员会"
    source_name = "陕西省人民政府国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = "https://sxgz.shaanxi.gov.cn/"
    allowed_domains = ["sxgz.shaanxi.gov.cn"]
    entry_url = _ENTRY_URL
    section_urls = list(_SECTION_URLS)
    start_urls = [_ENTRY_URL, *_SECTION_URLS]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # 站点真实 URL 规则，由 _is_article 读取（避免声明了却无人消费的死配置）。
    article_url_pattern = _ARTICLE_URL_RE
    binary_ext_pattern = _BINARY_EXT_RE
    # 单栏目分页安全上限；超过部分计入 stats 并告警，不做全局 URL 预算截断。
    max_pages_per_section = 200
    # 纯文字稿正文短于该长度按 dropped 统计；含正文图片的图片稿（书画等）例外，
    # 只要仍有文字说明就保留，避免整类图片栏目被误丢。
    min_content_length = 80

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["sxgz.shaanxi.gov.cn"],
        "LOG_LEVEL": "INFO",
        # robots.txt 实测 404（无禁止规则），保留遵循开关。
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        # 该站偶发连接超时，给足超时并保留重试。
        "DOWNLOAD_TIMEOUT": 30,
        "RETRY_TIMES": 3,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_pages = set()
        self._seen_articles = set()

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 start()。列表页 dont_filter=True，
        # 避免默认 resume + 固定 JOBDIR 时第二轮首页请求被 dupefilter 过滤导致 0 篇。
        for url in self.start_urls:
            page_url = _normalize_url(url, section=True)
            if not page_url or page_url in self._seen_pages:
                continue
            self._seen_pages.add(page_url)
            yield self._page_request(page_url, page_url, 0)

    def _page_request(self, page_url, section_url, page_no):
        return scrapy.Request(
            page_url,
            callback=self.parse,
            errback=self._on_error,
            dont_filter=True,
            meta={"section_url": section_url, "page": page_no},
        )

    def parse(self, response):
        """栏目列表页：提取文章链接并显式展开分页。"""
        try:
            section_url = response.meta.get("section_url") or _normalize_url(
                response.url, section=True
            )
            page_no = int(response.meta.get("page") or 0)
            found = 0
            for href, title, list_date in self._iter_list_items(response):
                url = _normalize_url(urljoin(response.url, href))
                if not url or not self._is_article(url) or url in self._seen_articles:
                    continue
                self._seen_articles.add(url)
                found += 1
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self._on_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section_url": section_url,
                    },
                    # 详情优先于列表分页，避免大栏目分页把文章产出拖到最后。
                    priority=10,
                )
            self._inc("list_pages")
            self._inc("article_links", found)
            if found == 0:
                self._inc("empty_list_pages")
                logger.info("列表页未发现文章链接：%s", response.url)
            yield from self._pagination_requests(response, section_url, page_no)
        except Exception:  # 单页失败不得中断整站
            self._inc("list_page_errors")
            logger.exception("列表页解析失败：%s", getattr(response, "url", ""))

    def _pagination_requests(self, response, section_url, page_no):
        """按 createPage 总页数构造 index_N.html，并以“下一页”链接兜底。"""
        cap = self.max_pages_per_section
        total_pages = self._total_pages(response)
        if page_no == 0 and total_pages and total_pages > 1:
            if total_pages > cap:
                truncated = total_pages - cap
                self._inc("pages_truncated", truncated)
                logger.warning(
                    "栏目分页超过上限，截断 %d 页：%s（总 %d 页）",
                    truncated,
                    section_url,
                    total_pages,
                )
            for index in range(1, min(total_pages, cap)):
                page_url = _normalize_url(
                    urljoin(section_url, f"index_{index}.html")
                )
                if not page_url or page_url in self._seen_pages:
                    continue
                self._seen_pages.add(page_url)
                yield self._page_request(page_url, section_url, index)

        next_href = response.xpath(
            "//a[contains(normalize-space(.),'下一页')]/@href"
        ).get()
        if not next_href or next_href.startswith("javascript"):
            return
        next_no = page_no + 1
        if next_no >= cap:
            if total_pages is None:
                self._inc("pagination_capped_pages")
                logger.warning("分页达到上限 %d 页：%s", cap, response.url)
            return
        next_url = _normalize_url(urljoin(response.url, next_href))
        if not next_url or next_url in self._seen_pages:
            return
        self._seen_pages.add(next_url)
        yield self._page_request(next_url, section_url, next_no)

    def parse_detail(self, response):
        """文章详情页：站点专属容器命中即用，失败计入 stats 不中断。"""
        try:
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._inc("detail_content_missing")
                logger.warning("未找到正文容器：%s", response.url)
                return
            content_html = _clean_content_html(content_node.get() or "")
            content = _html_text(content_html)
            images = html_images(content_html, response.url)
            # 纯视频稿没有文字也无正文图片，靠该判断丢弃；书画类图片稿文字很短
            # 甚至只有图片，只要有正文图片即保留，避免整类内容丢失。
            if not images and len(content) < self.min_content_length:
                self._inc("dropped_short_content")
                logger.warning(
                    "正文过短(%d 字, %d 图)，丢弃：%s",
                    len(content),
                    len(images),
                    response.url,
                )
                return
            content_md = html_to_markdown(content_html, response.url) or content
            title = self._extract_title(response)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            domain = (urlsplit(response.url).hostname or "").lower().removeprefix("www.")
            item = {
                "title": title[:300],
                "url": _normalize_url(response.url),
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": self._extract_author(response),
                "source": self._extract_source(response),
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": domain,
            }
            self._inc("detail_pages")
            self._inc("images_found", len(images))
            yield item
        except Exception:  # 单篇失败不得中断整站
            self._inc("detail_page_errors")
            logger.exception("详情页解析失败：%s", getattr(response, "url", ""))

    # ---- 列表解析 -------------------------------------------------------------
    def _iter_list_items(self, response):
        for anchor in response.xpath(LIST_ANCHOR_XPATH):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href or not _ARTICLE_HREF_RE.search(href):
                continue
            title = ""
            for xpath in LIST_TITLE_XPATH:
                values = (
                    anchor.xpath(xpath).getall()
                    if xpath != "@title"
                    else [anchor.xpath("@title").get()]
                )
                candidate = _clean(" ".join(value or "" for value in values))
                if candidate:
                    title = candidate
                    break
            yield href, title, self._item_date(anchor)

    @staticmethod
    def _item_date(anchor):
        item_node = anchor.xpath(
            "ancestor::li[1] | ancestor::div[contains(@class,'table-item')][1]"
        )
        node = item_node[0] if item_node else anchor
        for xpath in LIST_DATE_XPATH:
            for value in node.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for value in node.xpath(".//text()").getall():
            if _DATE_RE.search(value or ""):
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        return ""

    def _total_pages(self, response):
        match = _TOTAL_PAGES_RE.search(response.text or "")
        if not match:
            return None
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            return None

    def _is_article(self, url):
        path = urlsplit(url).path
        if self.binary_ext_pattern.search(path):
            return False
        return bool(self.article_url_pattern.search(path))

    # ---- 详情解析 -------------------------------------------------------------
    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                # 命中站点正文容器即用；纯图片稿没有文字但有正文图片，同样保留。
                if _node_text(node) or node.xpath(".//img"):
                    return node
        return None

    def _extract_title(self, response):
        for xpath in DETAIL_TITLE_XPATH:
            for value in response.xpath(xpath).getall():
                title = _strip_title_suffix(value)
                if title:
                    return title
        for value in response.xpath("//title/text()").getall():
            title = _strip_title_suffix(value)
            if title:
                return title
        return _clean(response.meta.get("list_title"))

    @staticmethod
    def _extract_author(response):
        # 站点无独立作者字段：meta[name=author] 是主办单位（陕西省国资委），
        # 正文也没有“作者：”标注，故按契约输出空字符串，不把主办单位当作者。
        return ""

    def _extract_source(self, response):
        return _first_text(response, DETAIL_SOURCE_XPATH) or self.source_name

    @staticmethod
    def _extract_date(response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in _LABEL_DATE_RE.finditer((response.text or "")[:30000]):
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

    def _on_error(self, failure):
        request = getattr(failure, "request", None)
        url = getattr(request, "url", "")
        self._inc("request_errors")
        logger.warning("请求失败：%s | %r", url, failure.value)

    def _inc(self, key, value=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, value)
