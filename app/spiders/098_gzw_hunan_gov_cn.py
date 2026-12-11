"""'湖南省国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'https://gzw.hunan.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实结构（2026-12 实测，见 run_state/probe/098_gzw_hunan_gov_cn/）：

* 站点只有 https 可访问（http:80 连接超时），入口统一使用 https。
* 栏目页有两类列表模板：
  - ``div.list-right ul.r-list-a > li``：标题在 ``a/@title``，日期在 ``span``。
    适用于 头条 / 时政要闻 / 国资要闻 / 市州县区国资 / 国资国企动态 / 党的建设。
  - ``table.table > tbody > tr``：标题在 ``td`` 内 ``a/@title``，日期在最后一个 ``td``。
    适用于 图片新闻 / 通知公告 / 政策法规 / 人事信息 / 财政信息 / 国资简报 /
    国有企业财务信息。
* ``头条`` / ``时政要闻`` 列表项多为 ``www.hunan.gov.cn`` 省门户镜像稿；
  ``allowed_domains`` 只含 ``gzw.hunan.gov.cn``，外站链接按设计跳过（本脚本不替
  省门户站产出条目），栏目本身保留以兼容站方后续发布的本站稿件。
* 分页由页面内联脚本 ``createPageHTML('paging',总页数,当前页,'index','html',总条数)``
  生成，第 1 页为 ``index.html``，第 N 页为 ``index_N.html``（已实测 index_2）。
  本脚本解析该脚本参数，显式请求 index_2..index_N，不依赖浏览器执行 JS。
* 详情页有两类正文模板：
  - 新闻/公告模板：标题 ``div.show-zt h3``，时间 ``div.show-zt-a span`` 内的
    “时间：2026年12月10日 17:48”，正文 ``div#j-show-body.show-zt-show``；
  - 政策法规模板：标题 ``div.information-zt-title h3``，日期在
    ``div.information-zt-list li`` 的“发文日期：”，正文 ``div.information-zt-show``。
  两类页面均带 ``meta[name=ArticleTitle]`` / ``meta[name=PubDate]`` 兜底。
* 站点没有作者节点（``meta[name=ContentSource]`` 为空），author 输出空字符串。
* 文章 URL 形态：``/t20261210_34123481.html``（也含十六进制 id），据此识别详情页，
  不再用“含年份即文章”的宽泛规则。
"""

import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_TAG_RE = re.compile(r"<[^>]+>")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# 详情页 URL 形态：/gzw/gzjg/gzyw/202612/t20261210_34123481.html
_ARTICLE_PATH_RE = re.compile(r"/t\d{8}_[0-9a-z]+\.html$", re.I)
# 分页脚本：createPageHTML('paging',25, 1,'index','html',500)
_PAGE_JS_RE = re.compile(
    r"createPageHTML\(\s*'[^']*'\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*'([^']+)'\s*,\s*'([^']+)'"
)
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "scm", "spss", "from", "source", "share_token", "gclid", "fbclid",
}

# ---- 列表选择器（两类实测模板）----
LIST_R_LIST_ITEM_XPATH = (
    "//div[contains(@class,'list-right')]"
    "//ul[contains(concat(' ', normalize-space(@class), ' '), ' r-list-a ')]/li"
)
LIST_TABLE_ROW_XPATH = (
    "//table[contains(concat(' ', normalize-space(@class), ' '), ' table ')]//tbody/tr"
)

# ---- 详情选择器（实测结构）----
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'show-zt')]//h3//text()",
    "//div[contains(@class,'information-zt-title')]//h3//text()",
    "//meta[@name='ArticleTitle']/@content",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'show-zt-show')]",
    "//div[contains(@class,'information-zt-show')]",
)
DETAIL_DATE_XPATH = (
    "//div[contains(@class,'show-zt-a')]//span[contains(text(),'时间')]//text()",
    "//div[contains(@class,'information-zt-list')]//li[contains(text(),'发文日期')]//text()",
    "//div[contains(@class,'information-zt-list')]//li[contains(text(),'日期')]//text()",
    "//meta[@name='PubDate']/@content",
)
# 站点没有作者节点；保留站点专属扩展位，绝不编造。
DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'show-zt-a')]//span[contains(@class,'author')]//text()",
    "//div[contains(@class,'information-zt-list')]//li[contains(text(),'作者')]//text()",
)
DEFAULT_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='dc.date']/@content",
    "//meta[@name='DC.date']/@content",
    "//time/@datetime",
    "//time//text()",
)

