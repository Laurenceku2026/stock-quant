#!/usr/bin/env python
"""
每日A股买点筛选 + 微信提醒（Server酱³）

基于「热点板块龙头股」候选池，筛选同时满足 5 个条件的股票并推送微信：
  1. 面临突破 / 站上年线(MA250) / 有效站上半年线(MA120)
  2. 买入当天前 3 个交易日的热点板块成分股，或有并购题材（并购重组/股权转让概念）
  3. MACD 红柱连续 >=3 个交易日，且每天长度都比前一天长
  4. KDJ 的 J 值 < 80
  5. 买入当天前半年内无股东减持公告（stk_holdertrade, in_de=DE）

运行环境：GitHub Actions（每天收盘后），也可用 --dry-run 本地试跑不推送。
依赖：仅 Python 标准库（urllib / json / datetime / math），无需 pandas / tushare SDK。
环境变量：
  TUSHARE_TOKEN        Tushare Pro Token
  SERVERCHAN_SENDKEY   Server酱³ SendKey（可选；未配置只打印结果不推送）
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TUSHARE_API = "http://api.tushare.pro"
BEIJING_TZ = timezone(timedelta(hours=8))

# 热点板块 TOP N（近3个交易日各自取涨幅前 N）
HOT_SECTOR_TOPN = 15
# 每个板块最多取多少只成分股进入候选池
MAX_MEMBERS_PER_SECTOR = 30
# 历史日线窗口（MA250 需 250 根，另留预热给 MACD/KDJ）
HISTORY_TRADING_DAYS = 265
# 年线/半年线
YEAR_MA = 250
HALF_YEAR_MA = 120
# 「面临突破」距离阈值
BREAKOUT_NEAR_PCT = 0.03
# 减持回溯天数
REDUCTION_LOOKBACK_DAYS = 180
# 请求间隔（秒），降低 Tushare 频控风险
REQUEST_INTERVAL = 0.15

# 并购题材板块（dc_index 实测存在）
MA_CONCEPT_CODES = ["BK1181.DC", "BK0803.DC"]

# 伪概念/宽基过滤（与 Stock_app.py 保持一致）
PSEUDO_KEYWORDS = (
    "昨日涨停", "昨日连板", "昨日跌停", "昨日首板", "首板", "连板", "炸板",
    "权重股", "融资融券", "转融券", "融资标的", "融券标的", "转债标的",
    "沪深300", "上证50", "中证500", "中证1000", "科创50", "创业板指",
    "深证成指", "上证180", "MSCI", "富时罗素", "标普道琼斯", "AH股",
    "机构重仓", "基金重仓", "社保重仓", "QFII重仓", "北上重仓", "预盈预增",
    "高送转", "次新股", "ST股", "退市", "破净股", "低价股", "高价股",
    "沪股通", "深股通",
)

TOKEN = os.environ.get("TUSHARE_TOKEN", "").strip()
SENDKEY = os.environ.get("SERVERCHAN_SENDKEY", "").strip()


def log(msg):
    print(f"[{datetime.now(BEIJING_TZ).strftime('%H:%M:%S')}] {msg}", flush=True)


def tushare_call(api_name, params=None, fields=""):
    """Tushare HTTP 直连，返回 list[dict]；失败返回空列表（不抛异常）"""
    payload = {
        "api_name": api_name,
        "token": TOKEN,
        "params": params or {},
        "fields": fields,
    }
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                TUSHARE_API, data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
            if data.get("code") != 0:
                if attempt == 0:
                    log(f"  ⚠️ {api_name} 返回: {data.get('msg')}")
                return []
            d = data.get("data") or {}
            cols = d.get("fields") or []
            rows = d.get("items") or []
            time.sleep(REQUEST_INTERVAL)
            return [dict(zip(cols, r)) for r in rows]
        except Exception as e:
            if attempt == 2:
                log(f"  ⚠️ {api_name} 请求失败: {str(e)[:100]}")
            time.sleep(0.6 * (attempt + 1))
    return []


def get_trade_days(end_date=None):
    """取最近 400 天内的开市交易日（升序 YYYYMMDD）"""
    end = end_date or datetime.now(BEIJING_TZ).strftime("%Y%m%d")
    start = (datetime.strptime(end, "%Y%m%d") - timedelta(days=400)).strftime("%Y%m%d")
    rows = tushare_call(
        "trade_cal",
        {"exchange": "SSE", "start_date": start, "end_date": end, "is_open": "1"},
        "cal_date",
    )
    days = sorted({r["cal_date"] for r in rows if r.get("cal_date")})
    return days


def is_pseudo_concept(name):
    return any(k in (name or "") for k in PSEUDO_KEYWORDS)


def build_candidate_pool(trade_days):
    """
    构建候选池：
      - 近 3 个交易日 dc_index 涨幅 TOP15 的热点板块成分股 + 领涨股
      - 并购重组 / 股权转让概念成分股（并购题材）
    返回 {ts_code: {"name": str, "hot_sectors": set, "is_ma": bool}}
    """
    recent3 = trade_days[-3:]
    pool = {}
    hot_sector_names = set()

    # 1) 近 3 日热点板块
    for d in recent3:
        rows = tushare_call(
            "dc_index",
            {"trade_date": d, "idx_type": "概念板块"},
            "ts_code,name,pct_change,leading_code,leading",
        )
        clean = [
            r for r in rows
            if r.get("ts_code") and r.get("name") and not is_pseudo_concept(r["name"])
        ]
        clean.sort(key=lambda r: float(r.get("pct_change") or -999), reverse=True)
        for r in clean[:HOT_SECTOR_TOPN]:
            hot_sector_names.add((r["ts_code"], r["name"]))
            lead = (r.get("leading_code") or "").strip()
            if lead and lead.endswith((".SH", ".SZ", ".BJ")):
                e = pool.setdefault(lead, {"name": r.get("leading") or "", "hot_sectors": set(), "is_ma": False})
                e["hot_sectors"].add(r["name"])
    log(f"近3日热点板块去重后 {len(hot_sector_names)} 个")

    # 2) 热点板块成分股
    latest = trade_days[-1]
    for code, name in sorted(hot_sector_names):
        rows = tushare_call(
            "dc_member",
            {"ts_code": code, "trade_date": latest},
            "con_code,name",
        )
        for r in rows[:MAX_MEMBERS_PER_SECTOR]:
            c = (r.get("con_code") or "").strip()
            if not c.endswith((".SH", ".SZ", ".BJ")):
                continue
            e = pool.setdefault(c, {"name": r.get("name") or "", "hot_sectors": set(), "is_ma": False})
            e["hot_sectors"].add(name)

    # 3) 并购题材成分股
    for code in MA_CONCEPT_CODES:
        rows = tushare_call("dc_member", {"ts_code": code, "trade_date": latest}, "con_code,name")
        for r in rows:
            c = (r.get("con_code") or "").strip()
            if not c.endswith((".SH", ".SZ", ".BJ")):
                continue
            e = pool.setdefault(c, {"name": r.get("name") or "", "hot_sectors": set(), "is_ma": False})
            e["is_ma"] = True

    log(f"候选池共 {len(pool)} 只（热点板块成分 + 领涨股 + 并购题材）")
    return pool


def fetch_history(trade_days, pool, history_days):
    """按交易日拉全市场日线，只保留候选池股票，返回 {ts_code: [bar按日期升序]}"""
    hist = {c: [] for c in pool}
    days = trade_days[-history_days:]
    for i, d in enumerate(days, 1):
        rows = tushare_call(
            "daily",
            {"trade_date": d},
            "ts_code,trade_date,open,high,low,close,vol",
        )
        for r in rows:
            c = r.get("ts_code")
            if c in hist:
                try:
                    bar = {
                        "date": d,
                        "open": float(r.get("open") or 0),
                        "high": float(r.get("high") or 0),
                        "low": float(r.get("low") or 0),
                        "close": float(r.get("close") or 0),
                        "vol": float(r.get("vol") or 0),
                    }
                    if bar["close"] > 0:
                        hist[c].append(bar)
                except (TypeError, ValueError):
                    continue
        if i % 50 == 0 or i == len(days):
            log(f"  日线进度 {i}/{len(days)} 交易日")
    for c in hist:
        hist[c].sort(key=lambda b: b["date"])
    return hist


def get_reduction_codes(buy_date):
    """近半年内有减持公告(DE)的股票集合（按 15 天分段，避免单次 3000 行上限）"""
    end = datetime.strptime(buy_date, "%Y%m%d")
    start = end - timedelta(days=REDUCTION_LOOKBACK_DAYS)
    codes = set()
    cur = start
    while cur <= end:
        seg_end = min(cur + timedelta(days=14), end)
        rows = tushare_call(
            "stk_holdertrade",
            {
                "start_date": cur.strftime("%Y%m%d"),
                "end_date": seg_end.strftime("%Y%m%d"),
                "trade_type": "DE",
            },
            "ts_code,ann_date,in_de",
        )
        for r in rows:
            c = (r.get("ts_code") or "").strip()
            if c:
                codes.add(c)
        cur = seg_end + timedelta(days=1)
    log(f"近 {REDUCTION_LOOKBACK_DAYS} 天有减持公告的股票 {len(codes)} 只")
    return codes


def ema_series(values, n):
    if not values:
        return []
    k = 2.0 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def macd_hist_series(closes):
    """MACD(12,26,9) 红柱序列 = 2*(DIF-DEA)"""
    if len(closes) < 35:
        return []
    e12 = ema_series(closes, 12)
    e26 = ema_series(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = ema_series(dif, 9)
    return [2 * (a - b) for a, b in zip(dif, dea)]


def kdj_j_series(bars, n=9):
    """KDJ(9,3,3) 的 J 值序列"""
    if len(bars) < n:
        return []
    k, d = 50.0, 50.0
    out = []
    for i in range(len(bars)):
        lo = min(b["low"] for b in bars[max(0, i - n + 1): i + 1])
        hi = max(b["high"] for b in bars[max(0, i - n + 1): i + 1])
        rsv = 50.0 if hi == lo else (bars[i]["close"] - lo) / (hi - lo) * 100
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
        out.append(3 * k - 2 * d)
    return out


def condition1_ma(bars):
    """
    条件1：面临突破 / 站上年线 / 有效站上半年线
    返回 (是否通过, 说明)
    """
    closes = [b["close"] for b in bars]
    if len(closes) < YEAR_MA:
        return False, ""
    c, prev = closes[-1], closes[-2]
    ma250 = sum(closes[-YEAR_MA:]) / YEAR_MA
    ma120 = sum(closes[-HALF_YEAR_MA:]) / HALF_YEAR_MA

    if c > ma250 and (prev <= ma250 or all(x > ma250 for x in closes[-3:])):
        return True, f"站上年线(MA250={ma250:.2f})"
    if c <= ma250 and (ma250 - c) / ma250 <= BREAKOUT_NEAR_PCT and c >= prev:
        return True, f"面临突破年线(MA250={ma250:.2f})"
    if c > ma120 and (prev <= ma120 or sum(1 for x in closes[-3:] if x > ma120) >= 2):
        return True, f"有效站上半年线(MA120={ma120:.2f})"
    if c <= ma120 and (ma120 - c) / ma120 <= BREAKOUT_NEAR_PCT and c >= prev:
        return True, f"面临突破半年线(MA120={ma120:.2f})"
    return False, ""


def condition3_macd(closes):
    """条件3：MACD 红柱连续 >=3 日，且每天严格变长"""
    hist = macd_hist_series(closes)
    if len(hist) < 3:
        return False, 0
    streak = 0
    for v in reversed(hist):
        if v > 0:
            streak += 1
        else:
            break
    if streak < 3:
        return False, 0
    if hist[-1] > hist[-2] > hist[-3]:
        return True, streak
    return False, 0


def condition4_kdj(bars):
    """条件4：KDJ 的 J < 80"""
    js = kdj_j_series(bars)
    if not js:
        return False, None
    return js[-1] < 80, js[-1]


def screen(hist, pool, reduction_codes, dry_run=False):
    results = []
    for code, bars in hist.items():
        if len(bars) < YEAR_MA:
            continue
        if code in reduction_codes:
            continue  # 条件5：半年内有减持，排除
        closes = [b["close"] for b in bars]
        ok1, ma_desc = condition1_ma(bars)
        if not ok1:
            continue
        ok3, streak = condition3_macd(closes)
        if not ok3:
            continue
        ok4, j_val = condition4_kdj(bars)
        if not ok4:
            continue
        # 条件2 已由候选池保证（近3日热点板块成分/领涨股 或 并购题材）
        info = pool[code]
        source = []
        if info["hot_sectors"]:
            source.append("热点:" + "/".join(sorted(info["hot_sectors"])[:2]))
        if info["is_ma"]:
            source.append("并购题材")
        results.append({
            "code": code,
            "name": info["name"] or code.split(".")[0],
            "close": closes[-1],
            "ma_desc": ma_desc,
            "macd_streak": streak,
            "j": j_val,
            "source": " · ".join(source),
        })
    results.sort(key=lambda x: (x["macd_streak"], x["close"]), reverse=True)
    return results


def send_wechat(title, desp):
    """Server酱³ 推送（SCT 与 sctp 两种 SendKey 均支持）"""
    if not SENDKEY:
        log("未配置 SERVERCHAN_SENDKEY，跳过微信推送（结果仅打印）")
        return False
    if SENDKEY.startswith("sctp"):
        m = re.match(r"sctp(\d+)t", SENDKEY)
        if not m:
            log("⚠️ sctp 格式 SendKey 无法解析 UID")
            return False
        url = f"https://{m.group(1)}.push.ft07.com/send/{SENDKEY}.send"
    else:
        url = f"https://sctapi.ftqq.com/{SENDKEY}.send"
    data = urllib.parse.urlencode({"title": title[:32], "desp": desp}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.load(resp)
        ok = res.get("code") == 0
        log(f"微信推送{'成功' if ok else '失败'}: {str(res.get('message') or res.get('data') or '')[:80]}")
        return ok
    except Exception as e:
        log(f"⚠️ 微信推送异常: {str(e)[:100]}")
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只筛选并打印，不推送微信")
    parser.add_argument("--days", type=int, default=HISTORY_TRADING_DAYS, help="历史交易日窗口（测试用）")
    args = parser.parse_args()

    if not TOKEN:
        log("❌ 缺少 TUSHARE_TOKEN")
        sys.exit(1)

    log("=" * 56)
    log(f"每日买点筛选开始 | {datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M')} | dry_run={args.dry_run}")
    log("=" * 56)

    trade_days = get_trade_days()
    if len(trade_days) < args.days:
        log(f"❌ 交易日不足: {len(trade_days)} < {args.days}")
        sys.exit(1)
    buy_date = trade_days[-1]
    log(f"买入/信号交易日: {buy_date}；共 {len(trade_days)} 个交易日")
    today = datetime.now(BEIJING_TZ).strftime("%Y%m%d")
    if buy_date != today and not args.dry_run:
        log(f"今日 {today} 非交易日（最近交易日 {buy_date}），跳过推送，避免重复提醒")
        return

    pool = build_candidate_pool(trade_days)
    if not pool:
        log("❌ 候选池为空")
        sys.exit(1)

    hist = fetch_history(trade_days, pool, args.days)
    reduction_codes = get_reduction_codes(buy_date)
    results = screen(hist, pool, reduction_codes)

    log(f"✅ 5 条件全部满足: {len(results)} 只")
    for i, r in enumerate(results, 1):
        log(f"  {i}. {r['code']} {r['name']} | {r['close']:.2f} | {r['ma_desc']} | MACD红柱{r['macd_streak']}日 | J={r['j']:.1f} | {r['source']}")

    if results:
        lines = [
            f"### 🎯 {buy_date} 热点龙头买点提醒（{len(results)}只）",
            "",
            "同时满足：站上/面临突破年线或有效站上半年线 · 前3日热点或并购题材 · MACD红柱连续≥3日递增 · J<80 · 半年内无减持",
            "",
        ]
        for i, r in enumerate(results[:10], 1):
            lines.append(
                f"**{i}. {r['name']}（{r['code']}）** ¥{r['close']:.2f}\n"
                f"> {r['ma_desc']}｜MACD红柱连{r['macd_streak']}日递增｜J={r['j']:.1f}\n"
                f"> {r['source']}"
            )
        lines.append("\n---\n*仅供研究参考，不构成投资建议*")
        desp = "\n\n".join(lines)
        title = f"🎯A股买点提醒 {buy_date} ({len(results)}只)"
        if not args.dry_run:
            send_wechat(title, desp)
        else:
            log("dry-run 模式，未推送微信")
    else:
        log("今日无符合全部条件的股票，不推送")

    log("=" * 56)


if __name__ == "__main__":
    main()
