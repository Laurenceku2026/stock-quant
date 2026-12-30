#!/usr/bin/env python
"""
ECS 常驻实时模拟盘引擎（A股 · 富途实时热点 + 实时龙头 · 多用户共享架构）

架构：
  - 富途 OpenD(127.0.0.1:11111) 提供板块指数与个股实时快照
      · 稳定订阅池（正股额度 300，退订需满 60 秒）：约 140 个活跃板块指数 + 约 150 只个股
      · 板块指数实时涨幅 TOP15 = 富途实时热点板块
      · 热点板块成分股实时涨幅/成交额综合分最高 = 富途实时龙头股
      · 实时热点/龙头写入 Supabase live_hot_sectors，供 Streamlit App 展示与选股融合
  - Tushare HTTP 提供全市场历史日线（紧凑 gzip 缓存）、近 3 日热点成分、并购题材、减持公告
      · 双源融合：Tushare 日线预筛观察池 + 富途实时龙头/热点成分，盘中用富途实时价拼当日 bar 算 6 条件
  - Supabase 保存各用户账户/持仓/成交/净值；service_role 绕过 RLS
  - 多用户共享一次行情、按参数签名去重信号、批量读持仓与批量写回：
      REST 请求数 O(1)，与用户数无关，不再每用户重复拉行情和重复计算

运行：
  FUTU_HOST=127.0.0.1 FUTU_PORT=11111 \
  SUPABASE_URL=... SUPABASE_SECRET_KEY=... TUSHARE_TOKEN=... \
  python scripts/live_sim_engine.py
"""

import array
import gzip
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# 兼容 .env 中使用 SUPABASE_STOCK_* 变量名
os.environ.setdefault("SUPABASE_URL", os.environ.get("SUPABASE_STOCK_URL", ""))
os.environ.setdefault("SUPABASE_SECRET_KEY", os.environ.get("SUPABASE_STOCK_SECRET_KEY", ""))
import signal_core as core
import futu_hot as fh
import mainline_core as mc
import wechat_dispatcher as wd
import market_profile as mp
import market_data as mdata
import preset_store as preset_store

BEIJING_TZ = timezone(timedelta(hours=8))
CACHE_DIR = os.environ.get("SIM_CACHE_DIR", "/opt/ashare-live-sim/cache")
SCAN_INTERVAL = int(os.environ.get("SIM_SCAN_INTERVAL", "30"))
BUY_SCAN_INTERVAL = int(os.environ.get("SIM_BUY_SCAN_INTERVAL", "300"))
HOT_REFRESH_INTERVAL = int(os.environ.get("SIM_HOT_REFRESH_INTERVAL", "60"))
HOT_REFRESH_IDLE_INTERVAL = int(os.environ.get("SIM_HOT_REFRESH_IDLE_INTERVAL", "300"))
PLATE_TARGETS = int(os.environ.get("SIM_PLATE_TARGETS", "90"))
STOCK_TARGETS = int(os.environ.get("SIM_STOCK_TARGETS", "80"))
# 三市场订阅额度分配（总 280 < 290 上限，留 10 安全余量）
PLATE_TARGETS_BY_MARKET = {"A股": PLATE_TARGETS, "港股": 30, "美股": 30}
STOCK_TARGETS_BY_MARKET = {"A股": STOCK_TARGETS, "港股": 25, "美股": 25}
MARKETS = ("A股", "港股", "美股")
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or os.environ.get("SUPABASE_STOCK_URL") or "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_STOCK_SECRET_KEY") or ""
FUTU_HOST = os.environ.get("FUTU_HOST", "127.0.0.1")
FUTU_PORT = int(os.environ.get("FUTU_PORT", "11111"))

CLIENT = fh.FutuQuoteClient(host=FUTU_HOST, port=FUTU_PORT, sub_limit=290)


def log(msg):
    print(f"[{datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def today_str():
    return datetime.now(BEIJING_TZ).strftime("%Y%m%d")


def is_trading_now(market="A股"):
    """按市场判断交易时段（A股/港股/美股，美股含跨日与夏令时）"""
    return mp.is_trading_now(market, now=datetime.now(BEIJING_TZ))


# ==================== Supabase REST ====================

REST_CALLS = 0


def sb_request(method, path, data=None, prefer=None, timeout=20):
    global REST_CALLS
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("缺少 SUPABASE_URL / SUPABASE_SECRET_KEY")
    REST_CALLS += 1
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"Supabase {method} {path} -> {e.code}: {err}")


def sb_get(path):
    return sb_request("GET", path) or []


def sb_upsert(table, data, on_conflict, batch=300):
    if not data:
        return
    for i in range(0, len(data), batch):
        sb_request("POST", f"{table}?on_conflict={on_conflict}", data[i:i + batch],
                   prefer="resolution=merge-duplicates,return=representation")


def sb_insert(table, data, batch=300):
    if not data:
        return
    for i in range(0, len(data), batch):
        sb_request("POST", table, data[i:i + batch], prefer="return=representation")


# ==================== 本地缓存 ====================

def _cache_path(name):
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, name)


def load_cache(name, max_age_sec=86400):
    p = _cache_path(name)
    if not os.path.exists(p):
        return None
    try:
        if time.time() - os.path.getmtime(p) > max_age_sec:
            return None
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_cache(name, obj):
    os.makedirs(CACHE_DIR, exist_ok=True)
    p = _cache_path(name)
    tmp = f"{p}.{os.getpid()}.tmp"
    for attempt in range(3):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False)
            os.replace(tmp, p)
            return
        except OSError as e:
            if attempt == 2:
                log(f"⚠️ 写缓存 {name} 失败（忽略，保留旧缓存）: {str(e)[:100]}")
            time.sleep(0.2)


def load_hist_compact():
    """加载紧凑历史日线 {day, last_trade_day, dates, bars:{ts_code: array('d')}}"""
    p = _cache_path("hist_all.json.gz")
    if not os.path.exists(p):
        return None
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            data = json.load(f)
        bars = {c: array.array("d", arr) for c, arr in (data.get("bars") or {}).items()}
        return {
            "day": data.get("day"),
            "last_trade_day": data.get("last_trade_day"),
            "dates": data.get("dates") or [],
            "bars": bars,
        }
    except Exception as e:
        log(f"⚠️ 加载历史缓存失败: {str(e)[:100]}")
        return None


