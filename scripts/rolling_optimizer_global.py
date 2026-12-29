#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""港美股系统预设滚动优化器（月度评估 / 季度评审 / 版本化更新）

与 A 股 rolling_optimizer 使用相同的发布纪律：
  - 每月第一个周六评估；非季度月只保存报告；
  - 季度月且本月/上月连续通过、升级冷却满 90 个交易日才升级；
  - 当前预设最近 60 个交易日落后上一版超过 2pp 且已有成交时自动回退；
  - 每个市场独立对象、独立版本、独立报告，绝不跨市场套参数；
  - 个人 optimized/custom 方案不受影响。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import param_optimizer_global as pog  # noqa: E402
import preset_store as ps  # noqa: E402

BEIJING = timezone(timedelta(hours=8))
CACHE_DIR = os.environ.get("SIM_CACHE_DIR", os.path.join(ROOT, ".opt_cache"))
MARKETS = ("港股", "美股")
COOLDOWN_DAYS = 90
ROLLBACK_DAYS = 60
ROLLBACK_LAG = 2.0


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
    for k in ("SUPABASE_URL", "SUPABASE_STOCK_URL", "SUPABASE_SECRET_KEY", "SUPABASE_STOCK_SECRET_KEY"):
        if os.environ.get(k):
            keys[k] = os.environ[k]
    keys["SUPABASE_URL"] = keys.get("SUPABASE_URL") or keys.get("SUPABASE_STOCK_URL") or ""
    keys["SUPABASE_SECRET_KEY"] = keys.get("SUPABASE_SECRET_KEY") or keys.get("SUPABASE_STOCK_SECRET_KEY") or ""
    return keys


def sb_url_key(keys):
    return keys["SUPABASE_URL"].rstrip("/"), keys["SUPABASE_SECRET_KEY"]


def local_dir(market, kind):
    tag = "hk" if market == "港股" else "us"
    return os.path.join(CACHE_DIR, f"preset_{kind}_{tag}")


def ensure_current(market, keys, dry_run=False):
    url, key = sb_url_key(keys)
    try:
        cur = ps.download_json(ps.current_object(market), url, key)
        if isinstance(cur, dict) and cur.get("market") == market and isinstance(cur.get("params"), dict):
            return cur
    except Exception:
        pass
    base = ps.baseline_preset(market)
    if not dry_run:
        os.makedirs(local_dir(market, "current"), exist_ok=True)
        ps.upload_json(f"{ps.history_prefix(market)}{base['version']}.json", base, url, key)
        ps.upload_json(ps.current_object(market), base, url, key)
        save_current_local(market, base)
        ps.clear_cache()
    return base


def save_current_local(market, preset):
    d = local_dir(market, "current")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "preset_current.json"), "w", encoding="utf-8") as f:
        json.dump(preset, f, ensure_ascii=False, indent=1)


def fetch_previous_report(market, keys, month):
    y, m = int(month[:4]), int(month[4:6])
    m -= 1
    if m <= 0:
        m, y = 12, y - 1
    prev = f"{y}{m:02d}"
    obj = f"{ps.report_prefix(market)}{prev}.json"
    url, key = sb_url_key(keys)
    try:
        return prev, ps.download_json(obj, url, key)
    except Exception:
        p = os.path.join(local_dir(market, "reports"), f"{prev}.json")
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    return prev, json.load(f)
            except Exception:
                pass
        return prev, None


def persist_report(market, report, keys, dry_run=False):
    if dry_run:
        return
    d = local_dir(market, "reports")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{report['month']}.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    url, key = sb_url_key(keys)
    ps.upload_json(f"{ps.report_prefix(market)}{report['month']}.json", report, url, key)


def optimized_fields(params):
    return {k: params[k] for k in ps.OPTIMIZED_FIELDS if k in params}


