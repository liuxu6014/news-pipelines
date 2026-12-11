"""福建省人民政府国有资产监督管理委员会（gzw.fujian.gov.cn）独立 XPath 爬虫。

站点：http://gzw.fujian.gov.cn/
本脚本自包含全部列表页、分页、详情页抓取与解析逻辑，只依赖 scrapy 与
app.html_markdown（HTML→Markdown），不继承任何项目级通用爬虫基类。

真实结构（已在 run_state/probe/101_gzw_fujian_gov_cn/ 抓样验证）：
- 栏目列表静态区：``//ul[contains(@class,"xw-list-1")]/li``（图片新闻为
  ``//div[contains(@class,"tpxw_list")]//li``），每条 ``a[href]``、``a/@title``
  与 ``span`` 日期；页面一次输出前 5 页静态条目。
- 分页：站点使用 TRS「动静结合」列表，静态条目之外由 list2.trsapi 调用
  ``/was5/web/search?channelid=<searchId>&templet=advsch.jsp&classsql=<chnlid表达式>
  &sortfield=<...>&prepage=<N>&page=<N>`` 返回 JSON（``docs``/``count``/``pagenum``）。
  该接口是站点真实分页机制，本脚本用它补齐静态区之后的页；HTML 解析仍全部 XPath。
- 详情正文：``div.TRS_Editor``（部分页面 ``#TRS_AUTOADD``/``#UCAP-CONTENT``）。
- 标题/时间/来源/作者：``meta[name=ArticleTitle|PubDate|ContentSource|Author]``，
  页面可见兜底为 ``div.xl_tit2`` 内 ``发布时间：`` / ``来源：`` 文本。
- 详情图片：正文 ``img``（相对路径 ``./W0...jpg``），无正文图时用
  ``meta[name=Image]`` 兜底。
"""
import json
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
_ARTICLE_PATH_RE = re.compile(r"/t20\d{6}_\d+\.s?html?$", re.I)
_CONFIG_CLASSSQL_RE = re.compile(
    r"classsql\s*:\s*([^\n,}]*?)\s*\|\|\s*[\"']([^\"']*)[\"']"
)
_CONFIG_CLASSSQL_SIMPLE_RE = re.compile(r"classsql\s*:\s*[\"']([^\"']*)[\"']")
_CONFIG_PREPAGE_RE = re.compile(r"prepage\s*:\s*(\d+)")
_CONFIG_RECORD_COUNT_RE = re.compile(r"recordCount\s*:\s*['\"]?(\d+)")
_CONFIG_SORTFIELD_RE = re.compile(r"sortfield\s*:\s*([^\n}]+)")
_CONFIG_SEARCH_ID_RE = re.compile(r"searchId\s*:\s*(\d+)")

_TRACKING_PARAMS = frozenset(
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
_HOST_ALIASES = {"gzw.fj.gov.cn": "gzw.fujian.gov.cn"}
ALLOWED_HOSTS = frozenset({"gzw.fujian.gov.cn"})
# 行政规范性文件栏目的 list2 配置使用 EFFTYPE 过滤表达式，WAS 接口直接传会返回 0；
# 这里用页面内真实父栏目编号 59710（实测 54 条）。
SECTION_CLASSSQL_OVERRIDES = {
    "http://gzw.fujian.gov.cn/zwgk/xxgkzl/zc/xzgfxwj/": "chnlid=59710",
}

# 栏目静态列表项（按真实模板，从具体到通用）。
LIST_ITEM_XPATHS = (
    '//ul[contains(@class,"xw-list-1")]/li[.//a[@href]]',
    '//div[contains(@class,"tpxw_list")]//li[.//a[@href]]',
)
# 详情正文容器：站点真实容器，不做“宽泛候选里取最长文本”的猜测。
CONTENT_XPATHS = (
    '//div[contains(@class,"TRS_Editor")]',
    '//div[@id="TRS_AUTOADD"]',
    '//div[@id="UCAP-CONTENT"]',
)
TITLE_XPATHS = (
    "//meta[@name='ArticleTitle']/@content",
    "(//h1)[1]//text()",
)
DATE_XPATHS = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//div[contains(@class,'xl_tit2')]//span[starts-with(normalize-space(.),'发布时间')]/text()",
    "//span[starts-with(normalize-space(.),'发布时间')]/text()",
    "//time/@datetime",
    "//time//text()",
)
AUTHOR_XPATHS = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
    "//div[contains(@class,'xl_tit2')]//span[starts-with(normalize-space(.),'作者')]/text()",
)
SOURCE_XPATHS = (
    "//meta[@name='ContentSource']/@content",
    "//meta[@name='Source']/@content",
    "//meta[@name='source']/@content",
    "//div[contains(@class,'xl_tit2')]//span[starts-with(normalize-space(.),'来源')]/text()",
)
# 正文容器内部需要剔除的噪声（分享、相关阅读、推荐位、评论、广告、面包屑等）。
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
    "advert",
    "advertisement",
    "print-btn",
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


