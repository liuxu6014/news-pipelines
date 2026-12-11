"""'科学技术部'（'政策机构'）独立 XPath 爬虫。

站点：'https://www.most.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

已按站点真实结构校准（2026-12 实测）：

* 列表页主要容器为 ``ul.info_list2`` / ``ul.a_list`` / ``ul.style1`` / ``ul.news_l``
  下的 ``li``，标题在 ``a/@title`` 或链接文本；
* 分页由页面内脚本配置 ``total: 'N'`` 给出总页数，翻页地址为
  ``<栏目目录>/index_N.html``：第 1 页是栏目首页，第 2 页起为 ``index_1.html``，
  依次递增；直播/发布会页为 ``/xwzx/twzb/fbhYYYYMMDDNN/index.html``；
* 详情页标题来自 ``meta[name=ArticleTitle]``（政务发布页回退 ``<title>``），
  发布时间来自 ``div.notes`` 的“日期：”或 ``meta[name=PubDate]``，
  来源来自 ``meta[name=ContentSource]`` 或“来源：”；
* 正文容器为 ``div.trs_editor_view``（TRS 编辑器），正文内图片为相对地址，
  由 ``html_images`` 按详情页 URL 转成绝对地址；
* 站点文章 URL 形如 ``/tYYYYMMDD_<id>.html``，以此精确判定详情页；
* 站点页面未提供作者字段，``author`` 按契约输出空字符串，不做编造。
"""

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
_ARTICLE_RE = re.compile(r"/t\d{8}_\d+\.(?:html?|shtml)$", re.I)
_LIVE_RE = re.compile(r"/xwzx/twzb/fbh\d+/index\.html$", re.I)
_LIVE_DIR_RE = re.compile(r"/xwzx/twzb/fbh\d+/$", re.I)
_PAGE_TOTAL_RE = re.compile(r"total\s*:\s*['\"]?(\d+)")
_PAGE_INDEX_RE = re.compile(r"/index_(\d+)\.html$", re.I)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_LABEL_AUTHOR_RE = re.compile(r"(?:作者|撰稿)\s*[:：]\s*([^\s　,，;；]{1,40})")
_LABEL_SOURCE_RE = re.compile(r"来源\s*[:：]\s*([^\s　,，;；]{1,40})")
_TITLE_SUFFIX_RE = re.compile(r"\s*[-—－]\s*中华人民共和国科学技术部.*$")
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share")

# ---- 列表页（实测：li > a[href]，标题在 a/@title 或文本）----
LIST_ITEM_XPATHS = (
    "//ul[contains(@class,'info_list2')]/li",
    "//ul[contains(@class,'a_list')]/li",
    "//ul[contains(@class,'style1')]/li",
    "//ul[contains(@class,'news_l')]/li",
)

# ---- 详情页（实测：meta ArticleTitle / div.title_wide / title 标签）----
DETAIL_TITLE_XPATHS = (
    "//meta[@name='ArticleTitle']/@content",
    "//meta[@name='article:title']/@content",
)
DETAIL_TITLE_NODE_XPATHS = (
    "//div[contains(@class,'title_wide')]",
    "//h1",
)
# 站点专属正文容器，命中即用；不做“候选里取文本最长节点”的猜测。
DETAIL_CONTENT_XPATHS = (
    "//div[contains(@class,'trs_editor_view')]",
    "//div[contains(@class,'TRS_Editor')]",
    "//div[@id='UCAP-CONTENT']",
    "//div[@id='TRS_AUTOADD']",
)
DETAIL_DATE_XPATHS = (
    "//div[contains(@class,'notes')]//text()",
    "//div[contains(@class,'content_info')]//text()",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@name='dc.date']/@content",
    "//time/@datetime",
)
DETAIL_AUTHOR_XPATHS = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
    "//div[contains(@class,'notes')]//text()",
    "//*[contains(@class,'author')]//text()",
)
DETAIL_SOURCE_XPATHS = (
    "//meta[@name='ContentSource']/@content",
    "//div[contains(@class,'notes')]//text()",
)
# 正文容器内仍可能夹带分享/推荐/相关阅读等模板节点，取文本和 HTML 前先剔除。
BAD_NODE_XPATHS = (
    ".//nav",
    ".//aside",
    ".//footer",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'side-bar')]",
    ".//*[contains(@class,'advert')]",
    ".//*[contains(@class,'print')]",
)

