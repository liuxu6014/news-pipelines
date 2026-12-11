"""'应急管理部'（'政策机构'）独立 XPath 爬虫。

站点：'https://www.mem.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测，样本见 run_state/probe/083_mem_gov_cn/）：
- 栏目列表页统一为 ``div.tonglan_list > div.cont > ul > li > a``，
  标题直文本 + ``a/span`` 内的列表日期；部分服务类栏目使用
  ``div.div-ty-list`` 列表。
- 分页由页面内嵌脚本生成：``countPage`` 为总页数（从 0 开始计数），
  第 1 页为栏目目录，第 N 页为 ``index_(N-1).shtml``；实测
  ``https://www.mem.gov.cn/xw/yjyw/index_1.shtml`` 可访问。
- 详情页正文容器为 ``div.TRS_Editor``；政府信息公开（/gk/）详情页为
  ``div#content``。新闻详情页发布时间在 ``div.time_laiy > span[1]``，
  政府信息公开详情页在“发布日期/成文日期”表格单元。
- 站点新闻详情页没有作者字段（只有“责任编辑”），按契约 author 输出空字符串。
"""
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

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
_ARTICLE_PATH_RE = re.compile(r"/t\d{8}_\d+\.s?html?$", re.I)
_ARTICLE_FALLBACK_RE = re.compile(r"/(?:content|art|detail)[_-]?\d+\.s?html?$", re.I)
_COUNT_PAGE_RE = re.compile(r"countPage\s*=\s*(\d+)")
_INDEX_PAGE_RE = re.compile(r"index_(\d+)\.s?html?$", re.I)
_TITLE_SUFFIX_RE = re.compile(r"\s*(?:--|-|_|—|\|)\s*中华人民共和国应急管理部\s*$")
_LIST_DATE_TAIL_RE = re.compile(
    r"\s*20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*$"
)

# ---- 站点 XPath 选择器（基于真实页面结构）----
LIST_ANCHOR_XPATHS = (
    '//div[contains(@class,"tonglan_list")]//li[.//a[@href]]//a[@href]',
    '//div[contains(@class,"div-ty-list")]//li[.//a[@href]]//a[@href]',
    '//div[contains(@class,"column_wrapper")]//li[.//a[@href]]//a[@href]',
    '//div[contains(@class,"div-ty-list")]//a[@href]',
    '//div[contains(@class,"column_wrapper")]//a[@href]',
)
GLOBAL_ANCHOR_XPATH = "//a[@href]"

DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//meta[@property='og:title']/@content",
    "//h1//text()",
    "//div[contains(@class,'zhenwen_tit')]//h1//text()",
    "//title/text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'TRS_Editor')]",
    "//div[@id='content']",
    "//div[contains(@class,'scy_detail_bottom')]",
    "//div[contains(@class,'zhenwen_neir')]",
    "//article",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'time_laiy')]/span[1]/text()",
    "//div[contains(@class,'time_laiy')]//text()",
    "//td[contains(normalize-space(.),'发布日期')]/following-sibling::td[1]//text()",
    "//td[contains(normalize-space(.),'成文日期')]/following-sibling::td[1]//text()",
    "//meta[@name='PubDate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//time/@datetime",
    "//time//text()",
    "//span[contains(@class,'time')]/text()",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
    "//meta[@property='article:author']/@content",
    "//span[contains(@class,'author')]/text()",
    "//div[contains(@class,'author')]/text()",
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
)
_BOILERPLATE_XPATH = ".//*[" + " or ".join(
    f"contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'{token}')"
    for token in _BOILERPLATE_TOKENS
) + "]"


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
    """栏目目录保留末尾斜杠，index.shtml 归一为目录；文章 URL 去掉末尾斜杠。"""
    cleaned = _clean_url(url)
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    path = parsed.path or "/"
    lowered = path.lower()
    if lowered.endswith("/index.shtml") or lowered.endswith("/index.html"):
        path = path.rsplit("/", 1)[0] + "/"
    elif path != "/" and path.endswith("/"):
        path = path
    else:
        path = path.rstrip("/") or "/"
    return urlunparse((parsed.scheme, parsed.netloc, path, "", parsed.query, ""))


