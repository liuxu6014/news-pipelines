"""'cnipa.gov.cn'（国家知识产权局）独立 XPath 爬虫。

站点：'https://www.cnipa.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实页面结构（已用 run_state/probe/141_cnipa_gov_cn/ 下的快照验证）：

* 栏目页 ``/col/colNNN/index.html`` 的列表数据放在
  ``<script type="text/xml"><datastore><record><![CDATA[<li>...]]></record>`` 中，
  因此需要先取脚本文本，再用 ``Selector(text=..., type='xml')`` + XPath 解析 record。
* 分页走 ``/module/web/jpage/dataproxy.jsp``，真实参数为
  ``startrecord / endrecord / perpage / webid / path / columnid / unitid``；
  请求 ``startrecord=1&perpage=100`` 会返回 3 页（约 300 条）记录，
  下一次请求从 ``startrecord=301`` 继续，响应里的 ``<totalpage>`` 是总页数。
* 详情页 ``/art/YYYY/M/D/art_NNN_ID.html`` 正文容器是
  ``div.article-content.cont``，标题在 ``div.article h1``，
  发布时间在 ``div.article-info`` 的“发布时间：”行，同时有 ``meta[name=pubdate]``。
"""
import math
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from scrapy.selector import Selector

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_ARTICLE_RE = re.compile(r"/art/\d{4}/\d{1,2}/\d{1,2}/art_\d+_\d+\.html$", re.I)
_SECTION_RE = re.compile(r"/col/col\d+/index(?:_\d+)?\.html$", re.I)
_TRACKING_PARAMS = frozenset({"spss", "from", "ref", "share", "timestamp", "t"})
_AUTHOR_IN_TEXT_RE = re.compile(r"[（(]\s*(?:本报记者|记者)\s*[：:]?\s*([^）)]{2,40})[）)]")
_UI_IMAGE_RE = re.compile(r"/module/jslib/icons/", re.I)
_PARAM_RE = re.compile(r"var\s+param_\d+\s*=\s*\{(.*?)\}\s*;", re.S)
_PARAM_FIELD_RE = re.compile(r"([A-Za-z_]\w*)\s*:\s*(?:'([^']*)'|\"([^\"]*)\"|([^,}]+))")

# 站点真实选择器（2026-12 实测，快照见 run_state/probe/141_cnipa_gov_cn/）。
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'article')]//h1//text()",
    "//meta[@name='ArticleTitle']/@content",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'article-content')]",
    "//div[contains(@class,'article')]/div[contains(@class,'cont')]",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'article-info')]/span[contains(text(),'发布时间')]/text()",
    "//div[contains(@class,'article-info')]//*[contains(text(),'发布时间')]/text()",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@property='article:published_time']/@content",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//div[contains(@class,'article-info')]//*[contains(text(),'作者')]/text()",
    "//*[contains(@class,'author')]//text()",
)
_NOISE_XPATH = (
    ".//script | .//style | .//noscript | .//iframe | .//nav | .//aside | "
    ".//footer | .//header | .//form | "
    ".//*[contains(@class,'related') or contains(@class,'recommend') or "
    "contains(@class,'share') or contains(@class,'comment') or "
    "contains(@class,'sidebar') or contains(@class,'breadcrumb') or "
    "contains(@class,'ctrl')]"
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace("\u00a0", " ")).strip()


def _first_text(response, xpaths):
    for xpath in xpaths:
        text = _clean(" ".join(response.xpath(xpath).getall()))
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
    try:
        return datetime(
            year,
            month,
            day,
            int(match.group(4) or 0),
            int(match.group(5) or 0),
            int(match.group(6) or 0),
        ).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _canonical_url(url):
    """规范化本站 URL：统一 https/www、去 fragment、去跟踪参数、去重复斜杠。"""
    raw = _clean(url)
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if host == "cnipa.gov.cn":
        host = "www.cnipa.gov.cn"
    if host != "www.cnipa.gov.cn":
        return ""
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/":
        path = path.rstrip("/")
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
    ]
    return urlunparse(("https", host, path, "", urlencode(query), ""))


def _is_article_path(path):
    return bool(_ARTICLE_RE.search(path)) and not _BINARY_EXT.search(path)


