"""垃圾私聊过滤:命中则进专用垃圾话题,不建用户话题。

规则来源(公开项目,本地改编):
- Teleshield (https://github.com/C92D58/Teleshield) teleshield/patterns.py:
  三级正则 + 叠加计分(严重 3 分/中危 2 分/弱信号 1 分,>=3 分判垃圾)。
- Tg-Ad-RegEx (https://github.com/AzurLab/Tg-Ad-RegEx):
  双关键词规则(关键词1 + 关键词2 同时命中才判垃圾)+ 单关键词规则。

匹配前做轻量归一化:去掉空白、零宽字符和常见分隔符,专治空格/符号拆词绕过。
纯函数、零 I/O,可独立测试。
"""

import re

# ─── Teleshield 三级正则(繁简并收) ───
SEVERE_PATTERNS = [
    r"加.{0,4}?微信|加[\s\-]*[LlvVxX]|vx[:：\s]|[LlvVxX][\s\-]*信",
    r"色情|A片|成人|裸聊",
    r"約炮|约炮|援交|包養|包养",
    r"賭博|赌博|博彩|賭場|赌场|賭球",
    r"六合彩|開獎|开奖|下注|投注|casino|betting",
    r"兼職|兼职|刷單|刷单",
    # 博彩拉新/出款话术(2026-11-14 漏网实战补充:“新人体验金可提现!”)
    r"体验金|體驗金|彩金|试玩金|試玩金|首存|首充",
    r"日入|月入|日赚|躺賺|躺赚|被動收入|在家工作|在家赚钱|輕鬆賺|轻松赚",
    r"裸貸|裸贷|借貸|套現|套现|跑分|洗錢",
    # 账号买卖(2026-11-19 漏网实战补充:ToDo 条目“买号到行家”“出海账号交易”)
    r"买号|卖号|买號|賣號|账号交易|帳號交易",
    # 自动私信广告号(2026-11-25 漏网实战补充:“当前账号是自动私信号无法回复”)
    r"自动私信号|自動私信號|自动私信.{0,6}无法回复|自動私信.{0,6}無法回覆",
    # 群监控机器人报告(2026-11-26 漏网实战补充:“🔔拦截触发”监控报告私聊)
    r"拦截触发|攔截觸發",
]

MODERATE_PATTERNS = [
    r"投資|投资|理財|理财",
    r"帶單|带单|跟單|跟单|量化",
    r"穩賺|稳赚|穩健|高回報|高收益|高回报",
    # 币圈/合约拉群类(2026-11-13 漏网实战补充:币圈合约俱乐部引流广告)
    # 2026-11-16 修正:裸 "eth" 误杀正常英文("separate thing" 去空格后含 eth),
    # 改为全词 ethereum;裸 eth 改走 is_spam 里原始文本的词界检查
    r"币圈|幣圈|合约|炒币|加密貨幣|加密货币|虛擬貨幣|虚拟货币|比特币|比特幣|以太坊|ethereum|btc",
    r"返佣|返傭|策略单|策略單|实盘|實盤|喊单|喊單|报单|報單",
    r"进群|入群|加群|进俱乐部|入會|入会",
    r"出售|售卖|批發|批发|代購|代购",
    r"代發|代发|供應商|出貨|庫存甩賣|清倉|清仓",
    r"註冊送|注册送",
    r"免費領|免费领",
    r"提现|提現|提款|出款|返水|流水|打码|打碼",
    # 账号恐吓类诈骗(2026-11-19 漏网实战补充:ToDo 清单“风险频繁触发…免除31小时停用”)
    r"停用|封号",
    r"自助处理",
    r"风险.{0,3}触发",
    r"账号异常|賬號異常",
    # 赌博邀约/资源兜售(2026-11-19 漏网实战补充:ToDo“富力德州邀请函”、私聊“资源++ 有需要吗?”)
    r"德州",
    r"邀请函|邀請函",
    r"资源\s*\+{1,}",
    r"有需要",
    # 资源兜售变体(2026-12-02 漏网补充:“有资源 需要+”——有/需要被资源隔开、+在需要后面,旧两条都打不中)
    r"有资源",
    r"需要\s*\+{1,}",
    # 加密货币兑换(2026-11-19 漏网实战补充:ToDo 条目“0.01TRX转U”)
    r"trx",
    r"转\s*u",
    # 飞机号买卖(2026-11-25 漏网实战补充:“飞机号 VPN需要吗老板需要联系客服”)
    r"飞机号|飛機號",
    # 群监控机器人报告(2026-11-26 漏网实战补充:协议号/酌情屏蔽)
    r"协议号|協議號",
    r"酌情屏蔽",
    # TG群发工具广告(2026-11-26 漏网实战补充:“TG 群发器+过验证神器 全球TG号”)
    r"群发器|群發器",
    r"过验证|過驗證",
    r"紅包|禮金|優惠碼|优惠码|推廣碼|推广码",
    r"點贊|点赞|刷粉|刷讚|刷赞|漲粉|涨粉",
    r"關注|关注",
    # 2026-11-16 修正:promotion(?!al),避免 "promotional" 被当成 promotion 误杀
    r"promote|promotion(?!al)|advertisement|sponsor",
    r"earn\s*money|passive\s*income",
    r"work\s*from\s*home",
    r"free\s*crypto|free\s*bitcoin",
    r"airdrop|giveaway",
    r"limited\s*offer|buy\s*now",
    r"discount\s*\d{2,}%|\d{2,}%\s*off",
]