# 正文容器内需要剔除的侧栏/分享/推荐/评论类节点。
NOISE_XPATH = (
    ".//script|.//style|.//noscript|.//nav|.//aside|.//footer|.//form"
    "|.//*[contains(@class,'share') or contains(@class,'related')"
    " or contains(@class,'recommend') or contains(@class,'comment')"
    " or contains(@class,'qrcode') or contains(@id,'qrcode')"
    " or contains(@class,'print')]"
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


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
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/index.html',
    'http://gzw.hunan.gov.cn/gzw/hdjl_71602/index.html',
    'http://gzw.hunan.gov.cn/gzw/gzjg/gzyw/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/zn/index.html',
    'http://gzw.hunan.gov.cn//xxgk_71571/ml/',
    'http://gzw.hunan.gov.cn/',
    'http://gzw.hunan.gov.cn/gzw/gzjg/toutiao/index.html',
    'http://gzw.hunan.gov.cn/gzw/gzjg/gnyw/index.html',
    'http://gzw.hunan.gov.cn/gzw/gzjg/szxqgz/index.html',
    'http://gzw.hunan.gov.cn/gzw/gzjg/gqdt/index.html',
    'http://gzw.hunan.gov.cn/gzw/gzjg/ddjs/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/tzgg/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/zcfg/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/zcjd/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/ghjh/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/rsxx/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/czxx/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/c102959/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/zdly/gyqycwxx/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/gzjb/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/yygl/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/jytabl/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/nb/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/ztzl/24837/52331/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/ztzl/djzl/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/ztzl/yasf/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/ztzl/shxytxjs/index.html',
    'http://gzw.hunan.gov.cn/gzw/xxgk_71571/ztzl/qtlm/qtlm1/index.html',
]