def save_hist_compact(data):
    """流式写 gzip，避免一次性构造全市场大 list 拉高内存峰值"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    p = _cache_path("hist_all.json.gz")
    tmp = f"{p}.{os.getpid()}.tmp"
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as f:
        f.write('{"day":%s,"last_trade_day":%s,"dates":%s,"bars":{' % (
            json.dumps(data["day"]), json.dumps(data["last_trade_day"]),
            json.dumps(data["dates"], separators=(",", ":")),
        ))
        first = True
        for c, arr in data["bars"].items():
            if not first:
                f.write(",")
            first = False
            f.write(json.dumps(c) + ":[" + ",".join(map(str, arr)) + "]")
        f.write("}}")
    os.replace(tmp, p)


# ==================== 云端日线快照 hist_pack（供 Streamlit App 秒级载入） ====================

HIST_PACK_BUCKET = os.environ.get("SIM_HIST_PACK_BUCKET", "stock-cache")
HIST_PACK_OBJECT = os.environ.get("SIM_HIST_PACK_OBJECT", "hist_pack.npz")
_PACK_UPLOADING = threading.Event()


def build_hist_pack(compact):
    """紧凑日线 -> numpy 数组：(n_stock, n_day*4) int32 [high, low, close, vol]
    价格以分为单位取整（两位小数无损），成交量取整；valid 为剔除上市前占位后的有效日线数。"""
    import numpy as np
    dates = compact.get("dates") or []
    bars = compact.get("bars") or {}
    codes = sorted(bars.keys())
    n_d, n_s = len(dates), len(codes)
    mat = np.zeros((n_s, n_d * 4), dtype=np.int32)
    valid = np.zeros(n_s, dtype=np.int16)
    for i, c in enumerate(codes):
        arr = bars.get(c)
        if not arr:
            continue
        a = np.asarray(arr, dtype=np.float64).reshape(-1, 5)[:n_d]
        m = len(a)
        if m <= 0:
            continue
        mat[i, 0:4 * m:4] = np.rint(a[:, 1] * 100).astype(np.int32)
        mat[i, 1:4 * m:4] = np.rint(a[:, 2] * 100).astype(np.int32)
        mat[i, 2:4 * m:4] = np.rint(a[:, 3] * 100).astype(np.int32)
        mat[i, 3:4 * m:4] = np.rint(a[:, 4]).astype(np.int32)
        # 引擎在上市前用首日行情占位：前导与首根完全相同的 bar 不计入有效日线
        first = a[0]
        same = np.all(a == first, axis=1)
        lead = 0
        while lead < m and same[lead]:
            lead += 1
        valid[i] = max(0, m - max(0, lead - 1))
    return mat, valid, dates, codes


def upload_hist_pack(path=None):
    """覆盖上传 hist_pack.npz 到 Supabase Storage（App 通过 ETag 判断是否更新）"""
    path = path or _cache_path("hist_pack.npz")
    if not (SUPABASE_URL and SUPABASE_KEY) or not os.path.exists(path):
        return False
    with open(path, "rb") as f:
        data = f.read()
    url = f"{SUPABASE_URL}/storage/v1/object/{HIST_PACK_BUCKET}/{HIST_PACK_OBJECT}"
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/octet-stream",
        "x-upsert": "true",
    })
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            log(f"hist_pack 已上传云端 {HIST_PACK_BUCKET}/{HIST_PACK_OBJECT}: "
                f"{len(data) / 1024 / 1024:.2f}MB HTTP {resp.status}")
            return True
    except Exception as e:
        log(f"⚠️ hist_pack 上传失败（App 将自动回退 Tushare）: {str(e)[:140]}")
        return False


def _export_and_upload_hist_pack(compact):
    try:
        import numpy as np
    except Exception as e:
        log(f"⚠️ 跳过 hist_pack 导出（缺少 numpy）: {e}")
        return
    path = _cache_path("hist_pack.npz")
    try:
        mat, valid, dates, codes = build_hist_pack(compact)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            np.savez_compressed(
                f,
                day=np.array([str(compact.get("day") or "")]),
                last_trade_day=np.array([str(compact.get("last_trade_day") or "")]),
                dates=np.array([str(x) for x in dates]),
                codes=np.array(codes),
                bars=mat,
                valid=valid,
            )
        os.replace(tmp, path)
        log(f"hist_pack 本地生成: {len(codes)} 只 × {len(dates)} 日 / "
            f"{os.path.getsize(path) / 1024 / 1024:.2f}MB")
        if upload_hist_pack(path):
            save_cache("hist_pack_meta.json", {"day": compact.get("day"), "uploaded_at": time.time()})
    except Exception as e:
        log(f"⚠️ hist_pack 导出失败（保留旧包，App 自动回退 Tushare）: {str(e)[:140]}")


def schedule_hist_pack(compact):
    """每日后台生成并上传 hist_pack：不阻塞引擎主循环，失败不影响模拟盘与推送"""
    if not compact:
        return
    meta = load_cache("hist_pack_meta.json", max_age_sec=172800)
    if meta and meta.get("day") == compact.get("day") and os.path.exists(_cache_path("hist_pack.npz")):
        return
    if _PACK_UPLOADING.is_set():
        return
    _PACK_UPLOADING.set()

    def _work():
        try:
            _export_and_upload_hist_pack(compact)
        finally:
            _PACK_UPLOADING.clear()

    threading.Thread(target=_work, daemon=True, name="hist-pack-export").start()


# ==================== 云端解禁数据快照 unlock_pack（供 Streamlit App 选股/回测秒级读取） ====================

UNLOCK_PACK_OBJECT = os.environ.get("SIM_UNLOCK_PACK_OBJECT", "unlock_pack.json.gz")
_UNLOCK_PACK_UPLOADING = threading.Event()


def _unlock_pack_months():
    """覆盖范围：过去 24 个月 + 未来 4 个月（含默认近半年回测与全年选股所需窗口）"""
    from datetime import date
    today = date.today()
    out = []
    for delta in range(-24, 5):
        mm = today.month + delta
        yy = today.year + (mm - 1) // 12
        mm = (mm - 1) % 12 + 1
        out.append(f"{yy:04d}{mm:02d}")
    return out


def _build_unlock_pack_bytes():
    import gzip as _gzip
    import json as _json
    import signal_core as core
    buckets = core.build_unlock_pack(_unlock_pack_months(), token=os.environ.get("TUSHARE_TOKEN") or None, logger=log)
    if not buckets:
        return None
    payload = {"generated_at": time.time(), "day_buckets": buckets}
    return _gzip.compress(_json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def upload_unlock_pack(data):
    if not (SUPABASE_URL and SUPABASE_KEY) or not data:
        return False
    url = f"{SUPABASE_URL}/storage/v1/object/{HIST_PACK_BUCKET}/{UNLOCK_PACK_OBJECT}"
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/octet-stream",
        "x-upsert": "true",
    })
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            log(f"unlock_pack 已上传云端 {HIST_PACK_BUCKET}/{UNLOCK_PACK_OBJECT}: "
                f"{len(data) / 1024:.0f}KB HTTP {resp.status}")
            return True
    except Exception as e:
        log(f"⚠️ unlock_pack 上传失败（App 将回退 Tushare）: {str(e)[:140]}")
        return False


def schedule_unlock_pack():
    """每日后台构建并上传解禁数据快照：不阻塞引擎主循环，失败不影响模拟盘与推送"""
    today = time.strftime("%Y%m%d")
    meta = load_cache("unlock_pack_meta.json", max_age_sec=172800)
    if meta and meta.get("day") == today and os.path.exists(_cache_path("unlock_pack.json.gz")):
        return
    if _UNLOCK_PACK_UPLOADING.is_set():
        return
    _UNLOCK_PACK_UPLOADING.set()

    def _work():
        try:
            data = _build_unlock_pack_bytes()
            if not data:
                log("⚠️ unlock_pack 生成无数据，跳过上传")
                return
            with open(_cache_path("unlock_pack.json.gz"), "wb") as f:
                f.write(data)
            if upload_unlock_pack(data):
                save_cache("unlock_pack_meta.json",
                           {"day": today, "uploaded_at": time.time(), "size": len(data)})
        except Exception as e:
            log(f"⚠️ unlock_pack 生成失败（App 回退 Tushare）: {str(e)[:140]}")
        finally:
            _UNLOCK_PACK_UPLOADING.clear()

    threading.Thread(target=_work, daemon=True, name="unlock-pack-export").start()


# ==================== 每日数据刷新（双源：Tushare 历史 + 富途板块） ====================

def _extract_ohlc(hist_compact, code, today):
    """返回 (highs, lows, closes) 截至上一交易日；不足 250 根返回 None"""
    arr = hist_compact["bars"].get(code)
    if not arr:
        return None
    dates = hist_compact["dates"]
    n = len(arr) // 5
    if dates and dates[-1] >= today:
        n -= 1
    if n < 250:
        return None
    highs = list(arr[1:5 * n:5])
    lows = list(arr[2:5 * n:5])
    closes = list(arr[3:5 * n:5])
    return highs, lows, closes


def refresh_daily_data(force=False, hist_compact=None):
    """
    每日一次：
      - Tushare 交易日历 / 近 3 日热点候选池 / 265 日全市场日线（紧凑缓存）/ 减持集合
      - 富途板块清单 + 活跃板块订阅目标
      - 用历史日线预筛观察池（供富途实时价最终确认）
    失败保留上一份缓存，不中断引擎。
    """
    day = today_str()
    old = load_cache("daily_meta.json")
    if not force and old and old.get("day") == day and hist_compact is not None:
        return old

    core.set_token(os.environ.get("TUSHARE_TOKEN", ""))
    cal = core.tushare_call(
        "trade_cal",
        {"exchange": "SSE", "start_date": (datetime.now(BEIJING_TZ) - timedelta(days=400)).strftime("%Y%m%d"),
         "end_date": day, "is_open": "1"},
        "cal_date",
    )
    trade_days = sorted({r["cal_date"] for r in cal if r.get("cal_date")})
    if len(trade_days) < 260:
        log("⚠️ 交易日数据不足，保留旧缓存")
        return old or {}

    # 1) Tushare 近 3 日热点成分 + 领涨股 + 并购题材
    pool = core.build_candidate_pool(trade_days, topn=15, max_members=30, lookback_days=3)
    # 2) 近 20 日活跃板块名称（用于给富途板块指数订阅目标排序）
    hot_names = set()
    try:
        recent_idx = core.tushare_call(
            "dc_index", {"trade_date": trade_days[-1], "idx_type": "概念板块"},
            "name,pct_change,turnover",
        )
        hot_names = {r["name"] for r in recent_idx if r.get("name") and not core.is_pseudo_concept(r["name"])}
    except Exception:
        pass

    # 3) 全市场 265 日历史日线（紧凑 array('d')，按交易日历前向填充停牌日）
    dates = trade_days[-265:]
    date_idx = {d: i for i, d in enumerate(dates)}
    n_days = len(dates)
    bars = {}
    last_bar = {}
    fields = "ts_code,trade_date,open,high,low,close,vol"

    def _one_day(d):
        return d, core.tushare_call("daily", {"trade_date": d}, fields)

    def _apply_day(i, rows):
        """流式写入每日行情，避免把 265 天全市场 tuple 一次性堆在内存"""
        seen = set()
        for r in rows:
            c = r.get("ts_code")
            try:
                close = float(r.get("close") or 0)
                if close <= 0:
                    continue
                bar = array.array("d", (
                    float(r.get("open") or close), float(r.get("high") or close),
                    float(r.get("low") or close), close, float(r.get("vol") or 0),
                ))
            except (TypeError, ValueError):
                continue
            arr = bars.get(c)
            if arr is None:
                arr = array.array("d", [0.0]) * (n_days * 5)
                if i > 0:
                    arr[0:5 * i] = bar * i  # 上市前用首日价格占位，避免 0 值污染 KDJ
                bars[c] = arr
            arr[5 * i:5 * i + 5] = bar
            last_bar[c] = bar
            seen.add(c)
        for c, bar in last_bar.items():
            if c not in seen:  # 停牌日沿用最近有效价格，成交量置 0
                bars[c][5 * i:5 * i + 5] = array.array("d", (bar[0], bar[1], bar[2], bar[3], 0.0))

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=12) as ex:
        for d, rows in ex.map(_one_day, dates):
            _apply_day(date_idx[d], rows)

    compact = {"day": day, "last_trade_day": trade_days[-1], "dates": dates, "bars": bars}
    save_hist_compact(compact)
    schedule_hist_pack(compact)
    schedule_unlock_pack()
    reduction = sorted(core.get_reduction_codes(trade_days[-1], lookback_days=180))

    # 4) 富途活跃板块指数订阅目标（富途异常不阻断 Tushare 日线刷新）
    try:
        plates = fh.load_plate_list(CLIENT, _cache_path("futu_plates.json"))
        plate_targets = fh.pick_plate_targets(plates, limit=PLATE_TARGETS, hot_names=hot_names)
    except Exception as e:
        log(f"⚠️ 富途板块清单暂不可用: {str(e)[:100]}")
        plate_targets = (old or {}).get("plate_targets") or []

    # 5) 历史日线预筛观察池（双源融合的 Tushare 侧：仅保留满足 6 条件的股票，
    #    盘中用富途实时价做最终确认；不足时按 MACD 红柱长度补足）
    hc = {"dates": dates, "bars": bars}
    pre = core.screen_compact(hc, pool, set(reduction), check_reduction=True)
    watchlist = [x["code"] for x in pre]
    if len(watchlist) < STOCK_TARGETS:
        extras = []
        for c in pool:
            arr = bars.get(c)
            if not arr or len(arr) < 250 * 5:
                continue
            closes = list(arr[3:5 * len(arr) // 5:5])
            ok3, streak = core.condition3_macd(closes, 2)
            if ok3:
                extras.append((streak, c))
        extras.sort(reverse=True)
        for _, c in extras:
            if c not in watchlist:
                watchlist.append(c)
            if len(watchlist) >= STOCK_TARGETS * 2:
                break

    meta = {
        "day": day,
        "last_trade_day": trade_days[-1],
        "trade_days": trade_days[-5:],
        "reduction": reduction,
        "pool": {c: {"name": v["name"], "is_ma": v["is_ma"], "is_leader": v["is_leader"],
                     "hot_sectors": sorted(v["hot_sectors"])} for c, v in pool.items()},
        "plate_targets": plate_targets,
        "watchlist": watchlist[:STOCK_TARGETS * 2],
        "hot_sector_names": sorted(hot_names)[:100],
    }
    save_cache("daily_meta.json", meta)
    log(f"每日数据刷新完成: Tushare候选池 {len(pool)} / 全市场日线 {len(bars)} / 减持 {len(reduction)} / "
        f"预筛观察池 {len(meta['watchlist'])} / 富途活跃板块 {len(plate_targets)}")
    return meta


# ==================== 富途实时热点 + 实时龙头 ====================

def futu_ts_to_quote(quotes_futu):
    """富途代码报价 -> App 标准代码报价（支持 SH/SZ/BJ/HK/US，排除板块指数）"""
    return {fh.to_tushare(k): v for k, v in quotes_futu.items()
            if k.startswith(("SH.", "SZ.", "BJ.", "HK.", "US.")) and not k.split(".")[1].startswith("LIST")}


_LAST_STOCK_TARGETS = []
_LAST_STOCK_TARGETS_BY_MARKET = {}


def _all_plate_targets():
    """汇总三市场已缓存板块指数，避免因单市场刷新而退订其他市场板块"""
    out = []
    for mk in MARKETS:
        fmk = mp.get_profile(mk)["futu_market"]
        try:
            data = load_cache(f"futu_plate_targets_{fmk}.json") or []
            out.extend(data)
        except Exception:
            pass
    return list(dict.fromkeys(out))


def refresh_futu_hot(daily, hist_compact, held_codes, now_ts, market="A股"):
    """
    每 60 秒：指定市场富途板块指数实时涨幅 TOP15 + 板块内实时龙头股，
    按 rank_no 区间 upsert 到 Supabase live_hot_sectors（A股1-15/港股101-115/美股201-215）。
    返回 (sectors, stock_quotes_futu)。
    """
    global _LAST_STOCK_TARGETS
    prof = mp.get_profile(market)
    fmk = prof["futu_market"]
    plates = fh.load_plate_list(CLIENT, _cache_path(f"futu_plates_{fmk}.json"), market=fmk)
    plate_targets = (daily.get("plate_targets") if market == "A股" else None) or \
                    fh.pick_plate_targets(plates, PLATE_TARGETS_BY_MARKET.get(market, 30))
    # 严格按市场配额截断，避免三市场板块+个股合计超过富途 300 正股订阅额度
    plate_targets = list(plate_targets[:PLATE_TARGETS_BY_MARKET.get(market, 30)])
    save_cache(f"futu_plate_targets_{fmk}.json", plate_targets)
    all_plates = _all_plate_targets()

    # 第一步：三市场板块指数 + 上一轮个股订阅池一次性同步（避免触发 60 秒退订冷却）
    protected = {fh.to_futu(c) for c in held_codes}
    initial_targets = list(dict.fromkeys(all_plates + list(_LAST_STOCK_TARGETS) + list(protected)))
    CLIENT.sync_subscriptions(initial_targets, protected=protected)
    plate_quotes = CLIENT.quotes(plate_targets)
    top = fh.rank_hot_sectors(plate_quotes, plates, topn=15,
                              min_turnover=max(1e6, prof["min_turnover"] / 10.0))
    if not top:
        log(f"⚠️ {market}富途板块指数实时行情暂不可用，沿用上一份热点快照")
        return load_cache(f"live_hot_snapshot_{market}.json") or [], {}

    # 第二步：TOP15 板块成分股映射（本地缓存 1 天；港美股若不支持板块成分则容错为空）
    member_dir = _cache_path(f"plates_{fmk}")
    member_map = {}
    for sec in top:
        try:
            member_map[sec["plate_code"]] = fh.load_plate_members(CLIENT, member_dir, sec["plate_code"])
        except Exception:
            member_map[sec["plate_code"]] = {}

    # 用最近收盘涨幅预估每板块 top3 作为实时订阅候选（避免占用过多 300 额度）
    all_members = {}
    for sec in top:
        fmembers = member_map.get(sec["plate_code"], {})
        scored = []
        for fcode, name in fmembers.items():
            ts_code = fh.to_tushare(fcode)
            ohlc = _extract_ohlc(hist_compact, ts_code, today_str()) if hist_compact else None
            pct = 0.0
            if ohlc and len(ohlc[2]) >= 2:
                prev = ohlc[2][-2]
                if prev > 0:
                    pct = (ohlc[2][-1] / prev - 1) * 100
            scored.append((pct, fcode, name))
        scored.sort(reverse=True)
        for _, fcode, name in scored[:3]:
            all_members[fcode] = name

    # 第三步：个股订阅池 = 持仓 + TOP15 龙头候选 + 历史预筛观察池 / 港美股榜单活跃股
    watch = list(daily.get("watchlist") or [])
    if market != "A股":
        try:
            watch = [r["code"] for r in mdata.em_rank(market, "amount", limit=25)]
        except Exception:
            watch = []
    stock_targets = list(dict.fromkeys(
        [fh.to_futu(c) for c in held_codes]
        + list(all_members.keys())
        + [fh.to_futu(c) for c in watch]
    ))
    budget = max(20, STOCK_TARGETS_BY_MARKET.get(market, 25))
    stock_targets = stock_targets[:budget]
    CLIENT.sync_subscriptions(list(dict.fromkeys(all_plates + stock_targets)),
                              protected=protected)
    _LAST_STOCK_TARGETS = stock_targets
    stock_quotes_futu = CLIENT.quotes(stock_targets)
    enriched = fh.build_sector_leaders(top, member_map, stock_quotes_futu, per_sector=3)

    now_iso = datetime.now(BEIJING_TZ).isoformat()
    offset = prof["hot_rank_offset"]
    payload = []
    for rank, sec in enumerate(enriched, 1):
        payload.append({
            "rank_no": offset + rank,
            "plate_code": sec["plate_code"],
            "sector_name": sec["sector_name"],
            "kind": sec.get("kind", "概念"),
            "pct_change": sec["pct_change"],
            "turnover": sec["turnover"],
            "turnover_rate": sec["turnover_rate"],
            "leader_code": sec["leader_code"],
            "leader_name": sec["leader_name"],
            "leader_pct": sec["leader_pct"],
            "leader_price": sec["leader_price"],
            "top_members": sec["top_members"],
            "source": "futu_opend",
            "updated_at": now_iso,
        })
    # 内容指纹去重，避免无变化时每 60 秒重复写库
    fingerprint = json.dumps([{k: v for k, v in x.items() if k != "updated_at"} for x in payload],
                             ensure_ascii=False, sort_keys=True)
    last_fp = load_cache(f"live_hot_fp_{market}.json")
    if last_fp != fingerprint:
        try:
            sb_upsert("live_hot_sectors", payload, "rank_no")
            save_cache(f"live_hot_fp_{market}.json", fingerprint)
        except Exception as e:
            log(f"⚠️ 写入 {market} live_hot_sectors 失败（保留本地快照）: {str(e)[:140]}")
    save_cache(f"live_hot_snapshot_{market}.json", {"updated_at": now_iso, "sectors": payload})
    leaders = [f"{x['sector_name']}→{x['leader_name']}({x['leader_pct']:+.2f}%)"
               for x in payload if x["leader_code"]]
    log(f"{market}富途实时热点 TOP15 已刷新（订阅 {len(CLIENT.subs)}/{CLIENT.sub_limit}）: " + " | ".join(leaders[:6]))
    return payload, stock_quotes_futu


# ==================== 共享信号计算（按参数签名去重） ====================

def _sig_key(p):
    return (
        str(p.get("market", "A股")), bool(p.get("t_plus_1", True)),
        float(p.get("commission_rate", 0.00025)), float(p.get("stamp_tax_rate", 0.0005)),
        int(p.get("year_ma", 250)), int(p.get("half_ma", 120)),
        float(p.get("breakout_pct", 3.0)), int(p.get("min_streak", 3)),
        float(p.get("j_threshold", 80)), bool(p.get("check_reduction", True)),
        bool(p.get("check_unlock", True)), int(p.get("unlock_days", 30)),
        bool(p.get("strict_mode", True)), int(p.get("min_score", 5)),
        float(p.get("max_3day_gain", 7.0)), float(p.get("max_day_gain", 3.0)),
        bool(p.get("include_hot_sectors", True)), bool(p.get("include_leaders", True)),
        bool(p.get("include_ma", True)), int(p.get("resonance_min", 0)),
        bool(p.get("mainline_only", True)), bool(p.get("short_rules", True)),
        float(p.get("stop_loss_pct", 0.05)), float(p.get("take_profit_pct", 0.20)),
        float(p.get("sell_turnover_pct", 15.0)), float(p.get("sell_stall_pct", 3.0)),
        float(p.get("sell_j_high", 100.0)), float(p.get("sell_high_open_1_pct", 5.0)),
        float(p.get("sell_high_open_2_pct", 2.0)), bool(p.get("risk_off", True)),
        bool(p.get("no_chase_zt", True)), float(p.get("single_risk_pct", 3.0)),
    )


_GLOBAL_BARS_CACHE = {}
_GLOBAL_BARS_TS = 0


def _build_global_live_pool(market, hot_sectors, params):
    """港美股候选池：东财涨幅/成交额榜 + 富途实时热点板块成分与龙头"""
    out = {}
    try:
        for by in ("pct", "amount"):
            for r in mdata.em_rank(market, by, limit=60):
                out.setdefault(r["code"], {
                    "name": r["name"], "hot_sectors": set(),
                    "is_leader": False, "is_ma": False, "source": "eastmoney_live",
                })
    except Exception as e:
        log(f"⚠️ {market}东财榜单获取异常: {str(e)[:100]}")
    for sec in (hot_sectors or []):
        sname = str(sec.get("sector_name") or "")
        for m in (sec.get("top_members") or []):
            code = m.get("code")
            if not code:
                continue
            info = out.setdefault(code, {
                "name": m.get("name") or code, "hot_sectors": set(),
                "is_leader": False, "is_ma": False, "source": "futu_live",
            })
            info["hot_sectors"].add(sname)
            if code == sec.get("leader_code"):
                info["is_leader"] = True
        lc = sec.get("leader_code")
        if lc:
            info = out.setdefault(lc, {
                "name": sec.get("leader_name") or lc, "hot_sectors": set(),
                "is_leader": True, "is_ma": False, "source": "futu_live",
            })
            info["is_leader"] = True
            info["hot_sectors"].add(sname)
    # 只做主线龙头：限定富途实时热点成分/龙头与主线快照 10 大龙头
    if params.get("mainline_only", True):
        allowed = {str(sec.get("sector_name") or "") for sec in (hot_sectors or [])}
        allowed_codes = {str(sec.get("leader_code") or "") for sec in (hot_sectors or [])}
        for sec in (hot_sectors or []):
            for m in (sec.get("top_members") or []):
                if m.get("code"):
                    allowed_codes.add(str(m["code"]))
        out = {c: e for c, e in out.items()
               if (set(e.get("hot_sectors") or set()) & allowed)
               or c in allowed_codes or e.get("is_leader")}
    return out


def _screen_global_live(market, pool, quotes, params):
    """港美股 6 条件实时筛选（东财日线 + 富途实时报价拼当日 bar，无涨跌停口径）"""
    global _GLOBAL_BARS_CACHE, _GLOBAL_BARS_TS
    now = time.time()
    if not _GLOBAL_BARS_CACHE or now - _GLOBAL_BARS_TS > 300:
        _GLOBAL_BARS_CACHE = {}
        _GLOBAL_BARS_TS = now
    year_ma = int(params.get("year_ma", 250))
    half_ma = int(params.get("half_ma", 120))
    breakout = float(params.get("breakout_pct", 3.0)) / 100.0
    min_streak = int(params.get("min_streak", 3))
    j_th = float(params.get("j_threshold", 80))
    out = []
    for code, info in pool.items():
        q = quotes.get(code)
        if not q or q.get("close", 0) <= 0:
            continue
        bars = _GLOBAL_BARS_CACHE.get(code)
        if bars is None:
            bars = mdata.em_kline(code, days=max(year_ma + 20, 280))
            _GLOBAL_BARS_CACHE[code] = bars
        if len(bars) < year_ma:
            continue
        closes = [b["close"] for b in bars] + [q["close"]]
        highs = [b["high"] for b in bars] + [q["high"]]
        lows = [b["low"] for b in bars] + [q["low"]]
        ok1, ma_desc = core.condition1_ma_arr(closes, year_ma, half_ma, breakout)
        if not ok1:
            continue
        sc = core.score_candidate_arr(
            highs, lows, closes, None,
            min_streak=min_streak, j_threshold=j_th,
            max_3day_gain=float(params.get("max_3day_gain", 7.0)),
            max_day_gain=float(params.get("max_day_gain", 3.0)),
            year_ma=year_ma,
            macd_strict=bool(params.get("macd_strict", False)),
        )
        if not sc:
            continue
        # 盘中无量能项，满分 6 分，阈值按 6/8 同比折算
        if bool(params.get("strict_mode", True)):
            if not (sc["macd_ok"] and sc["j_ok"] and sc["gain_ok"]):
                continue
        elif sc["score"] < min(6, int(params.get("min_score", 5)) * 6.0 / 8.0):
            continue
        src = []
        if info.get("source") == "futu_live":
            src.append("富途实时热点")
        if info.get("hot_sectors"):
            src.append("热点:" + "/".join(sorted(info["hot_sectors"])[:2]))
        if info.get("is_leader"):
            src.append("龙头股")
        out.append({
            "code": code, "name": info.get("name") or code,
            "close": q["close"], "ma_desc": ma_desc,
            "macd_streak": sc["macd_streak"], "j": float(sc["j"]), "source": " · ".join(src),
            "gain_3d": sc["gain_3d"], "gain_day": sc["gain_day"], "unlock_clear": None,
            "score": sc["score"], "quality_score": sc["score"],
            "rating": sc["rating"], "grade": sc["grade"], "buy_type": sc["buy_type"],
            "is_leader": bool(info.get("is_leader")),
            "hot_sectors": bool(info.get("hot_sectors") or info.get("source") == "futu_live"),
        })
    core.apply_rating(out, strict_mode=bool(params.get("strict_mode", True)))
    return out


def build_live_pool(daily, hot_sectors, params):
    """双源融合候选池：A股 Tushare 日线 + 富途实时热点；港美股东财榜单 + 富途实时热点"""
    mk = str(params.get("market", "A股"))
    if mk != "A股":
        return _build_global_live_pool(mk, hot_sectors, params)
    raw = daily.get("pool", {})
    out = {}
    for code, info in raw.items():
        hot = set(info.get("hot_sectors") or [])
        is_leader = bool(info.get("is_leader"))
        is_ma = bool(info.get("is_ma"))
        ok = False
        if params.get("include_hot_sectors", True) and hot:
            ok = True
        if params.get("include_leaders", True) and is_leader:
            ok = True
        if params.get("include_ma", True) and is_ma:
            ok = True
        if ok:
            out[code] = {
                "name": info.get("name") or code,
                "hot_sectors": hot,
                "is_leader": is_leader,
                "is_ma": is_ma,
                "source": "tushare_daily",
            }
    for sec in (hot_sectors or []):
        sname = sec.get("sector_name") or ""
        for m in (sec.get("top_members") or []):
            code = m.get("code")
            if not code:
                continue
            info = out.setdefault(code, {
                "name": m.get("name") or code, "hot_sectors": set(),
                "is_leader": False, "is_ma": False, "source": "futu_live",
            })
            info["hot_sectors"].add(sname)
            if code == sec.get("leader_code"):
                info["is_leader"] = True
            info["source"] = "futu_live"
            if not (params.get("include_hot_sectors", True) or params.get("include_leaders", True)):
                out.pop(code, None)
    # 富途实时龙头即使不在 Tushare 池里也强制纳入
    for sec in (hot_sectors or []):
        code = sec.get("leader_code")
        if code and params.get("include_leaders", True):
            info = out.setdefault(code, {
                "name": sec.get("leader_name") or code, "hot_sectors": set(),
                "is_leader": True, "is_ma": False, "source": "futu_live",
            })
            info["is_leader"] = True
            info["hot_sectors"].add(sec.get("sector_name") or "")

    # 只做主线龙头：主线 + 热点板块 TOP10 + 10大龙头成分 + 富途实时热点成分与龙头
    if params.get("mainline_only", True):
        allowed = set(daily.get("mainline_names") or [])
        allowed |= set(daily.get("hot_sector_names") or [])
        allowed_codes = set(daily.get("leader_codes") or [])
        for sec in (hot_sectors or []):
            if sec.get("sector_name"):
                allowed.add(str(sec["sector_name"]))
            if sec.get("leader_code"):
                allowed_codes.add(str(sec["leader_code"]))
            for m in (sec.get("top_members") or []):
                if m.get("code"):
                    allowed_codes.add(str(m["code"]))
        out = {
            c: e for c, e in out.items()
            if (set(e.get("hot_sectors") or set()) & allowed)
            or c in allowed_codes or e.get("is_leader")
        }
    return out


def screen_live_compact(daily, pool, reduction, quotes, params, today):
    """用「历史截至上一交易日 + 富途今日实时 bar」计算 6 条件（按市场切换日线源）"""
    mk = str(params.get("market", "A股"))
    if mk != "A股":
        return _screen_global_live(mk, pool, quotes, params)
    hist = daily.get("hist_compact")
    if not hist:
        return []
    year_ma = int(params.get("year_ma", 250))
    sp = {
        "half_ma": int(params.get("half_ma", 120)),
        "breakout_near_pct": float(params.get("breakout_pct", 3.0)) / 100.0,
        "min_streak": int(params.get("min_streak", 3)),
        "j_threshold": float(params.get("j_threshold", 80)),
    }
    red_set = set(reduction) if params.get("check_reduction", True) else set()
    unlock_set = set()
    if params.get("check_unlock", True):
        unlock_set = core.get_unlock_codes(today, int(params.get("unlock_days", 30)))
        if unlock_set is None:
            log(f"⚠️ {today} 未来解禁数据未知，实时筛选停止（不将未知视为通过）")
            return []
    strict_mode = bool(params.get("strict_mode", True))
    min_score = int(params.get("min_score", 5))
    out = []
    for code, info in pool.items():
        if code in red_set or code in unlock_set:
            continue
        q = quotes.get(code)
        if not q:
            continue
        ohlc = _extract_ohlc(hist, code, today)
        if not ohlc:
            continue
        highs, lows, closes = ohlc
        highs.append(q["high"])
        lows.append(q["low"])
        closes.append(q["close"])
        ok1, ma_desc = core.condition1_ma_arr(closes, year_ma, sp["half_ma"], sp["breakout_near_pct"])
        if not ok1:
            continue
        sc = core.score_candidate_arr(
            highs, lows, closes, None,
            min_streak=sp["min_streak"], j_threshold=sp["j_threshold"],
            max_3day_gain=float(params.get("max_3day_gain", 7.0)),
            max_day_gain=float(params.get("max_day_gain", 3.0)),
            year_ma=year_ma,
            macd_strict=bool(params.get("macd_strict", False)),
        )
        if not sc:
            continue
        # 盘中量能尚未收盘，不参与 8 分量能项；满分 6 分，故阈值按 6/8 同比折算
        min_score_intraday = min(6, min_score * 6.0 / 8.0)
        if strict_mode:
            if not (sc["macd_ok"] and sc["j_ok"] and sc["gain_ok"]):
                continue
        elif sc["score"] < min_score_intraday:
            continue
        src = []
        if info.get("source") == "futu_live":
            src.append("富途实时热点")
        if info.get("hot_sectors"):
            src.append("热点:" + "/".join(sorted(info["hot_sectors"])[:2]))
        if info.get("is_ma"):
            src.append("并购题材")
        if info.get("is_leader"):
            src.append("龙头股")
        out.append({
            "code": code, "name": info.get("name") or code,
            "close": q["close"], "ma_desc": ma_desc,
            "macd_streak": sc["macd_streak"], "j": sc["j"], "source": " · ".join(src),
            "gain_3d": sc["gain_3d"], "gain_day": sc["gain_day"], "unlock_clear": True,
            "score": sc["score"], "quality_score": sc["score"],
            "rating": sc["rating"], "grade": sc["grade"], "buy_type": sc["buy_type"],
            "is_leader": bool(info.get("is_leader")),
            "hot_sectors": bool(info.get("hot_sectors") or info.get("source") == "futu_live"),
        })
    core.apply_rating(out, strict_mode=strict_mode)
    return out


# ==================== 批量账户执行（内存态，不逐用户写库） ====================

def _fee_buy(amount, p):
    return max(amount * float(p.get("commission_rate", 0.00025)), float(p.get("min_commission", 5.0)))


def _fee_sell(amount, p):
    # 港股双边印花税、A股卖出印花税、美股 0；沿用原 A 股既有口径兼容
    return _fee_buy(amount, p) + amount * float(p.get("stamp_tax_rate", 0.0005))


def scan_account_in_memory(acc, positions, daily, signals, quotes, today):
    """
    单个账户的内存态扫描：先止损止盈，再按共享实时信号买入。
    返回 (events, changes_dict)；不直接访问 Supabase，便于批量提交与异常隔离。
    """
    user_id = acc["user_id"]
    p = acc.get("params") or {}
    mk = str(p.get("market", "A股"))
    prof = mp.get_profile(mk)
    is_a = mk == "A股"
    lot = int(prof["lot_size"])
    cash = float(acc.get("cash", acc.get("start_cash", 50000)))
    slippage = float(p.get("slippage_pct", 0.001))
    stop_loss = float(p.get("stop_loss_pct", 0.05))
    take_profit = float(p.get("take_profit_pct", 0.20))
    max_hold = int(p.get("max_hold_days", 20))
    max_positions = max(1, int(p.get("max_positions", 5)))
    position_pct = min(1.0, max(0.05, float(p.get("position_pct", 0.20))))
    max_new = max(1, int(p.get("max_new_per_day", 2)))
    t_plus_1 = bool(p.get("t_plus_1", prof["t_plus_1"])) if is_a else False
    short_rules = bool(p.get("short_rules", True))
    ho1 = float(p.get("sell_high_open_1_pct", 5.0))
    ho2 = float(p.get("sell_high_open_2_pct", 2.0))
    hs_th = float(p.get("sell_turnover_pct", 15.0))
    stall_pct = float(p.get("sell_stall_pct", 3.0))
    j_hi = float(p.get("sell_j_high", 100.0))
    single_risk = float(p.get("single_risk_pct", 3.0))
    min_seal = float(p.get("buy_min_seal_ratio", 0.5)) / 100.0
    max_broken = int(p.get("buy_max_broken", 1))
    zt_map = daily.get("zt_map") or {}
    sent = daily.get("sentiment") or {}
    stage = str(sent.get("stage") or "")
    now_bj = datetime.now(BEIJING_TZ)
    buy_stamp = now_bj.strftime("%Y%m%d %H:%M:%S")
    sell_stamp = buy_stamp
    events = []
    del_positions = []
    ins_trades = []
    trade_updates = []
    ups_positions = []

    # 1) 持仓退出判断（高开分笔卖 > 止损 > 止盈 > 短线拥挤度/不涨停 > 到期）
    remain = []
    for pos in positions:
        code = pos["ts_code"]
        q = quotes.get(code)
        if not q:
            remain.append(pos)
            continue
        buy_price = float(pos["buy_price"])
        buy_date_full = str(pos["buy_date"])
        buy_date = buy_date_full[:8]
        held = (datetime.strptime(today, "%Y%m%d") - datetime.strptime(buy_date, "%Y%m%d")).days
        if t_plus_1 and buy_date >= today:
            remain.append(pos)
            continue
        stop_px = buy_price * (1 - stop_loss)
        target_px = buy_price * (1 + take_profit)
        reason, raw_px = None, None
        gap_pct = (float(q.get("open") or q["close"]) / buy_price - 1) * 100
        avg_px = (float(q.get("turnover") or 0) / float(q.get("vol") or 0)) if float(q.get("vol") or 0) > 0 else 0
        if short_rules and held >= 1:
            if now_bj.hour < 9 or (now_bj.hour == 9 and now_bj.minute < 35):
                if gap_pct >= ho1:
                    reason, raw_px = f"高开≥{ho1:.0f}%分两笔卖", q["open"]
            elif gap_pct >= ho1:
                reason, raw_px = f"高开≥{ho1:.0f}%分两笔卖", q["close"]
            elif ho2 <= gap_pct < ho1 and avg_px > 0 and q["close"] < avg_px:
                reason, raw_px = f"高开{ho2:.0f}%-{ho1:.0f}%站不稳分时均价线", q["close"]
        if reason is None and q["low"] <= stop_px:
            reason, raw_px = "止损", min(q["open"], stop_px)
        elif reason is None and q["high"] >= target_px:
            reason, raw_px = "止盈", max(q["open"], target_px)
        elif reason is None and short_rules:
            # 短线卖出规则（预设可输入，与用户选股/历史回溯一致）
            z = zt_map.get(code) or {}
            q_pct = float(q.get("pct_change") or 0)
            hs = float(q.get("volume_ratio") or 0) if mk == "美股" else float(q.get("turnover_rate") or z.get("hs") or 0)
            if hs > hs_th and q_pct < stall_pct:
                label = (f"放量滞涨(量比>{hs_th:.0f}倍涨幅<{stall_pct:.0f}%)" if mk == "美股"
                         else f"高位滞涨(换手>{hs_th:.0f}%涨幅<{stall_pct:.0f}%)")
                reason, raw_px = label, q["close"]
            elif is_a and held >= 1 and q["close"] > buy_price and q_pct < 9.5:
                reason, raw_px = "次日不涨停", q["close"]
            else:
                try:
                    if is_a:
                        ohlc = _extract_ohlc(daily.get("hist_compact") or {}, code, today)
                    else:
                        bars = _GLOBAL_BARS_CACHE.get(code) or mdata.em_kline(code, 120)
                        _GLOBAL_BARS_CACHE[code] = bars
                        ohlc = ([b["high"] for b in bars], [b["low"] for b in bars],
                                [b["close"] for b in bars]) if bars else None
                    if ohlc:
                        hi_arr, lo_arr, cl_arr = ohlc
                        hi_arr.append(q["high"]); lo_arr.append(q["low"]); cl_arr.append(q["close"])
                        js = core.kdj_j_arr(hi_arr, lo_arr, cl_arr, 9)
                        if len(js) >= 2 and js[-2] > j_hi and js[-1] < js[-2]:
                            reason, raw_px = f"J高位回落(>{j_hi:.0f})", q["close"]
                except Exception:
                    pass
        if reason is None and held >= max_hold:
            reason, raw_px = "到期", q["close"]
        if reason is None:
            remain.append(pos)
            continue
        sell_px = raw_px * (1 - slippage)
        # 报价异常熔断：卖出价偏离买入价超过 3 倍/低于 0.3 倍视为脏报价，不成交、不入账
        if not (buy_price * 0.3 <= sell_px <= buy_price * 3.0):
            events.append(f"⚠️ 跳过 {code} 异常报价 @{sell_px:.2f}（买入价 {buy_price:.2f}）")
            remain.append(pos)
            continue
        shares = int(pos["shares"])
        amount = sell_px * shares
        fee = _fee_sell(amount, p)
        cash += amount - fee
        buy_fee = float(pos.get("buy_fee") or 0)
        pnl = (sell_px - buy_price) * shares - fee - buy_fee
        pnl_pct = pnl / (buy_price * shares + buy_fee) * 100
        del_positions.append((user_id, code))
        trade_updates.append({
            "user_id": user_id, "ts_code": code, "buy_date": buy_date_full,
            "sell_date": sell_stamp, "sell_price": round(sell_px, 3),
            "pnl": round(pnl, 2), "pnl_pct": round(pnl_pct, 2),
            "hold_days": held, "reason": "卖出:" + reason,
        })
        events.append(f"卖出 {code} {reason} @{sell_px:.2f} 盈亏{pnl:+.2f}")
    positions = remain

    # 2) 共享实时信号买入（每 BUY_SCAN_INTERVAL 秒一次，避免频繁换手）
    #    短线纪律：退潮期不开新仓；主线不集中/试仓档位单票仓位上限减半；单笔风险 ≤ 总资金3%
    last_buy = float(p.get("_last_buy_ts") or 0)
    risk_off = bool(p.get("risk_off", True)) and (
        ("退潮" in stage) or ("避险" in stage) or
        (is_a and sent.get("prev_premium") is not None and sent["prev_premium"] < 0)
    )
    if not risk_off and time.time() - last_buy >= BUY_SCAN_INTERVAL and len(positions) < max_positions:
        # 本轮已卖出的标的当日不再买回，避免「高位滞涨卖出又立刻接回」
        held_codes = {x["ts_code"] for x in positions} | {code for _, code in del_positions}
        equity = cash + sum(
            quotes.get(x["ts_code"], {}).get("close", float(x["buy_price"])) * int(x["shares"])
            for x in positions
        )
        pos_cap = position_pct * (0.5 if ("下沿" in stage or "试仓" in str(sent.get("position_band", ""))) else 1.0)
        risk_cap = equity * single_risk / 100.0 / max(stop_loss, 0.01)
        slots = min(max_new, max_positions - len(positions))
        bought = 0
        for sig in signals:
            if bought >= slots:
                break
            code = sig["code"]
            if code in held_codes:
                continue
            if short_rules and is_a:
                z = zt_map.get(code) or {}
                if z:
                    # 打板盘口过滤（阈值可输入）：炸板≤max_broken、封单/流通≥min_seal、换手5%–35%
                    if int(z.get("zbc") or 0) > max_broken:
                        continue
                    ltsz = float(z.get("ltsz") or 0)
                    if ltsz > 0 and float(z.get("fund") or 0) / ltsz < min_seal:
                        continue
                    hs = float(z.get("hs") or 0)
                    if hs and not (5 <= hs <= 35):
                        continue
                q = quotes.get(code) or {}
                q_pct = float(q.get("pct_change") or 0)
                if p.get("no_chase_zt", True) and q_pct >= 9.5:
                    continue  # 已封涨停，不追排板，避免不可成交假设
            buy_px = sig["close"] * (1 + slippage)
            alloc = min(cash / max(1, slots - bought), equity * pos_cap, risk_cap)
            comm_rate = float(p.get("commission_rate", prof["commission_rate"]))
            shares = int(alloc / (buy_px * (1 + comm_rate)) // lot) * lot
            if shares < lot:
                continue
            amount = buy_px * shares
            fee = _fee_buy(amount, p)
            if amount + fee > cash:
                shares = max(0, int((cash - fee) / buy_px // lot) * lot)
                if shares < lot:
                    continue
                amount = buy_px * shares
                fee = _fee_buy(amount, p)
            cash -= amount + fee
            ups_positions.append({
                "user_id": user_id, "ts_code": code, "name": sig["name"],
                "shares": shares, "buy_price": round(buy_px, 3), "buy_fee": round(fee, 2),
                "buy_date": buy_stamp, "source": sig["source"],
            })
            # 买入也写入自动成交记录，sell_date 留空表示持仓中；卖出时回填同一行
            ins_trades.append({
                "user_id": user_id, "buy_date": buy_stamp, "sell_date": "",
                "ts_code": code, "name": sig["name"], "shares": shares,
                "buy_price": round(buy_px, 3), "sell_price": 0,
                "pnl": 0, "pnl_pct": 0, "hold_days": 0,
                "reason": "买入:" + sig["source"],
            })
            positions.append({"ts_code": code, "buy_price": buy_px, "shares": shares})
            events.append(f"买入 {code} {sig['name']} {shares}股 @{buy_px:.2f} ({sig['source']})")
            bought += 1
        if bought:
            p = dict(p)
            p["_last_buy_ts"] = time.time()

    # 3) 生成账户与净值变更（待批量提交）
    equity = cash + sum(
        quotes.get(x["ts_code"], {}).get("close", float(x["buy_price"])) * int(x["shares"])
        for x in positions
    )
    now_iso = datetime.now(BEIJING_TZ).isoformat()
    changes = {
        "accounts": [{
            "user_id": user_id, "cash": round(cash, 2), "params": p,
            "last_scan_at": now_iso, "updated_at": now_iso,
        }],
        "equity": [{
            "user_id": user_id, "trade_date": today, "equity": round(equity, 2),
            "cash": round(cash, 2), "positions": len(positions),
        }],
        "trades": ins_trades,
        "trade_updates": trade_updates,
        "positions_upsert": ups_positions,
        "positions_delete": del_positions,
    }
    return events, changes


def flush_batch(changes):
    """批量提交所有用户变更：先删除已卖持仓并校验，再写成交/新持仓，最后才提交现金与净值。
    防止「现金已入账、持仓删除失败」导致下一轮重复卖出同一持仓、资金凭空放大。
    """
    # 1) 先删已卖出持仓并校验删除条数；任何不完整都阻断现金入账
    by_user = {}
    for uid, code in changes["positions_delete"]:
        by_user.setdefault(uid, []).append(code)
    for uid, codes in by_user.items():
        # PostgREST eq. 过滤值不能带引号（带引号会按字面量匹配导致 0 行）；in.(...) 内才用引号
        u = urllib.parse.quote(str(uid), safe="")
        c = urllib.parse.quote(",".join(f'"{x}"' for x in codes))
        deleted = sb_request("DELETE", f"sim_positions?user_id=eq.{u}&ts_code=in.({c})",
                             prefer="return=representation")
        if isinstance(deleted, list) and len(deleted) < len(set(codes)):
            raise RuntimeError(f"持仓删除不完整 {str(uid)[:8]}: 预期 {len(set(codes))} 实际 {len(deleted)}，已阻断现金入账")

    # 2) 买入成交记录与卖出回填
    if changes["trades"]:
        sb_insert("sim_trades", changes["trades"])
    for u in (changes.get("trade_updates") or []):
        uid_q = urllib.parse.quote(str(u["user_id"]), safe="")
        code_q = urllib.parse.quote(str(u["ts_code"]), safe="")
        bd_q = urllib.parse.quote(str(u["buy_date"]), safe="")
        patch = {k: v for k, v in u.items() if k not in ("user_id", "ts_code", "buy_date")}
        try:
            patched = sb_request(
                "PATCH",
                f"sim_trades?user_id=eq.{uid_q}&ts_code=eq.{code_q}&buy_date=eq.{bd_q}&sell_date=eq.",
                patch, prefer="return=representation",
            )
            if not patched:
                sb_insert("sim_trades", [{
                    "user_id": u["user_id"], "buy_date": u["buy_date"], "sell_date": u["sell_date"],
                    "ts_code": u["ts_code"], "name": "", "shares": 0,
                    "buy_price": 0, **patch,
                }])
        except Exception as e:
            log(f"⚠️ 成交记录回填失败: {str(e)[:120]}")
    if changes["positions_upsert"]:
        sb_upsert("sim_positions", changes["positions_upsert"], "user_id,ts_code")

    # 3) 上述全部成功后，最后写现金与净值
    sb_upsert("sim_accounts", changes["accounts"], "user_id")
    sb_upsert("sim_equity", changes["equity"], "user_id,trade_date")


def fetch_all_active_positions(user_ids):
    """批量读取启用账户的持仓（每批 150 个 user_id，避免 URL 过长）"""
    out = {}
    for i in range(0, len(user_ids), 150):
        batch = user_ids[i:i + 150]
        u = urllib.parse.quote(",".join(f'"{x}"' for x in batch))
        for row in sb_get(f"sim_positions?select=user_id,ts_code,name,shares,buy_price,buy_fee,buy_date,source&user_id=in.({u})"):
            out.setdefault(row["user_id"], []).append(row)
    return out


# ==================== 主循环 ====================

def _em_fallback_quotes(market):
    """港美股富途报价暂不可用时的东财延时行情兜底（统一引擎报价结构）"""
    try:
        qs = mdata.em_quotes([r["code"] for r in mdata.em_rank(market, "amount", limit=60)])
    except Exception:
        return {}
    return {
        code: {
            "name": q["name"], "open": q["open"] or q["close"], "high": q["high"] or q["close"],
            "low": q["low"] or q["close"], "close": q["close"], "prev_close": q["prev_close"],
            "vol": q["vol"], "turnover": q["amount"], "turnover_rate": q["turnover_rate"],
            "pct_change": q["pct"], "volume_ratio": q["volume_ratio"],
        }
        for code, q in qs.items() if q.get("close", 0) > 0
    }


def main():
    global REST_CALLS
    if not SUPABASE_URL or not SUPABASE_KEY:
        log("❌ 缺少 SUPABASE_URL / SUPABASE_SECRET_KEY")
        return 1
    if not os.environ.get("TUSHARE_TOKEN"):
        log("❌ 缺少 TUSHARE_TOKEN")
        return 1

    try:
        CLIENT.ensure()
        CLIENT.sync_subscriptions(["SH.600519", "HK.00700", "US.AAPL"])
        q_all = CLIENT.quotes(["SH.600519", "HK.00700", "US.AAPL"])
        log("富途 OpenD 三市场自检: " + " | ".join(
            f"{k} {'✅' + str(q_all[k]['close']) if k in q_all else '⚠️暂无'}"
            for k in ("SH.600519", "HK.00700", "US.AAPL")
        ))
    except Exception as e:
        log(f"⚠️ 富途连接异常（引擎仍启动，待恢复）: {str(e)[:120]}")
        CLIENT.close()

    hist_compact = load_hist_compact()
    try:
        daily = refresh_daily_data(force=False, hist_compact=hist_compact)
    except Exception as e:
        log(f"⚠️ 首次每日刷新失败（进入主循环重试）: {str(e)[:140]}")
        daily = {}
    daily["hist_compact"] = hist_compact or load_hist_compact()
    # 若当日 hist_pack 尚未生成/上传（如首次部署或上传失败），启动后后台补传
    try:
        _hc = daily.get("hist_compact")
        if _hc:
            _hc.setdefault("day", daily.get("day"))
            _hc.setdefault("last_trade_day", daily.get("last_trade_day"))
            schedule_hist_pack(_hc)
    except Exception as e:
        log(f"⚠️ hist_pack 定时任务启动失败（不影响引擎）: {str(e)[:120]}")
    try:
        schedule_unlock_pack()
    except Exception as e:
        log(f"⚠️ unlock_pack 定时任务启动失败（不影响引擎）: {str(e)[:120]}")
    daily_by_market = {mk: (daily if mk == "A股" else {}) for mk in MARKETS}
    log("常驻三市场实时模拟盘引擎已启动（A股/港股/美股 · 富途实时热点 + 主线四层共振 + 短线买卖规则 + 准时微信推送）")

    last_daily_day = daily.get("day")
    last_hot_ts = {mk: 0 for mk in MARKETS}
    last_mainline_ts = {mk: 0 for mk in MARKETS}
    last_push_slot = None
    last_preset_refresh = 0.0
    last_hot_by_market = {
        mk: (load_cache("live_hot_snapshot.json") if mk == "A股" else load_cache(f"live_hot_snapshot_{mk}.json")) or []
        for mk in MARKETS
    }

    while True:
        t0 = time.monotonic()
        REST_CALLS = 0
        try:
            now = datetime.now(BEIJING_TZ)
            today = now.strftime("%Y%m%d")

            # 三市场系统预设每 5 分钟刷新一次：达标升级后，基线账户在下一轮扫描自动跟随
            if time.time() - last_preset_refresh >= 300:
                try:
                    preset_store.clear_cache()
                    active = globals().setdefault("_active_preset_versions", {})
                    for _mk in MARKETS:
                        _preset = preset_store.load_current_preset(SUPABASE_URL, SUPABASE_KEY, market=_mk)
                        if _preset.get("version") != active.get(_mk):
                            active[_mk] = _preset.get("version")
                            log(f"{_mk} 系统预设已刷新：{_preset.get('version')}（{_preset.get('generated_at')}）")
                    last_preset_refresh = time.time()
                except Exception as e:
                    last_preset_refresh = time.time()
                    log(f"⚠️ 系统预设刷新失败，沿用上次配置: {str(e)[:120]}")

            # 微信准时推送：覆盖 08:30~18:00 共 9 个时段，靠 wechat_push_log 防重复
            last_push_slot = wd.tick(last_push_slot)

            # 市场主线刷新：A股四层共振 + 港美股资金催化主线，分别写入 live_mainline id 1/2/3
            for mk in MARKETS:
                ml_interval = 300 if is_trading_now(mk) else 1800
                if time.time() - last_mainline_ts[mk] < ml_interval:
                    continue
                try:
                    if mk == "A股":
                        ml = mc.analyze()
                    else:
                        ml = mc.analyze_market(mk, hot_sectors=last_hot_by_market[mk])
                    wd.save_mainline(ml, market=mk)
                    d = daily_by_market[mk]
                    d["sentiment"] = ml.get("sentiment") or {}
                    d["mainline_names"] = ml.get("mainline_names") or []
                    d["hot_sector_names"] = [str(s.get("name") or s.get("sector_name") or "")
                                             for s in (ml.get("hot_sectors") or [])[:10]]
                    d["leader_codes"] = [str(r.get("code") or "") for r in (ml.get("top10_leaders") or [])]
                    d["zt_map"] = ml.get("zt_map") or {}
                    last_mainline_ts[mk] = time.time()
                    log(f"{mk}主线已刷新: {ml.get('verdict')} | {ml['sentiment']['stage']} | 仓位 {ml['sentiment']['position_band']}")
                except Exception as e:
                    log(f"⚠️ {mk}主线刷新异常: {str(e)[:140]}")
                    last_mainline_ts[mk] = time.time()

            if daily.get("day") != today or last_daily_day != today:
                daily = refresh_daily_data(force=True)
                daily["hist_compact"] = load_hist_compact()
                daily_by_market["A股"] = daily
                last_daily_day = daily.get("day")

            trading_any = any(is_trading_now(mk) for mk in MARKETS)
            accounts = sb_get("sim_accounts?enabled=eq.true") if trading_any else []
            pos_map = fetch_all_active_positions([a["user_id"] for a in accounts]) if accounts else {}
            held_by_market = {mk: set() for mk in MARKETS}
            for rows in pos_map.values():
                for r in rows:
                    code = r.get("ts_code") or ""
                    if code:
                        held_by_market[mp.market_of_code(code)].add(code)

            quotes_futu_by_market = {mk: {} for mk in MARKETS}
            for mk in MARKETS:
                trading = is_trading_now(mk)
                hot_interval = HOT_REFRESH_INTERVAL if trading else HOT_REFRESH_IDLE_INTERVAL
                if time.time() - last_hot_ts[mk] >= hot_interval:
                    try:
                        last_hot_by_market[mk], quotes_futu_by_market[mk] = refresh_futu_hot(
                            daily_by_market[mk], daily.get("hist_compact"), held_by_market[mk], t0, market=mk)
                        last_hot_ts[mk] = time.time()
                    except Exception as e:
                        log(f"⚠️ {mk}富途热点刷新异常: {str(e)[:140]}")
                        CLIENT.close()
                        last_hot_ts[mk] = time.time()
                elif trading:
                    try:
                        quotes_futu_by_market[mk] = CLIENT.quotes(sorted(CLIENT.subs))
                    except Exception:
                        CLIENT.close()

            if not trading_any or not accounts:
                time.sleep(SCAN_INTERVAL)
                continue

            # 按市场分别准备报价与信号（共享信号按参数签名去重）
            quotes_by_market = {}
            sig_cache_by_market = {mk: {} for mk in MARKETS}
            for mk in MARKETS:
                if not is_trading_now(mk):
                    continue
                q = futu_ts_to_quote(quotes_futu_by_market[mk])
                if mk != "A股":
                    q.update(_em_fallback_quotes(mk))
                quotes_by_market[mk] = q

            changes = {
                "accounts": [], "equity": [], "trades": [], "trade_updates": [],
                "positions_upsert": [], "positions_delete": [],
            }
            buy_count, sell_count = 0, 0
            for acc in accounts:
                p = acc.get("params") or {}
                mk = str(p.get("market", "A股"))
                if mk not in MARKETS or not is_trading_now(mk):
                    continue
                # 基线账户自动跟随当前系统预设；个人 optimized/custom/original 方案保持不变
                p = preset_store.resolve_strategy_params(
                    p, mk, SUPABASE_URL, SUPABASE_KEY, base=preset_store.baseline_params(mk),
                )
                # 资金异常熔断：现金超过起始资金 5 倍视为账本异常，暂停自动交易等待人工核查
                acc_cash = float(acc.get("cash") or acc.get("start_cash") or 50000)
                acc_start = float(acc.get("start_cash") or 50000)
                if acc_cash > acc_start * 5:
                    log(f"⚠️ 用户 {str(acc['user_id'])[:8]} ({mk}) 现金异常 {acc_cash:.2f} > 起始 {acc_start:.2f}×5，暂停自动交易待核查")
                    continue
                quotes_ts = quotes_by_market.get(mk) or {}
                if not quotes_ts:
                    continue
                try:
                    key = (mk, _sig_key(p))
                    cache = sig_cache_by_market[mk]
                    if key not in cache:
                        pool = build_live_pool(daily_by_market[mk], last_hot_by_market[mk], p)
                        cache[key] = screen_live_compact(
                            daily_by_market[mk], pool,
                            (daily_by_market["A股"].get("reduction") if mk == "A股" else []) or [],
                            quotes_ts, p, today)
                    events, ch = scan_account_in_memory(
                        acc, [r for r in pos_map.get(acc["user_id"], [])
                              if mp.market_of_code(r.get("ts_code", "")) == mk],
                        daily_by_market[mk], cache[key], quotes_ts, today)
                    for k in changes:
                        changes[k].extend(ch[k])
                    buy_count += len(ch["positions_upsert"])
                    sell_count += len(ch["trade_updates"])
                    for e in events:
                        log(f"[{mk}][{acc['user_id'][:8]}] {e}")
                except Exception as e:
                    log(f"⚠️ 用户 {str(acc.get('user_id'))[:8]} ({mk}) 扫描异常（已隔离）: {str(e)[:160]}")

            if changes["accounts"]:
                flush_batch(changes)
            log(f"扫描完成: 启用用户 {len(accounts)} | 订阅 {len(CLIENT.subs)} | "
                f"信号 {sum(len(v) for c in sig_cache_by_market.values() for v in c.values())} | "
                f"买 {buy_count} 卖 {sell_count} | REST {REST_CALLS} 次 | 耗时 {time.monotonic() - t0:.1f}s")
            time.sleep(max(1, SCAN_INTERVAL - (time.monotonic() - t0)))
        except KeyboardInterrupt:
            log("引擎退出")
            CLIENT.close()
            return 0
        except Exception as e:
            log(f"⚠️ 主循环异常: {str(e)[:160]}，15秒后重试")
            time.sleep(15)


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:
        log(f"❌ 引擎致命异常: {str(e)[:200]}")
        rc = 1
    finally:
        CLIENT.close()
    # futu SDK 存在非守护线程，强制退出以保证 systemd 正常重启
    os._exit(int(rc or 0))
