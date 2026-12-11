"""青海省国有资产监督管理委员会（gzw.qinghai.gov.cn）独立 XPath 爬虫。

站点真实结构（已用无头浏览器实测）：
- 栏目页为 ``/cate/<name>.htm``，列表容器 ``ul#list-content``，每项
  ``li > span.article-title > a`` + ``span.pull-right``（发布日期）。
- 栏目页内联脚本带 ``totalCounts`` 与 ``cid``，文章列表由
  ``GET /cate/list?currentPage=N&pageSize=M&cid=<cid>`` 返回 JSON 分页。
- 详情页为 ``/cont/YYYY/MM/DD/<id>.htm``，正文容器
  ``div.news-content > div.cnt``，标题 ``div.news-content > h1.title``，
  发布时间/来源在 ``div.news-content > div.info``。

站点入口被瑞数（RiverSecurity）WAF 保护：直接 HTTP 请求返回 412 + JS 挑战。
本脚本在启动时用 Playwright 自带 chromium 执行一次挑战、取出 WAF Cookie，之后用
Scrapy 携带这些 Cookie 请求分页 JSON 与详情页；Cookie 失效（412/502）时自动重新获取。
仅使用 XPath 解析 HTML，不继承任何项目级基类，全部逻辑自包含在本文件。
"""
import asyncio
import concurrent.futures
import contextlib
import json
import re
import sys
import time
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import scrapy
from lxml import etree
from lxml import html as lxml_html
from scrapy import signals

from app.html_markdown import html_images, html_to_markdown

_SPACE_RE = re.compile(r"\s+")
_BINARY_EXT = re.compile(
    r"\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|rar|7z|jpg|jpeg|png|gif|mp4|mp3|wav)(\?.*)?$",
    re.I,
)
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_ARTICLE_PATH_RE = re.compile(r"^/cont/\d{4}/\d{2}/\d{2}/[^/]+\.s?html?$", re.I)
_URL_DATE_RE = re.compile(r"/cont/(20\d{2})/(\d{2})/(\d{2})/")
_TRACKING_PREFIX = ("utm_", "spss", "share_token", "from", "source", "timestamp")

API_BASE = "http://gzw.qinghai.gov.cn/cate/list"
PAGE_SIZE = 50
MAX_PAGES_PER_SECTION = 200
MIN_CONTENT_LENGTH = 80

# 详情页真实容器（按优先级）。
DETAIL_TITLE_XPATH = (
    "//div[contains(@class,'news-content')]/h1[contains(@class,'title')]//text()",
    "//h1[contains(@class,'title')]//text()",
    "//meta[@property='og:title']/@content",
)
DETAIL_CONTENT_XPATH = (
    "//div[contains(@class,'news-content')]/div[contains(@class,'cnt')]",
    "//div[contains(@class,'news-content')]",
)
DETAIL_INFO_XPATH = (
    "//div[contains(@class,'news-content')]/div[contains(@class,'info')]//text()",
    "//div[contains(@class,'info')]//text()",
)
DETAIL_DATE_XPATH = (
    "//meta[@property='article:published_time']/@content",
    "//meta[@name='PubDate']/@content",
    "//meta[@name='pubdate']/@content",
    "//meta[@name='dc.date']/@content",
    "//time/@datetime",
)

# 正文容器兜底清理：剔除导航、侧栏、页脚、相关阅读、推荐位、评论等区块。
_JUNK_CLASS_TOKENS = (
    "nav", "aside", "footer", "sidebar", "side-bar", "related", "recommend",
    "comment", "share", "breadcrumb", "position", "print", "advert", "banner",
    "toolbar", "tools",
)

