"""'国家市场监督管理总局'（'市场监管'）独立 XPath 爬虫。

站点：'https://www.samr.gov.cn'（国家市场监督管理总局）

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

已按站点真实结构校准（2026-12 实测）：

* 栏目页（/xw/*、/zw/*、/hd/*、/rkjcs/*）本身只有模板壳，列表内容由 CMS
  ``AuthorizedRead/unitbuild.js`` 调 ``/api-gateway/jpaas-publish-server/front/page/build/unit``
  返回 JSON（``data.html``）动态渲染；因此先抓栏目页解析出该单元的 queryData 参数，
  再请求单元接口取列表 HTML。
* 单元接口 HTML 末尾带 ``div.pagination``，属性 ``count``/``rows``/``pageNo`` 给出
  总条数与每页条数；翻页通过追加 ``paramJson={"pageNo":N,"pageSize":rows}`` 实现。
* 列表项：新闻类栏目为 ``li.nav04Left02_content``（标题在 ``a/@title``，日期在相邻
  ``li.nav04Left02_contenttime``）；检验检测司子站为 ``li.content-3-left-text``
  （日期在 ``div.contentRight01time``）；征集调查为 ``li.zjnav04Left02_content``
  （日期在 ``div.doctime``）。
* 详情页：标题/发布时间/信息来源/作者/栏目名来自 ``meta[name=ArticleTitle]``、
  ``meta[name=PubDate]``、``meta[name=ContentSource]``、``meta[name=Author]``、
  ``meta[name=ColumnName]``；正文容器为 ``div.Three_xilan_07``（总局/新闻/互动模板）
  或 ``div.zt_xilan_07``（检验检测司子站模板）。
* 站点按 TLS 指纹拦截普通下载器请求（瑞数 ``__jsluid_s``），栏目页可静态访问，但单元
  接口用普通 ``ssl``/curl 请求会返回 ``success:false``；使用仓库已有 curl_cffi
  Chrome 指纹中间件后可正常返回，故在 custom_settings 中配置 CURL_CFFI_HOSTS。
"""

import ast
import contextlib
import json
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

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
_ARTICLE_RE = re.compile(r"/art/\d{4}/art_[0-9a-zA-Z]+\.s?html?$")
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_AUTHOR_LABEL_RE = re.compile(r"作者\s*[:：]\s*([^\s，,；;|]{1,40})")
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share")

_UNIT_API_PATH = "/api-gateway/jpaas-publish-server/front/page/build/unit"
_UNIT_PREFERRED_TAGS = ("内容区域", "ajax分页", "当前内容")

# ---- 列表页（实测：单元接口返回的 HTML 片段）----
# 标准新闻/文件栏目 li.nav04Left02_content + 相邻 li.nav04Left02_contenttime；
# 检验检测司子站 li.content-3-left-text；征集调查 li.zjnav04Left02_content。
LIST_ITEM_XPATH = (
    "//li[(contains(@class,'nav04Left02_content') and not(contains(@class,'contenttime')))"
    " or contains(@class,'content-3-left-text')]"
)

# ---- 详情页（实测：meta 元数据 + 站点专属正文容器）----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//li[contains(@class,'xilan_03')]//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'Three_xilan_07')]",
    "//div[contains(@class,'zt_xilan_07')]",
    "//div[contains(@class,'TRS_Editor')]",
    "//div[@id='UCAP-CONTENT']",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='DC.date']/@content",
    "//meta[@name='dc.date']/@content",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)
DETAIL_SOURCE_XPATH = ("//meta[@name='ContentSource']/@content",)
DETAIL_CATEGORY_XPATH = ("//meta[@name='ColumnName']/@content",)

# 正文内需要剔除的模板节点（分享、打印、相关阅读、推荐、评论、分页）。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'comment')]",
)

