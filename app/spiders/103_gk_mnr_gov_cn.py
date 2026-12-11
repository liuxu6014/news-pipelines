"""'自然资源部政府信息公开'（'政策机构'）独立 XPath 爬虫。

站点：https://gk.mnr.gov.cn/
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

真实页面结构（2026-12 实测）：
- 站点是自然资源部“政府信息公开”子站，entry_url 首页本身列出以下栏目：
  * 政策 > 规章              https://gk.mnr.gov.cn/zc/gz/       （表格列表，3 页）
  * 政策 > 行政规范性文件    https://gk.mnr.gov.cn/zc/zxgfxwj/  （表格列表，11 页）
  * 政策 > 其他文件          https://gk.mnr.gov.cn/zc/qtwj/     （表格列表，2 页）
  * 信息公开规定（gkgd）、信息公开指南（gkzn）、信息公开报告（xxgkbg）的文章
    链接直接嵌在首页各 tab 的 div#two_conN 里；这些目录页（/gkgd/、/gkzn/、
    /xxgkbg/）实测会超时或返回 403，因此通过首页 tab 发现并抓取文章。
  * 依申请公开（ysqgk）tab 内是各督察局的“政府信息公开申请表”，属于服务
    表单而非文章正文，不作为文章采集。
  * 2021 年及更早的《政府信息公开工作报告》指向 gi.mnr.gov.cn 子站，结构
    与本站不同，按“一站一脚本”原则不纳入。
- 表格列表项：``td.bt-text > a``，标题为 a 文本。
- 分页：``index.html`` / ``index_1.html`` ... ``index_N.html``，总页数写在页面
  JS ``var countPage = N`` 中（N 含首页）。
- 文章 URL 形态：``/tYYYYMMDD_<id>.html``（各栏目通用），据此判定详情页。
- 详情页统一模板：标题 ``div#doctitle`` 或 ``em#doctitle1``；正文 ``div#doccon``
  （内层常为 ``div.Custom_UnionStyle``）。元数据在 ``div.dtl-middle``：
  ``mid-1`` 标签与 ``mid-2`` 值同列（发布机构等），``mid-3`` 标签与
  ``mid-4`` 值同列（发布日期/成文日期/生成日期等）。规章（zc/gz）详情页
  无元数据表，发布时间取正文题注“（YYYY年M月D日……公布）”。
- 附件：部分页面正文只有“请下载附件阅读”，附件链接在隐藏的
  ``div#app_div > a`` 中；脚本会把附件链接追加到正文，避免空正文丢条。
- 作者：站点无个人作者字段。取“发布机构/来源”作为 author（真实字段，不编造）；
  规章页确无该字段时输出空字符串。
"""
import contextlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import scrapy

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav|wps)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"((?:19|20)\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
# 详情页真实形态：/zc/gz/202606/t20260605_2931308.html、/xxgkbg/2025/202601/t...html
_ARTICLE_PATH_RE = re.compile(r"/t\d{8}_\d+\.html?$", re.I)
_COUNT_PAGE_RE = re.compile(r"var\s+countPage\s*=\s*(\d+)")
_JS_APPURLS_RE = re.compile(r"appurls\s*=\s*'([^']*)'")
_JS_APPFILES_RE = re.compile(r"appfiles\s*=\s*'([^']*)'")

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

# 站点真实列表项：表格 td.bt-text 内的标题链接。
LIST_ITEM_XPATH = (
    "//td[contains(concat(' ', normalize-space(@class), ' '), ' bt-text ')]/a[@href]"
)

# 详情页标题：div#doctitle / em#doctitle1 中均有真实标题。
DETAIL_TITLE_XPATH = (
    "//div[@id='doctitle']//text()",
    "//em[@id='doctitle1']//text()",
    "//title//text()",
)

# 详情页正文：站点统一为 div#doccon（内层常为 div.Custom_UnionStyle）。
# 按顺序取第一个非空容器，不做“宽泛候选取最长节点”。
DETAIL_CONTENT_XPATH = (
    "//div[@id='doccon']",
    "//div[contains(concat(' ', normalize-space(@class), ' '), ' Custom_UnionStyle ')]",
)

# 详情页正文里的 HTML 注释标记（如 <!--startprint--> / <!--endprint-->）会被
# html_to_markdown 当作文本输出，转换前先整体剔除。
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)

# 依申请公开目录下是“政府信息公开申请表”服务表单，不是文章正文，不采集。
_EXCLUDED_ARTICLE_PATHS = ("/ysqgk/",)

# 正文内需要剔除的模板区块（脚本/样式/分享/相关信息等）。
_CONTENT_NOISE_XPATH = (
    ".//script | .//style | .//noscript | .//iframe | .//nav | .//aside | .//footer"
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _node_text(node):
    if node is None:
        return ""
    texts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(texts))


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