# (栏目 URL, 栏目名, 列表接口 cid)。cid 均为站点栏目页实测值
# （省属企业子站的 cid 已通过 /cate/list 接口逐一核对到对应企业文章）。
SECTIONS = (
    ("http://gzw.qinghai.gov.cn/cate/guoziyaowen.htm", "国资要闻", 54),
    ("http://gzw.qinghai.gov.cn/cate/tongzhi.htm", "通知公告", 2),
    ("http://gzw.qinghai.gov.cn/cate/qingghaiyaowen.htm", "青海要闻", 55),
    ("http://gzw.qinghai.gov.cn/cate/guoneiyaowen.htm", "国内要闻", 67),
    ("http://gzw.qinghai.gov.cn/cate/meitishijiao.htm", "媒体视角", 57),
    ("http://gzw.qinghai.gov.cn/cate/zhengcejiedu.htm", "政策解读", 58),
    ("http://gzw.qinghai.gov.cn/cate/gongshigonggao.htm", "公示公告", 59),
    ("http://gzw.qinghai.gov.cn/cate/guoqizhaopin.htm", "国企招聘", 75),
    ("http://gzw.qinghai.gov.cn/cate/shengshuqiye.htm", "国企动态", 11),
    ("http://gzw.qinghai.gov.cn/cate/gov.htm", "中国政府网信息", 53),
    ("http://gzw.qinghai.gov.cn/cate/zhengce.htm", "政策", 42),
    ("http://gzw.qinghai.gov.cn/cate/renshirenmian.htm", "人事任免", 43),
    ("http://gzw.qinghai.gov.cn/cate/guifanxingwenjian.htm", "规范性文件", 46),
    ("http://gzw.qinghai.gov.cn/cate/mubiaozeren.htm", "目标责任考核", 44),
    ("http://gzw.qinghai.gov.cn/cate/caizhengyujuesuan.htm", "财政预决算", 45),
    ("http://gzw.qinghai.gov.cn/cate/guozijianguan.htm", "国资监管", 32),
    ("http://gzw.qinghai.gov.cn/cate/guoqidangjian.htm", "国企党建", 56),
    ("http://gzw.qinghai.gov.cn/cate/guoqigaige.htm", "国企改革", 34),
    ("http://gzw.qinghai.gov.cn/cate/chanquanguanli.htm", "产权管理", 33),
    ("http://gzw.qinghai.gov.cn/cate/caijianyunxing.htm", "财监运行", 32),
    ("http://gzw.qinghai.gov.cn/cate/yejikaohe.htm", "业绩考核", 35),
    ("http://gzw.qinghai.gov.cn/cate/ldbzrcjs.htm", "领导班子和人才建设", 36),
    ("http://gzw.qinghai.gov.cn/cate/jianduxuncha.htm", "监督巡察", 39),
    ("http://gzw.qinghai.gov.cn/cate/shehuizeren.htm", "社会责任", 40),
    ("http://gzw.qinghai.gov.cn/cate/shujubaogao.htm", "国资数据", 60),
    ("http://gzw.qinghai.gov.cn/cate/kejichuangxin.htm", "科技创新", 69),
    ("http://gzw.qinghai.gov.cn/cate/xibukuangye.htm", "西部矿业", 11),
    ("http://gzw.qinghai.gov.cn/cate/qinghaiguotou.htm", "青海国投", 13),
    ("http://gzw.qinghai.gov.cn/cate/qinghaijiaokong.htm", "青海交控", 14),
    ("http://gzw.qinghai.gov.cn/cate/qinghainengyuan.htm", "青海能源", 15),
    ("http://gzw.qinghai.gov.cn/cate/shuidianjituan.htm", "水电集团", 16),
    ("http://gzw.qinghai.gov.cn/cate/sanjiangjituan.htm", "三江集团", 17),
    ("http://gzw.qinghai.gov.cn/cate/qinghaichuangan.htm", "青海创安", 18),
    ("http://gzw.qinghai.gov.cn/cate/wuchuanjituan.htm", "物产集团", 20),
    ("http://gzw.qinghai.gov.cn/cate/qingyunjituan.htm", "青运集团", 21),
    ("http://gzw.qinghai.gov.cn/cate/qinghainengtou.htm", "青海能投", 22),
    ("http://gzw.qinghai.gov.cn/cate/jinkezangyao.htm", "金诃藏药", 23),
    ("http://gzw.qinghai.gov.cn/cate/jidiankonggu.htm", "机电控股", 24),
    ("http://gzw.qinghai.gov.cn/cate/qingpengjituan.htm", "青鹏集团", 25),
    ("http://gzw.qinghai.gov.cn/cate/huagongcailiao.htm", "化工材料", 26),
    ("http://gzw.qinghai.gov.cn/cate/shenglibingguan.htm", "胜利宾馆", 27),
    ("http://gzw.qinghai.gov.cn/cate/liangshijituan.htm", "青粮集团", 28),
    ("http://gzw.qinghai.gov.cn/cate/qinghaiguoke.htm", "青海国科", 29),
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


def _normalize_url(url):
    """去掉 fragment、跟踪参数，统一主机大小写与目录末尾斜杠。"""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith(_TRACKING_PREFIX)
    ]
    path = parsed.path or "/"
    if path != "/" and not path.endswith("/") and not re.search(r"\.[a-z0-9]{2,5}$", path, re.I):
        path += "/"
    return urlunparse((parsed.scheme, parsed.netloc.lower(), path, "", urlencode(query), ""))


