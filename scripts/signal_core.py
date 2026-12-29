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
# 解禁原始数据按月缓存：Tushare share_float 在个别解禁日存在上万行重复记录，区间查询会被
# 10000 条上限截断（旧实现只能二分递归到逐日，30 天一次查询耗时 ~30 秒）。
# 现按自然月 + offset 分页一次性拿全并去重，按解禁日分桶缓存 30 分钟，选股/回测多日窗口复用。
_UNLOCK_MONTH_CACHE = {}   # (ym, token) -> (ts, ok, err, {day: frozenset((ts_code, ann_date))})
_UNLOCK_MONTH_LOCK = threading.Lock()
UNLOCK_CACHE_TTL = 1800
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


def _unlock_month_range(ym):
    """自然月 YYYYMM -> (该月第一天, 该月最后一天)"""
    y, m = int(ym[:4]), int(ym[4:6])
    nxt = datetime(y + 1, 1, 1) if m == 12 else datetime(y, m + 1, 1)
    return f"{ym}01", (nxt - timedelta(days=1)).strftime("%Y%m%d")


def _fetch_unlock_range_pages(start, end, token=None, logger=None):
    """分页拉取 [start, end] 区间解禁记录；Tushare 单页 10000 行、offset 上限 10 万（≈10 页）。"""
    rows_all, off = [], 0
    while True:
        rows, err = tushare_call_checked(
            "share_float",
            {"start_date": start, "end_date": end, "limit": 10000, "offset": off},
            "ts_code,ann_date,float_date", token=token, logger=logger,
        )
        if err:
            return rows_all, err
        rows_all.extend(rows)
        if len(rows) < 10000:
            return rows_all, ""
        off += 10000
        if off > 100000:
            return rows_all, f"{start}-{end} 解禁记录超过 offset 上限（约 10 万行）"


def _fetch_unlock_block(start, end, token=None, logger=None):
    """拉取一个时间段解禁记录；超过 offset 上限时自动按日细分，保证数据完整。"""
    rows, err = _fetch_unlock_range_pages(start, end, token=token, logger=logger)
    if not err:
        return rows, ""
    if "offset" in err or "10 万行" in err:
        sub_rows = []
        cur = datetime.strptime(start, "%Y%m%d")
        last = datetime.strptime(end, "%Y%m%d")
        while cur <= last:
            day = cur.strftime("%Y%m%d")
            r, e = _fetch_unlock_range_pages(day, day, token=token, logger=logger)
            if e:
                return sub_rows, e
            sub_rows.extend(r)
            cur += timedelta(days=1)
        return sub_rows, ""
    return rows, err


def _load_unlock_month(ym, token=None, logger=None):
    """加载一个自然月的全部限售解禁记录（去重后按 float_date 分桶缓存），返回 (ok, err)。

    Tushare share_float 在个别解禁日有上万行重复记录（同一 ts_code/ann_date/float_date 重复数千次），
    原先按区间查询会被 10000 条上限截断、只能二分到逐日（一次 30 天查询 ~30 秒）。
    现按周分块 + offset 分页并发拉全（单块超 10 万行上限自动按日细分），仅首次加载成本，
    之后 30 分钟内所有多日窗口 / 回测逐日调用都直接命中内存缓存。
    """
    tok = token or TOKEN
    key = (ym, tok)
    cached = _UNLOCK_MONTH_CACHE.get(key)
    if cached and time.time() - cached[0] < UNLOCK_CACHE_TTL:
        return cached[1], cached[2]
    start, end = _unlock_month_range(ym)
    # 切分为 7 天一块（Tushare offset 上限 10 万行，按月直接查会超限）
    blocks = []
    cur = datetime.strptime(start, "%Y%m%d")
    last = datetime.strptime(end, "%Y%m%d")
    while cur <= last:
        b_end = min(cur + timedelta(days=6), last)
        blocks.append((cur.strftime("%Y%m%d"), b_end.strftime("%Y%m%d")))
        cur = b_end + timedelta(days=1)

    rows_all, errors = [], []
    with ThreadPoolExecutor(max_workers=min(10, len(blocks))) as ex:
        results = list(ex.map(
            lambda b: _fetch_unlock_block(b[0], b[1], token=token, logger=logger), blocks))
    for rows, err in results:
        if err:
            errors.append(err)
        else:
            rows_all.extend(rows)
    if errors:
        _UNLOCK_MONTH_CACHE[key] = (time.time(), False, "；".join(errors[:2]), {})
        return False, "；".join(errors[:2])

    buckets = {}
    for r in rows_all:
        code = str(r.get("ts_code") or "").strip()
        fdate = str(r.get("float_date") or "").strip()
        if not code or len(fdate) != 8:
            continue
        buckets.setdefault(fdate, set()).add((code, str(r.get("ann_date") or "99999999")))
    frozen = {d: frozenset(v) for d, v in buckets.items()}
    _UNLOCK_MONTH_CACHE[key] = (time.time(), True, "", frozen)
    return True, ""


