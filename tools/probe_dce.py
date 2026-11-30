"""大商所公告专项探测：换路径绕过 WAF。

已试过且失败：官网直连/完整头、jina、allorigins、codetabs、corsproxy、
Google/Bing site: RSS。这里试新的一批：
  - Google Translate 代理（translate.goog，出口是 Google IP，境内 WAF 常放行）
  - 更多网页转文本代理
  - 大商所移动端 / JSON API / 旧域名
走 7897 代理模拟 GitHub Actions 海外出口。
"""
import concurrent.futures as cf
import os
import re
from datetime import datetime, timezone, timedelta

import requests

os.environ["HTTPS_PROXY"] = "http://127.0.0.1:7897"
os.environ["HTTP_PROXY"] = "http://127.0.0.1:7897"
TZ = timezone(timedelta(hours=8))

TARGETS = {
    "list": "http://www.dce.com.cn/dce/channel/list/239.html",
    "home": "http://www.dce.com.cn/",
}

# (名称, URL)
CAND = [
    # --- Google Translate 代理 ---
    ("gtrans-list", "https://www-dce-com-cn.translate.goog/dce/channel/list/239.html?_x_tr_sl=zh-CN&_x_tr_tl=en&_x_tr_hl=en"),
    ("gtrans-home", "https://www-dce-com-cn.translate.goog/?_x_tr_sl=zh-CN&_x_tr_tl=en&_x_tr_hl=en"),
    # --- 更多网页代理 ---
    ("allorigins-get", "https://api.allorigins.win/get?url=http%3A%2F%2Fwww.dce.com.cn%2Fdce%2Fchannel%2Flist%2F239.html"),
    ("codetabs-ssl", "https://api.codetabs.com/v1/proxy/?quest=https://www.dce.com.cn/dce/channel/list/239.html"),
    ("jina-home", "https://r.jina.ai/http://www.dce.com.cn/"),
    ("jina-NewPage", "https://r.jina.ai/http://www.dce.com.cn/dce/channel/list/239.html?x=1"),
    # --- 大商所自身其他入口 ---
    ("dce-mobile", "http://m.dce.com.cn/dce/channel/list/239.html"),
    ("dce-https-list", "https://www.dce.com.cn/dce/channel/list/239.html"),
    ("dce-newsapi", "http://www.dce.com.cn/dce/content/2026/ywggytz/19624913.html"),
    ("dce-old", "http://www.dce.com.cn/publicweb/newsAnnouncement/announcementList.html"),
    # --- RSS 聚合/镜像 ---
    ("feeddd-dce", "https://feeddd.org/dce"),
    ("rsshub-dce", "https://rsshub.rssforever.com/dce/notice"),
]

DATE_RE = re.compile(r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}")


def probe(item):
    name, url = item
    t0 = datetime.now(TZ)
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    except Exception as e:
        return name, "ERR", f"{type(e).__name__}: {str(e)[:35]}"
    dt = (datetime.now(TZ) - t0).total_seconds()
    txt = r.text
    # 关键判据：有没有大商所公告特有的路径/content
    has_dce = "dce.com.cn/dce/content/" in txt
    has_waf = ("412" in txt[:400] or "Precondition" in txt[:400])
    dates = len(DATE_RE.findall(txt[:30000]))
    # 找公告标题
    ann = re.findall(r"关于[^<\n]{6,60}(?:公告|通知)", txt)
    return name, str(r.status_code), (
        f"{dt:.1f}s len={len(txt):>6} dce链接={'Y' if has_dce else 'N'} "
        f"WAF={'Y' if has_waf else 'N'} 日期={dates:>2} 公告={len(ann)} "
        f"| {ann[0][:32] if ann else txt[:30].replace(chr(10),' ')}"
    )


if __name__ == "__main__":
    print(f"出口代理 7897  现在 {datetime.now(TZ):%H:%M}")
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        for name, code, note in pool.map(probe, CAND):
            print(f"{name:<16}{code:>5}  {note}")
