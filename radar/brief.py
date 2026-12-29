"""每日定时简报：早报 / 收盘简报 / 晚报，一次汇总推送，不刷屏。

对标 DailyHotApi 的「AI 每日简报」与 newsnow 的聚合视图：
把过去数小时分散的 L1/L2/L3 按主题归类，每类挑最重磅的 2 条，
连同统一三段式影响解读一起合成一条通知，点开落到看板。
"""
import datetime
import re

from . import impact, notify
from .store import atomic_write, iso, now, read_json

SLOT_LOOKBACK = {"morning": 12, "close": 8, "evening": 6}
SLOT_NAME = {"morning": "早报", "close": "收盘简报", "evening": "晚报"}
STATE_FILE = "brief_sent.json"


def _hhmm(text):
    try:
        h, m = str(text).split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def topic_of(ev):
    """复用 impact 的规则表，返回命中的主题名。"""
    text = ((ev.get("title") or "") + " " + (ev.get("title_zh") or "")
            + " " + (ev.get("body") or "")[:300]).lower()
    for name, pat, _s, _f, _u in impact.RULES:
        if re.search(pat, text, flags=re.I):
            return name
    return "其他要闻"


def build(cfg, store, slot):
    """生成 (标题, 正文, 参与条目数)。"""
    from .translate import display_title
    hours = SLOT_LOOKBACK.get(slot, 8)
    cutoff = iso(now() - datetime.timedelta(hours=hours))
    pool = [e for e in store.recent(hours * 60)
            if e.get("level") in ("L1", "L2", "L3")
            and e.get("ts", "") >= cutoff]
    if not pool:
        return "", "", 0
    groups = {}
    for e in pool:
        groups.setdefault(topic_of(e), []).append(e)
    # 主题按组内最高分排序，高分主题在前
    ranked = sorted(groups.items(),
                    key=lambda kv: -max((x.get("score") or 0) for x in kv[1]))
    today = now().strftime("%m-%d")
    head = f"📋 金融雷达 {today} {SLOT_NAME.get(slot, '简报')} · {len(pool)} 条"
    lines = [f"过去 {hours} 小时重点（按主题归类）", ""]
    shown = 0
    for name, evs in ranked[:6]:
        evs.sort(key=lambda x: -(x.get("score") or 0))
        lines.append(f"【{name}】")
        for e in evs[:2]:
            hm = (e.get("ts") or "")[11:16]
            mark = "★" if e.get("watch_hits") else ""
            lines.append(f"{hm} {mark}{display_title(e)[:44]}")
            imp = (e.get("impact") or "").split("｜")[0]
            if imp:
                lines.append(f"   {imp[:70]}")
            shown += 1
        lines.append("")
    lines.append("完整看板与三段影响解读 → " + notify.board_root(cfg))
    return head, "\n".join(lines), shown


def maybe_send(cfg, store, dry_run=False):
    """检查是否到点且当天该时段未发过，发送一条汇总。"""
    bc = (cfg.get("notify") or {}).get("brief") or {}
    if not bc.get("enabled", True):
        return 0
    cur = now()
    minute = cur.hour * 60 + cur.minute
    key_date = cur.strftime("%Y-%m-%d")
    state = read_json(store.dir / STATE_FILE, {})
    sent = 0
    for slot in ("morning", "close", "evening"):
        at = _hhmm(bc.get(slot))
        if at is None or minute < at:
            continue
        key = f"{key_date}:{slot}"
        if key in state:
            continue
        title, body, n = build(cfg, store, slot)
        if not n:
            continue
        if dry_run or notify.deliver(cfg, title, body, notify.board_root(cfg), "L1"):
            state[key] = iso(cur)
            sent += 1
            if not dry_run:
                atomic_write(store.dir / STATE_FILE, state, compact=True)
            print(f"  → 已发送{SLOT_NAME[slot]}（{n} 条重点）")
    return sent
