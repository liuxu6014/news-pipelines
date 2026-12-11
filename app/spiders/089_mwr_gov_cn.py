"""'水利部'（'政策机构'）独立 XPath 爬虫。

站点：'http://www.mwr.gov.cn/zwgk/'

本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实页面结构（2026-12 实测）：
- 新闻/政务栏目列表：``ul.slnewsconlist > li``，每页 25 条（5 个 ul），
  分页为 ``index.html`` / ``index_1.html`` ... ``index_N.html``，总页数写在页面
  JS ``var countPage = N`` 中。
- 政府信息公开目录列表：``div.itemr``，标题放在 ``showTitle('...')`` 脚本里，
  分页为 ``list.html`` / ``list_1.html`` ... ``list_N.html``。
- 新闻发布会列表：``div.newsfbh1``（首条）+ ``div.newsfbh2``（往期回顾），
  详情为 ``/hd/zxft/YYYY/fbhYYYYMMDD/index.html``。
- 详情正文统一容器：``div.TRS_UEDITOR``；标题 ``h1`` 或 ``div.gknb div.title``；
  发布时间 ``meta[name=PubDate]``；作者无独立字段时输出空字符串。
"""
import contextlib
import html as html_lib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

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

# 详情页 URL 形态（实测）：/zw/.../202609/t20260909_2142045.html、/zwgk/gknr/.../t...html、
# 新闻发布会 /hd/zxft/2026/fbh20261119/index.html、/fbh20260716/、
# 以及 302 占位页 /fbh20261030/index1.html（meta refresh 到 index.html）。
_ARTICLE_PATH_RE = re.compile(r"/t\d{8}_\d+\.html$")
_INTERVIEW_PATH_RE = re.compile(r"/fbh\d{8}/(?:index1?\.html)?$")

_TRACKING_PARAMS = {
    "spm",
    "spss",
    "from",
    "source",
    "share",
    "share_token",
    "track_id",
    "timestamp",
    "channelid",
    "userid",
}

# 正文容器：优先站点真实模板 div.TRS_UEDITOR，其余为明确的结构化兜底。
CONTENT_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' TRS_UEDITOR ')]",
    "//div[@id='UCAP-CONTENT']",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' gknb_content ')]",
)

TITLE_NODE_XPATH = (
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' gknb ')]"
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' title ')]",
    "//h1",
)

DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='PublishDate']/@content",
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='dc.date']/@content",
    "//div[contains(@class,'gknb')]//td[contains(normalize-space(.),'发布日期')]"
    "/following-sibling::td[1]/text()",
    "//div[contains(@class,'gknb')]//td[contains(normalize-space(.),'成文日期')]"
    "/following-sibling::td[1]/text()",
    "//div[contains(@class,'slywxl4')]//span[contains(@class,'fl')]/text()",
)

DETAIL_AUTHOR_XPATH = (
    "//div[contains(@class,'gknb')]//td[contains(normalize-space(.),'发布机构')]"
    "/following-sibling::td[1]/text()",
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
    "//meta[@name='DC.creator']/@content",
)

_STRIP_TAGS = (
    "script",
    "style",
    "noscript",
    "iframe",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "button",
    "input",
    "select",
    "textarea",
    "svg",
    "canvas",
    "video",
    "audio",
    "object",
    "embed",
    "link",
    "meta",
    "title",
)

