"""'工业和信息化部'（'政策机构'）独立 XPath 爬虫。

站点：'https://www.miit.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（已在 run_state/probe/080_miit_gov_cn/ 中抓取确认）：
- 栏目正文列表不是静态 HTML：栏目页里只有一个
  ``<script queryData="...">``，由页面 JS 请求
  ``/api-gateway/jpaas-publish-server/front/page/build/unit`` 后返回 HTML 片段。
  因此 parse_section 先从栏目页提取 queryData，再请求该接口。
- 分页：接口返回的片段里带 ``div.pagination``，属性
  ``count``/``rows``/``pageNo``；翻页是给同一接口追加
  ``paramJson={"pageNo":N,"pageSize":rows}``。这里显式按 count/rows 计算页数，
  每栏目最多抓 ``MAX_PAGES_PER_SECTION`` 页并记录被截断页数。
- 列表片段结构：``div.page-content`` 内的 ``ul > li``，链接形如
  ``/xwfb/szyw/art/2026/art_<32位hex>.html``，日期在 ``span.fr``（部分栏目用
  span.time/date）。
- 详情页结构（时政要闻与政策文件两种模板均已核对）：
  ``h1#con_title`` 标题、``span#con_time`` 发布时间、``div#con_con`` 正文。
  页面没有作者字段，author 输出空字符串，不编造。
- iframe 搜索栏目（行政规范性文件、建议提案）由
  ``/search-front-server/api/search/info`` 返回 ``groupData[].data``；其中的
  详情 URL 常省略 ``.html`` 后缀，``_detail_request`` 会补全后再去重请求。

注意：该站的列表接口会按 TLS ClientHello 指纹拦截 Twisted/普通 curl 请求
（返回 ``{"success":false}``），故 custom_settings 里把 miit.gov.cn 放进
``CURL_CFFI_HOSTS``，用 Chrome 指纹请求。
"""
import contextlib
import copy
import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree

from app.html_markdown import html_images, html_to_markdown

logger = logging.getLogger(__name__)

