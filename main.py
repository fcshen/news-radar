#!/usr/bin/env python3
"""金融事件雷达 · 入口

用法：
  python main.py --once              跑一轮就退出（调试用）
  python main.py --once --dry-run    跑一轮，只打印不推送
  python main.py                     长驻轮询（云端 / 电脑端）
  python main.py --minutes 350       跑 350 分钟后自动退出（GitHub Actions 用）
"""
import argparse
import signal
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

from radar import ai as ai_mod
from radar import brief as brief_mod, collectors, impact as impact_mod
from radar import notify, relevance, translate, watch as watch_mod
from radar.config import load_config
from radar.dedupe import fingerprint, simhash, find_cluster_by_title
from radar.score import apply_score
from radar.store import Store, PushedLedger, is_future, make_event, now, iso, atomic_write

ROOT = Path(__file__).resolve().parent
STOP = False


def _today_key():
    """翻译额度按日计，跨零点自动重置。"""
    return now().strftime("%Y-%m-%d")


def _cache_path(data_dir):
    return Path(data_dir) / "translate_cache.json"


def _sigterm(_sig, _frm):
    global STOP
    STOP = True


try:                       # 被 app.py 以线程方式调用时，主线程之外不能注册信号
    signal.signal(signal.SIGTERM, _sigterm)
    signal.signal(signal.SIGINT, _sigterm)
except ValueError:
    pass


def active_sources(cfg):
    return [s for s in cfg.get("sources", []) if s.get("enabled", True)]


def in_quiet_hours(cfg, dt=None):
    q = (cfg.get("notify") or {}).get("quiet_hours") or {}
    if not q.get("enabled"):
        return False
    dt = dt or now()
    cur = dt.hour * 60 + dt.minute
    start = _hhmm(q.get("start", "23:30"))
    end = _hhmm(q.get("end", "07:00"))
    return (start <= cur or cur < end) if start > end else (start <= cur < end)


def _hhmm(text):
    try:
        h, m = text.split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return 0


def build_event(item, src):
    return make_event(
        title=item["title"],
        body=item.get("body", ""),
        url=item.get("url", ""),
        ts=item.get("ts") or now(),
        source=src["name"],
        tier=src.get("tier", "media"),
        region=src.get("region", "cn"),
        lang=item.get("lang", "zh"),
        channel=src.get("type", "rss"),
    )


def _quote_key(ts):
    """行情异动按 10 分钟分桶：同一时段的多品种异动合成一条。"""
    ts = ts or ""
    if len(ts) < 16:
        return ts[:14]
    try:
        bucket = int(ts[14:16]) // 10
    except ValueError:
        bucket = 0
    return f"{ts[:14]}{bucket}"


