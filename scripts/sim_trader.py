#!/usr/bin/env python
"""
实时模拟盘（纯标准库，复用 signal_core 的候选池 / 日线 / 5 条件筛选）

规则：
  - T+1，买入按次日开盘价（可选信号日收盘价），卖出按止损/止盈/到期价
  - 信号严格使用截至 T-1 收盘的数据计算，避免未来函数
  - 计入滑点、佣金（最低 5 元）、卖出印花税
  - 100 股一手，等权/上限仓位控制
"""

import signal_core as core

DEFAULT_SIM_PARAMS = {
    "start_cash": 50000.0,
    "sim_days": 60,
    "max_positions": 5,
    "position_pct": 0.20,
    "max_new_per_day": 2,
    "stop_loss_pct": 0.08,
    "take_profit_pct": 0.20,
    "max_hold_days": 20,
    "buy_on": "next_open",
    "slippage_pct": 0.001,
    "commission_rate": 0.00025,
    "min_commission": 5.0,
    "stamp_tax_rate": 0.0005,
    "t_plus_1": True,
}

DEFAULT_SCREEN_PARAMS = {
    "year_ma": core.YEAR_MA,
    "half_ma": core.HALF_YEAR_MA,
    "breakout_near_pct": core.BREAKOUT_NEAR_PCT,
    "min_streak": core.MIN_MACD_STREAK,
    "j_threshold": core.KDJ_J_THRESHOLD,
    "check_reduction": True,
}


def _buy_commission(amount, p):
    return max(amount * p["commission_rate"], p["min_commission"])


def _sell_cost(amount, p):
    return _buy_commission(amount, p) + amount * p["stamp_tax_rate"]


def pick_signals(hist, pool, reduction_codes, trade_date, screen_params=None, max_items=10):
    """用截至 trade_date 之前（不含当日）的数据挑选符合 5 条件的股票"""
    sp = dict(DEFAULT_SCREEN_PARAMS)
    if screen_params:
        sp.update(screen_params)
    year_ma = int(sp["year_ma"])
    out = []
    for code, bars in hist.items():
        # 严格只用 trade_date 之前的 bar，避免未来函数
        past = [b for b in bars if b["date"] < trade_date]
        if len(past) < year_ma:
            continue
        if sp["check_reduction"] and code in reduction_codes:
            continue
        closes = [b["close"] for b in past]
        ok1, ma_desc = core.condition1_ma(
            past, year_ma, int(sp["half_ma"]), float(sp["breakout_near_pct"])
        )
        if not ok1:
            continue
        ok3, streak = core.condition3_macd(closes, int(sp["min_streak"]))
        if not ok3:
            continue
        ok4, j_val = core.condition4_kdj(past, float(sp["j_threshold"]))
        if not ok4:
            continue
        info = pool.get(code, {})
        out.append({
            "code": code,
            "name": info.get("name") or code.split(".")[0],
            "close": past[-1]["close"],
            "ma_desc": ma_desc,
            "macd_streak": streak,
            "j": j_val,
            "source": " · ".join(
                ([("热点:" + "/".join(sorted(info.get("hot_sectors") or set())[:2]))]
                 if info.get("hot_sectors") else [])
                + (["并购题材"] if info.get("is_ma") else [])
                + (["龙头股"] if info.get("is_leader") else [])
            ),
        })
    out.sort(key=lambda x: (x["macd_streak"], x["close"]), reverse=True)
    return out[:max_items]


