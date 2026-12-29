#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""A 股系统预设滚动优化器（月度评估 / 季度评审 / 版本化更新）

流程：
  1. 读取当前系统预设（云端 preset_current.json，缺失则种入 baseline-v1）；
  2. 用最近 180 个交易日（训练 120 / 验证 60）做 4 组参数坐标下降；
  3. 额外做 120/180/240 日多窗口、0.2%/0.3%/0.5% 滑点、参数邻域、单笔贡献检验；
  4. 每月都写评估报告；只有季度月、且本月与上月连续通过、冷却期满，才升级预设；
  5. 当前预设与每个历史版本完整保存在 Supabase Storage，个人 optimized/custom 方案不受影响。

用法：
  python scripts/rolling_optimizer.py                 # 自动判断是否季度月
  python scripts/rolling_optimizer.py --rebuild       # 强制重建数据缓存
  python scripts/rolling_optimizer.py --dry-run       # 只评估，不上传、不升级
  python scripts/rolling_optimizer.py --month 202612  # 指定评估月份（数据仍截至最新交易日）
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import signal_core as core  # noqa: E402
import sim_trader as st  # noqa: E402
import param_optimizer as po  # noqa: E402
import preset_store as ps  # noqa: E402

BEIJING = timezone(timedelta(hours=8))
CACHE_DIR = os.environ.get("SIM_CACHE_DIR", os.path.join(ROOT, ".opt_cache"))
DATA_CACHE = os.path.join(CACHE_DIR, "rolling_data.pkl")
REPORT_LOCAL_DIR = os.path.join(CACHE_DIR, "preset_reports")
HISTORY_LOCAL_DIR = os.path.join(CACHE_DIR, "preset_history")
CURRENT_LOCAL = os.path.join(CACHE_DIR, "preset_current.json")

LOOKBACK_DAYS = 180
TRAIN_DAYS = 120
TEST_DAYS = 60
HIST_DAYS = 550
MULTI_WINDOWS = (120, 180, 240)
MIN_TRAIN_TRADES = 20
MIN_TEST_TRADES = 15
MIN_OOS_EDGE = 2.0             # 0.2% 滑点后至少领先基线 2 个百分点
MAX_TEST_DD = 5.0
COOLDOWN_TRADE_DAYS = 90
MAX_CHANGED_GROUPS = 2

GROUPS = [
    ("j_threshold", "KDJ J 上限", [60, 65, 70, 75, 80, 85, 90]),
    ("sell_high_open", "高开卖出阈值(ho1,ho2)",
     [(3, 1), (3, 2), (4, 1), (4, 2), (4, 3), (5, 1), (5, 2), (5, 3), (5, 4),
      (6, 2), (6, 3), (6, 4), (7, 3), (7, 4)]),
    ("breakout_pct", "面临突破阈值%", [0.5, 1.0, 2.0, 3.0, 4.0, 5.0]),
    ("gain_pair", "前3日上限×当日上限", [(5, 2), (5, 3), (7, 2), (7, 3), (7, 4), (9, 3), (9, 4)]),
]


def log(msg):
    print(f"[{datetime.now(BEIJING).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_keys():
    keys = {}
    for p in (os.path.join(os.path.dirname(ROOT), "APP", "Secret.txt"), os.path.join(ROOT, "Secret.txt")):
        if not os.path.exists(p):
            continue
        for line in open(p, encoding="utf-8", errors="ignore"):
            s = line.strip()
            if "=" in s and not s.startswith("#"):
                k, v = s.split("=", 1)
                keys[k.strip()] = v.strip().strip('"').strip("'")
        if keys:
            break
    for k in ("TUSHARE_TOKEN", "SUPABASE_URL", "SUPABASE_STOCK_URL", "SUPABASE_SECRET_KEY", "SUPABASE_STOCK_SECRET_KEY"):
        if os.environ.get(k):
            keys[k] = os.environ[k]
    keys["SUPABASE_URL"] = keys.get("SUPABASE_URL") or keys.get("SUPABASE_STOCK_URL") or ""
    keys["SUPABASE_SECRET_KEY"] = keys.get("SUPABASE_SECRET_KEY") or keys.get("SUPABASE_STOCK_SECRET_KEY") or ""
    # param_optimizer._mainline_scope 兼容旧变量名；ECS 的 .env 使用 SUPABASE_URL / SUPABASE_SECRET_KEY
    keys["SUPABASE_STOCK_URL"] = keys["SUPABASE_URL"]
    keys["SUPABASE_STOCK_SECRET_KEY"] = keys["SUPABASE_SECRET_KEY"]
    return keys


def sb_url_key(keys):
    return keys["SUPABASE_URL"].rstrip("/"), keys["SUPABASE_SECRET_KEY"]


def _month_range(start_ym, end_ym):
    y, m = int(start_ym[:4]), int(start_ym[4:6])
    ey, em = int(end_ym[:4]), int(end_ym[4:6])
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y}{m:02d}")
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return out


