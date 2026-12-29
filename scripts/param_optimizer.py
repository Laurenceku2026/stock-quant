#!/usr/bin/env python
"""策略参数离线优化器（A股 · 严格 6 条 AND 基线）

设计原则（与专家建议一致，避免「一键最大化收益」式过拟合）：
  0. 数据：只用一份固定快照（默认本地缓存），先保证可复现；当前候选池/主线仍是非 point-in-time，报告里明示。
  1. 切样本：前 2/3 交易日为内样本（训练调参），后 1/3 为样本外（只验收一次）。
  2. 只动 4 组「执行细节」参数，硬约束（严格 6 条、止损、仓位、T+1、解禁 30 天等）全部固定：
       G1 KDJ J 上限 j_threshold
       G2 高开卖出阈值 (sell_high_open_1_pct, sell_high_open_2_pct)
       G3 面临突破阈值 breakout_pct(%)
       G4 前3日涨幅上限 × 当日涨幅上限
  3. 逐组坐标下降：每组在内样本上按「邻域平滑分」（自身与相邻参数取均值）选型，避免选到孤立尖峰。
  4. 样本外只评估一次 + 成本加压（滑点 0.2%/0.3%），通过验收才标 apply，否则标 hold（维持基线）。
  5. 结果写入 scripts/optimizer_report.json，App 读取后由用户手动点「应用优化参数」（按用户独立存储）。

用法：
  python scripts/param_optimizer.py                 # 用缓存数据跑（首次自动构建）
  python scripts/param_optimizer.py --rebuild       # 强制重建数据缓存
  python scripts/param_optimizer.py --cache other.pkl
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import sys
import time
import urllib.request
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import signal_core as core  # noqa: E402
import sim_trader as st  # noqa: E402

DEFAULT_CACHE = os.path.join(ROOT, ".opt_cache", "bt_data.pkl")
REPORT_PATH = os.path.join(HERE, "optimizer_report.json")
SECRET_PATHS = [
    os.path.join(os.path.dirname(ROOT), "APP", "Secret.txt"),
    os.path.join(ROOT, "Secret.txt"),
]

# ---- 固定基线（与 Stock_app.STRATEGY_DEFAULTS / sim_trader 默认一致） ----
BASE_SCREEN = dict(
    year_ma=250, half_ma=120, breakout_near_pct=0.03, min_streak=3, j_threshold=80,
    check_reduction=True, check_unlock=True, unlock_days=30,
    max_3day_gain=7.0, max_day_gain=3.0, strict_mode=True, min_score=5, macd_strict=False,
)
BASE_SIM = dict(
    start_cash=50000.0, max_positions=5, position_pct=0.20, max_new_per_day=2, max_hold_days=20,
    stop_loss_pct=0.05, take_profit_pct=0.20, buy_on="next_open", slippage_pct=0.001,
    commission_rate=0.00025, min_commission=5.0, stamp_tax_rate=0.0005, t_plus_1=True,
    short_rules=True, leader_core_score=9, buy_min_open_pct=3.0, buy_max_broken=1,
    buy_min_seal_ratio=0.5, buy_min_sector_zt=2, sell_high_open_1_pct=5.0, sell_high_open_2_pct=2.0,
    sell_turnover_pct=15.0, sell_stall_pct=3.0, sell_j_high=100.0, risk_off=True,
    no_chase_zt=True, single_risk_pct=3.0, mainline_only=True,
)

MIN_TRADES_SELECT = 4      # 内样本选型的最少成交笔数（严格档本就稀疏，低于此不接受）
MIN_TRADES_TEST = 4        # 样本外验收最少成交笔数
DD_PENALTY = 0.25          # 选型分 = 收益率 - DD_PENALTY × 最大回撤


def _load_keys():
    keys = {}
    for p in SECRET_PATHS:
        if not os.path.exists(p):
            continue
        for line in open(p, encoding="utf-8", errors="ignore"):
            s = line.strip()
            if "=" in s and not s.startswith("#"):
                k, v = s.split("=", 1)
                keys[k.strip()] = v.strip().strip('"').strip("'")
        if keys:
            break
    for k in ("TUSHARE_TOKEN", "SUPABASE_STOCK_URL", "SUPABASE_STOCK_SECRET_KEY"):
        if os.environ.get(k):
            keys[k] = os.environ[k]
    return keys


# ---------------- 数据快照 ----------------

def _sb_get(base, key, path):
    req = urllib.request.Request(
        f"{base}/rest/v1/{path}",
        headers={"apikey": key, "Authorization": "Bearer " + key, "Accept": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=20).read())


def _mainline_scope(keys):
    allowed, codes = set(), set()
    base, key = keys["SUPABASE_STOCK_URL"].rstrip("/"), keys["SUPABASE_STOCK_SECRET_KEY"]
    rows = _sb_get(base, key, "live_mainline?id=eq.1&select=*")
    m = rows[0] if rows else {}
    ml = m.get("mainline") or {}
    if ml.get("name"):
        allowed.add(str(ml["name"]))
    for n in (m.get("mainline_names") or []):
        allowed.add(str(n))
    for s in (m.get("hot_sectors") or [])[:10]:
        if s.get("name"):
            allowed.add(str(s["name"]))
    for r in (m.get("top10_leaders") or []):
        if r.get("code"):
            codes.add(str(r["code"]))
        if r.get("sector"):
            allowed.add(str(r["sector"]))
    for sec in _sb_get(base, key, "live_hot_sectors?rank_no=gte.1&rank_no=lte.15&order=rank_no.asc"):
        if sec.get("sector_name"):
            allowed.add(str(sec["sector_name"]))
        if sec.get("leader_code"):
            codes.add(str(sec["leader_code"]))
        for mem in (sec.get("top_members") or []):
            if mem.get("code"):
                codes.add(str(mem["code"]))
    return allowed, codes, m


def build_data(keys, cache_path):
    t0 = time.time()
    core.set_token(keys["TUSHARE_TOKEN"])
    end = datetime.now().strftime("%Y%m%d")
    rows = core.tushare_call(
        "trade_cal",
        {"exchange": "SSE", "start_date": "20240101", "end_date": end, "is_open": "1"},
        "cal_date",
    )
    trade_days = sorted({r["cal_date"] for r in rows if r.get("cal_date")})
    start_date = (datetime.now() - timedelta(days=180)).strftime("%Y%m%d")
    sim_dates = [d for d in trade_days if start_date <= d <= end]
    print(f"[data] 交易日 {len(trade_days)}，回测区间 {sim_dates[0]}~{sim_dates[-1]}（{len(sim_dates)} 天）", flush=True)

    pool = core.build_candidate_pool(
        trade_days, topn=15, max_members=30, lookback_days=3,
        include_hot_sectors=True, include_leaders=True, include_ma=True,
        resonance_min=0, logger=lambda m: None,
    )
    allowed, codes, m = _mainline_scope(keys)
    pool = {c: e for c, e in pool.items()
            if (set(e.get("hot_sectors") or set()) & allowed) or c in codes or e.get("is_leader")}
    print(f"[data] 候选池 {len(pool)} 只（主线范围 {len(allowed)} 个板块）", flush=True)

    hist_days = 250 + 35 + len(sim_dates)
    hist = core.fetch_history(trade_days, pool, hist_days, logger=lambda x: None)
    reduction = core.get_reduction_codes(trade_days[-1], lookback_days=30, logger=lambda x: None)

    months = []
    y, mo = int(sim_dates[0][:4]), int(sim_dates[0][4:6])
    for _ in range(14):
        months.append(f"{y}{mo:02d}")
        mo += 1
        if mo > 12:
            mo, y = 1, y + 1
    for ym in months:
        core._load_unlock_month(ym, logger=lambda x: None)
    pack = core.build_unlock_pack(months, logger=lambda x: None)

    data = {
        "trade_days": trade_days, "sim_dates": sim_dates, "pool": pool, "hist": hist,
        "reduction": reduction, "unlock_pack": pack,
        "meta": {"verdict": m.get("verdict"), "mainline": m.get("mainline"),
                 "pool_size": len(pool), "built_at": datetime.now().isoformat(timespec="seconds")},
    }
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    with open(cache_path, "wb") as f:
        pickle.dump(data, f)
    print(f"[data] 缓存已保存 {cache_path}（{round(time.time() - t0, 1)}s）", flush=True)
    return data


def load_data(keys, cache_path, rebuild=False):
    if not rebuild and os.path.exists(cache_path):
        with open(cache_path, "rb") as f:
            data = pickle.load(f)
        if data.get("unlock_pack"):
            core.install_unlock_pack(data["unlock_pack"])
        print(f"[data] 使用缓存 {cache_path}", flush=True)
        return data
    return build_data(keys, cache_path)


# ---------------- 回测评估 ----------------

class Evaluator:
    def __init__(self, data):
        self.data = data
        self.cache = {}
        self.runs = 0

    def run(self, params, dates, sim_over=None, log=False):
        """params: dict of screen overrides (breakout_pct 用百分比，如 3.0)"""
        key = (tuple(sorted(params.items())), dates[0], dates[-1],
               tuple(sorted((sim_over or {}).items())))
        if key in self.cache:
            return self.cache[key]
        sp = dict(BASE_SCREEN)
        sp["breakout_near_pct"] = float(params.get("breakout_pct", sp["breakout_near_pct"] * 100)) / 100.0
        sp["j_threshold"] = params.get("j_threshold", sp["j_threshold"])
        sp["max_3day_gain"] = params.get("max_3day_gain", sp["max_3day_gain"])
        sp["max_day_gain"] = params.get("max_day_gain", sp["max_day_gain"])
        p = dict(BASE_SIM)
        p["sim_days"] = len(dates)
        p.update({k: v for k, v in params.items() if k in p})
        p.update(sim_over or {})
        t0 = time.time()
        r = st.run_simulation(
            self.data["trade_days"], self.data["pool"], self.data["hist"], self.data["reduction"],
            sim_params=p, screen_params=sp, sim_dates=dates,
        )
        self.runs += 1
        sells = [t for t in r.get("trade_log", []) if t.get("方向") == "SELL"]
        pnls = [float(t.get("盈亏%", 0.0)) for t in sells]
        m = {
            "ret": round(float(r["total_return"]), 2),
            "dd": round(float(r["max_drawdown"]), 2),
            "trades": int(r["trades"]),
            "win": round(float(r["win_rate"]), 1),
            "expo": sum(1 for x in r["equity_curve"] if x.get("positions", 0) > 0),
            "avg_pnl": round(sum(pnls) / len(pnls), 2) if pnls else None,
            "days": len(dates),
        }
        self.cache[key] = m
        if log:
            print(f"  [run {self.runs}] {params} -> {m['ret']:+.2f}% dd {m['dd']}% n {m['trades']} "
                  f"win {m['win']}% ({round(time.time() - t0, 1)}s)", flush=True)
        return m


def _sel_score(m):
    if not m or m["trades"] < MIN_TRADES_SELECT:
        return None
    return m["ret"] - DD_PENALTY * m["dd"]


# ---------------- 优化流程 ----------------

def optimize(data, log=print):
    ev = Evaluator(data)
    dates = data["sim_dates"]
    cut = max(10, int(len(dates) * 2 / 3))
    train, test = dates[:cut], dates[cut:]
    baseline_params = {"j_threshold": 80, "sell_high_open_1_pct": 5.0, "sell_high_open_2_pct": 2.0,
                       "breakout_pct": 3.0, "max_3day_gain": 7.0, "max_day_gain": 3.0}
    base_train = ev.run(baseline_params, train)
    base_test = ev.run(baseline_params, test)
    base_full = ev.run(baseline_params, dates)
    log(f"[baseline] 训练 {base_train} ｜ 样本外 {base_test} ｜ 全区间 {base_full}")

    # 4 组参数：候选全部列出（每组都包含基线值），逐组坐标下降
    groups = [
        ("j_threshold", "KDJ J 上限", [60, 65, 70, 75, 80, 85, 90]),
        ("sell_high_open", "高开卖出阈值(ho1,ho2)", [(3, 1), (3, 2), (4, 1), (4, 2), (4, 3),
                                                (5, 1), (5, 2), (5, 3), (5, 4),
                                                (6, 2), (6, 3), (6, 4), (7, 3), (7, 4)]),
        ("breakout_pct", "面临突破阈值%", [0.5, 1.0, 2.0, 3.0, 4.0, 5.0]),
        ("gain_pair", "前3日上限×当日上限", [(5, 2), (5, 3), (7, 2), (7, 3), (7, 4), (9, 3), (9, 4)]),
    ]

    def to_overrides(cur, extra=None):
        o = {"j_threshold": cur["j_threshold"],
             "sell_high_open_1_pct": cur["sell_high_open_1_pct"],
             "sell_high_open_2_pct": cur["sell_high_open_2_pct"],
             "breakout_pct": cur["breakout_pct"],
             "max_3day_gain": cur["max_3day_gain"],
             "max_day_gain": cur["max_day_gain"]}
        if extra:
            o.update(extra)
        return o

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

    cur = dict(baseline_params)
    stages = []
    for gname, label, values in groups:
        rows = []
        for v in values:
            cand = apply_value(cur, gname, v)
            m = ev.run(to_overrides(cand), train)
            rows.append({"value": v, "train": m})
        # 邻域平滑分（只对可评分且笔数达标的候选）
        for i, row in enumerate(rows):
            sc = _sel_score(row["train"])
            if sc is None:
                row["smoothed"] = None
                continue
            parts = [sc]
            for w in values:
                if w == row["value"]:
                    continue
                if isinstance(w, tuple):
                    near = (abs(w[0] - row["value"][0]) <= 1 and abs(w[1] - row["value"][1]) <= 1)
                else:
                    near = abs(w - row["value"]) <= (5 if gname in ("j_threshold",) else
                                                      (1.0 if gname == "breakout_pct" else 2.0))
                if not near:
                    continue
                j = values.index(w)
                s2 = _sel_score(rows[j]["train"])
                if s2 is not None:
                    parts.append(s2)
            row["smoothed"] = round(sum(parts) / len(parts), 3)
        valid = [r for r in rows if r["smoothed"] is not None]
        if valid:
            best = max(valid, key=lambda r: (r["smoothed"], -r["train"]["dd"]))
            chosen = best["value"]
        else:
            best, chosen = None, None
        if chosen is None:
            stages.append({"key": gname, "label": label, "rows": rows, "selected": None,
                           "note": "内样本无候选达到最少成交笔数，保持基线"})
            log(f"[stage] {label}: 无有效候选，保持基线")
            continue
        cur = apply_value(cur, gname, chosen)
        raw_best = max((r for r in rows if r["train"]["trades"] >= MIN_TRADES_SELECT),
                       key=lambda r: r["train"]["ret"], default=None)
        stages.append({
            "key": gname, "label": label, "rows": rows, "selected": chosen,
            "raw_best": raw_best["value"] if raw_best else None,
            "note": "按邻域平滑分选型（非单点最高收益）",
        })
        log(f"[stage] {label}: 选中 {chosen}（单点最高 {raw_best['value'] if raw_best else '-'}）")

    # 组合结果
    opt_train = ev.run(to_overrides(cur), train)
    opt_test = ev.run(to_overrides(cur), test)
    opt_full = ev.run(to_overrides(cur), dates)
    stress = {
        "slip_0.2%": ev.run(to_overrides(cur), test, sim_over={"slippage_pct": 0.002}),
        "slip_0.3%": ev.run(to_overrides(cur), test, sim_over={"slippage_pct": 0.003}),
    }
    base_stress = {
        "slip_0.2%": ev.run(baseline_params, test, sim_over={"slippage_pct": 0.002}),
        "slip_0.3%": ev.run(baseline_params, test, sim_over={"slippage_pct": 0.003}),
    }

    # 验收（全部满足才 apply）
    checks = [
        {"name": "样本外正收益", "ok": opt_test["ret"] > 0,
         "detail": f"样本外 {opt_test['ret']:+.2f}%"},
        {"name": "样本外笔数达标", "ok": opt_test["trades"] >= MIN_TRADES_TEST,
         "detail": f"{opt_test['trades']} 笔（要求 ≥{MIN_TRADES_TEST}）"},
        {"name": "样本外优于基线", "ok": opt_test["ret"] > base_test["ret"],
         "detail": f"优化 {opt_test['ret']:+.2f}% vs 基线 {base_test['ret']:+.2f}%"},
        {"name": "全区间笔数≥15", "ok": opt_full["trades"] >= 15,
         "detail": f"{opt_full['trades']} 笔"},
        {"name": "成本加压仍为正（滑点0.2%）", "ok": stress["slip_0.2%"]["ret"] > 0,
         "detail": f"{stress['slip_0.2%']['ret']:+.2f}%"},
    ]
    passed = all(c["ok"] for c in checks)

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "engine": "scripts/param_optimizer.py",
        "method": "逐组坐标下降（4 组执行参数）+ 邻域平滑选型 + 样本外单次验收 + 成本加压",
        "data": {
            "start": dates[0], "end": dates[-1], "days": len(dates),
            "train": [train[0], train[-1], len(train)],
            "test": [test[0], test[-1], len(test)],
            "pool": len(data["pool"]),
            "caveat": "候选池/主线/减持为运行日快照，非逐日 point-in-time；换日运行结果会变化",
        },
        "baseline_params": baseline_params,
        "optimized_params": cur,
        "baseline": {"train": base_train, "test": base_test, "full": base_full, "stress": base_stress},
        "optimized": {"train": opt_train, "test": opt_test, "full": opt_full, "stress": stress},
        "stages": stages,
        "acceptance": {"passed": passed, "checks": checks},
        "recommendation": "apply" if passed else "hold",
        "hold_reason": "" if passed else "样本外未全部通过验收：数值不足以证明优于基线，建议保持系统预设；可先应用做观察，但不作为默认推荐",
        "note": "不构成投资建议；仅为历史数据上的参数稳定性检验",
    }
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--cache", default=DEFAULT_CACHE)
    ap.add_argument("--report", default=REPORT_PATH)
    args = ap.parse_args()
    keys = _load_keys()
    if not keys.get("TUSHARE_TOKEN"):
        raise SystemExit("未找到 TUSHARE_TOKEN（Secret.txt 或环境变量）")
    data = load_data(keys, args.cache, rebuild=args.rebuild)
    report = optimize(data)
    with open(args.report, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(json.dumps({
        "optimized_params": report["optimized_params"],
        "test": report["optimized"]["test"],
        "full": report["optimized"]["full"],
        "passed": report["acceptance"]["passed"],
        "recommendation": report["recommendation"],
    }, ensure_ascii=False, indent=1))
    print(f"[done] 报告已写入 {args.report}")


if __name__ == "__main__":
    main()