def install_unlock_pack(day_buckets, token=None):
    """把云端解禁数据包（{day: [[ts_code, ann_date], ...]}）装入按月缓存，返回装载的月份数。"""
    if not isinstance(day_buckets, dict) or not day_buckets:
        return 0
    tok = token or TOKEN
    by_month = {}
    for day, recs in day_buckets.items():
        day = str(day or "")
        if len(day) != 8 or not day.isdigit():
            continue
        buckets = by_month.setdefault(day[:6], {})
        buckets[day] = frozenset((str(c), str(a)) for c, a in (recs or []) if c)
    now = time.time()
    for ym, buckets in by_month.items():
        _UNLOCK_MONTH_CACHE[(ym, tok)] = (now, True, "", buckets)
    return len(by_month)


def build_unlock_pack(months, token=None, logger=None):
    """构建解禁数据包（供 ECS 上传 Supabase Storage）：返回 {day: [[ts_code, ann_date], ...]}。"""
    tok = token or TOKEN
    out = {}
    for ym in months or []:
        ok, err = _load_unlock_month(str(ym), token=token, logger=logger)
        if not ok:
            if logger:
                logger(f"⚠️ 解禁数据包跳过 {ym}: {str(err)[:100]}")
            continue
        c = _UNLOCK_MONTH_CACHE.get((str(ym), tok))
        if not c or not c[1]:
            continue
        for day, recs in c[3].items():
            out[day] = [[code, ann] for code, ann in sorted(recs)]
    return out


def get_unlock_codes(buy_date, forward_days=180, token=None, logger=None):
    """未来 N 天解禁股票集合；只使用信号日前已公告记录，失败返回 None（不得当作无解禁）。

    解禁原始数据按自然月分页缓存在内存 30 分钟：单日选股只拉 1-2 个月；
    回测逐日调用时每个新月份只拉一次，后续都是内存查询。
    """
    global LAST_UNLOCK_ERROR
    cache_key = (buy_date, int(forward_days), token or TOKEN)
    cached = _UNLOCK_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < 1800:
        return None if cached[1] is None else set(cached[1])
    end = datetime.strptime(buy_date, "%Y%m%d")
    finish = end + timedelta(days=int(forward_days))
    months, days = [], []
    cur = end + timedelta(days=1)
    while cur <= finish:
        ym = cur.strftime("%Y%m")
        if ym not in months:
            months.append(ym)
        days.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    tok = token or TOKEN
    todo = []
    for ym in months:
        c = _UNLOCK_MONTH_CACHE.get((ym, tok))
        if not (c and time.time() - c[0] < UNLOCK_CACHE_TTL):
            todo.append(ym)
    if len(todo) == 1:
        _load_unlock_month(todo[0], token=token, logger=logger)
    elif todo:
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as ex:
            list(ex.map(lambda m: _load_unlock_month(m, token=token, logger=logger), todo))
    codes, errors = set(), []
    for ym in months:
        c = _UNLOCK_MONTH_CACHE.get((ym, tok))
        if not c:
            errors.append(f"{ym} 解禁数据未加载")
            continue
        if not c[1]:
            if c[2] and c[2] not in errors:
                errors.append(c[2])
            continue
        buckets = c[3]
        for day in [d for d in days if d[:6] == ym]:
            for ts_code, ann_date in buckets.get(day, ()):
                # 防止使用信号日之后才公告的解禁信息，避免回溯未来函数。
                if ann_date <= buy_date:
                    codes.add(ts_code)
    if errors:
        LAST_UNLOCK_ERROR = "；".join(errors[:2])
        result = None
    else:
        LAST_UNLOCK_ERROR = ""
        result = codes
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


# ===== 统一评级与潜力分（用户选股 / 推荐池 / 模拟盘 / 回测 / 个股分析 / 实操信号共用） =====
RATING_LEVELS = {
    "S": {"min_score": 8, "label": "核心优选", "action": "重点盯盘/优先仓位", "color": "#ff4b4b"},
    "A": {"min_score": 7, "label": "核心候选", "action": "按买点介入", "color": "#ff6b6b"},
    "B": {"min_score": 6, "label": "备选观察", "action": "等待确认", "color": "#ffaa00"},
    "C": {"min_score": 5, "label": "低配观察", "action": "仅作观察", "color": "#ff8800"},
}


