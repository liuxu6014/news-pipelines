"""'退役军人事务部'（'政策机构'）独立 XPath 爬虫。

站点：'https://www.mva.gov.cn/'
本脚本自包含全部抓取/解析逻辑，只依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成，
不使用 CSS 选择器。

已按站点真实结构校准（2026-12 实测）：

* 栏目列表页统一模板：``div.public_list_team > ul > li``，每项
  ``li > a[@href][@title]`` + ``li > span``（日期）；政策规章栏目为
  ``div.lzyj_list > ul > li``（class 在外层 div 上，不是 ul）。
* 分页为 ``index.html`` / ``index_1.html`` / ... 静态页，总页数写在页面脚本
  ``var countPage = N;`` 中（第 0 页是 ``index.html``，末页为
  ``index_{countPage-1}.html``）。
* 文章 URL 形态统一为 ``.../YYYYMM/tYYYYMMDD_NNNNNNN.html``。
* 详情页统一模板：标题 ``div.details_page > h2``（或 ``meta[name=ArticleTitle]``），
  正文容器 ``div#div_zhengwen``，时间 ``meta[name=PubDate]`` /
  ``div.article-info`` 的“时间：YYYY年MM月DD日 HH:MM”，来源
  ``meta[name=ContentSource]`` / “来源：xxx”。
* 站点文章页没有独立作者字段（实测 meta 无 Author，article-info 只有“时间/来源”）；
  仅当来源行显式带“作者 xxx”时提取，否则 author 输出空字符串，不编造。
* 少数通知公告正文只有一张名单图片，文字不足一屏；只要正文容器内含 ``img``
  仍按有效文章保留（content 用真实标题兜底），避免整篇丢失。
"""

import contextlib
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
# 本站文章路径唯一形态：/YYYYMM/tYYYYMMDD_NNNNNNN.html
_ARTICLE_RE = re.compile(r"/t20\d{6}_\d+\.s?html?$", re.I)
_COUNT_PAGE_RE = re.compile(r"countPage\s*=\s*(\d+)")
_INDEX_PAGE_RE = re.compile(r"index(?:_(\d+))?\.s?html?$", re.I)
_LABEL_DATE_RE = re.compile(
    r"(?:发布时间|发布日期|日期|时间)\s*[:：]?\s*"
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)"
)
# 站点偶尔把作者写在“来源：新华社，作者 梅世雄”这类文本里（无冒号）。
_AUTHOR_LABEL_RE = re.compile(
    r"(?:作者|撰稿|记者)(?:\s*[:：]\s*|\s+)"
    r"([^\s,，;；、。:：（）()\[\]【】]{2,20})"
)
_AUTHOR_TAIL_RE = re.compile(r"\s*[,，;；]\s*(?:作者|撰稿|记者)\s*[:：]?\s*")
_TRACKING_PREFIXES = ("utm_", "spss", "from", "isappinstalled", "share")

_BASE_HOST = "www.mva.gov.cn"
_BASE_URL = "https://www.mva.gov.cn"

# 实测自首页/栏目页枚举出的新闻、公告、动态、政策、要闻类栏目（均返回 200）。
# 导航落地页（xinwen/、jiedu/ 等 JS 跳转页）、办事服务、专题广告不计入。
_SECTION_URLS = [
    f"{_BASE_URL}/sy/xx/szyw/",      # 时政要闻
    f"{_BASE_URL}/sy/xx/gfxx/",      # 国防信息
    f"{_BASE_URL}/sy/xx/bnxx/",      # 部内信息
    f"{_BASE_URL}/sy/xx/tzgg/",      # 通知公告
    f"{_BASE_URL}/sy/xx/djgz/",      # 党建工作
    f"{_BASE_URL}/xinwen/xwfb/",     # 新闻发布
    f"{_BASE_URL}/xinwen/mtbd/",     # 媒体报道
    f"{_BASE_URL}/xinwen/dfdt/",     # 地方动态
    f"{_BASE_URL}/jiedu/zcjd/",      # 政策解读
    f"{_BASE_URL}/gongkai/zfxxgkpt/zhengce/guizhang/",  # 政策-规章
]

