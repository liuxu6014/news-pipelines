"""arxiv.org 独立 XPath 爬虫。

站点：https://arxiv.org
自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown，不继承任何项目级
通用爬虫基类。所有页面解析均使用 ``response.xpath(...)``。

真实结构（2026-12 探测）：
- 栏目列表：``https://arxiv.org/list/<category>/recent``，条目位于
  ``//dl[@id='articles']``，每个 ``dt`` 含 ``/abs/<id>`` 与 ``/html/<id>vN`` 链接，
  ``dd`` 含标题与作者。分页为 ``?skip=N&show=50``，``//div[@class='paging']``
  给出 ``Total of N entries``。
- 摘要页：``/abs/<id>`` 的 ``meta[name=citation_title|citation_date|citation_author]``
  与 ``div.authors``、``blockquote.abstract``、``div.dateline``。
- 全文页：``/html/<id>vN`` 的 ``article.ltx_document``，正文为
  ``div.ltx_abstract`` 及其后的 ``section``；图片使用 ``<img>`` 或
  ``<object type="image/svg+xml" data="...">``。

对没有 HTML 全文的论文，正文只能退回摘要（arXiv 仅提供 PDF 全文），会记入
``abstract_only`` 统计，不编造正文。

类属性只保留项目发现逻辑会读取的字段以及真实被本文件消费的配置。
"""
import re
from datetime import datetime
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_EN_DATE_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{4})")
_ARXIV_ID_RE = re.compile(r"/abs/(.+)$")
_ARXIV_VERSION_RE = re.compile(r"v\d+$")
_TOTAL_RE = re.compile(r"Total of\s+(\d+)\s+entries")
_IMAGE_EXT_RE = re.compile(r"\.(svg|png|jpe?g|gif|webp)(?:\?|#|$)", re.I)
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

# 列表页：dl#articles 下的 dt（含 /abs/ 链接）与紧随其后的 dd 元数据。
LIST_ITEM_XPATH = "//dl[@id='articles']/dt[a[contains(@href,'/abs/')]]"
LIST_ITEM_FALLBACK_XPATH = "//dt[a[contains(@href,'/abs/')]]"
LIST_ABS_LINK_XPATH = "./a[contains(@href,'/abs/')]/@href"
LIST_HTML_LINK_XPATH = "./a[contains(@href,'/html/')]/@href"
LIST_TITLE_XPATH = (
    ".//div[contains(@class,'list-title')]//text()"
    "[not(ancestor::span[contains(@class,'descriptor')])]"
)
LIST_AUTHOR_XPATH = ".//div[contains(@class,'list-authors')]//a/text()"
PAGING_XPATH = "//div[contains(@class,'paging')]"

# 摘要页。
ABS_TITLE_XPATH = "//meta[@name='citation_title']/@content"
ABS_TITLE_FALLBACK_XPATH = (
    "//h1[contains(@class,'title')]//text()"
    "[not(ancestor::span[contains(@class,'descriptor')])]"
)
ABS_AUTHOR_XPATH = "//div[contains(@class,'authors')]//a/text()"
ABS_AUTHOR_META_XPATH = "//meta[@name='citation_author']/@content"
ABS_DATE_XPATH = "//meta[@name='citation_date']/@content"
ABS_DATELINE_XPATH = "//div[contains(@class,'dateline')]//text()"
ABS_HTML_LINK_XPATH = "//a[contains(@href,'/html/')]/@href"
ABS_ABSTRACT_XPATH = "//blockquote[contains(@class,'abstract')]"

# HTML 全文页。
FULLTEXT_ARTICLE_XPATH = "//article[contains(@class,'ltx_document')]"
FULLTEXT_ABSTRACT_XPATH = ".//div[contains(@class,'ltx_abstract')]"
FULLTEXT_SKIP_SIBLING_FILTER = (
    "[not(contains(@class,'ltx_bibliography'))"
    " and not(contains(@class,'ltx_rdf'))"
    " and not(contains(@class,'ltx_pagination'))"
    " and not(contains(@class,'ltx_authors'))"
    " and not(contains(@class,'ltx_note'))]"
)
FULLTEXT_SKIP_CLASSES = (
    "ltx_bibliography",
    "ltx_rdf",
    "ltx_pagination",
)
JUNK_CLASSES = ("ltx_ERROR",)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _first_value(values):
    for value in values:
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


