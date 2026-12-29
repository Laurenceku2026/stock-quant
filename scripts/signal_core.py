#!/usr/bin/env python
"""
A股热点龙头买点筛选核心（纯标准库，供 Streamlit App 与 GitHub Actions 共用）

6 条件：
  1. 面临突破 / 站上年线(MA250)
  2. 前 N 个交易日热点板块成分股/领涨股，或并购题材
  3. MACD 红柱连续 >= min_streak 日且最近 3 日逐日递增（可选整段严格递增模式）
  4. KDJ 的 J < j_threshold
  5. 过去一段时间无减持公告，且未来 unlock_days 天内无解禁
  6. 前 3 个交易日累计涨幅 <= max_3day_gain，信号日涨幅 <= max_day_gain

所有阈值均可由调用方传入，App 的「用户选股」与定时任务共用同一套计算。
"""

import json
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

TUSHARE_API = "http://api.tushare.pro"
BEIJING_TZ = timezone(timedelta(hours=8))

HISTORY_TRADING_DAYS = 265
YEAR_MA = 250
HALF_YEAR_MA = 120
BREAKOUT_NEAR_PCT = 0.03
REDUCTION_LOOKBACK_DAYS = 180
REQUEST_INTERVAL = 0.15
HOT_SECTOR_TOPN = 15
MAX_MEMBERS_PER_SECTOR = 30
HOT_LOOKBACK_DAYS = 3
MIN_MACD_STREAK = 3
KDJ_J_THRESHOLD = 80

MA_CONCEPT_CODES = ["BK1181.DC", "BK0803.DC"]

PSEUDO_KEYWORDS = (
    "昨日涨停", "昨日连板", "昨日跌停", "昨日首板", "首板", "连板", "炸板",
    "权重股", "融资融券", "转融券", "融资标的", "融券标的", "转债标的",
    "沪深300", "上证50", "中证500", "中证1000", "科创50", "创业板指",
    "深证成指", "上证180", "MSCI", "富时罗素", "标普道琼斯", "AH股",
    "机构重仓", "基金重仓", "社保重仓", "QFII重仓", "北上重仓", "预盈预增",
    "高送转", "次新股", "ST股", "退市", "破净股", "低价股", "高价股",
    "沪股通", "深股通",
)

TOKEN = ""

# 全局请求限速（避免多线程并发触发 Tushare 频率限制）
_RATE_LOCK = threading.Lock()
_RATE_TS = []
MAX_QPS = 12.0
HISTORY_CACHE_TTL = 1800
_HISTORY_CACHE = {}
_UNLOCK_CACHE = {}
LAST_UNLOCK_ERROR = ""


def _throttle():
    """全局滑动窗口限速，每秒最多 MAX_QPS 次请求"""
    while True:
        with _RATE_LOCK:
            now = time.monotonic()
            _RATE_TS[:] = [t for t in _RATE_TS if now - t < 1.0]
            if len(_RATE_TS) < MAX_QPS:
                _RATE_TS.append(now)
                return
            wait = 1.0 - (now - _RATE_TS[0]) + 0.01
        time.sleep(min(wait, 0.1))


def set_token(token):
    global TOKEN
    TOKEN = (token or "").strip()


def log(msg):
    print(f"[{datetime.now(BEIJING_TZ).strftime('%H:%M:%S')}] {msg}", flush=True)


