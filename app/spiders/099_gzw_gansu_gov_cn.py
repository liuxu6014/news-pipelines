"""甘肃省人民政府国有资产监督管理委员会（gzw.gansu.gov.cn）独立 XPath 爬虫。

站点使用瑞数 / RiverSecurity 反爬（裸请求返回 412 + JS 挑战），因此
``custom_settings`` 把本域交给项目已有的 Playwright 渲染中间件，再在渲染后的
DOM 上用 XPath 解析。全部抓取/解析逻辑自包含在本文件内，直接继承
``scrapy.Spider``，不依赖任何项目级公共爬虫基类。

已按真实页面核对的结构（探测快照见 ``run_state/probe/099_gzw_gansu_gov_cn/``）：

* 栏目列表页：``/gzw/cNNNNNN/list.shtml``、``/gzw/cNNNNNN/xxgk_list.shtml``。
  页面 JS（``listPage.js`` / ``listPage1.js``）会把接口第一页写入
  ``ul#newsList > li``，每条为 ``span.em``（日期）+ ``a[@href][@title]``；
  原始 HTML 里这段只是被注释的模板，因此列表解析失败时以 JSON 接口为准。
* 分页：同一段 JS 读取 ``meta[name=channelId]``，请求
  ``/common/search/<channelId>?_isAgg=true&_isJson=true&_pageSize=20&_template=index&page=N``，
  返回 JSON：``data.total`` / ``data.rows`` / ``data.results[].title|url|publishedTimeStr``。
* 详情页：正文容器为 ``div[@id='content']``（普通文章为 ``div.zwe#content``，
  信息公开文章为 ``div.links_words > div#content``）；标题为
  ``div.Viewsl > h1`` 或 ``div.links_tit``；时间行为 ``div.zze``
  （“出处：… 发布时间：YYYY-MM-DD HH:MM”）或 ``meta[name=PubDate]``。
* 站点没有“作者”字段，``div.zze`` 的“出处”是处室/来源，因此 author 输出空字符串。

所有 URL 在入队前规范化并按“栏目 / 文章”两套集合分别去重；单页、单篇失败
只计入 stats 并记日志，不中断整站。
"""

import contextlib
import json
import math
import re
from copy import deepcopy
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree

from app.html_markdown import html_images, html_to_markdown

_BASE_URL = "https://gzw.gansu.gov.cn/"
_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
# 真实详情 URL：/gzw/<栏目>/<YYYYMM>/<id>.shtml（含 cNNNNNN 与 qljg 等栏目名）。
_DETAIL_PATTERN = re.compile(r"^/gzw/[A-Za-z0-9_]+/\d{6}/[^/]+\.shtml$", re.I)
_TRACKING_PREFIXES = ("utm_",)
_TRACKING_PARAMS = {
    "spss",
    "from",
    "scene",
    "click_id",
    "poc_token",
    "share_token",
    "isappinstalled",
}

# 详情正文的站点真实容器（按优先级固定命中，不做“最长文本节点”兜底）。
CONTENT_XPATHS = (
    "//div[@id='content']",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' zwe ')]",
    "//div[contains(@class,'links_words')]//div[@id='content']",
)

# 列表页服务端渲染项。
LIST_ITEM_XPATH = "//ul[@id='newsList']/li"

# 需要在正文 HTML 中剔除的区块（正文容器本身实测不含这些，做防御性清理）。
_JUNK_TAGS = ("script", "style", "noscript", "iframe", "form", "nav", "aside", "footer", "header")
_JUNK_CLASS_TOKENS = (
    "related",
    "recommend",
    "share",
    "comment",
    "pagination",
    "sidebar",
    "breadcrumb",
    "footer",
)

