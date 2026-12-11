"""'重庆市国有资产监督管理委员会'（'政策机构'）独立 XPath 爬虫。

站点：'https://gzw.cq.gov.cn/'
本脚本自包含全部抓取/解析逻辑，只依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` /
``selector.xpath(...)`` 完成，不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测）：

* 列表页：普通栏目为 ``div.page-list > ul.tab-item > li``；政务公开类栏目为
  ``ul.zsj-fr-main > li``。每项 ``li > a[@href]`` 指向 ``.../YYYYMM/tYYYYMMDD_NNNNNNN.html``，
  日期在 ``li > span``。
* 分页是静态 ``index_1.html`` / ``index_2.html`` ...，总页数写在页面脚本
  ``createPage(N, current, "index", "html")`` 中；第 0 页是栏目目录本身
  （``/xxx/``），末页为 ``index_{N-1}.html``。
* 详情页统一模板：标题 ``meta[name=ArticleTitle]``（或 ``div.zwxl-title p.tit``），
  正文 ``div.zwxl-article > div.trs_editor_view``，时间 ``meta[name=PubDate]``，
  作者/来源 ``meta[name=Author]`` / ``meta[name=ContentSource]``。
* 附件有两种形态：``var hasFJ='<a href=...>'`` 与静态
  ``onclick="downloadFj('文件名','./W020....pdf')"``，均作为正文补充输出。
"""

import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from scrapy import Selector

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_ZW_RE = re.compile("[​‌‍﻿⁠]")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share", "_")

_BASE_URL = "https://gzw.cq.gov.cn"
_BASE_HOST = "gzw.cq.gov.cn"

# 实测自首页与政务公开导航枚举出的新闻/公告/动态/政策/要闻类栏目（均返回 200）。
# 导航落地页、领导信息、机构职能、办事服务、专题广告不计入。
_SECTION_URLS = [
    f"{_BASE_URL}/sy_191/tt/",                        # 头条
    f"{_BASE_URL}/sy_191/bmdt/",                      # 部门动态
    f"{_BASE_URL}/tzgg_191/",                         # 通知公告
    f"{_BASE_URL}/gqdj/",                             # 国企资讯
    f"{_BASE_URL}/gqzp/",                             # 国企招聘
    f"{_BASE_URL}/zwgk_191/fdzdgknr/zcwj/zcwj/",      # 政策文件
    f"{_BASE_URL}/zwgk_191/fdzdgknr/zcjdhy/zcjd/",    # 政策解读
    f"{_BASE_URL}/zwgk_191/fdzdgknr/zhsw/czyjs/",     # 预决算管理
    f"{_BASE_URL}/zwgk_191/fzzfjsndbg/",              # 法治政府建设年度报告
]

# 站点文章路径唯一形态：/YYYYMM/tYYYYMMDD_NNNNNNN.html
_ARTICLE_RE = re.compile(r"/t20\d{6}_\d+\.s?html?$", re.I)
# 实测分页脚本：createPage(34, 0, "index", "html")
_COUNT_PAGE_RE = re.compile(r"createPage\(\s*(\d+)\s*,")
_INDEX_PAGE_RE = re.compile(r"index(?:_(\d+))?\.s?html?$", re.I)

# ---- 列表页：站点真实列表容器 ----
LIST_ITEM_XPATHS = (
    "//div[contains(@class,'page-list')]//ul[contains(@class,'tab-item')]/li",
    "//ul[contains(@class,'zsj-fr-main')]/li",
)
LIST_DATE_XPATHS = (
    "./span/text()",
    "./span[contains(@class,'date')]/text()",
)

# ---- 详情页：站点真实模板 ----
DETAIL_TITLE_XPATH = ("//meta[@name='ArticleTitle']/@content",)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'zwxl-article')]//div[contains(@class,'trs_editor_view')]",
    "//div[contains(@class,'zwxl-article')]",
)
DETAIL_DATE_XPATH = ("//meta[@name='PubDate']/@content",)
# 站点在 meta Author 中给出作者/撰稿部门；为空时不做来源替代，author 输出空串。
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)
DETAIL_SOURCE_XPATH = ("//meta[@name='ContentSource']/@content",)

# 正文容器内需要剔除的模板/分享/附件/评论节点。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//form",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//header",
    ".//div[@id='a1']",
    ".//div[@id='div_div']",
    ".//div[contains(@class,'bdsharebuttonbox')]",
    ".//canvas",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'comment')]",
)

