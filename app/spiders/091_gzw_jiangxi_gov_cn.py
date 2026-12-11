"""江西省国有资产监督管理委员会（政策机构）独立 XPath 爬虫。

站点：http://gzw.jiangxi.gov.cn/
本脚本自包含全部抓取/解析逻辑，仅依赖 scrapy、lxml 与 app.html_markdown
（HTML→Markdown / 纯文本 / 图片），不继承任何项目级通用爬虫基类。
所有 HTML 解析均通过 ``response.xpath(...)`` 完成，不使用 CSS 选择器。

真实页面结构（2026-12-11 探测，样例已保存到
run_state/probe/091_gzw_jiangxi_gov_cn/）：

* 栏目列表页样例：http://gzw.jiangxi.gov.cn/jxsgzw/gzyw/index.html
* 列表分页接口：POST http://gzw.jiangxi.gov.cn/queryList
  表单字段：current / unitid=309449 / webSiteCode[]=jxsgzw /
  channelCode[]=gzyw / perPage=15 / pageSize=15 ...
  返回 JSON：``data.total`` / ``data.rows`` / ``data.results[].source``，
  source 内含 title、showTitle、pubDate、contentSource、urls(pc)。
* 详情页样例：
  http://gzw.jiangxi.gov.cn/jxsgzw/gzyw/content/content_2130110549407567872.html
  http://gzw.jiangxi.gov.cn/jxsgzw/gfxwj121/pc/content/content_2104815735089475584.html
* 详情结构：
  - 标题：``//td[contains(@class,'title')]/h5//text()``
    （兜底 ``//meta[@name='ArticleTitle']/@content``）
  - 发布时间：``//meta[@name='PubDate']/@content``
    （兜底头部“更新时间：...”文本）
  - 信息来源：``//meta[@name='ContentSource']/@content``
  - 正文：``//td[contains(@class,'bt_content')]//div[@id='zoom']``
  - 作者：站点页面未提供“作者”字段，author 输出空字符串，不编造；
    仅当详情头部元数据单元格显式出现“作者：”时才提取，且不扫描正文。
"""
import contextlib
import json
import math
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import scrapy
from lxml import etree
from lxml import html as lxml_html

from app.html_markdown import html_images, html_plain_text, html_to_markdown

_SITE_ROOT = "http://gzw.jiangxi.gov.cn/"
_LIST_API = "http://gzw.jiangxi.gov.cn/queryList"
_DEFAULT_UNITID = "309449"
_PER_PAGE = 15
# 详情 URL 已由精确正则限定为 content_<id>.html，正文低于该长度才视为解析失败；
# 阈值过高会误丢“任职通知”等确实很短但合法的公告正文。
_MIN_CONTENT_LENGTH = 30

