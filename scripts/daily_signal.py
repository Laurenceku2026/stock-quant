#!/usr/bin/env python
"""
每日A股买点筛选 + 多用户微信提醒（Server酱）

候选池：近3日热点板块 TOP15 成分/领涨股 + 并购题材
筛选条件（与 App「用户选股」共用 scripts/signal_core.py）：
  1. 面临突破 / 站上年线(MA250) / 有效站上半年线(MA120)
  2. 买入当天前 3 个交易日的热点板块成分股/领涨股，或有并购题材
  3. MACD 红柱连续 >=3 个交易日，且每天长度都比前一天长
  4. KDJ 的 J 值 < 80
  5. 买入当天前半年内无股东减持公告（stk_holdertrade, trade_type=DE）

推送对象：
  - Supabase 表 public.user_wechat_push 中所有 enabled=true 的用户 SendKey
  - 环境变量 SERVERCHAN_SENDKEY（管理员兜底，可选）

运行环境：GitHub Actions（每天收盘后），也可用 --dry-run 本地试跑不推送。
依赖：仅 Python 标准库（urllib / json / datetime / math），无需 pandas / tushare SDK。
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import signal_core as core

TOKEN = os.environ.get("TUSHARE_TOKEN", "").strip()
ADMIN_SENDKEY = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY", "").strip()

log = core.log


def fetch_subscribed_sendkeys(slot=None):
    """从 Supabase 读取指定发送时间组内开启提醒的用户 SendKey，失败时优雅降级"""
    keys = []
    if SUPABASE_URL and SUPABASE_SECRET_KEY:
        import urllib.parse
        base = f"{SUPABASE_URL}/rest/v1/user_wechat_push?enabled=eq.true&sendkey=neq."
        url = base + (f"&send_time=like.*{urllib.parse.quote(slot)}*" if slot else "") + "&select=sendkey"
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Accept": "application/json",
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                rows = json.load(resp)
            log(f"Supabase [{slot or '全部时间'}] 已绑定微信提醒用户: {len(rows or [])} 位")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")
            if slot and "42703" in body:
                req = urllib.request.Request(base + "&select=sendkey", headers=headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    rows = json.load(resp)
                log("⚠️ 表缺少 send_time 列，已按全部用户推送；请执行 ALTER TABLE 添加该列")
            else:
                rows = []
                log(f"⚠️ 读取 Supabase 用户推送设置失败（请确认已执行建表SQL）: {body[:100]}")
        except Exception as e:
            rows = []
            log(f"⚠️ 读取 Supabase 用户推送设置失败: {str(e)[:100]}")
        for r in rows or []:
            k = (r.get("sendkey") or "").strip()
            if k:
                keys.append(k)
    if ADMIN_SENDKEY and (not slot or slot == "09:00"):
        keys.append(ADMIN_SENDKEY)
    return list(dict.fromkeys(keys))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只筛选并打印，不推送微信")
    parser.add_argument("--days", type=int, default=core.HISTORY_TRADING_DAYS, help="历史交易日窗口（测试用）")
    parser.add_argument("--force-push", action="store_true", help="非交易日也强制推送（手动测试用）")
    parser.add_argument("--test-push", action="store_true", help="只发一条测试微信给已绑定用户，不跑筛选")
    parser.add_argument("--slot", default="", help="只推送指定发送时间组，如 09:00 / 08:30 / 18:00")
    args = parser.parse_args()

    if not TOKEN:
        log("❌ 缺少 TUSHARE_TOKEN")
        sys.exit(1)
    core.set_token(TOKEN)

    log("=" * 56)
    log(f"每日买点筛选开始 | {datetime.now(core.BEIJING_TZ).strftime('%Y-%m-%d %H:%M')} | slot={args.slot or '全部'} | dry_run={args.dry_run}")
    log("=" * 56)

    sendkeys = fetch_subscribed_sendkeys(args.slot)
    if args.test_push:
        if args.dry_run:
            log(f"dry-run: 将向 {len(sendkeys)} 个 SendKey 发送测试消息")
            return
        if not sendkeys:
            log("❌ 没有任何已绑定的 SendKey")
            return
        ok_cnt = 0
        for k in sendkeys:
            ok, msg = core.send_wechat(k, "✅A股买点提醒绑定成功", "测试消息送达，每日收盘后将自动推送符合5条件的买点股票。")
            ok_cnt += 1 if ok else 0
        log(f"测试推送完成: {ok_cnt}/{len(sendkeys)} 成功")
        return

    trade_days = core.get_trade_days()
    if len(trade_days) < args.days:
        log(f"❌ 交易日不足: {len(trade_days)} < {args.days}")
        sys.exit(1)
    buy_date = trade_days[-1]
    log(f"买入/信号交易日: {buy_date}；共 {len(trade_days)} 个交易日")
    today = datetime.now(core.BEIJING_TZ).strftime("%Y%m%d")
    if buy_date != today and not args.dry_run and not args.force_push:
        log(f"今日 {today} 非交易日（最近交易日 {buy_date}），跳过推送，避免重复提醒")
        return

    pool = core.build_candidate_pool(trade_days)
    if not pool:
        log("❌ 候选池为空")
        sys.exit(1)

    hist = core.fetch_history(trade_days, pool, args.days)
    reduction_codes = core.get_reduction_codes(buy_date)
    results = core.screen(hist, pool, reduction_codes)

    log(f"✅ 5 条件全部满足: {len(results)} 只")
    for i, r in enumerate(results, 1):
        log(f"  {i}. {r['code']} {r['name']} | {r['close']:.2f} | {r['ma_desc']} | MACD红柱{r['macd_streak']}日 | J={r['j']:.1f} | {r['source']}")

    if results:
        title, desp = core.build_wechat_message(buy_date, results)
        if args.dry_run:
            log("dry-run 模式，未推送微信")
        elif sendkeys:
            ok_cnt = 0
            for k in sendkeys:
                ok, _ = core.send_wechat(k, title, desp, logger=log)
                ok_cnt += 1 if ok else 0
            log(f"微信推送完成: {ok_cnt}/{len(sendkeys)} 成功")
        else:
            log("无已绑定 SendKey，跳过微信推送")
    else:
        log("今日无符合全部条件的股票，不推送")

    log("=" * 56)


if __name__ == "__main__":
    main()