# 正文内需要剔除的模板块（相关阅读、推荐、分享、评论、导航、广告等）。
_JUNK_MARK_RE = re.compile(
    r"(related|recommend|tuijian|xiangguan|xgwz|share|comment|pinglun|sidebar|"
    r"breadcrumb|position|footer|navigation|\bnav\b|advert|\bad\b|banner)",
    re.I,
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace("\u00a0", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _node_html(node):
    if node is None:
        return ""
    return node.get() or ""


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
    text = text.replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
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


def _clean_content_html(fragment):
    """删除正文片段中的脚本/导航/侧栏/相关阅读等模板块，返回干净 HTML。"""
    if not fragment:
        return ""
    try:
        root = lxml_html.fromstring(fragment)
    except (ValueError, etree.ParserError):
        return ""
    etree.strip_elements(root, *_STRIP_TAGS, with_tail=False)
    for element in root.xpath(".//*[@class or @id]"):
        marker = f"{element.get('class') or ''} {element.get('id') or ''}"
        if marker.strip() and _JUNK_MARK_RE.search(marker):
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
    try:
        return lxml_html.tostring(root, encoding="unicode")
    except (ValueError, TypeError):
        return ""


_SYNCED_SECTION_URLS = [
    'http://www.mwr.gov.cn/jg/bzzc/liguoying/',
    'http://www.mwr.gov.cn/jg/bzzc/zlm/',
    'http://www.mwr.gov.cn/jg/bzzc/cm/',
    'http://www.mwr.gov.cn/jg/bzzc/lds/',
    'http://www.mwr.gov.cn/jg/bzzc/wbe/',
    'http://www.mwr.gov.cn/jg/bzzc/szy/',
    'http://www.mwr.gov.cn/xw/',
    'http://www.mwr.gov.cn/xw/ztbd/',
    'http://www.mwr.gov.cn/xw/wszt/',
    'http://www.mwr.gov.cn/zw/zwxxgkzl/',
    'http://www.mwr.gov.cn/zw/tzgg/',
    'http://www.mwr.gov.cn/zw/slbgb/',
    'http://www.mwr.gov.cn/zw/zcfg/',
    'http://www.mwr.gov.cn/fw/spgg/',
    'http://www.mwr.gov.cn/fw/slgs/',
    'http://www.mwr.gov.cn/fw/slxf/',
    'http://www.mwr.gov.cn/hd/',
    'http://www.mwr.gov.cn/hd/zxft/',
    'http://www.mwr.gov.cn/zwgk/',
    'http://www.mwr.gov.cn/zwgk/367/370/list.html',
    'http://www.mwr.gov.cn/zwgk/367/376/list.html',
    'http://www.mwr.gov.cn/zwgk/367/377/list.html',
    'http://www.mwr.gov.cn/zwgk/367/378/list.html',
    'http://www.mwr.gov.cn/zwgk/367/379/list.html',
    'http://www.mwr.gov.cn/zwgk/367/383/list.html',
    'http://www.mwr.gov.cn/zwgk/367/384/list.html',
    'http://www.mwr.gov.cn/zwgk/367/385/list.html',
    'http://www.mwr.gov.cn/zwgk/367/389/list.html',
    'http://www.mwr.gov.cn/zwgk/367/392/list.html',
    'http://www.mwr.gov.cn/zwgk/367/395/list.html',
    'http://www.mwr.gov.cn/zwgk/367/398/list.html',
    'http://www.mwr.gov.cn/zwgk/367/399/list.html',
    'http://www.mwr.gov.cn/zwgk/367/400/list.html',
    'http://www.mwr.gov.cn/zwgk/367/401/list.html',
    'http://www.mwr.gov.cn/zwgk/367/379/380/list.html',
    'http://www.mwr.gov.cn/zwgk/367/379/381/list.html',
    'http://www.mwr.gov.cn/zwgk/367/379/382/list.html',
    'http://www.mwr.gov.cn/zwgk/367/386/list.html',
    'http://www.mwr.gov.cn/zwgk/367/387/list.html',
    'http://www.mwr.gov.cn/zwgk/367/388/list.html',
    'http://www.mwr.gov.cn/zwgk/367/390/list.html',
    'http://www.mwr.gov.cn/zwgk/367/391/list.html',
    'http://www.mwr.gov.cn/zwgk/367/392/393/list.html',
    'http://www.mwr.gov.cn/zwgk/367/392/394/list.html',
    'http://www.mwr.gov.cn/zwgk/367/395/396/list.html',
    'http://www.mwr.gov.cn/zwgk/367/395/397/list.html',
    'http://www.mwr.gov.cn/sj/jbjc/slfpjb/',
]

class XPathMwrGovCnSpider(scrapy.Spider):
    name = '089_mwr_gov_cn'
    site_id = 'mwr.gov.cn'
    site_name = '水利部'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '水利部'
    source_name = '水利部'
    source_category = '政策机构'
    source_site = 'http://www.mwr.gov.cn/zwgk/'
    allowed_domains = ['mwr.gov.cn']
    entry_url = 'http://www.mwr.gov.cn/zwgk/'
    section_urls = [
        'http://www.mwr.gov.cn/xw/szyw/',
        'http://www.mwr.gov.cn/xw/slyw/',
        'http://www.mwr.gov.cn/xw/xwfbh/',
        'http://www.mwr.gov.cn/xw/sjzs/',
        'http://www.mwr.gov.cn/xw/dfss/',
        'http://www.mwr.gov.cn/xw/mtzs/',
        'http://www.mwr.gov.cn/xw/mtzs/zgslbs/',
        'http://www.mwr.gov.cn/zw/zgzygwywj/',
        'http://www.mwr.gov.cn/zw/tzgg/tzgs/',
        'http://www.mwr.gov.cn/zw/tzgg/zbgg/',
        'http://www.mwr.gov.cn/zw/zdhyxx/',
        'http://www.mwr.gov.cn/zw/ghjh/',
        'http://www.mwr.gov.cn/zw/zcfg/fl/',
        'http://www.mwr.gov.cn/zw/zcfg/xzfghfgxwj/',
        'http://www.mwr.gov.cn/zw/zcfg/bmgz/',
        'http://www.mwr.gov.cn/zw/zcfg/gfxwj/',
        'http://www.mwr.gov.cn/zw/zcjd/',
        'http://www.mwr.gov.cn/zw/rsxx/',
        'http://www.mwr.gov.cn/zw/cwxx/',
        'http://www.mwr.gov.cn/zw/qzqd/',
        'http://www.mwr.gov.cn/zwgk/367/list.html',
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['mwr.gov.cn', '*.mwr.gov.cn'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        "RETRY_HTTP_CODES": [403, 408, 412, 429, 500, 502, 503, 504, 522, 524],
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每个栏目最多抓取 200 页，超出部分计入 truncated_pages 统计。
    MAX_PAGES_PER_SECTION = 200
    SHORT_CONTENT_LEN = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()

    async def start(self):
        for url in self.start_urls:
            canonical = self._canonical(url, is_section=True)
            if not canonical:
                continue
            key = self._dedupe_key(canonical)
            if key in self._seen_sections:
                continue
            self._seen_sections.add(key)
            yield scrapy.Request(
                canonical,
                callback=self.parse,
                errback=self.on_error,
                meta={"section_url": canonical, "page": 0},
            )

    # ------------------------------------------------------------------ list
    def parse(self, response):
        try:
            if not self._is_html(response):
                self._stat("089/list_non_html")
                self.logger.warning("non-html list response: %s", response.url)
                return
            section_url = response.meta.get("section_url") or response.url
            page = int(response.meta.get("page") or 0)
            for article_url, title, list_date in self._iter_list_items(response):
                canonical = self._canonical(article_url)
                if not canonical or not self._is_article_url(canonical):
                    continue
                key = self._dedupe_key(canonical)
                if key in self._seen_articles:
                    continue
                self._seen_articles.add(key)
                yield scrapy.Request(
                    canonical,
                    callback=self.parse_detail,
                    errback=self.on_error,
                    meta={
                        "list_title": title,
                        "list_date": list_date,
                        "section_url": section_url,
                    },
                )
            if page == 0:
                yield from self._pagination_requests(response, section_url)
        except Exception as exc:  # 单页失败不影响其他栏目
            self._stat("089/parse_failed")
            self.logger.exception("parse failed: %s (%s)", response.url, exc)

    def _iter_list_items(self, response):
        """按真实模板产出 (url, title, list_date)，并做模板级排除。"""
        found = False

        # 1) 政府信息公开目录：div.gknr div.itemr，标题在 showTitle('...') 中。
        for row in response.xpath(
            "//div[contains(@class,'gknr')]"
            "//div[contains(concat(' ', normalize-space(@class), ' '), ' itemr ')]"
            "[.//a[@href]]"
        ):
            href = (row.xpath(".//a[@href]/@href").get() or "").strip()
            title = ""
            script_text = " ".join(row.xpath(".//script/text()").getall())
            match = re.search(r"showTitle\(\s*'(.*?)'\s*\)", script_text, re.S)
            if match:
                title = _clean(html_lib.unescape(match.group(1)))
            if not title:
                title = _clean(" ".join(row.xpath(".//a//text()").getall()))
            list_date = ""
            deta_title = row.xpath("@deta-title").get() or ""
            date_match = re.search(
                r"发布日期[：:]\s*(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2})", deta_title
            )
            if date_match:
                list_date = date_match.group(1)
            if href and title:
                found = True
                yield urljoin(response.url, href), title, list_date

        # 2) 新闻发布会：div.newsfbh1 首条 + div.newsfbh2 往期回顾（标题在 h2/h6 > a）。
        for block in response.xpath(
            "//div[contains(concat(' ', normalize-space(@class), ' '), ' newsfbh1 ')]"
        ):
            href = (block.xpath(".//h2//a/@href").get() or "").strip()
            title = _clean(" ".join(block.xpath(".//h2//a//text()").getall()))
            if href and title:
                found = True
                yield urljoin(response.url, href), title, ""
        for item in response.xpath(
            "//div[contains(concat(' ', normalize-space(@class), ' '), ' newsfbh2 ')]"
            "//li[.//h6//a[@href]]"
        ):
            href = (item.xpath(".//h6//a/@href").get() or "").strip()
            title = _clean(" ".join(item.xpath(".//h6//a//text()").getall()))
            if href and title:
                found = True
                yield urljoin(response.url, href), title, ""

        # 3) 新闻/政务栏目列表：ul.slnewsconlist > li（日期在 span，标题在 a）。
        for item in response.xpath("//ul[contains(@class,'slnewsconlist')]/li[.//a[@href]]"):
            href = (item.xpath(".//a[@href][last()]/@href").get() or "").strip()
            title = _clean(" ".join(item.xpath(".//a[last()]//text()").getall()))
            list_date = _clean(item.xpath("./span[1]/text()").get() or "")
            if href and title:
                found = True
                yield urljoin(response.url, href), title, list_date

        if found:
            return

        # 4) 兜底：只接受符合详情 URL 形态的同域链接（如媒体之声聚合页）。
        for anchor in response.xpath("//a[@href]"):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href:
                continue
            absolute = urljoin(response.url, href)
            if not self._is_article_url(absolute):
                continue
            title = _clean(" ".join(anchor.xpath(".//text()").getall()))
            if title:
                yield absolute, title, ""

    def _pagination_requests(self, response, section_url):
        scheme, count = self._pagination_info(response)
        if not scheme or count <= 0:
            return
        total = count
        if total > self.MAX_PAGES_PER_SECTION:
            self._stat("089/truncated_pages", total - self.MAX_PAGES_PER_SECTION)
            self.logger.warning(
                "section %s has %d pages, capped at %d",
                section_url,
                total,
                self.MAX_PAGES_PER_SECTION,
            )
            total = self.MAX_PAGES_PER_SECTION
        base = self._page_base(response.url)
        for index in range(1, total):
            page_url = f"{base}{scheme}_{index}.html"
            canonical = self._canonical(page_url, is_section=True)
            if not canonical:
                continue
            key = self._dedupe_key(canonical)
            if key in self._seen_sections:
                continue
            self._seen_sections.add(key)
            yield scrapy.Request(
                canonical,
                callback=self.parse,
                errback=self.on_error,
                meta={"section_url": section_url, "page": index},
            )

    def _pagination_info(self, response):
        raw = response.text or ""
        match = re.search(
            r"createPageHTML\(\s*(\d+)\s*,\s*\d+\s*,\s*\"([^\"]+)\"", raw
        )
        if match:
            return match.group(2), int(match.group(1))
        match = re.search(r"countPage\s*=\s*(\d+)", raw)
        if not match:
            return "", 0
        scheme = "list" if re.search(r"/list\.html$", response.url) else "index"
        return scheme, int(match.group(1))

    def _page_base(self, url):
        parsed = urlsplit(url)
        path = parsed.path or "/"
        if not path.endswith("/"):
            path = path.rsplit("/", 1)[0] + "/"
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    # ---------------------------------------------------------------- detail
    def parse_detail(self, response):
        try:
            if not self._is_html(response):
                self._stat("089/dropped_non_html")
                self.logger.warning("non-html detail response: %s", response.url)
                return
            title = self._extract_title(response)
            node = self._extract_content_node(response)
            if node is None:
                self._stat("089/dropped_no_content")
                self.logger.warning("no content container: %s", response.url)
                return
            raw_html = _node_html(node)
            content_html = _clean_content_html(raw_html)
            content = html_plain_text(content_html) if content_html else _node_text(node)
            content = _clean(content)
            if not content:
                self._stat("089/dropped_empty_content")
                self.logger.warning("empty content: %s", response.url)
                return
            if len(content) < self.SHORT_CONTENT_LEN:
                self._stat("089/dropped_short_content")
                self.logger.warning(
                    "short content (%d chars): %s", len(content), response.url
                )
                return
            image_source = content_html or raw_html
            images = html_images(image_source, response.url)
            content_md = html_to_markdown(image_source, response.url)
            publish_time = self._extract_date(response)
            if not publish_time:
                publish_time = _normalize_date(response.meta.get("list_date"))
            yield {
                "title": (title or _clean(response.meta.get("list_title")))[:300],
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
        except Exception as exc:  # 单篇失败不计入整站中断
            self._stat("089/parse_detail_failed")
            self.logger.exception("parse_detail failed: %s (%s)", response.url, exc)

    def _extract_title(self, response):
        for xpath in TITLE_NODE_XPATH:
            for node in response.xpath(xpath):
                title = _node_text(node)
                if title:
                    return title
        title = _clean(response.meta.get("list_title"))
        if title:
            return title
        return _first_text(response, ("//title/text()",))

    def _extract_content_node(self, response):
        for xpath in CONTENT_XPATH:
            for node in response.xpath(xpath):
                if _node_text(node):
                    return node
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        raw = (response.text or "")[:15000]
        pattern = (
            r"(?:发布时间|发布日期|成文日期|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?"
            r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)"
        )
        for match in re.finditer(pattern, raw):
            normalized = _normalize_date(match.group(1))
            if normalized:
                return normalized
        if _INTERVIEW_PATH_RE.search(urlparse(response.url).path):
            url_match = re.search(r"/fbh(20\d{2})(\d{2})(\d{2})/", response.url)
            if url_match:
                return f"{url_match.group(1)}-{url_match.group(2)}-{url_match.group(3)}"
        return ""

    def _extract_author(self, response):
        author = _first_text(response, DETAIL_AUTHOR_XPATH)
        if author:
            return author
        for node in response.xpath(
            "//span[contains(concat(' ', normalize-space(@class), ' '), ' fr ')]"
            "[contains(.,'作者')]"
            " | //p[contains(.,'作者')]"
            "[not(ancestor::div[contains(@class,'TRS_UEDITOR')])]"
        ):
            line = _clean(" ".join(node.xpath(".//text()").getall()))
            line = re.split(r"责编", line)[0]
            match = re.search(r"作者\s*[:：]\s*(.*)", line)
            if match:
                candidate = _clean(match.group(1)).strip("：: ")
                if candidate and candidate != "责编":
                    return candidate
        return ""

    # -------------------------------------------------------------- failures
    def on_error(self, failure):
        request = failure.request
        self._stat("089/request_failed")
        self.logger.warning("request failed: %s (%s)", request.url, failure.value)

    # ----------------------------------------------------------------- utils
    def _stat(self, name, count=1):
        with contextlib.suppress(Exception):
            self.crawler.stats.inc_value(name, count)

    def _is_html(self, response):
        content_type = (response.headers.get("Content-Type") or b"").decode(
            "latin-1", "ignore"
        ).lower()
        if not content_type:
            return True
        return any(token in content_type for token in ("html", "xml", "text/plain"))

    def _allowed_host(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        for domain in self.allowed_domains:
            domain = domain.lower()
            if host == domain or host.endswith("." + domain):
                return True
        return False

    def _is_article_url(self, url):
        if not self._allowed_host(url):
            return False
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.search(path) or _INTERVIEW_PATH_RE.search(path))

    def _canonical(self, url, is_section=False):
        if not url:
            return ""
        url = str(url).strip()
        if url.startswith("//"):
            url = "http:" + url
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""
        params = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=False)
            if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
        ]
        path = parsed.path or "/"
        # 同一发布会详情存在 /fbhYYYYMMDD/、/index.html、/index1.html 三种写法，
        # 统一成目录形式，避免重复请求与重复入库。
        if _INTERVIEW_PATH_RE.search(path):
            path = re.sub(r"/index1?\.html$", "/", path)
        if is_section and not path.endswith("/") and not path.endswith(".html"):
            path += "/"
        return urlunsplit((parsed.scheme, parsed.netloc, path, urlencode(params), ""))

    def _dedupe_key(self, url):
        parsed = urlsplit(url)
        return (parsed.netloc.lower(), parsed.path, parsed.query)