def cooldown_ok(current, dates):
    if current.get("version") == "baseline-v1":
        return True
    eff = str(current.get("effective_at") or current.get("generated_at") or "")[:10].replace("-", "")
    return bool(eff) and sum(1 for d in dates if str(d).replace("-", "") > eff) >= COOLDOWN_DAYS


def maybe_rollback(market, current, data, keys):
    prev_ver = str(current.get("previous_version") or "")
    if not prev_ver:
        return None
    url, key = sb_url_key(keys)
    try:
        prev = ps.download_json(f"{ps.history_prefix(market)}{prev_ver}.json", url, key)
    except Exception:
        return None
    dates = [str(d).replace("-", "") for d in data["dates"][-ROLLBACK_DAYS:]]
    pre = {"quotes": data["quotes"], "bars_map": data["bars_map"]}

    def run(params):
        cfg = pog.base_cfg(market)
        cfg.update(params)
        cfg.update({"start_date": dates[0], "end_date": dates[-1], "slippage_pct": 0.002})
        r = pog.mdata.run_global_simulation(market, cfg, preloaded=pre)
        if r.get("error"):
            raise RuntimeError(r["error"])
        return {"ret": round(float(r["total_return"]), 2), "trades": int(r["trades"]),
                "dd": round(float(r["max_drawdown"]), 2)}

    cur = run(optimized_fields(current.get("params") or {}))
    old = run(optimized_fields(prev.get("params") or {}))
    if cur["trades"] >= 3 and cur["ret"] < old["ret"] - ROLLBACK_LAG:
        rolled = dict(prev)
        rolled["previous_version"] = current.get("version")
        rolled["effective_at"] = datetime.now(BEIJING).isoformat(timespec="seconds")
        rolled["change_reason"] = (f"自动回退：最近{ROLLBACK_DAYS}日当前版 {cur['ret']:+.2f}% "
                                   f"落后上一版 {old['ret']:+.2f}% 超过{ROLLBACK_LAG:g}pp")
        return rolled, {"current": cur, "previous": old}
    return None


def upgrade_preset(market, current, report, keys, dry_run=False):
    now = datetime.now(BEIJING)
    new_num = int(current.get("version_num", 1)) + 1
    version = f"v{new_num}"
    new_params = dict(current.get("params") or ps.baseline_params(market))
    new_params.update(optimized_fields(report["optimized_params"]))
    history = list(current.get("history") or [])
    history.append(ps.preset_summary(current))
    new_preset = {
        "schema": 1, "market": market, "version": version, "version_num": new_num,
        "generated_at": now.isoformat(timespec="seconds"), "effective_at": now.isoformat(timespec="seconds"),
        "params": new_params, "previous_version": current.get("version", "baseline-v1"),
        "change_reason": (f"季度评审升级：样本外优化 {report['optimized']['test']['ret']:+.2f}% "
                          f"vs 基线 {report['baseline']['test']['ret']:+.2f}%；全部验收通过"),
        "validation": {"month": report["month"], "acceptance": report["acceptance"],
                       "optimized": report["optimized"], "baseline": report["baseline"]},
        "history": history[-50:],
    }
    if not dry_run:
        url, key = sb_url_key(keys)
        os.makedirs(local_dir(market, "history"), exist_ok=True)
        ps.upload_json(f"{ps.history_prefix(market)}{current.get('version', 'baseline-v1')}.json", current, url, key)
        ps.upload_json(f"{ps.history_prefix(market)}{version}.json", new_preset, url, key)
        ps.upload_json(ps.current_object(market), new_preset, url, key)
        save_current_local(market, new_preset)
        with open(os.path.join(local_dir(market, "history"), f"{version}.json"), "w", encoding="utf-8") as f:
            json.dump(new_preset, f, ensure_ascii=False, indent=1)
        ps.clear_cache()
    return new_preset