def _next_month_ym(ym):
    y, m = int(ym[:4]), int(ym[4:6])
    m += 1
    if m > 12:
        m, y = 1, y + 1
    return f"{y}{m:02d}"


def build_data(keys, cache_path=DATA_CACHE, rebuild=False):
    """构建最近 180 日回测数据；日线按股票拉取，避免逐日全市场请求。"""
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    core.set_token(keys["TUSHARE_TOKEN"])
    end = datetime.now(BEIJING).strftime("%Y%m%d")
    rows = core.tushare_call("trade_cal", {"exchange": "SSE", "start_date": "20230101",
                                           "end_date": end, "is_open": "1"}, "cal_date")
    trade_days = sorted({r["cal_date"] for r in rows if r.get("cal_date")})
    if len(trade_days) < HIST_DAYS + 10:
        raise RuntimeError(f"交易日不足：{len(trade_days)}")
    keys["_latest_day"] = trade_days[-1]
    if not rebuild and os.path.exists(cache_path):
        try:
            data = pickle.load(open(cache_path, "rb"))
            if data.get("latest_day") == keys["_latest_day"]:
                core.install_unlock_pack(data.get("unlock_pack") or {})
                log(f"使用数据缓存 {cache_path}（{data.get('latest_day')}）")
                return data
        except Exception:
            pass
    sim_dates = trade_days[-LOOKBACK_DAYS:]

    log(f"构建候选池（最近 3 日热点 + 主线快照）…")
    pool = core.build_candidate_pool(
        trade_days, topn=15, max_members=30, lookback_days=3,
        include_hot_sectors=True, include_leaders=True, include_ma=True,
        resonance_min=0, logger=lambda m: None,
    )
    allowed, codes, mainline = po._mainline_scope(keys)
    pool = {c: e for c, e in pool.items()
            if (set(e.get("hot_sectors") or set()) & allowed) or c in codes or e.get("is_leader")}
    if not pool:
        raise RuntimeError("候选池为空")
    log(f"候选池 {len(pool)} 只；主线范围 {len(allowed)} 个板块")

    # 按股票拉长历史（最多 550 根），70 只左右并发 8
    hist_start = trade_days[-HIST_DAYS]
    fields = "ts_code,trade_date,open,high,low,close,vol"

    def _one(code):
        try:
            rs = core.tushare_call("daily", {"ts_code": code, "start_date": hist_start,
                                             "end_date": trade_days[-1]}, fields)
        except Exception as e:
            log(f"日线失败 {code}: {str(e)[:80]}")
            return code, []
        bars = []
        for r in rs:
            try:
                bar = {"date": str(r["trade_date"]), "open": float(r["open"]), "high": float(r["high"]),
                       "low": float(r["low"]), "close": float(r["close"]), "vol": float(r.get("vol") or 0)}
                if bar["close"] > 0 and bar["open"] > 0:
                    bars.append(bar)
            except Exception:
                continue
        bars.sort(key=lambda b: b["date"])
        return code, bars

    t0 = time.time()
    hist = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for code, bars in ex.map(_one, list(pool.keys())):
            if bars:
                hist[code] = bars
    if not hist:
        raise RuntimeError("日线数据获取失败")
    log(f"日线 {len(hist)} 只，{min(len(v) for v in hist.values())}~{max(len(v) for v in hist.values())} 根，"
        f"耗时 {time.time()-t0:.1f}s")

    reduction = core.get_reduction_codes(trade_days[-1], lookback_days=30, logger=lambda m: None)

    # 解禁覆盖 240 日多窗口 + 未来 1 个月
    months = _month_range(trade_days[-max(MULTI_WINDOWS)][:6], _next_month_ym(trade_days[-1][:6]))
    missing = [ym for ym in months if (ym, core.TOKEN) not in core._UNLOCK_MONTH_CACHE]
    log(f"加载解禁月份 {len(missing)} 个…")
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=5) as ex:
        list(ex.map(lambda ym: core._load_unlock_month(ym, logger=lambda *a: None), missing))
    unpack = core.build_unlock_pack(months, logger=lambda *a: None)
    bad = [ym for ym in months if not core._UNLOCK_MONTH_CACHE.get((ym, core.TOKEN), (0, False))[1]]
    if bad:
        raise RuntimeError("解禁数据加载失败: " + ",".join(bad))
    log(f"解禁 {len(unpack)} 天，耗时 {time.time()-t0:.1f}s")

    data = {"trade_days": trade_days, "sim_dates": sim_dates, "pool": pool, "hist": hist,
            "reduction": reduction, "unlock_pack": unpack, "latest_day": trade_days[-1],
            "mainline": {"verdict": mainline.get("verdict"), "mainline": mainline.get("mainline")},
            "built_at": datetime.now(BEIJING).isoformat(timespec="seconds")}
    tmp = cache_path + ".tmp"
    pickle.dump(data, open(tmp, "wb"))
    os.replace(tmp, cache_path)
    return data


