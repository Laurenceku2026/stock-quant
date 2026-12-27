#!/usr/bin/env python
"""
ECS 常驻实时模拟盘引擎（A股）

架构：
  - 富途 OpenD(127.0.0.1:11111) 提供 A 股盘中实时快照（每 30 秒）
  - Tushare HTTP 提供热点板块候选池、历史日线与减持公告（每日开盘前刷新并缓存）
  - Supabase 保存各用户账户/持仓/成交/净值；service_role 绕过 RLS
  - 盘中实时把「历史日线 + 当日实时价」拼成当日 bar，计算 5 条件，
    满足即模拟买入；持仓触及止损/止盈/到期即模拟卖出（T+1）

运行：
  FUTU_HOST=127.0.0.1 FUTU_PORT=11111 \
  SUPABASE_URL=... SUPABASE_SECRET_KEY=... TUSHARE_TOKEN=... \
  python scripts/live_sim_engine.py
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import signal_core as core
import sim_trader

BEIJING_TZ = timezone(timedelta(hours=8))
CACHE_DIR = os.environ.get("SIM_CACHE_DIR", "/opt/ashare-live-sim/cache")
SCAN_INTERVAL = int(os.environ.get("SIM_SCAN_INTERVAL", "30"))
BUY_SCAN_INTERVAL = int(os.environ.get("SIM_BUY_SCAN_INTERVAL", "300"))
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or os.environ.get("SUPABASE_STOCK_URL") or "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_STOCK_SECRET_KEY") or ""
FUTU_HOST = os.environ.get("FUTU_HOST", "127.0.0.1")
FUTU_PORT = int(os.environ.get("FUTU_PORT", "11111"))


def log(msg):
    print(f"[{datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def today_str():
    return datetime.now(BEIJING_TZ).strftime("%Y%m%d")


def is_trading_now():
    now = datetime.now(BEIJING_TZ)
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return (570 <= m <= 690) or (780 <= m <= 900)


def to_futu(code):
    num, ex = str(code).split(".")
    return f"{ex}.{num}"


def to_tushare(code):
    ex, num = str(code).split(".")
    return f"{num}.{ex}"


# ==================== Supabase REST ====================

def sb_request(method, path, data=None, prefer=None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("缺少 SUPABASE_URL / SUPABASE_SECRET_KEY")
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
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"Supabase {method} {path} -> {e.code}: {err}")


def sb_get(path):
    return sb_request("GET", path) or []


def sb_upsert(table, data, on_conflict):
    return sb_request("POST", f"{table}?on_conflict={on_conflict}", data,
                      prefer="resolution=merge-duplicates,return=representation")


def sb_insert(table, data):
    return sb_request("POST", table, data, prefer="return=representation")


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
    p = _cache_path(name)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, p)


# ==================== 富途实时行情 ====================

_FUTU_CTX = None
_SUBSCRIBED = set()


def futu_context():
    global _FUTU_CTX
    if _FUTU_CTX is not None:
        return _FUTU_CTX
    from futu import OpenQuoteContext
    _FUTU_CTX = OpenQuoteContext(host=FUTU_HOST, port=FUTU_PORT)
    log(f"已连接富途 OpenD {FUTU_HOST}:{FUTU_PORT}")
    return _FUTU_CTX


def futu_close():
    global _FUTU_CTX, _SUBSCRIBED
    if _FUTU_CTX is not None:
        try:
            _FUTU_CTX.close()
        except Exception:
            pass
    _FUTU_CTX = None
    _SUBSCRIBED = set()


def get_futu_quotes(tushare_codes):
    """返回 {ts_code: {open,high,low,close,prev_close,vol}}，分批订阅/取价，失败返回空 dict"""
    codes = sorted(set(to_futu(c) for c in tushare_codes if c and "." in str(c)))
    if not codes:
        return {}
    batch_size = 100
    try:
        from futu import RET_OK, SubType
        ctx = futu_context()
        new_codes = sorted(set(codes) - _SUBSCRIBED)
        for i in range(0, len(new_codes), batch_size):
            batch = new_codes[i:i + batch_size]
            ret, msg = ctx.subscribe(batch, [SubType.QUOTE], subscribe_push=False)
            if ret != RET_OK:
                log(f"⚠️ 富途订阅失败({len(batch)}只): {str(msg)[:120]}")
                return {}
            _SUBSCRIBED.update(batch)
        if new_codes:
            time.sleep(0.8)  # 富途订阅异步生效，稍等再取快照
        out = {}
        for i in range(0, len(codes), batch_size):
            batch = codes[i:i + batch_size]
            ret, df = ctx.get_stock_quote(batch)
            if ret != RET_OK or df is None or len(df) == 0:
                continue
            records = df.to_dict("records") if hasattr(df, "to_dict") else df
            for r in records:
                code = r.get("code")
                if not code:
                    continue
                try:
                    last = float(r.get("last_price") or 0)
                    if last <= 0:
                        continue
                    out[to_tushare(code)] = {
                        "open": float(r.get("open_price") or last),
                        "high": float(r.get("high_price") or last),
                        "low": float(r.get("low_price") or last),
                        "close": last,
                        "prev_close": float(r.get("prev_close_price") or last),
                        "vol": float(r.get("volume") or 0),
                    }
                except (TypeError, ValueError):
                    continue
        return out
    except Exception as e:
        log(f"⚠️ 富途实时行情异常（将重连）: {str(e)[:120]}")
        futu_close()
        return {}


def probe_futu_a_share():
    """启动时自检：确认富途 OpenD 已开通 A 股行情权限"""
    q = get_futu_quotes(["600519.SH"])
    ok = "600519.SH" in q
    log(f"富途 A 股实时行情自检: {'✅ 正常 ' + str(q['600519.SH']['close']) if ok else '❌ 不可用（请确认 OpenD 已开通沪深行情）'}")
    return ok


# ==================== 每日候选池与历史日线 ====================

def refresh_daily_data(force=False):
    """每日刷新候选池、历史日线、减持集合；失败保留上一份缓存"""
    day = today_str()
    cache = load_cache("pool_hist.json")
    if not force and cache and cache.get("day") == day:
        return cache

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
        return cache or {}

    pool = core.build_candidate_pool(trade_days, topn=15, max_members=30, lookback_days=3)
    hist = core.fetch_history(trade_days, pool, 265)
    reduction = sorted(core.get_reduction_codes(trade_days[-1], lookback_days=180))
    # 只保留有足够历史长度的股票，减小缓存体积
    hist = {c: bars for c, bars in hist.items() if len(bars) >= 250}
    data = {
        "day": day,
        "last_trade_day": trade_days[-1],
        "trade_days": trade_days[-5:],
        "pool": {c: {"name": v["name"], "is_ma": v["is_ma"], "is_leader": v["is_leader"],
                     "hot_sectors": sorted(v["hot_sectors"])} for c, v in pool.items()},
        "hist": hist,
        "reduction": reduction,
    }
    save_cache("pool_hist.json", data)
    log(f"每日数据刷新完成: 候选池 {len(pool)} 只 / 有效日线 {len(hist)} 只 / 减持 {len(reduction)} 只")
    return data


def _pool_from_cache(daily, params):
    """按用户参数过滤候选池（热点成分/龙头股/并购题材）"""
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
            }
    return out


def _screen_live(daily, pool, reduction, quotes, params, today):
    """用「历史截至上一交易日 + 今日实时 bar」实时计算 5 条件"""
    sp = {
        "year_ma": int(params.get("year_ma", 250)),
        "half_ma": int(params.get("half_ma", 120)),
        "breakout_near_pct": float(params.get("breakout_pct", 3.0)) / 100.0,
        "min_streak": int(params.get("min_streak", 3)),
        "j_threshold": float(params.get("j_threshold", 80)),
        "check_reduction": bool(params.get("check_reduction", True)),
    }
    year_ma = sp["year_ma"]
    red_set = set(reduction) if sp["check_reduction"] else set()
    hist = daily.get("hist", {})
    out = []
    for code, info in pool.items():
        if code in red_set:
            continue
        q = quotes.get(code)
        if not q:
            continue
        past = [b for b in hist.get(code, []) if b["date"] < today]
        if len(past) < year_ma:
            continue
        # 今日实时 bar 作为最新一根，盘中动态变化
        bars = past + [{"date": today, "open": q["open"], "high": q["high"],
                        "low": q["low"], "close": q["close"], "vol": q["vol"]}]
        closes = [b["close"] for b in bars]
        ok1, ma_desc = core.condition1_ma(bars, year_ma, sp["half_ma"], sp["breakout_near_pct"])
        if not ok1:
            continue
        ok3, streak = core.condition3_macd(closes, sp["min_streak"])
        if not ok3:
            continue
        ok4, j_val = core.condition4_kdj(bars, sp["j_threshold"])
        if not ok4:
            continue
        src = []
        if info.get("hot_sectors"):
            src.append("热点:" + "/".join(sorted(info["hot_sectors"])[:2]))
        if info.get("is_ma"):
            src.append("并购题材")
        if info.get("is_leader"):
            src.append("龙头股")
        out.append({
            "code": code, "name": info.get("name") or code,
            "close": q["close"], "ma_desc": ma_desc,
            "macd_streak": streak, "j": j_val, "source": " · ".join(src),
        })
    out.sort(key=lambda x: (x["macd_streak"], x["close"]), reverse=True)
    return out


# ==================== 单用户扫描与模拟成交 ====================

def _fee_buy(amount, p):
    return max(amount * float(p.get("commission_rate", 0.00025)), float(p.get("min_commission", 5.0)))


def _fee_sell(amount, p):
    return _fee_buy(amount, p) + amount * float(p.get("stamp_tax_rate", 0.0005))


def scan_account(acc, daily, quotes, today):
    """扫描单个用户的模拟账户：先处理止损止盈，再按实时信号买入"""
    user_id = acc["user_id"]
    p = acc.get("params") or {}
    cash = float(acc.get("cash", acc.get("start_cash", 50000)))
    start_cash = float(acc.get("start_cash", 50000))
    positions = sb_get(f"sim_positions?user_id=eq.{urllib.parse.quote(user_id)}")
    slippage = float(p.get("slippage_pct", 0.001))
    stop_loss = float(p.get("stop_loss_pct", 0.08))
    take_profit = float(p.get("take_profit_pct", 0.20))
    max_hold = int(p.get("max_hold_days", 20))
    max_positions = max(1, int(p.get("max_positions", 5)))
    position_pct = min(1.0, max(0.05, float(p.get("position_pct", 0.20))))
    max_new = max(1, int(p.get("max_new_per_day", 2)))
    t_plus_1 = bool(p.get("t_plus_1", True))
    events = []

    # 1) 持仓退出判断（止损优先 > 止盈 > 到期）
    remain = []
    for pos in positions:
        code = pos["ts_code"]
        q = quotes.get(code)
        if not q:
            remain.append(pos)
            continue
        buy_price = float(pos["buy_price"])
        buy_date = str(pos["buy_date"])
        held = (datetime.strptime(today, "%Y%m%d") - datetime.strptime(buy_date, "%Y%m%d")).days
        if t_plus_1 and buy_date >= today:
            remain.append(pos)
            continue
        stop_px = buy_price * (1 - stop_loss)
        target_px = buy_price * (1 + take_profit)
        reason, raw_px = None, None
        if q["low"] <= stop_px:
            reason, raw_px = "止损", min(q["open"], stop_px)
        elif q["high"] >= target_px:
            reason, raw_px = "止盈", max(q["open"], target_px)
        elif held >= max_hold:
            reason, raw_px = "到期", q["close"]
        if reason is None:
            remain.append(pos)
            continue
        sell_px = raw_px * (1 - slippage)
        shares = int(pos["shares"])
        amount = sell_px * shares
        fee = _fee_sell(amount, p)
        cash += amount - fee
        buy_fee = float(pos.get("buy_fee") or 0)
        pnl = (sell_px - buy_price) * shares - fee - buy_fee
        pnl_pct = pnl / (buy_price * shares + buy_fee) * 100
        sb_request("DELETE", f"sim_positions?user_id=eq.{urllib.parse.quote(user_id)}&ts_code=eq.{urllib.parse.quote(code)}")
        sb_insert("sim_trades", {
            "user_id": user_id, "sell_date": today, "buy_date": buy_date,
            "ts_code": code, "name": pos.get("name") or code, "shares": shares,
            "buy_price": round(buy_price, 3), "sell_price": round(sell_px, 3),
            "pnl": round(pnl, 2), "pnl_pct": round(pnl_pct, 2),
            "hold_days": held, "reason": reason,
        })
        events.append(f"卖出 {code} {reason} @{sell_px:.2f} 盈亏{pnl:+.2f}")
    positions = remain

    # 2) 实时 5 条件买入（每 BUY_SCAN_INTERVAL 秒一次，避免频繁换手）
    last_buy = float(p.get("_last_buy_ts") or 0)
    if time.time() - last_buy >= BUY_SCAN_INTERVAL and len(positions) < max_positions:
        pool = _pool_from_cache(daily, p)
        reduction = set(daily.get("reduction") or [])
        signals = _screen_live(daily, pool, reduction, quotes, p, today)
        held_codes = {x["ts_code"] for x in positions}
        equity = cash + sum(
            quotes.get(x["ts_code"], {}).get("close", float(x["buy_price"])) * int(x["shares"])
            for x in positions
        )
        slots = min(max_new, max_positions - len(positions))
        bought = 0
        for sig in signals:
            if bought >= slots:
                break
            code = sig["code"]
            if code in held_codes:
                continue
            buy_px = sig["close"] * (1 + slippage)
            alloc = min(cash / max(1, slots - bought), equity * position_pct)
            shares = int(alloc / (buy_px * 1.001) // 100) * 100
            if shares < 100:
                continue
            amount = buy_px * shares
            fee = _fee_buy(amount, p)
            if amount + fee > cash:
                shares = max(0, int((cash - fee) / buy_px // 100) * 100)
                if shares < 100:
                    continue
                amount = buy_px * shares
                fee = _fee_buy(amount, p)
            cash -= amount + fee
            sb_upsert("sim_positions", {
                "user_id": user_id, "ts_code": code, "name": sig["name"],
                "shares": shares, "buy_price": round(buy_px, 3), "buy_fee": round(fee, 2),
                "buy_date": today, "source": sig["source"],
            }, "user_id,ts_code")
            positions.append({"ts_code": code, "buy_price": buy_px, "shares": shares})
            events.append(f"买入 {code} {sig['name']} {shares}股 @{buy_px:.2f} ({sig['source']})")
            bought += 1
        if bought:
            p = dict(p)
            p["_last_buy_ts"] = time.time()
            sb_request("PATCH", f"sim_accounts?user_id=eq.{urllib.parse.quote(user_id)}", {"params": p})

    # 3) 更新账户现金与当日净值
    equity = cash + sum(
        quotes.get(x["ts_code"], {}).get("close", float(x["buy_price"])) * int(x["shares"])
        for x in positions
    )
    sb_upsert("sim_accounts", {
        "user_id": user_id, "cash": round(cash, 2), "params": p,
        "last_scan_at": datetime.now(BEIJING_TZ).isoformat(), "updated_at": datetime.now(BEIJING_TZ).isoformat(),
    }, "user_id")
    sb_upsert("sim_equity", {
        "user_id": user_id, "trade_date": today, "equity": round(equity, 2),
        "cash": round(cash, 2), "positions": len(positions),
    }, "user_id,trade_date")
    return events


def main():
    if not SUPABASE_URL or not SUPABASE_KEY:
        log("❌ 缺少 SUPABASE_URL / SUPABASE_SECRET_KEY")
        return 1
    if not os.environ.get("TUSHARE_TOKEN"):
        log("❌ 缺少 TUSHARE_TOKEN")
        return 1

    probed = probe_futu_a_share()
    if not probed:
        log("⚠️ 富途 A 股行情不可用，引擎仍启动，待 OpenD 开通后自动恢复")

    daily = refresh_daily_data(force=False)
    log("常驻实时模拟盘引擎已启动，等待交易时段...")
    last_daily_day = daily.get("day")
    last_buy_scan = 0

    while True:
        try:
            now = datetime.now(BEIJING_TZ)
            today = now.strftime("%Y%m%d")
            if daily.get("day") != today or last_daily_day != today:
                daily = refresh_daily_data(force=True)
                last_daily_day = daily.get("day")
            if not is_trading_now():
                time.sleep(30)
                continue

            accounts = sb_get("sim_accounts?enabled=eq.true")
            if not accounts:
                time.sleep(SCAN_INTERVAL)
                continue

            # 汇总所有启用用户需要实时报价的股票，只拉一次行情
            all_codes = set((daily.get("pool") or {}).keys())
            for acc in accounts:
                rows = sb_get(f"sim_positions?user_id=eq.{urllib.parse.quote(acc['user_id'])}&select=ts_code")
                all_codes.update(r["ts_code"] for r in rows if r.get("ts_code"))
            quotes = get_futu_quotes(sorted(all_codes))
            if not quotes:
                time.sleep(SCAN_INTERVAL)
                continue

            for acc in accounts:
                try:
                    events = scan_account(acc, daily, quotes, today)
                    for e in events:
                        log(f"[{acc['user_id'][:8]}] {e}")
                except Exception as e:
                    log(f"⚠️ 用户 {str(acc.get('user_id'))[:8]} 扫描异常: {str(e)[:160]}")
            time.sleep(SCAN_INTERVAL)
        except KeyboardInterrupt:
            log("引擎退出")
            futu_close()
            return 0
        except Exception as e:
            log(f"⚠️ 主循环异常: {str(e)[:160]}，15秒后重试")
            time.sleep(15)


if __name__ == "__main__":
    raise SystemExit(main())
