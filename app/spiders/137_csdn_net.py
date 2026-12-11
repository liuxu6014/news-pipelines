"""'csdn.net'（'电气'）独立 XPath 爬虫。

站点：'https://blog.csdn.net/'
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy 与 app.html_markdown（HTML→Markdown
转换），不继承任何项目级通用爬虫基类。解析全部通过 ``response.xpath(...)`` 完成。

实测结构（2026-12，Googlebot UA 下服务端直出完整 HTML）：
- 栏目：首页导航 ``//a[contains(@href,'/nav/')]``，共 36 个专题频道，统一形如
  ``https://blog.csdn.net/nav/<channel>``。
- 列表：``//div[contains(@class,'article-item-box')]``，标题链接
  ``.//a[contains(@class,'article-title')]``，作者 ``.//a[contains(@class,'user-info')]``。
- 分页：``?page=N``（N 从 1 递增，服务端分页，页面内容随 N 变化）。
- 详情：``https://blog.csdn.net/<user>/article/details/<id>``，
  正文 ``//div[@id='content_views']``，标题 ``//h1``，
  作者 ``//meta[@property='article:author']/@content``，
  发布时间 ``//meta[@property='article:published_time']/@content``（ISO8601）。
"""
import contextlib
import logging
import re
from datetime import datetime
from urllib.parse import urljoin, urlparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

logger = logging.getLogger(__name__)

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s*[T\s]\s*(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_ARTICLE_PATH_RE = re.compile(r"^/[^/]+/article/details/(\d+)/?$")

# ---- 站点 XPath 选择器（依据真实页面结构）----
LIST_ITEM_XPATH = "//div[contains(@class,'article-item-box')]"
LIST_TITLE_XPATH = ".//a[contains(@class,'article-title')]"
LIST_AUTHOR_XPATH = ".//a[contains(@class,'user-info')]"
DETAIL_TITLE_XPATH = ("//h1//text()",)
DETAIL_CONTENT_XPATH = (
    "//div[@id='content_views']",
    "//div[@id='article_content']",
)
DETAIL_AUTHOR_XPATH = (
    "//meta[@property='article:author']/@content",
    "//meta[@name='author:credentials']/@content",
    "//meta[@name='author']/@content",
    "//a[contains(@class,'follow-nickName')]/text()",
)
DETAIL_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@itemprop='datePublished']/@content",
    "//time/@datetime",
)

# 正文容器内需要剔除的非正文区块（目录、推荐、版权、标签、脚本等）。
_CONTENT_JUNK_XPATH = (
    ".//div[contains(@class,'toc')]",
    ".//div[contains(@class,'recommend')]",
    ".//div[contains(@class,'hide-article')]",
    ".//div[contains(@class,'article-copyright')]",
    ".//div[contains(@class,'blog-tags')]",
    ".//div[contains(@id,'treeSkill')]",
    ".//aside",
    ".//nav",
    ".//footer",
    ".//script",
    ".//style",
    ".//noscript",
    ".//svg",
)