def params_to_bases(preset):
    """把当前预设映射为 param_optimizer 的 BASE_SCREEN / BASE_SIM。"""
    p = dict(preset.get("params") or ps.BASELINE_PARAMS)
    screen = dict(po.BASE_SCREEN)
    for k in ("year_ma", "half_ma", "min_streak", "j_threshold", "check_reduction", "check_unlock",
              "unlock_days", "max_3day_gain", "max_day_gain", "strict_mode", "min_score", "macd_strict"):
        if k in p:
            screen[k] = p[k]
    screen["breakout_near_pct"] = float(p.get("breakout_pct", 3.0)) / 100.0
    sim = dict(po.BASE_SIM)
    for k in sim:
        if k in p:
            sim[k] = p[k]
    return screen, sim


def baseline_overrides(preset):
    p = preset.get("params") or ps.BASELINE_PARAMS
    return {k: p.get(k, v) for k, v in {
        "j_threshold": 80, "sell_high_open_1_pct": 5.0, "sell_high_open_2_pct": 2.0,
        "breakout_pct": 3.0, "max_3day_gain": 7.0, "max_day_gain": 3.0,
    }.items()}


def to_overrides(cur):
    return {k: cur[k] for k in ("j_threshold", "sell_high_open_1_pct", "sell_high_open_2_pct",
                                "breakout_pct", "max_3day_gain", "max_day_gain")}


def apply_value(cur, gname, val):
    c = dict(cur)
    if gname == "j_threshold":
        c["j_threshold"] = val
    elif gname == "sell_high_open":
        c["sell_high_open_1_pct"], c["sell_high_open_2_pct"] = float(val[0]), float(val[1])
    elif gname == "breakout_pct":
        c["breakout_pct"] = float(val)
    elif gname == "gain_pair":
        c["max_3day_gain"], c["max_day_gain"] = float(val[0]), float(val[1])
    return c


def _sel_score(m):
    if not m or m["trades"] < 8:
        return None
    return m["ret"] - 0.25 * m["dd"]