def rating_of(score):
    """8 分质量分 → S/A/B/C 评级"""
    if score is None:
        return "-"
    try:
        s = float(score)
    except (TypeError, ValueError):
        return "-"
    if s >= 8.0:
        return "S"
    if s >= 7.0:
        return "A"
    if s >= 6.0:
        return "B"
    if s >= 5.0:
        return "C"
    return "-"


def quality_equiv(leader_score):
    """六维分(0~12)折算到 8 分质量分标尺，让 10 大龙头与选股结果可同标尺比较"""
    if leader_score is None:
        return None
    try:
        return round(min(8.0, max(0.0, float(leader_score) / 12.0 * 10.0)), 2)
    except (TypeError, ValueError):
        return None


def potential_score_of(quality=None, leader_score=None, is_leader=False, in_mainline=False):
    """
    统一潜力分（0~100，越高越有潜力）：
      质量分 60% + 六维龙头身位 25% + 主线归属 15%
    仅有六维分的 10 大龙头按 quality_equiv 折算，因此与选股结果同标尺可比。
    """
    q = quality
    if q is None and leader_score is not None:
        q = quality_equiv(leader_score)
    try:
        q = float(q or 0.0)
        l = float(leader_score or 0.0)
    except (TypeError, ValueError):
        return 0.0
    mainline = 100.0 if is_leader else (60.0 if in_mainline else 0.0)
    return round(min(100.0, q / 8.0 * 60.0 + l / 12.0 * 25.0 + mainline * 0.15), 1)


def potential_sort_key(item, strict_mode=False):
    """统一潜力排序键（越大越靠前）；严格模式沿用 MACD 红柱天数 + 收盘价"""
    if strict_mode:
        return (float(item.get("macd_streak") or 0), float(item.get("close") or 0))
    return (
        float(item.get("potential") or 0.0),
        float(item.get("quality_score") if item.get("quality_score") is not None else (item.get("score") or 0) or 0.0),
        -float(item.get("gain_day") or 0.0),
    )


def apply_rating(items, leader_map=None, *, mainline_codes=None, strict_mode=False, sort=True):
    """为任意候选列表补齐 rating / potential / leader_score，并按统一潜力分从高到低排序"""
    leader_map = leader_map or {}
    mainline_codes = set(mainline_codes or [])
    for it in items:
        code = str(it.get("code") or it.get("stock_code") or "")
        lead = leader_map.get(code) or {}
        if it.get("leader_score") is None and lead.get("score") is not None:
            it["leader_score"] = float(lead["score"])
        ls = it.get("leader_score")
        q = it.get("quality_score")
        # 筛选结果中的 score 即 8 分质量分；10 大龙头传入的 score 是六维分，故不在此混用
        if q is None and it.get("score") is not None and ls is None:
            q = it["score"]
        it["quality_score"] = None if q is None else float(q)
        is_leader = bool(it.get("is_leader") or lead or (ls is not None and float(ls) >= 9))
        src_txt = str(it.get("source") or "")
        in_mainline = bool(
            is_leader or code in mainline_codes or it.get("is_ma") or it.get("hot_sectors")
            or ("热点:" in src_txt) or ("并购题材" in src_txt)
        )
        it["rating"] = rating_of(it["quality_score"] if it["quality_score"] is not None else quality_equiv(ls))
        it["potential"] = potential_score_of(it["quality_score"], ls, is_leader, in_mainline)
    if sort:
        items.sort(key=lambda x: potential_sort_key(x, strict_mode), reverse=True)
    return items


