#!/usr/bin/env python
"""
分市场规则层（纯标准库，Streamlit App 与 ECS 引擎共用）

核心理念：同一决策框架 + 分市场规则层
  - 框架统一：大盘技术面 → 主线/热点 → 龙头分级 → 6条件筛选 → 持仓卖出执行 → 复盘
  - 规则分市场：A股涨跌停/连板/封单/炸板/T+1/印花税；
    港股与美股无涨跌停、无 T+1，改用「成交额/相对强度/板块共振/资金流/趋势/催化」六维，
    并保留通用的止损、止盈、高开分笔、分时均价线、放量滞涨、J 高位回落、持有到期与单笔风险。
  - Supabase 零结构变更实现市场隔离：
    live_mainline.id = 1(A股) / 2(港股) / 3(美股)
    live_hot_sectors.rank_no = 1..15(A股) / 101..115(港股) / 201..215(美股)
"""

import re
from datetime import datetime, timedelta, timezone

BEIJING_TZ = timezone(timedelta(hours=8))

MARKET_PROFILES = {
    "A股": {
        "key": "A股", "id": 1, "futu_market": "SH", "hot_rank_offset": 0,
        "currency": "¥", "currency_code": "CNY", "money_unit": "元",
        "index_name": "上证指数", "index_secid": "1.000001",
        "sessions": [(9 * 60 + 30, 11 * 60 + 30), (13 * 60, 15 * 60)],
        "cross_day": False,
        "t_plus_1": True, "lot_size": 100, "price_digits": 2,
        "stamp_tax_rate": 0.0005, "commission_rate": 0.00025, "min_commission": 5.0,
        "limit_up": True, "em_market_prefix": ("0.", "1."),
        "leader_model": "六维打板（题材硬度/连板身位/换手承接/封单结构/席位性质/流通盘）",
        "hot_model": "东财行业+概念板块榜 + 富途板块指数实时涨幅",
        "screener_desc": "主线硬门槛（近3日热点/并购 + 站上/临近年线 + 30天减持解禁排雷）+ 8分质量排序（MACD动能 / KDJ位置 / 不追高 / 量能），≥7分核心候选、5-6分备选",
        "trade_hours": "09:30–11:30、13:00–15:00（北京时间）",
        "cost_desc": "佣金 0.025%（最低 ¥5）+ 卖出印花税 0.05% + T+1、100股/手",
        "em_clist_fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23",
        "min_turnover": 1e8,
    },
    "港股": {
        "key": "港股", "id": 2, "futu_market": "HK", "hot_rank_offset": 100,
        "currency": "HK$", "currency_code": "HKD", "money_unit": "港元",
        "index_name": "恒生指数", "index_secid": "100.HSI",
        "sessions": [(9 * 60 + 30, 12 * 60), (13 * 60, 16 * 60)],
        "cross_day": False,
        "t_plus_1": False, "lot_size": 1, "price_digits": 2,
        "stamp_tax_rate": 0.001, "commission_rate": 0.0003, "min_commission": 5.0,
        "limit_up": False, "em_market_prefix": ("116.",),
        "leader_model": "六维资金催化（成交额/相对强度/板块共振/南向与资金流/趋势结构/催化硬度）",
        "hot_model": "富途港股板块指数实时涨幅 + 东财行业板块榜 + 南向资金/成交额",
        "screener_desc": "主线硬门槛（近3日热点 + 站上/临近年线 + 流动性过滤）+ 8分质量排序（MACD动能 / KDJ位置 / 不追高 / 量能），≥7分核心候选、5-6分备选",
        "trade_hours": "09:30–12:00、13:00–16:00（北京时间）",
        "cost_desc": "佣金 0.03%（最低 HK$5）+ 双边印花税 0.1% + T+0（实际每手股数依个股而定）",
        "em_clist_fs": "m:128+t:3,m:128+t:4,m:128+t:1,m:128+t:2",
        "min_turnover": 1e7,
    },
    "美股": {
        "key": "美股", "id": 3, "futu_market": "US", "hot_rank_offset": 200,
        "currency": "$", "currency_code": "USD", "money_unit": "美元",
        "index_name": "标普500", "index_secid": "100.SPX",
        "sessions": [(21 * 60 + 30, 24 * 60), (0, 4 * 60)],
        "cross_day": True,
        "t_plus_1": False, "lot_size": 1, "price_digits": 2,
        "stamp_tax_rate": 0.0, "commission_rate": 0.0005, "min_commission": 1.0,
        "limit_up": False, "em_market_prefix": ("105.", "106."),
        "leader_model": "六维流动催化（成交额/相对强度/行业ETF共振/资金流/趋势结构/财报与事件催化）",
        "hot_model": "富途美股行业板块实时涨幅 + 东财行业板块榜 + 行业ETF与成交额",
        "screener_desc": "主线硬门槛（近3日热点 + 站上/临近年线 + 流动性过滤）+ 8分质量排序（MACD动能 / KDJ位置 / 不追高 / 量能），≥7分核心候选、5-6分备选",
        "trade_hours": "夏令时 21:30–04:00 / 冬令时 22:30–05:00（北京时间）",
        "cost_desc": "佣金 0.05%（最低 $1）+ 无印花税 + T+0、支持 1 股",
        "em_clist_fs": "m:105,m:106,m:107",
        "min_turnover": 5e6,
    },
}