# ---- 栏目发现约束 ----
CHANNEL_PREFIXES = (
    "/kjbgz/",
    "/tztg/",
    "/xwzx/",
    "/dfkj/",
    "/mtjj/",
    "/xxgk/xinxifenlei/fdzdgknr/",
    "/zxgz/",
)
CHANNEL_EXCLUDE = (
    "ztzl",
    "/jgdj/",
    "search",
    "bzdh",
    "wzsm",
    "wsdc",
    "jdts",
    "gjlm",
    "assets",
    "/english/",
    "/app/",
    "fuwu",
    "service",
)

# 站点真实栏目（首页导航 + 政务公开 + 专项工作 + 32 个地方科技频道）。
_SECTION_PATHS = (
    "kjbgz/",
    "tztg/",
    "xwzx/",
    "xwzx/fbhyg/",
    "xwzx/twzb/",
    "xwzx/xwfb/",
    "dfkj/",
    "dfkj/dfkjyw/dfzxdt/",
    "dfkj/dfkjyw/dftpxw/",
    "mtjj/",
    "xxgk/xinxifenlei/fdzdgknr/fgzc/zcjd/",
    "xxgk/xinxifenlei/fdzdgknr/fgzc/gfxwj/",
    "xxgk/xinxifenlei/fdzdgknr/fgzc/bmgz/",
    "xxgk/xinxifenlei/fdzdgknr/kjtjbg/",
    "xxgk/xinxifenlei/fdzdgknr/qtwj/",
    "xxgk/xinxifenlei/fdzdgknr/gjkjjl/",
    "zxgz/cxdc/index.html",
    "zxgz/tjcw/index.html",
    "zxgz/kjrcgz/index.html",
    "zxgz/kxjspj/kptztg/",
    "zxgz/kycxjs/index.html",
)
_PROVINCE_PATHS = (
    "bj", "tj", "hb", "sx", "nmg", "ln", "jl", "hlj", "sh", "js", "zj", "ah",
    "fj", "jx", "sd", "hn", "hub", "hun", "gd", "gx", "hain", "cq", "sc", "gz",
    "yn", "xz", "shanx", "gs", "nx", "qh", "xj", "xjscjsbt",
)
SECTION_URLS = [
    *(f"https://www.most.gov.cn/{path}" for path in _SECTION_PATHS),
    *(f"https://www.most.gov.cn/dfkj/{province}/" for province in _PROVINCE_PATHS),
]


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _strip_boilerplate(node):
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            parent = root.getparent() if root is not None else None
            if parent is not None:
                parent.remove(root)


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


_SYNCED_SECTION_URLS = [
    'https://www.most.gov.cn/',
    'https://www.most.gov.cn/mtjj/mtzf/',
    'https://www.most.gov.cn/mtjj/ztjj/',
    'https://www.most.gov.cn/szyw/',
    'https://www.most.gov.cn/szyw/yw/',
    'https://www.most.gov.cn/szyw/zsjzshhd/',
    'https://www.most.gov.cn/satp/gjkjflfg/',
    'https://www.most.gov.cn/satp/kjzc/zh/',
    'https://www.most.gov.cn/satp/kjzc/kjjhgl/',
    'https://www.most.gov.cn/satp/kjzc/qykjcx/',
    'https://www.most.gov.cn/satp/kjzc/kjjl/',
    'https://www.most.gov.cn/satp/kjzc/gjkjhz/',
    'https://www.most.gov.cn/satp/kjzc/kjjdycxjs/',
    'https://www.most.gov.cn/satp/kjzcjd/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/fgzc/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/fgzc/flfg/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/bmyjs/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/xxgknb/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/zfwzndbb/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/jyta/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/xzcf/',
    'https://www.most.gov.cn/zxgz/tjcw/',
    'https://www.most.gov.cn/zxgz/kjrcgz/',
    'https://www.most.gov.cn/zxgz/kycxjs/kycxgzdt/',
    'https://www.most.gov.cn/zxgz/jgdj/djyw/',
    'https://www.most.gov.cn/zxgz/jgdj/dflz/',
    'https://www.most.gov.cn/xxgk/xinxifenlei/gjkjgh/index.html',
    'https://www.most.gov.cn/xxgk/xinxifenlei/fdzdgknr/gjkjjl/gjkjjlsj/',
    'https://www.most.gov.cn/ztzl/hykxjjs/index.html',
    'https://www.most.gov.cn/zxgz/jscxgc/index.html',
]