def score_candidate_arr(highs, lows, closes, vols=None, *,
                        min_streak=MIN_MACD_STREAK, j_threshold=KDJ_J_THRESHOLD,
                        max_3day_gain=7.0, max_day_gain=3.0, year_ma=YEAR_MA,
                        macd_strict=False):
    """
    主线龙头质量分（0~8 分）：把朋友 6 条中的 MACD / KDJ / 涨幅由「一票否决」改为「打分项」。
    理由：MACD 红柱连续递增 = 短期动能加速，与 KDJ J<80 在数据上高度互斥；
    全部 AND 会导致常态空仓，且系统性筛掉最强主线龙头。
    硬门槛仍保留：主线题材 + 年线位置 + 减持/解禁排雷。
    """
    if len(closes) < 5:
        return None
    ok3, streak = condition3_macd(closes, min_streak, strict_whole_streak=macd_strict)
    js = kdj_j_arr(highs, lows, closes, 9)
    j_val = js[-1] if js else 999.0
    ok6, gain_3d, gain_day = condition6_momentum(closes, max_3day_gain, max_day_gain)
    if vols and len(vols) >= 20:
        ma_v = sum(vols[-20:]) / 20.0
        vol_ratio = (vols[-1] / ma_v) if ma_v > 0 else 0.0
    else:
        vol_ratio = 0.0

    score, tags = 0, []
    if ok3:
        score += 2
        tags.append("MACD近3日递增")
    elif streak >= min_streak:
        score += 1
        tags.append("MACD红柱延续")
    if j_val < j_threshold:
        score += 2
        tags.append("J未超买")
    elif j_val < 100:
        score += 1
        tags.append("J强势区")
    else:
        tags.append("J高位钝化")
    if ok6:
        score += 2
        tags.append("不追高")
    elif gain_3d <= max_3day_gain + 3.0 and gain_day <= max_day_gain + 4.0:
        score += 1
        tags.append("半路可参与")
    else:
        tags.append("追高风险")
    if 1.2 <= vol_ratio <= 4.0:
        score += 2
        tags.append("温和放量")
    elif vol_ratio > 4.0:
        score += 1
        tags.append("异动放量")

    grade = "核心候选" if score >= 7 else ("备选观察" if score >= 5 else "剔除")
    if ok6:
        buy_type = "回踩确认" if gain_day <= 0.5 else "低吸不追高"
    elif 0 < gain_day <= max_day_gain + 4.0:
        buy_type = "半路放量"
    else:
        buy_type = "动能延续"
    ma_y = sum(closes[-year_ma:]) / year_ma if len(closes) >= year_ma else closes[-1]
    stop_loss = round(max(ma_y, closes[-1] * 0.96), 2)
    return {
        "score": score, "rating": rating_of(score), "grade": grade, "tags": tags, "buy_type": buy_type,
        "stop_loss": stop_loss, "vol_ratio": vol_ratio,
        "macd_ok": ok3, "macd_streak": streak, "j": j_val, "j_ok": j_val < j_threshold,
        "gain_3d": gain_3d, "gain_day": gain_day, "gain_ok": ok6,
    }


def score_candidate(bars, **kwargs):
    """bars 版质量打分，委托 score_candidate_arr"""
    return score_candidate_arr(
        [b["high"] for b in bars], [b["low"] for b in bars],
        [b["close"] for b in bars], [b.get("vol") or 0 for b in bars], **kwargs
    )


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
    unlock_days=30,
    unlock_codes=None,
    max_3day_gain=7.0,
    max_day_gain=3.0,
    macd_strict=False,
    strict_mode=True,
    min_score=5,
    return_stats=False,
):
    """
    主线龙头筛选：
      strict_mode=True（默认，推荐）：朋友 6 条全部一票否决（严格口径，回测期望为正、容易空仓）；
      strict_mode=False（实验档）：3 条硬门槛（主线题材/年线位置/减持解禁排雷）+ 4 项质量打分分级。
    """
    results = []
    if strict_mode:
        funnel = {"日线不足": 0, "减持排除": 0, "解禁排除": 0, "年线淘汰": 0,
                  "MACD淘汰": 0, "KDJ淘汰": 0, "涨幅淘汰": 0, "通过": 0}
    else:
        funnel = {"日线不足": 0, "减持排除": 0, "解禁排除": 0, "年线淘汰": 0,
                  "评分不足": 0, "核心候选": 0, "备选观察": 0}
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
        sc = score_candidate(
            bars, min_streak=min_streak, j_threshold=j_threshold,
            max_3day_gain=max_3day_gain, max_day_gain=max_day_gain,
            year_ma=year_ma, macd_strict=macd_strict,
        )
        if sc is None:
            funnel["日线不足"] += 1
            continue
        if strict_mode:
            if not sc["macd_ok"]:
                funnel["MACD淘汰"] += 1
                continue
            if not sc["j_ok"]:
                funnel["KDJ淘汰"] += 1
                continue
            if not sc["gain_ok"]:
                funnel["涨幅淘汰"] += 1
                continue
            funnel["通过"] += 1
        else:
            if sc["score"] < min_score:
                funnel["评分不足"] += 1
                continue
            funnel[sc["grade"]] += 1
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
            "macd_streak": sc["macd_streak"],
            "j": sc["j"],
            "gain_3d": sc["gain_3d"],
            "gain_day": sc["gain_day"],
            "unlock_clear": True,
            "source": " · ".join(source),
            "score": sc["score"], "quality_score": sc["score"],
            "rating": sc["rating"], "grade": sc["grade"], "buy_type": sc["buy_type"],
            "stop_loss": sc["stop_loss"], "tags": " / ".join(sc["tags"]),
            "vol_ratio": sc["vol_ratio"],
            "is_leader": bool(info.get("is_leader")),
            "hot_sectors": bool(info.get("hot_sectors")),
            "is_ma": bool(info.get("is_ma")),
        })
    apply_rating(results, strict_mode=strict_mode)
    return (results, funnel) if return_stats else results