def _is_article_url(url):
    parsed = urlparse(url)
    path = parsed.path or ""
    if _BINARY_EXT.search(path):
        return False
    return bool(_ARTICLE_PATH_RE.match(path))


def _fragment_is_junk(element):
    marker = f"{element.get('class') or ''} {element.get('id') or ''}".lower()
    if not marker.strip():
        return False
    return any(token in marker for token in _JUNK_CLASS_TOKENS)


def _clean_fragment_html(html_fragment):
    """复制正文 HTML 并剔除导航/侧栏/推荐/评论等无关区块。"""
    if not html_fragment:
        return ""
    try:
        root = lxml_html.fragment_fromstring(html_fragment, create_parent="div")
    except (etree.ParserError, ValueError):
        return html_fragment
    for element in list(root.iterdescendants()):
        tag = (element.tag or "").lower() if isinstance(element.tag, str) else ""
        if tag in ("script", "style", "noscript", "nav", "aside", "footer", "iframe", "form"):
            _drop_element(element)
            continue
        classes = (element.get("class") or "").split()
        # 兜底容器 div.news-content 里的标题/发布时间条不属于正文。
        if (tag == "h1" and "title" in classes) or "info" in classes:
            _drop_element(element)
            continue
        if _fragment_is_junk(element):
            _drop_element(element)
    return lxml_html.tostring(root, encoding="unicode", method="html")


def _drop_element(element):
    parent = element.getparent()
    if parent is not None:
        parent.remove(element)


def _fragment_text(html_fragment):
    if not html_fragment:
        return ""
    selector = scrapy.Selector(text=html_fragment)
    parts = selector.xpath(
        "//text()[not(ancestor::script) and not(ancestor::style) and not(ancestor::noscript)]"
    ).getall()
    return _clean(" ".join(parts))


_SYNCED_SECTION_URLS = [
    'http://gzw.qinghai.gov.cn/',
]