def _normalize_en_date(value):
    text = _clean(value)
    match = _EN_DATE_RE.search(text)
    if not match:
        return ""
    day = int(match.group(1))
    month = _MONTHS.get(match.group(2)[:3].lower())
    year = int(match.group(3))
    if not month:
        return ""
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _clean_fragment(fragment):
    """删除 LaTeX 渲染错误、脚本、导航等非正文节点，返回 HTML 片段。"""
    if not fragment:
        return ""
    try:
        doc = lxml_html.fromstring(f"<div data-arxiv-wrap='1'>{fragment}</div>")
    except (etree.ParserError, ValueError):
        return ""
    for cls in JUNK_CLASSES:
        for node in doc.xpath(f".//*[contains(@class,'{cls}')]"):
            node.drop_tree()
    for node in doc.xpath(".//p[not(normalize-space())]"):
        node.drop_tree()
    for cls in FULLTEXT_SKIP_CLASSES:
        for node in doc.xpath(f".//*[contains(@class,'{cls}')]"):
            node.drop_tree()
    for node in doc.xpath(".//annotation | .//script | .//style | .//noscript"):
        node.drop_tree()
    etree.strip_elements(
        doc, "nav", "header", "footer", "aside", "iframe", "form", with_tail=False
    )
    return etree.tostring(doc, encoding="unicode")


def _fragment_text(fragment):
    if not fragment:
        return ""
    try:
        doc = lxml_html.fromstring(fragment)
    except (etree.ParserError, ValueError):
        return ""
    return _clean(" ".join(doc.itertext()))


def _fragment_images(fragment, base_url):
    """收集 <img>（含懒加载属性）与 <object data="..."> 中的图片绝对地址。"""
    if not fragment:
        return []
    images = list(html_images(fragment, base_url))
    try:
        doc = lxml_html.fromstring(fragment)
    except (etree.ParserError, ValueError):
        return images
    for node in doc.xpath(".//object[@data]"):
        kind = (node.get("type") or "").lower()
        data = (node.get("data") or "").strip()
        if not data:
            continue
        if "image" not in kind and not _IMAGE_EXT_RE.search(data):
            continue
        url = urljoin(base_url or "", data)
        if url and url not in images:
            images.append(url)
    return images


_SYNCED_SECTION_URLS = [
    'https://arxiv.org/archive/astro-ph',
    'https://arxiv.org/archive/cond-mat',
    'https://arxiv.org/archive/nlin',
    'https://arxiv.org/archive/nucl-ex',
    'https://arxiv.org/archive/nucl-th',
    'https://arxiv.org/archive/physics',
    'https://arxiv.org/archive/quant-ph',
    'https://arxiv.org/archive/math',
    'https://arxiv.org/archive/stat',
    'https://arxiv.org/archive/econ',
    'https://arxiv.org/list/cs/recent',
    'https://arxiv.org/list/math/recent',
    'https://arxiv.org/list/physics/recent',
    'https://arxiv.org/list/astro-ph/recent',
    'https://arxiv.org/list/cond-mat/recent',
    'https://arxiv.org/list/gr-qc/recent',
    'https://arxiv.org/list/hep-ex/recent',
    'https://arxiv.org/list/hep-lat/recent',
    'https://arxiv.org/list/hep-ph/recent',
    'https://arxiv.org/list/hep-th/recent',
    'https://arxiv.org/list/math-ph/recent',
    'https://arxiv.org/list/nlin/recent',
    'https://arxiv.org/list/nucl-ex/recent',
    'https://arxiv.org/list/nucl-th/recent',
    'https://arxiv.org/list/quant-ph/recent',
    'https://arxiv.org/list/q-bio/recent',
    'https://arxiv.org/list/q-fin/recent',
    'https://arxiv.org/list/stat/recent',
    'https://arxiv.org/list/eess/recent',
    'https://arxiv.org/list/econ/recent',
    'https://arxiv.org/list/cs.RO/recent',
    'https://arxiv.org/list/cs.NE/recent',
    'https://arxiv.org/list/cs.MA/recent',
    'https://arxiv.org/list/cs.IR/recent',
    'https://arxiv.org/list/cs.SI/recent',
    'https://arxiv.org/list/cs.CY/recent',
    'https://arxiv.org/list/cs.SE/recent',
    'https://arxiv.org/list/stat.ML/recent',
    'https://arxiv.org/list/eess.AS/recent',
    'https://arxiv.org/list/eess.IV/recent',
    'https://arxiv.org/list/eess.SP/recent',
    'https://arxiv.org/list/eess.SY/recent',
    'https://arxiv.org/list/cs.DB/recent',
    'https://arxiv.org/list/cs.DC/recent',
    'https://arxiv.org/list/cs.DS/recent',
    'https://arxiv.org/list/cs.HC/recent',
    'https://arxiv.org/list/cs.NI/recent',
    'https://arxiv.org/list/cs.CR/recent',
    'https://arxiv.org/list/cs.PL/recent',
    'https://arxiv.org/list/cs.OS/recent',
]

