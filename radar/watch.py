"""自选关注词：命中打标、进「★关注」视图，接近推送线的可提一级。

对标 DailyHotApi 的「私人自定义任务 / 持仓上下文」：用户不必改代码，
只需在 config.yaml 的 watch.words 里加自己关心的标的、板块或品种，
看板就能单独筛出这些消息，重要临近阈值的还能优先进通知栏。
"""
from .dedupe import clean_text


def hits(ev, cfg):
    """返回命中的关注词列表（最多 5 个）。"""
    w = (cfg.get("watch") or {})
    if not w.get("enabled", True):
        return []
    words = w.get("words") or []
    if not words:
        return []
    text = clean_text(" ".join(filter(None, [
        ev.get("title") or "",
        ev.get("title_zh") or "",
        (ev.get("body") or "")[:200],
    ]))).lower()
    found = []
    for word in words:
        key = str(word).strip().lower()
        if key and key in text and key not in found:
            found.append(word)
            if len(found) >= 5:
                break
    return found


def apply(ev, cfg):
    """写入 watch_hits；接近推送阈值时提一级。返回命中词列表。"""
    found = hits(ev, cfg)
    if not found:
        return []
    ev["watch_hits"] = found
    w = cfg.get("watch") or {}
    boost = float(w.get("boost") or 0)
    if boost > 0:
        before = float(ev.get("score") or 0)
        push = float((cfg.get("thresholds") or {}).get("push", 70))
        # 只给本来就已经接近推送线的消息升级，避免把普通 L0 抬成刷屏
        if before >= push - boost and ev.get("level") == "L1":
            ev["score"] = round(min(100.0, before + boost), 1)
            ev["level"] = "L2"
    return found