# 取正文纯文本时按叶子块级节点分段，保留段落换行。
_BLOCK_XPATH = (
    ".//*[self::p or self::div or self::li or self::tr or self::h1 or self::h2 "
    "or self::h3 or self::h4 or self::h5 or self::h6]"
    "[not(descendant::p) and not(descendant::div) and not(descendant::li) "
    "and not(descendant::tr) and not(descendant::h1) and not(descendant::h2) "
    "and not(descendant::h3) and not(descendant::h4) and not(descendant::h5) "
    "and not(descendant::h6)]"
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


def _block_text(node):
    """按块级节点提取正文纯文本，保留段落换行。"""
    if node is None:
        return ""
    lines = []
    for block in node.xpath(_BLOCK_XPATH):
        text = _node_text(block)
        if text:
            lines.append(text)
    if not lines:
        return _node_text(node)
    return "\n".join(lines)


def _first_text(response, xpaths):
    for xpath in xpaths:
        for value in response.xpath(xpath).getall():
            text = _clean(value)
            if text:
                return text
    return ""


def _strip_label(value, labels):
    text = _clean(value)
    for label in labels:
        for sep in ("：", ":"):
            prefix = label + sep
            if text.startswith(prefix):
                return _clean(text[len(prefix):])
    return text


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


def _as_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _parse_query_data(raw):
    """把脚本属性 queryData 解析成 dict（兼容 JSON 与 Python 字面量）。"""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        pass
    try:
        value = ast.literal_eval(text)
        return value if isinstance(value, dict) else {}
    except (ValueError, SyntaxError):
        return {}


def _drop_boilerplate(node):
    """删除正文容器内的模板/推荐/分享节点，返回同一节点。"""
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    return node


_SYNCED_SECTION_URLS = [
    'https://www.samr.gov.cn/xw/index.html',
    'https://www.samr.gov.cn/hd/index.html',
    'https://www.samr.gov.cn/zw/sj/index.html',
    'https://www.samr.gov.cn/zw/sj/sjzx/qgrzsjtj/index.html',
    'https://www.samr.gov.cn/zw/zfxxgk/zfxxgkzn/index.html',
    'https://www.samr.gov.cn',
    'https://www.samr.gov.cn/zw/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2026n/srxxxcgcddesjwzqhjs/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2026n/dsjqysymmbhnltsfwy/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2026n/pcfatyschgpjzkddd/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2026n/slhjxzqzjgxxjy/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2026n/2026nzggpjzzcxcz/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2026n/scjdglstlgcss/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2025n/srxxxcgcddesjszqhjs/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2025n/zggpzcxcz/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2025n/sqxzjcgs/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2025n/zhzznjsjzwhgpjzsczx/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2025n/dsjqysymmbhnltsfwy/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2025n/ggf/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2024n/20thszqh/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2024n/jzz2024/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2024n/shxd/index.html',
    'https://www.samr.gov.cn/zt/ndzt/2024n/2ndqyfwy/index.html',
]

class XPathSamrGovCnSpider(scrapy.Spider):
    name = '128_samr_gov_cn'
    site_id = 'samr.gov.cn'
    site_name = '国家市场监督管理总局'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '国家市场监督管理总局'
    source_name = '国家市场监督管理总局'
    source_category = '市场监管'
    source_site = 'https://www.samr.gov.cn'
    allowed_domains = ['samr.gov.cn']
    entry_url = 'https://www.samr.gov.cn/'

    # 实测自首页导航与各栏目页：新闻 / 总局文件 / 政策解读 / 召回 / 处罚 / 法律法规 /
    # 互动访谈 / 征集调查 / 检验检测司动态等新闻、公告、动态、政策栏目。
    section_urls = [
        # 新闻
        'https://www.samr.gov.cn/xw/gdt/index.html',
        'https://www.samr.gov.cn/xw/sj/index.html',
        'https://www.samr.gov.cn/xw/zj/index.html',
        'https://www.samr.gov.cn/xw/df/index.html',
        'https://www.samr.gov.cn/xw/mtjj/index.html',
        'https://www.samr.gov.cn/xw/szyw/index.html',
        'https://www.samr.gov.cn/xw/xwfbt/index.html',
        'https://www.samr.gov.cn/xw/tp/index.html',
        'https://www.samr.gov.cn/xw/sp/index.html',
        # 政务公开：总局文件及子栏目
        'https://www.samr.gov.cn/zw/zjwj/index.html',
        'https://www.samr.gov.cn/zw/zjwj/yj/index.html',
        'https://www.samr.gov.cn/zw/zjwj/tz/index.html',
        'https://www.samr.gov.cn/zw/zjwj/gsgg/index.html',
        'https://www.samr.gov.cn/zw/zjwj/tbtg/index.html',
        'https://www.samr.gov.cn/zw/zjwj/zcjd/index.html',
        'https://www.samr.gov.cn/zw/xzcfjd/index.html',
        'https://www.samr.gov.cn/zw/zh/index.html',
        'https://www.samr.gov.cn/zw/wzjc/index.html',
        # 法律法规
        'https://www.samr.gov.cn/zw/flfg/fl/index.html',
        'https://www.samr.gov.cn/zw/flfg/xzfg/index.html',
        # 互动
        'https://www.samr.gov.cn/hd/zxft/index.html',
        'https://www.samr.gov.cn/hd/zjdc/index.html',
        # 检验检测司子站
        'https://www.samr.gov.cn/rkjcs/sjdt/tpxw/index.html',
        'https://www.samr.gov.cn/rkjcs/sjdt/gzdt/index.html',
        'https://www.samr.gov.cn/rkjcs/sjdt/dfdt/index.html',
        'https://www.samr.gov.cn/rkjcs/sjdt/hd/index.html',
        'https://www.samr.gov.cn/rkjcs/zcfg/index.html',
        'https://www.samr.gov.cn/rkjcs/tzgg/index.html',
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['samr.gov.cn', '*.samr.gov.cn'],
        # 瑞数按 TLS 指纹拦截：普通下载器请求单元接口返回 success:false，
        # curl_cffi 的 Chrome 指纹可正常取得列表 JSON。
        "CURL_CFFI_HOSTS": ['samr.gov.cn', '*.samr.gov.cn'],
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

    # 单栏目分页安全上限，超出部分记录到 stats，不使用全局 URL 预算截断。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_list_pages = set()
        self._reported_truncation = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            yield scrapy.Request(url, callback=self.parse, errback=self.errback)

    def errback(self, failure):
        self._stat_inc("samr_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目页 -> 单元接口 ----

    def parse(self, response):
        try:
            params, api_url = self._extract_unit_params(response)
            if not params:
                self._stat_inc("samr_sections_without_unit")
                self.logger.warning("no column unit found: %s", response.url)
                return
            yield self._build_unit_request(
                referer=response.url, params=params, api_url=api_url, page_no=1
            )
        except Exception:
            self._stat_inc("samr_section_parse_errors")
            self.logger.exception("section parse failed: %s", response.url)

    def _extract_unit_params(self, response):
        """解析栏目页中 AuthorizedRead 单元的 queryData（列内容单元）。"""
        candidates = []
        for script in response.xpath(
            "//script[@src and contains(@src,'AuthorizedRead/unitbuild.js')]"
        ):
            params = _parse_query_data(script.xpath("@querydata").get())
            if params.get("pageType") != "column":
                continue
            api_url = (script.xpath("@url").get() or "").strip() or _UNIT_API_PATH
            candidates.append((params, api_url))
        for params, api_url in candidates:
            if params.get("tagId") in _UNIT_PREFERRED_TAGS:
                return params, api_url
        if candidates:
            return candidates[0]
        return {}, ""

    def _build_unit_request(self, referer, params, api_url, page_no, page_size=None):
        query = dict(params)
        if page_no > 1:
            param_json = {"pageNo": page_no}
            if page_size:
                param_json["pageSize"] = page_size
            query["paramJson"] = json.dumps(param_json, separators=(",", ":"))
        target = urljoin(referer, api_url)
        url = f"{target}?{urlencode(query)}"
        return scrapy.Request(
            url,
            callback=self.parse_unit,
            errback=self.errback,
            headers={
                "Referer": referer,
                "X-Requested-With": "XMLHttpRequest",
            },
            meta={
                "unit_params": dict(params),
                "unit_api": api_url,
                "section": referer,
                "page_no": page_no,
            },
        )

    # ---- 单元接口列表 -> 详情 ----

    def parse_unit(self, response):
        try:
            payload = json.loads(response.text)
        except (ValueError, TypeError):
            self._stat_inc("samr_unit_json_errors")
            self.logger.warning("unit response is not json: %s", response.url)
            return
        if not payload.get("success"):
            self._stat_inc("samr_unit_failed")
            self.logger.warning("unit response success=false: %s", response.url)
            return

        html = (payload.get("data") or {}).get("html") or ""
        if not html:
            self._stat_inc("samr_unit_empty_html")
            return
        try:
            selector = scrapy.Selector(text=html)
            section = response.meta.get("section") or response.url
            found = 0
            for node in selector.xpath(LIST_ITEM_XPATH):
                anchor = node.xpath(".//a[@href]")
                if not anchor:
                    continue
                href = (anchor[0].xpath("@href").get() or "").strip()
                if not href:
                    continue
                found += 1
                url = self._normalize_url(urljoin(section, href))
                if not url or not self._same_site(url):
                    self._stat_inc("samr_offsite_links")
                    continue
                if not self._is_article(url):
                    self._stat_inc("samr_non_article_links")
                    continue
                if url in self._seen_articles:
                    continue
                self._seen_articles.add(url)

                title = _clean(anchor[0].xpath("@title").get()) or _node_text(anchor[0])
                list_date = self._list_date(node)
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self.errback,
                    meta={"list_title": title, "list_date": list_date, "section": section},
                )
            if found == 0:
                self._stat_inc("samr_list_pages_without_items")
                self.logger.warning("no list items parsed: %s", response.url)
            yield from self._next_page_requests(selector, response)
        except Exception:
            self._stat_inc("samr_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _next_page_requests(self, selector, response):
        """读取单元分页属性，逐页推进（不一次性展开，便于尽早停止）。"""
        page_node = selector.xpath("//div[contains(@class,'pagination')][1]")
        if not page_node:
            self._stat_inc("samr_list_pages_without_pagination")
            return
        count = _as_int(page_node.xpath("@count").get())
        rows = _as_int(page_node.xpath("@rows").get())
        page_no = _as_int(page_node.xpath("@pageno").get(), _as_int(response.meta.get("page_no"), 1))
        if count <= 0 or rows <= 0:
            return
        total_pages = (count + rows - 1) // rows
        limit = min(total_pages, self.max_pages_per_section)
        section = response.meta.get("section") or response.url
        if total_pages > limit and section not in self._reported_truncation:
            self._reported_truncation.add(section)
            self._stat_inc("samr_section_pages_truncated", total_pages - limit)
            self.logger.warning(
                "section %s truncated: %s of %s pages kept", section, limit, total_pages
            )
        next_no = page_no + 1
        if next_no > limit:
            return
        key = (section, next_no)
        if key in self._seen_list_pages:
            return
        self._seen_list_pages.add(key)
        yield self._build_unit_request(
            referer=section,
            params=response.meta.get("unit_params") or {},
            api_url=response.meta.get("unit_api") or _UNIT_API_PATH,
            page_no=next_no,
            page_size=rows,
        )

    def _list_date(self, node):
        for xpath in (
            ".//div[contains(@class,'doctime')]/text()",
            ".//div[contains(@class,'contentRight01time')]/text()",
            "following-sibling::li[contains(@class,'contenttime')][1]/text()",
        ):
            value = _clean(node.xpath(xpath).get())
            if value:
                return value
        return ""

    # ---- 详情页 ----

    def parse_detail(self, response):
        try:
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            content_node = self._extract_content_node(response)
            content = _block_text(content_node)
            content_html = content_node.get() if content_node is not None else ""
            images = html_images(content_html, response.url)
            # 纯图片稿件（如“一图读懂”图片栏目）正文可能很短甚至为空，
            # 此时只要有图片就保留；既无有效正文又无图片才视为解析失败。
            if content_node is None or (
                len(content) < self.min_content_length and not images
            ):
                self._stat_inc("samr_dropped_short_content")
                self.logger.warning("short content (%s chars): %s", len(content), response.url)
                return

            content_md = html_to_markdown(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = self._extract_author(response)
            source = _strip_label(
                _first_text(response, DETAIL_SOURCE_XPATH), ("信息来源", "来源")
            ) or self.source_name
            category = _first_text(response, DETAIL_CATEGORY_XPATH) or self.source_category
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": source,
                "source_site": self.source_site,
                "source_category": category,
                "domain": host,
            }
        except Exception:
            self._stat_inc("samr_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“最长文本节点”猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                if len(_block_text(node)) >= self.min_content_length:
                    return node
                # 图片新闻正文可能只有图注，不能因文本短就丢掉整篇。
                if node.xpath(".//img"):
                    return node
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        for match in _LABEL_DATE_RE.finditer(response.text[:50000]):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        return ""

    def _extract_author(self, response):
        author = _strip_label(_first_text(response, DETAIL_AUTHOR_XPATH), ("作者",))
        if author:
            return author
        meta_line = _clean(
            " ".join(response.xpath("//li[contains(@class,'xilan_04')]//text()").getall())
        )
        match = _AUTHOR_LABEL_RE.search(meta_line)
        if match:
            return _clean(match.group(1))
        return ""

    # ---- URL 处理 ----

    def _stat_inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return ""
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        return urlunparse(
            (parsed.scheme, parsed.netloc.lower(), path, "", urlencode(query), "")
        )

    def _same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "samr.gov.cn" or host.endswith(".samr.gov.cn")

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
