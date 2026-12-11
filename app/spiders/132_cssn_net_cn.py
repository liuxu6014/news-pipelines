"""cssn.net.cn（中国标准服务网）独立 XPath 爬虫。

站点：https://www.cssn.net.cn/cssn
自包含全部抓取/解析逻辑，只依赖 scrapy 与 app.html_markdown，不继承任何项目级
通用爬虫基类。所有 HTML 解析均使用 ``response.xpath(...)``，不使用 CSS 选择器。

真实结构（2026-12 探测，样本见 run_state/probe/132_cssn_net_cn/）：

- 首页是 Nuxt SSR；站点没有新闻/公告栏目，实际内容为标准与技术法规信息库。
  首页与「技术法规」页枚举出的内容栏目包括国家标准、行业标准、地方标准、团体标准、
  国际标准（ISO/IEC/ASTM/SAE/DIN/KS）以及美/欧/日/俄/英/韩/瑞/印尼/越/南非技术法规。
- 列表数据由 JSON 接口提供：``/api/standards/?<filter>&orderby=-a101&page=N``，
  每页 20 条，``results[].yf001`` 即详情页 uid，``count`` 上限 10000。
  页面 HTML 的 ``__NUXT_DATA__`` 里 ``next`` 仅为 ``/standards/?page=N``（会丢筛选条件），
  因此分页 URL 按 filter 显式拼接，每栏目设安全上限并统计被截断页数。
  注意：匿名访问只开放每个筛选的前 5 页（100 条），第 6 页起接口返回 HTTP 403
  （body ``code=403``，提示登录后可看全部）。脚本把这类 403 计为
  ``anonymous_page_limit``，不伪造也不静默当成“无数据”。
- 详情页：``/cssn/productDetail/<32位uid>``，正文由三个 tab 区块组成：
  ``div.tab_info.tab_x1 .xinxi``（基本信息）、``tab_x2``（适用范围/摘要）、
  ``tab_x3``（研制信息）。侧栏「相似标准/计划/法规」、价格/购物车、导航、页脚
  均不属于正文，本脚本不取。
- 标题在 ``div.pd-head__main > h1``：``span.pd-h1__no`` 为标准号，
  ``div.pd-h1__title`` 为题名；中文题名（国际标准）在 ``ul.content-name``。
- 发布日期在 ``div.pd-info div.pd-fld[b='发布日期'] span.pd-fld__val``。
- 作者取「研制信息」里的「起 草 人」链接列表；站点没有时输出空字符串。
- 正文三个 tab 区块内没有 img；站点 logo 等 data URI 占位图不在正文区块内。
  若正文出现真实图片，只保留 http(s) 原始地址，过滤 data: 占位。
"""
import json
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import scrapy

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_UID_RE = re.compile(r"[0-9a-f]{32}")
_EMPTY_VALUE_RE = re.compile(r"^[\s\-—–_:：;；、,，.。]*$")
_CN_TITLE_PREFIX_RE = re.compile(r"^中文题名\s*[:：]\s*")
_TRACKING_KEYS = {"spss", "spm", "share", "share_token", "wxshare", "from", "source", "ref", "refer", "_t"}
_TRACKING_PREFIXES = ("utm_", "spss")

API_BASE = "https://www.cssn.net.cn/api"
API_PAGE_SIZE = 20
DETAIL_URL = "https://www.cssn.net.cn/cssn/productDetail/{uid}"
API_PAGE_URL = API_BASE + "/standards/?{query}&orderby=-a101&page={page}"
LIST_PAGE_URL = "https://www.cssn.net.cn/cssn/list?{query}&orderby=-a101"