def _is_tracking_param(name):
    lowered = name.lower()
    return lowered in _TRACKING_PARAMS or lowered.startswith("utm_")


def _normalize_url(url):
    """去 fragment、去跟踪参数、统一 host 小写；保留路径末尾斜杠语义。"""
    parts = urlsplit((url or "").strip())
    if not parts.netloc:
        return ""
    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if not _is_tracking_param(key)
        ],
        doseq=True,
    )
    return urlunsplit(
        (
            parts.scheme.lower() or "https",
            parts.netloc.lower(),
            parts.path or "/",
            query,
            "",
        )
    )


_SYNCED_SECTION_URLS = [
    'https://www.mnr.gov.cn/dt/ywbb/',
    'https://www.mnr.gov.cn/dt/dfdt/',
    'https://www.mnr.gov.cn/dt/xwfb/xwfbh/',
    'https://www.mnr.gov.cn/dt/td/',
    'https://www.mnr.gov.cn/dt/lc/',
    'https://www.mnr.gov.cn/dt/kc/',
    'https://www.mnr.gov.cn/dt/hy/',
    'https://www.mnr.gov.cn/dt/ch/',
    'https://www.mnr.gov.cn/dt/dc/',
    'https://www.mnr.gov.cn/dt/mtsy/',
    'https://www.mnr.gov.cn/dt/zh/',
    'https://www.mnr.gov.cn/zgzfxx/szyw/dt/',
    'https://www.mnr.gov.cn/gk/tzgg/',
    'https://www.mnr.gov.cn/gk/ghjh/',
    'https://www.mnr.gov.cn/gk/czgk/',
    'https://www.mnr.gov.cn/gk/czgk/bmyjs/',
    'https://www.mnr.gov.cn/gk/czgk/ysdwyjs/',
    'https://www.mnr.gov.cn/gk/czgk/zfcg/',
    'https://www.mnr.gov.cn/gk/rsxx/',
    'https://www.mnr.gov.cn/gk/rsxx/rsrm/',
    'https://www.mnr.gov.cn/gk/jyta/',
    'https://www.mnr.gov.cn/gk/jyta/jydf/',
    'https://www.mnr.gov.cn/gk/jyta/tadf/',
    'https://www.mnr.gov.cn/gk/jyta/ztqk/',
    'https://www.mnr.gov.cn/gk/yjzj/',
    'https://www.mnr.gov.cn/gk/zcjd/',
    'https://www.mnr.gov.cn/fw/zwdt/gsgg/',
    'https://www.mnr.gov.cn/fw/jggb/',
    'https://www.mnr.gov.cn/sj/tjgb/',
    'https://www.mnr.gov.cn/dt/ft/',
    'https://www.mnr.gov.cn/gk/czgk/zfcg/zbxx/',
    'https://www.mnr.gov.cn/gk/czgk/zfcg/zbx/',
]