class XPathGzwHunanGovCnSpider(scrapy.Spider):
    name = '098_gzw_hunan_gov_cn'
    site_id = 'gzw.hunan.gov.cn'
    site_name = '湖南省国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '湖南省国有资产监督管理委员会'
    source_name = '湖南省国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'https://gzw.hunan.gov.cn/'
    allowed_domains = ['gzw.hunan.gov.cn']
    entry_url = 'https://gzw.hunan.gov.cn/'
    section_urls = [
        'https://gzw.hunan.gov.cn/gzw/gzjg/toutiao/index.html',      # 头条
        'https://gzw.hunan.gov.cn/gzw/gzjg/gnyw/index.html',         # 时政要闻
        'https://gzw.hunan.gov.cn/gzw/gzjg/gzyw/index.html',         # 国资要闻
        'https://gzw.hunan.gov.cn/gzw/gzjg/szxqgz/index.html',       # 市州、县区国资
        'https://gzw.hunan.gov.cn/gzw/gzjg/gqdt/index.html',         # 国资国企动态
        'https://gzw.hunan.gov.cn/gzw/gzjg/ddjs/index.html',         # 党的建设
        'https://gzw.hunan.gov.cn/gzw/tpxw/index.html',              # 图片新闻
        'https://gzw.hunan.gov.cn/gzw/xxgk_71571/tzgg/index.html',   # 通知公告
        'https://gzw.hunan.gov.cn/gzw/xxgk_71571/zcfg/index.html',   # 政策法规
        'https://gzw.hunan.gov.cn/gzw/xxgk_71571/rsxx/index.html',   # 人事信息
        'https://gzw.hunan.gov.cn/gzw/xxgk_71571/czxx/index.html',   # 财政信息
        'https://gzw.hunan.gov.cn/gzw/xxgk_71571/gzjb/index.html',   # 国资简报
        'https://gzw.hunan.gov.cn/gzw/xxgk_71571/zdly/gyqycwxx/index.html',  # 国有企业财务信息
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['hunan.gov.cn', '*.hunan.gov.cn'],
        # 本站证书的 EC 点在 Python/OpenSSL 下触发 “bad ecpoint”，Twisted 默认下载器
        # 直接握手失败；curl_cffi 的 Chrome 指纹可正常握手（实测 200）。
        "CURL_CFFI_HOSTS": ['gzw.hunan.gov.cn', '*.gzw.hunan.gov.cn'],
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
            "short_content": 0,
            "non_html": 0,
            "duplicates": 0,
            "articles": 0,
        }

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        # 栏目页使用 dont_filter：默认 resume 下也要重新打开首页发现新文章。
        for url in self.start_urls:
            canonical = _canonicalize(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                errback=self.on_error,
                dont_filter=True,
                meta={"section": canonical, "page": 1, "is_first_page": True},
            )

    def parse_section(self, response):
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
                    errback=self.on_detail_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section": section,
                    },
                )
        except Exception as exc:  # 单页失败不影响后续栏目/分页
            self._stats["list_errors"] += 1
            self.logger.exception("parse_section failed url=%s error=%s", response.url, exc)

        if not response.meta.get("is_first_page"):
            return
        try:
            yield from self._iter_pagination(response, section)
        except Exception as exc:
            self._stats["list_errors"] += 1
            self.logger.exception("pagination failed url=%s error=%s", response.url, exc)

    def _iter_pagination(self, response, section):
        """解析 createPageHTML 参数，显式生成 index_2..index_N 分页请求。"""
        try:
            text = response.text or ""
        except Exception:
            return
        match = _PAGE_JS_RE.search(text)
        if not match:
            return
        total_pages = int(match.group(1))
        page_prefix = match.group(3) or "index"
        page_suffix = match.group(4) or "html"
        if total_pages <= 1:
            return
        limit = max(self.max_pages_per_section - 1, 0)
        if total_pages - 1 > limit:
            self._truncated_pages[section] = total_pages - 1 - limit
            self.logger.warning(
                "pagination truncated section=%s total=%d kept=%d",
                section,
                total_pages,
                limit + 1,
            )
        last_page = min(total_pages, limit + 1)
        for page in range(2, last_page + 1):
            url = urljoin(response.url, f"{page_prefix}_{page}.{page_suffix}")
            canonical = _canonicalize(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                errback=self.on_error,
                dont_filter=True,
                meta={"section": section, "page": page, "is_first_page": False},
            )

    def _iter_list_items(self, response):
        """两类实测列表模板：ul.r-list-a/li 与 table.table/tbody/tr。"""
        for node in response.xpath(LIST_R_LIST_ITEM_XPATH):
            href = (
                node.xpath(".//a[@title]/@href").get()
                or node.xpath(".//a[@href]/@href").get()
                or ""
            ).strip()
            title = (
                node.xpath(".//a[@title]/@title").get()
                or _node_text(node)
            )
            date_text = " ".join(node.xpath(".//span//text()").getall())
            if href and _strip_tags(title):
                yield href, _strip_tags(title), _clean(date_text)

        for row in response.xpath(LIST_TABLE_ROW_XPATH):
            anchor = row.xpath(".//a[@title]")
            if not anchor:
                anchor = row.xpath(".//a[@href]")
            if not anchor:
                continue
            href = (anchor[0].xpath("@href").get() or "").strip()
            title = (
                anchor[0].xpath("@title").get()
                or _node_text(anchor[0])
            )
            date_text = " ".join(row.xpath("./td[last()]//text()").getall())
            if href and _strip_tags(title):
                yield href, _strip_tags(title), _clean(date_text)

    def parse_detail(self, response):
        try:
            if not isinstance(response, scrapy.http.TextResponse):
                self._stats["non_html"] += 1
                self.logger.warning("skip non-text response url=%s", response.url)
                return
            title = _first_text(response, DETAIL_TITLE_XPATH) or _strip_tags(
                response.meta.get("list_title")
            )
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._stats["short_content"] += 1
                self.logger.warning("no content node url=%s", response.url)
                return
            self._strip_noise(content_node)
            content_html = content_node.get() or ""
            content = html_plain_text(content_html)
            if not content or len(content) < self.min_content_length:
                self._stats["short_content"] += 1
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
            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            domain = (urlparse(response.url).hostname or "").lower().removeprefix("www.")
            self._stats["articles"] += 1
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
        """按站点专属选择器顺序命中首个非空节点；不做“最长文本”比较。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                if _node_text(node):
                    return node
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

    def _is_article(self, url):
        parsed = urlparse(url)
        path = parsed.path
        if _BINARY_EXT.search(path):
            return False
        if not _ARTICLE_PATH_RE.search(path):
            return False
        host = (parsed.hostname or "").lower()
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    def on_error(self, failure):
        self._stats["list_errors"] += 1
        request = failure.request
        self.logger.error("request failed url=%s error=%s", request.url, failure.value)

    def on_detail_error(self, failure):
        self._stats["detail_errors"] += 1
        request = failure.request
        self.logger.error("detail request failed url=%s error=%s", request.url, failure.value)

    def closed(self, reason):
        self.logger.info(
            "098_gzw_hunan_gov_cn closed reason=%s stats=%s truncated_pages=%s",
            reason,
            self._stats,
            self._truncated_pages,
        )
