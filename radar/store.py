"""存储层：JSON 文件即数据库，原子写入，支持并发安全。"""
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))


def now() -> datetime:
    return datetime.now(TZ)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ).isoformat(timespec="seconds")


def is_future(ts, slack_minutes: int = 10) -> bool:
    """时间在未来的条目。

    为什么需要：联邦公报（Federal Register）这类源的发布时间是文档的
    公开/生效日，会比现在晚一天。这种"还没发生"的条目如果照常入库，
    会按时间倒序长期霸占列表头部，还会被当成突发消息推送出去。
    """
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt > now() + timedelta(minutes=slack_minutes)


def atomic_write(path: Path, data, compact: bool = False) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if isinstance(data, str):
                f.write(data)
            elif compact:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


class Store:
    # 30 天 / 20000 条时 events.json 达 24MB，每 2 分钟全量提交一次会让
    # git 仓库持续膨胀（实测 .git 已 183MB），拖慢 Actions checkout 与本地同步。
    # 看板只展示最近几小时、去重账本 24h、补推窗口 24h，10 天 / 6000 条足够。
    def __init__(self, data_dir="data", keep_days=10):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.json"
        self.feed_path = self.dir / "feed.json"
        self.seen_path = self.dir / "seen.json"
        self.keep_days = keep_days
        self.events = read_json(self.events_path, [])
        self.seen = read_json(self.seen_path, {})

    # ---------- 事件 ----------
    def add_events(self, new_events):
        """按 id 去重追加，返回真正新增的条数。"""
        known = {e["id"] for e in self.events}
        added = 0
        for e in new_events:
            if e["id"] not in known:
                # 正文留 400 字足够核对原文；全量长文只会撑大 events.json
                if len(e.get("body") or "") > 400:
                    e["body"] = e["body"][:400]
                self.events.append(e)
                known.add(e["id"])
                added += 1
        if added:
            self.events.sort(key=lambda x: x["ts"], reverse=True)
            self._trim()
        return added

    def recent(self, minutes=180):
        cutoff = iso(now() - timedelta(minutes=minutes))
        return [e for e in self.events if e["ts"] >= cutoff]

    def _trim(self):
        cutoff = iso(now() - timedelta(days=self.keep_days))
        self.events = [e for e in self.events if e["ts"] >= cutoff][:6000]

    def save_events(self):
        atomic_write(self.events_path, self.events)
        self.save_feed()

    # ---------- 前端轻量数据 ----------
    # 手机端首屏只需要最近若干条 + 展示必需的字段。events.json 是全量归档
    # （900+ 条、约 900KB），在移动网络下首屏要等十几秒，故另出一份精简版。
    FEED_FIELDS = ("id", "ts", "title", "title_zh", "summary", "url", "source",
                   "tier", "region", "lang", "level", "impact", "impact_ai",
                   "alts", "watch_hits")
    FEED_LIMIT = 400
    L0_CAP = 80            # L0 归档最多占 80 条，其余名额留给 L1/L2/L3
    BODY_CAP = 220

    def build_feed(self, limit=None):
        limit = limit or self.FEED_LIMIT
        # 过滤掉"时间还没到"的条目：历史里已混入过联邦公报的预发布文档，
        # 不清掉就会长期占着前 300 条窗口，把真正的最新消息挤出去。
        rows = [e for e in self.events if not is_future(e.get("ts"))]
        # 实测 400 条窗口里 329 条是 L0（82%），推荐视图只剩 71 条、覆盖 108 分钟。
        # 分层取样：L1/L2/L3 优先占满 320 条，L0 只留 80 条供「全部」视图核对，
        # 推荐视图的信息覆盖从不到 2 小时扩大到十几小时，且文件更小。
        hi = [e for e in rows if e.get("level") in ("L1", "L2", "L3")][:limit - self.L0_CAP]
        lo = [e for e in rows if e.get("level") not in ("L1", "L2", "L3")][:self.L0_CAP]
        rows = sorted(hi + lo, key=lambda e: e["ts"], reverse=True)
        out = []
        for e in rows:
            item = {k: e[k] for k in self.FEED_FIELDS
                    if e.get(k) not in (None, "", [])}
            # 旧版本入库的消息没有影响解读、或只有单段 AI 判断；生成 feed 时
            # 统一按「股市/基金/期货」三段补齐，旧 AI 判断挪到 impact_ai 不丢，
            # 保证看板 400 条每一条底部格式一致，且不改历史 events.json 归档。
            old_imp = item.get("impact") or ""
            if not old_imp.startswith("股市："):
                from . import impact as impact_mod
                item["impact"] = impact_mod.explain(item)
                if old_imp and old_imp != "无关" and not item.get("impact_ai"):
                    item["impact_ai"] = old_imp
            body = (e.get("body") or "").strip()
            if body:
                item["body"] = body[: self.BODY_CAP]
            srcs = e.get("sources") or []
            if len(srcs) > 1:          # 只有一个来源时不重复写
                item["sources"] = srcs
            out.append(item)
        return {"total": len(self.events), "generated": iso(now()), "events": out}

    def save_feed(self):
        feed = self.build_feed()
        atomic_write(self.feed_path, feed, compact=True)
        self.save_rss(feed)

    def save_rss(self, feed):
        """同步导出 RSS 2.0，方便用任意 RSS 阅读器订阅（无需登录、无需 VPN）。"""
        from email.utils import format_datetime
        from xml.sax.saxutils import escape
        items = [e for e in feed["events"] if e.get("level") in ("L1", "L2", "L3")][:60]
        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<rss version="2.0"><channel>',
            '<title>金融事件雷达</title>',
            '<link>https://fcshen.github.io/news-radar/</link>',
            '<description>多源金融事件聚合，含股市/基金/期货三段影响解读</description>',
            f'<lastBuildDate>{format_datetime(now())}</lastBuildDate>',
        ]
        for e in items:
            title = escape((e.get("title_zh") or e.get("title") or "").strip())
            desc = escape(" ".join(filter(None, [
                e.get("summary") or e.get("body") or "",
                e.get("impact") or "",
            ]))[:400])
            link = escape(e.get("url") or "")
            try:
                pub = format_datetime(datetime.fromisoformat(e["ts"]))
            except (ValueError, KeyError):
                pub = format_datetime(now())
            lines.extend([
                "<item>",
                f"<title>{title}</title>",
                f"<link>{link}</link>",
                f"<guid isPermaLink=\"false\">{escape(e.get('id', ''))}</guid>",
                f"<pubDate>{pub}</pubDate>",
                f"<description>{desc}</description>",
                "</item>",
            ])
        lines.append("</channel></rss>")
        atomic_write(self.dir / "feed.xml", "\n".join(lines), compact=False)

    # ---------- 指纹 ----------
    def has_seen(self, fp):
        return fp in self.seen

    def mark_seen(self, fp):
        self.seen[fp] = iso(now())

    def mark_many(self, fps):
        for fp in fps:
            self.mark_seen(fp)

    def save_seen(self, keep_days=7):
        cutoff = iso(now() - timedelta(days=keep_days))
        self.seen = {k: v for k, v in self.seen.items() if v >= cutoff}
        atomic_write(self.seen_path, self.seen)

    def save_all(self):
        self.save_events()
        self.save_seen()