def coordinate_descent(ev, train, baseline_params, log_fn=log):
    cur = dict(baseline_params)
    stages = []
    for gname, label, values in GROUPS:
        rows = []
        for v in values:
            cand = apply_value(cur, gname, v)
            m = ev.run(to_overrides(cand), train)
            rows.append({"value": v, "train": m})
        for i, row in enumerate(rows):
            sc = _sel_score(row["train"])
            if sc is None:
                row["smoothed"] = None
                continue
            parts = [sc]
            for j, w in enumerate(values):
                if j == i:
                    continue
                if isinstance(w, tuple):
                    near = abs(w[0] - row["value"][0]) <= 1 and abs(w[1] - row["value"][1]) <= 1
                else:
                    near = abs(w - row["value"]) <= (5 if gname == "j_threshold" else
                                                      (1.0 if gname == "breakout_pct" else 2.0))
                if near:
                    s2 = _sel_score(rows[j]["train"])
                    if s2 is not None:
                        parts.append(s2)
            row["smoothed"] = round(sum(parts) / len(parts), 3)
        valid = [r for r in rows if r["smoothed"] is not None]
        if not valid:
            stages.append({"key": gname, "label": label, "rows": rows, "selected": None,
                           "note": "无候选达到 8 笔，保持基线"})
            continue
        best = max(valid, key=lambda r: (r["smoothed"], -r["train"]["dd"]))
        cur = apply_value(cur, gname, best["value"])
        stages.append({"key": gname, "label": label, "rows": rows, "selected": best["value"],
                       "note": "按邻域平滑分选型（非单点最高收益）"})
        log_fn(f"  {label} -> {best['value']}")
    return cur, stages


def _full_sim(data, preset, params, dates, slippage):
    screen, sim = params_to_bases(preset)
    sp = dict(screen)
    sp["breakout_near_pct"] = float(params.get("breakout_pct", 3.0)) / 100.0
    for k in ("j_threshold", "max_3day_gain", "max_day_gain"):
        if k in params:
            sp[k] = params[k]
    p = dict(sim)
    p["sim_days"] = len(dates)
    p["slippage_pct"] = slippage
    p.update({k: v for k, v in params.items() if k in p})
    return st.run_simulation(data["trade_days"], data["pool"], data["hist"], data["reduction"],
                             sim_params=p, screen_params=sp, sim_dates=dates)


def _neighbours(gname, value, values):
    if isinstance(value, tuple):
        return [v for v in values if v != value and abs(v[0] - value[0]) + abs(v[1] - value[1]) == 1]
    try:
        i = values.index(value)
    except ValueError:
        return []
    return [values[j] for j in (i - 1, i + 1) if 0 <= j < len(values)]


def meaningful_changes(old, new):
    """返回有实质幅度的参数组；低于最小变更幅度视为噪声。"""
    changed = []
    if abs(float(new["j_threshold"]) - float(old["j_threshold"])) >= 5:
        changed.append("j_threshold")
    if (abs(float(new["sell_high_open_1_pct"]) - float(old["sell_high_open_1_pct"])) >= 0.5 or
            abs(float(new["sell_high_open_2_pct"]) - float(old["sell_high_open_2_pct"])) >= 0.5):
        changed.append("sell_high_open")
    if abs(float(new["breakout_pct"]) - float(old["breakout_pct"])) >= 1.0:
        changed.append("breakout_pct")
    if (abs(float(new["max_3day_gain"]) - float(old["max_3day_gain"])) >= 1.0 or
            abs(float(new["max_day_gain"]) - float(old["max_day_gain"])) >= 1.0):
        changed.append("gain_pair")
    return changed