# ---- 列表页：站点真实列表容器 ----
LIST_ITEM_XPATHS = (
    "//div[contains(@class,'public_list_team')]//li[.//a[@href]]",
    # 政策-规章：<div class="lzyj_list"><ul class="clearfix"><li class="bt">...
    "//div[contains(@class,'lzyj_list')]//li[.//a[@href]]",
)
LIST_DATE_XPATHS = (
    "./span/text()",
    "./span[contains(@class,'date')]/text()",
)

# ---- 详情页：站点真实模板 ----
DETAIL_TITLE_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//div[contains(@class,'details_page')]/h2//text()",
    "//div[contains(@class,'details_page')]//h2//text()",
)
DETAIL_CONTENT_XPATH = (
    "//div[@id='div_zhengwen']",
    "//div[contains(@class,'trs_editor_view')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//div[contains(@class,'article-info')]/text()",
)
# article-info 形如“时间：... 来源：...”；作者/来源按标签从该文本解析。
DETAIL_INFO_XPATH = "//div[contains(@class,'article-info')]/text()"
# 站点无“作者”字段；保留钩子，命中才写，未命中写空字符串。
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='Author']/@content",
    "//meta[@name='author']/@content",
)
DETAIL_SOURCE_META_XPATH = "//meta[@name='ContentSource']/@content"

# 正文容器内需要剔除的模板/分享/推荐/评论节点。
BAD_NODE_XPATHS = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//nav",
    ".//aside",
    ".//footer",
    ".//header",
    ".//*[contains(@class,'share')]",
    ".//*[contains(@class,'related')]",
    ".//*[contains(@class,'relevant')]",
    ".//*[contains(@class,'recommend')]",
    ".//*[contains(@class,'sidebar')]",
    ".//*[contains(@class,'comment')]",
    ".//*[contains(@class,'tuijian')]",
    ".//*[contains(@class,'xgyd')]",
    ".//*[contains(@class,'fujian')]",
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
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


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


def _label_value(text, labels):
    """从“标签：值”文本中取值，遇到下一个已知标签即截断。"""
    text = _clean(text)
    if not text:
        return ""
    for label in labels:
        match = re.search(label + r"\s*[:：]\s*([^:：\n]+)", text)
        if not match:
            continue
        value = match.group(1)
        value = re.split(
            r"\s*(?:来源|编辑|责任编辑|作者|撰稿|时间|发布时间|字号)\s*[:：]", value
        )[0]
        value = _clean(value)
        if value:
            return value
    return ""


def _sanitize_author(value):
    text = _clean(value)
    if not text:
        return ""
    if _DATE_RE.search(text) or re.search(r"\d{1,2}月\d{1,2}日", text):
        return ""
    if any(marker in text for marker in ("来源", "编辑", "责任编辑", "发布时间", "时间")):
        return ""
    if len(text) > 40:
        return ""
    if not re.search(r"[一-鿿A-Za-z]", text):
        return ""
    return text


def _author_from_text(value):
    """从“作者 xxx / 记者：xxx”文本中提取作者；无显式标签则返回空串。"""
    text = _clean(value)
    if not text:
        return ""
    match = _AUTHOR_LABEL_RE.search(text)
    if not match:
        return ""
    return _sanitize_author(match.group(1))


