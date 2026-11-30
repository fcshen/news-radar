"""候选源探测：报可达性 + 条目数 + 最新一条的时间，判断"是否真的在产出"。

为什么不能只看 HTTP 200：2026-11-30 检出 6 个源"打开正常但内容冻结在一年前"
（人民网两个 RSS、WSJ 两路），还有几个接口返回 200 却是空 JSON。所以这里
必须把"最新一条的时间"打出来——那才是它到底有没有在更新的唯一证据。

用法：
    python tools/probe_sources.py          # 直连（近似境内网络）
    python tools/probe_sources.py 7897     # 走 127.0.0.1:7897 代理（近似海外机房）

注意：GitHub Actions 的 runner 在境外，所以**以代理那一路的结果为准**判断
"能不能在云端跑"；直连那一路只说明国内手动机跑行不行。
"""
import concurrent.futures as cf
import json
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import requests
import feedparser

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
TZ = timezone(timedelta(hours=8))

CAND = [
    # 中文快讯（免密钥 JSON）
    ("同花顺7x24", "https://news.10jqka.com.cn/tapp/news/push/stock/?page=1&tag=&track=website&pagesize=30", "ths"),
    ("东财7x24", "https://newsapi.eastmoney.com/kuaixun/v1/getlist_102_ajaxResult_50_1_.html", "em"),
    ("财联社A", "https://www.cls.cn/v1/roll/get_roll_list?app=CailianpressWeb&category=&last_time=&os=web&refresh_type=1&rn=20&sv=8.4.6", "json"),
    ("财联社B", "https://www.cls.cn/nodeapi/telegraphList?app=CailianpressWeb&os=web&rn=20&sv=8.4.6", "json"),
    ("澎湃财经", "https://feed.thepaper.cn/feed/api/v1/feed?channel_id=25950&page=1&pageSize=30", "json"),
    ("每经快讯", "https://api.nbd.com.cn/v1/articles?category=flash&limit=30", "json"),
    ("21财经", "https://api.21jingji.com/feed/list?type=1&count=30", "json"),
    ("第一财经A", "https://www.yicai.com/api/ajax/getlistbycid?cid=0&page=1&pagesize=30", "json"),
    # 官方 / 交易所
    ("证监会", "http://www.csrc.gov.cn/csrc/c100028/common_list.shtml", "html"),
    ("上交所公告", "http://query.sse.com.cn/security/stock/queryCompanyBulletinNew.do?jsonCallBack=cb&isPagination=true&pageHelp.pageSize=30&pageHelp.pageNo=1&pageHelp.beginPage=1&pageHelp.cacheSize=1&pageHelp.endPage=1", "jsonp"),
    ("中金所", "http://www.cffex.com.cn/fzjy/tzgg/index.xml", "rss"),
    ("郑商所", "http://www.czce.com.cn/cn/DFSStaticFiles/Notices/2026/notices.xml", "rss"),
    ("上期所", "https://www.shfe.com.cn/news/notice/index.html", "html"),
    ("大商所", "http://www.dce.com.cn/dalianshangpin/sspz/487372/487374/index.html", "html"),
    ("财政部", "http://www.mof.gov.cn/gkml/caizhengwengao/index.xml", "rss"),
    ("发改委", "https://www.ndrc.gov.cn/xwdt/xwfb/index.html", "html"),
    # 海外替代 Reuters/WSJ
    ("Reuters outbound", "https://www.reuters.com/arc/outboundfeeds/rss/?outputType=xml", "rss"),
    ("Reuters biz", "https://www.reuters.com/arc/outboundfeeds/rss/category/business/?outputType=xml", "rss"),
    ("Bloomberg mkt", "https://feeds.bloomberg.com/markets/news.rss", "rss"),
    ("WSJ markets", "https://feeds.a.dj.com/rss/RSSMarketsMain.xml", "rss"),
    ("BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml", "rss"),
    ("Economist Fin", "https://www.economist.com/finance-and-economics/rss.xml", "rss"),
    ("BusinessInsider", "https://feeds.businessinsider.com/custom/all", "rss"),
    ("Fortune", "https://fortune.com/feed/", "rss"),
    ("Investing.com", "https://www.investing.com/rss/news.rss", "rss"),
    ("SeekingAlpha", "https://seekingalpha.com/market_currents.xml", "rss"),
    ("Yahoo Fin alt", "https://finance.yahoo.com/rss/", "rss"),
    ("Sky Business", "https://feeds.skynews.com/feeds/rss/business.xml", "rss"),
    ("CNA Business", "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6936", "rss"),
    ("Caixin Global", "https://www.caixinglobal.com/rss/business/", "rss"),
    ("Yicai Global", "https://www.yicaiglobal.com/rss", "rss"),
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", "rss"),
    ("Cointelegraph", "https://cointelegraph.com/rss", "rss"),
    ("Kitco", "https://www.kitco.com/news/rss", "rss"),
]

