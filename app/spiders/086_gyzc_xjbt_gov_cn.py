"""'新疆生产建设兵团国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'http://gyzc.xjbt.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测，见 run_state/probe/086_gyzc_xjbt_gov_cn/）：

* 栏目页均为静态目录页，例如 ``/xxgk/gzdt/``、``/xxgk/tzgg/``、``/zxgz/``。
* 列表项为 ``div.list > div.article``：标题/链接在
  ``div.name > a``，日期在同级 ``div.time``，每页 15 条。
* 分页由页面内联脚本 ``_getPageIndexURL`` 生成，实测第 2 页起走
  ``/zcms/ui/catalog/<catalogId>/pc/index_<N>.shtml``（``index_N.shtml``
  相对路径在本站不可用）；总页数取 ``span.pageCount > a`` 的 ``goto_page(N)``。
  已实测 ``/zcms/ui/catalog/17195/pc/index_11.shtml`` 返回同一列表结构。
* 详情 URL 形态：``/c/<YYYY-MM-DD>/<digits>.shtml``。
* 详情页正文容器为 ``div#detail-con > div.content``；标题为
  ``div.detail-tit > h2``；作者为 ``div.author``（形如“作者：企干处”）；
  发布时间取 ``meta[name=PubDate]``（形如 ``2026-11-02/13∶11``，分隔符为全角
  ``∶``）；来源取 ``div.title_info`` 中的“信息来源”。
"""

import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_TAG_RE = re.compile(r"<[^>]+>")
# 正文容器里留有注释掉的分享/推荐块（<!-- ... -->）；lxml 的 itertext 不取注释，
# 但 html_to_markdown 会把注释节点的文本当正文，先整段剔除。
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_TWO_DIGIT_DATE_RE = re.compile(r"(\d{2})年(\d{1,2})月(\d{1,2})日?(?:\s*(\d{1,2}):(\d{2}))?")
# 详情页实测形态：/c/2026-11-02/8512360.shtml
_ARTICLE_PATH_RE = re.compile(r"^/c/\d{4}-\d{2}-\d{2}/\d+\.s?html?$", re.I)
# 分页模板：/zcms/ui/catalog/17195/pc/index_{PageIndex}.shtml
_CATALOG_RE = re.compile(r"/zcms/ui/catalog/(\d+)/pc/index_")
# 首页可发现的信息公开子栏目：/xxgk/gzdt/ 等（/xxgk/zzjg/ 机构、领导页不算栏目）
_SECTION_PATH_RE = re.compile(r"^/xxgk/(?!zzjg/)[a-z0-9_]+/$", re.I)
_TOP_SECTION_PATH_RE = re.compile(r"^/(?:zxgz|szyw)/$", re.I)
_AUTHOR_PREFIX_RE = re.compile(r"^\s*(?:作\s*者|信息来源|来源)\s*[:：]\s*")
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "scm", "spss", "from", "source", "share_token", "gclid", "fbclid",
}

# ---- 列表选择器（实测结构：div.list > div.article > div.name/div.time）----
LIST_ITEM_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' list ')]"
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' article ')]"
)
LIST_ITEM_FALLBACK_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' article ')]"
)

# ---- 详情选择器（实测结构）----
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'detail-tit')]//h2//text()",
    "//div[contains(@class,'detail-tit')]//h1//text()",
    "//meta[@name='ArticleTitle']/@content",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='detail-con']"
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' content ')]",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' content ')]",
    "//div[contains(@class,'TRS_Editor')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//div[contains(@class,'title_info')]//span[contains(.,'发布时间')]/text()",
)
# 站点作者在 div.author（形如“作者：企干处”）。信息来源/ContentSource 是来源而非
# 作者，缺失时宁可为空也不能拿来冒充 author。
DETAIL_AUTHOR_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' author ')]//text()",
)
DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//time/@datetime",
    "//time//text()",
)

# 正文容器内需剔除的侧栏/分享/推荐/评论/打印等节点。
NOISE_XPATH = (
    ".//script|.//style|.//noscript|.//nav|.//aside|.//footer|.//form"
    "|.//*[contains(@class,'share') or contains(@class,'related')"
    " or contains(@class,'relateNews') or contains(@class,'recommend')"
    " or contains(@class,'comment') or contains(@class,'qrcode')"
    " or contains(@id,'qrcode') or contains(@class,'print')"
    " or contains(@class,'bdshare')]"
)