MARKET_ID_TO_NAME = {v["id"]: k for k, v in MARKET_PROFILES.items()}

# 仅 A 股适用的涨跌停/打板类参数；港美股自动隐藏并禁用
A_SHARE_ONLY_RULES = {
    "buy_min_seal_ratio", "buy_max_broken", "buy_min_sector_zt",
    "no_chase_zt", "next_day_no_limit_up", "check_reduction",
    "include_ma",  # 并购重组题材主要来自 A 股公告源
}

# 通用规则（三市场共享）：止损/止盈/高开分笔/均价线/放量滞涨/J高位回落/持有到期/单笔风险/主线优先
COMMON_RULES = {
    "mainline_only", "short_rules", "leader_core_score", "buy_min_open_pct",
    "stop_loss_pct", "take_profit_pct", "sell_high_open_1_pct", "sell_high_open_2_pct",
    "sell_turnover_pct", "sell_stall_pct", "sell_j_high", "max_hold_days",
    "single_risk_pct", "risk_off",
}


def get_profile(market="A股"):
    return MARKET_PROFILES.get(market, MARKET_PROFILES["A股"])


def is_rule_enabled(market, rule_key):
    """某条规则在指定市场是否适用"""
    if market == "A股":
        return True
    return rule_key not in A_SHARE_ONLY_RULES


def market_of_code(code):
    """按代码后缀判定所属市场；纯字母美股代码也能识别"""
    s = str(code or "").strip().upper()
    if s.endswith(".HK"):
        return "港股"
    if s.endswith(".US"):
        return "美股"
    if s.endswith((".SH", ".SZ", ".BJ")):
        return "A股"
    if s.startswith(("HK.", "US.", "SH.", "SZ.", "BJ.")):
        return {"HK.": "港股", "US.": "美股"}.get(s[:3], "A股")
    if re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", s):
        return "美股"
    if re.fullmatch(r"\d{5}", s):
        return "港股"
    return "A股"


