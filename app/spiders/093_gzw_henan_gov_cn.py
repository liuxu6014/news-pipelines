"""河南省国有资产监督管理委员会（gzw.henan.gov.cn）独立 XPath 爬虫。

站点：https://gzw.henan.gov.cn/
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。全部解析均通过 ``response.xpath(...)`` 完成。

真实页面结构（2026-12 实测，快照见 run_state/probe/093_gzw_henan_gov_cn/）：

* 列表页模板统一：``div.list-box > ul > li``，每项为
  ``<li><span class="date">2026-12-10</span><a href="…">标题</a></li>``。
  栏目样例：https://gzw.henan.gov.cn/sy/gzyw/
* 分页由 ``div#pageDec[pagesize][pagecount]`` 驱动，page.js 生成
  ``index_1.html``、``index_2.html`` …（第 1 页为栏目目录本身）。
  实测：https://gzw.henan.gov.cn/sy/gzyw/index_1.html 返回第 2 页。
* 详情页模板统一：``meta[name=ArticleTitle]``、``h1.news-title``、
  ``div.news-source > i#source``、``i#pubDate``、``meta[name=PubDate]``、
  正文 ``div.news-con#content``。
  样例：https://gzw.henan.gov.cn/2026/12-10/3456615.html
* 文章 URL 形态：``/YYYY/MM-DD/ID.html``，例如
  https://gzw.henan.gov.cn/2026/12-10/3456876.html
* 详情头部 ``div.news-source`` 内含 ``i#source``（来源，如“办公室”）与
  ``i#pubDate``；``source`` 字段取真实来源，缺失时回退站点名。
* 站点未提供“作者”节点（仅有“来源：办公室”），author 按要求输出空字符串，不臆造。
* 列表页 ``<a href>`` 为绝对 ``http://``（80 端口偶发超时后 301 到 https），
  统一规范为 https 以少一次跳转并保证 URL 去重一致。
"""
import math
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|bmp|mp4|mp3|wav)"
    r"(?:\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# 实测文章 URL：/2026/12-10/3456615.html
ARTICLE_PATH_RE = re.compile(r"/\d{4}/\d{2}-\d{2}/\d+\.(?:html|shtml)$", re.I)
_TRACKING_PARAMS = {"spss", "spm", "from", "isappinstalled", "scene", "share_token"}
_TRACKING_PREFIXES = ("utm_",)
# 列表链接为 http://，但站点只在 https 上稳定可用（80 端口偶发超时并 301）。
_FORCE_HTTPS_HOSTS = ("gzw.henan.gov.cn",)

# ---- 列表页 XPath（实测 div.list-box > ul > li）----
LIST_ITEM_XPATH = "//div[contains(@class,'list-box')]//li"
LIST_LINK_XPATH = ".//a/@href"
LIST_TITLE_ATTR_XPATH = ".//a/@title"
LIST_TITLE_TEXT_XPATH = ".//a//text()"
LIST_DATE_XPATH = ".//span[contains(@class,'date')]/text()"
PAGE_DEC_XPATH = "//div[@id='pageDec']"

# ---- 详情页 XPath（实测模板）----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//h1[contains(@class,'news-title')]//text()",
    "//h1//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'news-con')]",
    "//div[@id='content']",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//div[contains(@class,'news-source')]//i[@id='pubDate']/text()",
)
DETAIL_SOURCE_XPATH = (
    "//meta[@name='Source']/@content",
    "//div[contains(@class,'news-source')]//i[@id='source']/text()",
    "//i[@id='source']/text()",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='author']/@content",
    "//meta[@name='Author']/@content",
    "//*[@id='author']/text()",
    "//div[contains(@class,'news-source')]//i[contains(@id,'author')]/text()",
    "//span[contains(text(),'作者')]/i/text()",
)

# 正文内需要剔除的区块（相关阅读 / 推荐 / 分享 / 评论 / 导航 / 页脚等）。
_JUNK_TAGS = {"nav", "aside", "footer"}
_JUNK_MARKERS = (
    "related", "recommend", "comment", "share", "sidebar",
    "crumb", "link-box", "pagination", "pages",
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) "
        "and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _first_nonempty(values):
    for value in values:
        text = _clean(value)
        if text:
            return text
    return ""


def _first_text(response, xpaths):
    for xpath in xpaths:
        text = _first_nonempty(response.xpath(xpath).getall())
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


def _is_tracking(key):
    key = (key or "").lower()
    return key in _TRACKING_PARAMS or any(key.startswith(p) for p in _TRACKING_PREFIXES)