_SPACE_RE = re.compile(r"\s+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_ARTICLE_RE = re.compile(r"/art/\d{4}/art_[0-9a-f]{32}\.html$", re.I)
# 搜索接口返回的详情 URL 常省略 .html 后缀（实测无后缀 404，加 .html 才 200）。
_ARTICLE_NO_SUFFIX_RE = re.compile(r"/art/\d{4}/art_[0-9a-f]{32}$", re.I)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_TRACKING_KEYS = {
    "spss",
    "from",
    "scene",
    "click_id",
    "poc_token",
    "share_token",
    "isappinstalled",
    "timestamp",
    "_",
}

API_URL = "https://www.miit.gov.cn/api-gateway/jpaas-publish-server/front/page/build/unit"
SEARCH_API_URL = "https://www.miit.gov.cn/search-front-server/api/search/info"
SEARCH_SELECT_FIELDS = (
    "title,content,deploytime,_index,url,cdate,infoextends,infocontentattribute,"
    "columnname,filenumbername,publishgroupname,publishtime,metaid,bexxgk,columnid,"
    "xxgkextend1,xxgkextend2,themename,typename,indexcode,createdate"
)
SEARCH_HIGHLIGHT_CONFIGS = (
    '[{"field":"infocontent","numberOfFragments":2,"fragmentOffset":0,'
    '"fragmentSize":30,"noMatchSize":145}]'
)
SITE_BASE = "https://www.miit.gov.cn/"
QUERY_PARAM_KEYS = ("parseType", "webId", "tplSetId", "pageType", "tagId", "pageId")

# 栏目页真实地址（新闻/动态/政策/公告/解读，导航与办事服务不计入）。
SECTIONS = (
    ("时政要闻", "/xwfb/szyw/index.html"),
    ("部领导活动", "/xwfb/bldhd/index.html"),
    ("司局负责人发布", "/xwfb/sjfzrfb/index.html"),
    ("新闻发布会", "/xwfb/xwfbh/index.html"),
    ("新闻发布会-国新办", "/xwfb/xwfbh/gxbxwfbh/index.html"),
    ("新闻发布会-国务院政策例行吹风会", "/xwfb/xwfbh/gwyzclxcfh/index.html"),
    ("新闻发布会-部新闻发布会", "/xwfb/xwfbh/bxwfbh/index.html"),
    ("新闻发布会-其他", "/xwfb/xwfbh/qtxwfbh/index.html"),
    ("司局动态", "/xwfb/gxdt/sjdt/index.html"),
    ("地方动态", "/xwfb/gxdt/dfdt/index.html"),
    ("部属动态", "/xwfb/gxdt/bsdt/index.html"),
    ("图文报道", "/xwfb/mtbd/twbd/index.html"),
    ("文字报道", "/xwfb/mtbd/wzbd/index.html"),
    ("视频工信", "/xwfb/spgx/index.html"),
    ("政策文件-通知", "/zwgk/zcwj/wjfb/tz/index.html"),
    ("政策文件-公告", "/zwgk/zcwj/wjfb/gg/index.html"),
    ("法律法规", "/zwgk/zcwj/flfg/index.html"),
    ("文件公示", "/zwgk/wjgs/index.html"),
    ("政策解读", "/zwgk/zcjd/index.html"),
    ("建议提案-人大代表", "/xbymdz/zwgk/jytafwgk/qgrddbjyfwgk/index.html"),
    ("建议提案-政协委员", "/xbymdz/zwgk/jytafwgk/qgzxwytagk/index.html"),
    ("财政资金", "/zwgk/czzj/index.html"),
    ("公务员招录", "/zwgk/rsxx/gwyzl/index.html"),
    ("行政规范性文件", "/zc/wjxzfl/xzgfxwj/index.html"),
    ("意见征集", "/gzcy/yjzj/index.html"),
)

# ---- 站点真实 XPath（基于 run_state/probe/080_miit_gov_cn/ 页面确认）----
# 主列表取分页块之前最近的 ul，避免把侧栏/推荐位的 li 混进来。
LIST_ITEM_XPATH = (
    "//div[contains(@class,'pagination')][1]/preceding::ul[1]/li[.//a[@href]]",
    "//div[contains(@class,'page-content')][1]//ul[1]/li[.//a[@href]]",
    "//div[contains(@class,'page-content')][1]//li[.//a[@href]]",
    # 视频栏目使用卡片布局，没有 ul/li。
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' tplgd ')][.//a[@href]]",
)
LIST_LINK_XPATH = ".//a[@href]"
LIST_DATE_XPATH = (
    ".//span[contains(@class,'fr')]//text()",
    ".//span[contains(@class,'list-time')]//text()",
    ".//span[contains(@class,'time')]//text()",
    ".//span[contains(@class,'date')]//text()",
    ".//span//text()",
)
STATIC_LIST_ITEM_XPATH = (
    "//div[contains(@class,'news_contList')]//li[.//a[@href]]",
    "//div[contains(@class,'contList')]//li[.//a[@href]]",
    "//div[contains(@class,'clist_con')]//li[.//a[@href]]",
    "//div[contains(@class,'page-content')]//li[.//a[@href]]",
    "//div[contains(@class,'list')]//li[.//a[@href]]",
)
STATIC_LIST_ANCHOR_XPATH = (
    "//div[contains(@class,'news_contList')]//a[@href]",
    "//div[contains(@class,'contList')]//a[@href]",
    "//div[contains(@class,'clist_con')]//a[@href]",
    "//div[contains(@class,'page-content')]//a[@href]",
    "//div[contains(@class,'list')]//a[@href]",
)

DETAIL_TITLE_XPATH = (
    "//h1[@id='con_title']//text()",
    "//meta[@property='og:title']/@content",
    "//title/text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='con_con']",
    "//div[contains(@class,'ccontent')]",
    "//div[contains(@class,'TRS_Editor')]",
)
DETAIL_DATE_XPATH = (
    "//span[@id='con_time']//text()",
    "//div[contains(@class,'cinfo')]//text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//time/@datetime",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@name='Author']/@content",
)

_NOISE_TAGS = (
    "script",
    "style",
    "noscript",
    "nav",
    "aside",
    "footer",
    "form",
    "iframe",
)
_NOISE_CLASS_WORDS = ("related", "recommend", "share", "comment", "advert", "adv-")


