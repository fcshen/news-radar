"""验证从官网首页挖出的公告栏目真实路径。"""
import concurrent.futures as cf
import os
import re
from datetime import datetime, timezone, timedelta

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
TZ = timezone(timedelta(hours=8))
PX = "http://127.0.0.1:7897"
os.environ["HTTPS_PROXY"] = PX
os.environ["HTTP_PROXY"] = PX
HDR = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
       "Accept-Language": "zh-CN,zh;q=0.9"}

CAND = [
    ("上期所公告", "https://www.shfe.com.cn/publicnotice/notice/", "https://www.shfe.com.cn/"),
    ("大商所公告239", "http://www.dce.com.cn/dce/channel/list/239.html", "http://www.dce.com.cn/"),
    ("大商所公告239s", "https://www.dce.com.cn/dce/channel/list/239.html", "https://www.dce.com.cn/"),
    ("大商所首页s", "https://www.dce.com.cn/", "https://www.dce.com.cn/"),
    ("大商所内容页", "http://www.dce.com.cn/dce/content/2026/ywggytz/19624913.html", "http://www.dce.com.cn/"),
    ("中金所通知https", "https://www.cffex.com.cn/cn/jystz.html", "https://www.cffex.com.cn/"),
    ("中金所首页https", "https://www.cffex.com.cn/cn/index.html", "https://www.cffex.com.cn/"),
    ("郑商所首页", "http://www.czce.com.cn/cn/index.html", "http://www.czce.com.cn/"),
    ("郑商所首页s", "https://www.czce.com.cn/cn/index.html", "https://www.czce.com.cn/"),
]

DATE_RE = re.compile(r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}")


def probe(item):
    name, url, ref = item
    h = dict(HDR)
    h["Referer"] = ref
    t0 = datetime.now(TZ)
    try:
        r = requests.get(url, headers=h, timeout=15)
    except Exception as e:
        return name, "ERR", f"{type(e).__name__}: {str(e)[:30]}"
    dt = (datetime.now(TZ) - t0).total_seconds()
    txt = r.text
    # 找 2026 年的链接 + 标题
    pairs = re.findall(r"<a[^>]*href=\"([^\"]+)\"[^>]*>([\s\S]{0,160}?)</a>", txt[:80000])
    hits = []
    for u, t in pairs:
        clean = re.sub(r"<[^>]+>", " ", t)
        clean = re.sub(r"\s+", " ", clean).strip()
        if re.search(r"公告|通知|关于|调整|增加|修改|上市|征集|风险|提示", clean) and len(clean) < 80:
            hits.append((u, clean[:42]))
    dates = DATE_RE.findall(txt[:80000])
    return name, str(r.status_code), f"{dt:.1f}s len={len(txt)} 公告={len(hits)} 日期={len(dates)} | {hits[0][1] if hits else ''}"


if __name__ == "__main__":
    print(f"出口：{PX}")
    with cf.ThreadPoolExecutor(max_workers=10) as pool:
        for name, code, note in pool.map(probe, CAND):
            print(f"{name:<20}{code:>6}  {note}")