LOW_PATTERNS = [
    # 2026-11-16 修正:裸 "tg" 模式已移除——归一化去空格后 "not get" 会拼成 "tg" 误杀;
    # tg 联系方式改走 is_spam 里原始文本的词界检查
    r"(?:https?://)?t\.me/",
    r"@\w{4,}",
    # 广告客服引流(2026-11-25 漏网实战补充;单独命中只计 1 分,不误杀正常咨询)
    r"联系客服|聯繫客服",
    r"疑似小号|疑似小號|疑似同行",
    r"click\s*(here|this\s*link|the\s*link)",
]

# ─── Tg-Ad-RegEx 双关键词(两组同时命中才判垃圾) ───
DUAL_KW1 = (
    "广告|服务器|cdn|阿里云|腾讯云|高防|vps|独服|杜甫|引流|吸粉|增粉|加粉|关注|点赞|评论|电销|股民|资源|数据|博彩|亚博|棋牌|bc|菠菜|狗推|人事|兼职|招聘|招募|招代理|微信号|企业微信|QQ号|公众号|陌陌号|暗网|黑产|灰产|支付|四件套|黑卡|银行卡|对公|账户|公户|个户|私户|代收|代付|洗钱|资金|转账|usdt|套现|换汇|贷款|网贷|送货|跑分|卡商|卡王|查人|定位|开房|查档|社工|苹果签名|iOS签名|企业签名|莆田|手表|高仿|水鬼|租房|房源|代购|代发|出售|售卖|清仓|币圈|合约|返佣|体验金|彩金|首存|红包"
).split("|")

DUAL_KW2 = (
    "出|售|卖|收|咨询|点我|加我|点头像|dd|滴滴|私|v信|加v|+v|vx|真人|实名|认证|解封|担保|专业|实力|高端|专供|供应|大量|批发|现货|货源|安排|菲|全新|一手|二手|团队|工作室|进群|入群|加群|提现|提款"
).split("|")

# 单关键词规则(整条消息就是这些,常见广告开场白)
SINGLE_PATTERNS = [
    r"^dd$",
    r"^滴滴$",
    r"^加v",
    # 整条消息只有一个 t.me/+ 私密邀请链接(2026-11-19 漏网:Juaco 只发了 t.me/+ 邀请链接)
    r"^(?:https?://)?t\.me/\+[a-z0-9_]+$",
]

# 2026-12-01 漏网补充:广告用 \u2060(WORD JOINER)拆"红包"绕过,原字符类没收它;
# 一并收 \u2061-\u2064、软连字符 \u00ad、蒙古元音分隔符 \u180e 等不可见字符。
_SEPARATORS = re.compile("[\u00a0\\s\\-_·•|\u200b-\u200f\ufeff\u2060-\u2064\u00ad\u180e]+")