def screen_compact(hist_compact, pool, reduction_codes, *,
                   year_ma=YEAR_MA, half_ma=HALF_YEAR_MA,
                   breakout_near_pct=BREAKOUT_NEAR_PCT,
                   min_streak=MIN_MACD_STREAK, j_threshold=KDJ_J_THRESHOLD,
                   check_reduction=True, check_unlock=True, unlock_days=30,
                   unlock_codes=None, max_3day_gain=7.0, max_day_gain=3.0,
                   strict_mode=True, min_score=5):
    """
    紧凑历史缓存版主线龙头筛选（与 screen 同口径，供 ECS 引擎每日预筛与盘中复用）。
    hist_compact: {"dates": [...], "bars": {code: array/list, 每根5个float: o,h,l,c,v}}
    """
    results = []
    dates = hist_compact.get("dates") or []
    bars_all = hist_compact.get("bars") or {}
    last_date = dates[-1] if dates else ""
    red_set = set(reduction_codes) if check_reduction else set()
    if check_unlock and unlock_codes is None:
        signal_date = dates[-2] if len(dates) >= 2 and dates[-1] >= today_str_compact() else last_date
        unlock_codes = get_unlock_codes(signal_date, unlock_days) if signal_date else None
    if check_unlock and unlock_codes is None:
        return results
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
        vols = list(arr[4:5 * n:5])
        closes = list(arr[3:5 * n:5])
        ok1, ma_desc = condition1_ma_arr(closes, year_ma, half_ma, breakout_near_pct)
        if not ok1:
            continue
        sc = score_candidate_arr(
            list(arr[1:5 * n:5]), list(arr[2:5 * n:5]), closes, vols,
            min_streak=min_streak, j_threshold=j_threshold,
            max_3day_gain=max_3day_gain, max_day_gain=max_day_gain, year_ma=year_ma,
        )
        if not sc:
            continue
        if strict_mode:
            if not (sc["macd_ok"] and sc["j_ok"] and sc["gain_ok"]):
                continue
        elif sc["score"] < min_score:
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
            "macd_streak": sc["macd_streak"], "j": sc["j"], "source": " · ".join(source),
            "gain_3d": sc["gain_3d"], "gain_day": sc["gain_day"], "unlock_clear": True,
            "score": sc["score"], "quality_score": sc["score"],
            "rating": sc["rating"], "grade": sc["grade"], "buy_type": sc["buy_type"],
            "stop_loss": sc["stop_loss"], "tags": " / ".join(sc["tags"]),
            "vol_ratio": sc["vol_ratio"],
            "is_leader": bool(info.get("is_leader")),
            "hot_sectors": bool(info.get("hot_sectors")),
            "is_ma": bool(info.get("is_ma")),
        })
    apply_rating(results, strict_mode=strict_mode)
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
        "硬门槛：主线热点/并购 + 站上或面临突破年线 + 未来30天无已公告减持/解禁；"
        "质量分 8 分（MACD动能 / KDJ位置 / 不追高 / 量能），≥7分核心候选、5-6分备选",
        "",
    ]
    for i, r in enumerate(results[:max_items], 1):
        lines.append(
            f"**{i}. {r['name']}（{r['code']}）** ¥{r['close']:.2f}"
            f"{('｜' + str(r.get('score')) + '分 ' + str(r.get('grade', ''))) if r.get('score') is not None else ''}\n"
            f"> {r['ma_desc']}｜MACD红柱连{r['macd_streak']}日｜J={r['j']:.1f}"
            f"{('｜买点:' + str(r.get('buy_type'))) if r.get('buy_type') else ''}\n"
            f"> 前3日{r.get('gain_3d', 0):+.2f}%｜当日{r.get('gain_day', 0):+.2f}%｜未来30天无已公告解禁\n"
            f"> {r['source']}"
        )
    lines.append("\n---\n*仅供研究参考，不构成投资建议*")
    return f"🎯A股买点提醒 {buy_date} ({len(results)}只)", "\n\n".join(lines)