# (栏目名, 列表页 URL, channelId)。channelId 取自真实列表页 meta[name=channelId]。
# 站点为政府 CMS，栏目列表页与 JSON 分页接口一一对应。
CHANNELS = (
    ("国资要闻", "https://gzw.gansu.gov.cn/gzw/c108976/list.shtml", "d1db3c4cf93a488bb253d7ae2d378ac3"),
    ("通知公告", "https://gzw.gansu.gov.cn/gzw/c109030/list.shtml", "df413ea360454243913766486f0f54ff"),
    ("国企动态", "https://gzw.gansu.gov.cn/gzw/c108980/list.shtml", "f6b2cb29b8604f3e992c4420dae59475"),
    ("时政要闻", "https://gzw.gansu.gov.cn/gzw/c108972/list.shtml", "30dcefe5f0384c5f8b3c9be528c6d46e"),
    ("国企党建", "https://gzw.gansu.gov.cn/gzw/c115505/list.shtml", "d02a27725060499999fc856bddf18836"),
    ("市州国资", "https://gzw.gansu.gov.cn/gzw/c115503/list.shtml", "4fbe4a8284e34ac0b10e9db3dba64f2c"),
    ("国企改革-工作动态", "https://gzw.gansu.gov.cn/gzw/c115510/list.shtml", "2b870478ebf8404cb7a02a844fb405e6"),
    ("国企改革-典型案例", "https://gzw.gansu.gov.cn/gzw/c115511/list.shtml", "659d00d56c4e4436a76b6b954671947f"),
    ("纪检监察-政策文件", "https://gzw.gansu.gov.cn/gzw/c109024/list.shtml", "469c75528ebc4dbc9a03bb266cde135a"),
    ("纪检监察-工作动态", "https://gzw.gansu.gov.cn/gzw/c109025/list.shtml", "6fb954f67da64c418eac2e6dfe143c47"),
    ("纪检监察-通报曝光", "https://gzw.gansu.gov.cn/gzw/c109026/list.shtml", "00acccbf293b4a1dae66f869fcee39bd"),
    ("政策解读", "https://gzw.gansu.gov.cn/gzw/c110895/xxgk_list.shtml", "34b78226f50c413ca603717d77ee1827"),
    ("新闻发布", "https://gzw.gansu.gov.cn/gzw/c109009/xxgk_list.shtml", "08c5eba5994347ae9189f9f89d989ec7"),
    ("政策文件-省政府国资委文件", "https://gzw.gansu.gov.cn/gzw/c115543/xxgk_list.shtml", "c71a90c63fe94b0aaa78c83eccb9f32f"),
    ("人事信息", "https://gzw.gansu.gov.cn/gzw/c108993/xxgk_list.shtml", "49c3d9faf5914b96935d946c7b4077a0"),
    ("经济运行", "https://gzw.gansu.gov.cn/gzw/c109002/xxgk_list.shtml", "16c295fd363b4a79a2d986b553f68827"),
)

_SECTION_URLS = [url for _, url, _ in CHANNELS]


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    )
    # Scrapy SelectorList 有 getall()；lxml 元素返回的是 list[str]。
    if hasattr(parts, "getall"):
        parts = parts.getall()
    return _clean(" ".join(str(part) for part in parts))


def _normalize_date(value):
    text = _clean(value)
    if not text:
        return ""
    match = _DATE_RE.search(text)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        hour = int(match.group(4) or 0)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
        try:
            return datetime(year, month, day, hour, minute, second).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


_SYNCED_SECTION_URLS = [
    'http://gzw.gansu.gov.cn/',
    'https://gzw.gansu.gov.cn/gzw/c109018/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c109017/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c115552/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c115553/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c109004/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c115500/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c109005/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c108997/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/qljg/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c109007/xxgk_list.shtml',
    'https://gzw.gansu.gov.cn/gzw/gzwesjwzqh/zhuanti_sy.shtml',
    'https://gzw.gansu.gov.cn/gzw/xxgcxc/zhuanti_sy.shtml',
    'https://gzw.gansu.gov.cn/gzw/c115522/zhuanti_sy.shtml',
    'https://gzw.gansu.gov.cn/gzw/c115523/list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c115524/list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c115525su/list.shtml',
    'https://gzw.gansu.gov.cn/gzw/c115525s/list.shtml',
]