def run_simulation(
    trade_days,
    pool,
    hist,
    reduction_codes,
    *,
    sim_params=None,
    screen_params=None,
    logger=None,
):
    """执行模拟盘，返回绩效指标、净值曲线、交易明细、当前持仓"""
    p = dict(DEFAULT_SIM_PARAMS)
    if sim_params:
        p.update(sim_params)
    sp = dict(DEFAULT_SCREEN_PARAMS)
    if screen_params:
        sp.update(screen_params)

    log_fn = logger or (lambda msg: None)
    start_cash = float(p["start_cash"])
    sim_days = max(5, int(p["sim_days"]))
    max_positions = max(1, int(p["max_positions"]))
    position_pct = min(1.0, max(0.05, float(p["position_pct"])))
    max_new_per_day = max(1, int(p["max_new_per_day"]))
    stop_loss_pct = float(p["stop_loss_pct"])
    take_profit_pct = float(p["take_profit_pct"])
    max_hold_days = max(1, int(p["max_hold_days"]))
    slippage_pct = float(p["slippage_pct"])
    t_plus_1 = bool(p["t_plus_1"])

    all_days = list(trade_days)
    sim_date_list = all_days[-sim_days:]
    if len(all_days) < int(sp["year_ma"]) + 5:
        return {"error": "交易日不足，无法计算年线"}

    # 按日期建立快速索引
    bar_map = {code: {b["date"]: b for b in bars} for code, bars in hist.items()}

    cash = start_cash
    positions = []
    trade_log = []
    equity_curve = []
    signals_count = 0
    peak = start_cash
    max_drawdown = 0.0

    for day_idx, d in enumerate(sim_date_list):
        # ---- 1) 当日持仓退出（止损优先 > 止盈 > 到期）----
        remaining = []
        for pos in positions:
            code = pos["code"]
            b = bar_map.get(code, {}).get(d)
            if not b:
                remaining.append(pos)
                continue
            held = day_idx - pos["buy_idx"]
            if t_plus_1 and held < 1:
                remaining.append(pos)
                continue
            buy_price = pos["buy_price"]
            stop_price = buy_price * (1 - stop_loss_pct)
            target_price = buy_price * (1 + take_profit_pct)
            reason = None
            raw_price = None
            if b["low"] <= stop_price:
                reason = "止损"
                raw_price = min(b["open"], stop_price)
            elif b["high"] >= target_price:
                reason = "止盈"
                raw_price = max(b["open"], target_price)
            elif held >= max_hold_days:
                reason = "到期"
                raw_price = b["close"]
            if reason is None:
                remaining.append(pos)
                continue
            sell_price = raw_price * (1 - slippage_pct)
            amount = sell_price * pos["shares"]
            fee = _sell_cost(amount, p)
            cash += amount - fee
            pnl = (sell_price - buy_price) * pos["shares"] - fee - pos["buy_fee"]
            trade_log.append({
                "卖出日": d,
                "买入日": pos["buy_date"],
                "代码": code,
                "名称": pos["name"],
                "股数": pos["shares"],
                "买入价": round(buy_price, 2),
                "卖出价": round(sell_price, 2),
                "盈亏": round(pnl, 2),
                "盈亏%": round(pnl / (buy_price * pos["shares"] + pos["buy_fee"]) * 100, 2),
                "持有天数": held,
                "原因": reason,
            })
        positions = remaining

        # 当日总权益（按收盘价估值）
        equity = cash + sum(
            bar_map.get(pos["code"], {}).get(d, {}).get("close", pos["buy_price"]) * pos["shares"]
            for pos in positions
        )
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)

        # ---- 2) 用截至 T-1 收盘数据产生买入信号 ----
        signals = pick_signals(hist, pool, reduction_codes, d, sp, max_items=max_new_per_day * 3)
        signals_count += len(signals)
        held_codes = {pos["code"] for pos in positions}
        candidates = [s for s in signals if s["code"] not in held_codes]
        slots = min(max_new_per_day, max_positions - len(positions))
        to_buy = candidates[:slots]

        # ---- 3) 当日买入 ----
        for sig in to_buy:
            code = sig["code"]
            b = bar_map.get(code, {}).get(d)
            if not b:
                continue
            raw_price = b["open"] if p["buy_on"] == "next_open" else sig["close"]
            if raw_price <= 0:
                continue
            buy_price = raw_price * (1 + slippage_pct)
            n_buy = len(to_buy)
            alloc = min(cash / max(1, n_buy), equity * position_pct)
            shares = int(alloc / (buy_price * 1.001) // 100) * 100
            if shares < 100:
                continue
            amount = buy_price * shares
            fee = _buy_commission(amount, p)
            if amount + fee > cash:
                shares = max(0, int((cash - fee) / buy_price // 100) * 100)
                if shares < 100:
                    continue
                amount = buy_price * shares
                fee = _buy_commission(amount, p)
            cash -= amount + fee
            positions.append({
                "code": code,
                "name": sig["name"],
                "shares": shares,
                "buy_price": buy_price,
                "buy_fee": fee,
                "buy_date": d,
                "buy_idx": day_idx,
                "source": sig["source"],
            })

        # 收盘后净值
        equity = cash + sum(
            bar_map.get(pos["code"], {}).get(d, {}).get("close", pos["buy_price"]) * pos["shares"]
            for pos in positions
        )
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)
        equity_curve.append({
            "date": d,
            "equity": round(equity, 2),
            "cash": round(cash, 2),
            "positions": len(positions),
            "drawdown%": round((peak - equity) / peak * 100, 2),
        })

    last_day = sim_date_list[-1]
    open_positions = []
    for pos in positions:
        b = bar_map.get(pos["code"], {}).get(last_day, {})
        last_price = b.get("close", pos["buy_price"])
        pnl = (last_price - pos["buy_price"]) * pos["shares"] - pos["buy_fee"]
        open_positions.append({
            "代码": pos["code"],
            "名称": pos["name"],
            "股数": pos["shares"],
            "买入价": round(pos["buy_price"], 2),
            "现价": round(last_price, 2),
            "浮动盈亏": round(pnl, 2),
            "浮动%": round(pnl / (pos["buy_price"] * pos["shares"]) * 100, 2),
            "买入日": pos["buy_date"],
            "持有天数": len(sim_date_list) - 1 - pos["buy_idx"],
            "来源": pos["source"],
        })

    wins = [t for t in trade_log if t["盈亏"] > 0]
    end_equity = equity_curve[-1]["equity"] if equity_curve else start_cash
    log_fn(
        f"模拟盘完成 {sim_date_list[0]}~{last_day} | 起始 {start_cash:.0f} -> 期末 {end_equity:.2f} "
        f"| 收益率 {(end_equity / start_cash - 1) * 100:.2f}% | 交易 {len(trade_log)} 笔"
    )
    return {
        "start_cash": start_cash,
        "end_equity": end_equity,
        "total_return": (end_equity / start_cash - 1) * 100,
        "max_drawdown": max_drawdown * 100,
        "trades": len(trade_log),
        "wins": len(wins),
        "win_rate": (len(wins) / len(trade_log) * 100) if trade_log else 0.0,
        "signals_count": signals_count,
        "period": f"{sim_date_list[0]} ~ {last_day}",
        "equity_curve": equity_curve,
        "trade_log": trade_log,
        "positions": open_positions,
    }
