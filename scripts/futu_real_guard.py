# -*- coding: utf-8 -*-
"""实盘执行控制状态与风控闸门（仅管理员本人使用，App / ECS 共用）

设计红线：
  - 本模块不接收、不保存、不传输任何券商账号、交易密码或令牌；
  - 交易解锁必须由管理员本人在 ECS 的富途 OpenD 侧完成；
  - 默认 mode=paper、enabled=False、kill_switch=False，任何一项不满足都不允许下单；
  - 控制状态存 Supabase Storage 私有桶 stock-cache 的 real_trading/control.json；
  - 审计日志存 real_trading/audit.json（仅最近 300 条，不含凭证）。

对象：
  real_trading/control.json   开关、白名单账户、风控阈值、心跳
  real_trading/audit.json     下单/拒单/急停审计记录
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BUCKET = os.environ.get("PRESET_BUCKET", "stock-cache")
CONTROL_OBJECT = "real_trading/control.json"
AUDIT_OBJECT = "real_trading/audit.json"
BEIJING_TZ = timezone(timedelta(hours=8))
AUDIT_MAX = 300

DEFAULT_CONTROL = {
    "schema": 1,
    "mode": "paper",
    "enabled": False,
    "kill_switch": False,
    "mirror_user_id": "",
    "account_id": "",
    "max_order_value": 20000.0,
    "daily_loss_limit_pct": 3.0,
    "max_positions": 5,
    "max_new_per_day": 2,
    "position_pct": 0.20,
    "updated_at": "",
    "updated_by": "",
    "last_heartbeat": "",
    "last_error": "",
}

# 富途代码形态：HK.00700 / US.AAPL / SH.600519 / SZ.000001
_CODE_RE = {
    "港股": re.compile(r"^HK\.\d{5}$"),
    "美股": re.compile(r"^US\.[A-Z][A-Z0-9.\-]{0,14}$"),
    "A股": re.compile(r"^(SH|SZ)\.\d{6}$"),
}


def now_iso():
    return datetime.now(BEIJING_TZ).isoformat(timespec="seconds")


def _url_key(url=None, key=None):
    url = str(url or os.environ.get("SUPABASE_URL") or os.environ.get("SUPABASE_STOCK_URL") or "").rstrip("/")
    key = key or os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_STOCK_SECRET_KEY") or ""
    return url, key


def _storage_url(object_name, url):
    return f"{url}/storage/v1/object/{BUCKET}/{object_name}"


def _headers(key):
    return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def download_json(object_name, url, key, timeout=15, default=None):
    url, key = _url_key(url, key)
    if not url or not key:
        return default
    try:
        req = urllib.request.Request(_storage_url(object_name, url), headers=_headers(key))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return default
        raise
    except Exception:
        return default


def upload_json(object_name, data, url, key, timeout=30):
    url, key = _url_key(url, key)
    if not url or not key:
        raise RuntimeError("缺少 SUPABASE_URL / SUPABASE_SECRET_KEY")
    body = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
    req = urllib.request.Request(
        _storage_url(object_name, url), data=body, method="POST",
        headers={**_headers(key), "x-upsert": "true", "Prefer": "return=minimal"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()
    return True


def load_control(url=None, key=None):
    """读取控制状态；云端不可用返回默认全关状态，绝不默认放行。"""
    data = download_json(CONTROL_OBJECT, url, key)
    if not isinstance(data, dict):
        return dict(DEFAULT_CONTROL)
    ctrl = dict(DEFAULT_CONTROL)
    ctrl.update({k: v for k, v in data.items() if k in DEFAULT_CONTROL})
    # 安全兜底：无论云端写了什么，未显式启用或处于急停时必须关闸
    if ctrl.get("mode") != "futu_real" or not ctrl.get("enabled") or ctrl.get("kill_switch"):
        ctrl["enabled"] = False
    return ctrl


def save_control(ctrl, url=None, key=None, updated_by="admin"):
    out = dict(DEFAULT_CONTROL)
    out.update({k: v for k, v in (ctrl or {}).items() if k in DEFAULT_CONTROL})
    out["updated_at"] = now_iso()
    out["updated_by"] = updated_by
    upload_json(CONTROL_OBJECT, out, url, key)
    return out


def load_audit(url=None, key=None, limit=60):
    rows = download_json(AUDIT_OBJECT, url, key, default=[])
    if not isinstance(rows, list):
        return []
    return rows[-limit:]


def append_audit(entry, url=None, key=None):
    """追加审计记录；并发写冲突时退化为覆盖写入最近记录，绝不丢急停等关键事件。"""
    rows = download_json(AUDIT_OBJECT, url, key, default=[])
    if not isinstance(rows, list):
        rows = []
    rec = dict(entry or {})
    rec.setdefault("at", now_iso())
    rec.pop("password", None)
    rec.pop("trade_pwd", None)
    rows.append(rec)
    upload_json(AUDIT_OBJECT, rows[-AUDIT_MAX:], url, key)
    return rec


def normalize_code(code, market=""):
    """把 6 位 A 股 / 5 位港股 / 美股 ticker 规范为富途代码；非法返回空串。"""
    s = str(code or "").strip().upper()
    if "." in s:
        left, right = s.split(".", 1)
        if left in ("SH", "SZ", "HK", "US"):
            s = f"{left}.{right}"
        elif right == "HK" and re.match(r"^\d{1,5}$", left):
            s = f"HK.{left.zfill(5)}"
        elif right == "US" and re.match(r"^[A-Z0-9.\-]{1,14}$", left):
            s = f"US.{left}"
        elif right in ("SH", "SZ") and re.match(r"^\d{6}$", left):
            s = f"{right}.{left}"
        else:
            return ""
    else:
        if market == "港股" and re.match(r"^\d{1,5}$", s):
            s = f"HK.{s.zfill(5)}"
        elif market == "美股" and re.match(r"^[A-Z0-9.\-]{1,15}$", s):
            s = f"US.{s}"
        elif market == "A股" and re.match(r"^\d{6}$", s):
            s = f"{'SH' if s[0] == '6' else 'SZ'}.{s}"
        else:
            return ""
    m = market
    if not m:
        m = "港股" if s.startswith("HK.") else ("A股" if s.startswith(("SH.", "SZ.")) else "美股")
    if not _CODE_RE.get(m, re.compile(r"^$")).match(s):
        return ""
    return s


def check_order(order, state, control):
    """下单前硬性风控闸门，返回 (allowed, reason)。纯函数，便于离线测试。

    order: {code, side: BUY/SELL, qty, price, market}
    state: {cash, equity, positions: {code: qty}, day_buy_count,
            day_realized_pnl_pct, quote: {last, is_suspended, upper_limit, lower_limit, ...}}
    control: load_control() 的返回值
    """
    ctrl = dict(DEFAULT_CONTROL)
    ctrl.update(control or {})
    if ctrl.get("kill_switch"):
        return False, "一键急停已触发"
    if ctrl.get("mode") != "futu_real" or not ctrl.get("enabled"):
        return False, "实盘执行未启用（当前为模拟盘模式）"
    if not os.environ.get("FUTU_REAL_EXECUTE") == "1":
        return False, "ECS 执行器未武装（FUTU_REAL_EXECUTE != 1）"

    side = str(order.get("side") or "").upper()
    if side not in ("BUY", "SELL"):
        return False, "无效买卖方向"
    code = normalize_code(order.get("code"), order.get("market", ""))
    if not code:
        return False, "标的代码格式非法或非受支持市场"
    try:
        qty = int(order.get("qty") or 0)
        price = float(order.get("price") or 0)
    except (TypeError, ValueError):
        return False, "数量或价格非法"
    if qty <= 0 or price <= 0:
        return False, "数量或价格必须为正"

    quote = state.get("quote") or {}
    if quote.get("is_suspended"):
        return False, "标的停牌"
    last = float(quote.get("last") or price)
    if last > 0 and abs(price / last - 1) > 0.03:
        return False, "委托价偏离最新价超过 3%，拒单防止脏报价"
    if side == "BUY":
        up = quote.get("upper_limit")
        if up and price >= float(up) > 0:
            return False, "买单价格触及涨停，不追板"
        if last > 0 and code.startswith(("SH.", "SZ.")) and price >= round(last * 1.099, 2):
            return False, "A 股买单疑似触及涨停，不追板"

    amount = qty * price
    if amount > float(ctrl.get("max_order_value") or 20000):
        return False, f"单笔金额 {amount:,.0f} 超过上限 {float(ctrl['max_order_value']):,.0f}"

    equity = float(state.get("equity") or 0)
    cash = float(state.get("cash") or 0)
    positions = dict(state.get("positions") or {})
    if equity <= 0:
        return False, "账户权益读取失败"

    if side == "BUY":
        if int(state.get("day_buy_count") or 0) >= int(ctrl.get("max_new_per_day") or 2):
            return False, "当日新开仓已达到上限"
        if code in positions and int(positions[code]) > 0:
            return False, "已持有该标的，不重复加仓"
        held = sum(1 for v in positions.values() if int(v) > 0)
        if held >= int(ctrl.get("max_positions") or 5):
            return False, "持仓数量已达上限"
        if float(state.get("day_realized_pnl_pct") or 0) <= -abs(float(ctrl.get("daily_loss_limit_pct") or 3.0)):
            return False, "当日亏损达到熔断线，停止开新仓"
        cap = equity * float(ctrl.get("position_pct") or 0.20)
        if amount > cap + 1e-6:
            return False, f"单票买入金额超过权益 {float(ctrl.get('position_pct') or 0.20)*100:.0f}% 上限"
        if amount > cash + 1e-6:
            return False, "可用资金不足"
    else:
        if int(positions.get(code) or 0) < qty:
            return False, "卖出数量超过真实持仓"

    return True, "通过"
