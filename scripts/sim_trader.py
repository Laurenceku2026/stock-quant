#!/usr/bin/env python
"""
历史回溯模拟盘（纯标准库，复用 signal_core 的候选池 / 日线 / 6 条件筛选）

与「用户选股」「ECS 实时监控」共用同一套可输入预设：
  - 6 条件选股 + 只做主线龙头（由 Stock_app.run_simulator 过滤候选池）
  - 短线买卖规则：高开分笔卖 / 站不稳均价线卖 / 次日不涨停 / 放量滞涨 / J 高位回落 / 硬止损止盈 / 到期
  - T+1，买入按次日开盘价（可选信号日收盘价），计入滑点/佣金/印花税
  - 100 股一手，单票仓位上限 + 单笔风险 <= 总资金 3%
  - 日线不含盘中分时均价与涨停封单，相关卖点按日线可观测字段近似，已在页面注明
"""

import signal_core as core

DEFAULT_SIM_PARAMS = {
    "start_cash": 50000.0,
    "sim_days": 60,
    "max_positions": 5,
    "position_pct": 0.20,
    "max_new_per_day": 2,
    "stop_loss_pct": 0.05,
    "take_profit_pct": 0.20,
    "max_hold_days": 20,
    "buy_on": "next_open",
    "slippage_pct": 0.001,
    "commission_rate": 0.00025,
    "min_commission": 5.0,
    "stamp_tax_rate": 0.0005,
    "t_plus_1": True,
    # 短线买卖规则（与实时监控一致，预设可输入）
    "short_rules": True,
    "sell_high_open_1_pct": 5.0,
    "sell_high_open_2_pct": 2.0,
    "sell_turnover_pct": 15.0,
    "sell_stall_pct": 3.0,
    "sell_j_high": 100.0,
    "risk_off": True,
    "no_chase_zt": True,
    "single_risk_pct": 3.0,
    "buy_min_open_pct": 3.0,
}

DEFAULT_SCREEN_PARAMS = {
    "year_ma": core.YEAR_MA,
    "half_ma": core.HALF_YEAR_MA,
    "breakout_near_pct": core.BREAKOUT_NEAR_PCT,
    "min_streak": core.MIN_MACD_STREAK,
    "j_threshold": core.KDJ_J_THRESHOLD,
    "check_reduction": True,
    "check_unlock": True, "unlock_days": 30,
    "max_3day_gain": 7.0, "max_day_gain": 3.0,
    "strict_mode": True, "min_score": 5, "macd_strict": False,
}


def _buy_commission(amount, p):
    return max(amount * p["commission_rate"], p["min_commission"])


def _sell_cost(amount, p):
    return _buy_commission(amount, p) + amount * p["stamp_tax_rate"]


