#!/usr/bin/env python
"""管理员本人富途实盘镜像执行器（ECS 端，默认不启用、默认 dry-run）

工作方式：
  - 只读管理员本人在 App 的模拟盘持仓（sim_positions）作为目标持仓；
  - 对比富途真实账户持仓，生成最小买卖差单；
  - 每一笔必须经过 futu_real_guard.check_order() 硬性风控闸门；
  - 凭证零接触：不接受交易密码，解锁必须由管理员本人在 ECS 的 OpenD 侧完成。

安全条件（全部满足才真正下单）：
  1. Supabase real_trading/control.json: mode=futu_real, enabled=True, kill_switch=False
  2. 环境变量 FUTU_REAL_EXECUTE=1（默认不设）
  3. 账户 ID 与 control.account_id 白名单一致
  4. 计划内的每一笔订单通过 check_order

用法：
  python scripts/futu_live_executor.py --once                # 默认 dry-run，只输出计划
  FUTU_REAL_EXECUTE=1 python scripts/futu_live_executor.py --once
  FUTU_REAL_EXECUTE=1 python scripts/futu_live_executor.py --loop --interval 60
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import futu_real_guard as guard

BEIJING_TZ = timezone(timedelta(hours=8))
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or os.environ.get("SUPABASE_STOCK_URL") or "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_STOCK_SECRET_KEY") or ""
FUTU_HOST = os.environ.get("FUTU_HOST", "127.0.0.1")
FUTU_PORT = int(os.environ.get("FUTU_PORT", "11111"))
STATE_FILE = os.environ.get("FUTU_REAL_STATE", "/opt/ashare-live-sim/real_trade_state.json")
IDEMPOTENT_SEC = 90
MAX_ORDERS_PER_RUN = 4
MIN_ORDER_GAP_SEC = 0.08


def log(msg):
    print(f"[{datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def sb_get(path):
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("缺少 SUPABASE_URL / SUPABASE_SECRET_KEY")
    req = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/{path}",
        headers={"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else []


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"recent": []}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = f"{STATE_FILE}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def build_plan(target_map, real_map):
    """根据目标持仓与真实持仓生成最小差异单（先卖后买）。纯函数，可离线测试。"""
    plan = []
    for code, qty in sorted(real_map.items()):
        qty = int(qty or 0)
        tgt = int(target_map.get(code) or 0)
        if qty > tgt:
            plan.append({"code": code, "side": "SELL", "qty": qty - tgt})
    for code, qty in sorted(target_map.items()):
        qty = int(qty or 0)
        cur = int(real_map.get(code) or 0)
        if qty > cur:
            plan.append({"code": code, "side": "BUY", "qty": qty - cur})
    return plan


def _snapshot_map(codes):
    """读取富途实时快照，供风控闸门检查停牌/涨跌停/异常价。"""
    if not codes:
        return {}
    try:
        from futu import OpenQuoteContext, RET_OK
        q = OpenQuoteContext(host=FUTU_HOST, port=FUTU_PORT)
        try:
            ret, df = q.get_market_snapshot(list(codes))
            if ret != RET_OK or df is None:
                return {}
            out = {}
            for _, row in df.iterrows():
                out[str(row.get("code", ""))] = {
                    "last": float(row.get("last_price") or 0),
                    "is_suspended": bool(row.get("is_suspended")),
                    "upper_limit": float(row.get("upper_limit") or 0),
                    "lower_limit": float(row.get("lower_limit") or 0),
                }
            return out
        finally:
            q.close()
    except Exception as e:
        log(f"⚠️ 读取行情快照失败: {str(e)[:120]}")
        return {}


def _futu_account_and_positions(expected_acc_id):
    """只操作白名单账户，绝不遍历或代下其他账户。"""
    from futu import OpenSecTradeContext, TrdMarket, TrdEnv, RET_OK
    ctx = OpenSecTradeContext(filter_trdmarket=TrdMarket.HK, host=FUTU_HOST, port=FUTU_PORT)
    try:
        ret, accs = ctx.get_acc_list(trd_env=TrdEnv.REAL)
        if ret != RET_OK:
            raise RuntimeError(f"get_acc_list 失败（可能未解锁交易）: {accs}")
        target = None
        for _, row in accs.iterrows():
            if str(row.get("acc_id")) == str(expected_acc_id):
                target = row
                break
        if target is None:
            raise RuntimeError(f"白名单账户 {expected_acc_id} 不在账户列表中，拒绝执行")
        acc_id = int(target["acc_id"])
        ret, pos_df = ctx.position_list_query(trd_env=TrdEnv.REAL, acc_id=acc_id)
        if ret != RET_OK:
            raise RuntimeError(f"position_list_query 失败: {pos_df}")
        real_map = {}
        if pos_df is not None:
            for _, row in pos_df.iterrows():
                code = str(row.get("code", ""))
                qty = int(row.get("qty") or 0)
                if code and qty > 0:
                    real_map[code] = qty
        ret, info = ctx.accinfo_query(trd_env=TrdEnv.REAL, acc_id=acc_id)
        cash, equity = 0.0, 0.0
        if ret == RET_OK and info is not None and len(info) > 0:
            cash = float(info.iloc[0].get("cash") or 0)
            equity = float(info.iloc[0].get("total_assets") or 0)
        return ctx, acc_id, real_map, cash, equity
    except Exception:
        ctx.close()
        raise


def run_once(dry_run=True, log_fn=log):
    ctrl = guard.load_control(SUPABASE_URL, SUPABASE_KEY)
    if ctrl.get("kill_switch"):
        log_fn("一键急停生效，跳过本轮")
        return {"status": "kill_switch"}
    if ctrl.get("mode") != "futu_real" or not ctrl.get("enabled"):
        log_fn("实盘未启用（当前 paper 模式），跳过本轮")
        return {"status": "standby"}
    if not ctrl.get("mirror_user_id") or not ctrl.get("account_id"):
        log_fn("缺少 mirror_user_id 或 account_id 白名单，跳过本轮")
        return {"status": "misconfigured"}

    armed = os.environ.get("FUTU_REAL_EXECUTE") == "1"
    if dry_run or not armed:
        log_fn("DRY-RUN：只生成计划与风控判定，不调用真实下单接口")

    try:
        target_rows = sb_get(f"sim_positions?select=ts_code,shares&user_id=eq.{ctrl['mirror_user_id']}")
        target_map = {}
        for row in target_rows:
            code = guard.normalize_code(row.get("ts_code"))
            if code:
                target_map[code] = int(row.get("shares") or 0)

        ctx, acc_id, real_map, cash, equity = _futu_account_and_positions(ctrl["account_id"])
    except Exception as e:
        msg = str(e)[:200]
        log_fn(f"⚠️ 读取账户/持仓失败: {msg}")
        guard.append_audit({"action": "error", "detail": msg}, SUPABASE_URL, SUPABASE_KEY)
        guard.upload_json(guard.CONTROL_OBJECT, {**ctrl, "last_heartbeat": guard.now_iso(), "last_error": msg},
                          SUPABASE_URL, SUPABASE_KEY)
        return {"status": "error", "error": msg}

    try:
        from futu import TrdEnv, TrdSide, OrderType, RET_OK
        plan = build_plan(target_map, real_map)
        quotes = _snapshot_map([o["code"] for o in plan] + list(real_map.keys()))
        state = load_state()
        now_ts = time.time()
        state["recent"] = [r for r in state.get("recent", []) if now_ts - float(r.get("ts", 0)) < IDEMPOTENT_SEC]
        day_buy_count = 0
        results = []
        for item in plan[:MAX_ORDERS_PER_RUN]:
            code = item["code"]
            price = quotes.get(code, {}).get("last") or 0
            if price <= 0:
                results.append({"code": code, "side": item["side"], "status": "rejected", "reason": "无可用最新价"})
                continue
            check_state = {
                "cash": cash, "equity": equity, "positions": real_map,
                "day_buy_count": day_buy_count,
                "day_realized_pnl_pct": float(state.get("day_realized_pnl_pct") or 0),
                "quote": quotes.get(code, {}),
            }
            ok, reason = guard.check_order({"code": code, "side": item["side"], "qty": item["qty"], "price": price},
                                           check_state, ctrl)
            if not ok:
                results.append({"code": code, "side": item["side"], "status": "rejected", "reason": reason})
                guard.append_audit({"action": "reject", "code": code, "side": item["side"],
                                    "qty": item["qty"], "reason": reason}, SUPABASE_URL, SUPABASE_KEY)
                continue
            sig = f"{code}:{item['side']}:{item['qty']}"
            if any(r.get("sig") == sig for r in state["recent"]):
                results.append({"code": code, "side": item["side"], "status": "skipped", "reason": "幂等去重"})
                continue
            if armed:
                ret, data = ctx.place_order(
                    price=price, qty=item["qty"], code=code,
                    trd_side=TrdSide.BUY if item["side"] == "BUY" else TrdSide.SELL,
                    order_type=OrderType.NORMAL, trd_env=TrdEnv.REAL, acc_id=acc_id,
                )
                if ret != RET_OK:
                    results.append({"code": code, "side": item["side"], "status": "failed", "reason": str(data)[:200]})
                    guard.append_audit({"action": "order_failed", "code": code, "side": item["side"],
                                        "qty": item["qty"], "price": price, "reason": str(data)[:200]},
                                       SUPABASE_URL, SUPABASE_KEY)
                    continue
                order_id = str(getattr(data, "values", [{}])[0].get("order_id", "")) if hasattr(data, "values") else str(data)[:120]
                status = "ordered"
                guard.append_audit({"action": "order", "code": code, "side": item["side"],
                                    "qty": item["qty"], "price": price, "order_id": order_id,
                                    "acc_id": acc_id, "mode": "futu_real"}, SUPABASE_URL, SUPABASE_KEY)
            else:
                order_id, status = "", "dry_run"
            state["recent"].append({"sig": sig, "ts": now_ts})
            if item["side"] == "BUY":
                day_buy_count += 1
            results.append({"code": code, "side": item["side"], "qty": item["qty"],
                            "price": price, "status": status, "order_id": order_id, "reason": reason})
            time.sleep(MIN_ORDER_GAP_SEC)
        save_state(state)
        guard.upload_json(guard.CONTROL_OBJECT, {**ctrl, "last_heartbeat": guard.now_iso(), "last_error": ""},
                          SUPABASE_URL, SUPABASE_KEY)
        log_fn(f"本轮完成：计划 {len(plan)} 笔，处理 {len(results)} 笔，账户 {acc_id}，权益 {equity:,.2f}")
        return {"status": "ok", "account_id": acc_id, "equity": equity, "cash": cash,
                "target": target_map, "real": real_map, "results": results}
    finally:
        ctx.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只执行一轮")
    ap.add_argument("--loop", action="store_true", help="常驻循环执行")
    ap.add_argument("--interval", type=int, default=60, help="循环间隔秒")
    args = ap.parse_args()
    if not args.loop:
        run_once(dry_run=os.environ.get("FUTU_REAL_EXECUTE") != "1")
        return 0
    while True:
        try:
            run_once(dry_run=os.environ.get("FUTU_REAL_EXECUTE") != "1")
        except Exception as e:
            log(f"⚠️ 执行异常: {str(e)[:200]}")
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