def normalize_code(code, market=None):
    """统一成 App 标准代码：600519.SH / 00700.HK / AAPL.US"""
    s = str(code or "").strip().upper().replace(" ", "")
    if s.startswith(("SH.", "SZ.", "BJ.", "HK.", "US.")):
        ex, num = s.split(".", 1)
        return f"{num}.{ex}"
    mk = market or market_of_code(s)
    if "." in s:
        num, ex = s.split(".", 1)
        if mk == "港股" and ex == "HK":
            return f"{num.zfill(5)}.HK"
        if mk == "美股" and ex == "US":
            return f"{num}.US"
        if mk == "A股" and ex in ("SH", "SZ", "BJ"):
            return f"{num.zfill(6)}.{ex}"
        return f"{num}.{ex}"
    if mk == "港股" and s.isdigit():
        return f"{s.zfill(5)}.HK"
    if mk == "美股":
        return f"{s}.US"
    if mk == "A股" and s.isdigit():
        if s.startswith("6"):
            return f"{s.zfill(6)}.SH"
        if s.startswith(("0", "3")):
            return f"{s.zfill(6)}.SZ"
        if s.startswith(("4", "8", "9")):
            return f"{s.zfill(6)}.BJ"
    return s


def futu_code(code):
    """App 标准代码 -> 富途代码：600519.SH -> SH.600519；00700.HK -> HK.00700；AAPL.US -> US.AAPL"""
    s = normalize_code(code)
    if "." in s and s.split(".")[1] in ("SH", "SZ", "BJ", "HK", "US"):
        num, ex = s.split(".", 1)
        return f"{ex}.{num}"
    return s


def app_code(fcode):
    """富途代码 -> App 标准代码"""
    s = str(fcode or "").strip().upper()
    if s.startswith(("SH.", "SZ.", "BJ.", "HK.", "US.")):
        ex, num = s.split(".", 1)
        if ex == "HK":
            return f"{num.zfill(5)}.HK"
        return f"{num}.{ex}"
    return s


def em_secid(code):
    """App 标准代码 -> 东财 secid（NASDAQ 105 / NYSE 106 由调用方按需回退）"""
    s = normalize_code(code)
    if "." in s:
        num, ex = s.split(".", 1)
        if ex == "HK":
            return f"116.{num}"
        if ex == "US":
            return f"105.{num}"
        if ex in ("SH", "BJ"):
            return f"1.{num}"
        return f"0.{num}"
    return ""


def _us_dst(now):
    """美国夏令时：3月第2个周日 ~ 11月第1个周日（按北京时间近似即可）"""
    y = now.year
    mar1 = datetime(y, 3, 1)
    mar_sun = 1 + (6 - mar1.weekday()) % 7
    nov1 = datetime(y, 11, 1)
    nov_sun = 1 + (6 - nov1.weekday()) % 7
    start = datetime(y, 3, mar_sun + 7, 2, 0, tzinfo=BEIJING_TZ) + timedelta(hours=13)
    end = datetime(y, 11, nov_sun, 2, 0, tzinfo=BEIJING_TZ) + timedelta(hours=13)
    if now.tzinfo is None:
        now = now.replace(tzinfo=BEIJING_TZ)
    return start <= now <= end


def is_trading_now(market="A股", now=None):
    """按市场与北京时间判断是否在交易时段（美股含跨日与夏令时）"""
    now = now or datetime.now(BEIJING_TZ)
    p = get_profile(market)
    if market == "美股":
        # 美东周一~周五对应北京周二~周六凌晨，以及周一~周五晚间
        if _us_dst(now):
            late = (21 * 60 + 30, 24 * 60)
            early = (0, 4 * 60)
        else:
            late = (22 * 60 + 30, 24 * 60)
            early = (0, 5 * 60)
        mins = now.hour * 60 + now.minute
        if late[0] <= mins <= late[1] and now.weekday() < 5:
            return True
        return early[0] <= mins <= early[1] and now.weekday() in (1, 2, 3, 4, 5)
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return any(a <= mins <= b for a, b in p["sessions"])


def fmt_money(market, amount, digits=2):
    p = get_profile(market)
    return f"{p['currency']}{float(amount or 0):,.{digits}f}"


def rank_range(market):
    """返回该市场在 live_hot_sectors 中的 rank_no 区间"""
    off = get_profile(market)["hot_rank_offset"]
    return off + 1, off + 15


def mainline_id(market):
    return get_profile(market)["id"]


def market_from_mainline_id(mid):
    return MARKET_ID_TO_NAME.get(int(mid), "A股")
