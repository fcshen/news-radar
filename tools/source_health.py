#!/usr/bin/env python3
"""按源体检：抓出"配置了但一条不出"的源。

为什么需要它：2026-11-30 排查发现 33 个源里有 6 个是"能打开但零产出"——
人民网两个 RSS 内容冻结在 2025-06，WSJ 两路停在 2025-01，Reuters 已 404，
华尔街见闻走的 RSSHub 从机房根本连不上。它们不报错、不影响整体出数据，
所以谁也没发现，白占配置位。

用法：
    python tools/source_health.py                # 近 3 天
    python tools/source_health.py --days 1
    python tools/source_health.py --json         # 机器可读

退出码：窗口内有启用源零产出 → 1；否则 0。
CI 里用 continue-on-error 收着：新加的源第一轮本来就没历史，不该让任务变红。
"""
import argparse
import collections
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TZ = timezone(timedelta(hours=8))


def load_sources():
    import yaml
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    return [s for s in (cfg.get("sources") or []) if s.get("enabled", True)]


def load_events():
    p = Path(os.environ.get("DATA_DIR") or (ROOT / "data")) / "events.json"
    if not p.exists():
        return []
    d = json.loads(p.read_text(encoding="utf-8"))
    return d.get("events", d) if isinstance(d, dict) else d


def load_status():
    """每源最后一次抓取的结果，由 main.py 每轮写入。"""
    p = Path(os.environ.get("DATA_DIR") or (ROOT / "data")) / "source_status.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def parse_ts(s):
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=TZ)
    except (TypeError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=3)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    sources = load_sources()
    events = load_events()
    status = load_status()
    now = datetime.now(TZ)
    win = timedelta(days=args.days)
    day = timedelta(days=1)

    total = collections.Counter()
    recent = collections.Counter()
    last = {}
    for e in events:
        src = e.get("source") or "?"
        total[src] += 1
        ts = parse_ts(e.get("ts"))
        if not ts:
            continue
        if ts >= now - win:
            recent[src] += 1
        if src not in last or ts > last[src]:
            last[src] = ts

    rows = []
    for s in sources:
        name = s.get("name") or s.get("type")
        n = recent.get(name, 0)
        lt = last.get(name)
        rows.append({
            "name": name,
            "type": s.get("type"),
            "tier": s.get("tier"),
            "in_window": n,
            "total": total.get(name, 0),
            "last": lt.strftime("%m-%d %H:%M") if lt else "-",
            "idle_h": round((now - lt).total_seconds() / 3600, 1) if lt else None,
            "silent": n == 0,
            "last_status": (status.get(name) or {}).get("st", ""),
        })
    rows.sort(key=lambda r: (not r["silent"], -r["in_window"]))

    dead = [r for r in rows if r["silent"]]

    if args.json:
        print(json.dumps({"days": args.days, "total": len(rows),
                          "silent": dead, "rows": rows}, ensure_ascii=False, indent=2))
    else:
        print(f"共 {len(rows)} 个启用源 · 窗口 {args.days:g} 天 · "
              f"库内 {sum(total.values())} 条 · 现在 {now:%m-%d %H:%M}")
        print(f"\n{'来源':<20}{'窗口':>6}{'累计':>7}{'最后一条':>12}{'闲置':>8}")
        for r in rows:
            mark = "  ← 零产出" if r["silent"] else ""
            idle = f"{r['idle_h']}h" if r["idle_h"] is not None else "-"
            print(f"{r['name']:<20}{r['in_window']:>6}{r['total']:>7}"
                  f"{r['last']:>12}{idle:>8}{mark}")
        print(f"\n零产出 {len(dead)} / {len(rows)}")
        for r in dead:
            # GitHub Actions 会把这种行渲染成一条 warning 注释
            why = f" · 最后状态：{r['last_status']}" if r["last_status"] else ""
            print(f"::warning title=源零产出::{r['name']}（{r['type']}）"
                  f"窗口 {args.days:g} 天内 0 条{why}")

    return 1 if dead else 0


if __name__ == "__main__":
    sys.exit(main())
