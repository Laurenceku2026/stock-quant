# -*- coding: utf-8 -*-
"""版本化系统预设：Supabase Storage 读写 + 用户参数解析（App / ECS / 滚动优化器共用）

对象路径（私有 bucket stock-cache）：
  preset_current.json                  当前生效预设（含最近版本摘要）
  preset_history/<version>.json        每个历史版本的完整参数与验收报告
  preset_reports/YYYYMM.json           每月评估报告（不升级也保留）

设计：
  - 代码内置 baseline v1（严格 6 条 AND + 解禁 30 天），云端不可用时自动回退；
  - 个人 optimized/custom/original 方案永不被系统预设覆盖；
  - legacy 账户只有在参数仍与 baseline v1 一致时才跟随新预设，避免覆盖老用户自定义；
  - 起始资金、回测天数属于用户设置，不随预设更新。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.request

BUCKET = os.environ.get("PRESET_BUCKET", "stock-cache")
MARKET_SUFFIX = {"A股": "", "港股": "_hk", "美股": "_us"}


def market_suffix(market):
    return MARKET_SUFFIX.get(market, "")


def current_object(market="A股"):
    return f"preset_current{market_suffix(market)}.json"


def history_prefix(market="A股"):
    return f"preset_history{market_suffix(market)}/"


def report_prefix(market="A股"):
    return f"preset_reports{market_suffix(market)}/"


# 兼容旧调用：A 股对象路径保持不变
CURRENT_OBJECT = current_object("A股")
HISTORY_PREFIX = history_prefix("A股")
REPORT_PREFIX = report_prefix("A股")

# 与 Stock_app.STRATEGY_DEFAULTS 的 A 股基线一致（start_cash/sim_days 不参与预设覆盖）
BASELINE_PARAMS = {
    "hot_days": 3, "topn": 15, "max_members": 30,
    "year_ma": 250, "half_ma": 120, "breakout_pct": 3.0,
    "min_streak": 3, "j_threshold": 80, "reduction_days": 30,
    "macd_strict": False, "strict_mode": True, "min_score": 5,
    "unlock_days": 30, "check_unlock": True,
    "max_3day_gain": 7.0, "max_day_gain": 3.0,
    "include_hot_sectors": True, "include_leaders": True, "include_ma": True,
    "resonance_min": 0, "check_reduction": True, "mainline_only": True,
    "short_rules": True, "leader_core_score": 9,
    "buy_min_open_pct": 3.0, "buy_max_broken": 1,
    "buy_min_seal_ratio": 0.5, "buy_min_sector_zt": 2,
    "sell_high_open_1_pct": 5.0, "sell_high_open_2_pct": 2.0,
    "sell_turnover_pct": 15.0, "sell_stall_pct": 3.0, "sell_j_high": 100.0,
    "risk_off": True, "no_chase_zt": True, "single_risk_pct": 3.0,
    "max_positions": 5, "position_pct": 0.20, "max_new_per_day": 2,
    "max_hold_days": 20, "stop_loss_pct": 0.05, "take_profit_pct": 0.20,
    "buy_on": "next_open", "slippage_pct": 0.001,
    "commission_rate": 0.00025, "min_commission": 5.0,
    "stamp_tax_rate": 0.0005, "t_plus_1": True,
    "_rule_version": 4,
}

OPTIMIZED_FIELDS = (
    "j_threshold", "sell_high_open_1_pct", "sell_high_open_2_pct",
    "breakout_pct", "max_3day_gain", "max_day_gain",
)
# legacy 判定只比较这些关键字段；一致才视为“仍用基线”的账户
_BASELINE_COMPARE_KEYS = OPTIMIZED_FIELDS + (
    "strict_mode", "unlock_days", "check_unlock", "min_streak", "macd_strict",
    "stop_loss_pct", "take_profit_pct", "max_positions", "position_pct",
    "max_new_per_day", "max_hold_days", "mainline_only",
)

_CACHE = {}
_LOCK = threading.Lock()


def baseline_params(market="A股"):
    """返回对应市场的代码内置基线；港美股禁用 A 股特有规则并使用市场费率。"""
    p = dict(BASELINE_PARAMS)
    p["market"] = market
    if market != "A股":
        import market_profile as mp
        prof = mp.get_profile(market)
        p.update({
            "check_reduction": False, "check_unlock": False, "unlock_days": 0,
            "reduction_days": 0, "include_ma": False, "no_chase_zt": False,
            "t_plus_1": prof["t_plus_1"], "commission_rate": prof["commission_rate"],
            "min_commission": prof["min_commission"], "stamp_tax_rate": prof["stamp_tax_rate"],
        })
    return p


def baseline_preset(market="A股"):
    """代码内置 baseline v1；首次部署云端为空时由滚动脚本上传。"""
    reason = ("严格 6 条 AND + 解禁 30 天" if market == "A股"
              else "严格 6 条 AND + 分市场费率/T+0 口径")
    return {
        "schema": 1,
        "market": market,
        "version": "baseline-v1",
        "version_num": 1,
        "generated_at": "2026-12-29T00:00:00",
        "effective_at": "2026-12-29T00:00:00",
        "params": baseline_params(market),
        "previous_version": "",
        "change_reason": f"代码内置基线：{reason}",
        "validation": {},
        "history": [],
    }


def _storage_url(object_name, url):
    return f"{str(url or '').rstrip('/')}/storage/v1/object/{BUCKET}/{object_name}"


def _headers(key):
    return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def download_json(object_name, url, key, timeout=15):
    req = urllib.request.Request(_storage_url(object_name, url), headers=_headers(key))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw)


def upload_json(object_name, data, url, key, timeout=30):
    """覆盖上传小 JSON；先写历史对象再写 current，避免丢历史。"""
    body = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
    req = urllib.request.Request(
        _storage_url(object_name, url), data=body, method="POST",
        headers={**_headers(key), "x-upsert": "true", "Prefer": "return=minimal"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()
    return True


def load_current_preset(url=None, key=None, local_fallback=None, ttl=300, market="A股"):
    """读取指定市场当前预设：内存缓存 5 分钟；失败回退本地文件、代码 baseline。"""
    url = str(url or os.environ.get("SUPABASE_URL") or os.environ.get("SUPABASE_STOCK_URL") or "").rstrip("/")
    key = key or os.environ.get("SUPABASE_SECRET_KEY") or os.environ.get("SUPABASE_STOCK_SECRET_KEY") or ""
    ck = (url, bool(key), market)
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(ck)
        if hit and now - hit[0] < ttl:
            return hit[1]
    preset = None
    if url and key:
        try:
            candidate = download_json(current_object(market), url, key)
            if isinstance(candidate, dict) and candidate.get("market") == market and isinstance(candidate.get("params"), dict):
                preset = candidate
        except Exception:
            preset = None
    if preset is None and local_fallback and os.path.exists(local_fallback):
        try:
            with open(local_fallback, encoding="utf-8") as f:
                candidate = json.load(f)
            if isinstance(candidate, dict) and candidate.get("market", market) == market and isinstance(candidate.get("params"), dict):
                preset = candidate
        except Exception:
            preset = None
    if preset is None:
        preset = baseline_preset(market)
    with _LOCK:
        _CACHE[ck] = (now, preset)
    return preset


def clear_cache():
    with _LOCK:
        _CACHE.clear()


def _same(a, b):
    try:
        if isinstance(b, bool):
            return bool(a) == b
        if isinstance(b, (int, float)):
            return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
        return a == b
    except Exception:
        return False


def is_baselike(params, baseline=None):
    """legacy 账户是否仍与 baseline v1 一致（用于决定能否自动跟随新预设）。"""
    if not isinstance(params, dict):
        return False
    base = (baseline or BASELINE_PARAMS).get("params", baseline or BASELINE_PARAMS)
    if not base:
        return False
    for k in _BASELINE_COMPARE_KEYS:
        if k in params and k in base and not _same(params[k], base[k]):
            return False
    return True


def resolve_strategy_params(params, market="A股", url=None, key=None, base=None, local_fallback=None):
    """把当前系统预设合并到“基线用户”的参数；个人 optimized/custom/original 不动。

    返回新 dict，不修改入参。start_cash / sim_days 永远保留用户原值。
    """
    out = dict(params or {})
    preset = load_current_preset(url, key, local_fallback=local_fallback, market=market)
    source = str(out.get("_profile_source") or "")
    if source in ("optimized", "custom", "original"):
        return out
    if source == "baseline" or (source == "" and is_baselike(out, baseline_params(market))):
        merged = dict(base or baseline_params(market))
        merged.update({k: v for k, v in (preset.get("params") or {}).items() if k in merged or k.startswith("_rule")})
        # 用户资金/回测天数不被预设覆盖
        for k in ("start_cash", "sim_days"):
            if k in out:
                merged[k] = out[k]
        merged.update({k: v for k, v in out.items() if k.startswith("_profile") or k in ("market", "start_cash", "sim_days")})
        merged["_preset_version"] = preset.get("version", "baseline-v1")
        merged["_preset_updated_at"] = preset.get("generated_at", "")
        return merged
    return out


def preset_summary(preset):
    return {
        "version": preset.get("version", ""),
        "version_num": preset.get("version_num", 0),
        "generated_at": preset.get("generated_at", ""),
        "effective_at": preset.get("effective_at", ""),
        "previous_version": preset.get("previous_version", ""),
        "change_reason": preset.get("change_reason", ""),
        "params": {k: v for k, v in (preset.get("params") or {}).items() if k in OPTIMIZED_FIELDS},
        "validation": preset.get("validation") or {},
    }