def evaluate(data, current_preset, keys, month_override=None):
    """执行一次完整月度评估，返回报告（不写云端）。"""
    screen, sim = params_to_bases(current_preset)
    po.BASE_SCREEN, po.BASE_SIM = screen, sim
    dates = data["sim_dates"][-LOOKBACK_DAYS:]
    train, test = dates[:TRAIN_DAYS], dates[TRAIN_DAYS:]
    baseline_params = baseline_overrides(current_preset)
    ev = po.Evaluator(data)

    log(f"评估区间 {dates[0]}~{dates[-1]}（{len(dates)}日；训练 {len(train)} / 验证 {len(test)}）")
    log(f"当前预设 {current_preset.get('version')}；基线参数 {baseline_params}")
    base_train = ev.run(baseline_params, train)
    base_test = ev.run(baseline_params, test)
    base_test_02 = ev.run(baseline_params, test, sim_over={"slippage_pct": 0.002})
    base_full = ev.run(baseline_params, dates)
    log(f"基线：训练 {base_train['ret']:+.2f}%/{base_train['trades']}笔；"
        f"验证 {base_test['ret']:+.2f}%/{base_test['trades']}笔；全区间 {base_full['ret']:+.2f}%")

    opt_params, stages = coordinate_descent(ev, train, baseline_params)
    opt_train = ev.run(opt_params, train)
    opt_test = ev.run(opt_params, test)
    opt_test_02 = ev.run(opt_params, test, sim_over={"slippage_pct": 0.002})
    opt_test_03 = ev.run(opt_params, test, sim_over={"slippage_pct": 0.003})
    opt_test_05 = ev.run(opt_params, test, sim_over={"slippage_pct": 0.005})
    base_test_03 = ev.run(baseline_params, test, sim_over={"slippage_pct": 0.003})
    base_test_05 = ev.run(baseline_params, test, sim_over={"slippage_pct": 0.005})
    opt_full = ev.run(opt_params, dates)

    # 多窗口（0.2% 滑点）：120 / 180 / 240 日，至少 2 窗优于基线
    multi = []
    for n in MULTI_WINDOWS:
        ds = data["trade_days"][-n:]
        b = ev.run(baseline_params, ds, sim_over={"slippage_pct": 0.002})
        o = ev.run(opt_params, ds, sim_over={"slippage_pct": 0.002})
        multi.append({"days": n, "start": ds[0], "end": ds[-1], "base": b, "opt": o,
                      "ok": o["ret"] > b["ret"]})
    multi_pass = sum(1 for x in multi if x["ok"]) >= 2

    # 参数邻域：4 组各 ±1 档，0.2% 滑点验证段仍应优于基线至少 1pp
    neighbours = []
    for gname, label, values in GROUPS:
        for v in _neighbours(gname, opt_params[gname] if gname != "sell_high_open" and gname != "gain_pair"
                             else ((opt_params["sell_high_open_1_pct"], opt_params["sell_high_open_2_pct"])
                                   if gname == "sell_high_open" else
                                   (opt_params["max_3day_gain"], opt_params["max_day_gain"])), values):
            cand = apply_value(opt_params, gname, v)
            m = ev.run(to_overrides(cand), test, sim_over={"slippage_pct": 0.002})
            neighbours.append({"group": gname, "value": v, "metrics": m,
                               "ok": m["ret"] >= base_test_02["ret"] + 1.0})
    neighbour_pass = bool(neighbours) and all(x["ok"] for x in neighbours)

    # 单笔贡献：最大盈利笔 <= 超额收益的 50%
    base_full_run = _full_sim(data, current_preset, baseline_params, dates, 0.002)
    opt_full_run = _full_sim(data, current_preset, opt_params, dates, 0.002)
    def _closed_pnl(run):
        return [float(t.get("盈亏", 0) or 0) for t in run.get("trade_log", []) if t.get("方向") == "SELL"]
    base_pnls, opt_pnls = _closed_pnl(base_full_run), _closed_pnl(opt_full_run)
    excess = sum(opt_pnls) - sum(base_pnls)
    max_win = max([p for p in opt_pnls if p > 0] or [0.0])
    single_ratio = round(max_win / excess, 3) if excess > 0 else None
    single_pass = bool(excess > 0 and single_ratio is not None and single_ratio <= 0.5)

    changed = meaningful_changes(baseline_params, opt_params)
    checks = [
        {"name": "训练段笔数≥20", "ok": opt_train["trades"] >= MIN_TRAIN_TRADES,
         "detail": f"{opt_train['trades']} 笔"},
        {"name": "验证段笔数≥15", "ok": opt_test["trades"] >= MIN_TEST_TRADES,
         "detail": f"{opt_test['trades']} 笔"},
        {"name": "验证段正收益", "ok": opt_test_02["ret"] > 0,
         "detail": f"0.2%滑点 {opt_test_02['ret']:+.2f}%"},
        {"name": "验证段领先基线≥2pp", "ok": opt_test_02["ret"] >= base_test_02["ret"] + MIN_OOS_EDGE,
         "detail": f"优化 {opt_test_02['ret']:+.2f}% vs 基线 {base_test_02['ret']:+.2f}%"},
        {"name": "验证段回撤≤5%且≤基线1.2倍", "ok": opt_test_02["dd"] <= MAX_TEST_DD and
         opt_test_02["dd"] <= base_test_02["dd"] * 1.2 + 1e-9,
         "detail": f"优化 {opt_test_02['dd']}% vs 基线 {base_test_02['dd']}%"},
        {"name": "滑点0.5%仍不劣于基线", "ok": opt_test_05["ret"] >= base_test_05["ret"],
         "detail": f"优化 {opt_test_05['ret']:+.2f}% vs 基线 {base_test_05['ret']:+.2f}%"},
        {"name": "120/180/240日至少2窗胜出", "ok": multi_pass,
         "detail": f"{sum(1 for x in multi if x['ok'])}/3 窗"},
        {"name": "参数邻域稳定", "ok": neighbour_pass,
         "detail": f"{sum(1 for x in neighbours if x['ok'])}/{len(neighbours)} 个邻域点"},
        {"name": "单笔贡献≤超额收益50%", "ok": single_pass,
         "detail": f"{single_ratio if single_ratio is not None else '超额≤0'}"},
        {"name": "实质变更组数≤2", "ok": 0 < len(changed) <= MAX_CHANGED_GROUPS,
         "detail": f"{len(changed)} 组: {','.join(changed) or '无'}"},
    ]
    quality_passed = all(c["ok"] for c in checks)

    now = datetime.now(BEIJING)
    month = month_override or now.strftime("%Y%m")
    report = {
        "schema": 1, "market": "A股", "month": month,
        "generated_at": now.isoformat(timespec="seconds"),
        "current_preset_version": current_preset.get("version", "baseline-v1"),
        "data": {"start": dates[0], "end": dates[-1], "days": len(dates),
                 "train": [train[0], train[-1], len(train)], "test": [test[0], test[-1], len(test)],
                 "pool": len(data["pool"]), "latest_day": data["latest_day"],
                 "caveat": "候选池/主线/减持仍为运行日快照，非逐日 point-in-time；结果只用于相对比较"},
        "baseline_params": baseline_params, "optimized_params": opt_params,
        "baseline": {"train": base_train, "test": base_test, "test_slip02": base_test_02,
                     "test_slip03": base_test_03, "test_slip05": base_test_05, "full": base_full},
        "optimized": {"train": opt_train, "test": opt_test, "test_slip02": opt_test_02,
                      "test_slip03": opt_test_03, "test_slip05": opt_test_05, "full": opt_full},
        "stages": stages, "multi_window": multi, "neighbours": neighbours,
        "single_trade": {"excess_pnl": round(excess, 2), "max_win_pnl": round(max_win, 2),
                         "ratio": single_ratio},
        "changed_groups": changed, "checks": checks, "quality_passed": quality_passed,
        "note": "不构成投资建议；月度报告即使不升级也会保留",
    }
    return report