class XPathMostGovCnSpider(scrapy.Spider):
    name = '102_most_gov_cn'
    site_id = 'most.gov.cn'
    site_name = '科学技术部'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '科学技术部'
    source_name = '科学技术部'
    source_category = '政策机构'
    source_site = 'https://www.most.gov.cn/'
    allowed_domains = ['most.gov.cn']
    entry_url = 'https://www.most.gov.cn/'
    section_urls = SECTION_URLS
    start_urls = SECTION_URLS
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['most.gov.cn', '*.most.gov.cn'],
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

    # 每栏目最多翻 200 页（科技部现有栏目实测 7~46 页）；栏目发现最多 400 个入口。
    max_list_pages = 200
    max_section_pages = 400
    max_section_depth = 2
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_sections = set()
        self._seen_pages = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            normalized = self._normalize_url(url)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse_list,
                errback=self._on_error,
                meta={"section_depth": 0},
            )

    def parse_list(self, response):
        """栏目列表页：抽文章、翻页、发现子栏目。单页失败不影响其它页。"""
        try:
            requests = []
            requests.extend(self._article_requests(response))
            next_page = self._next_page_request(response)
            if next_page is not None:
                requests.append(next_page)
            depth = int(response.meta.get("section_depth", 0))
            if depth < self.max_section_depth:
                requests.extend(self._section_requests(response, depth + 1))
            yield from requests
        except Exception:
            self._bump("most/list_errors")
            self.logger.exception("list page parse failed: %s", response.url)

    def parse_detail(self, response):
        """详情页：正文容器命中即用，单篇失败计入统计并跳过。"""
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode("latin-1").lower()
            # 仅当服务器明确声明了非 HTML 类型时才跳过；缺省 Content-Type 仍按 HTML 处理。
            if content_type and "html" not in content_type:
                self._bump("most/detail_non_html")
                return
            content_node, content = self._extract_content(response)
            if content_node is None or len(content) < self.min_content_length:
                self._bump("most/detail_dropped_short")
                self.logger.debug("content too short, dropped: %s", response.url)
                return
            content_html = content_node.get() or ""
            images = html_images(content_html, response.url)
            title = self._extract_title(response) or _clean(response.meta.get("list_title"))
            if not title:
                self._bump("most/detail_missing_title")
            publish_time = self._extract_date(response)
            if not publish_time:
                self._bump("most/detail_missing_time")
            author = self._extract_author(response)
            source = self._extract_source(response)
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": html_to_markdown(content_html, response.url),
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": source,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlsplit(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception:
            self._bump("most/detail_errors")
            self.logger.exception("detail page parse failed: %s", response.url)

    # -- 列表页辅助 -------------------------------------------------------

    def _article_requests(self, response):
        requests = []
        for item_xpath in LIST_ITEM_XPATHS:
            for item in response.xpath(item_xpath):
                for anchor in item.xpath(".//a[@href]"):
                    href = (anchor.xpath("@href").get() or "").strip()
                    title = anchor.xpath("@title").get() or _node_text(anchor)
                    request = self._detail_request(response.url, href, title)
                    if request is not None:
                        requests.append(request)
        # 部分栏目（新闻发布、图文直播）不是 li 列表，按真实文章 URL 形态兜底收集。
        for anchor in response.xpath("//a[@href]"):
            href = (anchor.xpath("@href").get() or "").strip()
            title = anchor.xpath("@title").get() or _node_text(anchor)
            request = self._detail_request(response.url, href, title)
            if request is not None:
                requests.append(request)
        return requests

    def _detail_request(self, base_url, href, title):
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            return None
        joined = urljoin(base_url, href).split("#", 1)[0]
        if not joined.startswith(("http://", "https://")):
            return None
        if _LIVE_DIR_RE.search(urlsplit(joined).path):
            joined = joined.rstrip("/") + "/index.html"
        url = self._normalize_url(joined)
        if not url:
            return None
        path = urlsplit(url).path
        if _BINARY_EXT.search(path):
            return None
        if not (_ARTICLE_RE.search(path) or _LIVE_RE.search(path)):
            return None
        if url in self._seen_articles:
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self._on_error,
            meta={"list_title": _clean(title)},
        )

    def _next_page_request(self, response):
        total = self._page_total(response.text)
        if total <= 1:
            return None
        current = self._current_page(response.url)
        if current >= total:
            return None
        if current >= self.max_list_pages:
            self._bump("most/list_page_truncated")
            return None
        base = self._section_base(response.url)
        if not base:
            return None
        next_url = self._normalize_url(f"{base}index_{current}.html")
        if not next_url or next_url in self._seen_pages:
            return None
        self._seen_pages.add(next_url)
        return scrapy.Request(
            next_url,
            callback=self.parse_list,
            errback=self._on_error,
            meta={"section_depth": int(response.meta.get("section_depth", 0))},
        )

    def _section_requests(self, response, depth):
        requests = []
        for anchor in response.xpath("//a[@href]"):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            url = self._normalize_url(urljoin(response.url, href))
            if not url or not self._is_channel_url(url):
                continue
            if url in self._seen_sections:
                continue
            if len(self._seen_sections) >= self.max_section_pages:
                self._bump("most/section_truncated")
                break
            self._seen_sections.add(url)
            requests.append(
                scrapy.Request(
                    url,
                    callback=self.parse_list,
                    errback=self._on_error,
                    meta={"section_depth": depth},
                )
            )
        return requests

    def _is_channel_url(self, url):
        path = urlsplit(url).path
        if _ARTICLE_RE.search(path) or _LIVE_RE.search(path) or _LIVE_DIR_RE.search(path):
            return False
        if _BINARY_EXT.search(path):
            return False
        if not (path.endswith("/") or path.endswith("/index.html")):
            return False
        if not any(path.startswith(prefix) for prefix in CHANNEL_PREFIXES):
            return False
        if any(token in path for token in CHANNEL_EXCLUDE):
            return False
        # 年份/月份归档目录不作为栏目入口。
        return re.search(r"/20\d{2}(?:0[1-9]|1[0-2])?/", path) is None

    @staticmethod
    def _page_total(text):
        match = _PAGE_TOTAL_RE.search(text or "")
        if not match:
            return 0
        try:
            return max(0, int(match.group(1)))
        except ValueError:
            return 0

    @staticmethod
    def _current_page(url):
        match = _PAGE_INDEX_RE.search(urlsplit(url).path)
        if not match:
            return 1
        return int(match.group(1)) + 1

    @staticmethod
    def _section_base(url):
        parsed = urlsplit(url)
        path = parsed.path or "/"
        if _PAGE_INDEX_RE.search(path):
            path = _PAGE_INDEX_RE.sub("/", path)
        elif path.endswith("/index.html"):
            path = path[: -len("index.html")]
        elif path.endswith((".html", ".shtml", ".htm")):
            path = path.rsplit("/", 1)[0] + "/"
        if not path.endswith("/"):
            path += "/"
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    # -- 详情页辅助 -------------------------------------------------------

    def _extract_content(self, response):
        for xpath in DETAIL_CONTENT_XPATHS:
            for node in response.xpath(xpath):
                _strip_boilerplate(node)
                text = _node_text(node)
                if len(text) >= self.min_content_length:
                    return node, text
        # 次选仍是站点专属容器，只取首个非空节点，避免宽泛容器带入导航/侧栏。
        for xpath in DETAIL_CONTENT_XPATHS:
            for node in response.xpath(xpath):
                text = _node_text(node)
                if text:
                    return node, text
        return None, ""

    def _extract_title(self, response):
        title = _first_text(response, DETAIL_TITLE_XPATHS)
        if title:
            return title
        for xpath in DETAIL_TITLE_NODE_XPATHS:
            for node in response.xpath(xpath):
                text = _node_text(node)
                if text:
                    return text
        page_title = _first_text(response, ("//title/text()",))
        if page_title:
            return _TITLE_SUFFIX_RE.sub("", page_title).strip()
        # meta[name=ColumnName] 是栏目名而非文章标题，禁止用它兜底（避免编造标题）。
        return ""

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATHS:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in _LABEL_DATE_RE.finditer(response.text[:50000]):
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
        for xpath in DETAIL_AUTHOR_XPATHS:
            text = _clean(" ".join(response.xpath(xpath).getall()))
            match = _LABEL_AUTHOR_RE.search(text)
            if match:
                return match.group(1).strip()[:80]
        return ""

    def _extract_source(self, response):
        for xpath in DETAIL_SOURCE_XPATHS:
            text = _clean(" ".join(response.xpath(xpath).getall()))
            if not text:
                continue
            match = _LABEL_SOURCE_RE.search(text)
            if match:
                return match.group(1).strip()[:100]
            if xpath.startswith("//meta"):
                return text[:100]
        return self.source_name

    # -- 通用辅助 ---------------------------------------------------------

    def _normalize_url(self, url):
        if not url:
            return ""
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host or not self._same_host(host):
            return ""
        path = re.sub(r"/{2,}", "/", parsed.path or "/")
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path, urlencode(query), ""))

    def _same_host(self, host):
        host = host.lower()
        return any(
            host == domain or host.endswith("." + domain) for domain in self.allowed_domains
        )

    def _on_error(self, failure):
        self._bump("most/request_errors")
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", "<unknown>"))

    def _bump(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)