# 真实栏目（首页 + /cssn/lex 页的栏目卡片枚举）。
SECTIONS = (
    ("国家标准", "a104=CN-GB"),
    ("行业标准", "sub_type=ST_N_CSIC"),
    ("地方标准", "sub_type=ST_N_DB"),
    ("团体标准", "a104=CN-TUANTI"),
    ("ISO标准", "a104=IX-ISO"),
    ("IEC标准", "a104=IX-IEC"),
    ("ASTM标准", "a104=US-ASTM"),
    ("SAE标准", "a104=US-SAE"),
    ("DIN标准", "a104=DE-DIN"),
    ("韩国标准", "a104=KR-KS"),
    ("美国技术法规", "a104=US-CFR"),
    ("欧洲技术法规", "a104=IX-EURLEX"),
    ("日本技术法规", "a104=JP-LEX"),
    ("俄罗斯技术法规", "a104=RU-LEX"),
    ("英国技术法规", "a104=GB-LEX"),
    ("韩国技术法规", "a104=KR-LEX"),
    ("瑞士技术法规", "a104=CH-LEX"),
    ("印尼技术法规", "a104=ID-LEX"),
    ("越南技术法规", "a104=VN-LEX"),
    ("南非技术法规", "a104=ZA-ACT"),
)

# ---- 详情页站点专属 XPath（依据真实 HTML）----
TITLE_NO_XPATH = (
    "//div[contains(@class,'pd-head__main')]"
    "/h1/span[contains(@class,'pd-h1__no')]//text()"
)
TITLE_NAME_XPATH = (
    "//div[contains(@class,'pd-head__main')]"
    "/h1/div[contains(@class,'pd-h1__title')]//text()"
)
TITLE_CN_XPATH = "//ul[contains(@class,'content-name')]//div//text()"
PUBLISH_XPATH = (
    "//div[contains(@class,'pd-info')]"
    "//div[contains(@class,'pd-fld')][b[normalize-space()='发布日期']]"
    "/span[contains(@class,'pd-fld__val')]//text()"
)
AUTHOR_LINK_XPATH = (
    "//div[contains(@class,'tab_x3')]"
    "//b[normalize-space()='起 草 人']/following-sibling::span//a/text()"
)
AUTHOR_TEXT_XPATH = (
    "//div[contains(@class,'tab_x3')]"
    "//b[normalize-space()='起 草 人']/following-sibling::span//text()"
)
CONTENT_BLOCKS = (
    ("基本信息", "tab_x1"),
    ("适用范围/摘要", "tab_x2"),
    ("研制信息", "tab_x3"),
)
CONTENT_BLOCK_XPATH = (
    "//div[contains(@class,'tab_info') and contains(@class,'{tag}')]"
    "/div[contains(@class,'xinxi')]"
)


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _join_text(nodes):
    return _clean(" ".join(value for value in nodes.getall() if value))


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
        parsed = datetime(year, month, day, hour, minute, second)
    except ValueError:
        return ""
    if match.group(4):
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    return parsed.strftime("%Y-%m-%d")


def _normalize_url(url):
    """去 fragment、去跟踪参数、统一末尾斜杠，用于文章/栏目 URL 去重。"""
    parsed = urlparse(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_KEYS
        and not any(key.lower().startswith(prefix) for prefix in _TRACKING_PREFIXES)
    ]
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            "",
            urlencode(query),
            "",
        )
    )


_SYNCED_SECTION_URLS = [
    'https://www.cssn.net.cn/cssn/lex',
    'https://www.cssn.net.cn/cssn/senior_search',
    'https://www.cssn.net.cn/cssn/batch',
    'https://www.cssn.net.cn/q',
    'https://www.cssn.net.cn/cssn/promote',
    'https://www.cssn.net.cn/cssn/index',
    'https://www.cssn.net.cn/cssn/list?a104=GB-BSI&orderby=-a101',
    'https://www.cssn.net.cn/cssn/list?a104=RU-GOST&orderby=-a101',
    'https://www.cssn.net.cn/cssn/list?a104=AU-AS&orderby=-a101',
    'https://www.cssn.net.cn/cssn/list?a104=CA-CSA&orderby=-a101',
    'https://www.cssn.net.cn/cssn/list?a104=US-ANSI&orderby=-a101',
    'https://www.cssn.net.cn/cssn/list?a104=NZ-NZS&orderby=-a101',
]