# 站点真实新闻/公告/政策/动态/要闻类栏目（channel_code, 栏目名, 栏目列表页）。
# 依据：首页/栏目页内嵌的站点栏目清单（每项含 code、showName、articleCount、urls.pc）
# 与 queryList 接口实测结果。清单中 articleCount>0 的正文类栏目补齐；
# 机构设置、领导之窗、留言选登、问卷调查、常见问题、公众参与统计、招聘/招考、
# 信息公开指南等纯服务或非新闻栏目不纳入，避免把导航/服务页当新闻栏目。
_SECTION_CONFIG = (
    ("gzyw", "国资要闻", "http://gzw.jiangxi.gov.cn/jxsgzw/gzyw/index.html"),
    ("sfyw", "省府要闻", "http://gzw.jiangxi.gov.cn/jxsgzw/sfyw/index.html"),
    ("gwyxx", "国务院信息", "http://gzw.jiangxi.gov.cn/jxsgzw/gwyxx/index.html"),
    ("tzgg966", "通知公告", "http://gzw.jiangxi.gov.cn/jxsgzw/tzgg966/index.html"),
    ("zjdt", "职教动态", "http://gzw.jiangxi.gov.cn/jxsgzw/zjdt/index.html"),
    ("gyjj", "国有经济", "http://gzw.jiangxi.gov.cn/jxsgzw/gyjj/index.html"),
    ("wjjd", "文件解读", "http://gzw.jiangxi.gov.cn/jxsgzw/wjjd/index.html"),
    ("gfxwj121", "规范性文件", "http://gzw.jiangxi.gov.cn/jxsgzw/gfxwj121/pc/list.html"),
    ("zcwj126", "政策文件", "http://gzw.jiangxi.gov.cn/jxsgzw/zcwj126/pc/list.html"),
    ("zctj", "政策图解", "http://gzw.jiangxi.gov.cn/jxsgzw/zctj/index.html"),
    ("czzj", "财政预决算", "http://gzw.jiangxi.gov.cn/jxsgzw/czzj/index.html"),
    ("jyta", "建议提案", "http://gzw.jiangxi.gov.cn/jxsgzw/jyta/index.html"),
    ("jytab124", "办理结果", "http://gzw.jiangxi.gov.cn/jxsgzw/jytab124/pc/list.html"),
    ("rsrm", "人事任免", "http://gzw.jiangxi.gov.cn/jxsgzw/rsrm/pc/list.html"),
    ("rsxx122", "人事信息", "http://gzw.jiangxi.gov.cn/jxsgzw/rsxx122/pc/list.html"),
    ("gcjs", "公共资源配置", "http://gzw.jiangxi.gov.cn/jxsgzw/gcjs/index.html"),
    ("ghjh122", "规划计划", "http://gzw.jiangxi.gov.cn/jxsgzw/ghjh122/pc/list.html"),
    ("qdgk", "清单公开", "http://gzw.jiangxi.gov.cn/jxsgzw/qdgk/index.html"),
    ("zysx", "重要事项", "http://gzw.jiangxi.gov.cn/jxsgzw/zysx/index.html"),
    ("gzdt122", "工作动态", "http://gzw.jiangxi.gov.cn/jxsgzw/gzdt122/pc/list.html"),
    ("lzyw", "廉政要闻", "http://gzw.jiangxi.gov.cn/jxsgzw/lzyw/index.html"),
    # 站点栏目清单中仍有正文、但此前遗漏的栏目（articleCount 见行尾注释）。
    ("xxjl", "学习交流", "http://gzw.jiangxi.gov.cn/jxsgzw/xxjl/index.html"),  # 152
    ("gzdt", "工作动态", "http://gzw.jiangxi.gov.cn/jxsgzw/gzdt/index.html"),  # 122
    ("gzflyxcgl", "工资福利与薪酬管理", "http://gzw.jiangxi.gov.cn/jxsgzw/gzflyxcgl/index.html"),  # 49
    ("xsdgpxf", "新时代赣鄱先锋", "http://gzw.jiangxi.gov.cn/jxsgzw/xsdgpxf/index.html"),  # 42
    ("fzjszl", "法治建设专栏", "http://gzw.jiangxi.gov.cn/jxsgzw/fzjszl/index.html"),  # 38
    ("yjzj", "意见征集", "http://gzw.jiangxi.gov.cn/jxsgzw/yjzj/index.html"),  # 21
    (
        "jxsgzxtgqggjyzk",
        "国企改革经验专刊",
        "http://gzw.jiangxi.gov.cn/jxsgzw/jxsgzxtgqggjyzk/index.html",
    ),  # 21
    ("zxft", "在线访谈", "http://gzw.jiangxi.gov.cn/jxsgzw/zxft/index.html"),  # 20
    ("pgzl", "曝光专栏", "http://gzw.jiangxi.gov.cn/jxsgzw/pgzl/index.html"),  # 17
    ("xxgkn120", "年度报告", "http://gzw.jiangxi.gov.cn/jxsgzw/xxgkn120/pc/list.html"),  # 17
    ("wzgzn121", "网站工作年报", "http://gzw.jiangxi.gov.cn/jxsgzw/wzgzn121/pc/list.html"),  # 8
    ("jyyjkh", "经营业绩考核", "http://gzw.jiangxi.gov.cn/jxsgzw/jyyjkh/pc/list.html"),  # 6
)