def _strip_label(value, labels):
    text = _clean(value)
    for label in labels:
        if text.startswith(label):
            text = text[len(label):].lstrip(":： ")
            break
    return _clean(text)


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


def _search_int(pattern, text):
    match = pattern.search(text or "")
    return int(match.group(1)) if match else 0


_SYNCED_SECTION_URLS = [
    'http://gzw.fujian.gov.cn/gzgk/sqsgzw/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/',
    'http://gzw.fujian.gov.cn/zwgk/',
    'http://gzw.fujian.gov.cn/zwgk/gzdt/',
    'http://gzw.fujian.gov.cn/zwgk/rsxx/',
    'http://gzw.fujian.gov.cn/zwgk/xxgkzl/',
    'http://gzw.fujian.gov.cn/zcjd/',
    'http://gzw.fujian.gov.cn/hdjl/',
    'http://gzw.fujian.gov.cn/hdjl/zxft/',
    'http://gzw.fujian.gov.cn/hdjl/wsdc/',
    'http://gzw.fujian.gov.cn/hdjl/myzj/',
    'http://gzw.fujian.gov.cn/hdjl/zrxx/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjsgsgljtyxgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjstzkfjtyxzrgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjsyjkgyxzrgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjsnyjtyxzrgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjsjtysjtyxzrgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjsqcgyjtyxgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjsdzxxjtyxgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjscbgyjtyxgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjjgjtyxzrgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjslyfzjtyxzrgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjszbcgjtyxgs/',
    'http://gzw.fujian.gov.cn/gzgk/ssqy_1/fjssltzkfjtyxgs/',
    'http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/',
    'http://gzw.fujian.gov.cn/zwgk/xxgkzl/xxgkml/zjxx/',
    'http://gzw.fujian.gov.cn/ztzl/xxxcgcddesjwzqhjs/',
    'http://gzw.fujian.gov.cn/gzgk/',
]