# 正文内以这些词开头的段落属于“相关阅读/推荐位”，整体丢弃。
_NOISE_STARTS = ("相关阅读", "相关新闻", "相关链接", "推荐阅读", "延伸阅读")

# 按叶子块级节点分段，避免正文被压平成一行。
_BLOCK_XPATH = (
    ".//*[self::p or self::div or self::li or self::tr or self::h1 or self::h2 "
    "or self::h3 or self::h4 or self::h5 or self::h6]"
    "[not(descendant::p) and not(descendant::div) and not(descendant::li) "
    "and not(descendant::tr) and not(descendant::h1) and not(descendant::h2) "
    "and not(descendant::h3) and not(descendant::h4) and not(descendant::h5) "
    "and not(descendant::h6)]"
)


def _clean(value):
    text = str(value or "").replace(" ", " ")
    return _SPACE_RE.sub(" ", _ZW_RE.sub("", text)).strip()


def _text_of(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean("".join(parts))


def _block_text(node):
    """按块级节点提取正文纯文本，保留段落换行。"""
    if node is None:
        return ""
    lines = []
    for block in node.xpath(_BLOCK_XPATH):
        text = _text_of(block)
        if text:
            lines.append(text)
    if not lines:
        return _text_of(node)
    return "\n".join(lines)


def _first_text(response, xpaths):
    for xpath in xpaths:
        for value in response.xpath(xpath).getall():
            text = _clean(value)
            if text:
                return text
    return ""


def _sanitize_author(value):
    text = _clean(value)
    if not text:
        return ""
    if _DATE_RE.search(text):
        return ""
    if any(marker in text for marker in ("来源", "编辑", "责任编辑", "发布时间", "时间")):
        return ""
    if len(text) > 40:
        return ""
    if not re.search(r"[一-鿿A-Za-z]", text):
        return ""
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


def _drop_boilerplate(node):
    """删除正文容器内的模板/分享/附件/评论节点，返回同一节点。"""
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    for block in node.xpath(".//p | .//div"):
        text = _clean("".join(block.xpath("./text()").getall()))
        if text and text.startswith(_NOISE_STARTS):
            root = getattr(block, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    for comment in list(node.xpath(".//comment()")):
        root = getattr(comment, "root", None)
        if root is None:
            continue
        parent = root.getparent()
        if parent is not None:
            with contextlib.suppress(AttributeError, AssertionError, ValueError):
                parent.remove(root)
    return node


_SYNCED_SECTION_URLS = [
    'http://gzw.cq.gov.cn/zwgk_191/',
    'http://gzw.cq.gov.cn/hdjl_191/',
    'http://gzw.cq.gov.cn/gqdj/',
    'http://gzw.cq.gov.cn/sy_191/bmdt/',
    'http://gzw.cq.gov.cn/tzgg_191/',
    'http://gzw.cq.gov.cn/zwgk_191/fdzdgknr/',
    'http://gzw.cq.gov.cn/hdjl_191/gkxx/',
    'http://gzw.cq.gov.cn/hdjl_191/gkxx/wyxx/',
    'http://gzw.cq.gov.cn/sy_191/tt/',
    'https://gzw.cq.gov.cn/sy_191/jdtp/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/zcwj/qtwj/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/zczxwdk/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/gzjghgqgg/ghfz/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/gzjghgqgg/cwjd/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/gzjghgqgg/khyxc/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/gzjghgqgg/jdjc/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/gzjghgqgg/shzr/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/gzjghgqgg/kjcx/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/gzjghgqgg/pxpy/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/zhsw/zfcg/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/zhsw/ddbf/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/jytabljg/rdjyfw/',
    'https://gzw.cq.gov.cn/zwgk_191/fdzdgknr/jytabljg/zxtafw/',
    'https://gzw.cq.gov.cn/zwgk_191/zfxxgknb/',
    'https://gzw.cq.gov.cn/zwgk_191/zfwzgznb/',
    'https://gzw.cq.gov.cn/ztzl/wzqh/',
    'https://gzw.cq.gov.cn/ztzl/xx20djsgzxtzxd/',
    'https://gzw.cq.gov.cn/ztzl/bxgd/',
    'https://gzw.cq.gov.cn/ztzl/djxxjy/',
]

class XPathGzwCqGovCnSpider(scrapy.Spider):
    name = '109_gzw_cq_gov_cn'
    site_id = 'gzw.cq.gov.cn'
    site_name = '重庆市国有资产监督管理委员会'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '重庆市国有资产监督管理委员会'
    source_name = '重庆市国有资产监督管理委员会'
    source_category = '政策机构'
    source_site = 'https://gzw.cq.gov.cn/'
    allowed_domains = ['gzw.cq.gov.cn']
    entry_url = 'https://gzw.cq.gov.cn/'
    section_urls = _SECTION_URLS
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['cq.gov.cn', '*.cq.gov.cn'],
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

    # 单栏目分页安全上限；超限时记录截断，不使用全局 URL 预算。
    max_pages_per_column = 200
    min_content_length = 80

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_lists = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        # 栏目入口固定且数量有限：dont_filter 避免 resume 时被旧 JOBDIR 过滤掉。
        for url in self.section_urls:
            normalized = self._normalize_url(url)
            if not normalized or normalized in self._seen_lists:
                continue
            self._seen_lists.add(normalized)
            yield scrapy.Request(
                normalized,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"section": normalized},
            )

    def errback(self, failure):
        self._stat_inc("gzw_cq_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("gzw_cq_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        parsed = 0
        seen_hrefs = set()
        for item_xpath in LIST_ITEM_XPATHS:
            for li in response.xpath(item_xpath):
                item = self._item_from_li(li)
                if item is None:
                    continue
                href, title, list_date = item
                key = (href, title)
                if key in seen_hrefs:
                    continue
                seen_hrefs.add(key)
                request = self._article_request(response, href, title, list_date)
                if request is not None:
                    parsed += 1
                    yield request

        if parsed == 0:
            self._stat_inc("gzw_cq_list_pages_without_items")
            self.logger.warning("no list items parsed: %s", response.url)

        next_url = self._next_page_url(response)
        if next_url and next_url not in self._seen_lists:
            self._seen_lists.add(next_url)
            yield scrapy.Request(
                next_url,
                callback=self.parse,
                errback=self.errback,
                dont_filter=True,
                meta={"section": response.meta.get("section", "")},
            )

    def _item_from_li(self, li):
        """在一个列表项内选择真实文章锚点，返回 (href, title, list_date)。"""
        chosen = None
        for anchor in li.xpath(".//a[@href]"):
            href = (anchor.xpath("@href").get() or "").strip()
            if not href or not _ARTICLE_RE.search(href.split("?")[0].split("#")[0]):
                continue
            title = _clean(anchor.xpath("@title").get()) or _clean(
                "".join(anchor.xpath(".//text()").getall())
            )
            if chosen is None:
                chosen = (href, title)
            if title:
                chosen = (href, title)
                break
        if chosen is None:
            return None
        href, title = chosen
        if not title:
            title = _clean("".join(li.xpath(".//text()").getall()))
        list_date = ""
        for xpath in LIST_DATE_XPATHS:
            list_date = _clean(li.xpath(xpath).get())
            if list_date:
                break
        return href, title, list_date

    def _article_request(self, response, href, title, list_date):
        url = self._normalize_url(urljoin(response.url, href))
        if not url or not self._is_same_site(url):
            self._stat_inc("gzw_cq_non_site_links")
            return None
        if not self._is_article(url):
            self._stat_inc("gzw_cq_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("gzw_cq_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            meta={"list_title": title, "list_date": list_date},
        )

    # ---- 分页：栏目目录为第 0 页，后续为 index_1.html ... index_{N-1}.html ----
    def _next_page_url(self, response):
        match = _COUNT_PAGE_RE.search(response.text or "")
        if not match:
            return ""
        try:
            count_page = int(match.group(1))
        except ValueError:
            return ""
        if count_page <= 1:
            return ""

        path = urlparse(response.url).path or "/"
        page_match = _INDEX_PAGE_RE.search(path)
        if page_match is None and not path.endswith("/"):
            return ""
        current = int(page_match.group(1) or 0) if page_match else 0
        next_page = current + 1
        if next_page >= count_page:
            return ""
        if next_page >= self.max_pages_per_column:
            truncated = max(0, count_page - self.max_pages_per_column)
            self._stat_inc("gzw_cq_column_pages_truncated", truncated or 1)
            self.logger.warning(
                "column page cap reached (%s) at %s", self.max_pages_per_column, response.url
            )
            return ""

        dir_path = path if path.endswith("/") else path.rsplit("/", 1)[0] + "/"
        return urlunparse(
            ("https", _BASE_HOST, f"{dir_path}index_{next_page}.html", "", "", "")
        )

    # ---- 详情页 ----
    def parse_detail(self, response):
        try:
            content_type = (response.headers.get("Content-Type") or b"").decode(
                "latin1"
            ).lower()
            if content_type and "html" not in content_type and "xml" not in content_type:
                self._stat_inc("gzw_cq_non_html_detail")
                self.logger.warning(
                    "skip non-HTML detail (%s): %s", content_type, response.url
                )
                return

            title = _first_text(response, DETAIL_TITLE_XPATH)
            if not title:
                title = _clean(
                    "".join(
                        response.xpath(
                            "//div[contains(@class,'zwxl-title')]//p[contains(@class,'tit')]//text()"
                        ).getall()
                    )
                )
            if not title:
                title = _clean("".join(response.xpath("//h1//text()").getall()))
            if not title:
                title = _clean(response.meta.get("list_title"))
            if not title:
                self._stat_inc("gzw_cq_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node, content = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("gzw_cq_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            attachments = self._extract_attachments(response)
            if attachments:
                content = "\n".join(
                    [content, "附件："]
                    + [f"{name} {url}" for name, url in attachments]
                )
                md_lines = "\n".join(f"- [{name}]({url})" for name, url in attachments)
                content_md = f"{content_md}\n\n附件：\n{md_lines}".strip()

            if len(content) < self.min_content_length:
                self._stat_inc("gzw_cq_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return

            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = _sanitize_author(_first_text(response, DETAIL_AUTHOR_XPATH))
            source = _first_text(response, DETAIL_SOURCE_XPATH) or self.source_name
            host = (urlparse(response.url).hostname or "").lower().removeprefix("www.")

            yield {
                "title": title[:300],
                "url": self._normalize_url(response.url) or response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": source,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": host,
            }
        except Exception:
            self._stat_inc("gzw_cq_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“候选容器取最长文本”的猜测。"""
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                text = _block_text(node)
                if text:
                    return node, text
        return None, ""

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

    def _extract_attachments(self, response):
        """解析站点两种附件形态，返回 [(文件名, 绝对 URL)]。"""
        attachments = []
        seen = set()
        raw = response.text or ""

        # 形态一：var hasFJ='<a href="./P020....pdf">文件名</a>';
        match = re.search(r"var\s+hasFJ\s*=\s*'(.*?)';", raw, re.S)
        if match:
            for anchor in Selector(text=match.group(1)).xpath("//a[@href]"):
                name = _clean("".join(anchor.xpath(".//text()").getall()))
                href = (anchor.xpath("@href").get() or "").strip()
                self._add_attachment(attachments, seen, name, href, response.url)

        # 形态二：onclick="downloadFj('文件名','./W020....pdf')"
        for item in re.finditer(
            r"downloadFj\(\s*'([^']*)'\s*,\s*'([^']*)'\s*\)", raw
        ):
            name = _clean(item.group(1))
            href = item.group(2).strip()
            self._add_attachment(attachments, seen, name, href, response.url)

        return attachments

    def _add_attachment(self, attachments, seen, name, href, base_url):
        if not href:
            return
        url = self._normalize_url(urljoin(base_url, href))
        if not url:
            return
        path = urlparse(url).path
        if not _BINARY_EXT.search(path):
            return
        if url in seen:
            return
        seen.add(url)
        attachments.append((name or path.rsplit("/", 1)[-1], url))

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        stats = getattr(getattr(self, "crawler", None), "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(urljoin(self.entry_url, url))
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        scheme = "https" if host == _BASE_HOST or host.endswith("." + _BASE_HOST) else parsed.scheme
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith(_TRACKING_PREFIXES)
        ]
        path = parsed.path or "/"
        if path != "/":
            last = path.rsplit("/", 1)[-1]
            path = path.rstrip("/") if "." in last else path.rstrip("/") + "/"
        return urlunparse((scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))

    def _is_same_site(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain or host.endswith("." + domain)
            for domain in self.allowed_domains
        )

    def _is_article(self, url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_RE.search(path))