def fetch_previous_report(keys, month):
    y, m = int(month[:4]), int(month[4:6])
    m -= 1
    if m <= 0:
        m, y = 12, y - 1
    prev = f"{y}{m:02d}"
    obj = f"{ps.REPORT_PREFIX}{prev}.json"
    url, key = sb_url_key(keys)
    try:
        r = ps.download_json(obj, url, key)
        return prev, r
    except Exception:
        local = os.path.join(REPORT_LOCAL_DIR, obj.split("/")[-1])
        if os.path.exists(local):
            try:
                return prev, json.load(open(local, encoding="utf-8"))
            except Exception:
                pass
        return prev, None


def cooldown_ok(current_preset, trade_days):
    if current_preset.get("version") == "baseline-v1":
        return True
    eff = str(current_preset.get("effective_at") or current_preset.get("generated_at") or "")[:10].replace("-", "")
    if not eff:
        return False
    return sum(1 for d in trade_days if d > eff) >= COOLDOWN_TRADE_DAYS


def maybe_rollback(data, current_preset, keys):
    """当前预设若在最近 60 日明显落后上一版且已有成交，自动回退上一版。"""
    prev_ver = str(current_preset.get("previous_version") or "")
    if not prev_ver:
        return None
    url, key = sb_url_key(keys)
    try:
        prev = ps.download_json(f"{ps.HISTORY_PREFIX}{prev_ver}.json", url, key)
    except Exception:
        return None
    dates = data["trade_days"][-60:]
    screen, sim = params_to_bases(current_preset)
    po.BASE_SCREEN, po.BASE_SIM = screen, sim
    ev = po.Evaluator(data)
    cur_p = baseline_overrides(current_preset)
    prev_p = baseline_overrides(prev)
    cur = ev.run(cur_p, dates, sim_over={"slippage_pct": 0.002})
    old = ev.run(prev_p, dates, sim_over={"slippage_pct": 0.002})
    if cur["trades"] >= 3 and cur["ret"] < old["ret"] - 2.0:
        rolled = dict(prev)
        rolled["previous_version"] = current_preset.get("version")
        rolled["effective_at"] = datetime.now(BEIJING).isoformat(timespec="seconds")
        rolled["change_reason"] = f"自动回退：最近60日当前版 {cur['ret']:+.2f}% 落后上一版 {old['ret']:+.2f}% 超过2pp"
        return rolled, {"current": cur, "previous": old}
    return None


