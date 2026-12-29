"""采集层：所有渠道统一输出 {title, body, url, ts, lang, key?}

新增渠道只需在 config.yaml 的 sources 里加一条。
"""
import gzip
import io
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
import feedparser

from .dedupe import clean_text

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
TZ = timezone(timedelta(hours=8))
TIMEOUT = 10

_session = None


def session() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        s.headers.update({
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        adapter = requests.adapters.HTTPAdapter(max_retries=0, pool_maxsize=20)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _session = s
    return _session


def _get(url, **kw):
    kw.setdefault("timeout", TIMEOUT)
    r = session().get(url, **kw)
    r.raise_for_status()
    return r


def _parse_dt(text, fmt=None):
    """尽量宽容地解析各种时间格式，失败返回当前时间。"""
    if isinstance(text, datetime):
        return text if text.tzinfo else text.replace(tzinfo=TZ)
    if not text:
        return datetime.now(TZ)
    text = str(text).strip()
    # ISO 8601（含毫秒与 Z 后缀），比逐个 strptime 更通用
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=TZ)
    except ValueError:
        pass
    candidates = [
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S",
        "%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z",
    ]
    if fmt:
        candidates.insert(0, fmt)
    for f in candidates:
        try:
            dt = datetime.strptime(text, f)
            return dt if dt.tzinfo else dt.replace(tzinfo=TZ)
        except ValueError:
            continue
    for chop in (19, 16, 10):
        try:
            dt = datetime.strptime(text[:chop], "%Y-%m-%d" if chop == 10 else
                                   ("%Y-%m-%d %H:%M" if chop == 16 else "%Y-%m-%d %H:%M:%S"))
            return dt.replace(tzinfo=TZ)
        except ValueError:
            continue
    return datetime.now(TZ)


def split_title(text: str, limit=60):
    """中文快讯常见格式：【标题】正文。有就拆，没有就截取首句。"""
    text = clean_text(text)
    m = re.match(r"^[【\[](.*?)[】\]](.*)$", text, re.S)
    if m and m.group(1).strip():
        return m.group(1).strip()[:limit], m.group(2).strip()
    for sep in ("。", "！", "？", "；"):
        idx = text.find(sep)
        if 0 < idx <= limit:
            return text[:idx], text[idx + 1:].strip()
    return text[:limit], text[limit:].strip()


# ------------------------------------------------------------------
# 通用 RSS / Atom —— 覆盖国内外绝大多数媒体与官方机构
# ------------------------------------------------------------------
def fetch_rss(src, limit=30):
    url = src.get("url") or ""
    if not url:
        return []
    r = _get(url, headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"})
    raw = r.content
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
    feed = feedparser.parse(raw)
    items = []
    for e in feed.entries[:limit]:
        title = clean_text(e.get("title", ""))
        body = clean_text(e.get("summary", "") or e.get("description", ""))
        if not title and not body:
            continue
        ts = None
        for k in ("published_parsed", "updated_parsed", "created_parsed"):
            if e.get(k):
                ts = datetime(*e[k][:6], tzinfo=timezone.utc).astimezone(TZ)
                break
        if ts is None:
            ts = _parse_dt(e.get("published", ""))
        if not title:
            title, body = split_title(body)
        items.append({
            "title": title[:200],
            "body": body[:1200],
            "url": e.get("link", ""),
            "ts": ts,
            "lang": "en" if _looks_en(title) else "zh",
        })
    return items


def _looks_en(text: str) -> bool:
    zh = len(re.findall(r"[\u4e00-\u9fff]", text))
    en = len(re.findall(r"[A-Za-z]", text))
    return en > zh * 2 and en > 10


# ------------------------------------------------------------------
# 新浪财经 7×24
# ------------------------------------------------------------------
def fetch_sina(src, limit=30):
    url = ("https://zhibo.sina.com.cn/api/zhibo/feed"
           f"?zhibo_id=152&page=1&page_size={limit}&tag_id=0&dire=f&dpc=1")
    data = _get(url).json()
    entries = (((data.get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
    items = []
    for e in entries[:limit]:
        text = clean_text(e.get("rich_text", ""))
        if not text:
            continue
        title, body = split_title(text)
        items.append({
            "title": title,
            "body": body or text,
            "url": e.get("docurl") or f"https://finance.sina.com.cn/7x24/",
            "ts": _parse_dt(e.get("create_time")),
            "lang": "zh",
        })
    return items


# ------------------------------------------------------------------
# 金十数据（期货与宏观强）
# ------------------------------------------------------------------
def fetch_jin10(src, limit=30):
    url = "https://flash-api.jin10.com/get_flash_list?channel=-8200&vip=1"
    r = _get(url, headers={"x-app-id": "bVBF4FyRTn5NJF5n", "x-version": "1.0.0"})
    data = r.json()
    items = []
    for e in (data.get("data") or [])[:limit]:
        d = e.get("data") or {}
        text = clean_text(d.get("content") or d.get("title") or "")
        if not text:
            continue
        title, body = split_title(text)
        items.append({
            "title": title,
            "body": body or text,
            "url": d.get("link") or "https://www.jin10.com/",
            "ts": _parse_dt(e.get("time")),
            "lang": "zh",
        })
    return items


# ------------------------------------------------------------------
# 深交所公告（一手）
# ------------------------------------------------------------------
def fetch_szse(src, limit=40):
    today = datetime.now(TZ)
    start = (today - timedelta(days=2)).strftime("%Y-%m-%d")
    end = today.strftime("%Y-%m-%d")
    body = {
        "seDate": [start, end],
        "channelCode": ["listedNotice_disc"],
        "pageSize": limit,
        "pageNum": 1,
    }
    r = session().post(
        "https://www.szse.cn/api/disc/announcement/annList?random=0.1",
        json=body, timeout=TIMEOUT,
        headers={"Content-Type": "application/json",
                 "Referer": "https://www.szse.cn/disclosure/listed/notice/"},
    )
    r.raise_for_status()
    data = r.json()
    items = []
    for e in (data.get("data") or [])[:limit]:
        title = e.get("title") or ""
        codes = e.get("secCode") or []
        names = e.get("secName") or []
        prefix = f"{names[0]}({codes[0]})：" if names and codes else ""
        path = e.get("attachPath") or ""
        items.append({
            "title": (prefix + title)[:200],
            "body": f"{prefix}{title}",
            "url": f"https://disc.szse.cn/download{path}" if path else "https://www.szse.cn/disclosure/listed/notice/",
            "ts": _parse_dt(e.get("publishTime")),
            "lang": "zh",
        })
    return items


# ------------------------------------------------------------------
# Telegram 公开频道（t.me/s/ 网页预览，无需 API）
# ------------------------------------------------------------------
def fetch_telegram(src, limit=30):
    channel = (src.get("channel") or "").strip().lstrip("@")
    if not channel:
        return []
    r = _get(f"https://t.me/s/{channel}", timeout=15)
    html = r.text
    blocks = re.split(r'<div class="tgme_widget_message[ "]', html)[1:]
    items = []
    for b in blocks[:limit]:
        post = re.search(r'data-post="([^"]+)"', b)
        tm = re.search(r'<time[^>]*datetime="([^"]+)"', b)
        txt = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', b, re.S)
        if not txt:
            continue
        text = clean_text(txt.group(1))
        if len(text) < 8:
            continue
        title, body = split_title(text)
        items.append({
            "title": title,
            "body": body or text,
            "url": f"https://t.me/{post.group(1)}" if post else f"https://t.me/{channel}",
            "ts": _parse_dt(tm.group(1)) if tm else datetime.now(TZ),
            "lang": "zh" if not _looks_en(text) else "en",
        })
    return items


# ------------------------------------------------------------------
# 行情异动（触发式，不是新闻）
# ------------------------------------------------------------------
def fetch_quote(src, limit=20):
    codes = src.get("codes") or []
    if not codes:
        return []
    threshold = float(src.get("move_threshold", 1.2))
    r = _get("https://hq.sinajs.cn/list=" + ",".join(codes),
             headers={"Referer": "https://finance.sina.com.cn/"})
    r.encoding = "gbk"
    today = datetime.now(TZ).strftime("%Y%m%d")
    items = []
    for line in r.text.split(";"):
        m = re.search(r'hq_str_(\w+)="([^"]*)"', line)
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        f = payload.split(",")
        if len(f) < 4:
            continue
        try:
            name = f[0]
            prev, cur = float(f[2]), float(f[3])
            if prev <= 0 or cur <= 0:
                continue
            pct = (cur - prev) / prev * 100
        except (ValueError, IndexError):
            continue
        band = int(abs(pct) // threshold)
        if band < 1:
            continue
        sign = "+" if pct > 0 else "-"
        key = f"quote:{code}:{today}:{sign}{band}"
        items.append({
            "title": f"{name} {pct:+.2f}% 报 {cur:.2f}",
            "body": f"{name}（{code}）当前 {cur:.2f}，涨跌幅 {pct:+.2f}%，触及 ±{threshold*band:.1f}% 档位。",
            "url": f"https://finance.sina.com.cn/realstock/company/{code}/nc.shtml",
            "ts": datetime.now(TZ),
            "lang": "zh",
            "key": key,
        })
    return items


# ------------------------------------------------------------------
# 同花顺 7×24（A股/期货快讯，行业异动偏多，靠 config 的 skip 正则压噪音）
# ------------------------------------------------------------------
def fetch_ths(src, limit=30):
    size = int(src.get("fetch_size") or 40)
    url = ("https://news.10jqka.com.cn/tapp/news/push/stock/"
           f"?page=1&tag=&track=website&pagesize={size}")
    data = _get(url).json()
    if str(data.get("code")) not in ("1", "200", "0"):
        return []
    items = []
    for e in ((data.get("data") or {}).get("list") or []):
        text = clean_text(e.get("title") or "")
        if not text:
            continue
        body = clean_text(e.get("digest") or e.get("short") or "")
        try:
            ts = datetime.fromtimestamp(int(e.get("ctime") or 0), TZ)
        except (TypeError, ValueError):
            ts = datetime.now(TZ)
        items.append({
            "title": text[:200],
            "body": body or text,
            "url": e.get("url") or "https://news.10jqka.com.cn/",
            "ts": ts,
            "lang": "zh",
        })
    return items


# ------------------------------------------------------------------
# 东方财富 7×24（102 = 全部快讯）
# ------------------------------------------------------------------
def fetch_em(src, limit=50):
    size = int(src.get("fetch_size") or 50)
    url = ("https://newsapi.eastmoney.com/kuaixun/v1/"
           f"getlist_102_ajaxResult_{size}_1_.html")
    txt = _get(url).text
    m = re.search(r"ajaxResult\s*=\s*(\{.*\})", txt, re.S)
    if not m:
        return []
    data = json.loads(m.group(1))
    items = []
    for e in (data.get("LivesList") or []):
        title = clean_text(e.get("title") or "")
        body = clean_text(e.get("digest") or e.get("short") or "")
        if not title and not body:
            continue
        if not title:
            title, body = split_title(body)
        items.append({
            "title": title[:200],
            "body": body or title,
            "url": e.get("url_w") or e.get("url_m") or "https://kuaixun.eastmoney.com/",
            "ts": _parse_dt(e.get("showtime")),
            "lang": "zh",
        })
    return items


# ------------------------------------------------------------------
# 华尔街见闻 快讯（global / a-stock 多频道合并）
# 注意：api-one.wallstcn.com 已不可解析，旧域名 awtmt.com 仍可用，
# 故两个域名都试一遍。
# ------------------------------------------------------------------
WSCN_HOSTS = ("api-one-wscn.awtmt.com", "api-one.wallstcn.com")


def fetch_wscn(src, limit=30):
    channels = src.get("channels") or ["global-channel"]
    seen, items = set(), []
    for ch in channels:
        data = None
        for host in WSCN_HOSTS:
            try:
                data = _get(f"https://{host}/apiv1/content/lives"
                            f"?channel={ch}&client=pc&limit=30").json()
                break
            except Exception:
                continue
        if not data:
            continue
        for e in ((data.get("data") or {}).get("items") or []):
            iid = str(e.get("id") or "")
            if iid and iid in seen:
                continue
            text = clean_text(e.get("content_text") or "")
            if not text:
                continue
            if iid:
                seen.add(iid)
            title, body = split_title(text)
            try:
                ts = datetime.fromtimestamp(int(e.get("display_time") or 0), TZ)
            except (TypeError, ValueError):
                ts = datetime.now(TZ)
            items.append({
                "title": title[:200],
                "body": body or text,
                "url": e.get("uri") or "https://wallstreetcn.com/livenews",
                "ts": ts,
                "lang": "zh",
            })
    return items


# ------------------------------------------------------------------
# 期货交易所公告（上期所 / 郑商所 / 大商所 / 中金所）
#
# 背景：四家官网在 GitHub Actions 海外机房的可达性差异极大——
#   * 上期所 shfe.com.cn：直连 200，公告列表是静态 HTML，最好抓；
#   * 郑商所 czce.com.cn / 中金所 cffex.com.cn：官网被 WAF 拦（412/502），
#     但 r.jina.ai 这个免密钥的网页代理能取到渲染后的文本；
#   * 大商所 dce.com.cn：WAF 最严，直连和代理都 412，只能多路径降级试。
# 统一由 config 里的 exchange 字段选交易所，req 走 fetch_exchange。
# ------------------------------------------------------------------

# r.jina.ai：免密钥、无需注册的公开网页读取代理，把任意网页转成 Markdown。
# 只在官网直连失败时才用它，避免第三方服务成为单点。
_JINA = "https://r.jina.ai/"
_JINA_LOCK = threading.Lock()
_JINA_LAST = 0.0


def _jina_get(url, timeout=20):
    """经 jina 代理取网页文本（Markdown）。全局串行节流，抗公共实例 403 限流。

    2026-12-29 实测：中金所/郑商所/大商所三家同时进 8 线程池打 jina 公共实例，
    全部 0 条（9.2s / 9.1s / 19.8s，4 次重试全被限流）。现在：
    ① 全局锁保证任意两次 jina 请求间隔 ≥3 秒，避免并发触发 403；
    ② 失败后把目标 http:// 换成 https:// 再试（部分站点 http 被 WAF 拦）；
    ③ 重试 4→2 次，避免单源吃光 45 秒总超时、拖慢其它快源。
    """
    global _JINA_LAST
    txt = ""
    for attempt in range(2):
        with _JINA_LOCK:
            gap = time.time() - _JINA_LAST
            if gap < 3.0:
                time.sleep(3.0 - gap)
            _JINA_LAST = time.time()
        try:
            # jina 对完整 Chrome UA 会 403，简短 UA 反而稳定通过
            r = requests.get(_JINA + url, timeout=timeout,
                             headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            txt = r.text
            # 412/404 时 jina 会返回带 Warning 的短文本，视为失败
            if "Target URL returned error" in txt[:600] or "DownstreamServiceFailure" in txt[:300]:
                raise ValueError("jina 代理取回错误页")
            return txt
        except Exception:
            if attempt == 1:
                raise
            if url.startswith("http://"):
                url = "https://" + url[len("http://"):]
            time.sleep(2.0)
    return txt


def _ann_items(pairs, base, limit, prefix=""):
    """把 (标题, 日期字符串, 相对/绝对链接) 列表转成统一条目。"""
    items = []
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    for title, date_s, link in pairs[:limit]:
        title = clean_text(title)
        if not title:
            continue
        url = link if link.startswith("http") else base.rstrip("/") + "/" + link.lstrip("./")
        date_s = (date_s or "").strip()
        ts = _parse_dt(date_s)
        # 交易所/央行公告页常只给「2026-12-29」不带时刻，_parse_dt 落成当天 00:00；
        # 傍晚跑时距今已 18 小时，会被 60 分钟回溯窗口全丢——表面「抓到 12 条却零入库」
        # （2026-12-29 实测上期所就是如此）。当天纯日期条目改用采集时刻当 ts，
        # 真实日期写进标题，dedupe 按标题/URL 去重，不会重复推送。
        if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", date_s) and date_s == today:
            ts = datetime.now(TZ)
            title = f"{date_s[5:]} {title}"
        items.append({
            "title": (prefix + title)[:200],
            "body": title,
            "url": url,
            "ts": ts,
            "lang": "zh",
        })
    return items


def _fetch_shfe(src, limit):
    """上期所：公告列表静态 HTML，直连即可；偶发连接重置，重试一次。"""
    base = "https://www.shfe.com.cn/publicnotice/notice/"
    html = ""
    for _ in range(2):
        try:
            html = _get(base, headers={"Referer": "https://www.shfe.com.cn/"},
                        timeout=15).text
            if len(html) > 2000:
                break
        except Exception:
            html = ""
    if not html:
        return []
    # <div class="info_item_title"> <a href="./202611/t...html" ...>标题</a> </div>
    # <div class="info_item_date">2026-11-27</div>
    pat = re.compile(
        r'class="info_item_title"[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?'
        r'class="info_item_date"[^>]*>\s*([\d-]+)\s*<', re.S)
    pairs = [(clean_text(t), d, u) for u, t, d in pat.findall(html)]
    return _ann_items(pairs, base, limit, "上期所：")


def _fetch_cffex(src, limit):
    """中金所：交易所通知（最活跃），官网 502，走 jina 代理。

    只取 jystz 一页：jina 公共实例对密集请求会 403，少抓一页更稳；
    交易所公告栏目（jysgg）更新更慢，通知页已覆盖绝大多数实质公告。
    """
    pairs = []
    url = "http://www.cffex.com.cn/cn/jystz.html"
    try:
        txt = _jina_get(url)
    except Exception:
        return []
    # jina Markdown：* [标题](真实链接 "标题")[2026-11-27](列表页)
    for m in re.finditer(
            r'\[([^\]]{6,120})\]\((https?://[^)\s]+)[^)]*\)\[(\d{4}-\d{2}-\d{2})\]', txt):
        title, link, date = m.group(1), m.group(2), m.group(3)
        if "/cn/jystz/" not in link:
            continue
        pairs.append((title, date, link))
    # 按日期倒序，去重
    seen, uniq = set(), []
    for p in sorted(pairs, key=lambda x: x[1], reverse=True):
        if p[0] in seen:
            continue
        seen.add(p[0])
        uniq.append(p)
    return _ann_items(uniq, "http://www.cffex.com.cn/", limit, "中金所：")


def _fetch_czce(src, limit):
    """郑商所：官网 412，走 jina 读首页「公告通知」区。"""
    try:
        txt = _jina_get("http://www.czce.com.cn/")
    except Exception:
        return []
    # jina Markdown：日期独占一行，下一行是标题
    lines = [l.strip() for l in txt.splitlines() if l.strip()]
    pairs = []
    for i, line in enumerate(lines[:-1]):
        if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", line) and i + 1 < len(lines):
            title = lines[i + 1]
            # 跳过导航/栏目名，公告标题一般 8 字以上
            if 8 <= len(title) <= 120 and not title.startswith("["):
                pairs.append((title, line, "http://www.czce.com.cn/"))
    return _ann_items(pairs, "http://www.czce.com.cn/", limit, "郑商所：")


def _dce_clean_title(title):
    """剥离大商所标题里的日期前缀，如 `30 2026/10 ` / `10/30 2026年 `。"""
    title = clean_text(title)
    # 形如 "30 2026/10 关于..." 或 "10/30 2026年 关于..."
    title = re.sub(r"^\d{1,2}\s+20\d{2}/\d{1,2}\s+", "", title)
    title = re.sub(r"^\d{1,2}/\d{1,2}\s+20\d{2}年\s*", "", title)
    return title.strip()


def _parse_dce_date(title, link):
    """从标题前缀或链接路径解析公告日期，解析不出返回空串（_parse_dt 退回当前）。"""
    # 标题前缀："30 2026/10 ..." → 2026-10-30；"10/30 2026年 ..." → 2026-10-30
    m = re.match(r"^(\d{1,2})\s+(20\d{2})/(\d{1,2})\s", title)
    if m:
        return f"{m.group(2)}-{int(m.group(3)):02d}-{int(m.group(1)):02d}"
    m = re.match(r"^(\d{1,2})/(\d{1,2})\s+(20\d{2})年", title)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    # 链接路径没有月日，只能给年份占位；真实月日靠上面两种前缀
    y = re.search(r"/(20\d{2})/", link)
    return f"{y.group(1)}-01-01" if y else ""


def _fetch_dce(src, limit):
    """大商所：官网 WAF 最严（直连/完整头/公告子页全 412），
    但 jina 代理读**首页**能拿到渲染后的公告区（公告子页仍 412）。

    实测 2026-11-30：jina 首页缓存含 15 条业务公告（ywggytz），
    其中的保证金/交割/规则调整正是要抓的。缓存比实时首页滞后约一个月，
    但：① dedupe 会自动去重，不会重复推送；② 最新公告由金十/同花顺/东财
    秒级转发覆盖，这里主要补历史公告。多路径降级：首页 → 列表 → 直连。
    """
    base = "http://www.dce.com.cn/"
    html = ""
    # 路径 1（已验证可用）：jina 读首页
    for url in (base, base + "dce/channel/list/239.html"):
        try:
            txt = _jina_get(url)
            if "ywggytz" in txt:
                html = txt
                break
        except Exception:
            continue
    # 路径 2（兜底）：官网直连
    if not html:
        try:
            txt = _get(base + "dce/channel/list/239.html",
                       headers={"Referer": base}, timeout=12).text
            if "412" not in txt[:500]:
                html = txt
        except Exception:
            pass
    if not html:
        return []

    items_all, seen = [], set()
    # 业务公告通知 / 新闻 / 媒体，按优先级都收，只保留"关于…公告/通知"类
    for m in re.finditer(
            r'\[([^\]]{8,140})\]\((https?://www\.dce\.com\.cn/dce/content/[^)\s]+)\)', html):
        raw_title, link = m.group(1), m.group(2)
        title = _dce_clean_title(raw_title)
        # 只留实质公告：关于…的公告/通知，或市场风险提示函
        if not (title.startswith("关于") or "提示函" in title or "风险提示" in title):
            continue
        if title in seen:
            continue
        seen.add(title)
        date = _parse_dce_date(raw_title, link)
        # jina 缓存滞后，公告真实日期远早于回补窗口；用采集时刻当 ts 才能
        # 进库（否则 60 分钟回溯会把它当历史文章丢掉）。真实日期留在标题，
        # dedupe 按标题/URL 去重，不会重复推送。
        item = _ann_items([(title, date, link)], base, 1, "")
        if item:
            item[0]["ts"] = datetime.now(TZ)
            date_tag = date if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", date) else ""
            item[0]["title"] = f"大商所：{date_tag + ' ' if date_tag else ''}{title}"
            items_all.extend(item)
    return items_all[:limit]


def fetch_exchange(src, limit=30):
    """交易所公告统一入口，按 exchange 字段分发。"""
    which = (src.get("exchange") or "").strip().lower()
    fn = {"shfe": _fetch_shfe, "cffex": _fetch_cffex,
          "czce": _fetch_czce, "dce": _fetch_dce}.get(which)
    if not fn:
        return []
    return fn(src, limit)


def fetch_cls(src, limit=30):
    """财联社电报：免密钥签名接口，A 股/期货最快的一手快讯。

    签名算法来自 newsnow / RSSHub：md5(sha1(按字典序排列的 query 字符串))。
    绝大多数电报没有 title，只有 brief，需要把【】内的提要抽成标题。
    """
    import hashlib
    import urllib.parse
    rn = str(int(limit or 30))
    params = {
        "appName": "CailianpressWeb", "os": "web", "sv": "7.7.5",
        "last_time": str(int(time.time())), "refresh_type": "1", "rn": rn,
    }
    q = urllib.parse.urlencode(sorted(params.items()))
    sign = hashlib.md5(hashlib.sha1(q.encode()).hexdigest().encode()).hexdigest()
    url = "https://www.cls.cn/v1/roll/get_roll_list?" + q + "&sign=" + sign
    r = _get(url, headers={"Referer": "https://www.cls.cn/telegraph"}, timeout=12)
    data = r.json().get("data") or {}
    out = []
    for k in data.get("roll_data") or []:
        if k.get("is_ad"):
            continue
        title = clean_text(k.get("title") or "").strip()
        brief = clean_text(k.get("brief") or "").strip()
        if not title:
            m = re.match(r"^【([^】]+)】", brief)
            title = m.group(1).strip() if m else brief[:60]
        elif brief.startswith("【"):
            brief = re.sub(r"^【[^】]+】\s*", "", brief)
        ct = k.get("ctime")
        try:
            ts = datetime.fromtimestamp(int(ct), TZ) if ct else datetime.now(TZ)
        except (TypeError, ValueError):
            ts = datetime.now(TZ)
        eid = k.get("id")
        share = k.get("shareurl") or (f"https://www.cls.cn/detail/{eid}" if eid else "")
        out.append({"title": title, "body": brief if brief != title else "",
                    "url": share, "ts": ts, "lang": "zh",
                    "key": f"cls:{eid}"})
    return out


def fetch_mktnews(src, limit=50):
    """MktNews 快讯：免密钥 JSON，全球市场英文快讯，分钟级更新。"""
    r = _get("https://api.mktnews.net/api/flash?type=0&limit=50",
             headers={"Origin": "https://mktnews.net",
                      "Referer": "https://mktnews.net/"}, timeout=12)
    out = []
    for item in r.json().get("data") or []:
        inner = item.get("data") or {}
        content = clean_text(inner.get("content") or "").strip()
        title = clean_text(inner.get("title") or "").strip()
        if not title:
            m = re.match(r"^【([^】]+)】\s*(.*)$", content, re.S)
            if m:
                title, content = m.group(1).strip(), m.group(2).strip()
            else:
                title, content = content[:80], ""
        if not title:
            continue
        out.append({
            "title": title, "body": content if content != title else "",
            "url": f"https://mktnews.net/flashDetail.html?id={item.get('id')}",
            "ts": _parse_dt(item.get("time")),
            "lang": "en" if _looks_en(title) else "zh",
            "key": f"mktnews:{item.get('id')}",
        })
    return out


DISPATCH = {
    "cls": fetch_cls,
    "mktnews": fetch_mktnews,
    "rss": fetch_rss,
    "sina": fetch_sina,
    "jin10": fetch_jin10,
    "szse": fetch_szse,
    "ths": fetch_ths,
    "em": fetch_em,
    "wscn": fetch_wscn,
    "telegram": fetch_telegram,
    "quote": fetch_quote,
    "exchange": fetch_exchange,
}


def _apply(src, items):
    """按配置裁剪：skip 正则剔除噪音，limit 限制每源条数。

    为什么要这个：快讯类源（同花顺/东财）大部分是"某板块拉升、某某涨停"的
    异动噪音，全收会把看板 300 条的窗口挤满，把真正的宏观消息顶出去。
    """
    if not items:
        return items
    pats = src.get("skip") or []
    if pats:
        rexes = [re.compile(p) for p in pats]
        items = [i for i in items
                 if not any(r.search(i.get("title") or "") for r in rexes)]
    try:
        lim = int(src.get("limit") or 0)
    except (TypeError, ValueError):
        lim = 0
    return items[:lim] if lim > 0 else items


def collect(src):
    fn = DISPATCH.get(src.get("type", "rss"))
    if not fn:
        return [], f"未知类型 {src.get('type')}"
    try:
        t0 = time.time()
        items = _apply(src, fn(src))
        return items, f"{len(items)} 条 / {time.time()-t0:.1f}s"
    except Exception as exc:  # 单源失败不影响整体
        return [], f"失败 {type(exc).__name__}: {str(exc)[:80]}"