def run_market(market, keys, month_override="", rebuild=False, dry_run=False):
    current = ensure_current(market, keys, dry_run=dry_run)
    data = pog.load_data(market, rebuild=rebuild, log=log)
    params = optimized_fields(current.get("params") or {})
    report = pog.optimize(data, market, log=log, baseline_params=params,
                          base_config=current.get("params") or ps.baseline_params(market))
    now = datetime.now(BEIJING)
    month = month_override or now.strftime("%Y%m")
    report.update({"month": month, "current_preset_version": current.get("version", "baseline-v1")})
    y, m = int(month[:4]), int(month[4:6])
    is_quarter = m in (1, 4, 7, 10)
    prev_month, prev_report = fetch_previous_report(market, keys, month)
    prev_pass = bool(prev_report and ((prev_report.get("acceptance") or {}).get("passed")))
    cool = cooldown_ok(current, data["dates"])
    report.update({"previous_month": {"month": prev_month, "quality_passed": prev_pass, "found": bool(prev_report)},
                   "is_quarter": is_quarter, "cooldown_ok": cool})

    rollback = maybe_rollback(market, current, data, keys)
    if rollback:
        rolled, detail = rollback
        if not dry_run:
            url, key = sb_url_key(keys)
            ps.upload_json(f"{ps.history_prefix(market)}{rolled['version']}.json", rolled, url, key)
            ps.upload_json(ps.current_object(market), rolled, url, key)
            save_current_local(market, rolled)
            ps.clear_cache()
        report.update({"decision": "rollback", "rollback_detail": detail, "reason": rolled["change_reason"]})
    elif not is_quarter:
        report.update({"decision": "report_only", "reason": "非季度评审月，只出月度评估报告，不更新预设"})
    elif not report["acceptance"]["passed"]:
        failed = [c for c in report["acceptance"]["checks"] if not c.get("ok")]
        report.update({"decision": "hold", "reason": "验收未通过：" + "；".join(
            f"{c['name']}({c['detail']})" for c in failed)})
    elif not prev_pass:
        report.update({"decision": "hold", "reason": f"上月 {prev_month} 未通过或报告缺失，不满足连续两次通过"})
    elif not cool:
        report.update({"decision": "hold", "reason": f"当前预设生效不足 {COOLDOWN_DAYS} 个交易日，处于冷却期"})
    else:
        report.update({"decision": "upgrade", "reason": "季度评审 + 连续两月通过 + 冷却期满，升级系统预设"})
        if not dry_run:
            new_preset = upgrade_preset(market, current, report, keys)
            report["new_preset_version"] = new_preset["version"]

    persist_report(market, report, keys, dry_run=dry_run)
    summary = {"market": market, "month": month, "current_preset": current.get("version"),
               "decision": report["decision"], "reason": report["reason"],
               "passed": report["acceptance"]["passed"],
               "baseline_test": report["baseline"]["test"], "optimized_test": report["optimized"]["test"],
               "optimized_params": report["optimized_params"],
               "new_preset_version": report.get("new_preset_version")}
    log("结果 " + json.dumps(summary, ensure_ascii=False))
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["港股", "美股", "all"], default="all")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--month", default="", help="评估月份 YYYYMM（仅报告标签/季度判断）")
    args = ap.parse_args()
    keys = load_keys()
    if not keys.get("SUPABASE_URL") or not keys.get("SUPABASE_SECRET_KEY"):
        raise SystemExit("缺少 SUPABASE_URL / SUPABASE_SECRET_KEY")
    os.makedirs(CACHE_DIR, exist_ok=True)
    markets = MARKETS if args.market == "all" else [args.market]
    summaries = []
    for market in markets:
        try:
            summaries.append(run_market(market, keys, args.month or None, args.rebuild, args.dry_run))
        except Exception as e:
            log(f"[{market}] 评估失败，保持当前预设：{type(e).__name__}: {e}")
            summaries.append({"market": market, "decision": "error", "reason": str(e)[:300]})
    print(json.dumps(summaries, ensure_ascii=False, indent=1))
    return 1 if any(x.get("decision") == "error" for x in summaries) else 0


if __name__ == "__main__":
    raise SystemExit(main())