class XPathGzwQinghaiGovCnSpider(scrapy.Spider):
    name = "111_gzw_qinghai_gov_cn"
    site_id = "gzw.qinghai.gov.cn"
    site_name = "青海省国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "青海省国有资产监督管理委员会"
    source_name = "青海省国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = "http://gzw.qinghai.gov.cn/"
    allowed_domains = ["gzw.qinghai.gov.cn"]
    entry_url = "http://gzw.qinghai.gov.cn/"
    section_urls = [section[0] for section in SECTIONS]
    start_urls = section_urls
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # 412/502 由 callback 自行处理并重试。
    handle_httpstatus_list = [400, 403, 412, 502]

    custom_settings = {
        # 仅放行目标主机；不再扩散到整个 qinghai.gov.cn。
        "SSRF_ALLOWED_HOSTS": ["gzw.qinghai.gov.cn"],
        "LOG_LEVEL": "INFO",
        # 实测 robots.txt 无规则（后端 404），且 WAF 会对该请求返回 502；不依赖它。
        "ROBOTSTXT_OBEY": False,
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,
        "DOWNLOAD_DELAY": 0.5,
        "DOWNLOAD_TIMEOUT": 60,
        "RETRY_TIMES": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "DEFAULT_REQUEST_HEADERS": {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._seen_articles = set()
        self._seen_sections = set()
        self._waf_cookies = {}
        self._cookies_at = 0.0
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def _on_spider_closed(self, spider, reason):
        self._executor.shutdown(wait=False, cancel_futures=True)

    # ---- 启动：取 WAF Cookie 后按栏目分页接口抓取 ----
    async def start(self):
        loop = asyncio.get_running_loop()
        try:
            self._waf_cookies = await loop.run_in_executor(self._executor, self._acquire_waf_cookies)
        except Exception as exc:
            self.logger.warning("WAF Cookie 获取失败，将尝试无 Cookie 直连：%r", exc)
        self._cookies_at = time.monotonic()
        self.logger.info("WAF cookies: %d 个", len(self._waf_cookies))
        for section_url, section_name, cid in SECTIONS:
            normalized = _normalize_url(section_url)
            if not normalized or normalized in self._seen_sections:
                continue
            self._seen_sections.add(normalized)
            yield self._api_request(cid, 1, section_name, 0)

    def _api_request(self, cid, page_no, section_name, retry_no):
        url = f"{API_BASE}?currentPage={page_no}&pageSize={PAGE_SIZE}&cid={cid}"
        return scrapy.Request(
            url,
            callback=self.parse_api,
            errback=self._on_request_error,
            cookies=dict(self._waf_cookies),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Referer": self.entry_url,
                "Accept": "application/json, text/javascript, */*; q=0.01",
            },
            meta={
                "cid": cid,
                "page_no": page_no,
                "section_name": section_name,
                "api_retry": retry_no,
            },
            dont_filter=True,
        )

    # ---- 栏目分页 JSON ----
    def parse_api(self, response):
        meta = response.meta
        cid = meta["cid"]
        page_no = meta["page_no"]
        section_name = meta["section_name"]
        retry_no = int(meta.get("api_retry", 0))
        try:
            payload = self._parse_json_payload(response)
        except Exception as exc:
            payload = None
            self.logger.warning("栏目 %s 第 %s 页 JSON 解析失败：%r", section_name, page_no, exc)
        if payload is None:
            self._inc("api_errors")
            if retry_no < 2 and self._refresh_waf_cookies():
                yield self._api_request(cid, page_no, section_name, retry_no + 1)
            return
        data = payload.get("data") or {}
        records = data.get("records") or []
        total = int(data.get("total") or 0)
        pages = int(data.get("pages") or 0)
        # 接口可能钳制 pageSize，缺 pages 时按接口实际返回的 size 计算，避免漏页。
        page_size = int(data.get("size") or PAGE_SIZE)
        if not pages and total and page_size > 0:
            pages = (total + page_size - 1) // page_size
        self._inc("api_pages")
        self.logger.info(
            "栏目 %s 第 %s/%s 页：%d 条（总数 %d）", section_name, page_no, pages, len(records), total
        )
        for record in records:
            try:
                article_url = _normalize_url(urljoin(response.url, record.get("url") or ""))
                title = _clean(record.get("title"))
                publish_at = _normalize_date(record.get("publishAt"))
            except Exception as exc:
                self._inc("api_record_errors")
                self.logger.warning("栏目 %s 记录解析失败：%r", section_name, exc)
                continue
            if not article_url or not _is_article_url(article_url):
                continue
            if article_url in self._seen_articles:
                continue
            self._seen_articles.add(article_url)
            yield scrapy.Request(
                article_url,
                callback=self.parse_detail,
                errback=self._on_request_error,
                cookies=dict(self._waf_cookies),
                headers={"Referer": self.entry_url},
                meta={
                    "list_title": title,
                    "publish_at": publish_at,
                    "section_name": section_name,
                    "detail_retry": 0,
                },
            )
        if page_no < pages and page_no < MAX_PAGES_PER_SECTION:
            yield self._api_request(cid, page_no + 1, section_name, 0)
        elif pages > MAX_PAGES_PER_SECTION and page_no == MAX_PAGES_PER_SECTION:
            self._inc("pages_truncated")
            self.logger.warning(
                "栏目 %s 分页超过上限 %s，已截断", section_name, MAX_PAGES_PER_SECTION
            )

    def _parse_json_payload(self, response):
        text = (response.text or "").strip()
        if not text.startswith("{"):
            # 少数情况下中间件/浏览器把 JSON 包进了 <pre>。
            pre = "".join(response.xpath("//pre//text()").getall()).strip()
            text = pre or text
        if not text.startswith("{"):
            return None
        payload = json.loads(text)
        if not isinstance(payload, dict) or payload.get("error") not in (0, "0", None):
            return None
        return payload

    # ---- 详情页 ----
    def parse_detail(self, response):
        meta = response.meta
        title_hint = _clean(meta.get("list_title"))
        retry_no = int(meta.get("detail_retry", 0))
        try:
            if response.status in (400, 403, 412, 502) or self._looks_like_challenge(response):
                self._inc("detail_challenges")
                self.logger.warning(
                    "详情页被 WAF 拦截 status=%s len=%s %s",
                    response.status,
                    len(response.body),
                    response.url,
                )
                if retry_no < 2 and self._refresh_waf_cookies():
                    yield self._detail_request(response.url, meta, retry_no + 1)
                return
            item = self._extract_detail(response, title_hint)
        except Exception as exc:
            self._inc("detail_errors")
            self.logger.warning("详情解析失败 %s：%r", response.url, exc)
            return
        if item is None:
            return
        self._inc("items_yielded")
        yield item

    def _detail_request(self, url, meta, retry_no):
        new_meta = dict(meta)
        new_meta["detail_retry"] = retry_no
        return scrapy.Request(
            url,
            callback=self.parse_detail,
            errback=self._on_request_error,
            cookies=dict(self._waf_cookies),
            headers={"Referer": self.entry_url},
            meta=new_meta,
            dont_filter=True,
        )

    def _extract_detail(self, response, title_hint):
        title = _first_text(response, DETAIL_TITLE_XPATH) or title_hint
        if not title:
            # <title> 形如 “标题—站点名”，仅在该兜底分支去掉站点后缀。
            title = _clean(response.xpath("string(//title)").get()).split("—")[0].strip()
        title = title or title_hint
        content_node = self._extract_content_node(response)
        if content_node is None:
            self._inc("dropped_no_content")
            self.logger.warning("未命中正文容器，跳过：%s", response.url)
            return None
        content_html = _clean_fragment_html(content_node.get() or "")
        content = _fragment_text(content_html)
        if len(content) < MIN_CONTENT_LENGTH:
            self._inc("dropped_short_content")
            self.logger.warning(
                "正文过短（%d 字符），跳过：%s", len(content), response.url
            )
            return None
        content_md = html_to_markdown(content_html, response.url)
        images = html_images(content_html, response.url)
        info_text = _clean(" ".join(response.xpath(" | ".join(DETAIL_INFO_XPATH)).getall()))
        publish_time = self._extract_date(response, info_text)
        author = self._extract_author(info_text)
        source = self._extract_source(info_text) or self.source_name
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
            "source": source,
            "source_site": self.source_site,
            "source_category": self.source_category,
            "domain": (urlparse(response.url).hostname or "").lower().removeprefix("www."),
        }

    def _extract_content_node(self, response):
        # 站点真实正文容器优先；仅在主容器缺失时才退回 news-content 外壳。
        for xpath in DETAIL_CONTENT_XPATH:
            nodes = response.xpath(xpath)
            if nodes:
                return nodes[0]
        return None

    def _extract_date(self, response, info_text):
        normalized = _normalize_date(info_text)
        if normalized:
            return normalized
        normalized = _first_text(response, DETAIL_DATE_XPATH)
        normalized = _normalize_date(normalized)
        if normalized:
            return normalized
        normalized = _normalize_date(response.meta.get("publish_at"))
        if normalized:
            return normalized
        match = _URL_DATE_RE.search(urlparse(response.url).path or "")
        if match:
            year, month, day = match.group(1), match.group(2), match.group(3)
            return f"{year}-{month}-{day}"
        return ""

    @staticmethod
    def _extract_author(info_text):
        match = re.search(r"作者\s*[:：]\s*([^\s，,；;、|]+)", info_text or "")
        return _clean(match.group(1)) if match else ""

    @staticmethod
    def _extract_source(info_text):
        match = re.search(r"来源\s*[:：]\s*([^\s，,；;、|]+)", info_text or "")
        return _clean(match.group(1)) if match else ""

    @staticmethod
    def _looks_like_challenge(response):
        # 瑞数挑战壳只有 ~2-3KB；真实详情页 >50KB，页面里也会残留
        # ``document.createElement("section")`` 的 IE 条件注释，不能据此误判。
        if len(response.body or b"") >= 8000:
            return False
        text = response.text[:4000] if response.text else ""
        return "$_ts" in text or "document.createElement(\"section\")" in text

    # ---- 通用 ----
    def _on_request_error(self, failure):
        self._inc("request_errors")
        self.logger.warning("请求失败 %s：%r", failure.request.url, failure.value)

    def _inc(self, key):
        stats = getattr(getattr(self, "crawler", None), "stats", None)
        if stats is not None:
            stats.inc_value(f"qinghai/{key}")

    def _refresh_waf_cookies(self):
        now = time.monotonic()
        if self._waf_cookies and now - self._cookies_at < 5:
            return False
        try:
            cookies = self._executor.submit(self._acquire_waf_cookies).result(timeout=120)
        except Exception as exc:
            self.logger.warning("WAF Cookie 刷新失败：%r", exc)
            return False
        if not cookies:
            return False
        self._waf_cookies = cookies
        self._cookies_at = now
        self._inc("cookie_refreshes")
        return True

    def _acquire_waf_cookies(self):
        """用 Playwright 自带 chromium 执行瑞数挑战，返回可复用的 Cookie。

        实测：入口首页/栏目页会随机返回 502 或 412（瑞数挑战），首个上下文 502 时
        换一个新上下文重试通常就能拿到 412 并执行挑战 JS；栏目页挑战成功后种下的
        Cookie 可被后续 Scrapy 请求复用。
        """
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        from playwright.sync_api import sync_playwright

        probe_urls = [SECTIONS[0][0], SECTIONS[1][0], self.entry_url]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            try:
                for index in range(4):
                    probe_url = probe_urls[index % len(probe_urls)]
                    context = browser.new_context(
                        user_agent=self.custom_settings["USER_AGENT"],
                        viewport={"width": 1366, "height": 900},
                        locale="zh-CN",
                    )
                    try:
                        page = context.new_page()
                        with contextlib.suppress(Exception):
                            page.goto(probe_url, timeout=45000, wait_until="commit")
                        for _ in range(12):
                            cookies = {}
                            with contextlib.suppress(Exception):
                                page.wait_for_timeout(1000)
                                cookies = {
                                    item["name"]: item["value"]
                                    for item in context.cookies()
                                }
                            if len(cookies) >= 2:
                                self.logger.info(
                                    "WAF 挑战通过（%s，attempt=%s）", probe_url, index + 1
                                )
                                return cookies
                    finally:
                        with contextlib.suppress(Exception):
                            context.close()
                    time.sleep(1)
                return {}
            finally:
                browser.close()
