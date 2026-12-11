"""'浙江省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'https://gzw.zj.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``xpath(...)`` 完成。

已按站点真实结构校准（2026-12 实测）：

* 栏目页静态壳只给出 ``script[url=/api-gateway/.../page/build/unit]`` 的 queryData，
  列表数据必须请求该 unit 接口；接口参数是 queryData 展开 + ``paramJson``（JSON 字符串，
  形如 ``{"pageNo":2,"pageSize":20}``），返回 ``data.html`` 片段；
* 媒体关注等栏目把列表与 ``table.pagination`` 直接服务端渲染在栏目页里，
  ``table.pagination`` 同样带 queryData/count/rows，可复用同一 unit 接口翻页；
* 列表项为 ``li > a``，标题是 a 的直接文本，日期在 ``span`` 里；
* 详情页正文容器为 ``div.g_content``，标题/发布时间/作者/信息来源分别来自
  ``meta[name=ArticleTitle]``、``meta[name=PubDate]``、``meta[name=Author]``、
  ``meta[name=ContentSource]``，头部信息在 ``div.g_info``；
* 详情 URL 有两种真实形态：``/col/colNNNNNNN/art/2026/art_<hash>.html`` 与
  ``/art/2026/2/1/art_1229430735_31372.html``，统一以路径含 ``/art/`` 且以
  ``.html`` 结尾判定；
* 站点只开放 https，http 端口不可达，因此同站链接统一升级为 https。
"""

import contextlib
import json
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from scrapy.selector import Selector

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_DATE_SUFFIX_RE = re.compile(r"\s*20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?\s*$")
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_SECTION_PATH_RE = re.compile(r"^/col/col\d+/index\.html$")
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share_token", "_x_tr")

# ---- 栏目页 unit 接口（实测：所有栏目共用同一接口与 tplSetId）----
DEFAULT_UNIT_URL = "/api-gateway/jpaas-publish-server/front/page/build/unit"
DEFAULT_WEB_ID = "3729"
DEFAULT_TPL_SET_ID = "JvChtfoeSRgwDriF6ZxkH"
UNIT_PAGE_SIZE = 20

# ---- 列表页（实测：div#信息列表 > div.page-content > li > a + span 日期）----
LIST_ANCHOR_XPATH = (
    "//div[contains(@class,'page-content')]//a[@href]",
    "//div[@id='信息列表']//a[@href]",
    "//li//a[@href]",
)
# ---- 详情页（实测：div.g_content / meta ArticleTitle、PubDate、Author、ContentSource）----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//div[contains(@class,'g_title')]//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'g_content')]",
    "//div[@id='zoom']",
    "//div[contains(@class,'TRS_Editor')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//span[contains(@class,'g_pubdate')]//text()",
    "//div[contains(@class,'g_info')]//text()",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//div[contains(@class,'g_info')]//text()",
)
DETAIL_CATEGORY_XPATH = ("//meta[@name='ColumnName']/@content",)

# 正文内需要剔除的模板节点（分享、打印、相关阅读、推荐、评论）。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//form",
    ".//img[starts-with(@src,'file:')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'print')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'comment')]",
)

# 取正文纯文本时按叶子块级节点分段，避免整页文本压平成一行。
_BLOCK_XPATH = (
    ".//*[self::p or self::div or self::li or self::tr or self::h1 or self::h2 "
    "or self::h3 or self::h4 or self::h5 or self::h6]"
    "[not(descendant::p) and not(descendant::div) and not(descendant::li) "
    "and not(descendant::tr) and not(descendant::h1) and not(descendant::h2) "
    "and not(descendant::h3) and not(descendant::h4) and not(descendant::h5) "
    "and not(descendant::h6)]"
)