class XPathGzwGansuGovCnSpider(scrapy.Spider):
    name = "099_gzw_gansu_gov_cn"
    site_id = "gzw.gansu.gov.cn"
    site_name = "甘肃省国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "甘肃省国有资产监督管理委员会"
    source_name = "甘肃省国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = _BASE_URL

    allowed_domains = ["gzw.gansu.gov.cn"]
    entry_url = "https://gzw.gansu.gov.cn/gzw/index.shtml"
    section_urls = list(_SECTION_URLS)
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # 站点必须执行 JS 挑战（瑞数 412），交给项目 Playwright 中间件；只放行本站域。
    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gzw.gansu.gov.cn"],
        "PLAYWRIGHT_HOSTS": ["gzw.gansu.gov.cn"],
        "PLAYWRIGHT_CONCURRENCY_PER_HOST": 1,
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 40,
        "RETRY_TIMES": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 挑战响应（412 等）也进入回调，便于用同一 URL 重试而不是静默丢弃。
    handle_httpstatus_list = [400, 403, 412, 429, 500, 502, 503]

    base_url = _BASE_URL
    page_size = 20
    max_pages_per_channel = 200
    detail_url_patterns = (_DETAIL_PATTERN.pattern,)
    exclude_url_patterns = (_BINARY_EXT.pattern,)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._api_started = set()

    # ------------------------------------------------------------------ 入口
    async def start(self):
        for request in self._build_start_requests():
            yield request

    def _build_start_requests(self):
        for label, list_url, channel_id in CHANNELS:
            normalized = self._normalize_url(list_url)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield scrapy.Request(
                list_url,
                callback=self.parse_list,
                errback=self._list_errback,
                meta={
                    "channel_label": label,
                    "channel_id": channel_id,
                    "list_url": list_url,
                    "list_retry": 0,
                },
                dont_filter=True,
                priority=0,
            )
            if channel_id and channel_id not in self._api_started:
                self._api_started.add(channel_id)
                yield self._api_request(channel_id, 1, label, list_url)

    def _api_request(self, channel_id, page, label, list_url, retry=0):
        url = (
            f"{self.base_url}common/search/{channel_id}"
            "?_isAgg=true&_isJson=true"
            f"&_pageSize={self.page_size}&_template=index&_rangeTimeGte=&_channelName="
            f"&page={page}"
        )
        return scrapy.Request(
            url,
            callback=self.parse_api,
            errback=self._api_errback,
            meta={
                "channel_id": channel_id,
                "channel_label": label,
                "list_url": list_url,
                "api_page": page,
                "api_retry": retry,
            },
            dont_filter=True,
            priority=0,
        )

    # -------------------------------------------------------------- 列表页
    def parse_list(self, response):
        try:
            label = _clean(response.meta.get("channel_label"))
            channel_id = _clean(response.meta.get("channel_id"))
            meta_channel = _clean(response.xpath("//meta[@name='channelId']/@content").get())
            column_name = _clean(response.xpath("//meta[@name='ColumnName']/@content").get())
            if column_name and not label:
                label = column_name

            items = response.xpath(LIST_ITEM_XPATH)
            if not items:
                # 可能是挑战页或由 JS 渲染的空 ul；同一 URL 再试一次。
                retry = int(response.meta.get("list_retry", 0) or 0)
                if retry < 2 and not meta_channel:
                    meta = dict(response.meta)
                    meta["list_retry"] = retry + 1
                    yield scrapy.Request(
                        response.url,
                        callback=self.parse_list,
                        errback=self._list_errback,
                        meta=meta,
                        dont_filter=True,
                        priority=1,
                    )
                    return
                self._inc("list_empty")
                self.logger.info("列表页无服务端条目（可能由 JSON 接口提供）：%s", response.url)

            for node in items:
                href = _clean(node.xpath("./a/@href").get())
                title = _clean(node.xpath("./a/@title").get())
                if not title:
                    title = _clean(" ".join(node.xpath("./a//text()").getall()))
                date = _clean(node.xpath("./span[contains(@class,'em')]/text()").get())
                if not href or not title:
                    continue
                request = self._detail_request(href, title, date, label)
                if request is not None:
                    yield request

            # 站点真实 channelId 与硬编码不一致时，补一次正确的 JSON 首页请求。
            if meta_channel and meta_channel not in self._api_started:
                self._api_started.add(meta_channel)
                yield self._api_request(meta_channel, 1, label, response.url)
            elif meta_channel and channel_id and meta_channel != channel_id:
                self.logger.warning("列表页 channelId 与配置不一致：%s", response.url)
        except Exception as exc:  # 单页失败不拖垮整站
            self._inc("list_parse_errors")
            self.logger.warning("列表页解析失败 %s：%r", response.url, exc)

    # ---------------------------------------------------------- JSON 分页接口
    def parse_api(self, response):
        try:
            payload = self._json_payload(response)
            page = int(response.meta.get("api_page", 1) or 1)
            if payload is None:
                retry = int(response.meta.get("api_retry", 0) or 0)
                if retry < 2:
                    yield self._api_request(
                        response.meta.get("channel_id", ""),
                        page,
                        response.meta.get("channel_label", ""),
                        response.meta.get("list_url", response.url),
                        retry=retry + 1,
                    )
                else:
                    self._inc("api_errors")
                    self.logger.warning("分页接口无有效 JSON：%s", response.url)
                return

            data = payload.get("data") or {}
            results = data.get("results") or []
            label = _clean(response.meta.get("channel_label"))
            for item in results:
                if not isinstance(item, dict):
                    continue
                title = _clean(item.get("title"))
                url = _clean(item.get("url"))
                date = _clean(item.get("publishedTimeStr"))
                if not title or not url:
                    continue
                request = self._detail_request(url, title, date, label)
                if request is not None:
                    yield request

            total = self._as_int(data.get("total"))
            rows = self._as_int(data.get("rows")) or self.page_size
            current = self._as_int(data.get("page")) or page
            total_pages = math.ceil(total / rows) if total and rows else current
            if not results and total:
                retry = int(response.meta.get("api_retry", 0) or 0)
                if retry < 2:
                    yield self._api_request(
                        response.meta.get("channel_id", ""),
                        page,
                        label,
                        response.meta.get("list_url", response.url),
                        retry=retry + 1,
                    )
                    return

            if current < total_pages:
                if current < self.max_pages_per_channel:
                    yield self._api_request(
                        response.meta.get("channel_id", ""),
                        current + 1,
                        label,
                        response.meta.get("list_url", response.url),
                    )
                else:
                    self._inc("pages_truncated")
                    self.logger.warning(
                        "栏目分页达到上限 %s 页，已截断：%s",
                        self.max_pages_per_channel,
                        response.meta.get("channel_id"),
                    )
        except Exception as exc:  # 分页接口解析失败不影响其它栏目
            self._inc("api_parse_errors")
            self.logger.warning("分页接口解析失败 %s：%r", response.url, exc)

    def _json_payload(self, response):
        # Scrapy 2.16 会把形如 {...} 的响应标记为 json selector，此时
        # response.xpath 会抛 ValueError；因此 JSON 文本先直接解析，HTML 再找 <pre>。
        text = response.text or ""
        stripped = text.strip()
        if stripped and not stripped.startswith("<"):
            payload = self._parse_json_text(stripped)
            if payload is not None:
                return payload
        try:
            pre_text = response.xpath("//pre//text()").getall()
        except (ValueError, AttributeError, TypeError):
            pre_text = []
        if pre_text:
            payload = self._parse_json_text("".join(pre_text))
            if payload is not None:
                return payload
        return None

    @staticmethod
    def _parse_json_text(text):
        text = str(text or "").strip()
        if not text:
            return None
        if not text.startswith("{"):
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                return None
            text = text[start : end + 1]
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    # --------------------------------------------------------------- 详情页
    def parse_detail(self, response):
        try:
            title = self._extract_title(response)
            content_node = self._content_node(response)
            if content_node is None:
                yield from self._retry_or_drop_detail(response, "no_content_node")
                return

            # response.xpath() 返回 Scrapy Selector；取底层 lxml 节点再深拷贝。
            node_root = getattr(content_node, "root", content_node)
            if node_root is None:
                node_root = content_node
            cleaned = self._strip_junk(deepcopy(node_root))
            content = _node_text(cleaned)
            if len(content) < 80:
                yield from self._retry_or_drop_detail(response, "short_content")
                return

            content_html = etree.tostring(cleaned, encoding="unicode", method="html")
            images = html_images(content_html, response.url)
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": html_to_markdown(content_html, response.url),
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_publish_time(response),
                "author": self._extract_author(response),
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
            self._inc("items")
        except Exception as exc:  # 单篇失败不影响后续
            self._inc("detail_parse_errors")
            self.logger.warning("详情页解析失败 %s：%r", response.url, exc)

    def _retry_or_drop_detail(self, response, reason):
        retry = int(response.meta.get("detail_retry", 0) or 0)
        challenge_like = (
            response.status in self.handle_httpstatus_list
            or len(response.text or "") < 2000
            or bool(response.xpath("//div[@id='content']"))
        )
        if retry < 1 and challenge_like:
            meta = dict(response.meta)
            meta["detail_retry"] = retry + 1
            yield scrapy.Request(
                response.url,
                callback=self.parse_detail,
                errback=self._detail_errback,
                meta=meta,
                dont_filter=True,
                priority=10,
            )
            return
        self._inc("dropped_" + reason)
        self.logger.info("详情页丢弃（%s）：%s", reason, response.url)

    def _extract_title(self, response):
        for xpath in (
            "//div[contains(@class,'Viewsl')]/h1//text()",
            "//div[contains(@class,'links_tit')]//text()",
            "//meta[@name='ArticleTitle']/@content",
            "//h1//text()",
        ):
            for value in response.xpath(xpath).getall():
                text = _clean(value)
                if text:
                    return text
        return _clean(response.meta.get("list_title"))

    def _content_node(self, response):
        for xpath in CONTENT_XPATHS:
            nodes = response.xpath(xpath)
            for node in nodes:
                if _node_text(node):
                    return node
        return None

    def _strip_junk(self, node):
        for tag in _JUNK_TAGS:
            etree.strip_elements(node, tag, with_tail=False)
        for token in _JUNK_CLASS_TOKENS:
            xpath = (
                f".//*[contains(concat(' ', normalize-space(@class), ' '), ' {token} ')"
                f" or contains(concat(' ', normalize-space(@id), ' '), ' {token} ')]"
            )
            for element in node.xpath(xpath):
                parent = element.getparent()
                if parent is not None:
                    parent.remove(element)
        return node

    def _extract_publish_time(self, response):
        candidates = []
        zze_text = _clean(" ".join(response.xpath("//div[contains(@class,'zze')]//text()").getall()))
        if zze_text:
            candidates.append(zze_text)
        candidates.extend(
            response.xpath(
                "//meta[@name='PubDate' or @name='pubdate' or @name='publishdate']/@content"
            ).getall()
        )
        candidates.extend(
            response.xpath(
                "//td[contains(text(),'生成日期') or contains(text(),'发布日期')]"
                "/following-sibling::td[1]//text()"
            ).getall()
        )
        candidates.extend(response.xpath("//time/@datetime | //time//text()").getall())
        candidates.append(response.meta.get("list_date") or "")
        date_only = ""
        for value in candidates:
            normalized = _normalize_date(value)
            if not normalized:
                continue
            if normalized.endswith("00:00:00"):
                if not date_only:
                    date_only = normalized
            else:
                return normalized
        return date_only

    def _extract_author(self, response):
        for xpath in ("//meta[@name='Author']/@content", "//meta[@name='author']/@content"):
            value = _clean(response.xpath(xpath).get())
            if value:
                return value
        zze_text = _clean(" ".join(response.xpath("//div[contains(@class,'zze')]//text()").getall()))
        match = re.search(r"(?:作者|撰稿)\s*[:：]\s*([^\s，,。;；]{1,40})", zze_text)
        if match:
            return _clean(match.group(1))
        # 该站只有“出处：处室”，没有作者字段，按契约输出空字符串。
        return ""

    # ----------------------------------------------------------------- 工具
    def _detail_request(self, href, title, date, label):
        # 列表页与 JSON 接口的 href 都是站点根路径（/gzw/...），统一用站点根拼接。
        url = self._normalize_url(urljoin(self.base_url, href))
        if not url or url in self._seen_articles:
            return None
        if not self._same_host(url) or not self._is_detail_url(url):
            self._inc("skipped_non_detail_url")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self._detail_errback,
            meta={
                "list_title": title,
                "list_date": date,
                "channel_label": label,
                "detail_retry": 0,
            },
            priority=10,
        )

    def _is_detail_url(self, url):
        path = urlparse(url).path
        if any(re.search(pattern, path) for pattern in self.exclude_url_patterns):
            return False
        return any(re.search(pattern, path) for pattern in self.detail_url_patterns)

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        for domain in self.allowed_domains:
            target = domain.lower().removeprefix("www.")
            if host == target or host.endswith("." + target):
                return True
        return False

    def _normalize_url(self, url):
        url = (url or "").strip()
        if not url:
            return ""
        url = urljoin(self.base_url, url)
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=False)
            if not key.lower().startswith(_TRACKING_PREFIXES)
            and key.lower() not in _TRACKING_PARAMS
        ]
        path = parsed.path or "/"
        if path != "/" and path.endswith("/") and not path.lower().endswith(".shtml"):
            path = path.rstrip("/")
        return urlunparse(
            (parsed.scheme.lower(), parsed.netloc.lower(), path, "", urlencode(query), "")
        )

    @staticmethod
    def _as_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _inc(self, key, value=1):
        with contextlib.suppress(Exception):  # stats 不可用时不影响抓取
            self.crawler.stats.inc_value(f"gzw_gansu/{key}", value)

    def _list_errback(self, failure):
        self._inc("list_request_errors")
        self.logger.warning("列表页请求失败：%s", failure.request.url)

    def _api_errback(self, failure):
        self._inc("api_request_errors")
        self.logger.warning("分页接口请求失败：%s", failure.request.url)

    def _detail_errback(self, failure):
        self._inc("detail_request_errors")
        self.logger.warning("详情页请求失败：%s", failure.request.url)