def _clean(value):
    text = str(value or "").replace(" ", " ").replace("​", "").replace("﻿", "")
    return _SPACE_RE.sub(" ", text).strip()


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


def _ms_to_date(value):
    text = str(value or "").strip()
    if not text.isdigit():
        return _normalize_date(text)
    stamp = int(text)
    if stamp > 10**11:
        stamp = stamp / 1000.0
    try:
        return datetime.fromtimestamp(stamp, timezone(timedelta(hours=8))).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (ValueError, OSError, OverflowError):
        return ""


def _normalize_url(url):
    """规范化 URL：统一 https/www、去 fragment、去跟踪参数、去末尾斜杠。"""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    netloc = parsed.netloc.lower()
    if netloc == "miit.gov.cn":
        netloc = "www.miit.gov.cn"
    path = parsed.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lower = key.lower()
        if lower.startswith("utm_") or lower in _TRACKING_KEYS:
            continue
        query.append((key, value))
    return urlunparse(("https", netloc, path, "", urlencode(query), ""))


def _is_article_url(url):
    path = urlparse(url).path
    if _BINARY_EXT.search(path):
        return False
    return bool(_ARTICLE_RE.search(path))


def _strip_noise(el):
    for tag in _NOISE_TAGS:
        etree.strip_elements(el, tag, with_tail=False)
    for bad in el.xpath(
        ".//*["
        + " or ".join(f"contains(@class,'{word}')" for word in _NOISE_CLASS_WORDS)
        + "]"
    ):
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)


def _clean_content_node(node):
    el = copy.deepcopy(node.root)
    _strip_noise(el)
    return el


def _element_text(el):
    if el is None:
        return ""
    parts = el.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) "
        "and not(ancestor::noscript) and not(ancestor::nav) "
        "and not(ancestor::aside) and not(ancestor::footer)]"
    )
    lines = [_clean(part) for part in parts]
    text = "\n".join(line for line in lines if line)
    return _MULTI_NEWLINE_RE.sub("\n\n", text).strip()


def _element_html(el):
    if el is None:
        return ""
    return etree.tostring(el, encoding="unicode", method="html")


def _first_text(response, xpaths):
    for xpath in xpaths:
        values = response.xpath(xpath).getall()
        text = _clean(" ".join(values))
        if text:
            return text
    return ""


def _to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


_SYNCED_SECTION_URLS = [
    'https://www.miit.gov.cn/xwfb/gxdt/index.html',
    'https://www.miit.gov.cn/xwfb/zxzc/index.html',
    'https://www.miit.gov.cn/xwfb/mtbd/index.html',
    'https://www.miit.gov.cn/zwfw/ggfwpt/index.html',
    'https://www.miit.gov.cn/datainfo/zysjk/xnyqcdlxdchsfwwdxx/index.html',
    'https://www.miit.gov.cn/zwgk/zcwj/index.html',
    'https://www.miit.gov.cn/gxsj/index.html',
    'https://www.miit.gov.cn/search/zcwjk.html?websiteid=110000000000000&pg=&p=&tpl=14&category=183&q=',
    'https://www.miit.gov.cn/search/gzk.html?websiteid=110000000000000&pg=&p=&tpl=14&category=181&q=',
    'https://www.miit.gov.cn/gzcy/cydh/index.html',
    'https://www.miit.gov.cn/xbymdz/sy/xbdh/xwfb/index.html',
    'https://www.miit.gov.cn/zwgk/zcwj/wjfb/tg/index.html',
    'https://www.miit.gov.cn/zwgk/zcwj/wjfb/yj/index.html',
    'https://www.miit.gov.cn/zc/gz/index.html',
    'https://www.miit.gov.cn/zwgk/zfxxgkzl/fdzdgknr/ghxx/index.html',
    'https://www.miit.gov.cn/zwgk/zfxxgkzl/fdzdgknr/cwxx/index.html',
    'https://www.miit.gov.cn/zwgk/zfxxgkzl/fdzdgknr/jyta/qgrddbjyfwgk/index.html',
    'https://www.miit.gov.cn/zwgk/zfxxgkzl/fdzdgknr/jyta/qgzxwytafwgk/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/yclgy/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/zbgy/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/xfpgy/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/txy/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/dzxx/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/rjy/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/hlw/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/zbgy/qc/index.html',
    'https://www.miit.gov.cn/gxsj/tjfx/ndsj/2025n/index.html',
    'https://www.miit.gov.cn/',
]

