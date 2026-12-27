"""金融相关性保底过滤：只砍明显与金融市场无关的社会/娱乐/人物故事。

为什么需要 ------------------------------------------------------------
综合媒体（新浪7×24、CNBC Top、BBC、SCMP、Al Jazeera、Bloomberg 等）的
快讯流里混着大量刑案、踩踏、坠机、健身、美食趋势，它们既不是财经消息，
还会挤占 400 条看板窗口。score.py 的 exclude 只把它们压成 L0，L0 仍会
入库，所以用户仍能在看板里看到。

设计原则：**宁可漏删，不可误杀**。
1. 只对 `tier == "media"` 生效；官方、交易所、权威源一律保留。
2. 只有同时满足「命中明显非金融词」+「未命中任何金融/地缘词」+「分数 < 50」
   才丢弃。地缘冲突、制裁、战争会影响油价与避险，属于金融相关信息，不删。
3. 过滤前已在 seen 里打标，避免下一轮反复尝试。
"""
import re

NON_FINANCE = re.compile(
    r"踩踏|持刀|伤人|凶杀|命案|警方通报|派出所|车祸|坠毁|坠机|空难|遇难|"
    r"火灾|洪水|地震|山体滑坡|演唱会|明星|综艺|影视|八卦|足球|篮球|"
    r"彩票|星座|美食|旅游攻略|健身|体能测试|马拉松|选秀|"
    r"celebrity|obituary|recipe|fitness|pull-ups|goes viral|"
    r"dining trends|food and dining|travel guide|sports match",
    re.I,
)

# 只要命中任一项就保留（含地缘、宏观、公司、商品、市场、加密）
FINANCE_HINT = re.compile(
    r"股|债|基金|ETF|期货|期权|央行|银行|利率|汇率|通胀|通缩|经济|财政|"
    r"关税|制裁|出口管制|贸易|限购|监管|证监会|交易所|上市|退市|"
    r"回购|增持|减持|并购|收购|破产|财报|业绩|营收|利润|分红|融资|IPO|"
    r"原油|黄金|白银|铜|铝|锂|煤|钢|铁矿|农产品|大豆|天然气|OPEC|"
    r"比特币|以太坊|加密|稳定币|区块链|AI|芯片|半导体|算力|新能源|"
    r"美联储|美债|美元|人民币|日元|欧元|非农|CPI|PPI|PMI|GDP|"
    r"袭击|空袭|冲突|战争|导弹|军|总统|政府|外交|谈判|停火|"
    r"market|stock|bond|fund|etf|fed|rate|inflation|tariff|sanction|"
    r"oil|gold|copper|crypto|bitcoin|earnings|revenue|merger|acquisition|"
    r"israel|hezbollah|iran|russia|ukraine|war|strike|attack|trade",
    re.I,
)


def is_noise(ev, cfg=None):
    """True 表示应当丢弃的明显非金融消息。"""
    if ev.get("tier") != "media":
        return False
    if float(ev.get("score") or 0) >= 50:
        return False
    title = (ev.get("title") or "") + " " + (ev.get("title_zh") or "")
    body = (ev.get("body") or "")[:160]
    text = title + " " + body
    if not NON_FINANCE.search(text):
        return False
    return not FINANCE_HINT.search(text)