def _clean_author(value):
    text = _clean(value)
    return re.sub(r"^(?:作者|撰文|文|记者|本报记者)\s*[：:]\s*", "", text)


_SYNCED_SECTION_URLS = [
    'https://www.cnipa.gov.cn/col/col3692/index.html',
    'http://www.cnipa.gov.cn/col/col52/index.html',
    'http://www.cnipa.gov.cn/col/col53/index.html',
    'http://www.cnipa.gov.cn/col/col55/index.html',
    'http://www.cnipa.gov.cn/col/col62/index.html',
    'http://www.cnipa.gov.cn/col/col74/index.html',
    'http://www.cnipa.gov.cn/col/col75/index.html',
    'http://www.cnipa.gov.cn/col/col66/index.html',
    'http://www.cnipa.gov.cn/col/col164/index.html',
    'http://www.cnipa.gov.cn/col/col2632/index.html',
    'https://www.cnipa.gov.cn/col/col2419/index.html',
    'http://www.cnipa.gov.cn/col/col1388/index.html',
    'http://www.cnipa.gov.cn/col/col32/index.html',
    'https://www.cnipa.gov.cn/col/col2430/index.html',
    'https://www.cnipa.gov.cn/col/col46/index.html',
    'https://www.cnipa.gov.cn/col/col45/index.html',
    'https://www.cnipa.gov.cn/',
    'https://www.cnipa.gov.cn/col/col98/index.html',
    'https://www.cnipa.gov.cn/col/col99/index.html',
    'https://www.cnipa.gov.cn/col/col95/index.html',
    'https://www.cnipa.gov.cn/col/col96/index.html',
    'https://www.cnipa.gov.cn/col/col3323/index.html',
    'https://www.cnipa.gov.cn/col/col104/index.html',
    'https://www.cnipa.gov.cn/col/col106/index.html',
    'https://www.cnipa.gov.cn/col/col2741/index.html',
    'https://www.cnipa.gov.cn/col/col1408/index.html',
    'https://www.cnipa.gov.cn/col/col2633/index.html',
    'https://www.cnipa.gov.cn/col/col1412/index.html',
    'https://www.cnipa.gov.cn/col/col1413/index.html',
    'https://www.cnipa.gov.cn/col/col1414/index.html',
    'https://www.cnipa.gov.cn/col/col1415/index.html',
]