class PushedLedger:
    """全局推送去重账本（跨轮、跨进程、跨重启）。

    为什么需要 --------------------------------------------------------------
    `event["pushed"]` 只有在主循环正常保存时才落盘；一旦运行被超时掐断、
    或同一事件被不同源以不同措辞拆成两条、或旧事件合并信源后分数越过阈值，
    都可能把已经推过的消息再推一次。这个账本在**推送前**做最后一道闸门，
    成功送达立即原子落盘，从根上杜绝重复推送。
    """
    def __init__(self, data_dir, keep_hours=24):
        self.path = Path(data_dir) / "pushed.json"
        self.keep_hours = keep_hours
        self.records = read_json(self.path, {})   # key -> {"at": iso, "t": title}
        self._prune()

    def _prune(self):
        cutoff = iso(now() - timedelta(hours=self.keep_hours))
        self.records = {k: v for k, v in self.records.items()
                        if (v.get("at", "") if isinstance(v, dict) else str(v)) >= cutoff}

    @staticmethod
    def _fp(ev):
        import hashlib
        title = (ev.get("title") or "").strip()[:120]
        key = f"{ev.get('cluster_id', '')}|{title.lower()}"
        return hashlib.md5(key.encode("utf-8")).hexdigest()[:16]

    def already(self, ev):
        """返回 True 表示这条（或语义相同的主题）近 24 小时内已推过。"""
        if self._fp(ev) in self.records:
            return True
        if ev.get("cluster_id") and f"c:{ev['cluster_id']}" in self.records:
            return True
        title = (ev.get("title") or "").strip()
        if len(title) < 8:
            return False
        try:
            from .dedupe import same_event
            for rec in self.records.values():
                t = rec.get("t") if isinstance(rec, dict) else ""
                if t and same_event(title, t):
                    return True
        except Exception:
            pass
        return False

    def mark(self, ev):
        """记录并立即落盘，避免进程被杀后丢失推送记忆。"""
        at = iso(now())
        title = (ev.get("title") or "").strip()[:160]
        self.records[self._fp(ev)] = {"at": at, "t": title}
        if ev.get("cluster_id"):
            self.records[f"c:{ev['cluster_id']}"] = {"at": at, "t": title}
        self._prune()
        try:
            atomic_write(self.path, self.records, compact=True)
        except Exception:
            pass


def make_event(*, title, body, url, ts, source, tier, region,
               lang="zh", channel="rss", score=0, level="L0",
               impact="", cluster_id="", sources=None):
    fp = f"{source}|{title}"[:200]
    import hashlib
    eid = hashlib.md5(fp.encode("utf-8")).hexdigest()[:16]
    return {
        "id": eid,
        "ts": iso(ts),
        "title": title.strip(),
        "title_zh": "",          # 英文源的中文标题，由翻译层填充
        "body": (body or "").strip(),
        "summary": "",           # AI 中文摘要，不覆盖 body，保留原文可回溯
        "url": url or "",
        "source": source,
        "tier": tier,
        "region": region,
        "lang": lang,
        "channel": channel,
        "score": score,
        "level": level,
        "impact": impact,
        "cluster_id": cluster_id,
        "sources": sources or [source],
        "pushed": False,
    }