def _clean(value):
    return _SPACE_RE.sub(
        " ", str(value or "").replace(" ", " ").replace("　", " ")
    ).strip()


def _strip_tags(value):
    return _clean(_TAG_RE.sub("", str(value or "")))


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


def _first_joined_text(response, xpaths):
    for xpath in xpaths:
        values = response.xpath(xpath).getall()
        text = _clean(" ".join(values))
        if text:
            return text
    return ""


def _normalize_date(value):
    # 本站时分分隔符为全角“∶”（U+2236），日期与时间之间可能是“/”。
    text = _clean(value).replace("∶", ":").replace("：", ":")
    text = re.sub(
        r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})[/\s]+(\d{1,2}):(\d{2})",
        r"\1 \2:\3",
        text,
    )
    if not text:
        return ""
    match = _DATE_RE.search(text)
    if not match:
        short = _TWO_DIGIT_DATE_RE.search(text)
        if short:
            year = 2000 + int(short.group(1))
            month, day = int(short.group(2)), int(short.group(3))
            hour = int(short.group(4) or 0)
            minute = int(short.group(5) or 0)
            try:
                return datetime(year, month, day, hour, minute, 0).strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                return ""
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


def _clean_author(value):
    text = _AUTHOR_PREFIX_RE.sub("", _clean(value))
    if text in ("作者", "作者:", "作者：", "信息来源", "信息来源:", "信息来源："):
        return ""
    return text


def _canonicalize(url):
    """去 fragment、跟踪参数与末尾斜杠，降低重复入队。"""
    url = str(url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS and not key.lower().startswith("utm_")
    ]
    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            "",
            urlencode(query, doseq=True),
            "",
        )
    )


_SYNCED_SECTION_URLS = [
    'http://gyzc.xjbt.gov.cn/template/javascript',
    'http://gyzc.xjbt.gov.cn/xxgk/jgqy/',
    'http://gyzc.xjbt.gov.cn/xxgk/zcjd/',
    'http://gyzc.xjbt.gov.cn/xxgk/tjxx/',
    'http://gyzc.xjbt.gov.cn/xxgk/rsxx/',
    'http://gyzc.xjbt.gov.cn/xxgk/xxgk_zdgk/',
    'http://gyzc.xjbt.gov.cn/xxgk/gzdt/ywgz/',
    'http://gyzc.xjbt.gov.cn/xxgk/zzjg/ldfg/',
    'http://gyzc.xjbt.gov.cn/template/javascript;;',
]