def _effective_scheme(parsed):
    """列表站点已知 https 可用时，把 http 链接统一升级为 https。"""
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "http" and any(
        host == allowed or host.endswith("." + allowed) for allowed in _FORCE_HTTPS_HOSTS
    ):
        return "https"
    return scheme


def _clean_netloc(parsed):
    """去掉默认端口（https:443 / http:80），避免同一文章出现两种 URL。"""
    host = (parsed.hostname or "").lower()
    if not host:
        return parsed.netloc.lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    scheme = _effective_scheme(parsed)
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        return f"{host}:{port}"
    return host


def _canonical_url(url):
    """文章/普通 URL 去重键：去 fragment、去跟踪参数、去末尾斜杠、去默认端口。"""
    if not url:
        return ""
    parsed = urlparse(url)
    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    query = ""
    if parsed.query:
        kept = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if not _is_tracking(k)]
        query = urlencode(kept)
    return urlunparse((_effective_scheme(parsed), _clean_netloc(parsed), path, "", query, ""))


def _section_url(url):
    """栏目 URL 归一：去 query/fragment、去默认端口，统一末尾斜杠。"""
    if not url:
        return ""
    parsed = urlparse(url)
    path = parsed.path or "/"
    if not path.endswith("/"):
        path += "/"
    return urlunparse((_effective_scheme(parsed), _clean_netloc(parsed), path, "", "", ""))


def _strip_boilerplate(node):
    """删除正文容器内残留的相关阅读/推荐/分享/导航等区块。"""
    try:
        root = node.root
    except AttributeError:
        return
    for bad in list(root.iter()):
        if bad is root:
            continue
        tag = bad.tag if isinstance(bad.tag, str) else ""
        tag = tag.lower()
        marker = f"{bad.get('class', '')} {bad.get('id', '')}".lower()
        if tag in _JUNK_TAGS or any(k in marker for k in _JUNK_MARKERS):
            try:
                bad.drop_tree()
            except Exception:  # pragma: no cover - lxml 边界情况
                continue


_SYNCED_SECTION_URLS = [
    'https://gzw.henan.gov.cn/hngz/wld/',
    'https://gzw.henan.gov.cn/xxgk/',
    'https://gzw.henan.gov.cn/jlhd/',
    'https://gzw.henan.gov.cn/sztsg/',
    'https://gzw.henan.gov.cn/zthz/',
    'https://gzw.henan.gov.cn/jlhd/myzj/',
    'https://gzw.henan.gov.cn/xxgk/xxgkml/',
    'https://gzw.henan.gov.cn/xxgk/xxgkzn/',
    'https://gzw.henan.gov.cn/sy/sj',
    'https://gzw.henan.gov.cn/sy/sp/',
    'https://gzw.henan.gov.cn/xxgk/fdzdgknr/ghjh/',
    'https://gzw.henan.gov.cn/xxgk/czyjsgk/',
    'https://gzw.henan.gov.cn/xxgk/fdzdgknr/zxtabl/',
    'https://gzw.henan.gov.cn/xxgk/fdzdgknr/zfcg/',
    'https://gzw.henan.gov.cn/xxgk/fdzdgknr/dcxs/',
    'https://gzw.henan.gov.cn/xxgk/fdzdgknr/jzfp/',
    'https://gzw.henan.gov.cn/xxgk/xxgknb/',
    'https://gzw.henan.gov.cn/xxgk/xxgkzd/',
    'https://gzw.henan.gov.cn/jlhd/zxft/',
    'https://gzw.henan.gov.cn/ztlm/xxgcddesjwzqhjs/',
    'https://gzw.henan.gov.cn/ztlm/xxgcddesjszqhjs/',
    'https://gzw.henan.gov.cn/ztlm/srgczybxgdjsxxjy/',
    'https://gzw.henan.gov.cn/xsjwgqxx/',
]

