"""'财政部'（'政策机构'）独立 XPath 爬虫。

站点：'http://www.mof.gov.cn/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

2026-12 按站点真实结构修复：
- 根路径 ``/`` 是 JS 跳转页，真正首页为 ``/index.htm``。
- 列表页两种模板：``ul.xwfb_listbox`` / ``ul.xwfb_listpic`` / ``ul.xwbd_lianbolistfrcon``。
- 分页为 ``index_N.htm``（N 从 1 开始），``countPage`` 写在页面内联脚本里。
- 详情页标题 ``h2.title_con``，正文 ``div.my_conboxzw``（内部 TRS_Editor）。
- 发布时间取 ``meta[name=PubDate]``，作者取 ``meta[name=ContentSource]``（发布司局），
  并清洗偶发的“日期 + 来源：xxx”写法。
"""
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
# 财政部文章详情 URL 形态：/zhengwuxinxi/caizhengxinwen/202612/t20261209_4006166.htm
_ARTICLE_PATH_RE = re.compile(r"/t\d{6,8}_\d+\.s?html?$", re.I)

# 站点真实列表项容器（正文页模板一致，三种列表模板并列）
LIST_ITEM_XPATH = (
    "//ul[contains(@class,'xwfb_listbox')]/li"
    " | //ul[contains(@class,'xwfb_listpic')]/li"
    " | //ul[contains(@class,'xwbd_lianbolistfrcon')]/li"
)
# 详情页标题与正文（实测 www / tfs / kjs / gks / zwgls / tzps 子站一致）
# 标题节点内可能含 <br>/<div> 分段（例如财经视点“答网民”稿件），
# 必须拼接节点内全部文本，不能像旧实现那样只取第一个文本节点导致标题被截断。
DETAIL_TITLE_NODE_XPATH = (
    "//h2[contains(@class,'title_con')]",
    "//h1",
)
DETAIL_TITLE_META_XPATH = (
    "//meta[@name='ArticleTitle']/@content",
    "//meta[@property='og:title']/@content",
)
DETAIL_TITLE_FALLBACK_XPATH = ("//title/text()",)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'my_conboxzw')]",
    "//div[contains(@class,'my_doccontent')]",
    "//div[contains(@class,'TRS_Editor')]",
)
DETAIL_DATE_XPATH = (
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//div[contains(@class,'laiyuan')]//text()",
    "//meta[@property='article:published_time']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@name='ContentSource']/@content",
    "//meta[@name='Source']/@content",
)

# 正文内需要剔除的无关区块（导航/侧栏/相关阅读/推荐/评论/附件下载/分享）
_NOISE_XPATH = (
    ".//script | .//style | .//noscript | .//nav | .//aside | .//footer | .//header"
    " | .//form"
    " | .//*[contains(@class,'share')]"
    " | .//*[contains(@class,'related')]"
    " | .//*[contains(@class,'recommend')]"
    " | .//*[contains(@class,'comment')]"
    " | .//*[contains(@class,'gu-download')]"
    " | .//*[contains(@class,'conboxdown')]"
    " | .//*[contains(@class,'side')]"
)

# 从列表页发现子栏目（全国财政新闻联播的省级子栏、财政部令/公告子栏）
SUB_SECTION_XPATH = "//ul[contains(@class,'xwbd_lianbolistflmenu')]/li/a/@href"


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


def _node_title_text(node):
    """拼接标题节点内全部文本（去除各段首尾空白），避免 <br>/<div> 造成截断。"""
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    cleaned = [part.strip(" \t\r\n　 ") for part in parts]
    return _clean("".join(part for part in cleaned if part))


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


_SOURCE_LABEL_RE = re.compile(r"来源\s*[:：]\s*(.+)$")
_DATE_PREFIX_RE = re.compile(r"^20\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?\s*")


def _normalize_author(value):
    """清洗作者字段：部分页面 ContentSource 写成“2023年11月10日 来源：中国政府网”。"""
    text = _clean(value)
    if not text:
        return ""
    match = _SOURCE_LABEL_RE.search(text)
    if match:
        text = _clean(match.group(1))
    text = _DATE_PREFIX_RE.sub("", text)
    return text.strip(" 　:：,，;；")


def _drop_nodes(node, xpath):
    """删除正文节点内的噪音区块，避免把导航/侧栏/相关阅读带进正文。"""
    for selected in node.xpath(xpath):
        root = getattr(selected, "root", None)
        if root is None:
            continue
        parent = root.getparent()
        if parent is not None:
            parent.remove(root)


