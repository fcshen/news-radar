"""统一金融影响解读：给每一条消息产出「股市 / 基金 / 期货」三段判断。

为什么需要规则层 ------------------------------------------------------------
AI 摘要会给出 impact，但覆盖率只有约一半（中文短快讯跳过 AI、AI 判"无关"
返回空串、每轮 AI 条数有上限）。用户看到的是"有的消息有影响解读，大多没有"。

规则层的定位是**保底统一格式**：零延迟、零成本、100% 覆盖，不预测价格、
不给买卖建议，只用克制的"可能/或/倾向"表述。若某条消息同时有 AI 的
impact，把它放在 `impact_ai` 字段，前端额外显示一行「AI 研判」，
两者互补而不是互相覆盖。

用法：
    from radar import impact
    ev["impact"] = impact.explain(ev)
    impact.apply(ev, ai_impact="")   # 同时填 impact 与 impact_ai
"""
import re

# 主题规则：(名称, 关键词正则, 股市, 基金, 期货)
# 顺序即优先级，越具体越靠前；命中第一条即停。
RULES = [
    (
        "货币政策",
        r"降准|降息|加息|逆回购|MLF|LPR|公开市场|流动性|央行|货币政策|存款准备金|再贷款|SLF|"
        r"central bank|rate cut|rate hike|interest rate|liquidity|PBOC|monetary policy",
        "银行、地产与高股息板块对流动性变化较敏感，资金面宽松或改善估值支撑",
        "债券型与货币基金受益于资金面变化，宽基 ETF 情绪可能随流动性边际调整",
        "国债期货对政策利率预期最直接，短端合约反应通常快于长端",
    ),
    (
        "美联储与美债",
        r"美联储|FOMC|鲍威尔|点阵图|美债收益率|美国国债|隔夜逆回购|缩表|QE|联邦基金利率|"
        r"\bFed\b|Powell|Treasury yield|federal funds|quantitative tightening",
        "外资风险偏好与成长股估值可能受美债利率扰动，A 股外资重仓股联动较明显",
        "QDII 与跨境 ETF 受美元利率与汇率双重影响，美股相关基金波动或加大",
        "贵金属、原油与美债期货对利率预期敏感，美元走强常压制商品定价",
    ),
    (
        "经济与通胀数据",
        r"PMI|CPI|PPI|GDP|社融|信贷|社会消费品零售|规模以上工业|固定资产投资|通胀|通缩|经济数据|工业企业利润|"
        r"inflation|deflation|retail sales|industrial production|economic data|consumer confidence",
        "数据超预期或不及预期会影响周期与消费板块的盈利预期，指数或呈分化",
        "宽基 ETF 跟随整体基本面预期调整，债基则受名义增长与通胀预期牵动",
        "黑色系、有色与化工期货对需求与价格数据反应较快，关注成色验证",
    ),
    (
        "财政与产业政策",
        r"财政|专项债|特别国债|减税|退税|补贴|基建|稳增长|产业政策|十五五|两会|扩大内需|以旧换新|"
        r"fiscal|stimulus|subsidy|tax cut|infrastructure spending|government bond",
        "基建、建材与内需相关板块可能获得政策预期支撑，落地下游订单是关键",
        "主题 ETF（基建、消费、高端制造）与政策方向相关度较高，宽基偏温和",
        "螺纹钢、铁矿石、铜等基建链条品种受需求预期影响，需看实际开工",
    ),
    (
        "资本市场制度",
        r"证监会|交易所|IPO|再融资|并购重组|回购|分红|退市|北向资金|沪深港通|融资融券|做市|上证50|注册制|市值管理|"
        r"\bSEC\b|listing rules|share buyback|dividend|delisting|margin trading|stock exchange",
        "券商与主板蓝筹对交易制度和资金面变化较敏感，市场活跃度或受影响",
        "宽基与红利 ETF 受制度导向和资金结构影响，产品供给可能增加",
        "股指期货受现货情绪与基差传导，金融期货持仓结构或随制度调整",
    ),
    (
        "大宗与能源",
        r"原油|布伦特|WTI|OPEC|天然气|煤炭|铜|铝|铁矿石|螺纹钢|钢材|锂|钴|镍|农产品|大豆|玉米|黄金|白银|贵金属|"
        r"\boil\b|crude|brent|natural gas|copper|gold|silver|iron ore|coal|lithium|commodity|OPEC\+",
        "上游资源与周期板块受商品价格传导，成本端变化影响中下游毛利",
        "商品主题 ETF 与资源类基金波动加大，黄金 ETF 兼具避险属性",
        "对应商品期货为直接定价场，关注库存、升贴水与供需边际变化",
    ),
    (
        "地缘与贸易",
        r"制裁|关税|贸易壁垒|出口管制|301调查|地缘|冲突|空袭|霍尔木兹|俄乌|中东|禁运|反制|贸易摩擦|"
        r"sanction|tariff|export control|trade war|airstrike|missile|\bwar\b|geopolitical|embargo|ceasefire",
        "出口链、航运与避险板块可能分化，外部不确定性抬升风险溢价",
        "跨境 QDII 与黄金 ETF 波动或加大，宽基以情绪扰动为主",
        "原油、黄金与航运相关品种对供应中断预期敏感，溢价可能快速回落",
    ),
    (
        "外汇与人民币",
        r"人民币|美元指数|汇率|日元|欧元|外汇储备|中间价|贬值|升值|"
        r"yuan|renminbi|dollar index|exchange rate|\byen\b|\beuro\b|currency|FX reserves",
        "汇率影响出口型与进口依赖型板块的利润折算，外资流向或随之调整",
        "QDII 基金存在汇兑损益，宽基 ETF 受外资情绪间接影响",
        "外汇期货与贵金属、铜等美元计价品种联动，关注内外盘价差",
    ),
    (
        "加密货币",
        r"比特币|以太坊|稳定币|加密|区块链|矿工|Web3|数字资产|Bitcoin|Ethereum|stablecoin|crypto|blockchain|digital asset|CFTC",
        "A 股相关概念多为情绪传导，与币价联动不稳定，注意区分实际业务占比",
        "暂无境内合规现货加密 ETF，相关海外基金与 QDII 风险偏好受波及",
        "传统商品期货无直接关联，主要体现为跨市场风险偏好变化",
    ),
    (
        "交易所业务规则",
        r"保证金|涨跌停板|限仓|交割|手续费|交易限额|套期保值|强行平仓|交易指令|异常交易|风险控制|"
        r"margin requirement|position limit|delivery rule|trading halt|clearing|risk control",
        "相关标的现货波动与资金占用可能变化，交易所风控趋严时活跃度或下降",
        "挂钩对应品种的商品 ETF 与结构化产品跟随调整，杠杆产品需留意",
        "期货合约保证金、持仓限额与交割规则直接改变资金成本与博弈结构",
    ),
    (
        "公司资本运作",
        r"回购|增持|减持|停牌|复牌|业绩预告|业绩快报|净利润|营收|并购|定增|破产|退市风险|债务豁免|中标|签约|"
        r"关联交易|发行股份|购买资产|股权激励|限制性股票|会计差错|授信|担保|质押|诉讼|仲裁|重大合同|"
        r"buyback|merger|acquisition|earnings|revenue|bankruptcy|dividend|share issuance|equity incentive|contract win",
        "个股与所属板块受事件驱动，需结合体量与基本面判断，对指数影响通常有限",
        "重仓该标的的主动基金与行业 ETF 净值受扰动，分散度高的宽基影响较小",
        "一般无直接传导，除非涉及大宗商品供需或产业链上下游定价",
    ),
    (
        "产业与科技",
        r"人工智能|AI|半导体|芯片|算力|光伏|锂电|新能源|储能|机器人|医药|创新药|军工|低空经济|数据要素|光模块|6G|"
        r"artificial intelligence|semiconductor|chip|\bAI\b|battery|EV|robot|pharma|biotech|cloud computing",
        "对应题材板块受产业催化与景气预期驱动，分化往往大于指数整体",
        "主题 ETF 与行业基金弹性较高，宽基影响取决于权重与资金拥挤度",
        "工业金属与能源品种仅在上游需求确认后间接受益，短线多为情绪联动",
    ),
    (
        "就业与海外宏观",
        r"非农|失业率|就业|初请失业金|时薪|欧洲央行|日本央行|英国央行|BoE|BOJ|ECB|"
        r"nonfarm|payroll|unemployment|jobless claims|wage growth|ECB|BOJ|Bank of England",
        "海外就业与政策影响全球风险偏好，外资敏感板块与出口链或波动",
        "海外市场相关 QDII 与全球配置基金受扰动，黄金 ETF 关注避险需求",
        "美元与利率路径变化传导至贵金属、原油及外盘定价商品",
    ),
    (
        "上市公司治理与日常公告",
        r"董事会|监事会|换届|离任|聘任|组织机构|董事长|总经理|董秘|年度报告|半年度报告|季度报告|"
        r"更正公告|注册证|专利|认证|备案|设立子公司|增资|出资|单项冠军|激励计划|归属结果|"
        r"投资者关系|业绩说明会|股东大会|临时公告|公告",
        "以个股信息披露与所属行业情绪为主，通常不改变指数运行方向",
        "仅对重仓该标的的主动基金或对应行业 ETF 产生小幅净值扰动",
        "与商品期货无直接传导，除非涉及上下游产能或原料采购变化",
    ),
    (
        "市场观点与资金舆情",
        r"大空头|做空|看多|看空|估值|风险偏好|融资余额|龙虎榜|主力资金|北向|南向|策略|"
        r"\bshort seller\b|valuation|risk appetite|positioning|market outlook|analyst",
        "属市场观点与资金情绪，短线影响风险偏好，不构成基本面事件",
        "资金流向与情绪变化可能放大宽基及主题 ETF 的日内波动",
        "仅通过风险偏好间接传导，商品定价仍以供需与库存为主",
    ),
]

GENERIC = (
    "对 A 股整体无直接指向，主要可能影响相关板块的情绪与风险偏好",
    "宽基 ETF 影响有限，主题基金随所属板块波动",
    "暂未见直接供需变化，以宏观风险偏好间接传导为主",
)


def explain(ev):
    """返回统一的「股市：…｜基金：…｜期货：…」解读文本。"""
    title = (ev.get("title") or "") + " " + (ev.get("title_zh") or "")
    body = ev.get("body") or ""
    text = (title + " " + body[:300]).lower()
    for _name, pat, stock, fund, futures in RULES:
        if re.search(pat, text, flags=re.I):
            return f"股市：{stock}｜基金：{fund}｜期货：{futures}"
    return f"股市：{GENERIC[0]}｜基金：{GENERIC[1]}｜期货：{GENERIC[2]}"


def apply(ev, ai_impact=""):
    """把规则解读与 AI 研判一并写入事件，返回最终 impact。"""
    rule = explain(ev)
    ev["impact"] = rule
    ai = (ai_impact or "").strip()
    if ai and ai != "无关":
        ev["impact_ai"] = ai
    return rule