# 站点专属 XPath（来自真实详情页）。
TITLE_XPATHS = (
    "//td[contains(@class,'title')]/h5//text()",
    "//meta[@name='ArticleTitle']/@content",
    "//h1//text()",
)
CONTENT_XPATHS = (
    "//td[contains(@class,'bt_content')]//div[@id='zoom']",
    "//td[contains(@class,'bt_content')]",
    "//div[@id='zoom']",
)
DATE_XPATHS = (
    "//meta[@name='PubDate']/@content",
    # 更新时间/发布时间只认头部短元数据行，排除正文表格，避免把正文里的历史日期当发布时间。
    "//td[contains(normalize-space(.),'更新时间')"
    " and not(.//div[@id='zoom']) and not(contains(@class,'bt_content'))]//text()",
    "//td[contains(normalize-space(.),'发布时间')"
    " and not(.//div[@id='zoom']) and not(contains(@class,'bt_content'))]//text()",
)
SOURCE_XPATHS = (
    "//meta[@name='ContentSource']/@content",
    "//td[contains(normalize-space(.),'信息来源')]//text()",
)
AUTHOR_XPATHS = (
    # 只在详情头部的短元数据单元格里找“作者”，排除正文表格（含 #zoom 或超长文本），
    # 防止把正文引用里的“作者：xxx”误当成文章作者。
    "//div[contains(@class,'xlcon')]//td"
    "[contains(normalize-space(.),'作者')"
    " and string-length(normalize-space(.)) < 200"
    " and not(.//div[@id='zoom'])]"
    "//text()[not(ancestor::script)]",
)

_SPACE_RE = re.compile(r"\s+")
_TAG_RE = re.compile(r"<[^>]+>")
_DATE_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_ARTICLE_PATH_RE = re.compile(r"/content/content_\d+\.html$")
_NOISE_RE = re.compile(
    r"(related|recommend|sidebar|side-bar|share|comment|advert|guanggao|tuijian|xiangguan)",
    re.I,
)
_AUTHOR_RE = re.compile(r"作者\s*[:：]\s*([^\s|，,；;]+)")
_TRACKING_PARAMS = {
    "spss",
    "from",
    "click_id",
    "scene",
    "share_token",
    "wxshare",
    "isappinstalled",
    "source",
}


def _clean(value):
    return _SPACE_RE.sub(" ", str(value or "").replace(" ", " ")).strip()


def _strip_tags(value):
    return _clean(_TAG_RE.sub(" ", value or ""))


def _node_text(node):
    if node is None:
        return ""
    parts = node.xpath(
        ".//text()[not(ancestor::script) and not(ancestor::style) "
        "and not(ancestor::noscript)]"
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


def _clean_content_html(fragment):
    """剔除正文中的脚本、表单、导航与分享/推荐等无关子块。"""
    if not fragment:
        return ""
    try:
        root = lxml_html.fromstring(fragment)
    except (etree.ParserError, ValueError):
        return fragment
    etree.strip_elements(
        root,
        "script",
        "style",
        "noscript",
        "iframe",
        "form",
        "nav",
        "header",
        "footer",
        "aside",
        "button",
        "input",
        with_tail=False,
    )
    for element in list(root.iter()):
        if element is root or not isinstance(element.tag, str):
            continue
        marker = " ".join(filter(None, (element.get("class"), element.get("id"))))
        if marker and _NOISE_RE.search(marker):
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
    try:
        return etree.tostring(root, encoding="unicode", method="html")
    except (ValueError, TypeError):
        return fragment


def _extract_content_node(response):
    for xpath in CONTENT_XPATHS:
        for node in response.xpath(xpath):
            if _node_text(node):
                return node
    return None


def _extract_date(response):
    for xpath in DATE_XPATHS:
        for value in response.xpath(xpath).getall():
            normalized = _normalize_date(value)
            if normalized:
                return normalized
    header = _clean(
        " ".join(
            response.xpath(
                "//div[contains(@class,'xlcon')]//text()"
                "[not(ancestor::div[@id='zoom']) and not(ancestor::script)]"
            ).getall()
        )
    )
    for match in _DATE_RE.finditer(header):
        normalized = _normalize_date(match.group(0))
        if normalized:
            return normalized
    return ""


def _extract_source(response):
    for xpath in SOURCE_XPATHS:
        for value in response.xpath(xpath).getall():
            text = re.sub(r"^(?:信息来源|来源)\s*[:：]\s*", "", _clean(value))
            if text:
                return text
    return ""


def _extract_author(response):
    values = []
    for xpath in AUTHOR_XPATHS:
        values.extend(response.xpath(xpath).getall())
    match = _AUTHOR_RE.search(_clean(" ".join(values)))
    return match.group(1) if match else ""


def _item_url(source):
    raw = source.get("urls")
    path = ""
    if isinstance(raw, dict):
        path = str(raw.get("pc") or "")
    elif isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                path = str(parsed.get("pc") or "")
        except (ValueError, TypeError):
            path = raw
    path = path.strip()
    if not path:
        return ""
    return urljoin(_SITE_ROOT, path)


def _is_article_url(url):
    parts = urlsplit(url)
    if (parts.hostname or "").lower() != "gzw.jiangxi.gov.cn":
        return False
    return bool(_ARTICLE_PATH_RE.search(parts.path))


def _canonicalize(url):
    parts = urlsplit(url)
    scheme = parts.scheme.lower() if parts.scheme.lower() in ("http", "https") else "http"
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    kept = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
    ]
    return urlunsplit((scheme, parts.netloc.lower(), path, urlencode(kept), ""))