class XPathCnipaGovCnSpider(scrapy.Spider):
    name = "141_cnipa_gov_cn"
    site_id = "cnipa.gov.cn"
    site_name = "国家知识产权局"
    site_type = "ip"
    language = "zh-CN"
    source_title = "国家知识产权局"
    source_name = "国家知识产权局"
    source_category = "知识产权与对外交流"
    source_site = "https://www.cnipa.gov.cn/"
    allowed_domains = ["www.cnipa.gov.cn"]
    entry_url = "https://www.cnipa.gov.cn/"

    # 来自站点地图 /col/col3302/index.html 与首页导航的真实栏目：
    # 新闻（局要闻/新闻发布/地方动态/媒体视点/图文直播/时政要闻）、
    # 政策公告（公告公报/工作通知/政策解读/政策图解/法律法规/发展规划/
    # 集成电路公告/地理标志和官方标志公告）、数据统计、互动回应。
    # 时政要闻 col52 的条目全部指向 www.gov.cn，按 allowed_domains 不跨站抓取。
    section_urls = [
        "https://www.cnipa.gov.cn/col/col53/index.html",    # 局要闻
        "https://www.cnipa.gov.cn/col/col55/index.html",    # 媒体视点
        "https://www.cnipa.gov.cn/col/col57/index.html",    # 地方动态
        "https://www.cnipa.gov.cn/col/col2486/index.html",  # 新闻发布
        "https://www.cnipa.gov.cn/col/col2061/index.html",  # 图文直播
        "https://www.cnipa.gov.cn/col/col52/index.html",    # 时政要闻（镜像 gov.cn）
        "https://www.cnipa.gov.cn/col/col74/index.html",    # 公告公报
        "https://www.cnipa.gov.cn/col/col75/index.html",    # 工作通知
        "https://www.cnipa.gov.cn/col/col66/index.html",    # 政策解读
        "https://www.cnipa.gov.cn/col/col67/index.html",    # 政策图解
        "https://www.cnipa.gov.cn/col/col97/index.html",    # 法律法规
        "https://www.cnipa.gov.cn/col/col65/index.html",    # 发展规划
        "https://www.cnipa.gov.cn/col/col164/index.html",   # 集成电路公告
        "https://www.cnipa.gov.cn/col/col2089/index.html",  # 地理标志和官方标志公告
        "https://www.cnipa.gov.cn/col/col89/index.html",    # 专利执法统计
        "https://www.cnipa.gov.cn/col/col90/index.html",    # 世界五大知识产权局年度统计报告
        "https://www.cnipa.gov.cn/col/col88/index.html",    # 统计分析成果
        "https://www.cnipa.gov.cn/col/col78/index.html",    # 意见征求
        "https://www.cnipa.gov.cn/col/col707/index.html",   # 热点回应
    ]
    start_urls = section_urls
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["www.cnipa.gov.cn", "cnipa.gov.cn"],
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

    # 每个栏目的分页安全上限（按 dataproxy 组计，每组约 300 条），超出会统计截断。
    max_pages_per_section = 200
    min_content_chars = 80
    dataproxy_per_page = 100

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        for url in self.start_urls:
            canonical = _canonical_url(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                canonical,
                callback=self.parse_section,
                meta={"section": "", "page": 0},
                dont_filter=True,
            )

    def parse_section(self, response):
        try:
            if response.status != 200:
                self._inc("list_http_errors")
                self.logger.warning("list HTTP %s: %s", response.status, response.url)
                return
            content_type = response.headers.get("Content-Type", b"").decode("latin-1").lower()
            if "html" not in content_type and "xml" not in content_type:
                self._inc("list_non_html")
                self.logger.warning("list non-html (%s): %s", content_type, response.url)
                return

            section = _first_text(response, ("//meta[@name='ColumnName']/@content",))
            found = 0
            for href, title in self._iter_list_items(response):
                request = self._article_request(href, title, section, response.url)
                if request is not None:
                    found += 1
                    yield request
            if found:
                self._inc("list_items", found)

            param = self._extract_dataproxy_param(response)
            if param:
                request = self._dataproxy_request(response.url, param, section, 0)
                if request is not None:
                    yield request
            else:
                self._inc("list_without_dataproxy")
                for href in self._next_page_links(response):
                    request = self._section_request(href, response.url, section)
                    if request is not None:
                        yield request
        except Exception:
            self._inc("list_parse_errors")
            self.logger.exception("failed to parse section: %s", response.url)

    def parse_dataproxy(self, response):
        try:
            if response.status != 200:
                self._inc("dataproxy_http_errors")
                self.logger.warning("dataproxy HTTP %s: %s", response.status, response.url)
                return

            meta = response.meta
            section = meta.get("section", "")
            param = meta.get("param") or {}
            base_url = meta.get("base_url") or self.entry_url
            group_index = int(meta.get("group_index", 0))

            for href, title in self._iter_records(response):
                request = self._article_request(href, title, section, base_url)
                if request is not None:
                    yield request

            total_page = self._int_xpath(response, "//totalpage/text()")
            if not total_page:
                total_record = self._int_xpath(response, "//totalrecord/text()")
                per_page = int(param.get("per_page") or 15)
                total_page = math.ceil(total_record / per_page) if total_record and per_page else 0
            group_size = int(param.get("group_size") or 3)
            total_groups = math.ceil(total_page / group_size) if total_page and group_size else 0

            next_group = group_index + 1
            if total_groups and next_group < total_groups:
                if next_group < self.max_pages_per_section:
                    request = self._dataproxy_request(base_url, param, section, next_group)
                    if request is not None:
                        yield request
                else:
                    self._inc("dataproxy_pages_truncated")
                    self.logger.warning(
                        "pagination truncated at group %s/%s: %s",
                        next_group,
                        total_groups,
                        base_url,
                    )
        except Exception:
            self._inc("dataproxy_parse_errors")
            self.logger.exception("failed to parse dataproxy: %s", response.url)

    def parse_detail(self, response):
        try:
            if response.status != 200:
                self._inc("detail_http_errors")
                self.logger.warning("detail HTTP %s: %s", response.status, response.url)
                return
            content_type = response.headers.get("Content-Type", b"").decode("latin-1").lower()
            if "html" not in content_type:
                self._inc("detail_non_html")
                self.logger.warning("detail non-html (%s): %s", content_type, response.url)
                return

            title = self._extract_title(response)
            if not title:
                self._inc("detail_title_missing")
                self.logger.warning("detail title missing: %s", response.url)
                return

            content, content_html = self._extract_content(response)
            if len(content) < self.min_content_chars:
                self._inc("dropped_short_content")
                self.logger.warning("content too short (%s chars): %s", len(content), response.url)
                return

            images = [
                image
                for image in html_images(content_html, response.url)
                if not _UI_IMAGE_RE.search(image)
            ]
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": html_to_markdown(content_html, response.url),
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": self._extract_date(response),
                "author": self._extract_author(response, content),
                "source": self._extract_source(response),
                "source_site": self.source_site,
                "source_category": self._extract_category(response),
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception:
            self._inc("detail_parse_errors")
            self.logger.exception("failed to parse detail: %s", response.url)

    def _article_request(self, href, title, section, base_url):
        url = _canonical_url(urljoin(base_url or self.entry_url, href))
        if not url:
            # 时政要闻 col52 的条目指向 www.gov.cn，按 allowed_domains 不跨站抓取。
            self._inc("external_links_skipped")
            return None
        if not _is_article_path(urlparse(url).path):
            return None
        if url in self._seen_articles:
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            meta={"list_title": title, "section": section},
            dont_filter=True,
        )

    def _section_request(self, href, base_url, section):
        url = _canonical_url(urljoin(base_url, href))
        if not url or url in self._seen_sections:
            return None
        if not _SECTION_RE.search(urlparse(url).path):
            return None
        self._seen_sections.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_section,
            meta={"section": section},
            dont_filter=True,
        )

    def _iter_list_items(self, response):
        seen = set()
        for href, title in self._iter_records(response):
            key = (href, title)
            if key not in seen:
                seen.add(key)
                yield href, title
        # 不同模板的栏目可能把列表直接渲染在 div.list-content 中。
        for item in response.xpath("//div[contains(@class,'list-content')]//li[.//a[@href]]"):
            href = _clean(item.xpath(".//a/@href").get())
            title = _clean(" ".join(item.xpath(".//a//text()").getall()))
            key = (href, title)
            if href and title and key not in seen:
                seen.add(key)
                yield href, title

    def _iter_records(self, response):
        records = response.xpath("//record")
        if records:
            for record in records:
                yield from self._record_items(record)
            return
        for raw in response.xpath("//script[@type='text/xml']/text()").getall():
            if not raw.strip():
                continue
            try:
                selector = Selector(text=raw.strip(), type="xml")
            except Exception:
                self.logger.warning("invalid datastore XML: %s", response.url)
                continue
            for record in selector.xpath("//record"):
                yield from self._record_items(record)

    def _record_items(self, record):
        # dataproxy 响应是 HTML 解析的：CDATA 里的 <li>/<a> 会被还原成子节点，
        # 此时 ``.//text()`` 只剩纯文本不再含标签，必须直接取子锚点。
        anchors = record.xpath(".//a[@href]")
        if anchors:
            for anchor in anchors:
                href = _clean(anchor.xpath("./@href").get())
                title = _clean(" ".join(anchor.xpath(".//text()").getall()))
                if href and title:
                    yield href, title
            return
        # 栏目页把 record 放在 <script type="text/xml"> 文本里，需再按文本解析。
        inner = "".join(record.xpath(".//text()").getall()).strip()
        if "<" not in inner:
            return
        try:
            items = Selector(text=inner, type="html").xpath("//li[1]")
        except Exception:
            return
        for item in items:
            href = _clean(item.xpath(".//a/@href").get())
            title = _clean(" ".join(item.xpath(".//a//text()").getall()))
            if href and title:
                yield href, title

    def _extract_dataproxy_param(self, response):
        for script in response.xpath("//script[contains(text(),'var param_')]/text()").getall():
            match = _PARAM_RE.search(script)
            if not match:
                continue
            param = {}
            for field in _PARAM_FIELD_RE.finditer(match.group(1)):
                value = field.group(2) if field.group(2) is not None else field.group(3)
                if value is None:
                    value = field.group(4)
                param[field.group(1)] = _clean(value)
            if not param.get("columnid") or not param.get("unitid"):
                continue
            param["total_record"] = self._int_js(script, "totalRecord")
            param["per_page"] = self._int_js(script, "perPage", default=15)
            param["group_size"] = self._int_js(script, "groupSize", default=3)
            return param
        return None

    def _dataproxy_request(self, base_url, param, section, group_index):
        per_page = self.dataproxy_per_page
        group_size = int(param.get("group_size") or 3)
        start = group_index * per_page * group_size + 1
        end = start + per_page * group_size - 1
        query = {
            "startrecord": start,
            "endrecord": end,
            "perpage": per_page,
            "webid": param.get("webid") or "1",
            "path": param.get("path") or self.entry_url,
            "columnid": param.get("columnid") or "",
            "unitid": param.get("unitid") or "",
            "webname": param.get("webname") or self.site_name,
            "permissiontype": param.get("permissiontype") or "0",
        }
        url = urljoin(base_url, "/module/web/jpage/dataproxy.jsp") + "?" + urlencode(query)
        if url in self._seen_lists:
            return None
        self._seen_lists.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_dataproxy,
            meta={
                "section": section,
                "param": param,
                "base_url": base_url,
                "group_index": group_index,
            },
            dont_filter=True,
        )

    def _next_page_links(self, response):
        yield from response.xpath(
            "//div[contains(@class,'pagination') or contains(@class,'pager')]//a/@href"
            " | //a[contains(text(),'下一页')]/@href"
        ).getall()

    def _extract_title(self, response):
        title = _first_text(response, DETAIL_TITLE_XPATH)
        return title or _clean(response.meta.get("list_title"))

    def _extract_content(self, response):
        best_text = ""
        best_html = ""
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            node = nodes[0]
            self._strip_noise(node)
            candidate_html = node.get() or ""
            candidate_text = html_plain_text(candidate_html)
            if len(candidate_text) > len(best_text):
                best_text, best_html = candidate_text, candidate_html
            if len(candidate_text) >= self.min_content_chars:
                return candidate_text, candidate_html
        return best_text, best_html

    def _strip_noise(self, node):
        for bad in node.xpath(_NOISE_XPATH):
            root = getattr(bad, "root", None)
            if root is None:
                continue
            parent = root.getparent()
            if parent is not None:
                parent.remove(root)

    def _extract_date(self, response):
        first = ""
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if not normalized:
                    continue
                if not first:
                    first = normalized
                # 站点正文行只给日期，meta[name=pubdate] 带时分秒时优先补全。
                if normalized[11:19] != "00:00:00":
                    return normalized
        if first:
            return first
        match = re.search(r"/art/(\d{4})/(\d{1,2})/(\d{1,2})/", urlparse(response.url).path)
        if match:
            return _normalize_date(f"{match.group(1)}-{match.group(2)}-{match.group(3)}")
        return ""

    def _extract_author(self, response, content):
        for xpath in DETAIL_AUTHOR_XPATH:
            for value in response.xpath(xpath).getall():
                author = _clean_author(value)
                if author:
                    return author
        match = _AUTHOR_IN_TEXT_RE.search(content)
        if match:
            author = _clean(match.group(1))
            if 0 < len(author) <= 60:
                return author
        return ""

    def _extract_source(self, response):
        source = _first_text(
            response,
            (
                "//div[contains(@class,'article-info')]//span[contains(@class,'source01')]//text()",
                "//meta[@name='contentSource']/@content",
            ),
        )
        return source or self.source_name

    def _extract_category(self, response):
        return _first_text(response, ("//meta[@name='ColumnName']/@content",)) or self.source_category

    def _inc(self, key, count=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(f"cnipa/{key}", count=count)

    @staticmethod
    def _int_xpath(response, xpath):
        try:
            return int(_clean(response.xpath(xpath).get()))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _int_js(script, name, default=0):
        match = re.search(rf"{name}\s*:\s*(\d+)", script)
        return int(match.group(1)) if match else default