class XPathGzwHenanGovCnSpider(scrapy.Spider):
    name = "093_gzw_henan_gov_cn"
    site_id = "gzw.henan.gov.cn"
    site_name = "河南省国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "河南省国有资产监督管理委员会"
    source_name = "河南省国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = "https://gzw.henan.gov.cn/"
    allowed_domains = ["gzw.henan.gov.cn"]
    entry_url = "https://gzw.henan.gov.cn/"

    # 首页导航 + 栏目子导航实测存在、且均为 div.list-box + div#pageDec 模板的内容栏目。
    section_urls = [
        "https://gzw.henan.gov.cn/sy/szyw/",                 # 时政要闻
        "https://gzw.henan.gov.cn/hnyw/",                    # 河南要闻
        "https://gzw.henan.gov.cn/sy/gzyw/",                 # 国资要闻
        "https://gzw.henan.gov.cn/sy/gzyw/dj/",              # 党建
        "https://gzw.henan.gov.cn/sy/gzyw/gg/",              # 改革
        "https://gzw.henan.gov.cn/sy/gzyw/fz/",              # 发展
        "https://gzw.henan.gov.cn/sy/gzyw/jg/",              # 监管
        "https://gzw.henan.gov.cn/sy/gzyw/qt/",              # 其他
        "https://gzw.henan.gov.cn/sy/gqdt/",                 # 国企动态
        "https://gzw.henan.gov.cn/sy/dfgz/",                 # 地方国资
        "https://gzw.henan.gov.cn/sy/lzjs/",                 # 廉政建设
        "https://gzw.henan.gov.cn/sy/gzyj/",                 # 国资研究
        "https://gzw.henan.gov.cn/sy/tszs/",                 # 他山之石
        "https://gzw.henan.gov.cn/sy/gzxmtjz/",              # 国资新媒体矩阵
        "https://gzw.henan.gov.cn/sy/rs/",                   # 人事
        "https://gzw.henan.gov.cn/sy/tzgg/",                 # 通知公告
        "https://gzw.henan.gov.cn/sy/mtjj/",                 # 媒体聚焦
        "https://gzw.henan.gov.cn/sy/zcjd/",                 # 政策解读
        "https://gzw.henan.gov.cn/sy/xwfb/",                 # 新闻发布
        "https://gzw.henan.gov.cn/xxgk/fdzdgknr/zcfg/",       # 行政规范性文件
        "https://gzw.henan.gov.cn/xxgk/fdzdgknr/qtwj/",       # 其他文件
        "https://gzw.henan.gov.cn/xxgk/fdzdgknr/gqgghgzjggfxwj/",  # 国企改革和国资监管规范性文件
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gzw.henan.gov.cn"],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 30,
        "RETRY_TIMES": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "DEFAULT_REQUEST_HEADERS": {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    }

    # 每栏目分页安全上限（page.js 总页数由 #pageDec 计算，超出部分记录截断数）。
    # 实测最大栏目“国企动态”pagecount=19222、pagesize=10，约 1923 页，故上限取 5000，
    # 正常站点不会被截断，仅防御异常 pagecount 造成的无限分页。
    max_pages_per_section = 5000
    min_content_len = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()
        self._paged_sections = set()

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 ``start()``。
        for url in self.section_urls:
            section = _section_url(url)
            if not section or section in self._seen_sections:
                continue
            self._seen_sections.add(section)
            yield scrapy.Request(
                section,
                callback=self.parse,
                meta={"section": section, "page": 0},
                dont_filter=True,
            )
        if self.entry_url:
            yield scrapy.Request(
                self.entry_url,
                callback=self.parse_home,
                meta={"kind": "home"},
                dont_filter=True,
            )

    def _inc(self, key, value=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, value)
        else:  # pragma: no cover - crawler 尚未挂载时的兜底
            self._local_stats = getattr(self, "_local_stats", {})
            self._local_stats[key] = self._local_stats.get(key, 0) + value

    # ------------------------------------------------------------------ 首页
    def parse_home(self, response):
        """首页导航兜底：发现已配置栏目的子栏目（不吸收站外导航/服务页）。"""
        try:
            discovered = 0
            known_prefixes = tuple(
                urlparse(section).path.rstrip("/") + "/"
                for section in self._seen_sections
            )
            for href in response.xpath("//a/@href").getall():
                url = _canonical_url(urljoin(response.url, href))
                if not url or not self._same_site(url):
                    continue
                path = urlparse(url).path
                is_known = _section_url(url) in self._seen_sections
                # 只吸收目录式子栏目，忽略 index_N.html 等具体页面。
                is_dir = "." not in path.rsplit("/", 1)[-1]
                is_child = is_dir and any(
                    path.startswith(prefix) and path.rstrip("/") != prefix.rstrip("/")
                    for prefix in known_prefixes
                )
                if not (is_known or is_child):
                    continue
                section = _section_url(url)
                if section in self._seen_sections:
                    continue
                self._seen_sections.add(section)
                discovered += 1
                yield scrapy.Request(
                    section,
                    callback=self.parse,
                    meta={"section": section, "page": 0},
                    dont_filter=True,
                )
            self._inc("home_sections_discovered", discovered)
        except Exception as exc:  # 单页失败不影响后续
            self._inc("home_parse_errors")
            self.logger.warning("parse_home failed on %s: %s", response.url, exc)

    # ------------------------------------------------------------------ 列表
    def parse(self, response):
        try:
            section = response.meta.get("section") or _section_url(response.url)
            page = int(response.meta.get("page") or 0)
            if page == 0:
                for index_url, index_no in self._build_pagination(response, section):
                    yield scrapy.Request(
                        index_url,
                        callback=self.parse,
                        meta={"section": section, "page": index_no},
                        dont_filter=True,
                    )
            queued = 0
            for href, title, list_date in self._iter_list_items(response):
                url = _canonical_url(urljoin(response.url, href))
                if not url or not self._same_site(url) or not self._is_article(url):
                    continue
                if url in self._seen_articles:
                    continue
                self._seen_articles.add(url)
                queued += 1
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section": section,
                    },
                )
            self._inc("list_pages_parsed")
            self._inc("list_articles_queued", queued)
            if queued == 0:
                self._inc("list_pages_empty")
                self.logger.warning("no article links parsed on %s", response.url)
        except Exception as exc:  # 单页失败不影响后续
            self._inc("list_parse_errors")
            self.logger.warning("parse failed on %s: %s", response.url, exc)

    def _build_pagination(self, response, section):
        """依据 #pageDec 的 pagecount/pagesize 显式生成 index_N.html 分页。"""
        total = 0
        size = 10
        page_dec = response.xpath(PAGE_DEC_XPATH)
        if page_dec:
            try:
                total = int(page_dec.xpath("@pagecount").get() or 0)
            except (TypeError, ValueError):
                total = 0
            try:
                size = int(page_dec.xpath("@pagesize").get() or 10)
            except (TypeError, ValueError):
                size = 10
        pages = max(1, math.ceil(total / size)) if total > 0 and size > 0 else 1
        capped = min(pages, self.max_pages_per_section)
        if pages > capped:
            self._inc("truncated_section_pages", pages - capped)
            self.logger.warning(
                "section %s has %d pages, capped at %d", section, pages, capped
            )
        if section in self._paged_sections:
            return []
        self._paged_sections.add(section)
        base = _section_url(section)
        return [
            (urljoin(base, f"index_{n}.html"), n)
            for n in range(1, capped)
        ]

    def _iter_list_items(self, response):
        nodes = response.xpath(LIST_ITEM_XPATH)
        if not nodes:
            # 兼容 listright/ul.list 变体，但不回落到整页所有链接。
            nodes = response.xpath(
                "//div[contains(@class,'listright')]//li"
                " | //ul[contains(@class,'list')]//li"
            )
        for node in nodes:
            href = (node.xpath(LIST_LINK_XPATH).get() or "").strip()
            if not href:
                continue
            title = _first_nonempty(node.xpath(LIST_TITLE_ATTR_XPATH).getall())
            if not title:
                title = _first_nonempty(node.xpath(LIST_TITLE_TEXT_XPATH).getall())
            list_date = _clean(node.xpath(LIST_DATE_XPATH).get())
            if title:
                yield href, title, list_date

    # ------------------------------------------------------------------ 详情
    def parse_detail(self, response):
        try:
            content_node = self._select_content_node(response)
            if content_node is None:
                self._inc("detail_no_content")
                self.logger.warning("no content container on %s", response.url)
                return
            _strip_boilerplate(content_node)
            content = _node_text(content_node)
            if len(content) < self.min_content_len:
                self._inc("detail_content_too_short")
                self.logger.warning(
                    "content too short (%d) on %s", len(content), response.url
                )
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            canonical = _canonical_url(response.url)

            title = _first_text(response, DETAIL_TITLE_XPATH)
            if not title:
                title = _clean(response.meta.get("list_title"))
            if not title:
                self._inc("detail_no_title")
                self.logger.warning("no title on %s", response.url)

            raw_publish = _first_text(response, DETAIL_DATE_XPATH)
            publish_time = _normalize_date(raw_publish)
            if not publish_time:
                publish_time = _normalize_date(response.meta.get("list_date"))
            author = _first_text(response, DETAIL_AUTHOR_XPATH)
            raw_source = _first_text(response, DETAIL_SOURCE_XPATH)

            self._inc("detail_ok")
            yield {
                "title": title[:300],
                "url": canonical,
                "canonical_url": canonical,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "raw_publish_time": _clean(raw_publish),
                "author": author,
                "source": raw_source or self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlparse(canonical).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:  # 单篇失败不影响后续
            self._inc("detail_parse_errors")
            self.logger.warning("parse_detail failed on %s: %s", response.url, exc)

    def _select_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                if len(_node_text(node)) >= self.min_content_len:
                    return node
        return None

    # ------------------------------------------------------------------ 工具
    def _same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain.lower() or host.endswith("." + domain.lower())
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(ARTICLE_PATH_RE.search(path))