class XPathArxivOrgSpider(scrapy.Spider):
    name = '124_arxiv_org'
    site_id = 'arxiv.org'
    site_name = 'arXiv'
    site_type = 'smart'
    language = 'en'
    source_title = 'arxiv.org'
    source_name = 'arxiv.org'
    source_category = '智能化'
    source_site = 'https://arxiv.org'
    allowed_domains = ['arxiv.org']
    entry_url = 'https://arxiv.org'
    section_urls = [
        'https://arxiv.org/list/cs.AI/recent',
        'https://arxiv.org/list/cs.LG/recent',
        'https://arxiv.org/list/cs.CL/recent',
        'https://arxiv.org/list/cs.CV/recent',
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['arxiv.org', '*.arxiv.org'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
        "DOWNLOAD_DELAY": 1.0,
        "DOWNLOAD_TIMEOUT": 30,
        "RETRY_TIMES": 3,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
    }

    # 每栏目分页安全上限；超过时记入 stats，不静默截断。
    max_pages_per_section = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url in self.start_urls:
            self._seen_lists.add(self._list_key(url))
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self._on_list_error,
                dont_filter=True,
                meta={"page": 0, "section": self._section_key(url)},
            )

    def parse(self, response):
        try:
            yield from self._parse_list(response)
        except Exception:
            self._stat("list_errors")
            self.logger.exception("列表页解析失败: %s", response.url)

    def _parse_list(self, response):
        self._stat("list_pages")
        page = int(response.meta.get("page", 0) or 0)
        section = response.meta.get("section") or self._section_key(response.url)

        items = response.xpath(LIST_ITEM_XPATH)
        if not items:
            items = response.xpath(LIST_ITEM_FALLBACK_XPATH)
        for dt in items:
            href = _first_value(dt.xpath(LIST_ABS_LINK_XPATH).getall())
            if not href:
                continue
            canonical, arxiv_id = self._canonical_abs(urljoin(response.url, href))
            if not arxiv_id or arxiv_id in self._seen_articles:
                continue
            self._seen_articles.add(arxiv_id)
            self._stat("articles_seen")
            dd = dt.xpath("./following-sibling::dd[1]")
            title = ""
            authors = ""
            if dd:
                title = _clean(" ".join(dd[0].xpath(LIST_TITLE_XPATH).getall()))
                authors = ", ".join(
                    _clean(name)
                    for name in dd[0].xpath(LIST_AUTHOR_XPATH).getall()
                    if _clean(name)
                )
            html_href = _first_value(dt.xpath(LIST_HTML_LINK_XPATH).getall())
            yield scrapy.Request(
                canonical,
                callback=self.parse_detail,
                errback=self._on_detail_error,
                meta={
                    "list_title": title,
                    "list_authors": authors,
                    "html_url": urljoin(response.url, html_href) if html_href else "",
                    "page": page,
                    "section": section,
                },
            )

        yield from self._next_page_requests(response, page, section)

    def _next_page_requests(self, response, page, section):
        total = self._total_entries(response)
        skip, show = self._skip_show(response.url)
        next_skip = skip + show
        if total is not None and next_skip >= total:
            return
        if page + 1 >= self.max_pages_per_section:
            self._stat("truncated_sections")
            if total is not None:
                remaining = max(0, -(-(total - next_skip) // show))
                self._stat("truncated_pages", remaining)
            self.logger.warning(
                "栏目分页达到上限 %s 页，剩余页未抓取: %s",
                self.max_pages_per_section,
                response.url,
            )
            return
        next_url = self._with_skip(response.url, next_skip, show)
        key = self._list_key(next_url)
        if key in self._seen_lists:
            return
        self._seen_lists.add(key)
        yield scrapy.Request(
            next_url,
            callback=self.parse,
            errback=self._on_list_error,
            dont_filter=True,
            meta={"page": page + 1, "section": section},
        )

    def parse_detail(self, response):
        try:
            meta = self._extract_abs_meta(response)
            html_url = meta.get("html_url") or ""
            if not html_url:
                item = self._abstract_item(meta)
                if item:
                    yield item
                return
            yield scrapy.Request(
                html_url,
                callback=self.parse_fulltext,
                errback=self._on_fulltext_error,
                dont_filter=True,
                meta={"abs_meta": meta},
            )
        except Exception:
            self._stat("detail_errors")
            self.logger.exception("摘要页解析失败: %s", response.url)

    def _extract_abs_meta(self, response):
        canonical, arxiv_id = self._canonical_abs(response.url)
        url = canonical or response.url
        title = _first_value(response.xpath(ABS_TITLE_XPATH).getall())
        if not title:
            title = _clean(" ".join(response.xpath(ABS_TITLE_FALLBACK_XPATH).getall()))
        if not title:
            title = _clean(response.meta.get("list_title"))
        author = ", ".join(
            _clean(name)
            for name in response.xpath(ABS_AUTHOR_XPATH).getall()
            if _clean(name)
        )
        if not author:
            author = ", ".join(
                _clean(name)
                for name in response.xpath(ABS_AUTHOR_META_XPATH).getall()
                if _clean(name)
            )
        if not author:
            author = _clean(response.meta.get("list_authors"))
        publish_time = _first_value(
            _normalize_date(value) for value in response.xpath(ABS_DATE_XPATH).getall()
        )
        if not publish_time:
            publish_time = _normalize_en_date(
                " ".join(response.xpath(ABS_DATELINE_XPATH).getall())
            )
        abstract_nodes = response.xpath(ABS_ABSTRACT_XPATH)
        abstract_html = ""
        abstract_text = ""
        if abstract_nodes:
            abstract_html = abstract_nodes[0].get() or ""
            abstract_text = re.sub(
                r"^Abstract\s*[:：]\s*", "", _node_text(abstract_nodes[0]), flags=re.I
            )
        html_url = _clean(response.meta.get("html_url"))
        if not html_url:
            html_url = _first_value(response.xpath(ABS_HTML_LINK_XPATH).getall())
        if html_url:
            html_url = urljoin(response.url, html_url)
        elif arxiv_id:
            html_url = f"https://arxiv.org/html/{arxiv_id}"
        return {
            "url": url,
            "arxiv_id": arxiv_id,
            "title": title,
            "author": author,
            "publish_time": publish_time,
            "abstract_html": abstract_html,
            "abstract_text": abstract_text,
            "html_url": html_url,
        }

    def parse_fulltext(self, response):
        abs_meta = response.meta.get("abs_meta") or {}
        try:
            fragment = self._article_fragment(response)
            cleaned = _clean_fragment(fragment)
            text = _fragment_text(cleaned)
            if len(text) < 80 or not cleaned:
                self._stat("short_fulltext")
                item = self._abstract_item(abs_meta)
                if item:
                    yield item
                return
            markdown = html_to_markdown(cleaned, response.url)
            if not markdown.strip():
                self._stat("short_fulltext")
                item = self._abstract_item(abs_meta)
                if item:
                    yield item
                return
            images = _fragment_images(cleaned, response.url)
            yield self._make_item(abs_meta, text, markdown, images)
        except Exception:
            self._stat("fulltext_errors")
            self.logger.exception("全文页解析失败: %s", response.url)
            item = self._abstract_item(abs_meta)
            if item:
                yield item

    def _article_fragment(self, response):
        articles = response.xpath(FULLTEXT_ARTICLE_XPATH)
        if articles:
            article = articles[0]
            abstract_nodes = article.xpath(FULLTEXT_ABSTRACT_XPATH)
            if abstract_nodes:
                nodes = [abstract_nodes[0]]
                nodes.extend(
                    abstract_nodes[0].xpath(
                        f"./following-sibling::*{FULLTEXT_SKIP_SIBLING_FILTER}"
                    )
                )
                return "".join(node.get() or "" for node in nodes)
            blocks = article.xpath(
                "./div[not(contains(@class,'ltx_authors'))]"
                " | ./section"
                " | ./figure"
            )
            return "".join(node.get() or "" for node in blocks)
        abstract_nodes = response.xpath(
            "//blockquote[contains(@class,'abstract')]"
            " | //div[contains(@class,'ltx_abstract')]"
        )
        return "".join(node.get() or "" for node in abstract_nodes)

    def _make_item(self, meta, content, content_md, images):
        url = meta.get("url") or ""
        return {
            "title": _clean(meta.get("title"))[:300],
            "url": url,
            "content": content,
            "content_md": content_md,
            "summary": content[:400],
            "images": images,
            "image_url": images[0] if images else "",
            "publish_time": meta.get("publish_time") or "",
            "author": meta.get("author") or "",
            "source": self.source_name,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": (urlparse(url).hostname or "").lower().removeprefix("www."),
        }

    def _abstract_item(self, meta):
        abstract = _clean(meta.get("abstract_text"))
        if len(abstract) < 20:
            self._stat("dropped_short")
            self.logger.warning("正文与摘要均过短，丢弃: %s", meta.get("url"))
            return None
        self._stat("abstract_only")
        url = meta.get("url") or ""
        markdown = html_to_markdown(meta.get("abstract_html") or "", url)
        return self._make_item(meta, abstract, markdown, [])

    def _total_entries(self, response):
        texts = response.xpath(f"{PAGING_XPATH}[1]//text()").getall()
        match = _TOTAL_RE.search(" ".join(texts))
        return int(match.group(1)) if match else None

    @staticmethod
    def _skip_show(url):
        query = parse_qs(urlparse(url).query)
        try:
            skip = int(query.get("skip", ["0"])[0] or 0)
        except (TypeError, ValueError):
            skip = 0
        try:
            show = int(query.get("show", ["50"])[0] or 50)
        except (TypeError, ValueError):
            show = 50
        return skip, show

    @staticmethod
    def _with_skip(url, skip, show):
        parsed = urlparse(url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["skip"] = str(skip)
        query["show"] = str(show)
        return urlunparse(
            (parsed.scheme or "https", parsed.netloc or "arxiv.org", parsed.path, "", urlencode(query), "")
        )

    @staticmethod
    def _list_key(url):
        parsed = urlparse(url)
        path = re.sub(r"/{2,}", "/", parsed.path).rstrip("/")
        query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k in ("skip", "show")]
        return urlunparse(("", parsed.netloc.lower(), path, "", urlencode(query), ""))

    @staticmethod
    def _section_key(url):
        return urlparse(url).path.rstrip("/")

    @staticmethod
    def _canonical_abs(url):
        if not url:
            return "", ""
        path = urlparse(url).path
        match = _ARXIV_ID_RE.search(path)
        if not match:
            return "", ""
        arxiv_id = _ARXIV_VERSION_RE.sub("", match.group(1).strip("/"))
        if not arxiv_id:
            return "", ""
        return f"https://arxiv.org/abs/{arxiv_id}", arxiv_id.lower()

    def _on_list_error(self, failure):
        self._stat("list_errors")
        self.logger.warning("列表页请求失败: %s (%s)", failure.request.url, failure.value)

    def _on_detail_error(self, failure):
        self._stat("detail_errors")
        self.logger.warning("摘要页请求失败: %s (%s)", failure.request.url, failure.value)

    def _on_fulltext_error(self, failure):
        self._stat("fulltext_errors")
        meta = (failure.request.meta or {}).get("abs_meta") or {}
        self.logger.warning("全文页请求失败: %s (%s)", failure.request.url, failure.value)
        item = self._abstract_item(meta)
        if item:
            yield item

    def _stat(self, key, value=1):
        crawler = getattr(self, "crawler", None)
        stats = getattr(crawler, "stats", None)
        if stats is not None:
            stats.inc_value(f"124_arxiv_org/{key}", value)