def pick_signals(hist, pool, reduction_codes, trade_date, screen_params=None, max_items=10):
    """用截至 trade_date 之前（不含当日）的数据挑选符合 6 条件的股票"""
    sp = dict(DEFAULT_SCREEN_PARAMS)
    if screen_params:
        sp.update(screen_params)
    year_ma = int(sp["year_ma"])
    unlock_set = set()
    if sp.get("check_unlock", True):
        unlock_set = core.get_unlock_codes(trade_date, int(sp.get("unlock_days", 30)))
        if unlock_set is None:
            return []
    out = []
    for code, bars in hist.items():
        past = [b for b in bars if b["date"] < trade_date]
        if len(past) < year_ma:
            continue
        if (sp["check_reduction"] and code in reduction_codes) or code in unlock_set:
            continue
        closes = [b["close"] for b in past]
        ok1, ma_desc = core.condition1_ma(
            past, year_ma, int(sp["half_ma"]), float(sp["breakout_near_pct"])
        )
        if not ok1:
            continue
        sc = core.score_candidate(
            past, min_streak=int(sp["min_streak"]),
            j_threshold=float(sp["j_threshold"]),
            max_3day_gain=float(sp.get("max_3day_gain", 7.0)),
            max_day_gain=float(sp.get("max_day_gain", 3.0)),
            year_ma=year_ma,
            macd_strict=bool(sp.get("macd_strict", False)),
        )
        if not sc:
            continue
        if sp.get("strict_mode", False):
            if not (sc["macd_ok"] and sc["j_ok"] and sc["gain_ok"]):
                continue
        elif sc["score"] < int(sp.get("min_score", 5)):
            continue
        info = pool.get(code, {})
        out.append({
            "code": code,
            "name": info.get("name") or code.split(".")[0],
            "close": past[-1]["close"],
            "ma_desc": ma_desc,
            "macd_streak": sc["macd_streak"],
            "j": sc["j"],
            "gain_3d": sc["gain_3d"], "gain_day": sc["gain_day"], "unlock_clear": True,
            "score": sc["score"], "quality_score": sc["score"],
            "rating": sc["rating"], "grade": sc["grade"], "buy_type": sc["buy_type"],
            "is_leader": bool(info.get("is_leader")), "hot_sectors": info.get("hot_sectors"),
            "is_ma": info.get("is_ma"),
            "source": " · ".join(
                ([("热点:" + "/".join(sorted(info.get("hot_sectors") or set())[:2]))]
                 if info.get("hot_sectors") else [])
                + (["并购题材"] if info.get("is_ma") else [])
                + (["龙头股"] if info.get("is_leader") else [])
            ),
        })
    core.apply_rating(out, strict_mode=bool(sp.get("strict_mode", False)))
    return out[:max_items]


def _kdj_j(bars):
    if len(bars) < 9:
        return None
    return core.kdj_j_arr([b["high"] for b in bars], [b["low"] for b in bars], [b["close"] for b in bars], 9)