_SYNCED_SECTION_URLS = [
    'http://www.mof.gov.cn/zhengwuxinxi/caizhengxinwen/index.htm',
    'http://www.mof.gov.cn/gkml/bulinggonggao/czbl/',
    'http://www.mof.gov.cn/gkml/bulinggonggao/czbgg/',
    'http://www.mof.gov.cn/gkml/caizhengwengao/',
    'http://www.mof.gov.cn/gkml/tianbanli/2025jytafwgk/rddbjyfwgk/',
    'http://www.mof.gov.cn/zhengwuxinxi/redianzhuanti/quanguocaizhengshouzhiqingkuang/',
    'http://www.mof.gov.cn/zhengwuxinxi/caijingshidian/renminwang/',
    'http://www.mof.gov.cn/zhengwuxinxi/caijingshidian/cjzylm/',
    'http://www.mof.gov.cn/gkml/tianbanli/2026jytafwgk/rddbjyfwgk/',
    'http://www.mof.gov.cn/',
]

class XPathMofGovCnSpider(scrapy.Spider):
    name = '105_mof_gov_cn'
    site_id = 'mof.gov.cn'
    site_name = '财政部'
    site_type = 'gov'
    language = 'zh-CN'
    source_title = '财政部'
    source_name = '财政部'
    source_category = '政策机构'
    source_site = 'http://www.mof.gov.cn/'
    allowed_domains = ['mof.gov.cn']
    entry_url = 'http://www.mof.gov.cn/index.htm'

    # 实测可抓取的新闻/公告/动态/政策/数据栏目（均已确认列表模板与分页）
    section_urls = [
        'http://www.mof.gov.cn/zhengwuxinxi/caizhengxinwen/',
        'http://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/',
        'http://www.mof.gov.cn/zhengwuxinxi/zhengcejiedu/',
        'http://www.mof.gov.cn/zhengwuxinxi/blddt/',
        'http://www.mof.gov.cn/zhengwuxinxi/tupianxinwen1/',
        'http://www.mof.gov.cn/zhengwuxinxi/caijingshidian/zyzfmhwz/',
        'http://www.mof.gov.cn/zhengwuxinxi/xinwenlianbo/',
        'http://www.mof.gov.cn/gkml/bulinggonggao/tongzhitonggao/',
        'http://www.mof.gov.cn/gkml/diaochayanjiu/',
        'http://www.mof.gov.cn/gkml/caizhengshuju/',
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['mof.gov.cn', '*.mof.gov.cn'],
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

    # 每栏目分页安全上限（独立队列，不使用全局 URL 预算）
    max_pages_per_section = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_pages = set()
        self._seen_articles = set()
        self.stats = {
            "sections_ok": 0,
            "sections_failed": 0,
            "sections_truncated": 0,
            "list_pages_ok": 0,
            "list_pages_failed": 0,
            "articles_enqueued": 0,
            "details_ok": 0,
            "details_failed": 0,
            "dropped_short": 0,
            "skipped_duplicate": 0,
            "non_html": 0,
        }

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 ``start()``。
        for url in self.start_urls:
            section = self._normalize_section(url)
            if not section or section in self._seen_sections:
                continue
            self._seen_sections.add(section)
            yield scrapy.Request(
                section,
                callback=self.parse,
                meta={"section_url": section, "page": 1},
                errback=self.on_error,
            )

    # ---------- 列表/分页 ----------
    def parse(self, response):
        try:
            if not self._is_html(response):
                self.stats["non_html"] += 1
                return
            section = response.meta.get("section_url") or self._normalize_section(response.url)
            page = int(response.meta.get("page", 1))
            self.stats["list_pages_ok"] += 1

            if page == 1:
                self.stats["sections_ok"] += 1
                yield from self._enqueue_pagination(response, section)
                yield from self._enqueue_sub_sections(response)

            for node in response.xpath(LIST_ITEM_XPATH):
                href = (node.xpath(".//a/@href").get() or "").strip()
                if not href:
                    continue
                url = self._normalize_url(urljoin(response.url, href))
                if not url or not self._same_host(url):
                    continue
                if _BINARY_EXT.search(urlparse(url).path):
                    continue
                if not self._is_article(url):
                    continue
                if url in self._seen_articles:
                    self.stats["skipped_duplicate"] += 1
                    continue
                self._seen_articles.add(url)
                self.stats["articles_enqueued"] += 1
                title = _clean(
                    node.xpath(".//a/@title").get() or node.xpath(".//a//text()").get()
                )
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self.on_error,
                    meta={"list_title": title, "section_url": section},
                )
        except Exception as exc:  # 单页失败不影响整站
            self.stats["list_pages_failed"] += 1
            self.logger.exception("parse failed: %s (%s)", response.url, exc)

    def _enqueue_pagination(self, response, section):
        count = self._count_page(response)
        if count <= 1:
            return
        for index in range(1, count):
            page_url = urljoin(section, f"index_{index}.htm")
            page_url = self._normalize_url(page_url)
            if not page_url or page_url in self._seen_pages:
                continue
            self._seen_pages.add(page_url)
            yield scrapy.Request(
                page_url,
                callback=self.parse,
                errback=self.on_error,
                meta={"section_url": section, "page": index + 1},
            )

    def _enqueue_sub_sections(self, response):
        for href in response.xpath(SUB_SECTION_XPATH).getall():
            url = self._normalize_section(urljoin(response.url, href))
            if not url or not self._same_host(url):
                continue
            if not url.endswith("/") or url in self._seen_sections:
                continue
            self._seen_sections.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self.on_error,
                meta={"section_url": url, "page": 1},
            )

    def _count_page(self, response):
        match = re.search(r"countPage\s*=\s*(\d+)", response.text or "")
        total = int(match.group(1)) if match else 1
        total = max(1, total)
        if total > self.max_pages_per_section:
            self.stats["sections_truncated"] += 1
            self.logger.warning(
                "分页超过上限，截断 %s: %s -> %s 页",
                response.url,
                total,
                self.max_pages_per_section,
            )
            total = self.max_pages_per_section
        return total

    # ---------- 详情 ----------
    def parse_detail(self, response):
        try:
            if not self._is_html(response):
                self.stats["non_html"] += 1
                return
            title = self._extract_title(response) or _clean(
                response.meta.get("list_title")
            )
            content_node = self._extract_content_node(response)
            if content_node is None:
                self.stats["details_failed"] += 1
                self.logger.warning("正文容器未命中: %s", response.url)
                return
            _drop_nodes(content_node, _NOISE_XPATH)
            content = _node_text(content_node)
            if len(content) < 80:
                self.stats["dropped_short"] += 1
                self.logger.warning("正文过短(<80)丢弃: %s (%s)", response.url, len(content))
                return
            content_html = _node_html(content_node)
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response)
            if not publish_time:
                self.logger.warning("发布时间缺失: %s", response.url)
            self.stats["details_ok"] += 1
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": self._extract_author(response, content),
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:  # 单篇失败不影响后续
            self.stats["details_failed"] += 1
            self.logger.exception("parse_detail failed: %s (%s)", response.url, exc)

    def _extract_title(self, response):
        for xpath in DETAIL_TITLE_NODE_XPATH:
            for node in response.xpath(xpath):
                title = _node_title_text(node)
                if title:
                    return title
        for xpath in DETAIL_TITLE_META_XPATH:
            for value in response.xpath(xpath).getall():
                title = _clean(value)
                if title:
                    return title
        return _first_text(response, DETAIL_TITLE_FALLBACK_XPATH)

    def _extract_content_node(self, response):
        # 只使用站点真实正文容器，不在宽泛候选里取“最长节点”。
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            for node in nodes:
                if _node_text(node):
                    return node
        return None

    def _extract_date(self, response):
        for xpath in DETAIL_DATE_XPATH:
            for value in response.xpath(xpath).getall():
                normalized = _normalize_date(value)
                if normalized:
                    return normalized
        # 仅在带“发布日期/发布时间”标签时兜底，避免从导航/侧栏抓到无关日期。
        match = re.search(
            r"(?:发布日期|发布时间|日期|时间)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            response.text or "",
        )
        return _normalize_date(match.group(1)) if match else ""

    def _extract_author(self, response, content):
        author = _normalize_author(_first_text(response, DETAIL_AUTHOR_XPATH))
        if author:
            return author
        # 部分页面在正文首段给出“来源：xxx”，非编造，取真实站点文本。
        match = re.search(r"来源\s*[:：]\s*([^\s，。；;、]{2,40})", content[:500])
        return _normalize_author(match.group(1)) if match else ""

    # ---------- 工具 ----------
    def _is_html(self, response):
        content_type = response.headers.get(b"Content-Type", b"").lower()
        if content_type and b"html" not in content_type:
            return False
        body = response.body or b""
        return b"<html" in body.lower() or b"<body" in body.lower()

    @staticmethod
    def _normalize_url(url):
        if not url:
            return ""
        parts = urlparse(url.strip())
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return ""
        query = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if not key.lower().startswith(("utm_", "spss"))
            and key.lower() not in ("from", "source", "timestamp", "_")
        ]
        path = parts.path or "/"
        return urlunparse((parts.scheme, parts.netloc.lower(), path, "", urlencode(query), ""))

    @classmethod
    def _normalize_section(cls, url):
        normalized = cls._normalize_url(url)
        if not normalized:
            return ""
        parts = urlparse(normalized)
        path = parts.path
        if path.endswith((".htm", ".html", ".shtml")):
            path = path.rsplit("/", 1)[0] + "/"
        elif not path.endswith("/"):
            path += "/"
        return urlunparse((parts.scheme, parts.netloc, path, "", parts.query, ""))

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host:
            return False
        return any(
            host == domain.removeprefix("www.") or host.endswith("." + domain.removeprefix("www."))
            for domain in self.allowed_domains
        )

    @staticmethod
    def _is_article(url):
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        return bool(_ARTICLE_PATH_RE.search(path))

    def on_error(self, failure):
        request = failure.request
        if request.callback is self.parse_detail:
            self.stats["details_failed"] += 1
        else:
            self.stats["list_pages_failed"] += 1
        self.logger.warning("请求失败: %s (%s)", request.url, failure.value)

    def closed(self, reason):
        self.logger.info("105_mof_gov_cn 统计: %s", self.stats)