def normalize(text):
    """去掉空白/零宽/分隔符并小写,专治拆词绕过;保留点号斜杠以免破坏 t.me 等模式。"""
    if not text:
        return ""
    return _SEPARATORS.sub("", text).lower()


# 性能(2026-12-05):模式在模块加载时预编译,避免每条消息走 re 缓存查找;
# 双关键词小写形式预计算。匹配语义与逐条 re.search(p, ..., IGNORECASE) 完全一致。
_SEVERE_RE = [re.compile(p, re.IGNORECASE) for p in SEVERE_PATTERNS]
_MODERATE_RE = [re.compile(p, re.IGNORECASE) for p in MODERATE_PATTERNS]
_LOW_RE = [re.compile(p, re.IGNORECASE) for p in LOW_PATTERNS]
_SINGLE_RE = [re.compile(p, re.IGNORECASE) for p in SINGLE_PATTERNS]
_ETH_RE = re.compile(r"\beth\b")
_TG_RE = re.compile(r"\btg\b")
_TME_PLUS_RE = re.compile(r"t\.me/\+\w+")
_DUAL_KW1_L = [kw.lower() for kw in DUAL_KW1]
_DUAL_KW2_L = [kw.lower() for kw in DUAL_KW2]


def _tier_score(text):
    score = 0
    for p in _SEVERE_RE:
        if p.search(text):
            score += 3
            if score >= 9:
                return 9  # 与 min(score, 9) 等价,提前退出省掉剩余模式扫描
    for p in _MODERATE_RE:
        if p.search(text):
            score += 2
            if score >= 9:
                return 9
    for p in _LOW_RE:
        if p.search(text):
            score += 1
            if score >= 9:
                return 9
    return score


def _dual_match(norm):
    if not norm:
        return False
    has1 = any(kw in norm for kw in _DUAL_KW1_L)
    if not has1:
        return False
    return any(kw in norm for kw in _DUAL_KW2_L)


AD_THRESHOLD = 3


def ad_score(text):
    """返回 (分数, 原因列表),供隔离复查话题展示;判定口径与 is_spam 一致。"""
    if not text or not text.strip():
        return 0, []
    norm = normalize(text)
    score = _tier_score(norm)
    reasons = []
    if score:
        reasons.append(f"关键词打分 {score}")
    lowered = text.lower()
    if _ETH_RE.search(lowered):
        score += 2
        reasons.append("eth")
    if _TG_RE.search(lowered):
        score += 1
        reasons.append("tg")
    if len(_TME_PLUS_RE.findall(norm)) >= 2:
        score = max(score, AD_THRESHOLD)
        reasons.append("多个 t.me/+ 邀请链接")
    if _dual_match(norm):
        score = max(score, AD_THRESHOLD)
        reasons.append("双关键词")
    for p in _SINGLE_RE:
        if p.search(norm):
            score = max(score, AD_THRESHOLD)
            reasons.append("单关键词")
            break
    return score, reasons


def is_spam(text):
    """三级计分 >=3,或双关键词同时命中,或单关键词命中,任一成立即判垃圾。"""
    if not text or not text.strip():
        return False
    norm = normalize(text)
    score = _tier_score(norm)
    # 短词只在原始文本上按词界匹配:归一化去空格会把 "not get" 拼成 "tg"、
    # "separate thing" 拼成 "eth",这两种误杀都出在 2026-11-16 的 Ascan 消息上。
    lowered = text.lower()
    if _ETH_RE.search(lowered):
        score += 2
    if _TG_RE.search(lowered):
        score += 1
    if score >= 3:
        return True
    # 一条消息里带 2 个以上 t.me/+ 私密邀请链接,基本是群发广告(2026-11-19:“在????”ToDo 条目全是图片+链接,文字只剩 4 个链接)
    if len(_TME_PLUS_RE.findall(norm)) >= 2:
        return True
    if _dual_match(norm):
        return True
    for p in _SINGLE_RE:
        if p.search(norm):
            return True
    return False