class XPathMiitGovCnSpider(scrapy.Spider):
    name = "080_miit_gov_cn"
    site_id = "miit.gov.cn"
    site_name = "工业和信息化部"
    site_type = "gov"
    language = "zh-CN"
    source_title = "工业和信息化部"
    source_name = "工业和信息化部"
    source_category = "政策机构"
    source_site = "https://www.miit.gov.cn/"
    allowed_domains = ["miit.gov.cn"]
    entry_url = "https://www.miit.gov.cn/"
    section_urls = [SITE_BASE.rstrip("/") + path for _, path in SECTIONS]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["miit.gov.cn", "*.miit.gov.cn"],
        # 列表接口按 TLS 指纹拦截 Twisted/普通 curl，必须用 Chrome 指纹请求。
        "CURL_CFFI_HOSTS": ["miit.gov.cn", "*.miit.gov.cn"],
        "CURL_CFFI_CONCURRENCY_PER_HOST": 2,
        "CURL_CFFI_DELAY_SECONDS": 0.5,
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

    # 每栏目分页安全上限；超过只记录截断，不缩小为全局 URL 预算。
    # 实测最大栏目“时政要闻”count=6035、rows=24（252 页），300 可完整覆盖。
    MAX_PAGES_PER_SECTION = 300

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_section_pages = set()
        self._seen_articles = set()
        self._seen_api_pages = set()
        self._section_rows = {}

    async def start(self):
        for title, path in SECTIONS:
            url = _normalize_url(SITE_BASE.rstrip("/") + path)
            if not url or url in self._seen_sections:
                continue
            self._seen_sections.add(url)
            self._inc("miit/sections")
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                meta={"section": title, "section_url": url, "depth": 0},
                dont_filter=True,
            )

    def parse_section(self, response):
        section = response.meta.get("section", "")
        try:
            search_params = self._search_api_params(response.url)
            if search_params:
                self._inc("miit/search_sections")
                yield self._search_request(
                    search_params,
                    page=1,
                    section=section,
                    section_url=response.url,
                )
                return
            query_data = self._extract_query_data(response)
            if query_data:
                params = {
                    key: _clean(query_data.get(key))
                    for key in QUERY_PARAM_KEYS
                    if _clean(query_data.get(key))
                }
                if params.get("pageId"):
                    self._inc("miit/section_api")
                    yield self._api_request(
                        params,
                        page=1,
                        section=section,
                        section_url=response.url,
                    )
                    return
            # 少数栏目是静态列表或静态翻页，直接按真实 <a href> 提取。
            found = 0
            for url, title, date in self._iter_static_items(response):
                request = self._detail_request(url, title, date, section)
                if request is not None:
                    found += 1
                    yield request
            self._inc("miit/static_list_pages")
            logger.info("section %s static list, articles=%s", section, found)
            yield from self._follow_static_pages(response, section)
            yield from self._follow_iframes(response, section)
        except Exception as exc:  # 单栏目失败不影响其它栏目
            self._inc("miit/section_failures")
            logger.warning("parse_section failed section=%s url=%s: %r", section, response.url, exc)

    def parse_api(self, response):
        meta = response.meta
        section = meta.get("section", "")
        page = int(meta.get("page", 1))
        try:
            if response.status != 200:
                self._inc("miit/api_failures")
                logger.warning("api status=%s section=%s page=%s", response.status, section, page)
                return
            payload = json.loads(response.text)
            if not payload.get("success"):
                self._inc("miit/api_failures")
                logger.warning(
                    "api not success section=%s page=%s body=%s",
                    section,
                    page,
                    _clean(response.text)[:150],
                )
                return
            fragment = (payload.get("data") or {}).get("html") or ""
            if not fragment.strip():
                self._inc("miit/api_empty")
                logger.info("api empty section=%s page=%s", section, page)
                return
            self._inc("miit/api_pages")

            sel = scrapy.Selector(text=fragment)

            if page == 1:
                yield from self._schedule_section_pages(sel, meta)

            for url, title, date in self._iter_fragment_items(sel):
                request = self._detail_request(url, title, date, section)
                if request is not None:
                    yield request
        except Exception as exc:
            self._inc("miit/api_failures")
            logger.warning("parse_api failed section=%s page=%s: %r", section, page, exc)

    def parse_detail(self, response):
        try:
            title = self._extract_title(response)
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._inc("miit/detail_failures")
                logger.warning("content missing url=%s", response.url)
                return
            clean_node = content_node
            content = _element_text(clean_node)
            if not content or len(content) < 80:
                self._inc("miit/dropped_short_content")
                logger.info("short content len=%s url=%s", len(content or ""), response.url)
                return
            content_html = _element_html(clean_node)
            content_md = html_to_markdown(content_html, response.url) or content
            images = html_images(content_html, response.url)
            list_date = response.meta.get("list_date", "")
            publish_time = self._extract_publish_time(response, list_date)
            author = self._extract_author(response)
            url = _normalize_url(response.url) or response.url
            self._inc("miit/articles")
            yield {
                "title": title[:300],
                "url": url,
                "content": content,
                "content_md": content_md,
                "summary": _SPACE_RE.sub(" ", content)[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlparse(url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:  # 单篇失败不影响后续
            self._inc("miit/detail_failures")
            logger.warning("parse_detail failed url=%s: %r", response.url, exc)

    # ---- 栏目列表 / 分页 ----

    def _extract_query_data(self, response):
        # lxml 的 HTML 解析器会把属性名转成小写（queryData -> querydata），
        # 所以这里遍历脚本/分页节点的属性值，而不是写死大小写。
        for node in response.xpath("//script | //div[contains(@class,'pagination')]"):
            for raw in node.xpath("./@*").getall():
                text = _clean(raw)
                if "pageId" not in text:
                    continue
                try:
                    data = json.loads(text.replace("'", '"'))
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and data.get("pageId"):
                    return data
        return None

    def _api_request(self, params, *, page, section, section_url):
        request_params = dict(params)
        if page > 1:
            rows = int(self._meta_rows(section_url) or 24)
            request_params["paramJson"] = json.dumps(
                {"pageNo": page, "pageSize": rows}, separators=(",", ":")
            )
        url = API_URL + "?" + urlencode(request_params)
        return scrapy.Request(
            url,
            callback=self.parse_api,
            meta={
                "section": section,
                "section_url": section_url,
                "page": page,
                "params": params,
            },
            headers={"Referer": section_url, "X-Requested-With": "XMLHttpRequest"},
            priority=-15 if page > 1 else 0,
            dont_filter=True,
        )

    def _meta_rows(self, section_url):
        return self._section_rows.get(_normalize_url(section_url), 24)

    # ---- 搜索结果页（/search/*.html，若被栏目以 iframe 引用）----

    def _search_api_params(self, url):
        path = urlparse(url).path
        if not path.startswith("/search/"):
            return None
        query = dict(parse_qsl(urlparse(url).query, keep_blank_values=True))
        return {
            "websiteid": query.get("websiteid") or "110000000000000",
            "scope": "basic",
            "q": query.get("q", ""),
            "pg": "15",
            "cateid": "194",
            "pos": "title_text,titlepy",
            "_cus_eq_typename": "",
            "_cus_eq_publishgroupname": "",
            "_cus_lq_themename": query.get("themename", ""),
            "begin": "",
            "end": "",
            "dateField": "deploytime",
            "selectFields": SEARCH_SELECT_FIELDS,
            "group": "distinct",
            "highlightConfigs": SEARCH_HIGHLIGHT_CONFIGS,
            "highlightFields": "title_text,infocontent,webid",
            "level": "6",
            "sortFields": '[{"name":"deploytime","type":"desc"}]',
        }

    def _search_request(self, params, *, page, section, section_url):
        request_params = dict(params)
        request_params["p"] = str(page)
        url = SEARCH_API_URL + "?" + urlencode(request_params)
        return scrapy.Request(
            url,
            callback=self.parse_search,
            meta={
                "section": section,
                "section_url": section_url,
                "page": page,
                "params": params,
            },
            priority=-15 if page > 1 else 0,
            dont_filter=True,
        )

    def parse_search(self, response):
        meta = response.meta
        section = meta.get("section", "")
        page = int(meta.get("page", 1))
        try:
            if response.status != 200:
                self._inc("miit/search_failures")
                logger.warning("search status=%s section=%s page=%s", response.status, section, page)
                return
            payload = json.loads(response.text)
            result = (payload.get("data") or {}).get("searchResult") or {}
            rows = result.get("dataResults") or []
            if page == 1:
                total = _to_int(result.get("totalHits") or result.get("total"))
                yield from self._schedule_search_pages(total, meta)
            for group in rows:
                for item in group.get("groupData") or []:
                    data = item.get("data") or {}
                    url = urljoin(SITE_BASE, data.get("url") or "")
                    title = _clean(data.get("title"))
                    date = _ms_to_date(
                        data.get("deploytime") or data.get("publishtime") or data.get("cdate")
                    )
                    request = self._detail_request(url, title, date, section)
                    if request is not None:
                        yield request
            self._inc("miit/search_pages")
        except Exception as exc:
            self._inc("miit/search_failures")
            logger.warning("parse_search failed section=%s page=%s: %r", section, page, exc)

    def _schedule_search_pages(self, total, meta):
        if not total:
            return
        total_pages = math.ceil(total / 15)
        capped = min(total_pages, self.MAX_PAGES_PER_SECTION)
        if total_pages > capped:
            self._inc("miit/pagination_truncated_pages", total_pages - capped)
            logger.warning(
                "search section=%s pagination truncated total=%s capped=%s",
                meta.get("section", ""),
                total_pages,
                capped,
            )
        params = meta.get("params") or {}
        for page_no in range(2, capped + 1):
            key = ("search", _normalize_url(meta.get("section_url", "")), page_no)
            if key in self._seen_api_pages:
                continue
            self._seen_api_pages.add(key)
            yield self._search_request(
                params,
                page=page_no,
                section=meta.get("section", ""),
                section_url=meta.get("section_url", ""),
            )

    def _schedule_section_pages(self, sel, meta):
        section_url = meta.get("section_url", "")
        pagination = sel.xpath("//div[contains(@class,'pagination')][1]")
        count = _to_int(pagination.xpath("./@count").get())
        rows = _to_int(pagination.xpath("./@rows").get()) or 24
        if not count or rows <= 0:
            return
        self._section_rows[_normalize_url(section_url)] = rows
        total_pages = math.ceil(count / rows)
        capped = min(total_pages, self.MAX_PAGES_PER_SECTION)
        if total_pages > capped:
            truncated = total_pages - capped
            self._inc("miit/pagination_truncated_pages", truncated)
            logger.warning(
                "section=%s pagination truncated total=%s capped=%s",
                meta.get("section", ""),
                total_pages,
                capped,
            )
        params = meta.get("params") or {}
        for page_no in range(2, capped + 1):
            key = (_normalize_url(section_url), page_no)
            if key in self._seen_api_pages:
                continue
            self._seen_api_pages.add(key)
            yield self._api_request(
                params,
                page=page_no,
                section=meta.get("section", ""),
                section_url=section_url,
            )

    def _item_from_node(self, node):
        link = (node.xpath(LIST_LINK_XPATH + "/@href").get() or "").strip()
        if not link:
            return None
        title = _clean(node.xpath(LIST_LINK_XPATH + "/@title").get())
        if not title:
            title = _clean(" ".join(node.xpath(LIST_LINK_XPATH + "//text()").getall()))
        date = ""
        for xpath in LIST_DATE_XPATH:
            candidate = _clean(" ".join(node.xpath(xpath).getall()))
            if not candidate:
                continue
            match = _DATE_RE.search(candidate)
            if match:
                date = match.group(0)
                break
        return link, title, date

    def _iter_fragment_items(self, sel):
        nodes = []
        for xpath in LIST_ITEM_XPATH:
            nodes = sel.xpath(xpath)
            if nodes:
                break
        for node in nodes:
            item = self._item_from_node(node)
            if item is None:
                continue
            link, title, date = item
            yield urljoin(SITE_BASE, link), title, date

    def _iter_static_items(self, response):
        nodes = []
        for xpath in STATIC_LIST_ITEM_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                break
        if nodes:
            for node in nodes:
                item = self._item_from_node(node)
                if item is None:
                    continue
                link, title, date = item
                yield urljoin(response.url, link), title, date
            return
        for xpath in STATIC_LIST_ANCHOR_XPATH:
            anchors = response.xpath(xpath)
            if not anchors:
                continue
            for node in anchors:
                link = (node.xpath("./@href").get() or "").strip()
                if not link:
                    continue
                title = _clean(node.xpath("./@title").get()) or _clean(
                    " ".join(node.xpath(".//text()").getall())
                )
                date = _clean(
                    " ".join(
                        node.xpath(
                            "following::span[contains(@class,'list-time')][1]//text()"
                            " | following::span[contains(@class,'time')][1]//text()"
                            " | following::span[contains(@class,'date')][1]//text()"
                        ).getall()
                    )
                )
                match = _DATE_RE.search(date)
                yield urljoin(response.url, link), title, match.group(0) if match else ""
            return

    def _follow_static_pages(self, response, section):
        for href in response.xpath(
            "//a[contains(normalize-space(.),'下一页') or contains(@class,'next')]/@href"
        ).getall():
            url = _normalize_url(urljoin(response.url, href))
            if not url or url in self._seen_section_pages:
                continue
            self._seen_section_pages.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                meta={"section": section, "section_url": response.url, "depth": 0},
                dont_filter=True,
            )

    def _follow_iframes(self, response, section):
        for src in response.xpath("//iframe[contains(@src,'/search/')]/@src").getall():
            url = _normalize_url(urljoin(response.url, src))
            if not url or url in self._seen_section_pages:
                continue
            self._seen_section_pages.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                meta={"section": section, "section_url": url, "depth": 0},
                dont_filter=True,
            )

    # ---- 详情解析 ----

    def _extract_title(self, response):
        title = _first_text(response, DETAIL_TITLE_XPATH[:1])
        if not title:
            title = _first_text(response, DETAIL_TITLE_XPATH[1:2])
        if not title:
            title = _first_text(response, DETAIL_TITLE_XPATH[2:])
            title = re.sub(r"\s*[-_|]\s*(?:中华人民共和国)?工业和信息化部\s*$", "", title).strip()
        return title or _clean(response.meta.get("list_title", ""))

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                el = _clean_content_node(node)
                if _element_text(el):
                    return el
        return None

    def _extract_publish_time(self, response, list_date=""):
        for xpath in DETAIL_DATE_XPATH:
            values = response.xpath(xpath).getall()
            normalized = _normalize_date(" ".join(values))
            if normalized:
                return normalized
        return _normalize_date(list_date)

    def _extract_author(self, response):
        for xpath in DETAIL_AUTHOR_XPATH:
            value = _clean(response.xpath(xpath).get())
            if value:
                return value[:100]
        return ""

    # ---- 公共 ----

    def _detail_request(self, url, title, date, section):
        url = _normalize_url(url)
        if not url:
            return None
        parsed = urlparse(url)
        if _ARTICLE_NO_SUFFIX_RE.search(parsed.path):
            url = urlunparse(parsed._replace(path=parsed.path + ".html"))
        if url in self._seen_articles:
            return None
        if not _is_article_url(url):
            return None
        host = (urlparse(url).hostname or "").lower()
        if not any(
            host == domain or host.endswith("." + domain) for domain in self.allowed_domains
        ):
            return None
        self._seen_articles.add(url)
        self._inc("miit/detail_requests")
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            meta={
                "section": section,
                "list_title": title,
                "list_date": date,
            },
            dont_filter=True,
        )

    def _inc(self, key, value=1):
        with contextlib.suppress(Exception):
            self.crawler.stats.inc_value(key, value)