# 非新闻/内容栏目：相关下载、视频、网站信息、年度报表不进入采集。
EXCLUDED_SECTION_KEYWORDS = (
    "相关下载",
    "视频宣传",
    "网站基本信息",
    "网站年度工作报表",
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _strip_label(value, labels):
    text = _clean(value)
    for label in labels:
        for sep in ("：", ":"):
            prefix = label + sep
            if text.startswith(prefix):
                return _clean(text[len(prefix) :])
    return text


def _plain_text(selector):
    parts = selector.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean("".join(parts))


def _block_text(selector):
    """按叶子块级节点提取正文纯文本，保留段落换行。"""
    lines = []
    for block in selector.xpath(_BLOCK_XPATH):
        text = _plain_text(block)
        if text:
            lines.append(text)
    if lines:
        return "\n".join(lines)
    return _clean(
        " ".join(
            selector.xpath(
                "//text()[not(ancestor::script) and not(ancestor::style) and "
                "not(ancestor::noscript)]"
            ).getall()
        )
    )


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
    'http://gzw.zj.gov.cn/col/col1229430728/index.html',
    'http://gzw.zj.gov.cn/col/col1229430735/index.html',
    'http://gzw.zj.gov.cn/col/col1229430638/index.html',
    'http://gzw.zj.gov.cn/col/col1229430652/index.html',
    'http://gzw.zj.gov.cn/col/col1229430732/index.html',
    'http://gzw.zj.gov.cn/col/col1229430915/index.html?number=D001',
    'http://gzw.zj.gov.cn/col/col1229430661/index.html',
    'http://gzw.zj.gov.cn/col/col1229430704/index.html',
    'http://gzw.zj.gov.cn/col/col1229452078/index.html',
    'http://gzw.zj.gov.cn/col/col1229452119/index.html',
    'http://gzw.zj.gov.cn/col/col1229430717/index.html',
    'http://gzw.zj.gov.cn/col/col1229430932/index.html',
    'http://gzw.zj.gov.cn/col/col1229430933/index.html',
    'http://gzw.zj.gov.cn/col/col1229430929/index.html',
    'http://gzw.zj.gov.cn/col/col1229430931/index.html',
    'http://gzw.zj.gov.cn/col/col1229896062/index.html',
    'http://gzw.zj.gov.cn/col/col1229430935/index.html',
    'http://gzw.zj.gov.cn/col/col1229430936/index.html',
    'http://gzw.zj.gov.cn/col/col1229562581/index.html',
    'http://gzw.zj.gov.cn/col/col1229430753/index.html',
    'http://gzw.zj.gov.cn/col/col1229838688/index.html',
    'http://gzw.zj.gov.cn/col/col1229838694/index.html',
    'http://gzw.zj.gov.cn/col/col1229838696/index.html',
    'http://gzw.zj.gov.cn/col/col1229839255/index.html',
    'http://gzw.zj.gov.cn/col/col1229826061/index.html',
    'http://gzw.zj.gov.cn/col/col1229826062/index.html',
    'http://gzw.zj.gov.cn/col/col1229430914/index.html',
    'http://gzw.zj.gov.cn/',
]