DATE_RE = re.compile(r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}")


def newest_from_rss(text):
    feed = feedparser.parse(text)
    best = None
    for e in feed.entries[:40]:
        for k in ("published_parsed", "updated_parsed"):
            v = e.get(k)
            if v:
                dt = datetime(*v[:6], tzinfo=timezone.utc)
                if best is None or dt > best:
                    best = dt
                break
    return len(feed.entries), best


def probe(item, px):
    name, url, kind = item
    kw = {"timeout": 12, "headers": {"User-Agent": UA, "Accept": "*/*"}, "verify": False}
    s = requests.Session()
    s.trust_env = False                     # 忽略本机 12430 环境代理
    if px:
        kw["proxies"] = {"http": px, "https": px}
    t0 = time.time()
    try:
        r = s.get(url, **kw)
    except Exception as exc:
        return (name, "ERR", 0, None, f"{type(exc).__name__}", round(time.time() - t0, 1))
    dt = round(time.time() - t0, 1)
    txt = r.text
    n, new = 0, None
    if kind == "rss":
        n, new = newest_from_rss(txt)
    elif kind in ("json", "jsonp"):
        try:
            s2 = txt
            if kind == "jsonp":
                m = re.search(r"^[^(]*\((.*)\)\s*;?\s*$", s2, re.S)
                s2 = m.group(1) if m else s2
            d = json.loads(s2)
            n = _count(d)
        except Exception:
            n = 0
    elif kind == "ths":
        try:
            d = json.loads(txt)
            lst = d["data"]["list"]
            n = len(lst)
            new = datetime.fromtimestamp(int(lst[0]["ctime"]), TZ)
        except Exception:
            n = 0
    elif kind == "em":
        m = re.search(r"ajaxResult\s*=\s*(\{.*\});?\s*$", txt, re.S)
        if m:
            try:
                d = json.loads(m.group(1))
                lst = d.get("LivesList") or []
                n = len(lst)
                t = (lst[0].get("showtime") or "").replace("-", "").replace(" ", "").replace(":", "")
                if len(t) >= 12:
                    new = datetime(int(t[:4]), int(t[4:6]), int(t[6:8]),
                                   int(t[8:10]), int(t[10:12]), tzinfo=TZ)
            except Exception:
                n = 0
    else:
        n = len(re.findall(r"<li[ >]", txt))
        m = DATE_RE.search(txt)
        if m:
            new = m.group(0)
    if new:
        if isinstance(new, datetime):
            age = (datetime.now(TZ) - new.astimezone(TZ)).total_seconds() / 3600
            freshness = f"{new.astimezone(TZ).strftime('%m-%d %H:%M')} ({age:.1f}h前)"
        else:
            freshness = str(new)
    else:
        freshness = "-"
    return (name, r.status_code, n, freshness, r.headers.get("content-type", "")[:26], dt)


def _count(d):
    if isinstance(d, list):
        return len(d)
    for path in (("data", "list"), ("data", "items"), ("data", "roll_data"),
                 ("data",), ("result", "data", "list"), ("LivesList",), ("items",)):
        cur = d
        ok = True
        for k in path:
            if isinstance(cur, dict) and k in cur:
                cur = cur[k]
            else:
                ok = False
                break
        if ok and isinstance(cur, list):
            return len(cur)
    return 0


if __name__ == "__main__":
    px = f"http://127.0.0.1:{sys.argv[1]}" if len(sys.argv) > 1 else None
    print(f"出口：{'代理 ' + px if px else '直连'}    现在 {datetime.now(TZ):%m-%d %H:%M}")
    print(f"{'来源':<20}{'HTTP':>6}{'条目':>5}  {'最新一条':<22}{'耗时':>6}")
    with cf.ThreadPoolExecutor(max_workers=10) as pool:
        for name, code, n, new, hint, dt in pool.map(lambda i: probe(i, px), CAND):
            print(f"{name:<20}{str(code):>6}{n:>5}  {str(new)[:22]:<22}{dt:>5}s  {hint}")
    ok = 0