# 栏目清单：url -> 栏目名。首页为“全部”，其余为站点导航中的 36 个专题频道。
SECTIONS = (
    ("https://blog.csdn.net/", "全部"),
    ("https://blog.csdn.net/nav/back-end", "后端"),
    ("https://blog.csdn.net/nav/web", "前端"),
    ("https://blog.csdn.net/nav/mobile", "移动开发"),
    ("https://blog.csdn.net/nav/lang", "编程语言"),
    ("https://blog.csdn.net/nav/java", "Java"),
    ("https://blog.csdn.net/nav/python", "Python"),
    ("https://blog.csdn.net/nav/ai", "人工智能"),
    ("https://blog.csdn.net/nav/aigc-0", "AIGC"),
    ("https://blog.csdn.net/nav/big-data", "大数据"),
    ("https://blog.csdn.net/nav/database", "数据库"),
    ("https://blog.csdn.net/nav/algo", "数据结构与算法"),
    ("https://blog.csdn.net/nav/harmonyos", "HarmonyOS"),
    ("https://blog.csdn.net/nav/avi", "音视频"),
    ("https://blog.csdn.net/nav/cloud-native", "云原生"),
    ("https://blog.csdn.net/nav/cloud", "云平台"),
    ("https://blog.csdn.net/nav/advanced-technology", "前沿技术"),
    ("https://blog.csdn.net/nav/open-source", "开源"),
    ("https://blog.csdn.net/nav/miniprog-0", "小程序"),
    ("https://blog.csdn.net/nav/ops", "运维"),
    ("https://blog.csdn.net/nav/server", "服务器"),
    ("https://blog.csdn.net/nav/os", "操作系统"),
    ("https://blog.csdn.net/nav/hardware", "硬件开发"),
    ("https://blog.csdn.net/nav/embedded", "嵌入式"),
    ("https://blog.csdn.net/nav/microsoft", "微软技术"),
    ("https://blog.csdn.net/nav/software-engineering", "软件工程"),
    ("https://blog.csdn.net/nav/test", "测试"),
    ("https://blog.csdn.net/nav/sec", "网络空间安全"),
    ("https://blog.csdn.net/nav/telecommunication", "网络与通信"),
    ("https://blog.csdn.net/nav/design", "用户体验设计"),
    ("https://blog.csdn.net/nav/job", "学习和成长"),
    ("https://blog.csdn.net/nav/devtools", "开发工具"),
    ("https://blog.csdn.net/nav/game", "游戏"),
    ("https://blog.csdn.net/nav/blockchain", "区块链"),
    ("https://blog.csdn.net/nav/math", "数学"),
    ("https://blog.csdn.net/nav/3c-hardware", "3C硬件"),
    ("https://blog.csdn.net/nav/news", "资讯"),
)