class XPathGkMnrGovCnSpider(scrapy.Spider):
    name = "103_gk_mnr_gov_cn"
    site_id = "gk.mnr.gov.cn"
    site_name = "自然资源部"
    site_type = "gov"
    language = "zh-CN"
    source_title = "自然资源部"
    source_name = "自然资源部"
    source_category = "政策机构"
    source_site = "https://gk.mnr.gov.cn/"
    allowed_domains = ["gk.mnr.gov.cn"]
    entry_url = "https://gk.mnr.gov.cn/"
    section_urls = [
        "https://gk.mnr.gov.cn/",
        "https://gk.mnr.gov.cn/zc/gz/",
        "https://gk.mnr.gov.cn/zc/zxgfxwj/",
        "https://gk.mnr.gov.cn/zc/qtwj/",
    ]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # 每栏目安全分页上限（实测最大 11 页）；被截断页数计入 stats。
    max_pages_per_section = 200
    min_content_length = 80

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gk.mnr.gov.cn"],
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_sections = set()
        self._seen_pages = set()
        self._counts = {}

    async def start(self):
        for url in self.start_urls:
            normalized = _normalize_url(url)
            if not normalized:
                continue
            path = urlparse(normalized).path
            if path in ("", "/"):
                yield scrapy.Request(
                    normalized, callback=self.parse, meta={"depth": 0}, dont_filter=True
                )
            else:
                self._seen_sections.add(normalized)
                yield scrapy.Request(
                    normalized,
                    callback=self.parse_list,
                    meta={"section_url": normalized, "page": 0, "depth": 0},
                    dont_filter=True,
                )

    # ------------------------------------------------------------------ 首页
    def parse(self, response):
        """首页：抓取 tab 内嵌的信息公开规定/指南/报告文章，并发现栏目。"""
        try:
            for node in response.xpath("//div[starts-with(@id,'two_con')]//a[@href]"):
                href = (node.xpath("@href").get() or "").strip()
                title = _node_text(node)
                url = _normalize_url(urljoin(response.url, href))
                if not url or not self._is_article_url(url):
                    continue
                if self._enqueue_article(url, title):
                    yield scrapy.Request(
                        url,
                        callback=self.parse_detail,
                        meta={"list_title": title, "section": "首页栏目"},
                    )
            # 首页导航/iframe 里声明的政策子栏目（./zc/gz/、./zc/zxgfxwj/ 等）。
            for href in response.xpath(
                "//div[contains(@class,'xh_boxa')]//a/@href | //iframe/@src"
            ).getall():
                url = _normalize_url(urljoin(response.url, href))
                if not url or url in self._seen_sections:
                    continue
                path = urlparse(url).path
                # 只接收 /zc/<栏目>/ 目录页；首页导航里同时嵌有 /zc/gz/tYYYYMMDD_*.html
                # 文章链接，若误当栏目页请求会占用 Scrapy 的 URL 去重名额，导致该文章
                # 之后的 parse_detail 请求被过滤掉。
                if not path.startswith("/zc/") or self._is_article_url(url):
                    continue
                self._seen_sections.add(url)
                yield scrapy.Request(
                    url,
                    callback=self.parse_list,
                    meta={"section_url": url, "page": 0, "depth": 0},
                )
            self._bump("home_ok")
        except Exception:
            self._bump("home_errors")
            self.logger.exception("parse home failed: %s", response.url)

    # ----------------------------------------------------------------- 列表页
    def parse_list(self, response):
        try:
            section_url = response.meta.get("section_url") or response.url
            page = int(response.meta.get("page", 0))
            if page == 0:
                self._seen_sections.add(_normalize_url(section_url))

            for node in response.xpath(LIST_ITEM_XPATH):
                href = (node.xpath("@href").get() or "").strip()
                title = _node_text(node)
                url = _normalize_url(urljoin(response.url, href))
                if not url or not self._is_article_url(url):
                    continue
                if self._enqueue_article(url, title):
                    yield scrapy.Request(
                        url,
                        callback=self.parse_detail,
                        meta={"list_title": title, "section": self._section_name(section_url)},
                    )

            if page == 0:
                total_pages = self._page_count(response)
                if total_pages > self.max_pages_per_section:
                    skipped = total_pages - self.max_pages_per_section
                    self._bump("truncated_pages", skipped)
                    self.logger.warning(
                        "section %s has %s pages, truncated %s pages",
                        section_url,
                        total_pages,
                        skipped,
                    )
                last_page = min(total_pages, self.max_pages_per_section)
                for index in range(1, last_page):
                    page_url = _normalize_url(
                        urljoin(section_url, f"index_{index}.html")
                    )
                    if not page_url or page_url in self._seen_pages:
                        continue
                    self._seen_pages.add(page_url)
                    yield scrapy.Request(
                        page_url,
                        callback=self.parse_list,
                        meta={"section_url": section_url, "page": index},
                    )
            self._bump("list_ok")
        except Exception:
            self._bump("list_errors")
            self.logger.exception("parse list failed: %s", response.url)

    # ----------------------------------------------------------------- 详情页
    def parse_detail(self, response):
        try:
            item = self._build_item(response)
        except Exception:
            self._bump("detail_errors")
            self.logger.exception("parse detail failed: %s", response.url)
            return
        if item is not None:
            self._bump("articles_ok")
            yield item

    def _build_item(self, response):
        title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(
            response.meta.get("list_title")
        )
        content_node = self._extract_content_node(response)
        if content_node is None:
            self._bump("dropped_no_content")
            self.logger.info("no content container: %s", response.url)
            return None
        content = _node_text(content_node)
        content_html = _HTML_COMMENT_RE.sub("", _node_html(content_node))
        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)

        attachments = self._extract_attachments(response)
        if attachments:
            note = " ".join(
                f"附件：{name or '下载'} {url}" for name, url in attachments
            )
            content = _clean(f"{content} {note}")
            links = "\n".join(
                f"- [{name or '附件'}]({url})" for name, url in attachments
            )
            content_md = (f"{content_md}\n\n{links}").strip()

        if not content or len(content) < self.min_content_length:
            self._bump("dropped_short")
            self.logger.info(
                "content too short (%s chars): %s", len(content), response.url
            )
            return None

        publish_time = self._extract_date(response)
        author = self._extract_author(response)
        if not publish_time:
            self._bump("missing_publish_time")
        if not author:
            self._bump("missing_author")

        return {
            "title": title[:300],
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
            "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
        }

    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            for node in response.xpath(xpath):
                if not _node_text(node):
                    continue
                for noise in node.xpath(_CONTENT_NOISE_XPATH):
                    with contextlib.suppress(Exception):
                        noise.root.drop_tree()
                if _node_text(node):
                    return node
        return None

    def _extract_date(self, response):
        # 1) 元数据表：发布日期/发布时间/发文时间/生成日期优先。
        for labels in (
            ("发布日期", "发布时间", "发文时间", "发文日期", "生成日期"),
            ("成文日期", "实施日期"),
        ):
            value = self._metadata_value(response, labels)
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        # 2) 规章详情页无元数据表，发布日期写在 #doccon 题注括号内。
        for node in response.xpath("//div[@id='doccon']"):
            match = _DATE_RE.search(_node_text(node))
            if match:
                normalized = _normalize_date(match.group(0))
                if normalized:
                    return normalized
        # 3) 页面文本中“发布时间/发布日期/日期 + 时间”兜底。
        for match in re.finditer(
            r"(?:发布时间|发布日期|发文日期|生成日期|日期|时间)\s*[:：]?\s*"
            r"((?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?)",
            response.text[:60000],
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
        # 站点无个人作者字段，取真实“发布机构”，其次“来源”，都没有则为空。
        for labels in (("发布机构",), ("来源名称", "来源")):
            value = self._metadata_value(response, labels)
            if value:
                return value
        for value in response.xpath("//span[@id='froms']/text()").getall():
            value = _clean(value)
            if value:
                return value
        return ""

    def _metadata_value(self, response, labels):
        """在 div.dtl-middle 的标签/值两列中按列位置取值（真实模板结构）。"""
        for block in response.xpath("//div[contains(@class,'dtl-middle')]"):
            pairs = (
                (
                    block.xpath(".//div[contains(@class,'mid-1')]/span"),
                    block.xpath(".//div[contains(@class,'mid-2')]/span"),
                ),
                (
                    block.xpath(".//div[contains(@class,'mid-3')]/span"),
                    block.xpath(".//div[contains(@class,'mid-4')]/span"),
                ),
            )
            for label_nodes, value_nodes in pairs:
                for index, label_node in enumerate(label_nodes):
                    if index >= len(value_nodes):
                        break
                    label_text = _node_text(label_node)
                    if any(label in label_text for label in labels):
                        value = _node_text(value_nodes[index])
                        if value:
                            return value
        return ""

    def _extract_attachments(self, response):
        attachments = []
        seen = set()
        for node in response.xpath("//div[@id='app_div']//a[@href]"):
            href = (node.xpath("@href").get() or "").strip()
            url = _normalize_url(urljoin(response.url, href))
            if not url or url in seen:
                continue
            seen.add(url)
            attachments.append((_node_text(node), url))
        if attachments:
            return attachments
        # JS 变量兜底（个别模板不输出 #app_div 的 anchor）。
        urls_match = _JS_APPURLS_RE.search(response.text)
        if not urls_match or not urls_match.group(1):
            return []
        names_match = _JS_APPFILES_RE.search(response.text)
        urls = [item for item in urls_match.group(1).split("|") if item.strip()]
        names = (
            [item for item in names_match.group(1).split("|")]
            if names_match and names_match.group(1)
            else []
        )
        for index, href in enumerate(urls):
            url = _normalize_url(urljoin(response.url, href.strip()))
            if not url or url in seen:
                continue
            seen.add(url)
            name = names[index].strip() if index < len(names) else ""
            attachments.append((name, url))
        return attachments

    # ------------------------------------------------------------------ 工具
    def _page_count(self, response):
        match = _COUNT_PAGE_RE.search(response.text)
        if not match:
            return 1
        try:
            return max(1, int(match.group(1)))
        except ValueError:
            return 1

    def _enqueue_article(self, url, title):
        if url in self._seen_articles:
            self._bump("duplicate_articles")
            return False
        self._seen_articles.add(url)
        return True

    def _section_name(self, section_url):
        path = urlparse(section_url).path.strip("/")
        return path.split("/")[-1] if path else "首页"

    def _is_article_url(self, url):
        if not url or not self._same_host(url):
            return False
        path = urlparse(url).path
        if _BINARY_EXT.search(path):
            return False
        if any(path.startswith(prefix) for prefix in _EXCLUDED_ARTICLE_PATHS):
            self._bump("skipped_service_pages")
            return False
        return bool(_ARTICLE_PATH_RE.search(path))

    def _same_host(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        return any(
            host == domain or host.endswith("." + domain)
            for domain in self.allowed_domains
        )

    def _bump(self, key, value=1):
        self._counts[key] = self._counts.get(key, 0) + value
        with contextlib.suppress(Exception):
            self.crawler.stats.inc_value(f"spider_{self.name}/{key}", value)