def persist_report(report, keys, dry_run=False):
    if dry_run:
        return
    os.makedirs(REPORT_LOCAL_DIR, exist_ok=True)
    path = os.path.join(REPORT_LOCAL_DIR, f"{report['month']}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    url, key = sb_url_key(keys)
    ps.upload_json(f"{ps.REPORT_PREFIX}{report['month']}.json", report, url, key)


def upgrade_preset(current_preset, report, keys, dry_run=False):
    """生成新版本：先归档旧版与新版本，再覆盖 current。"""
    now = datetime.now(BEIJING)
    new_num = int(current_preset.get("version_num", 1)) + 1
    version = f"v{new_num}"
    new_params = dict(current_preset.get("params") or ps.BASELINE_PARAMS)
    new_params.update({k: v for k, v in report["optimized_params"].items() if k in ps.OPTIMIZED_FIELDS})
    new_params["_rule_version"] = max(4, int(new_params.get("_rule_version", 4)))
    history = list(current_preset.get("history") or [])
    history.append(ps.preset_summary(current_preset))
    new_preset = {
        "schema": 1, "market": "A股", "version": version, "version_num": new_num,
        "generated_at": now.isoformat(timespec="seconds"), "effective_at": now.isoformat(timespec="seconds"),
        "params": new_params, "previous_version": current_preset.get("version", "baseline-v1"),
        "change_reason": f"季度评审升级：验证段0.2%滑点 {report['optimized']['test_slip02']['ret']:+.2f}% "
                         f"vs 基线 {report['baseline']['test_slip02']['ret']:+.2f}%；"
                         f"多窗口 {sum(1 for x in report['multi_window'] if x['ok'])}/3 通过",
        "validation": {"month": report["month"], "checks": report["checks"],
                       "optimized": report["optimized"], "baseline": report["baseline"]},
        "history": history[-50:],
    }
    if not dry_run:
        url, key = sb_url_key(keys)
        os.makedirs(HISTORY_LOCAL_DIR, exist_ok=True)
        # 1) 旧版本完整归档（若尚未存在）；2) 新版本完整归档；3) 最后覆盖 current
        ps.upload_json(f"{ps.HISTORY_PREFIX}{current_preset.get('version', 'baseline-v1')}.json", current_preset, url, key)
        ps.upload_json(f"{ps.HISTORY_PREFIX}{version}.json", new_preset, url, key)
        ps.upload_json(ps.CURRENT_OBJECT, new_preset, url, key)
        with open(CURRENT_LOCAL, "w", encoding="utf-8") as f:
            json.dump(new_preset, f, ensure_ascii=False, indent=1)
        with open(os.path.join(HISTORY_LOCAL_DIR, f"{version}.json"), "w", encoding="utf-8") as f:
            json.dump(new_preset, f, ensure_ascii=False, indent=1)
        ps.clear_cache()
    return new_preset


def ensure_current(keys, dry_run=False):
    url, key = sb_url_key(keys)
    try:
        cur = ps.download_json(ps.CURRENT_OBJECT, url, key)
        if isinstance(cur, dict) and isinstance(cur.get("params"), dict):
            return cur
    except Exception:
        pass
    base = ps.baseline_preset()
    if not dry_run:
        ps.upload_json(f"{ps.HISTORY_PREFIX}{base['version']}.json", base, url, key)
        ps.upload_json(ps.CURRENT_OBJECT, base, url, key)
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(CURRENT_LOCAL, "w", encoding="utf-8") as f:
            json.dump(base, f, ensure_ascii=False, indent=1)
        ps.clear_cache()
    return base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--month", default="", help="评估月份 YYYYMM（仅报告标签/季度判断）")
    args = ap.parse_args()
    keys = load_keys()
    for k in ("TUSHARE_TOKEN", "SUPABASE_URL", "SUPABASE_SECRET_KEY"):
        if not keys.get(k):
            raise SystemExit(f"缺少配置 {k}")
    os.makedirs(CACHE_DIR, exist_ok=True)
    current = ensure_current(keys, dry_run=args.dry_run)
    data = build_data(keys, rebuild=args.rebuild)
    report = evaluate(data, current, keys, args.month or None)

    month = report["month"]
    y, m = int(month[:4]), int(month[4:6])
    is_quarter = m in (1, 4, 7, 10)
    prev_month, prev_report = fetch_previous_report(keys, month)
    prev_pass = bool(prev_report and prev_report.get("quality_passed"))
    cool = cooldown_ok(current, data["trade_days"])
    report["previous_month"] = {"month": prev_month, "quality_passed": prev_pass, "found": bool(prev_report)}
    report["is_quarter"] = is_quarter
    report["cooldown_ok"] = cool

    rollback = maybe_rollback(data, current, keys)
    if rollback:
        rolled, detail = rollback
        if not args.dry_run:
            url, key = sb_url_key(keys)
            ps.upload_json(f"{ps.HISTORY_PREFIX}{rolled['version']}.json", rolled, url, key)
            ps.upload_json(ps.CURRENT_OBJECT, rolled, url, key)
            with open(CURRENT_LOCAL, "w", encoding="utf-8") as f:
                json.dump(rolled, f, ensure_ascii=False, indent=1)
            ps.clear_cache()
        report["decision"] = "rollback"
        report["rollback_detail"] = detail
        report["reason"] = rolled["change_reason"]
    elif not is_quarter:
        report["decision"] = "report_only"
        report["reason"] = "非季度评审月，只出月度评估报告，不更新预设"
    elif not report["quality_passed"]:
        report["decision"] = "hold"
        failed = [c for c in report["checks"] if not c["ok"]]
        report["reason"] = "验收未通过：" + "；".join(f"{c['name']}({c['detail']})" for c in failed)
    elif not prev_pass:
        report["decision"] = "hold"
        report["reason"] = f"上月 {prev_month} 未通过或报告缺失，不满足连续两次通过"
    elif not cool:
        report["decision"] = "hold"
        report["reason"] = f"当前预设生效不足 {COOLDOWN_TRADE_DAYS} 个交易日，处于冷却期"
    else:
        report["decision"] = "upgrade"
        report["reason"] = "季度评审 + 连续两月通过 + 冷却期满，升级系统预设"
        if not args.dry_run:
            new_preset = upgrade_preset(current, report, keys, dry_run=False)
            report["new_preset_version"] = new_preset["version"]

    persist_report(report, keys, dry_run=args.dry_run)
    summary = {
        "month": month, "current_preset": current.get("version"), "decision": report["decision"],
        "reason": report["reason"], "quality_passed": report["quality_passed"],
        "baseline_test_slip02": report["baseline"]["test_slip02"],
        "optimized_test_slip02": report["optimized"]["test_slip02"],
        "optimized_params": report["optimized_params"],
        "new_preset_version": report.get("new_preset_version"),
    }
    log("结果 " + json.dumps(summary, ensure_ascii=False))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