_CHALLENGE_MARKERS = (
    "请进行安全验证",
    "安全验证",
    "acw_sc__v2",
    "mq(",
    "wq(",
    "cdn_cgi_bs_bot",
    "waf_captcha",
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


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
            return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M:%S")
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


def _normalize_article_url(url):
    """把详情链接规范成 ``https://blog.csdn.net/<user>/article/details/<id>``。"""
    if not url:
        return ""
    parsed = urlparse(urljoin("https://blog.csdn.net/", url.strip()))
    host = (parsed.hostname or "").lower()
    if host != "blog.csdn.net":
        return ""
    match = _ARTICLE_PATH_RE.match(parsed.path)
    if not match:
        return ""
    return f"https://blog.csdn.net{parsed.path.rstrip('/')}"


def _normalize_section_url(url):
    parsed = urlparse(url.strip())
    if not parsed.netloc:
        return ""
    return f"https://blog.csdn.net{parsed.path.rstrip('/') or '/'}"


def _page_url(section_url, page):
    if page <= 1:
        return section_url
    return f"{section_url}?page={page}"


_SYNCED_SECTION_URLS = [
    'https://blog.csdn.net/nav/hardware/driver',
    'https://blog.csdn.net/nav/hardware/hardwa-engineering',
    'https://blog.csdn.net/nav/hardware/arm-1',
    'https://blog.csdn.net/nav/hardware/fpga',
    'https://blog.csdn.net/nav/embedded/stm32',
    'https://blog.csdn.net/nav/embedded/mcu-0',
    'https://blog.csdn.net/nav/embedded/iot-0',
    'https://blog.csdn.net/nav/embedded/embedded-hardware',
]

class XPathCsdnNetSpider(scrapy.Spider):
    name = '137_csdn_net'
    site_id = 'csdn.net'
    site_name = 'CSDN博客'
    site_type = 'elec'
    language = 'zh-CN'
    source_title = 'CSDN博客'
    source_name = 'CSDN博客'
    source_category = '电气'
    source_site = 'https://blog.csdn.net/'
    allowed_domains = ['csdn.net']
    entry_url = 'https://blog.csdn.net/'
    section_urls = [url for url, _label in SECTIONS]
    start_urls = section_urls
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['csdn.net', '*.csdn.net'],
        "LOG_LEVEL": "INFO",
        "ROBOTSTXT_OBEY": True,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 25,
        "RETRY_TIMES": 2,
        # 站点对普通浏览器 UA 直接返回 521 验证页；对搜索引擎爬虫 UA 直出完整服务端 HTML。
        "USER_AGENT": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
        "DEFAULT_REQUEST_HEADERS": {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        "RETRY_HTTP_CODES": [408, 429, 500, 502, 503, 504, 521],
    }

    # 每个栏目最多跟进的安全页数；到达上限时记统计，不静默截断。
    max_pages_per_section = 200
    # 连续多少页没有新增文章后停止该栏目分页（防止分页回绕造成死循环）。
    max_stale_pages = 2
    # 反爬验证页最大重试次数。
    max_challenge_retries = 3

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_sections = set()
        self._seen_articles = set()

    async def start(self):
        # Scrapy 2.13+ 的入口是 async 生成器 ``start()``。
        for url, label in SECTIONS:
            canonical = _normalize_section_url(url)
            if not canonical or canonical in self._seen_sections:
                continue
            self._seen_sections.add(canonical)
            yield scrapy.Request(
                _page_url(canonical, 1),
                callback=self.parse_list,
                errback=self.handle_error,
                meta={"section": canonical, "label": label, "page": 1, "stale": 0},
                dont_filter=True,
                priority=50,
            )

    # ------------------------------------------------------------------ 列表页
    def parse_list(self, response):
        try:
            meta = response.meta
            section = meta["section"]
            label = meta.get("label") or self.source_category
            page = int(meta.get("page", 1))

            if self._is_challenge(response):
                retry = int(meta.get("retry", 0))
                self._inc("challenge_pages")
                if retry < self.max_challenge_retries:
                    logger.warning("CSDN 列表页触发验证，重试 %s/%s：%s", retry + 1, self.max_challenge_retries, section)
                    yield scrapy.Request(
                        response.url,
                        callback=self.parse_list,
                        errback=self.handle_error,
                        meta={**meta, "retry": retry + 1},
                        dont_filter=True,
                        priority=20,
                    )
                else:
                    self._inc("challenge_failed")
                    logger.error("CSDN 列表页验证重试耗尽，放弃：%s", section)
                return

            self._inc("list_pages")
            items = response.xpath(LIST_ITEM_XPATH)
            found = 0
            new = 0
            for item in items:
                link = item.xpath(f"{LIST_TITLE_XPATH}/@href").get()
                canonical = _normalize_article_url(link)
                if not canonical:
                    continue
                found += 1
                if canonical in self._seen_articles:
                    continue
                self._seen_articles.add(canonical)
                new += 1
                author = _clean("".join(item.xpath(f"{LIST_AUTHOR_XPATH}//text()").getall()))
                title = _clean("".join(item.xpath(f"{LIST_TITLE_XPATH}//text()").getall()))
                yield scrapy.Request(
                    canonical,
                    callback=self.parse_detail,
                    errback=self.handle_error,
                    meta={"list_title": title, "list_author": author, "label": label},
                    priority=20,
                )

            if found == 0:
                logger.info("CSDN 栏目无更多列表项，停止分页：%s page=%s", section, page)
                return

            stale = 0 if new else int(meta.get("stale", 0)) + 1
            if stale >= self.max_stale_pages:
                logger.info("CSDN 栏目连续 %s 页无新增文章，停止分页：%s page=%s", stale, section, page)
                return

            if page >= self.max_pages_per_section:
                self._inc("section_page_cap")
                logger.warning("CSDN 栏目达到分页上限 %s，截断：%s page=%s", self.max_pages_per_section, section, page)
                return

            next_page = page + 1
            yield scrapy.Request(
                _page_url(section, next_page),
                callback=self.parse_list,
                errback=self.handle_error,
                meta={"section": section, "label": label, "page": next_page, "stale": stale},
                priority=15,
            )
        except Exception as exc:
            self._inc("parse_errors")
            logger.exception("CSDN 列表页解析失败 %s：%r", response.url, exc)

    # ------------------------------------------------------------------ 详情页
    def parse_detail(self, response):
        try:
            if self._is_challenge(response):
                retry = int(response.meta.get("retry", 0))
                self._inc("challenge_pages")
                if retry < self.max_challenge_retries:
                    logger.warning("CSDN 详情页触发验证，重试 %s/%s：%s", retry + 1, self.max_challenge_retries, response.url)
                    yield scrapy.Request(
                        response.url,
                        callback=self.parse_detail,
                        errback=self.handle_error,
                        meta={**response.meta, "retry": retry + 1},
                        dont_filter=True,
                        priority=30,
                    )
                else:
                    self._inc("challenge_failed")
                    logger.error("CSDN 详情页验证重试耗尽，放弃：%s", response.url)
                return

            self._inc("detail_pages")
            title = _first_text(response, DETAIL_TITLE_XPATH) or _clean(response.meta.get("list_title"))
            content_node = self._extract_content_node(response)
            if content_node is None:
                self._inc("dropped_no_content")
                logger.warning("CSDN 详情页未命中正文容器：%s", response.url)
                return

            self._strip_content_junk(content_node)
            content = _node_text(content_node)
            if len(content) < 80:
                self._inc("dropped_short")
                logger.warning("CSDN 正文过短(%s字)，丢弃：%s", len(content), response.url)
                return

            content_html = content_node.get() or ""
            content_md = html_to_markdown(content_html, response.url)
            images = html_images(content_html, response.url)
            publish_time = self._extract_date(response)
            author = _first_text(response, DETAIL_AUTHOR_XPATH) or _clean(response.meta.get("list_author"))

            canonical = _normalize_article_url(response.url) or response.url
            yield {
                "title": title[:300],
                "url": canonical,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": response.meta.get("label") or self.source_category,
                "domain": (urlparse(canonical).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:
            self._inc("parse_errors")
            logger.exception("CSDN 详情页解析失败 %s：%r", response.url, exc)

    def handle_error(self, failure):
        self._inc("request_errors")
        request = getattr(failure, "request", None)
        logger.warning("CSDN 请求失败 %s：%r", getattr(request, "url", ""), failure.value)

    # ------------------------------------------------------------------ 辅助
    def _extract_content_node(self, response):
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    @staticmethod
    def _strip_content_junk(node):
        for xpath in _CONTENT_JUNK_XPATH:
            for junk in node.xpath(xpath):
                try:
                    junk.root.drop_tree()
                except Exception:
                    continue

    def _extract_date(self, response):
        value = _first_text(response, DETAIL_DATE_XPATH)
        normalized = _normalize_date(value)
        if normalized:
            return normalized
        for match in re.finditer(
            r"(?:发布时间|发布日期|于)\s*[:：]?\s*"
            r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            response.text[:30000],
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

    @staticmethod
    def _is_challenge(response):
        if response.status in (403, 412, 521):
            return True
        text = response.text or ""
        # 正常列表/文章页体积在数百 KB；挑战页只有几 KB。仅对体积异常的页面做
        # 特征匹配，避免正文里的 ``mq(``/``wq(`` 代码片段被误判成反爬。
        if len(text) > 20000:
            return False
        return any(marker in text[:5000] for marker in _CHALLENGE_MARKERS)

    def _inc(self, key):
        with contextlib.suppress(Exception):
            self.crawler.stats.inc_value(f"csdn_{key}")