def _clean_source(value):
    """去掉来源文本里混入的“，作者 xxx”尾巴，保持 source 为纯媒体/部门名。"""
    text = _clean(value)
    if not text:
        return ""
    return _clean(_AUTHOR_TAIL_RE.split(text, maxsplit=1)[0])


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
    """删除正文容器内的模板/分享/推荐/评论节点，返回同一节点。"""
    for xpath in BAD_NODE_XPATHS:
        for bad in node.xpath(xpath):
            root = getattr(bad, "root", None)
            if root is not None and hasattr(root, "drop_tree"):
                with contextlib.suppress(AttributeError, AssertionError, ValueError):
                    root.drop_tree()
    # 内联“相关阅读：...”段落整体剔除。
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
    'http://www.mva.gov.cn/hudong/bzxx/',
    'http://www.mva.gov.cn/xinwen/',
    'http://www.mva.gov.cn/gongkai/',
    'http://www.mva.gov.cn/jiedu/',
    'http://www.mva.gov.cn/hudong/',
    'http://www.mva.gov.cn/fengcai/',
    'http://www.mva.gov.cn/sy/xx/szyw/',
    'http://www.mva.gov.cn/sy/xx/gfxx/',
    'http://www.mva.gov.cn/sy/xx/bnxx/',
    'http://www.mva.gov.cn/xinwen/dfdt/',
    'http://www.mva.gov.cn/jiedu/zcjd/',
    'http://www.mva.gov.cn/xinwen/mtbd/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/fdzdgknr/',
    'http://www.mva.gov.cn/sy/xx/tzgg/',
    'http://www.mva.gov.cn/sy/zzxc/',
    'http://www.mva.gov.cn/sy/shipin/',
    'https://www.mva.gov.cn/sy/shipin/wyxsdzz/index.html',
    'https://www.mva.gov.cn/hudong/zjdc/',
    'http://www.mva.gov.cn/fuwu/xxfw/qywh/',
    'http://www.mva.gov.cn/fuwu/xxfw/tyaz/',
    'http://www.mva.gov.cn/fuwu/xxfw/jyfw/',
    'http://www.mva.gov.cn/fuwu/xxfw/jypx/',
    'http://www.mva.gov.cn/fuwu/xxfw/jxaz/',
    'http://www.mva.gov.cn/fuwu/xxfw/ydfx/',
    'http://www.mva.gov.cn/fuwu/xxfw/bybz/',
    'http://www.mva.gov.cn/fuwu/xxfw/sygz/',
    'http://www.mva.gov.cn/fuwu/xxfw/wgtyjr/',
    'http://www.mva.gov.cn/sy/xx/djgz/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/zhengce/guizhang/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/zhengce/gfxwj/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/zhengce/qtwj/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/fdzdgknr/fgzc/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/fdzdgknr/cwxx/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/fdzdgknr/jyta/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/fdzdgknr/qtxx/',
    'http://www.mva.gov.cn/gongkai/zfxxgkpt/zfxxgknb/',
    'http://www.mva.gov.cn/fengcai/tyjrfc/tyjr/',
    'http://www.mva.gov.cn/fengcai/tyjrfc/dfjy/',
]