_SYNCED_SECTION_URLS = [
    'http://gzw.jiangxi.gov.cn/jxsgzw/lyxd/index.html',
    'http://gzw.jiangxi.gov.cn/jxsgzw/wjdc/index.html',
    'https://gzw.jiangxi.gov.cn/cqglqy/index.html',
    'http://gzw.jiangxi.gov.cn/',
    'https://gzw.jiangxi.gov.cn/jxsgzw/gyjj/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/zjdt/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/zcwj126/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/gfxwj121/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/zctj/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/rsrm/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/jytab124/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/jyyjkh/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/xcqk/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/gzdt122/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/ghjh122/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/xxgkn120/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/wzgzn121/pc/list.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/zxft/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/xsdgpxf/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/fzjszl/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/lzyw/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/gzdt/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/tzgg/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/xxjl/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/pgzl/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/gzflyxcgl/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/jxsgzxtgqggjyzk/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/jdqycbyhfzhj/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/gzcytj/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/slhjxzqzjgxxjy/index.html',
    'https://gzw.jiangxi.gov.cn/jxsgzw/sczjgqykjcgtgyyqd/pc/list.html',
]

class XPathGzwJiangxiGovCnSpider(scrapy.Spider):
    name = "091_gzw_jiangxi_gov_cn"
    site_id = "gzw.jiangxi.gov.cn"
    site_name = "江西省国有资产监督管理委员会"
    site_type = "gov"
    language = "zh-CN"
    source_title = "江西省国有资产监督管理委员会"
    source_name = "江西省国有资产监督管理委员会"
    source_category = "政策机构"
    source_site = "http://gzw.jiangxi.gov.cn/"
    allowed_domains = ["gzw.jiangxi.gov.cn"]
    entry_url = "http://gzw.jiangxi.gov.cn/"
    section_urls = [url for _, _, url in _SECTION_CONFIG]
    start_urls = list(section_urls)
    # 合并远端 c3a379f 飞书同步的栏目 URL，与本文件实测栏目去重后一并采集。
    section_urls = list(dict.fromkeys([*section_urls, *_SYNCED_SECTION_URLS]))
    start_urls = list(dict.fromkeys([*start_urls, *_SYNCED_SECTION_URLS]))

    # 单栏目分页安全上限；超出时记录被截断页数，不静默丢弃。
    max_pages_per_section = 200

    custom_settings = {
        "SSRF_ALLOWED_HOSTS": ["gzw.jiangxi.gov.cn"],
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
        self._article_seen = set()
        # 不同栏目 URL 可能重定向/别名为同一 channel，按 channel 去重，避免重复翻页。
        self._channel_seen = set()

    async def start(self):
        # Scrapy 2.13+ 入口为 async 生成器 ``start()``。
        seen_sections = set()
        for channel, section_name, url in _SECTION_CONFIG:
            if url in seen_sections:
                self._inc("section_duplicate")
                continue
            seen_sections.add(url)
            yield scrapy.Request(
                url,
                callback=self.parse_section,
                errback=self.parse_section_failed,
                meta={
                    "channel": channel,
                    "section_name": section_name,
                    "section_url": url,
                },
            )

    def parse_section(self, response):
        """读取栏目页，确认 channel_code/unitid 后启动显式分页。"""
        channel = response.meta.get("channel", "")
        section_url = response.meta.get("section_url") or response.url
        section_name = response.meta.get("section_name", "")
        try:
            match = re.search(r"channelCode\s*:\s*\[\s*['\"]([^'\"]+)", response.text)
            if not match:
                match = re.search(r"codeName\s*=\s*['\"]([^'\"]+)", response.text)
            if match:
                page_channel = match.group(1).strip()
                # channel 以配置为准：页面里可能先出现推荐位/友链的其它频道代码，
                # 用它覆盖会把整栏抓成别的栏目。
                if page_channel and page_channel != channel:
                    self.logger.info(
                        "section %s page channel=%s keep configured=%s",
                        section_name,
                        page_channel,
                        channel,
                    )
            if not channel or channel in self._channel_seen:
                self._inc("section_duplicate")
                self.logger.info(
                    "skip duplicate channel=%s from url=%s", channel, response.url
                )
                return
            self._channel_seen.add(channel)
            unitid_match = re.search(r"unitid\s*:\s*['\"]?(\d+)", response.text)
            unitid = unitid_match.group(1) if unitid_match else _DEFAULT_UNITID
            self.logger.info("section %s channel=%s unitid=%s", section_name, channel, unitid)
            yield self._page_request(channel, unitid, 1, section_url, section_name)
        except Exception as exc:
            self._inc("section_parse_error")
            self.logger.warning("parse_section failed url=%s err=%s", response.url, exc)

    def parse_section_failed(self, failure):
        request = failure.request
        channel = request.meta.get("channel", "")
        section_url = request.meta.get("section_url") or request.url
        section_name = request.meta.get("section_name", "")
        self._inc("section_request_error")
        self.logger.warning(
            "section request failed channel=%s err=%s", channel, failure.value
        )
        if channel and channel not in self._channel_seen:
            # 栏目页失败时仍用默认 unitid 直接请求接口，避免整栏丢失。
            self._channel_seen.add(channel)
            yield self._page_request(
                channel, _DEFAULT_UNITID, 1, section_url, section_name
            )
        elif channel:
            self._inc("section_duplicate")

    def _page_request(
        self, channel, unitid, page, section_url, section_name="", retried=False
    ):
        formdata = {
            "current": str(page),
            "unitid": str(unitid or _DEFAULT_UNITID),
            "webSiteCode[]": ["jxsgzw"],
            "channelCode[]": [channel],
            "dataBefore": "",
            "dataAfter": "",
            "perPage": str(_PER_PAGE),
            "pageSize": str(_PER_PAGE),
            "showMode": "full",
            "groupSize": "1",
            "barPosition": "bottom",
            "titleMax": "36",
            "templateContainerId": "div309449",
            "themeName": "default",
        }
        return scrapy.FormRequest(
            _LIST_API,
            formdata=formdata,
            callback=self.parse_list,
            errback=self.parse_list_failed,
            headers={
                "Referer": section_url,
                "X-Requested-With": "XMLHttpRequest",
            },
            meta={
                "channel": channel,
                "page": page,
                "unitid": str(unitid or _DEFAULT_UNITID),
                "section_url": section_url,
                "section_name": section_name,
                "retried": retried,
            },
            dont_filter=True,
        )

    def parse_list(self, response):
        """解析 queryList JSON 并显式推进分页。"""
        channel = response.meta.get("channel", "")
        page = int(response.meta.get("page", 1))
        unitid = response.meta.get("unitid") or _DEFAULT_UNITID
        section_url = response.meta.get("section_url") or response.url
        section_name = response.meta.get("section_name", "")
        try:
            payload = json.loads(response.text)
            data = payload.get("data") or {}
            results = data.get("results") or []
            total = int(data.get("total") or 0)
            rows = int(data.get("rows") or _PER_PAGE)
        except (ValueError, TypeError) as exc:
            self._inc("list_json_error")
            self.logger.warning(
                "list json error channel=%s page=%s err=%s", channel, page, exc
            )
            return
        total_pages = math.ceil(total / rows) if total and rows else 0
        cap = min(total_pages, self.max_pages_per_section) if total_pages else 0
        if total_pages > cap:
            self._inc("pages_truncated", total_pages - cap)
            self.logger.warning(
                "channel=%s total_pages=%s capped=%s", channel, total_pages, cap
            )
        for item in results:
            try:
                source = item.get("source") if isinstance(item, dict) else None
                if not isinstance(source, dict):
                    self._inc("list_item_bad")
                    continue
                url = _item_url(source)
                if not url or not _is_article_url(url):
                    self._inc("list_item_not_article")
                    continue
                canonical = _canonicalize(url)
                if canonical in self._article_seen:
                    self._inc("article_duplicate")
                    continue
                self._article_seen.add(canonical)
                yield scrapy.Request(
                    canonical,
                    callback=self.parse_detail,
                    meta={
                        "list_title": _strip_tags(
                            _clean(source.get("title") or source.get("showTitle") or "")
                        ),
                        "list_date": _normalize_date(source.get("pubDate") or ""),
                        "list_source": _clean(source.get("contentSource") or ""),
                        "channel": channel,
                        "section_name": section_name,
                    },
                )
            except Exception as exc:
                self._inc("list_item_error")
                self.logger.warning("list item error channel=%s err=%s", channel, exc)
        next_page = page + 1
        if cap and next_page <= cap:
            yield self._page_request(channel, unitid, next_page, section_url, section_name)

    def parse_list_failed(self, failure):
        request = failure.request
        channel = request.meta.get("channel", "")
        page = int(request.meta.get("page", 1))
        section_url = request.meta.get("section_url") or request.url
        section_name = request.meta.get("section_name", "")
        unitid = request.meta.get("unitid") or _DEFAULT_UNITID
        retried = bool(request.meta.get("retried"))
        self._inc("list_request_error")
        self.logger.warning(
            "list request failed channel=%s page=%s retried=%s err=%s",
            channel,
            page,
            retried,
            failure.value,
        )
        if not channel:
            return
        if page == 1 and unitid != _DEFAULT_UNITID and not retried:
            # 栏目页未给出 unitid 或给出了错误 unitid 时，退回站点默认 unitid 再试。
            self._inc("list_unitid_fallback")
            yield self._page_request(
                channel,
                _DEFAULT_UNITID,
                page,
                section_url,
                section_name,
                retried=True,
            )
            return
        if not retried:
            # 单页失败不终止整栏：同页再试一次，仍失败才记跳过并停止该栏后续分页。
            self._inc("list_page_retry")
            yield self._page_request(
                channel, unitid, page, section_url, section_name, retried=True
            )
            return
        self._inc("list_page_abandoned")
        self.logger.warning(
            "give up channel=%s from page=%s after retry", channel, page
        )

    def parse_detail(self, response):
        try:
            title = _first_text(response, TITLE_XPATHS) or _strip_tags(
                _clean(response.meta.get("list_title"))
            )
            node = _extract_content_node(response)
            if node is None:
                self._inc("detail_content_missing")
                self.logger.warning("content node missing url=%s", response.url)
                return
            cleaned_html = _clean_content_html(node.get() or "")
            content = _clean(html_plain_text(cleaned_html))
            if len(content) < _MIN_CONTENT_LENGTH:
                self._inc("detail_short_dropped")
                self.logger.info(
                    "content too short url=%s length=%s", response.url, len(content)
                )
                return
            content_md = html_to_markdown(cleaned_html, response.url) or content
            images = html_images(cleaned_html, response.url)
            publish_time = _extract_date(response) or _normalize_date(
                response.meta.get("list_date")
            )
            author = _extract_author(response)
            source = (
                _extract_source(response)
                or _clean(response.meta.get("list_source"))
                or self.source_name
            )
            yield {
                "title": _strip_tags(title)[:300],
                "url": response.url,
                "content": content,
                "content_md": content_md,
                "summary": content[:400],
                "images": images,
                "image_url": images[0] if images else "",
                "publish_time": publish_time,
                "raw_publish_time": publish_time,
                "author": author,
                "source": source,
                "source_site": self.source_site,
                "source_category": self.source_category,
                "domain": (urlsplit(response.url).hostname or "").lower().removeprefix("www."),
            }
        except Exception as exc:
            self._inc("detail_parse_error")
            self.logger.warning("parse_detail failed url=%s err=%s", response.url, exc)

    def _inc(self, key, value=1):
        with contextlib.suppress(Exception):
            self.crawler.stats.inc_value(key, value)