def _strip_boilerplate(html_fragment):
    """剔除正文片段内的导航/侧栏/相关阅读/推荐/评论等区块。"""
    if not html_fragment:
        return ""
    try:
        doc = lxml_html.fromstring(html_fragment)
    except (etree.ParserError, ValueError):
        return html_fragment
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
    try:
        return etree.tostring(doc, encoding="unicode", method="html")
    except ValueError:
        return html_fragment


_SYNCED_SECTION_URLS = [
    'https://www.mem.gov.cn/xw/',
    'https://www.mem.gov.cn/gk/',
    'https://www.mem.gov.cn/gk/zfxxgkpt/',
    'https://www.mem.gov.cn/gk/sgcc/',
    'https://www.mem.gov.cn/fw/flfgbz/',
    'https://www.mem.gov.cn/fw/yajzjxzxk/',
    'https://www.mem.gov.cn/fw/dzzz/',
    'https://www.mem.gov.cn/hd/',
    'https://www.mem.gov.cn/hd/gzly/',
    'https://www.mem.gov.cn/hd/tsjb/',
    'https://www.mem.gov.cn/dj/',
    'https://www.mem.gov.cn/gk/sgcc/tbzdsgdcbg/',
    'https://www.mem.gov.cn/gk/tzgg/yjglbgg/',
    'https://www.mem.gov.cn/fw/flfgbz/fg/',
    'https://www.mem.gov.cn/fw/flfgbz/gfxwj/',
    'https://www.mem.gov.cn/fw/flfgbz/bz/bzgg/',
    'https://www.mem.gov.cn/fw/flfgbz/bz/bzwb/',
    'https://www.mem.gov.cn/shjyfw/tzgg_3324/',
    'https://www.mem.gov.cn/shjyfw/dwfc/',
    'https://www.mem.gov.cn/fw/yajzjxzxk/zjxzxksxbljg/',
    'https://www.mem.gov.cn/fw/jsxx/lssdwhpsg/',
]