def tushare_call(api_name, params=None, fields="", token=None, logger=None):
    """Tushare HTTP 直连，返回 list[dict]；失败返回空列表（不抛异常）"""
    tok = TOKEN if token is None else token
    payload = {
        "api_name": api_name,
        "token": tok,
        "params": params or {},
        "fields": fields,
    }
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(3):
        try:
            _throttle()
            req = urllib.request.Request(
                TUSHARE_API, data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
            if data.get("code") != 0:
                if attempt == 0 and logger:
                    logger(f"  ⚠️ {api_name} 返回: {data.get('msg')}")
                if "每分钟" in str(data.get("msg") or "") or "频率" in str(data.get("msg") or ""):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return []
            d = data.get("data") or {}
            cols = d.get("fields") or []
            rows = d.get("items") or []
            return [dict(zip(cols, r)) for r in rows]
        except Exception as e:
            if attempt == 2 and logger:
                logger(f"  ⚠️ {api_name} 请求失败: {str(e)[:100]}")
            time.sleep(0.6 * (attempt + 1))
    return []


def tushare_call_checked(api_name, params=None, fields="", token=None, logger=None):
    """与 tushare_call 相同，但区分“查询成功且无记录”和“查询失败”。返回 (rows, error)。"""
    tok = TOKEN if token is None else token
    payload = {"api_name": api_name, "token": tok, "params": params or {}, "fields": fields}
    body = json.dumps(payload).encode("utf-8")
    last_error = "未知错误"
    for attempt in range(3):
        try:
            _throttle()
            req = urllib.request.Request(TUSHARE_API, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.load(resp)
            if data.get("code") != 0:
                last_error = str(data.get("msg") or data.get("error") or f"code={data.get('code')}")
                if "每分钟" in last_error or "频率" in last_error:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return [], last_error
            d = data.get("data") or {}
            cols, rows = d.get("fields") or [], d.get("items") or []
            return [dict(zip(cols, r)) for r in rows], ""
        except Exception as e:
            last_error = str(e)
            time.sleep(0.6 * (attempt + 1))
    if logger:
        logger(f"  ⚠️ {api_name} 查询失败: {last_error[:120]}")
    return [], last_error


def get_trade_days(end_date=None, token=None, logger=None):
    """取最近 400 天内的开市交易日（升序 YYYYMMDD）"""
    end = end_date or datetime.now(BEIJING_TZ).strftime("%Y%m%d")
    start = (datetime.strptime(end, "%Y%m%d") - timedelta(days=400)).strftime("%Y%m%d")
    rows = tushare_call(
        "trade_cal",
        {"exchange": "SSE", "start_date": start, "end_date": end, "is_open": "1"},
        "cal_date",
        token=token,
        logger=logger,
    )
    return sorted({r["cal_date"] for r in rows if r.get("cal_date")})


def is_pseudo_concept(name):
    return any(k in (name or "") for k in PSEUDO_KEYWORDS)


def build_candidate_pool(
    trade_days,
    *,
    topn=HOT_SECTOR_TOPN,
    max_members=MAX_MEMBERS_PER_SECTOR,
    lookback_days=HOT_LOOKBACK_DAYS,
    include_hot_sectors=True,
    include_leaders=True,
    include_ma=True,
    resonance_min=0,
    resonance_sectors=None,
    token=None,
    logger=None,
    progress=None,
):
    """
    构建候选池：
      - 近 lookback_days 个交易日 dc_index 涨幅 TOP N 的热点板块成分股 + 领涨股
      - 可选：仅保留短中长共振数 >= resonance_min 的板块
      - 可选：并购重组 / 股权转让概念成分股（并购题材）
    返回 {ts_code: {"name": str, "hot_sectors": set, "is_ma": bool, "is_leader": bool}}
    """
    recent = trade_days[-max(1, lookback_days):]
    pool = {}
    hot_sector_names = set()
    log_fn = logger or log

    def _index_day(d):
        return tushare_call(
            "dc_index",
            {"trade_date": d, "idx_type": "概念板块"},
            "ts_code,name,pct_change,leading_code,leading",
            token=token,
            logger=logger,
        )

    if progress:
        progress(5, f"正在读取近 {len(recent)} 个交易日的热点板块…")
    with ThreadPoolExecutor(max_workers=min(8, len(recent))) as ex:
        index_by_day = list(ex.map(_index_day, recent))
    if progress:
        progress(30, "热点板块已读取，正在获取成分股与并购题材…")

    for rows in index_by_day:
        clean = [
            r for r in rows
            if r.get("ts_code") and r.get("name") and not is_pseudo_concept(r["name"])
        ]
        if resonance_min > 0 and resonance_sectors:
            clean = [r for r in clean if resonance_sectors.get(r["name"], 0) >= resonance_min]
        clean.sort(key=lambda r: float(r.get("pct_change") or -999), reverse=True)
        for r in clean[:topn]:
            hot_sector_names.add((r["ts_code"], r["name"]))
            if include_leaders:
                lead = (r.get("leading_code") or "").strip()
                if lead and lead.endswith((".SH", ".SZ", ".BJ")):
                    e = pool.setdefault(
                        lead,
                        {"name": r.get("leading") or "", "hot_sectors": set(), "is_ma": False, "is_leader": True},
                    )
                    e["hot_sectors"].add(r["name"])
                    e["is_leader"] = True
    log_fn(f"近{len(recent)}日热点板块去重后 {len(hot_sector_names)} 个")

    latest = trade_days[-1]
    member_jobs = []
    if include_hot_sectors:
        member_jobs += [(code, name, False, max_members) for code, name in sorted(hot_sector_names)]
    if include_ma:
        member_jobs += [(code, "", True, 10**6) for code in MA_CONCEPT_CODES]

    def _member_job(job):
        code, name, is_ma, limit = job
        rows = tushare_call(
            "dc_member", {"ts_code": code, "trade_date": latest}, "con_code,name",
            token=token, logger=logger,
        )
        return name, is_ma, limit, rows

    total_jobs = max(1, len(member_jobs))
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(_member_job, job) for job in member_jobs]
        done = 0
        for fut in as_completed(futs):
            name, is_ma, limit, rows = fut.result()
            for r in rows[:limit]:
                c = (r.get("con_code") or "").strip()
                if not c.endswith((".SH", ".SZ", ".BJ")):
                    continue
                e = pool.setdefault(
                    c,
                    {"name": r.get("name") or "", "hot_sectors": set(), "is_ma": False, "is_leader": False},
                )
                if name:
                    e["hot_sectors"].add(name)
                if is_ma:
                    e["is_ma"] = True
            done += 1
            if progress and (done % 5 == 0 or done == total_jobs):
                progress(30 + int(done * 70 / total_jobs), f"正在拉取板块成分股 {done}/{total_jobs}…")

    log_fn(f"候选池共 {len(pool)} 只（热点成分/领涨股/并购题材）")
    if progress:
        progress(100, f"候选池构建完成：{len(pool)} 只")
    return pool


def fetch_history(trade_days, pool, history_days=HISTORY_TRADING_DAYS, token=None, logger=None, max_workers=12, progress=None):
    """按交易日并发拉全市场日线（带全局限速与会话缓存），只保留候选池股票"""
    days = trade_days[-history_days:]
    pool_keys = tuple(sorted(pool.keys()))
    cache_key = (
        days[0] if days else "", days[-1] if days else "", len(days), pool_keys,
    )
    cached = _HISTORY_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < HISTORY_CACHE_TTL:
        if progress:
            progress(100, "日线数据命中缓存，跳过拉取")
        return {c: list(cached[1].get(c, [])) for c in pool}

    hist = {c: [] for c in pool}
    log_fn = logger or log
    fields = "ts_code,trade_date,open,high,low,close,vol"

    def _one_day(d):
        return d, tushare_call("daily", {"trade_date": d}, fields, token=token, logger=logger)

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for i, (d, rows) in enumerate(ex.map(_one_day, days), 1):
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
            if i % 20 == 0 or i == len(days):
                msg = f"正在拉取日线 {i}/{len(days)} 交易日（并发{max_workers}）"
                log_fn(f"  {msg}")
                if progress:
                    progress(int(i * 100 / max(1, len(days))), msg)

    for c in hist:
        hist[c].sort(key=lambda b: b["date"])
    if len(_HISTORY_CACHE) >= 3:
        _HISTORY_CACHE.pop(next(iter(_HISTORY_CACHE)))
    _HISTORY_CACHE[cache_key] = (time.time(), hist)
    return hist


def get_reduction_codes(buy_date, lookback_days=REDUCTION_LOOKBACK_DAYS, token=None, logger=None):
    """近半年内有减持公告(DE)的股票集合（按 15 天分段，避免单次 3000 行上限）"""
    end = datetime.strptime(buy_date, "%Y%m%d")
    start = end - timedelta(days=lookback_days)
    segs = []
    cur = start
    while cur <= end:
        seg_end = min(cur + timedelta(days=14), end)
        segs.append((cur.strftime("%Y%m%d"), seg_end.strftime("%Y%m%d")))
        cur = seg_end + timedelta(days=1)

    def _one_seg(seg):
        return tushare_call(
            "stk_holdertrade",
            {"start_date": seg[0], "end_date": seg[1], "trade_type": "DE"},
            "ts_code,ann_date,in_de",
            token=token,
            logger=logger,
        )

    codes = set()
    with ThreadPoolExecutor(max_workers=4) as ex:
        for rows in ex.map(_one_seg, segs):
            for r in rows:
                c = (r.get("ts_code") or "").strip()
                if c:
                    codes.add(c)
    (logger or log)(f"近 {lookback_days} 天有减持公告的股票 {len(codes)} 只")
    return codes


def get_unlock_codes(buy_date, forward_days=180, token=None, logger=None):
    """未来 N 天解禁股票集合；只使用信号日前已公告记录，失败返回 None（不得当作无解禁）。"""
    global LAST_UNLOCK_ERROR
    cache_key = (buy_date, int(forward_days), token or TOKEN)
    cached = _UNLOCK_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < 1800:
        return None if cached[1] is None else set(cached[1])
    end = datetime.strptime(buy_date, "%Y%m%d")
    start = end + timedelta(days=1)
    finish = end + timedelta(days=forward_days)
    codes, errors = set(), []

    def fetch_range(range_start, range_end):
        rows, err = tushare_call_checked(
            "share_float", {"start_date": range_start, "end_date": range_end},
            "ts_code,ann_date,float_date", token=token, logger=logger,
        )
        if err:
            errors.append(err)
            return
        # 官方单次上限 10000 条；达到上限时继续二分，避免半年数据被静默截断。
        if len(rows) >= 10000 and range_start < range_end:
            mid_dt = datetime.strptime(range_start, "%Y%m%d")
            end_dt = datetime.strptime(range_end, "%Y%m%d")
            mid = (mid_dt + (end_dt - mid_dt) / 2).strftime("%Y%m%d")
            if mid < range_end:
                fetch_range(range_start, mid)
                fetch_range((datetime.strptime(mid, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d"), range_end)
                return
            errors.append("单日解禁记录达到 10000 条上限，无法确认完整性")
            return
        for r in rows:
            # 防止使用信号日之后才公告的解禁信息，避免回溯未来函数。
            if (r.get("ann_date") or "99999999") <= buy_date and (r.get("ts_code") or "").strip():
                codes.add(r["ts_code"].strip())

    segments, cur = [], start
    while cur <= finish:
        seg_end = min(cur + timedelta(days=29), finish)
        segments.append((cur.strftime("%Y%m%d"), seg_end.strftime("%Y%m%d")))
        cur = seg_end + timedelta(days=1)
    with ThreadPoolExecutor(max_workers=min(6, len(segments))) as ex:
        list(ex.map(lambda seg: fetch_range(*seg), segments))
    if errors:
        LAST_UNLOCK_ERROR = "；".join(errors[:2])
        result = None
    else:
        LAST_UNLOCK_ERROR = ""
        result = set(codes)
    _UNLOCK_CACHE[cache_key] = (time.time(), None if result is None else set(result))
    (logger or log)(
        f"未来 {forward_days} 天解禁查询失败，已停止筛选" if result is None
        else f"未来 {forward_days} 天已公告解禁股票 {len(result)} 只"
    )
    return result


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


def kdj_j_arr(highs, lows, closes, n=9):
    """KDJ(9,3,3) 的 J 值序列（紧凑数组版，与 kdj_j_series 等价）"""
    if len(closes) < n:
        return []
    k, d = 50.0, 50.0
    out = []
    for i in range(len(closes)):
        lo = min(lows[max(0, i - n + 1): i + 1])
        hi = max(highs[max(0, i - n + 1): i + 1])
        rsv = 50.0 if hi == lo else (closes[i] - lo) / (hi - lo) * 100
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
        out.append(3 * k - 2 * d)
    return out


def kdj_j_series(bars, n=9):
    """KDJ(9,3,3) 的 J 值序列"""
    return kdj_j_arr([b["high"] for b in bars], [b["low"] for b in bars],
                     [b["close"] for b in bars], n)


def condition1_ma_arr(closes, year_ma=YEAR_MA, half_ma=HALF_YEAR_MA, breakout_near_pct=BREAKOUT_NEAR_PCT):
    """条件1：站上年线，或距年线不超过阈值且当日不跌。half_ma 参数仅为兼容旧调用保留。"""
    if len(closes) < year_ma:
        return False, ""
    c, prev = closes[-1], closes[-2]
    ma_y = sum(closes[-year_ma:]) / year_ma
    if c > ma_y and (prev <= ma_y or all(x > ma_y for x in closes[-3:])):
        return True, f"站上年线(MA{year_ma}={ma_y:.2f})"
    if c <= ma_y and (ma_y - c) / ma_y <= breakout_near_pct and c >= prev:
        return True, f"面临突破年线(MA{year_ma}={ma_y:.2f})"
    return False, ""


def condition1_ma(bars, year_ma=YEAR_MA, half_ma=HALF_YEAR_MA, breakout_near_pct=BREAKOUT_NEAR_PCT):
    """条件1：面临突破 / 站上年线"""
    return condition1_ma_arr([b["close"] for b in bars], year_ma, half_ma, breakout_near_pct)


def condition3_macd(closes, min_streak=MIN_MACD_STREAK, strict_whole_streak=False):
    """条件3：MACD 红柱连续 >= min_streak 日，且最近 3 日逐日变长。
    strict_whole_streak=True 时要求整个红柱区间每天都比前一天长（极严格，容易选不出票）。
    """
    hist = macd_hist_series(closes)
    if len(hist) < min_streak + 1:
        return False, 0
    start = len(hist)
    while start > 0 and hist[start - 1] > 0:
        start -= 1
    streak = len(hist) - start
    if streak < min_streak:
        return False, 0
    red_hist = hist[start:]
    if strict_whole_streak:
        ok = all(red_hist[i] > red_hist[i - 1] for i in range(1, len(red_hist)))
    else:
        ok = len(red_hist) >= 3 and red_hist[-1] > red_hist[-2] > red_hist[-3]
    return ok, streak


def condition6_momentum(closes, max_3day_gain=7.0, max_day_gain=3.0):
    """条件6：不含当天的前3日累计涨幅、信号日涨幅均不得超过上限（百分数）。"""
    if len(closes) < 5 or closes[-4] <= 0 or closes[-2] <= 0:
        return False, 0.0, 0.0
    base = closes[-4]              # T-3 收盘
    prev = closes[-2]              # T-1 收盘
    today = closes[-1]             # T 收盘/提醒时价格
    gain_3d = (prev / base - 1.0) * 100.0
    gain_day = (today / prev - 1.0) * 100.0
    return (gain_3d <= max_3day_gain + 1e-9 and gain_day <= max_day_gain + 1e-9), gain_3d, gain_day


def condition4_kdj_arr(highs, lows, closes, j_threshold=KDJ_J_THRESHOLD, n=9):
    """条件4：KDJ 的 J < j_threshold（紧凑数组版）"""
    js = kdj_j_arr(highs, lows, closes, n)
    if not js:
        return False, None
    return js[-1] < j_threshold, js[-1]


def condition4_kdj(bars, j_threshold=KDJ_J_THRESHOLD):
    """条件4：KDJ 的 J < j_threshold"""
    return condition4_kdj_arr([b["high"] for b in bars], [b["low"] for b in bars],
                              [b["close"] for b in bars], j_threshold)


def screen(
    hist,
    pool,
    reduction_codes,
    *,
    year_ma=YEAR_MA,
    half_ma=HALF_YEAR_MA,
    breakout_near_pct=BREAKOUT_NEAR_PCT,
    min_streak=MIN_MACD_STREAK,
    j_threshold=KDJ_J_THRESHOLD,
    check_reduction=True,
    check_unlock=True,
    unlock_days=180,
    unlock_codes=None,
    max_3day_gain=7.0,
    max_day_gain=3.0,
    macd_strict=False,
    return_stats=False,
):
    results = []
    funnel = {"日线不足": 0, "减持排除": 0, "解禁排除": 0, "年线淘汰": 0,
              "MACD淘汰": 0, "KDJ淘汰": 0, "涨幅淘汰": 0, "通过": 0}
    if check_unlock and unlock_codes is None:
        dates = [bars[-1]["date"] for bars in hist.values() if bars]
        unlock_codes = get_unlock_codes(max(dates)) if dates else None
    if check_unlock and unlock_codes is None:
        return (results, funnel) if return_stats else results
    for code, bars in hist.items():
        if len(bars) < year_ma:
            funnel["日线不足"] += 1
            continue
        if check_reduction and code in reduction_codes:
            funnel["减持排除"] += 1
            continue
        if check_unlock and code in unlock_codes:
            funnel["解禁排除"] += 1
            continue
        closes = [b["close"] for b in bars]
        ok1, ma_desc = condition1_ma(bars, year_ma, half_ma, breakout_near_pct)
        if not ok1:
            funnel["年线淘汰"] += 1
            continue
        ok3, streak = condition3_macd(closes, min_streak, strict_whole_streak=macd_strict)
        if not ok3:
            funnel["MACD淘汰"] += 1
            continue
        ok4, j_val = condition4_kdj(bars, j_threshold)
        if not ok4:
            funnel["KDJ淘汰"] += 1
            continue
        ok6, gain_3d, gain_day = condition6_momentum(closes, max_3day_gain, max_day_gain)
        if not ok6:
            funnel["涨幅淘汰"] += 1
            continue
        funnel["通过"] += 1
        info = pool[code]
        source = []
        if info["hot_sectors"]:
            source.append("热点:" + "/".join(sorted(info["hot_sectors"])[:2]))
        if info["is_ma"]:
            source.append("并购题材")
        if info.get("is_leader"):
            source.append("龙头股")
        results.append({
            "code": code,
            "name": info["name"] or code.split(".")[0],
            "close": closes[-1],
            "ma_desc": ma_desc,
            "macd_streak": streak,
            "j": j_val,
            "gain_3d": gain_3d,
            "gain_day": gain_day,
            "unlock_clear": True,
            "source": " · ".join(source),
        })
    results.sort(key=lambda x: (x["macd_streak"], x["close"]), reverse=True)
    return (results, funnel) if return_stats else results


def screen_compact(hist_compact, pool, reduction_codes, *,
                   year_ma=YEAR_MA, half_ma=HALF_YEAR_MA,
                   breakout_near_pct=BREAKOUT_NEAR_PCT,
                   min_streak=MIN_MACD_STREAK, j_threshold=KDJ_J_THRESHOLD,
                   check_reduction=True, check_unlock=True, unlock_days=180,
                   unlock_codes=None, max_3day_gain=7.0, max_day_gain=3.0):
    """
    紧凑历史缓存版 6 条件筛选（与 screen 等价，供 ECS 引擎每日预筛与盘中复用）。
    hist_compact: {"dates": [...], "bars": {code: array/list, 每根5个float: o,h,l,c,v}}
    """
    dates = hist_compact.get("dates") or []
    bars_all = hist_compact.get("bars") or {}
    last_date = dates[-1] if dates else ""
    red_set = set(reduction_codes) if check_reduction else set()
    if check_unlock and unlock_codes is None:
        signal_date = dates[-2] if len(dates) >= 2 and dates[-1] >= today_str_compact() else last_date
        unlock_codes = get_unlock_codes(signal_date, unlock_days) if signal_date else None
    if check_unlock and unlock_codes is None:
        return results
    results = []
    for code, info in pool.items():
        if code in red_set or (check_unlock and code in unlock_codes):
            continue
        arr = bars_all.get(code)
        if not arr:
            continue
        n = len(arr) // 5
        if last_date >= today_str_compact():
            n -= 1
        if n < year_ma:
            continue
        highs = list(arr[1:5 * n:5])
        lows = list(arr[2:5 * n:5])
        closes = list(arr[3:5 * n:5])
        ok1, ma_desc = condition1_ma_arr(closes, year_ma, half_ma, breakout_near_pct)
        if not ok1:
            continue
        ok3, streak = condition3_macd(closes, min_streak)
        if not ok3:
            continue
        js = kdj_j_arr(highs, lows, closes, 9)
        if not js or js[-1] >= j_threshold:
            continue
        ok6, gain_3d, gain_day = condition6_momentum(closes, max_3day_gain, max_day_gain)
        if not ok6:
            continue
        source = []
        if info.get("hot_sectors"):
            source.append("热点:" + "/".join(sorted(info["hot_sectors"])[:2]))
        if info.get("is_ma"):
            source.append("并购题材")
        if info.get("is_leader"):
            source.append("龙头股")
        results.append({
            "code": code, "name": info.get("name") or code.split(".")[0],
            "close": closes[-1], "ma_desc": ma_desc,
            "macd_streak": streak, "j": js[-1], "source": " · ".join(source),
            "gain_3d": gain_3d, "gain_day": gain_day, "unlock_clear": True,
        })
    results.sort(key=lambda x: (x["macd_streak"], x["close"]), reverse=True)
    return results


def today_str_compact():
    return datetime.now(BEIJING_TZ).strftime("%Y%m%d")


def send_wechat(sendkey, title, desp, logger=None):
    """Server酱 Turbo(SCT) / Server酱³(sctp) 推送，返回 (ok, message)"""
    sendkey = (sendkey or "").strip()
    if not sendkey:
        return False, "未配置 SendKey"
    if sendkey.startswith("sctp"):
        m = re.match(r"sctp(\d+)t", sendkey)
        if not m:
            return False, "sctp 格式 SendKey 无法解析 UID"
        url = f"https://{m.group(1)}.push.ft07.com/send/{sendkey}.send"
    else:
        url = f"https://sctapi.ftqq.com/{sendkey}.send"
    data = urllib.parse.urlencode({"title": title[:32], "desp": desp}).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.load(resp)
        ok = res.get("code") == 0
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        if ok:
            msg = f"已送达 Server酱通道 {data.get('channel', '?')}（pushid {data.get('pushid', '?')}）；若微信未显示，请检查「方糖 Connect」服务号关注/免打扰/置顶"
        else:
            msg = str(res.get("message") or data.get("error") or data or "")[:120]
        if logger:
            logger(f"微信推送{'成功' if ok else '失败'}: {msg}")
        return ok, msg
    except Exception as e:
        msg = str(e)[:100]
        if logger:
            logger(f"⚠️ 微信推送异常: {msg}")
        return False, msg


def build_wechat_message(buy_date, results, max_items=10):
    lines = [
        f"### 🎯 {buy_date} 热点龙头买点提醒（{len(results)}只）",
        "",
        "同时满足：站上/面临突破年线 · 前3日热点或并购题材 · MACD红柱连续≥3日且最近3日逐日递增 · J<80 · 过去半年无减持且未来半年无解禁 · 前3日涨幅≤7%、当日涨幅≤3%",
        "",
    ]
    for i, r in enumerate(results[:max_items], 1):
        lines.append(
            f"**{i}. {r['name']}（{r['code']}）** ¥{r['close']:.2f}\n"
            f"> {r['ma_desc']}｜MACD红柱连{r['macd_streak']}日递增｜J={r['j']:.1f}\n"
            f"> 前3日{r.get('gain_3d', 0):+.2f}%｜当日{r.get('gain_day', 0):+.2f}%｜未来半年无已公告解禁\n"
            f"> {r['source']}"
        )
    lines.append("\n---\n*仅供研究参考，不构成投资建议*")
    return f"🎯A股买点提醒 {buy_date} ({len(results)}只)", "\n\n".join(lines)