class XPathGzwFujianGovCnSpider(scrapy.Spider):
    name = "101_gzw_fujian_gov_cn"
    site_id = "gzw.fujian.gov.cn"
    site_name = "福建省国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "福建省国有资产监督管理委员会"
    source_name = "福建省国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = "http://gzw.fujian.gov.cn/"
    # 只放行国资委本站，避免串到省政府其它厅局站点。
    allowed_domains = ["gzw.fujian.gov.cn"]
    entry_url = "http://gzw.fujian.gov.cn/"
    # 首页导航确认的新闻/公告/动态/政策/解读栏目（不含办事服务、互动交流、专题广告）。
    section_urls = [
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzyw/",  # 国资要闻
        "http://gzw.fujian.gov.cn/zwgk/gzdt/szyw/",  # 时政要闻
        "http://gzw.fujian.gov.cn/zwgk/gzdt/tpxw/",  # 图片新闻
        "http://gzw.fujian.gov.cn/zwgk/gzdt/wndt/",  # 国资动态（聚合）
        "http://gzw.fujian.gov.cn/zwgk/gzdt/sqlb/",  # 省企联播（聚合）
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/zcfg/",  # 法治建设
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/tpkh/",  # 考核分配
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/cqgl/",  # 产权管理
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/ghfz/",  # 规划发展
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/jjyx/",  # 经济运行
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/ggfp/",  # 企业改革
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/qydq/",  # 企业党群
        "http://gzw.fujian.gov.cn/zwgk/gzdt/gzjg/jjjc/",  # 纪检监察
        "http://gzw.fujian.gov.cn/zwgk/tzgg/",  # 通知公告
        "http://gzw.fujian.gov.cn/zwgk/zcfg/",  # 政策法规
        "http://gzw.fujian.gov.cn/zwgk/rsxx/rsrm/",  # 人事任免
        "http://gzw.fujian.gov.cn/zwgk/tjxx/",  # 统计信息
        "http://gzw.fujian.gov.cn/zcjd/wjgzcfgjd/",  # 委机关政策法规解读
        "http://gzw.fujian.gov.cn/zcjd/qtzcfgjd/",  # 省政府政策法规解读
        "http://gzw.fujian.gov.cn/zcjd/gwyzcfgjd/",  # 国务院政策法规解读
        "http://gzw.fujian.gov.cn/zcjd/hygq/",  # 回应关切
        "http://gzw.fujian.gov.cn/zwgk/xxgkzl/zc/xzgfxwj/",  # 行政规范性文件
    ]
    start_urls = section_urls
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gzw.fujian.gov.cn"],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 30,
        "RETRY_TIMES": 3,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每栏目分页安全上限；达到上限记录被截断页数。
    # 站点实测最大栏目 gzyw 的 pagenum=203（3035 条 / 15），留足余量以覆盖全站分页。
    max_pages_per_section = 300
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._seen_api_pages = set()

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
                meta={"section_url": normalized},
            )

    def on_error(self, failure):
        self._inc("fujian/request_errors")
        request = getattr(failure, "request", None)
        self.logger.warning("request failed: %s", getattr(request, "url", failure))

    def parse(self, response):
        """解析栏目列表静态区，并根据 list2.trsapi 配置排后续分页。"""
        section_url = response.meta.get("section_url") or self._normalize_url(
            response.url, is_section=True
        )
        static_count = 0
        try:
            self._inc("fujian/list_pages")
            for href, title, list_date in self._iter_static_items(response):
                static_count += 1
                try:
                    article_url = self._normalize_url(urljoin(response.url, href))
                    if not self._is_article_url(article_url):
                        if article_url and not self._same_host(article_url):
                            self._inc("fujian/skipped_external")
                        continue
                    if article_url in self._seen_articles:
                        continue
                    self._seen_articles.add(article_url)
                    yield scrapy.Request(
                        article_url,
                        callback=self.parse_detail,
                        errback=self.on_error,
                        priority=10,
                        meta={"list_title": title, "list_date": list_date},
                    )
                except Exception:
                    self._inc("fujian/item_parse_errors")
                    self.logger.exception("list item failed: %s", response.url)
        except Exception:
            self._inc("fujian/parse_errors")
            self.logger.exception("parse failed: %s", response.url)
            return

        try:
            yield from self._schedule_api_pages(response, section_url, static_count)
        except Exception:
            self._inc("fujian/pagination_errors")
            self.logger.exception("pagination schedule failed: %s", response.url)

    def parse_api(self, response):
        """解析站点 TRS 列表 JSON 接口（真实分页接口），继续产出详情请求。"""
        section_url = response.meta.get("section_url") or ""
        config = response.meta.get("config") or {}
        current_page = int(response.meta.get("api_page") or 1)
        try:
            self._inc("fujian/api_pages")
            payload = json.loads(response.text or "", strict=False)
            docs = payload.get("docs") or []
            for doc in docs:
                try:
                    raw_url = str(doc.get("url") or doc.get("chnldocurl") or "").strip()
                    if not raw_url:
                        continue
                    article_url = self._normalize_url(urljoin(response.url, raw_url))
                    if not self._is_article_url(article_url):
                        if article_url and not self._same_host(article_url):
                            self._inc("fujian/skipped_external")
                        continue
                    if article_url in self._seen_articles:
                        continue
                    self._seen_articles.add(article_url)
                    title = _clean(doc.get("title") or doc.get("title2") or doc.get("doctitle"))
                    list_date = _clean(doc.get("pubtime") or doc.get("time"))
                    yield scrapy.Request(
                        article_url,
                        callback=self.parse_detail,
                        errback=self.on_error,
                        priority=10,
                        meta={"list_title": title, "list_date": list_date},
                    )
                except Exception:
                    self._inc("fujian/item_parse_errors")
                    self.logger.exception("api item failed: %s", response.url)

            try:
                pagenum = int(payload.get("pagenum") or 0)
            except (TypeError, ValueError):
                pagenum = 0
            if section_url and config and pagenum > 0:
                capped = min(pagenum, self.max_pages_per_section)
                if pagenum > capped:
                    self._inc("fujian/truncated_pages", pagenum - capped)
                    self._inc("fujian/sections_truncated")
                for page in range(current_page + 1, capped + 1):
                    key = (section_url, page)
                    if key in self._seen_api_pages:
                        continue
                    self._seen_api_pages.add(key)
                    yield self._api_request(section_url, config, page)
        except Exception:
            self._inc("fujian/api_parse_errors")
            self.logger.exception("api parse failed: %s", response.url)

    def parse_detail(self, response):
        try:
            self._inc("fujian/detail_pages")
            node = self._extract_content_node(response)
            if node is None:
                self._inc("fujian/dropped_no_content")
                self.logger.warning("no content container: %s", response.url)
                return
            title = self._extract_title(response)
            if not title:
                self._inc("fujian/dropped_no_title")
                self.logger.warning("no title: %s", response.url)
                return
            cleaned_html = _clean_content_html(node.get() or "")
            content = html_plain_text(cleaned_html)
            content_md = html_to_markdown(cleaned_html, response.url)
            images = html_images(cleaned_html, response.url)
            if not images:
                meta_image = _clean(response.xpath("//meta[@name='Image']/@content").get())
                if meta_image:
                    image_url = urljoin(response.url, meta_image)
                    if image_url not in images:
                        images.append(image_url)
            if len(content) < self.min_content_length:
                self._inc("fujian/short_content")
                if not images:
                    self._inc("fujian/dropped_short_content")
                    self.logger.warning("short content (%d chars): %s", len(content), response.url)
                    return
                self._inc("fujian/image_only_content")
                if not content:
                    # 图解类页面正文只有图片；用真实标题作为纯文本兜底，避免空正文。
                    content = title
            if not content_md:
                self._inc("fujian/dropped_empty_markdown")
                self.logger.warning("empty markdown: %s", response.url)
                return
            host = (urlsplit(response.url).hostname or "").lower()
            self._inc("fujian/items_yielded")
            yield {
                "title": title[:300],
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
            self._inc("fujian/detail_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    # -- 列表与分页 ---------------------------------------------------------

    def _iter_static_items(self, response):
        nodes = []
        for xpath in LIST_ITEM_XPATHS:
            nodes = response.xpath(xpath)
            if nodes:
                break
        seen_local = set()
        for node in nodes:
            link = (node.xpath(".//a/@href").get() or "").strip()
            if not link or link in seen_local:
                continue
            seen_local.add(link)
            title = _clean(
                node.xpath(".//a/@title").get()
                or node.xpath(".//a//text()").get()
                or node.xpath(".//p//text()").get()
            )
            list_date = _clean(
                node.xpath("./span/text()").get() or node.xpath(".//span/text()").get() or ""
            )
            yield link, title, list_date

    def _extract_list_config(self, response):
        """从栏目页 list2.trsapi 配置中提取真实分页参数。"""
        text = response.text or ""
        config = {
            "classsql": "",
            "prepage": 15,
            "record_count": 0,
            "sortfield": "-docreltime",
            "search_id": 229105,
        }
        match = _CONFIG_CLASSSQL_RE.search(text)
        if match:
            primary = match.group(1).strip().strip("\"'")
            config["classsql"] = primary or match.group(2).strip()
        else:
            match = _CONFIG_CLASSSQL_SIMPLE_RE.search(text)
            if match:
                config["classsql"] = match.group(1).strip()
        prepage = _search_int(_CONFIG_PREPAGE_RE, text)
        if prepage > 0:
            config["prepage"] = prepage
        config["record_count"] = _search_int(_CONFIG_RECORD_COUNT_RE, text)
        sortfield_match = _CONFIG_SORTFIELD_RE.search(text)
        if sortfield_match:
            for literal in re.findall(r"[\"']([^\"']*)[\"']", sortfield_match.group(1)):
                if literal.strip().startswith("-"):
                    config["sortfield"] = literal.strip()
                    break
        search_id = _search_int(_CONFIG_SEARCH_ID_RE, text)
        if search_id > 0:
            config["search_id"] = search_id
        return config

    def _schedule_api_pages(self, response, section_url, static_count=1):
        config = self._extract_list_config(response)
        section_key = self._normalize_url(section_url, is_section=True)
        override = SECTION_CLASSSQL_OVERRIDES.get(section_key)
        if override:
            config["classsql"] = override
        if not config["classsql"]:
            return
        prepage = max(config["prepage"], 1)
        record_count = config["record_count"]
        # 数量未知时先取第 1 页，由 parse_api 根据 pagenum 继续展开。
        total_pages = max(1, math.ceil(record_count / prepage)) if record_count > 0 else 1
        capped = min(total_pages, self.max_pages_per_section)
        if total_pages > capped:
            self._inc("fujian/truncated_pages", total_pages - capped)
            self._inc("fujian/sections_truncated")
            self.logger.warning(
                "section truncated: %s pages %d/%d", section_url, capped, total_pages
            )
        # 该栏目没有静态条目（纯动态列表）时必须从第 1 页开始取。
        first_page = 1 if static_count == 0 else 2
        for page in range(first_page, capped + 1):
            key = (section_key, page)
            if key in self._seen_api_pages:
                continue
            self._seen_api_pages.add(key)
            yield self._api_request(section_key, config, page)

    def _api_request(self, section_url, config, page):
        params = urlencode(
            {
                "channelid": config["search_id"],
                "templet": "advsch.jsp",
                "classsql": config["classsql"],
                "sortfield": config["sortfield"],
                "prepage": config["prepage"],
                "page": page,
            }
        )
        api_url = urljoin(section_url, f"/was5/web/search?{params}")
        return scrapy.Request(
            api_url,
            callback=self.parse_api,
            errback=self.on_error,
            priority=-10 - min(page, 190),
            meta={
                "section_url": section_url,
                "api_page": page,
                "config": config,
            },
        )

    # -- URL 规范化与判定 ---------------------------------------------------

    def _normalize_url(self, url, is_section=False):
        if not url:
            return ""
        parts = urlsplit(url.strip())
        scheme = (parts.scheme or "http").lower()
        host = (parts.hostname or "").lower()
        if not host:
            return ""
        host = _HOST_ALIASES.get(host, host)
        try:
            port = parts.port
        except ValueError:
            port = None
        netloc = f"{host}:{port}" if port else host
        path = re.sub(r"/{2,}", "/", parts.path or "/")
        if is_section:
            last_segment = path.rsplit("/", 1)[-1]
            if not path.endswith("/") and "." not in last_segment:
                path += "/"
        query = urlencode(
            [
                (key, value)
                for key, value in parse_qsl(parts.query, keep_blank_values=True)
                if key.lower() not in _TRACKING_PARAMS and not key.lower().startswith("utm_")
            ],
            doseq=True,
        )
        return urlunsplit((scheme, netloc, path, query, ""))

    def _same_host(self, url):
        host = (urlsplit(url).hostname or "").lower()
        return _HOST_ALIASES.get(host, host) in ALLOWED_HOSTS

    def _is_article_url(self, url):
        if not url or not self._same_host(url):
            return False
        path = urlsplit(url).path
        if not path or path == "/" or _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.search(path))

    # -- 详情字段 -----------------------------------------------------------

    def _extract_content_node(self, response):
        for xpath in CONTENT_XPATHS:
            for node in response.xpath(xpath):
                if _node_text(node) or node.xpath(".//img"):
                    return node
        return None

    def _extract_title(self, response):
        title = _first_text(response, TITLE_XPATHS) or _clean(response.meta.get("list_title"))
        if not title:
            title = _clean(response.xpath("(//title)[1]/text()").get())
        title = re.sub(r"\s*[_-]\s*$", "", title).strip()
        return title[:300]

    def _extract_author(self, response):
        value = _first_text(response, AUTHOR_XPATHS)
        return _strip_label(value, ("作者", "编辑", "撰稿"))

    def _extract_source(self, response):
        value = _first_text(response, SOURCE_XPATHS)
        value = _strip_label(value, ("来源", "信息来源", "文章来源"))
        return value or self.source_name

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