class XPathMemGovCnSpider(scrapy.Spider):
    name = '083_mem_gov_cn'
    site_id = 'mem.gov.cn'
    site_name = '应急管理部'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '应急管理部'
    source_name = '应急管理部'
    source_category = '政策机构'
    source_site = 'https://www.mem.gov.cn/'
    allowed_domains = ['mem.gov.cn']
    entry_url = 'https://www.mem.gov.cn/'

    # 新闻 / 公告 / 动态 / 要闻 / 政策 / 党建 / 科普类栏目（导航与服务入口不收录）。
    section_urls = [
        'https://www.mem.gov.cn/xw/szzl/',  # 时政要闻
        'https://www.mem.gov.cn/xw/yjyw/',  # 应急要闻
        'https://www.mem.gov.cn/xw/yjglbgzdt/',  # 工作动态
        'https://www.mem.gov.cn/xw/bndt/',  # 部内动态
        'https://www.mem.gov.cn/xw/gdyj/',  # 地方应急
        'https://www.mem.gov.cn/xw/jyll/',  # 救援力量
        'https://www.mem.gov.cn/xw/zhsgxx/',  # 灾害事故信息
        'https://www.mem.gov.cn/xw/xwfbh/',  # 新闻发布会
        'https://www.mem.gov.cn/xw/mtxx/',  # 媒体信息
        'https://www.mem.gov.cn/gk/tzgg/',  # 通知公告
        'https://www.mem.gov.cn/gk/zcjd/',  # 政策解读
        # /gk/sgcc/ 本身是 JS 跳转页（window.location="./sggpdbqk/"），直接取真实列表目录。
        'https://www.mem.gov.cn/gk/sgcc/sggpdbqk/',  # 事故及灾害查处
        'https://www.mem.gov.cn/gk/rsxx/',  # 人事信息
        'https://www.mem.gov.cn/gk/cwxx/',  # 财务信息
        'https://www.mem.gov.cn/gk/ghjh/',  # 计划规划
        'https://www.mem.gov.cn/gk/tjsj/',  # 统计数据
        'https://www.mem.gov.cn/gk/jytabljggk/',  # 建议提案办理
        'https://www.mem.gov.cn/gk/gwgg/',  # 原国家安全监管总局文件
        'https://www.mem.gov.cn/fw/jsxx/',  # 警示信息
        'https://www.mem.gov.cn/fw/yjya/',  # 应急预案
        'https://www.mem.gov.cn/fw/xzzfgs/',  # 行政执法公示
        'https://www.mem.gov.cn/hd/zxft/',  # 在线访谈
        'https://www.mem.gov.cn/hd/zqyj/',  # 征求意见
        'https://www.mem.gov.cn/hd/hygq/',  # 回应关切
        'https://www.mem.gov.cn/dj/djyw/',  # 党建要闻
        'https://www.mem.gov.cn/dj/jcdt_1/',  # 基层党建
        'https://www.mem.gov.cn/dj/djjl/',  # 党建交流
        'https://www.mem.gov.cn/dj/dflz/',  # 党风廉政
        'https://www.mem.gov.cn/dj/xsdt/',  # 巡视工作
        'https://www.mem.gov.cn/dj/gwgg/',  # 公文公告
        'https://www.mem.gov.cn/dj/gzzd/',  # 规章制度
        'https://www.mem.gov.cn/dj/qttz/',  # 群团统战
        'https://www.mem.gov.cn/dj/xxyd/',  # 学习园地
        'https://www.mem.gov.cn/kp/shaq/',  # 生活安全
        'https://www.mem.gov.cn/kp/zrzh/',  # 自然灾害
        'https://www.mem.gov.cn/kp/sgzn/',  # 安全生产
        'https://www.mem.gov.cn/kp/yjkpcg/',  # 应急科普场馆
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['mem.gov.cn', '*.mem.gov.cn'],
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

    # 每栏目分页上限，被截断的页数会记入 stats，不用全局 URL 预算截断分页。
    max_pages_per_section = 200
    # 新闻发布会等栏目会先进入一层专题落地页，再取其中的文章链接。
    max_subsection_depth = 2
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
        }

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            cleaned = _clean_url(url)
            if not cleaned:
                continue
            section_base = self._section_base(cleaned)
            section_key = _dedup_key(section_base)
            if section_key in self._seen_sections:
                continue
            self._seen_sections.add(section_key)
            self.stats["section_requests"] += 1
            yield scrapy.Request(
                cleaned,
                callback=self.parse,
                errback=self._on_request_error,
                meta={
                    "kind": "section",
                    "section": section_key,
                    "section_base": section_base,
                    "page_index": 1,
                    "depth": 0,
                },
            )

    def parse(self, response):
        try:
            yield from self._parse_list(response)
        except Exception:  # 单页失败不得拖垮整站
            self.stats["list_errors"] += 1
            self.logger.exception("list page parse failed: %s", response.url)

    def _parse_list(self, response):
        section_base = response.meta.get("section_base") or self._section_base(response.url)
        section_key = response.meta.get("section") or _dedup_key(section_base)
        depth = int(response.meta.get("depth") or 0)
        self.stats["section_pages"] += 1

        anchors = self._candidate_anchors(response)
        if not anchors:
            self.stats["empty_list_pages"] += 1
            self.logger.warning("no article links on list page: %s", response.url)

        followed = 0
        for anchor in anchors:
            href = _clean(anchor.xpath("@href").get())
            if not href:
                continue
            url = _clean_url(urljoin(response.url, href))
            if not url or not self._is_site_url(url):
                continue

            if self._is_article(url):
                key = _dedup_key(url)
                if key in self._seen_articles:
                    continue
                self._seen_articles.add(key)
                title = self._anchor_title(anchor)
                self.stats["article_requests"] += 1
                followed += 1
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self._on_request_error,
                    meta={
                        "kind": "detail",
                        "list_title": title,
                        "list_date": self._anchor_date(anchor),
                        "section": section_key,
                    },
                )
            elif depth < self.max_subsection_depth and self._is_subsection(url, section_base):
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
                        "section": section_key,
                        "section_base": section_base,
                        "page_index": 1,
                        "depth": depth + 1,
                    },
                )

        self.logger.info(
            "list page %s: anchors=%d articles=%d",
            response.url,
            len(anchors),
            followed,
        )

        yield from self._iter_pagination_requests(response, section_key, section_base)

    def _candidate_anchors(self, response):
        """按真实列表容器取锚点；容器内没有任何文章链接时退回全页锚点。"""
        for xpath in LIST_ANCHOR_XPATHS:
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            if any(self._is_article(urljoin(response.url, _clean(node.xpath("@href").get()))) for node in nodes):
                return nodes
        return response.xpath(GLOBAL_ANCHOR_XPATH)

    def _iter_pagination_requests(self, response, section_key, section_base):
        pages = {}

        count_match = _COUNT_PAGE_RE.search(response.text or "")
        if count_match:
            try:
                count_page = int(count_match.group(1))
            except ValueError:
                count_page = 0
            cap = self.max_pages_per_section
            for index in range(2, min(count_page, cap) + 1):
                # 页面脚本从 0 计页：第 1 页是栏目目录，第 index 页是 index_(index-1).shtml。
                pages[index] = f"index_{index - 1}.shtml"
            if count_page > cap:
                self.stats["pages_truncated"] += count_page - cap

        # 少数静态模板会直接输出分页锚点，作为补充。
        for href in response.xpath("//a[contains(@href,'index_')]/@href").getall():
            match = _INDEX_PAGE_RE.search(href or "")
            if not match:
                continue
            try:
                index = int(match.group(1)) + 1
            except ValueError:
                continue
            if index <= self.max_pages_per_section:
                pages.setdefault(index, href)

        for index in sorted(pages):
            url = _clean_url(urljoin(section_base or response.url, pages[index]))
            if not url or not self._is_site_url(url):
                continue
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
                    "section": section_key,
                    "section_base": section_base,
                    "page_index": index,
                    "depth": 0,
                },
            )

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
            self.logger.warning("no content node: %s", response.url)
            return None

        content_html = _strip_boilerplate(content_node.get() or "")
        content = html_plain_text(content_html)
        if len(content) < self.min_content_length:
            self.stats["dropped_short"] += 1
            self.logger.warning("content too short (%d chars), dropped: %s", len(content), response.url)
            return None

        images = html_images(content_html, response.url)
        content_md = html_to_markdown(content_html, response.url)
        publish_time = self._extract_date(response) or _clean(response.meta.get("list_date"))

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
        title = _first_text(response, DETAIL_TITLE_XPATH)
        return _clean(_TITLE_SUFFIX_RE.sub("", title))

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            for node in nodes:
                if len(_node_text(node)) >= 20:
                    return node
            return nodes[0]
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        # 定向扫描“发布时间/发布日期”标签，避免命中导航或相关文章日期。
        head = response.text or ""
        match = re.search(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            head[:60000],
        )
        if match:
            return _normalize_date(match.group(1))
        return ""

    def _extract_author(self, response):
        for xpath in DETAIL_AUTHOR_XPATH:
            value = _first_text(response, (xpath,))
            if value:
                value = re.sub(r"^(?:作者|撰文)\s*[:：]\s*", "", value)
                return value[:100]
        # 站点详情页只有“责任编辑”，没有作者字段，按契约输出空字符串。
        return ""

    def _anchor_title(self, anchor):
        text = _clean(anchor.xpath("@title").get()) or _node_text(anchor)
        if not text:
            return ""
        date_text = _clean(anchor.xpath(".//span/text()").get())
        text = (
            text[: -len(date_text)]
            if date_text and text.endswith(date_text)
            else _LIST_DATE_TAIL_RE.sub("", text)
        )
        return _clean(text)

    def _anchor_date(self, anchor):
        for value in anchor.xpath(".//span/text()").getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        return ""

    def _on_request_error(self, failure):
        self.stats["request_errors"] += 1
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))

    def _section_base(self, url):
        parsed = urlparse(_clean_url(url))
        path = parsed.path or "/"
        if not path.endswith("/"):
            path = path.rsplit("/", 1)[0] + "/"
        return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))

    def _is_site_url(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "mem.gov.cn" or host.endswith(".mem.gov.cn")

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.search(path) or _ARTICLE_FALLBACK_RE.search(path))

    def _is_subsection(self, url, section_base):
        if not section_base or not url.startswith(section_base):
            return False
        return not _BINARY_EXT.search(urlparse(url).path)

    def closed(self, reason):
        self.logger.info(
            "083_mem_gov_cn finished reason=%s stats=%s",
            reason,
            dict(sorted(self.stats.items())),
        )
        try:
            for key, value in self.stats.items():
                self.crawler.stats.set_value(f"mem/{key}", value)
        except Exception:  # 统计上报失败不影响爬虫收尾
            self.logger.debug("failed to report spider stats", exc_info=True)