class XPathGzwZjGovCnSpider(scrapy.Spider):
    name = '094_gzw_zj_gov_cn'
    site_id = 'gzw.zj.gov.cn'
    site_name = '浙江省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '浙江省国有资产监督管理委员会'
    source_name = '浙江省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'https://gzw.zj.gov.cn/'
    allowed_domains = ['zj.gov.cn']
    entry_url = 'https://gzw.zj.gov.cn/'

    # 实测自首页与各栏目页 gm_siblingsCol 的新闻/公告/动态/政策/要闻类栏目。
    section_urls = [
        'https://gzw.zj.gov.cn/col/col1229430728/index.html',  # 国资要闻
        'https://gzw.zj.gov.cn/col/col1229430732/index.html',  # 通知公告
        'https://gzw.zj.gov.cn/col/col1229430735/index.html',  # 时政要闻
        'https://gzw.zj.gov.cn/col/col1229430720/index.html',  # 企业发展
        'https://gzw.zj.gov.cn/col/col1229452119/index.html',  # 产权管理
        'https://gzw.zj.gov.cn/col/col1229430717/index.html',  # 企业改革
        'https://gzw.zj.gov.cn/col/col1229430723/index.html',  # 财务评价
        'https://gzw.zj.gov.cn/col/col1229452078/index.html',  # 国企党建
        'https://gzw.zj.gov.cn/col/col1229430652/index.html',  # 媒体关注
        'https://gzw.zj.gov.cn/col/col1229430932/index.html',  # 省属企业
        'https://gzw.zj.gov.cn/col/col1229430933/index.html',  # 全省国资监管企业
        'https://gzw.zj.gov.cn/col/col1229837663/index.html',  # 涉企政策直达
        'https://gzw.zj.gov.cn/col/col1229430753/index.html',  # 浙江国资信息
        'https://gzw.zj.gov.cn/col/col1229430704/index.html',  # 重要专题
        'https://gzw.zj.gov.cn/col/col1229460871/index.html',  # 专题专栏
        'https://gzw.zj.gov.cn/col/col1229693633/index.html',  # 主题教育（归档）
        'https://gzw.zj.gov.cn/col/col1229430915/index.html',  # 法定主动公开内容
        'https://gzw.zj.gov.cn/col/col1229430905/index.html',  # 政府信息公开制度
        'https://gzw.zj.gov.cn/col/col1229430914/index.html',  # 政府信息公开年报
        'https://gzw.zj.gov.cn/col/col1229430913/index.html',  # 政府信息公开指南
        'https://gzw.zj.gov.cn/col/col1229430661/index.html',  # 政府信息公开
        'https://gzw.zj.gov.cn/col/col1229430639/index.html',  # 国资动态
        'https://gzw.zj.gov.cn/col/col1229430638/index.html',  # 国资监管
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['zj.gov.cn', '*.zj.gov.cn'],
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

    # 每栏目分页安全上限；超过部分写入 stats，不做全局 URL 预算截断。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_sections = {self._normalize_url(url) for url in self.start_urls}
        self._seen_unit_pages = set()
        self._reported_truncation = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                errback=self.errback,
                meta={"section_title": ""},
            )

    def errback(self, failure):
        self._stat_inc("gzw_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ------------------------------------------------------------------ 栏目页

    def parse_section(self, response):
        try:
            self._stat_inc("gzw_section_pages")
            section_title = _clean(response.meta.get("section_title")) or self._column_name(response)

            # 栏目页静态渲染的列表（媒体关注等），先抓第一页。
            yield from self._iter_list_requests(response, response.url, section_title)

            configs = self._parse_unit_configs(response)
            if not configs:
                self._stat_inc("gzw_section_without_unit_config")
                self.logger.warning("no unit config on section page: %s", response.url)
                return

            for cfg in configs:
                key = (cfg["pageId"], cfg["tagId"], 1)
                if key in self._seen_unit_pages:
                    continue
                self._seen_unit_pages.add(key)
                yield self._unit_request(cfg, 1, response.url, section_title)
        except Exception:
            self._stat_inc("gzw_section_parse_errors")
            self.logger.exception("section parse failed: %s", response.url)

    def _parse_unit_configs(self, response):
        """从栏目页 script[url] 或 table.pagination 的 queryData 提取 unit 接口参数。"""
        configs = {}
        for script in response.xpath("//script[@url]"):
            attrs = {str(key).lower(): value for key, value in script.attrib.items()}
            cfg = self._build_unit_config(
                attrs.get("querydata"), attrs.get("url"), attrs.get("webid")
            )
            if cfg:
                configs.setdefault((cfg["pageId"], cfg["tagId"]), cfg)

        for table in response.xpath("//table[contains(@class,'pagination')]"):
            attrs = {str(key).lower(): value for key, value in table.attrib.items()}
            cfg = self._build_unit_config(
                attrs.get("querydata"), attrs.get("uniturl"), None
            )
            if not cfg:
                continue
            cfg["rows"] = self._to_int(attrs.get("rows"))
            cfg["count"] = self._to_int(attrs.get("count"))
            configs.setdefault((cfg["pageId"], cfg["tagId"]), cfg)
        return list(configs.values())

    def _build_unit_config(self, raw_query, unit_url, web_id):
        if not raw_query:
            return None
        data = None
        try:
            data = json.loads(str(raw_query).replace("'", '"'))
        except (TypeError, ValueError):
            data = dict(re.findall(r"'([^']+)'\s*:\s*'([^']*)'", str(raw_query)))
        if not isinstance(data, dict):
            return None
        page_id = str(data.get("pageId") or "").strip()
        tag_id = str(data.get("tagId") or "").strip()
        tpl_set_id = str(data.get("tplSetId") or DEFAULT_TPL_SET_ID).strip()
        if not page_id or not tag_id or not tpl_set_id:
            return None
        return {
            "pageId": page_id,
            "tagId": tag_id,
            "tplSetId": tpl_set_id,
            "webId": str(data.get("webId") or web_id or DEFAULT_WEB_ID),
            "parseType": str(data.get("parseType") or "bulidstatic"),
            "pageType": str(data.get("pageType") or "column"),
            "editType": str(data.get("editType") or "null"),
            "unit_url": unit_url or DEFAULT_UNIT_URL,
            "rows": 0,
            "count": 0,
        }

    def _unit_request(self, cfg, page_no, section_url, section_title):
        page_size = cfg.get("rows") or UNIT_PAGE_SIZE
        params = {
            "webId": cfg["webId"],
            "pageId": cfg["pageId"],
            "parseType": cfg["parseType"],
            "pageType": cfg["pageType"],
            "tagId": cfg["tagId"],
            "tplSetId": cfg["tplSetId"],
            "editType": cfg["editType"],
            "paramJson": json.dumps(
                {"pageNo": page_no, "pageSize": page_size}, ensure_ascii=False
            ),
        }
        unit_url = urljoin(self.entry_url, cfg["unit_url"])
        separator = "&" if "?" in unit_url else "?"
        url = unit_url + separator + urlencode(params)
        return scrapy.Request(
            url,
            callback=self.parse_unit,
            errback=self.errback,
            headers={"Referer": section_url or self.entry_url},
            meta={
                "unit": dict(cfg),
                "page": page_no,
                "section_url": section_url,
                "section_title": section_title,
            },
        )

    def parse_unit(self, response):
        try:
            self._stat_inc("gzw_unit_pages")
            payload = response.json()
            html_fragment = ((payload or {}).get("data") or {}).get("html") or ""
            if not html_fragment:
                self._stat_inc("gzw_unit_empty_html")
                self.logger.warning("empty unit html: %s", response.url)
                return

            selector = Selector(text=html_fragment)
            section_title = _clean(response.meta.get("section_title")) or self._column_name(response)
            base_url = response.meta.get("section_url") or self.entry_url
            yield from self._iter_list_requests(selector, base_url, section_title)

            page_no = int(response.meta.get("page") or 1)
            if page_no != 1:
                return
            cfg = response.meta.get("unit") or {}
            count, rows = self._pagination_info(selector)
            # 部分栏目（如媒体关注）分页信息在栏目页壳上而不在接口片段里，
            # 此时退回栏目页 table.pagination 的 count/rows。
            if (not count or not rows) and cfg.get("count") and cfg.get("rows"):
                count, rows = cfg["count"], cfg["rows"]
            if not count or not rows:
                self._stat_inc("gzw_unit_pagination_unknown")
                self.logger.warning("pagination unknown: %s", response.url)
                return
            cfg["rows"] = rows
            total_pages = (count + rows - 1) // rows
            limit = min(total_pages, self.max_pages_per_section)
            section_key = (cfg.get("pageId"), cfg.get("tagId"))
            if total_pages > limit and section_key not in self._reported_truncation:
                self._reported_truncation.add(section_key)
                self._stat_inc("gzw_section_pages_truncated", total_pages - limit)
                self.logger.warning(
                    "section %s truncated: keep %s of %s pages",
                    section_key,
                    limit,
                    total_pages,
                )
            for next_page in range(2, limit + 1):
                key = (cfg.get("pageId"), cfg.get("tagId"), next_page)
                if key in self._seen_unit_pages:
                    continue
                self._seen_unit_pages.add(key)
                yield self._unit_request(
                    cfg,
                    next_page,
                    response.meta.get("section_url") or "",
                    section_title,
                )
        except Exception:
            self._stat_inc("gzw_unit_parse_errors")
            self.logger.exception("unit parse failed: %s", response.url)

    def _pagination_info(self, selector):
        for table in selector.xpath("//table[contains(@class,'pagination')]"):
            attrs = {str(key).lower(): value for key, value in table.attrib.items()}
            count = self._to_int(attrs.get("count"))
            rows = self._to_int(attrs.get("rows"))
            if count and rows:
                return count, rows
        return 0, 0

    # ------------------------------------------------------------- 列表/栏目发现

    def _iter_list_requests(self, selector, base_url, section_title):
        anchors = []
        for xpath in LIST_ANCHOR_XPATH:
            anchors = selector.xpath(xpath)
            if anchors:
                break
        if not anchors:
            self._stat_inc("gzw_empty_list_pages")
            self.logger.warning("no list anchors: %s", base_url)
            return

        for anchor in anchors:
            href = _clean(anchor.xpath("./@href").get())
            if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
                continue
            url = self._normalize_url(urljoin(base_url, href))
            if not url or not self._is_same_site(url):
                self._stat_inc("gzw_external_links")
                continue
            title = self._anchor_title(anchor)
            if self._is_section_url(url):
                request = self._section_request(url, title)
                if request is not None:
                    yield request
                continue
            if not self._is_article_url(url):
                self._stat_inc("gzw_non_article_links")
                continue
            if url in self._seen_articles:
                continue
            self._seen_articles.add(url)
            self._stat_inc("gzw_article_enqueued")
            yield scrapy.Request(
                url,
                callback=self.parse_detail,
                errback=self.errback,
                meta={
                    "list_title": title,
                    "list_date": self._anchor_date(anchor),
                    "section_title": section_title,
                },
            )

    def _section_request(self, url, title):
        if self._is_excluded_section(title):
            return None
        if url in self._seen_sections:
            return None
        self._seen_sections.add(url)
        self._stat_inc("gzw_sections_discovered")
        self.logger.info("discovered section: %s %s", title, url)
        return scrapy.Request(
            url,
            callback=self.parse_section,
            errback=self.errback,
            meta={"section_title": title},
        )

    def _anchor_title(self, anchor):
        text = _clean(" ".join(anchor.xpath("./text()").getall()))
        if not text:
            text = _clean(anchor.xpath("string(.)").get())
        return _DATE_SUFFIX_RE.sub("", text).strip()

    def _anchor_date(self, anchor):
        raw = _clean(" ".join(anchor.xpath(".//span//text()").getall()))
        if not raw:
            raw = _clean(anchor.xpath("string(.)").get())
        match = _DATE_RE.search(raw)
        return match.group(0) if match else ""

    def _column_name(self, response):
        for xpath in ("//meta[@name='ColumnName']/@content", "//title/text()"):
            value = _first_text(response, (xpath,))
            if value:
                return value
        return ""

    # ------------------------------------------------------------------ 详情页

    def parse_detail(self, response):
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            content_selector, content = self._extract_content(response)
            if content_selector is None:
                self._stat_inc("gzw_no_content_container")
                self.logger.warning("no content container: %s", response.url)
                return
            if len(content) < self.min_content_length:
                self._stat_inc("gzw_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            content_html = content_selector.xpath("//body").get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = [
                image
                for image in html_images(content_html, response.url)
                if image.startswith(("http://", "https://"))
            ]
            publish_time, raw_publish_time = self._extract_date(response)
            author = self._extract_author(response)
            source = self._extract_source(response)
            category = _first_text(response, DETAIL_CATEGORY_XPATH) or self.source_category
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

            self._stat_inc("gzw_articles_yielded")
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "raw_publish_time": raw_publish_time,
                "author": author,
                "source": source,
                "source_site": self.source_site,
                "source_category": category,
                "domain": host,
            }
        except Exception:
            self._stat_inc("gzw_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content(self, response):
        """站点专属正文容器命中即用；不使用“最长文本节点”猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                raw_html = node.get() or ""
                if not raw_html:
                    continue
                fragment = Selector(text=raw_html)
                self._drop_bad_nodes(fragment)
                text = _block_text(fragment)
                if text:
                    return fragment, text
        return None, ""

    def _drop_bad_nodes(self, selector):
        for xpath in BAD_NODE_XPATHS:
            for bad in selector.xpath(xpath):
                root = getattr(bad, "root", None)
                if root is not None and hasattr(root, "drop_tree"):
                    with contextlib.suppress(AttributeError, AssertionError, ValueError):
                        root.drop_tree()

    def _extract_author(self, response):
        author = _strip_label(_first_text(response, DETAIL_AUTHOR_XPATH), ("作者", "撰稿", "编辑"))
        if author in ("-", "—", "无", "未知", "null"):
            return ""
        return author

    def _extract_source(self, response):
        source = _strip_label(
            _first_text(response, DETAIL_SOURCE_XPATH), ("信息来源", "来源", "信息源")
        )
        if source and not _DATE_RE.search(source):
            return source
        return self.source_name

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized, _clean(value)
        info = _clean(
            " ".join(response.xpath("//div[contains(@class,'g_info')]//text()").getall())
        )
        label_match = _LABEL_DATE_RE.search(info)
        if label_match:
            normalized = _normalize_date(label_match.group(1))
            if normalized:
                return normalized, _clean(label_match.group(1))
        else:
            match = _DATE_RE.search(info)
            if match:
                normalized = _normalize_date(match.group(0))
                if normalized:
                    return normalized, _clean(match.group(0))
        fallback = _normalize_date(response.meta.get("list_date"))
        if fallback:
            return fallback, _clean(response.meta.get("list_date"))
        return "", ""

    # ---------------------------------------------------------------- URL 处理

    def _normalize_url(self, url):
        if not url:
            return ""
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        # 站点只开放 https，同站链接统一升级，避免 http 端口不可达。
        scheme = "https" if host == "gzw.zj.gov.cn" or host.endswith(".gzw.zj.gov.cn") else parsed.scheme
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        return urlunparse((scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "gzw.zj.gov.cn" or host.endswith(".gzw.zj.gov.cn")

    def _is_section_url(self, url):
        return bool(_SECTION_PATH_RE.match(urlparse(url).path))

    def _is_article_url(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        if "/art/" not in path:
            return False
        return path.endswith((".html", ".htm", ".shtml"))

    def _is_excluded_section(self, title):
        text = _clean(title)
        return any(keyword in text for keyword in EXCLUDED_SECTION_KEYWORDS)

    @staticmethod
    def _to_int(value):
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return 0

    def _stat_inc(self, key, count=1):
        stats = getattr(getattr(self, "crawler", None), "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)