def run_simulation(
    trade_days,
    pool,
    hist,
    reduction_codes,
    *,
    sim_params=None,
    screen_params=None,
    logger=None,
    sim_dates=None,
    progress=None,
):
    """执行模拟盘，返回绩效指标、净值曲线、交易明细、当前持仓
    progress: 可选回调 (pct:int, text:str)，用于页面逐日回测进度条（0-100）
    """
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
    short_rules = bool(p.get("short_rules", True))
    ho1 = float(p.get("sell_high_open_1_pct", 5.0))
    ho2 = float(p.get("sell_high_open_2_pct", 2.0))
    hs_th = float(p.get("sell_turnover_pct", 15.0))
    stall_pct = float(p.get("sell_stall_pct", 3.0))
    j_high = float(p.get("sell_j_high", 100.0))
    no_chase_zt = bool(p.get("no_chase_zt", True))
    single_risk = float(p.get("single_risk_pct", 3.0))

    all_days = list(trade_days)
    sim_date_list = list(sim_dates) if sim_dates else all_days[-sim_days:]
    if len(all_days) < int(sp["year_ma"]) + 5:
        return {"error": "交易日不足，无法计算年线"}

    bar_map = {code: {b["date"]: b for b in bars} for code, bars in hist.items()}
    sorted_bars = {code: sorted(bars, key=lambda x: x["date"]) for code, bars in hist.items()}

    cash = start_cash
    positions = []
    trade_log = []
    equity_curve = []
    signals_count = 0
    peak = start_cash
    max_drawdown = 0.0
    consecutive_losses = 0
    cooldown_days = 0

    n_sim_days = max(1, len(sim_date_list))
    for day_idx, d in enumerate(sim_date_list):
        if progress:
            try:
                progress(
                    min(99, int(day_idx / n_sim_days * 100)),
                    f"正在逐日回测 {d}（第 {day_idx + 1}/{n_sim_days} 个交易日）…",
                )
            except Exception:
                pass
        # ---- 1) 当日持仓退出（高开分笔卖 > 止损 > 止盈 > 短线拥挤度/不涨停 > 到期）----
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
            open_gap = (b["open"] / buy_price - 1) * 100
            day_pct = (b["close"] / b["open"] - 1) * 100
            vol_list = [x["vol"] for x in sorted_bars.get(code, []) if x["date"] <= d and x["vol"] > 0][-21:]
            avg_vol = sum(vol_list[:-1]) / max(1, len(vol_list) - 1) if len(vol_list) > 1 else 0
            vol_ratio = (b["vol"] / avg_vol) if avg_vol > 0 else 0
            reason = None
            raw_price = None
            exec_time = "15:00"  # 默认按收盘价成交（不涨停/滞涨/J回落/到期等），时间标 15:00
            if short_rules:
                if open_gap >= ho1:
                    reason, raw_price = f"高开≥{ho1:.0f}%分两笔卖", b["open"]
                    exec_time = "09:30"
                elif ho2 <= open_gap < ho1 and b["close"] < b["open"]:
                    reason, raw_price = f"高开{ho2:.0f}%-{ho1:.0f}%站不稳均价线", b["close"]
            if reason is None:
                if b["low"] <= buy_price * (1 - stop_loss_pct):
                    reason, raw_price = "止损", min(b["open"], buy_price * (1 - stop_loss_pct))
                    # 开盘即跌破止损按开盘价成交(09:30)，否则为盘中触及止损价（日线无法确定具体时点）
                    exec_time = "09:30" if b["open"] <= buy_price * (1 - stop_loss_pct) else "盘中"
                elif b["high"] >= buy_price * (1 + take_profit_pct):
                    reason, raw_price = "止盈", max(b["open"], buy_price * (1 + take_profit_pct))
                    exec_time = "09:30" if b["open"] >= buy_price * (1 + take_profit_pct) else "盘中"
            if reason is None and short_rules:
                hs_est = float(b.get("turnover_rate") or 0)
                if hs_est > hs_th and day_pct < stall_pct:
                    reason, raw_price = f"高位滞涨(换手>{hs_th:.0f}%涨幅<{stall_pct:.0f}%)", b["close"]
                elif day_pct < 9.5:
                    reason, raw_price = "次日不涨停", b["close"]
                elif vol_ratio > 2.0 and day_pct < stall_pct:
                    reason, raw_price = f"放量滞涨(量比{vol_ratio:.1f}涨幅<{stall_pct:.0f}%)", b["close"]
                else:
                    past = [x for x in sorted_bars.get(code, []) if x["date"] <= d][-30:]
                    js = _kdj_j(past)
                    if js and len(js) >= 2 and js[-2] > j_high and js[-1] < js[-2]:
                        reason, raw_price = "J高位回落", b["close"]
            if reason is None and held >= max_hold_days:
                reason, raw_price = "到期", b["close"]
            if reason is None:
                remaining.append(pos)
                continue
            sell_price = raw_price * (1 - slippage_pct)
            amount = sell_price * pos["shares"]
            fee = _sell_cost(amount, p)
            cash += amount - fee
            pnl = (sell_price - buy_price) * pos["shares"] - fee - pos["buy_fee"]
            buy_time_txt = f"{pos['buy_date']} {pos.get('buy_time', '09:30')}"
            trade_log.append({
                "方向": "SELL", "买入时间": buy_time_txt, "卖出时间": f"{d} {exec_time}",
                "代码": code, "名称": pos["name"], "股数": pos["shares"],
                "买入价": round(buy_price, 2), "卖出价": round(sell_price, 2),
                "盈亏": round(pnl, 2),
                "盈亏%": round(pnl / (buy_price * pos["shares"] + pos["buy_fee"]) * 100, 2),
                "持有天数": held, "原因": reason,
            })
            consecutive_losses = consecutive_losses + 1 if pnl <= 0 else 0
        positions = remaining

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
        slots = min(max_new_per_day, max_positions - len(positions))
        # 连亏 2 笔降档 50%，连亏 3 笔空仓 1 日（冷却到期后清零连亏计数，避免无成交导致永久锁死）
        if cooldown_days > 0:
            slots = 0
            cooldown_days -= 1
            if cooldown_days == 0:
                consecutive_losses = 0
        elif consecutive_losses >= 3:
            slots = 0
            cooldown_days = 1
        elif consecutive_losses == 2:
            slots = max(0, slots // 2)
        candidates = [s for s in signals if s["code"] not in held_codes]
        to_buy = candidates[:slots]

        # ---- 3) 当日买入 ----
        risk_cap = equity * single_risk / 100.0 / max(stop_loss_pct, 0.01)
        for sig in to_buy:
            code = sig["code"]
            b = bar_map.get(code, {}).get(d)
            if not b:
                continue
            raw_price = b["open"] if p["buy_on"] == "next_open" else sig["close"]
            if raw_price <= 0:
                continue
            if no_chase_zt and (b["open"] / sig["close"] - 1) * 100 >= 9.5:
                continue  # 次日已封死涨停不排板追高
            buy_price = raw_price * (1 + slippage_pct)
            n_buy = len(to_buy)
            alloc = min(cash / max(1, n_buy), equity * position_pct, risk_cap)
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
            buy_time = "09:30" if p["buy_on"] == "next_open" else "15:00"
            positions.append({
                "code": code, "name": sig["name"], "shares": shares,
                "buy_price": buy_price, "buy_fee": fee,
                "buy_date": d, "buy_time": buy_time, "buy_idx": day_idx, "source": sig["source"],
            })
            trade_log.append({
                "方向": "BUY", "买入时间": f"{d} {buy_time}", "卖出时间": "",
                "代码": code, "名称": sig["name"], "股数": shares,
                "买入价": round(buy_price, 2), "卖出价": "",
                "盈亏": "", "盈亏%": "", "持有天数": "",
                "原因": "买入:" + sig["source"] + (
                    f" · {sig.get('rating', '-')}级/潜力{float(sig.get('potential') or 0):.0f}"
                    if sig.get("potential") is not None else ""
                ),
            })

        equity = cash + sum(
            bar_map.get(pos["code"], {}).get(d, {}).get("close", pos["buy_price"]) * pos["shares"]
            for pos in positions
        )
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)
        equity_curve.append({
            "date": d, "equity": round(equity, 2), "cash": round(cash, 2),
            "positions": len(positions), "drawdown%": round((peak - equity) / peak * 100, 2),
        })

    last_day = sim_date_list[-1]
    open_positions = []
    for pos in positions:
        b = bar_map.get(pos["code"], {}).get(last_day, {})
        last_price = b.get("close", pos["buy_price"])
        pnl = (last_price - pos["buy_price"]) * pos["shares"] - pos["buy_fee"]
        open_positions.append({
            "代码": pos["code"], "名称": pos["name"], "股数": pos["shares"],
            "买入价": round(pos["buy_price"], 2), "现价": round(last_price, 2),
            "浮动盈亏": round(pnl, 2),
            "浮动%": round(pnl / (pos["buy_price"] * pos["shares"]) * 100, 2),
            "买入时间": f"{pos['buy_date']} {pos.get('buy_time', '09:30')}",
            "持有天数": len(sim_date_list) - 1 - pos["buy_idx"],
            "来源": pos["source"],
        })

    closed = [t for t in trade_log if t["方向"] == "SELL"]
    wins = [t for t in closed if t["盈亏"] > 0]
    end_equity = equity_curve[-1]["equity"] if equity_curve else start_cash
    if progress:
        try:
            progress(100, f"逐日回测完成，共 {n_sim_days} 个交易日")
        except Exception:
            pass
    log_fn(
        f"模拟盘完成 {sim_date_list[0]}~{last_day} | 起始 {start_cash:.0f} -> 期末 {end_equity:.2f} "
        f"| 收益率 {(end_equity / start_cash - 1) * 100:.2f}% | 交易 {len(closed)} 笔"
    )
    return {
        "start_cash": start_cash,
        "end_equity": end_equity,
        "total_return": (end_equity / start_cash - 1) * 100,
        "max_drawdown": max_drawdown * 100,
        "trades": len(closed),
        "wins": len(wins),
        "win_rate": (len(wins) / len(closed) * 100) if closed else 0.0,
        "signals_count": signals_count,
        "period": f"{sim_date_list[0]} ~ {last_day}",
        "equity_curve": equity_curve,
        "trade_log": trade_log,
        "positions": open_positions,
    }