class XPathCssnNetCnSpider(scrapy.Spider):
    name = '132_cssn_net_cn'
    site_id = 'cssn.net.cn'
    site_name = '中国标准服务网'
    site_type = 'standard'
    language = 'zh-CN'
    source_title = 'cssn.net.cn'
    source_name = 'cssn.net.cn'
    source_category = '标准化管理'
    source_site = 'https://www.cssn.net.cn/cssn/index'
    allowed_domains = ['cssn.net.cn']
    entry_url = 'https://www.cssn.net.cn/cssn/index'
    section_urls = [LIST_PAGE_URL.format(query=query) for _, query in SECTIONS]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ['cssn.net.cn', '*.cssn.net.cn'],
        # 站点是 Nuxt SSR，列表 JSON 与详情 HTML 用普通请求即可拿到（curl 实测 200），
        # 不再配置 PLAYWRIGHT_HOSTS：该中间件会把 /api 的 JSON 当成网页渲染成 HTML，
        # 反而破坏列表解析。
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

    # 每栏目最多翻 200 页（20 条/页，即 4000 条），避免标准库无限翻页拖垮任务；
    # 达到上限时计入 sections_truncated 统计。
    max_pages_per_section = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_pages = set()

    async def start(self):
        # Scrapy 2.13+ 使用 async 生成器 start()（旧版 start_requests 不再被调用）。
        for section, query in SECTIONS:
            page_key = (query, 1)
            self._seen_pages.add(page_key)
            yield scrapy.Request(
                API_PAGE_URL.format(query=query, page=1),
                callback=self.parse,
                errback=self._on_error,
                headers={"Accept": "application/json"},
                meta={"section": section, "query": query, "page": 1},
            )

    def parse(self, response):
        """解析 /api/standards/ JSON 列表页并显式翻页。"""
        page = 1
        query = ""
        try:
            page = int(response.meta.get("page", 1))
            query = str(response.meta.get("query") or "")
            section = str(response.meta.get("section") or "")
            payload = json.loads(response.text)
            results = payload.get("results") or []
        except Exception as exc:
            self._inc("parse_errors")
            self.logger.warning("列表页解析失败 %s：%r", response.url, exc)
            return

        if not isinstance(results, list) or not results:
            self.logger.info("列表页无结果 section=%s page=%s url=%s", section, page, response.url)
            return

        for row in results:
            try:
                uid = str(row.get("yf001") or "").strip().lower()
                if not _UID_RE.fullmatch(uid):
                    self._inc("invalid_rows")
                    continue
                url = _normalize_url(DETAIL_URL.format(uid=uid))
                if url in self._seen_articles:
                    self._inc("duplicate_articles")
                    continue
                self._seen_articles.add(url)
                list_title = _clean(
                    " ".join(
                        part
                        for part in (row.get("a100"), row.get("a298") or row.get("a301"))
                        if part
                    )
                )
                meta = {
                    "section": section,
                    "query": query,
                    "list_title": list_title,
                    "list_date": row.get("a101") or "",
                    "source_category": row.get("a104name") or section,
                }
                yield scrapy.Request(
                    url,
                    callback=self.parse_detail,
                    errback=self._on_error,
                    meta=meta,
                )
            except Exception as exc:
                self._inc("row_errors")
                self.logger.warning("列表条目解析失败 url=%s：%r", response.url, exc)

        try:
            total = int(payload.get("count") or 0)
        except (TypeError, ValueError):
            total = 0
        total_pages = (total + API_PAGE_SIZE - 1) // API_PAGE_SIZE if total else page
        next_page = page + 1
        if next_page <= total_pages and page < self.max_pages_per_section:
            page_key = (query, next_page)
            if page_key not in self._seen_pages:
                self._seen_pages.add(page_key)
                yield scrapy.Request(
                    API_PAGE_URL.format(query=query, page=next_page),
                    callback=self.parse,
                    errback=self._on_error,
                    headers={"Accept": "application/json"},
                    meta={"section": section, "query": query, "page": next_page},
                )
        elif page >= self.max_pages_per_section and total_pages > self.max_pages_per_section:
            self._inc("sections_truncated")
            self.logger.warning(
                "栏目分页达到上限被截断 section=%s query=%s cap=%s total_pages=%s",
                section,
                query,
                self.max_pages_per_section,
                total_pages,
            )

    def parse_detail(self, response):
        """解析标准详情页三个正文区块。"""
        try:
            title = self._extract_title(response)
            publish_time = self._extract_publish_time(response)
            author = self._extract_author(response)
            content_text, content_md, content_html = self._extract_content(response)

            if len(content_text) < 80:
                self._inc("dropped_short_content")
                self.logger.info(
                    "正文过短丢弃 url=%s len=%s", response.url, len(content_text)
                )
                return

            # 只保留可访问的 http(s) 图片，过滤 data: 占位图，避免把 base64 写进库。
            images = [
                image_url
                for image_url in html_images(content_html, response.url)
                if image_url.lower().startswith(("http://", "https://"))
            ]
            yield {
                "title": title[:300],
                "url": response.url,
                "content": content_text,
                "content_md": content_md,
                "summary": content_text[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "author": author,
                "source": self.source_name,
                "source_site": self.source_site,
                "source_category": (
                    response.meta.get("source_category") or self.source_category
                ),
                "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:
            self._inc("detail_errors")
            self.logger.warning("详情页解析失败 %s：%r", response.url, exc)

    def _extract_title(self, response):
        std_no = _join_text(response.xpath(TITLE_NO_XPATH))
        name = _join_text(response.xpath(TITLE_NAME_XPATH))
        cn_title = _join_text(response.xpath(TITLE_CN_XPATH))
        cn_title = _CN_TITLE_PREFIX_RE.sub("", cn_title).strip()
        if cn_title:
            name = cn_title
        title = _clean(" ".join(part for part in (std_no, name) if part))
        return title or _clean(response.meta.get("list_title"))

    def _extract_publish_time(self, response):
        for value in response.xpath(PUBLISH_XPATH).getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
        # 列表 API 的 a101 就是发布日期，作为站点级兜底（不跨站套用）。
        return _normalize_date(response.meta.get("list_date"))

    def _extract_author(self, response):
        names = []
        for value in response.xpath(AUTHOR_LINK_XPATH).getall():
            name = _clean(value)
            if name and not _EMPTY_VALUE_RE.match(name):
                names.append(name)
        if not names:
            for value in response.xpath(AUTHOR_TEXT_XPATH).getall():
                name = _clean(value)
                if name and not _EMPTY_VALUE_RE.match(name):
                    names.append(name)
        return "、".join(names)[:500]

    def _extract_content(self, response):
        """只取三个正文 tab 区块，绝不使用“最长文本节点”兜底。"""
        text_parts = []
        md_parts = []
        html_parts = []
        for label, tag in CONTENT_BLOCKS:
            nodes = response.xpath(CONTENT_BLOCK_XPATH.format(tag=tag))
            if not nodes:
                continue
            block = nodes[0]
            block_text = _node_text(block)
            if not block_text:
                continue
            block_html = _node_html(block)
            text_parts.append(f"{label}：{block_text}")
            block_md = html_to_markdown(block_html, response.url)
            if block_md:
                md_parts.append(f"## {label}\n\n{block_md}")
            html_parts.append(block_html)
        return "\n\n".join(text_parts), "\n\n".join(md_parts), "\n".join(html_parts)

    def _on_error(self, failure):
        request = failure.request
        response = getattr(failure.value, "response", None)
        status = getattr(response, "status", None)
        if status == 403 and "/api/standards/" in (request.url or ""):
            # 匿名访问的固定限制：每个筛选第 6 页起 403，登录后才可继续。
            self._inc("anonymous_page_limit")
            self.logger.info(
                "列表接口匿名分页被限制（仅前 5 页） url=%s", request.url
            )
        else:
            self.logger.warning("请求失败 %s：%r", request.url, failure.value)
        self._inc("request_errors")

    def _inc(self, key, count=1):
        stats = getattr(self.crawler, "stats", None)
        if stats is not None:
            stats.inc_value(key, count=count)
