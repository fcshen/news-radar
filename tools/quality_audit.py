#!/usr/bin/env python3
"""全链路质量巡检：主动找错，不等用户来报。

由 watchdog 每 20 分钟跑一次（也支持本地手动跑）：
    python tools/quality_audit.py

查的不是「进程活没活」，而是「数据对不对、有没有漏」：
  1. feed 三段式影响解读覆盖率（必须 100%）
  2. feed 重复标题 / 未来时间戳 / 时区漂移
  3. 近 24h 高分 L2/L3 是否漏推（既未推送也不在全局账本里）
  4. 活跃源断流：48h 内有产出、近 8h 却零产出的非官方低频源
  5. 数据新鲜度（generated 落后超过阈值）

只用标准库，只读 data/，不修改任何文件；问题一律以 ::warning 输出，
不让 watchdog 变红（新源刚接入、夜间静默都可能短暂触发，避免狼来了）。
"""
import collections
import datetime as dt
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DATA_DIR") or (ROOT / "data"))
TZ = dt.timezone(dt.timedelta(hours=8))


def now():
    return dt.datetime.now(TZ)


def load(name, default):
    p = DATA / name
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return default


def parse_ts(s):
    try:
        x = dt.datetime.fromisoformat((s or "").replace("Z", "+00:00"))
        return x if x.tzinfo else x.replace(tzinfo=TZ)
    except (TypeError, ValueError):
        return None


def warn(title, msg):
    print(f"::warning title={title}::{msg}")
    print(f"  [WARN] {title}: {msg}")


def main():
    feed = load("feed.json", {})
    events = load("events.json", {})
    ledger = load("pushed.json", {})
    issues = 0

    evs = feed.get("events", []) if isinstance(feed, dict) else []
    gen = parse_ts(feed.get("generated", "")) if isinstance(feed, dict) else None
    n = len(evs)
    print(f"质量巡检 · {now():%m-%d %H:%M} · feed {n} 条 · 事件库 {len(events.get('events', [])) if isinstance(events, dict) else len(events)} 条")

    # 1. 新鲜度
    if gen is None:
        warn("数据无生成时刻", "feed.json 缺少 generated 字段")
        issues += 1
    else:
        age = (now() - gen).total_seconds() / 60
        print(f"  数据年龄 {age:.1f} 分钟")
        if age >= 25:
            warn("数据陈旧", f"generated 已落后 {age:.0f} 分钟")
            issues += 1

    if not evs:
        warn("空 feed", "feed.json 没有事件")
        return 0

    # 2. 三段式解读覆盖
    tri = sum(1 for e in evs if all(k in (e.get("impact") or "") for k in ("股市：", "基金：", "期货：")))
    if tri != n:
        warn("影响解读覆盖不全", f"仅 {tri}/{n} 条含股市/基金/期货三段")
        issues += 1
    else:
        print(f"  impact 三段式 {tri}/{n} ✓")

    # 3. 重复标题 / 未来时间戳 / 时区
    titles = collections.Counter((e.get("title_zh") or e.get("title") or "").strip() for e in evs)
    dups = [(t, c) for t, c in titles.items() if c > 1 and t]
    if dups:
        warn("feed 重复标题", f"{len(dups)} 组重复：{dups[0][1]}× {dups[0][0][:50]}")
        issues += 1

    future = [e for e in evs if (ts := parse_ts(e.get("ts"))) and ts > now() + dt.timedelta(minutes=10)]
    if future:
        warn("未来时间戳", f"{len(future)} 条时间戳超过当前 10 分钟")
        issues += 1

    off_tz = [e for e in evs if not (e.get("ts") or "").endswith("+08:00")]
    if off_tz:
        warn("时区漂移", f"{len(off_tz)} 条时间戳不是 +08:00，卡片时间会显示错")
        issues += 1

    # 4. 高分 L2/L3 漏推
    # 只查「已发生超过 8 小时」的条目，避开静默时段刚压住、尚在补推窗口内的正常条目。
    all_ev = events.get("events", []) if isinstance(events, dict) else events
    ledger_titles = " || ".join((v or {}).get("t", "") for v in (ledger.values() if isinstance(ledger, dict) else []))
    old_cut = now() - dt.timedelta(hours=8)
    day_cut = now() - dt.timedelta(hours=24)
    missed = []
    for e in all_ev:
        if e.get("level") not in ("L2", "L3") or e.get("pushed"):
            continue
        if (e.get("score") or 0) < 80:
            continue
        ts = parse_ts(e.get("ts"))
        if not ts or not (day_cut <= ts <= old_cut):
            continue
        if int(e.get("tries", 0)) >= 3:
            continue
        title = (e.get("title_zh") or e.get("title") or "")[:16]
        if title and title in ledger_titles:
            continue
        missed.append(e)
    if missed:
        missed.sort(key=lambda x: -(x.get("score") or 0))
        top = missed[0]
        warn("高分消息漏推", f"近 24h 有 {len(missed)} 条 score>=80 的 L2/L3 未推送且不在账本；"
             f"最高 {top.get('score')} 分：{(top.get('title_zh') or top.get('title') or '')[:50]}")
        issues += 1
    else:
        print("  高分漏推 0 ✓")

    # 5. 活跃源断流（48h 有产出但近 8h 零产出；官方低频源不算）
    h48, h8 = now() - dt.timedelta(hours=48), now() - dt.timedelta(hours=8)
    active48, active8 = collections.Counter(), collections.Counter()
    for e in all_ev:
        ts = parse_ts(e.get("ts"))
        if not ts or ts < h48:
            continue
        s = e.get("source") or ""
        active48[s] += 1
        if ts >= h8:
            active8[s] += 1
    dried = [s for s, c in active48.items() if c >= 10 and active8[s] == 0]
    if dried:
        warn("活跃源断流", f"{len(dried)} 个近 48h 有产出但近 8h 静默的源：{', '.join(dried[:8])}")
        issues += 1
    else:
        print("  活跃源断流 0 ✓")

    # 6. 数据体积与 RSS 输出（events.json 超过 12MB 会拖慢 git 同步与 Actions checkout）
    ev_path = DATA / "events.json"
    if ev_path.exists():
        mb = ev_path.stat().st_size / 1048576
        print(f"  事件库体积 {mb:.1f} MB")
        if mb > 12:
            warn("事件库膨胀", f"events.json 已达 {mb:.1f} MB，检查 keep_days / 上限是否生效")
            issues += 1
    if not (DATA / "feed.xml").exists():
        warn("RSS 未生成", "缺少 feed.xml，RSS 订阅会 404")
        issues += 1

    # 7. feed 分层：推荐视图（L1/L2/L3）不应被 L0 归档挤掉
    hi = sum(1 for e in evs if e.get("level") in ("L1", "L2", "L3"))
    print(f"  推荐视图可用 {hi}/{n} 条")
    if hi < n * 0.4:
        warn("feed 分层失效", f"L1/L2/L3 仅占 {hi}/{n}，L0 挤占了推荐窗口")
        issues += 1

    print(f"巡检完成：{issues} 项待查")
    return 0


if __name__ == "__main__":
    sys.exit(main())