class XPathGyzcXjbtGovCnSpider(scrapy.Spider):
    name = '086_gyzc_xjbt_gov_cn'
    site_id = 'gyzc.xjbt.gov.cn'
    site_name = '新疆生产建设兵团国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '新疆生产建设兵团国有资产监督管理委员会'
    source_name = '新疆生产建设兵团国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'http://gyzc.xjbt.gov.cn/'
    allowed_domains = ['gyzc.xjbt.gov.cn']
    entry_url = 'http://gyzc.xjbt.gov.cn/'
    # 实测真实栏目（导航/办事服务/专题广告/机构介绍/领导分工不计入）。
    section_urls = [
        'http://gyzc.xjbt.gov.cn/xxgk/',          # 信息公开（全量公开条目）
        'http://gyzc.xjbt.gov.cn/xxgk/gzdt/',     # 工作动态
        'http://gyzc.xjbt.gov.cn/xxgk/qydt/',     # 企业动态
        'http://gyzc.xjbt.gov.cn/xxgk/tzgg/',     # 通知公告
        'http://gyzc.xjbt.gov.cn/xxgk/zcfg/',     # 政策法规
        'http://gyzc.xjbt.gov.cn/xxgk/ghjh/',     # 规划计划
        'http://gyzc.xjbt.gov.cn/xxgk/xxgkgz/',   # 信息公开工作
        'http://gyzc.xjbt.gov.cn/zxgz/',          # 特色工作
        'http://gyzc.xjbt.gov.cn/szyw/',          # 时政要闻
        'http://gyzc.xjbt.gov.cn/hdjl/myzj/',     # 民意征集
    ]
    start_urls = [entry_url, *section_urls]
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['gyzc.xjbt.gov.cn'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        "RETRY_HTTP_CODES": [403, 412, 429, 500, 502, 503, 504],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每栏目分页安全上限（含第一页）；超出部分记录并在日志中告警。
    max_pages_per_section = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._truncated_pages = {}
        self._stats = {
            "list_errors": 0,
            "detail_errors": 0,
            "too_short": 0,
            "non_html": 0,
            "duplicates": 0,
        }

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            canonical = _canonicalize(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section": canonical, "is_first_page": True},
            )

    def parse_list(self, response):
        section = response.meta.get("section") or _canonicalize(response.url)
        try:
            for href, title, list_date in self._iter_list_items(response):
                absolute = urljoin(response.url, href)
                if not self._is_article(absolute):
                    continue
                canonical = _canonicalize(absolute)
                if not canonical:
                    continue
                if canonical in self._seen_articles:
                    self._stats["duplicates"] += 1
                    continue
                self._seen_articles.add(canonical)
                yield scrapy.Request(
                    absolute,
                    callback=self.parse_detail,
                    errback=self.on_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section": section,
                    },
                )
        except Exception as exc:  # 单页失败不影响后续栏目
            self._stats["list_errors"] += 1
            self.logger.exception("parse_list failed url=%s error=%s", response.url, exc)

        if not response.meta.get("is_first_page"):
            return
        try:
            yield from self._iter_pagination(response, section)
        except Exception as exc:
            self._stats["list_errors"] += 1
            self.logger.exception("pagination failed url=%s error=%s", response.url, exc)
        try:
            yield from self._iter_sections(response)
        except Exception as exc:
            self._stats["list_errors"] += 1
            self.logger.exception("section discovery failed url=%s error=%s", response.url, exc)

    def _iter_list_items(self, response):
        """列表项：div.article > div.name > a + div.time。"""
        seen = set()
        for xpath in (LIST_ITEM_XPATH, LIST_ITEM_FALLBACK_XPATH):
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            for node in nodes:
                anchors = node.xpath(".//div[contains(@class,'name')]//a[@href]")
                if not anchors:
                    continue
                anchor = anchors[0]
                href = (anchor.xpath("@href").get() or "").strip()
                title = _clean(anchor.xpath("string(.)").get() or "")
                if not title:
                    title = _node_text(anchor)
                date_text = _clean(" ".join(node.xpath(".//div[contains(@class,'time')]//text()").getall()))
                if not href or not title or (href, title) in seen:
                    continue
                seen.add((href, title))
                yield href, title, date_text
            return

    def _total_pages(self, response):
        try:
            values = response.xpath(
                "//span[contains(@class,'pageCount')]//a/text()"
            ).getall()
        except Exception:
            values = []
        numbers = []
        for value in values:
            value = _clean(value)
            if value.isdigit():
                numbers.append(int(value))
        if numbers:
            return max(numbers)
        try:
            hrefs = response.xpath("//a[contains(@href,'goto_page(')]/@href").getall()
        except Exception:
            hrefs = []
        for href in hrefs:
            match = re.search(r"goto_page\((\d+)\)", href or "")
            if match:
                numbers.append(int(match.group(1)))
        return max(numbers) if numbers else 0

    def _iter_pagination(self, response, section):
        """显式实现分页：/zcms/ui/catalog/<id>/pc/index_<N>.shtml。"""
        try:
            text = response.text or ""
        except Exception:
            text = ""
        catalog_match = _CATALOG_RE.search(text)
        catalog_id = catalog_match.group(1) if catalog_match else ""
        total_pages = self._total_pages(response)
        if total_pages > 1:
            last_page = min(total_pages, self.max_pages_per_section)
            if total_pages > last_page:
                self._truncated_pages[section] = total_pages - last_page
                self.logger.warning(
                    "pagination truncated section=%s total=%d kept=%d",
                    section,
                    total_pages,
                    last_page,
                )
            for page_no in range(2, last_page + 1):
                if catalog_id:
                    url = urljoin(
                        response.url,
                        f"/zcms/ui/catalog/{catalog_id}/pc/index_{page_no}.shtml",
                    )
                else:
                    url = urljoin(response.url, f"index_{page_no}.shtml")
                canonical = _canonicalize(url)
                if not canonical or canonical in self._seen_sections:
                    continue
                self._seen_sections.add(canonical)
                yield scrapy.Request(
                    url,
                    callback=self.parse_list,
                    errback=self.on_error,
                    meta={"section": section, "is_first_page": False},
                )

        # 兜底：页面若直接给出可用的“下一页”链接也跟随（忽略 javascript:）。
        for href in response.xpath(
            "//a[contains(normalize-space(.),'下一页')]/@href"
        ).getall():
            href = _clean(href)
            if not href or href.lower().startswith("javascript"):
                continue
            url = urljoin(response.url, href)
            canonical = _canonicalize(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section": section, "is_first_page": False},
            )

    def _iter_sections(self, response):
        """仅从首页发现 /xxgk/<栏目>/ 与 /zxgz/、/szyw/，机构与领导页被排除。"""
        path = urlparse(response.url).path or "/"
        if path not in ("/", "/index.shtml", "/index.html"):
            return
        for href in response.xpath("//a[@href]/@href").getall():
            href = _clean(href)
            if not href:
                continue
            absolute = urljoin(response.url, href)
            parsed = urlparse(absolute)
            if not self._same_host(absolute):
                continue
            if not (
                _SECTION_PATH_RE.match(parsed.path or "")
                or _TOP_SECTION_PATH_RE.match(parsed.path or "")
            ):
                continue
            canonical = _canonicalize(absolute)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                absolute,
                callback=self.parse_list,
                errback=self.on_error,
                meta={"section": canonical, "is_first_page": True},
            )

    def parse_detail(self, response):
        try:
            if not isinstance(response, scrapy.http.TextResponse):
                self._stats["non_html"] += 1
                self.logger.warning("skip non-text response url=%s", response.url)
                return
            title = _first_joined_text(response, DETAIL_TITLE_XPATH) or _strip_tags(
                response.meta.get("list_title")
            )
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._stats["too_short"] += 1
                self.logger.warning("no content node url=%s", response.url)
                return
            self._strip_noise(content_node)
            content_html = _COMMENT_RE.sub("", content_node.get() or "")
            content = html_plain_text(content_html)
            if not content or len(content) < self.min_content_length:
                self._stats["too_short"] += 1
                self.logger.warning(
                    "content too short (%d) url=%s", len(content or ""), response.url
                )
                return
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = (
                self._extract_date(response)
                or _normalize_date(response.meta.get("list_date"))
            )
            author = self._extract_author(response)
            domain = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
            yield {
                "title": _clean(title)[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": domain,
            }
        except Exception as exc:  # 单篇失败不影响后续
            self._stats["detail_errors"] += 1
            self.logger.exception("parse_detail failed url=%s error=%s", response.url, exc)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“最长文本节点”比较。"""
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if not nodes:
                continue
            candidate = nodes[0]
            if _node_text(candidate):
                return candidate
        return None

    def _strip_noise(self, node):
        try:
            noise = node.xpath(NOISE_XPATH)
        except Exception:
            return
        for item in noise:
            try:
                item.root.drop_tree()
            except Exception:
                continue

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH + DEFAULT_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        try:
            text = response.text or ""
        except Exception:
            return ""
        for match in re.finditer(
            r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            text[:30000],
        ):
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
        for xpath in DETAIL_AUTHOR_XPATH:
            text = _clean_author(" ".join(response.xpath(xpath).getall()))
            if text:
                return text
        return ""

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain.lower() or host.endswith("." + domain.lower())
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        parsed = urlparse(url)
        path = parsed.path or ""
        if _BINARY_EXT.search(path):
            return False
        if not _ARTICLE_PATH_RE.match(path):
            return False
        return self._same_host(url)

    def on_error(self, failure):
        self._stats["detail_errors"] += 1
        request = failure.request
        self.logger.error("request failed url=%s error=%s", request.url, failure.value)

    def closed(self, reason):
        self.logger.info(
            "086_gyzc_xjbt_gov_cn closed reason=%s stats=%s truncated_pages=%s",
            reason,
            self._stats,
            self._truncated_pages,
        )
