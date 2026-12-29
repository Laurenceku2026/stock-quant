#!/usr/bin/env python
"""港美股策略参数离线优化器（按市场独立运行 / 独立报告）

与 A 股优化器（scripts/param_optimizer.py）方法一致：
  - 只动 4 组「执行细节」参数：KDJ J 上限 / 高开卖出阈值 / 面临突破阈值 / 前3日×当日涨幅上限
  - 硬约束固定（止损、仓位、T+1 口径、费率、最多持仓等）
  - 前 2/3 内样本坐标下降 + 邻域平滑选型，后 1/3 样本外单次验收 + 滑点加压
差异：
  - 港美股没有涨跌停 / 解禁 / 减持口径，其余按 App 同一套「严格 6 条 AND」基线（strict_mode=True）
  - 候选池来自东财榜单，历史日线优先用 Yahoo Finance（东财对美股日线常抽风/超时），
    先缓存到 .opt_cache/global_<market>.pkl，再离线反复回测
  - 报告分别写入 scripts/optimizer_report_hk.json / optimizer_report_us.json
用法：
  python scripts/param_optimizer_global.py --market 港股 --rebuild
  python scripts/param_optimizer_global.py --market 美股
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import market_data as mdata  # noqa: E402
import market_profile as mp  # noqa: E402

CACHE_DIR = os.path.join(ROOT, ".opt_cache")
REPORT_PATHS = {
    "港股": os.path.join(HERE, "optimizer_report_hk.json"),
    "美股": os.path.join(HERE, "optimizer_report_us.json"),
}
POOL_SIZE = 70
HIST_DAYS = 520           # 至少覆盖 年线250 + 回测123 个交易日
PERIOD_DAYS = 230         # 港美股严格档信号稀疏，取近一年样本以保证训练/样本外都有足够成交
MIN_TRADES_SELECT = 8
MIN_TRADES_TEST = 4
DD_PENALTY = 0.25


def _yahoo_symbol(code, market):
    """东财代码 → Yahoo 代码：AMD.US→AMD；00700.HK→0700.HK（4 位）"""
    s = str(code).upper()
    if market == "美股":
        return s.split(".")[0]
    num = s.split(".")[0].lstrip("0") or "0"
    return f"{int(num):04d}.HK"


def yahoo_kline(code, market, rng="2y"):
    """用 Yahoo Finance 拉日线（返回与 em_kline 相同结构）；失败返回 []"""
    import urllib.request
    sym = _yahoo_symbol(code, market)
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
           f"?range={rng}&interval=1d")
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"})
        j = json.loads(urllib.request.urlopen(req, timeout=15).read())
        res = ((j.get("chart") or {}).get("result") or [None])[0]
        if not res:
            return []
        meta = res.get("meta") or {}
        off = int(meta.get("gmtoffset") or 0)
        ts = ((res.get("timestamp") or []))
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        rows = []
        prev = None
        for i, t in enumerate(ts):
            try:
                o, h, l, c, v = q["open"][i], q["high"][i], q["low"][i], q["close"][i], q["volume"][i]
            except Exception:
                continue
            if not c or not o or not h or not l:
                continue
            d = datetime.utcfromtimestamp(int(t) + off).strftime("%Y-%m-%d")
            pct = ((c / prev - 1) * 100) if prev else 0.0
            rows.append({"date": d, "open": float(o), "close": float(c), "high": float(h),
                         "low": float(l), "volume": float(v or 0), "pct": round(pct, 2),
                         "amount": float(c) * float(v or 0)})
            prev = c
        return rows
    except Exception:
        return []


_FUTU_CTX = None
_FUTU_LOCK = __import__("threading").Lock()


def futu_kline(code, market, days=HIST_DAYS):
    """ECS 优先使用本机富途 OpenD 历史日线，避免阿里云出口访问 Yahoo/东财超时。"""
    global _FUTU_CTX
    if not (os.environ.get("FUTU_HOST") or os.environ.get("FUTU_PORT")):
        return []
    try:
        from futu import OpenQuoteContext, KLType, AuType, RET_OK
        with _FUTU_LOCK:
            if _FUTU_CTX is None:
                _FUTU_CTX = OpenQuoteContext(
                    os.environ.get("FUTU_HOST", "127.0.0.1"),
                    int(os.environ.get("FUTU_PORT", "11111")),
                )
            end = datetime.now().strftime("%Y-%m-%d")
            start = (datetime.now() - timedelta(days=max(days * 2, 400))).strftime("%Y-%m-%d")
            ret, data, _ = _FUTU_CTX.request_history_kline(
                mp.futu_code(code), start=start, end=end,
                ktype=KLType.K_DAY, autype=AuType.QFQ, max_count=1000,
            )
        if ret != RET_OK or data is None or data.empty:
            return []
        rows = []
        for _, r in data.iterrows():
            try:
                rows.append({
                    "date": str(r["time_key"])[:10],
                    "open": float(r["open"]), "close": float(r["close"]),
                    "high": float(r["high"]), "low": float(r["low"]),
                    "volume": float(r.get("volume") or 0),
                    "amount": float(r.get("turnover") or 0),
                    "pct": float(r.get("change_rate") or 0),
                })
            except Exception:
                continue
        return rows
    except Exception:
        return []


def close_futu():
    """释放富途连接，避免 oneshot 服务计算完成后仍被后台线程拖住。"""
    global _FUTU_CTX
    with _FUTU_LOCK:
        if _FUTU_CTX is not None:
            try:
                _FUTU_CTX.close()
            except Exception:
                pass
            _FUTU_CTX = None


def cache_path(market):
    tag = "hk" if market == "港股" else "us"
    return os.path.join(CACHE_DIR, f"global_{tag}.pkl")


# 东财榜单不可用时的兜底池：市场高流动性/热门标的固定清单（保证优化器可离线复现）
FALLBACK_POOL = {
    "港股": ["0700.HK", "9988.HK", "3690.HK", "1810.HK", "1211.HK", "9999.HK", "9618.HK", "9888.HK",
             "1024.HK", "2015.HK", "9866.HK", "9868.HK", "6618.HK", "6682.HK", "1347.HK", "0981.HK",
             "0688.HK", "2318.HK", "2331.HK", "1929.HK", "2020.HK", "6098.HK", "0388.HK", "0939.HK",
             "1398.HK", "3988.HK", "0941.HK", "0762.HK", "0883.HK", "0857.HK", "0386.HK", "1088.HK",
             "2899.HK", "1928.HK", "0005.HK", "0011.HK", "0016.HK", "0066.HK", "0823.HK", "1113.HK",
             "1997.HK", "1209.HK", "1109.HK", "0960.HK", "2269.HK", "1801.HK", "2382.HK", "0285.HK",
             "2388.HK", "1299.HK", "2628.HK", "3968.HK", "0992.HK", "1177.HK", "1093.HK", "6862.HK",
             "6030.HK", "1772.HK", "9863.HK", "2333.HK", "1958.HK", "0175.HK", "0914.HK", "3323.HK",
             "0968.HK", "6865.HK", "6690.HK", "9626.HK", "9896.HK", "0772.HK", "1833.HK", "3888.HK"],
    "美股": ["NVDA.US", "AAPL.US", "MSFT.US", "AMZN.US", "GOOGL.US", "META.US", "TSLA.US", "AVGO.US",
             "AMD.US", "NFLX.US", "COST.US", "PEP.US", "ADBE.US", "CRM.US", "QCOM.US", "MU.US",
             "INTC.US", "PLTR.US", "CRWD.US", "PANW.US", "NOW.US", "SHOP.US", "UBER.US", "ABNB.US",
             "COIN.US", "MSTR.US", "SMCI.US", "ARM.US", "TSM.US", "ORCL.US", "IBM.US", "CSCO.US",
             "TXN.US", "AMAT.US", "LRCX.US", "KLAC.US", "ASML.US", "SNOW.US", "DDOG.US", "NET.US",
             "ZS.US", "OKTA.US", "TEAM.US", "WDAY.US", "DELL.US", "HPQ.US", "ON.US", "MRVL.US",
             "GILD.US", "REGN.US", "VRTX.US", "LLY.US", "JNJ.US", "PFE.US", "MRK.US", "ABBV.US",
             "UNH.US", "WMT.US", "TGT.US", "HD.US", "LOW.US", "NKE.US", "SBUX.US", "MCD.US",
             "DIS.US", "T.US", "TMUS.US", "VZ.US", "BAC.US", "JPM.US", "GS.US", "MS.US",
             "BLK.US", "V.US", "MA.US", "PYPL.US", "AXP.US"],
}


def build_data(market, log=print):
    """抓取当日候选池（成交额/涨幅榜，失败则用固定流动池）并缓存其近 2 年日线；池子固定后回测可复现"""
    quotes = {}
    for by in ("pct", "amount"):
        try:
            for r in mdata.em_rank(market, by, limit=100):
                quotes.setdefault(r["code"], r)
        except Exception:
            pass
    pool_source = "em_rank"
    if len(quotes) < 20:
        pool_source = "builtin_liquid_list"
        quotes = {c: {"code": c, "name": c, "amount": 0} for c in FALLBACK_POOL[market]}
    ordered = sorted(quotes.values(), key=lambda q: q.get("amount", 0), reverse=True)[:POOL_SIZE]
    log(f"[{market}] 候选池 {len(ordered)} 只，开始并发拉取 {HIST_DAYS} 日线…")
    bars_map = {}

    def _fetch(q):
        code = q["code"]
        bars = futu_kline(code, market)
        if len(bars) < 200:
            bars = yahoo_kline(code, market)
        if len(bars) < 200:
            try:
                bars = mdata.em_kline(code, days=HIST_DAYS)
            except Exception:
                bars = []
        return code, bars

    with ThreadPoolExecutor(max_workers=8) as ex:
        for code, bars in ex.map(_fetch, ordered):
            if len(bars) >= 200:
                bars_map[code] = bars
    close_futu()
    if not bars_map:
        raise RuntimeError(f"{market} 日线数据为空：富途 OpenD / Yahoo / 东财均未返回有效数据")
    dates = sorted({b["date"] for bars in bars_map.values() for b in bars})
    data = {"market": market, "quotes": ordered, "bars_map": bars_map, "dates": dates,
            "pool_source": pool_source, "built_at": datetime.now().isoformat(timespec="seconds")}
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache_path(market), "wb") as f:
        pickle.dump(data, f)
    log(f"[{market}] 缓存完成：{len(bars_map)} 只 / {len(dates)} 个交易日 → {cache_path(market)}")
    return data


def load_data(market, rebuild=False, log=print, max_age_days=7):
    p = cache_path(market)
    if rebuild or not os.path.exists(p):
        return build_data(market, log)
    try:
        with open(p, "rb") as f:
            data = pickle.load(f)
        age_days = (datetime.now() - datetime.fromisoformat(data.get("built_at", ""))).total_seconds() / 86400
        latest = str((data.get("dates") or [""])[-1]).replace("-", "")
        if age_days <= max_age_days and latest:
            return data
        log(f"[{market}] 缓存超过 {max_age_days} 天，重新抓取")
    except Exception:
        pass
    return build_data(market, log)


def base_cfg(market):
    prof = mp.get_profile(market)
    return {
        "year_ma": 250, "half_ma": 120, "breakout_pct": 3.0, "min_streak": 3, "j_threshold": 80,
        "max_3day_gain": 7.0, "max_day_gain": 3.0, "strict_mode": True, "min_score": 5,
        "macd_strict": False, "mainline_only": True,
        "start_cash": 50000.0, "max_positions": 5, "position_pct": 0.20, "max_new_per_day": 2,
        "max_hold_days": 20, "stop_loss_pct": 0.05, "take_profit_pct": 0.20,
        "slippage_pct": 0.001, "commission_rate": prof["commission_rate"],
        "min_commission": prof["min_commission"], "stamp_tax_rate": prof["stamp_tax_rate"],
        "short_rules": True, "leader_core_score": 9, "buy_min_open_pct": 3.0, "buy_max_broken": 1,
        "buy_min_seal_ratio": 0.5, "buy_min_sector_zt": 2,
        "sell_high_open_1_pct": 5.0, "sell_high_open_2_pct": 2.0,
        "sell_turnover_pct": 15.0, "sell_stall_pct": 3.0, "sell_j_high": 100.0,
        "risk_off": True, "no_chase_zt": True, "single_risk_pct": 3.0,
    }


def _dates_between(dates, a, b):
    return [d for d in dates if a <= d <= b]


def optimize(data, market, log=print, baseline_params=None, base_config=None):
    dates_all = data["dates"]
    # 回测区间取最后 PERIOD_DAYS 个交易日（需保证前面有年线长度）
    dates = dates_all[-PERIOD_DAYS:]
    start, end = dates[0], dates[-1]
    cut = max(10, int(len(dates) * 2 / 3))
    train, test = dates[:cut], dates[cut:]
    pre = {"quotes": data["quotes"], "bars_map": data["bars_map"]}
    base = dict(base_config or base_cfg(market))

    def run(over, seg_dates, sim_over=None):
        cfg = dict(base)
        cfg.update(over)
        cfg["start_date"] = seg_dates[0]
        cfg["end_date"] = seg_dates[-1]
        if sim_over:
            cfg.update(sim_over)
        t0 = time.time()
        r = mdata.run_global_simulation(market, cfg, preloaded=pre)
        if r.get("error"):
            log(f"  [warn] {r['error']}")
            return {"ret": -999, "trades": 0, "win": 0, "dd": 99, "sec": 0}
        m = {"ret": round(r["total_return"], 2), "trades": r["trades"], "win": round(r["win_rate"], 1),
             "dd": round(r["max_drawdown"], 2), "sec": round(time.time() - t0, 1)}
        log(f"  {over} {seg_dates[0]}~{seg_dates[-1]} → ret {m['ret']:+.2f}% 笔{m['trades']} 胜{m['win']}% dd{m['dd']}% ({m['sec']}s)")
        return m

    baseline_params = dict(baseline_params or {"j_threshold": 80, "sell_high_open_1_pct": 5.0,
                       "sell_high_open_2_pct": 2.0, "breakout_pct": 3.0,
                       "max_3day_gain": 7.0, "max_day_gain": 3.0})
    base_train = run(baseline_params, train)
    base_test = run(baseline_params, test)
    base_full = run(baseline_params, dates)
    log(f"[{market} baseline] 训练 {base_train} ｜ 样本外 {base_test} ｜ 全区间 {base_full}")

    groups = [
        ("j_threshold", "KDJ J 上限", [60, 70, 80, 90, 100]),
        ("sell_high_open", "高开卖出阈值(ho1,ho2)", [(3, 1), (4, 2), (5, 2), (5, 3), (6, 3), (7, 4)]),
        ("breakout_pct", "面临突破阈值%", [1.0, 2.0, 3.0, 5.0]),
        ("gain_pair", "前3日上限×当日上限", [(5, 2), (7, 3), (9, 3), (9, 4)]),
    ]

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

    def sel(m):
        if not m or m["trades"] < MIN_TRADES_SELECT:
            return None
        return m["ret"] - DD_PENALTY * m["dd"]

    cur = dict(baseline_params)
    stages = []
    for gname, label, values in groups:
        rows = []
        for v in values:
            m = run(apply_value(cur, gname, v), train)
            rows.append({"value": v, "train": m})
        for row in rows:
            sc = sel(row["train"])
            if sc is None:
                row["smoothed"] = None
                continue
            parts = [sc]
            for w in values:
                if w == row["value"]:
                    continue
                if isinstance(w, tuple):
                    near = abs(w[0] - row["value"][0]) <= 1 and abs(w[1] - row["value"][1]) <= 1
                else:
                    near = abs(w - row["value"]) <= (10 if gname == "j_threshold" else
                                                      (1.0 if gname == "breakout_pct" else 2.0))
                if near:
                    s2 = sel(rows[values.index(w)]["train"])
                    if s2 is not None:
                        parts.append(s2)
            row["smoothed"] = round(sum(parts) / len(parts), 3)
        valid = [r for r in rows if r["smoothed"] is not None]
        if not valid:
            stages.append({"key": gname, "label": label, "rows": rows, "selected": None,
                           "note": "内样本无候选达到最少成交笔数，保持基线"})
            log(f"[{market} stage] {label}: 无有效候选，保持基线")
            continue
        best = max(valid, key=lambda r: (r["smoothed"], -r["train"]["dd"]))
        raw_best = max((r for r in rows if r["train"]["trades"] >= MIN_TRADES_SELECT),
                       key=lambda r: r["train"]["ret"], default=None)
        cur = apply_value(cur, gname, best["value"])
        stages.append({"key": gname, "label": label, "rows": rows, "selected": best["value"],
                       "raw_best": raw_best["value"] if raw_best else None,
                       "note": "按邻域平滑分选型（非单点最高收益）"})
        log(f"[{market} stage] {label}: 选中 {best['value']}（单点最高 {raw_best['value'] if raw_best else '-'}）")

    opt_train = run(cur, train)
    opt_test = run(cur, test)
    opt_full = run(cur, dates)
    stress = {"slip_0.2%": run(cur, test, {"slippage_pct": 0.002}),
              "slip_0.3%": run(cur, test, {"slippage_pct": 0.003})}
    base_stress = {"slip_0.2%": run(baseline_params, test, {"slippage_pct": 0.002}),
                   "slip_0.3%": run(baseline_params, test, {"slippage_pct": 0.003})}

    checks = [
        {"name": "样本外正收益", "ok": opt_test["ret"] > 0, "detail": f"样本外 {opt_test['ret']:+.2f}%"},
        {"name": "样本外笔数达标", "ok": opt_test["trades"] >= MIN_TRADES_TEST,
         "detail": f"{opt_test['trades']} 笔（要求 ≥{MIN_TRADES_TEST}）"},
        {"name": "样本外优于基线", "ok": opt_test["ret"] > base_test["ret"],
         "detail": f"优化 {opt_test['ret']:+.2f}% vs 基线 {base_test['ret']:+.2f}%"},
        {"name": "全区间笔数≥15", "ok": opt_full["trades"] >= 15, "detail": f"{opt_full['trades']} 笔"},
        {"name": "成本加压仍为正（滑点0.2%）", "ok": stress["slip_0.2%"]["ret"] > 0,
         "detail": f"{stress['slip_0.2%']['ret']:+.2f}%"},
    ]
    passed = all(c["ok"] for c in checks)
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "engine": "scripts/param_optimizer_global.py",
        "market": market,
        "method": "逐组坐标下降（4 组执行参数）+ 邻域平滑选型 + 样本外单次验收 + 成本加压（东财日线缓存）",
        "data": {
            "start": start.replace("-", ""), "end": end.replace("-", ""), "days": len(dates),
            "train": [train[0], train[-1], len(train)], "test": [test[0], test[-1], len(test)],
            "pool": len(data["bars_map"]),
            "caveat": f"候选池={data.get('pool_source', 'em_rank')}（固定池，非逐日 point-in-time）；历史日线来自 Yahoo Finance，无涨跌停/解禁口径，按严格 6 条 AND 基线",
        },
        "baseline_params": baseline_params,
        "optimized_params": cur,
        "baseline": {"train": base_train, "test": base_test, "full": base_full, "stress": base_stress},
        "optimized": {"train": opt_train, "test": opt_test, "full": opt_full, "stress": stress},
        "stages": stages,
        "acceptance": {"passed": passed, "checks": checks},
        "recommendation": "apply" if passed else "hold",
        "hold_reason": "" if passed else "样本外未全部通过验收：数值不足以证明优于基线，建议保持系统预设",
        "note": "不构成投资建议；仅为历史数据上的参数稳定性检验",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["港股", "美股", "all"], default="all")
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args()
    markets = ["港股", "美股"] if args.market == "all" else [args.market]
    for mk in markets:
        data = load_data(mk, rebuild=args.rebuild)
        report = optimize(data, mk)
        with open(REPORT_PATHS[mk], "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print(json.dumps({
            "market": mk, "optimized_params": report["optimized_params"],
            "test": report["optimized"]["test"], "full": report["optimized"]["full"],
            "passed": report["acceptance"]["passed"], "recommendation": report["recommendation"],
        }, ensure_ascii=False, indent=1))
        print(f"[done] {mk} 报告写入 {REPORT_PATHS[mk]}")


if __name__ == "__main__":
    main()