def run_round(cfg, store, dry_run=False, verbose=True, ledger=None, due=None):
    """抓一轮到期源，返回 (新增数, 推送数, 结果, 跳过旧条目数)。

    2026-12-29 发现的核心架构 bug：以前这里无条件 `active_sources(cfg)`，
    主循环只用 `due` 判断「要不要跑一轮」，却把 44 个源全抓一遍，导致
    config.yaml 里 30~900 秒的 interval 全部失效——CoinDesk 每 30 秒被打一次
    必然 429，jina 三家交易所每 30 秒并发打公共代理必然限流，上游压力与
    非金融 L0 噪音都放大了几十倍。现在只抓真正到期的源。
    """
    srcs = list(due) if due is not None else active_sources(cfg)
    ledger = ledger or PushedLedger(store.dir)
    results = []
    if not srcs:
        return 0, 0, [], 0
    # 按「谁先抓完先处理」收结果，不再按提交顺序逐个阻塞等：
    # 以前某个 jina 源卡 20~40 秒，会把后面已经抓好的新浪/金十全堵住。
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(srcs)))) as pool:
        futures = {pool.submit(collectors.collect, s): s for s in srcs}
        try:
            for fut in as_completed(futures, timeout=45):
                src = futures[fut]
                try:
                    items, status = fut.result(timeout=5)
                except Exception as exc:
                    items, status = [], f"超时 {type(exc).__name__}"
                results.append((src, items, status))
                if verbose:
                    flag = "✓" if items else "·"
                    print(f"  {flag} {src['name']:<14} {status}")
        except TimeoutError:
            for fut, src in futures.items():
                if not fut.done():
                    results.append((src, [], "超时 45s"))
                    if verbose:
                        print(f"  · {src['name']:<14} 超时 45s")

    # 近期事件构成聚类池（带标题，用于标题相似度判定）
    recent = store.recent(240)
    cluster_pool = [(e["cluster_id"], e.get("sh", 0), e["title"])
                    for e in recent if e.get("sh")]
    by_cluster = {e["cluster_id"]: e for e in recent}

    # 行情异动：10 分钟窗口内只推一条
    quote_win = {}
    for e in recent:
        if e.get("channel") == "quote":
            quote_win[_quote_key(e.get("ts", ""))] = e["cluster_id"]

    backfill = int(cfg.get("runtime", {}).get("backfill_minutes", 120))
    cutoff = now() - timedelta(minutes=backfill)
    new_events, push_queue = [], []
    queued = set()          # 本轮已排队的 id，防止同一事件重复入队
    skipped_old = 0
    skipped_future = 0

    for src, items, _ in results:
        for item in items[:40]:
            ts = item.get("ts")
            if ts is not None and ts < cutoff:
                skipped_old += 1        # RSS 里的历史文章，不当新消息
                continue
            if is_future(ts):
                skipped_future += 1     # 时间还没到（联邦公报预发布文档），不入库不推送
                continue
            key = item.get("key")
            fp = fingerprint(item["title"], item.get("body", ""))
            if key:
                fp = key
            if store.has_seen(fp):
                continue
            store.mark_seen(fp)

            ev = build_event(item, src)
            # 英文消息先补中文标题：看板、摘要、推送都用得上。
            # 失败不阻塞入库，只保留原文 + EN 标记。
            if ev.get("lang") == "en":
                try:
                    translate.fill_title(ev, cfg, today=_today_key())
                except Exception:
                    pass
            sh = simhash(ev["title"])
            ev["sh"] = sh

            # 同一事件：标题相似度判定（不再只比前 14 字）
            cid = find_cluster_by_title(ev["title"], cluster_pool)
            if cid:
                host = by_cluster.get(cid)
                if host:
                    if ev["source"] not in host["sources"]:
                        host["sources"].append(ev["source"])
                    apply_score(host, cfg, source_count=len(host["sources"]))
                    watch_mod.apply(host, cfg)
                    if (not host.get("pushed") and host["level"] in ("L2", "L3")
                            and host["score"] >= cfg["thresholds"]["push"]
                            and host["id"] not in queued):
                        queued.add(host["id"])
                        push_queue.append(host)
                continue

            ev["cluster_id"] = fp[:12]
            apply_score(ev, cfg, source_count=1)
            watch_mod.apply(ev, cfg)

            # 综合媒体里的刑案/踩踏/娱乐/人物故事，明显与金融市场无关，不进看板
            if relevance.is_noise(ev, cfg):
                continue

            # 行情异动：并入同一 10 分钟窗口的首条，不重复推
            if ev["channel"] == "quote":
                wk = _quote_key(ev["ts"])
                host_cid = quote_win.get(wk)
                host = by_cluster.get(host_cid)
                if host:
                    host["alts"] = (host.get("alts") or []) + [ev["title"]]
                    continue
                quote_win[wk] = ev["cluster_id"]

            cluster_pool.append((ev["cluster_id"], sh, ev["title"]))
            by_cluster[ev["cluster_id"]] = ev
            new_events.append(ev)

            if ev["level"] in ("L2", "L3"):
                if in_quiet_hours(cfg) and ev["level"] == "L2":
                    # 打上静默积压标记：07:00 后第一轮无条件补推，不再依赖
                    # 固定分钟窗口。此前 11 条夜间 L2 就是被 90 分钟窗口漏掉的。
                    ev["quiet_pending"] = True
                    continue
                if ev["id"] not in queued:
                    queued.add(ev["id"])
                    push_queue.append(ev)

    # 所有新事件统一做 AI 中文摘要（智谱 glm-4-flash 免费线路，三层降级）。
    # 看板、摘要、推送共用同一份结果，避免各写各的。
    # 并发调用，避免一轮几十条串行拖垮采集节奏；并发上限保守，防止触发限流。
    #
    # 但中文短快讯不摘要：新浪7×24、金十这类快讯本身只有二三十字，
    # 标题就是完整消息。再让 AI 压一遍只会丢信源（"据英国金融时报"）
    # 和限定词（"加密货币DeFi" → "DeFi"），是净损失。
    # 英文短消息仍要走 AI —— 那里要的是翻译，不是压缩。
    SHORT_MSG_CHARS = 90

    def _summarize_one(ev):
        is_en = ev.get("lang") == "en"
        full_len = len(ev.get("title") or "") + len(ev.get("body") or "")
        if not is_en and full_len < SHORT_MSG_CHARS:
            return ev          # 中文短快讯：原文即最精确表述，跳过 AI
        title_zh, summary, impact, engine = ai_mod.summarize(ev, cfg)
        if engine and engine not in ("off",):
            ev["engine"] = engine
        # AI 给的标题比机翻准，优先覆盖；机翻结果留着兜底
        if title_zh:
            if ev.get("lang") == "en":
                ev["title_zh"] = title_zh
            elif not ev.get("title_zh"):
                ev["title_zh"] = title_zh
        # 无 AI 时英文正文用机翻兜底，入库阶段若已补过就直接沿用
        if not summary and ev.get("lang") == "en":
            summary = ev.get("summary") or translate.body_summary(
                ev, cfg, today=_today_key())
        if summary:
            ev["summary"] = summary
        # 规则解读保底统一三段式；AI 判断作为补充行，两者不互相覆盖
        impact_mod.apply(ev, impact)
        return ev

    def _run_batch(batch):
        if not batch:
            return
        # 智谱 glm-4-flash 免费档并发限制低（免费用户约 2 并发），
        # 并发过高会触发 429 限流，反而导致更多请求降级到本地兜底。
        workers = min(2, max(1, len(batch)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in pool.map(_summarize_one, batch):
                pass

    def _push(evs):
        n = 0
        for ev in evs:
            if ev.get("level") == "L0":
                continue
            # 全局推送账本：跨轮、跨进程、跨重启的最后一道防重复闸门
            if ledger.already(ev):
                ev["pushed"] = True
                continue
            ev["tries"] = int(ev.get("tries", 0)) + 1
            if notify.push_event(cfg, ev, dry_run=dry_run):
                ev["pushed"] = True  # 只有真的送达才置位；失败留给下一轮补推
                ledger.mark(ev)      # 立即原子落盘，防止超时被杀后重推
                n += 1
        if n and not dry_run:
            # 通知后台提交脚本：有新推送就打破 120 秒等待，尽快上看板
            try:
                atomic_write(store.dir / ".urgent", {"at": iso(now())}, compact=True)
            except Exception:
                pass
        return n

    # 分两批走：要推送的（L2/L3）先给规则解读 → 先入库 → 立刻推，
    # 推送发出去之后再补 AI 摘要/研判（只更新看板，不拖慢通知）。
    # 以前把 AI 放在推送前，两并发队列排几条就把紧急消息压了几十秒。
    pq_ids = {e["id"] for e in push_queue}
    urgent = [e for e in new_events if e["id"] in pq_ids]
    rest = [e for e in new_events if e["id"] not in pq_ids]

    added = 0
    pushed = 0

    if urgent:
        for ev in urgent:
            impact_mod.apply(ev)
        added += store.add_events(urgent)
        store.save_events()          # 先落盘，下一轮数据提交就能带上它
        # 新事件优先，随后是老事件（本轮只补了信源、分数够了才补推的）
        pushed += _push([e for e in push_queue if e["id"] in pq_ids])
        pushed += _push([e for e in push_queue if e["id"] not in pq_ids])
        _run_batch(urgent)           # 通知已送达，再补 AI 摘要与更细研判
        store.save_events()
    elif push_queue:
        pushed += _push(push_queue)

    if rest:
        # 先给每条补统一三段式影响解读（零延迟、100% 覆盖）
        for ev in rest:
            impact_mod.apply(ev)
        # 一轮最多做这么多次 AI 摘要。新源接入后的首轮可能一次灌进上百条
        # （回溯 60 分钟），全量排队会把一轮拖到几分钟，30 秒的采集节奏就断了。
        # 只挑分数最高的若干条去摘要，其余保留原文——宁可少一段摘要，
        # 也不能让推送和入库卡在摘要上。
        AI_PER_ROUND = 15
        rest.sort(key=lambda e: -(e.get("score") or 0))
        _run_batch(rest[:AI_PER_ROUND])
        added += store.add_events(rest)

    pushed += sweep_unpushed(cfg, store, dry_run=dry_run, ledger=ledger)

    # 记录每个源最后一次抓取的结果，供 tools/source_health.py 显示"为什么零产出"。
    # 光统计条目数只能看出"没出东西"，看不出是被墙、还是接口改版、还是 RSS 停了。
    # interval 生效后每轮只抓部分源，必须合并旧记录，否则状态表会被截成几行。
    try:
        from radar.store import read_json
        status = read_json(store.dir / "source_status.json", {})
        if not isinstance(status, dict):
            status = {}
        for src, items, st in results:
            status[src["name"]] = {"st": str(st)[:80], "n": len(items), "at": iso(now())}
        atomic_write(store.dir / "source_status.json", status, compact=True)
    except Exception:
        pass

    if verbose and skipped_future:
        print(f"  （跳过 {skipped_future} 条时间未到的预发布条目）")
    return added, pushed, results, skipped_old


def _in_quiet_span(ts, cfg):
    """判断某条事件的时间戳是否落在免打扰区间内。"""
    q = (cfg.get("notify") or {}).get("quiet_hours") or {}
    if not q.get("enabled"):
        return False
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return False
    cur = dt.hour * 60 + dt.minute
    start = _hhmm(q.get("start", "23:30"))
    end = _hhmm(q.get("end", "07:00"))
    return (start <= cur or cur < end) if start > end else (start <= cur < end)


def sweep_unpushed(cfg, store, dry_run=False, limit=12, ledger=None):
    """补推兜底：把「静压住的」和「推送失败」的 L2/L3 送出去。

    2026-12-29 实测发现的洞：静默时段 23:30–07:00 长 7.5 小时，而补推窗口只有
    90 分钟。07:00 后回扫 90 分钟，23:30–05:30 被压住的 11 条 L2（含 100 分的
    「特朗普称美联储为美国最大敌人」）超出窗口，永久漏推且账本无记录。
    现在分两层彻底闭环：
      ① 静默积压：按 quiet_pending 标记或时间戳是否落在静默区间识别，**不受
         retry_minutes 限制**。8 小时内的逐条补推；更早的历史遗留合并成一条
         汇总推送，既补上信息又不刷屏；推完清标记，跨轮推进直到清零。
      ② 常规失败重试：retry_minutes 窗口内 tries < retry_max 的未送达条目。
    """
    if in_quiet_hours(cfg):
        return 0
    ledger = ledger or PushedLedger(store.dir)
    rt = cfg.get("runtime") or {}
    win = int(rt.get("retry_minutes", 90))
    max_tries = int(rt.get("retry_max", 3))
    cutoff = iso(now() - timedelta(minutes=win))

    sent = 0

    # ① 静默积压：完全脱离固定窗口，确保不管采集何时恢复都不会丢
    quiet = [e for e in store.recent(24 * 60)
             if e.get("level") in ("L2", "L3")
             and not e.get("pushed")
             and (e.get("quiet_pending") or _in_quiet_span(e.get("ts", ""), cfg)
                  or int(e.get("tries", 0)) == 0)   # 从未尝试推送=漏推，兜住任何原因
             and not ledger.already(e)]
    fresh, old = [], []
    for ev in quiet:
        try:
            age_h = (now() - datetime.fromisoformat(ev["ts"])).total_seconds() / 3600
        except (TypeError, ValueError):
            age_h = 0
        (fresh if age_h <= 8 else old).append(ev)
    fresh.sort(key=lambda x: -(x.get("score") or 0))
    for ev in fresh[:limit]:
        ev["tries"] = int(ev.get("tries", 0)) + 1
        if notify.push_event(cfg, ev, dry_run=dry_run):
            ev["pushed"] = True
            ev.pop("quiet_pending", None)
            ledger.mark(ev)
            sent += 1
        else:
            break                    # 通道整体不通，这一轮别再硬打
    if old:
        old.sort(key=lambda x: x["ts"])
        title = f"📋 重要消息补推 {len(old)} 条"
        if notify.push_digest(cfg, old, dry_run=dry_run, title=title):
            for ev in old:
                ev["pushed"] = True
                ev.pop("quiet_pending", None)
            sent += 1

    # ② 常规推送失败重试
    cand = [e for e in store.recent(win)
            if e.get("level") in ("L2", "L3")
            and not e.get("pushed")
            and e.get("ts", "") >= cutoff
            and int(e.get("tries", 0)) < max_tries]
    cand.sort(key=lambda x: x["ts"])
    for ev in cand[:limit]:
        if ledger.already(ev):
            ev["pushed"] = True
            continue
        ev["tries"] = int(ev.get("tries", 0)) + 1
        if notify.push_event(cfg, ev, dry_run=dry_run):
            ev["pushed"] = True
            ledger.mark(ev)
            sent += 1
        else:
            break
    if sent:
        print(f"  → 补推 {sent} 条（静默积压 / 此前未送达）")
    return sent


def send_digest(cfg, store, dry_run=False, verbose=True):
    pool = [e for e in store.recent(24 * 60) if e["level"] == "L1" and not e.get("pushed")]
    if not pool:
        return 0
    # 摘要里英文消息也要中文：能调 AI 就用 AI，否则机翻标题
    today = _today_key()
    for ev in pool:
        if ev.get("lang") == "en" and not ev.get("title_zh"):
            translate.fill_title(ev, cfg, today=today)
    ok = notify.push_digest(cfg, pool, dry_run=dry_run)
    if ok:
        for e in pool:
            e["pushed"] = True
    if verbose:
        print(f"  → 摘要推送 {len(pool)} 条")
    return len(pool)


def run(minutes=0, dry_run=False, data_dir=None, once=False, on_round=None):
    """采集主循环。app.py 与命令行共用，返回退出码。"""
    cfg = load_config()
    rt = cfg.get("runtime", {})
    poll = int(rt.get("poll_seconds", 30))
    max_minutes = minutes or int(rt.get("max_run_minutes", 350))

    store = Store(data_dir or (ROOT / "data"))
    ledger = PushedLedger(store.dir)
    translate.load_cache(_cache_path(store.dir))
    deadline = now() + timedelta(minutes=max_minutes)

    try:
        from zoneinfo import ZoneInfo
        tzname = rt.get("timezone", "Asia/Shanghai")
        deadline = datetime.now(ZoneInfo(tzname)) + timedelta(minutes=max_minutes)
    except Exception:
        tzname = "Asia/Shanghai"

    print(f"[{now():%H:%M:%S}] 启动采集 · 源 {len(active_sources(cfg))} 个 · "
          f"轮询 {poll}s · 最长 {max_minutes}min · dry_run={dry_run}")

    # 回溯：首轮直接跑，后续按间隔
    next_due = {s["name"]: now() for s in active_sources(cfg)}
    last_digest = now()
    last_sweep = now()
    last_brief = now()
    rounds = 0

    while not STOP:
        cur = now()
        if cur >= deadline:
            print(f"[{cur:%H:%M:%S}] 到达运行时限，正常退出")
            break

        due = [s for s in active_sources(cfg)
               if next_due.get(s["name"], cur) <= cur]
        if due:
            rounds += 1
            print(f"\n[{cur:%H:%M:%S}] 第 {rounds} 轮 · {len(due)} 个源到期")
            try:
                added, pushed, _, skipped = run_round(
                    cfg, store, dry_run=dry_run, ledger=ledger, due=due)
                print(f"  → 新增 {added} · 推送 {pushed} · 跳过旧条目 {skipped}")
                store.save_all()
                if on_round:
                    on_round(added, pushed, len(store.events))
            except Exception:
                traceback.print_exc()
            # 按「轮起点」而不是「轮结束」算下次到期：一轮抓取花 20~40 秒时，
            # 不该把每个源的间隔顺延成 interval + 轮耗时，否则实际节奏被拉长。
            for s in due:
                next_due[s["name"]] = cur + timedelta(
                    seconds=int(s.get("interval", 60)))
        elif (now() - last_sweep) >= timedelta(seconds=60):
            # 没有到期源时也要独立扫一次静默积压/失败补推，别让补推跟着源间隔走
            try:
                sweep_unpushed(cfg, store, dry_run=dry_run, ledger=ledger)
                store.save_events()
            except Exception:
                traceback.print_exc()
            last_sweep = now()

        if (now() - last_brief) >= timedelta(seconds=60):
            try:
                brief_mod.maybe_send(cfg, store, dry_run=dry_run)
            except Exception:
                traceback.print_exc()
            last_brief = now()

        if ((cfg.get("notify") or {}).get("brief") or {}).get("hourly_digest", False) \
                and (now() - last_digest) >= timedelta(hours=1):
            try:
                send_digest(cfg, store, dry_run=dry_run)
                store.save_events()
            except Exception:
                traceback.print_exc()
            last_digest = now()

        if once:
            break
        time.sleep(min(poll, 5))

    store.save_all()
    translate.save_cache(_cache_path(store.dir))
    print(f"[{now():%H:%M:%S}] 已退出，事件库 {len(store.events)} 条")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--minutes", type=int, default=0, help="运行多少分钟后退出")
    ap.add_argument("--dry-run", action="store_true", help="不推送，只打印")
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args()
    return run(minutes=args.minutes, dry_run=args.dry_run,
               data_dir=args.data_dir, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