class XPathMvaGovCnSpider(scrapy.Spider):
    name = '108_mva_gov_cn'
    site_id = 'mva.gov.cn'
    site_name = '退役军人事务部'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '退役军人事务部'
    source_name = '退役军人事务部'
    source_category = '政策机构'
    source_site = 'https://www.mva.gov.cn/'
    allowed_domains = ['www.mva.gov.cn']
    entry_url = 'https://www.mva.gov.cn/'
    section_urls = _SECTION_URLS
    start_urls = list(_SECTION_URLS)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['mva.gov.cn', '*.mva.gov.cn'],
        "LOG_LEVEL": "INFO",
        # 实测 /robots.txt 返回 404 的 nginx 错误页，不含任何规则；
        # Scrapy 2.16 将非 robots 内容解析为空规则（全部放行），实测不影响抓取；
        # 若站点后续部署真实 robots 规则，需人工复核。
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        # 站点 WAF 会间歇返回 403/412，重试可显著提升稳定性。
        "RETRY_HTTP_CODES": [408, 429, 403, 412, 500, 502, 503, 504, 522, 524],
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
        self._stat_inc("mva_request_errors")
        self.logger.warning("request failed: %s", getattr(failure.request, "url", ""))

    # ---- 栏目列表页 ----
    def parse(self, response):
        try:
            yield from self._parse_list_page(response)
        except Exception:
            self._stat_inc("mva_list_parse_errors")
            self.logger.exception("list parse failed: %s", response.url)

    def _parse_list_page(self, response):
        parsed = 0
        seen_hrefs = set()
        for item_xpath in LIST_ITEM_XPATHS:
            for li in response.xpath(item_xpath):
                try:
                    item = self._item_from_li(li)
                except Exception:
                    self._stat_inc("mva_list_item_errors")
                    self.logger.exception("list item parse failed: %s", response.url)
                    continue
                if item is None:
                    continue
                href, title, list_date = item
                key = (href, title)
                if key in seen_hrefs:
                    continue
                seen_hrefs.add(key)
                parsed += 1
                request = self._article_request(response, href, title, list_date)
                if request is not None:
                    yield request

        if parsed == 0:
            self._stat_inc("mva_list_pages_without_items")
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
            self._stat_inc("mva_non_site_links")
            return None
        if not self._is_article(url):
            self._stat_inc("mva_non_article_links")
            return None
        if url in self._seen_articles:
            self._stat_inc("mva_duplicate_article_links")
            return None
        self._seen_articles.add(url)
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self.errback,
            dont_filter=True,
            meta={"list_title": title, "list_date": list_date},
        )

    # ---- 分页：index.html / index_N.html ----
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
            self._stat_inc("mva_column_pages_truncated")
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
                self._stat_inc("mva_non_html_detail")
                self.logger.warning(
                    "skip non-HTML detail (%s): %s", content_type, response.url
                )
                return

            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
                response.meta.get("list_title")
            )
            if not title:
                self._stat_inc("mva_missing_title")
                self.logger.warning("missing title: %s", response.url)

            content_node, content = self._extract_content_node(response)
            if content_node is None:
                self._stat_inc("mva_missing_content")
                self.logger.warning("no article content: %s", response.url)
                return

            content_html = content_node.get() or ""
            images = html_images(content_html, response.url)
            # 图片型公告（正文只有一张名单图）文字不足但图片存在，仍保留。
            if len(content) < self.min_content_length and not images:
                self._stat_inc("mva_dropped_short_content")
                self.logger.warning(
                    "short content (%s chars): %s", len(content), response.url
                )
                return
            content_md = html_to_markdown(content_html, response.url)
            if not content:
                # 纯图片正文没有可提文本；用真实标题兜底，满足入库必填的 content。
                content = title

            publish_time = self._extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            info_text = _first_text(response, (DETAIL_INFO_XPATH,))
            source_meta = _first_text(response, (DETAIL_SOURCE_META_XPATH,))
            author = (
                _sanitize_author(_first_text(response, DETAIL_AUTHOR_XPATH))
                or _author_from_text(info_text)
                or _author_from_text(source_meta)
            )
            source = (
                _clean_source(_label_value(info_text, ("来源", "信息来源")))
                or _clean_source(source_meta)
                or self.source_name
            )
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
                "source_category": self.source_category,
                "domain": host,
            }
        except Exception:
            self._stat_inc("mva_detail_parse_errors")
            self.logger.exception("detail parse failed: %s", response.url)

    def _extract_content_node(self, response):
        """站点专属正文容器命中即用，不做“候选容器取最长文本”的猜测。"""
        fallback = None
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                _drop_boilerplate(node)
                text = _block_text(node)
                if len(text) >= self.min_content_length:
                    return node, text
                # 文字不足时仍记录第一个“有文字或有图”的容器，供上层按图片放行。
                if fallback is None and (text or node.xpath(".//img")):
                    fallback = (node, text)
        if fallback is not None:
            return fallback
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

    # ---- 工具 ----
    def _stat_inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)

    def _normalize_url(self, url):
        parsed = urlparse(urljoin(_BASE_URL, url))
        if not parsed.scheme or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        is_mva = host == "mva.gov.cn" or host.endswith(".mva.gov.cn")
        scheme = "https" if is_mva else parsed.scheme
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
