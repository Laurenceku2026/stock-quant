#!/usr/bin/env python
"""
统一微信推送调度：ECS 准时推送 + GitHub Actions 兜底共用，靠 Supabase wechat_push_log 去重。

推送内容：十大财经新闻 + 市场主线总结 + 热点板块 + 10大龙头股 + 用户6条件选股结果。
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import signal_core as core
import mainline_core as mc

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SECRET_KEY", "").strip()
ADMIN_SENDKEY = os.environ.get("SERVERCHAN_SENDKEY", "").strip()

PUSH_SLOTS = ("08:30", "09:00", "09:30", "10:30", "11:30", "13:30", "14:30", "15:00", "18:00")
log = core.log


def sb_request(method, path, data=None, prefer=None, timeout=20):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if prefer:
        headers["Prefer"] = prefer
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw.strip() else []
    except urllib.error.HTTPError as e:
        log(f"⚠️ Supabase {method} {path[:60]} HTTP {e.code}: {e.read().decode('utf-8','ignore')[:120]}")
        return None
    except Exception as e:
        log(f"⚠️ Supabase {method} {path[:60]} 异常: {str(e)[:100]}")
        return None


def load_mainline(market="A股"):
    """读取指定市场的最新主线快照；不存在时返回 None（id 1=A股 / 2=港股 / 3=美股）"""
    import market_profile as mp
    mid = mp.mainline_id(market)
    row = sb_request("GET", f"live_mainline?select=*&id=eq.{mid}&limit=1")
    if isinstance(row, list) and row:
        return row[0]
    return None


def save_mainline(data, market="A股"):
    """ECS 写入指定市场主线快照（按 id upsert，零表结构变更）"""
    import market_profile as mp
    # 注意：live_mainline 表无 date 列，日期由 updated_at 表示，避免 PostgREST PGRST204
    slim = {k: data.get(k) for k in (
        "verdict", "sentiment", "mainline", "hot_sectors",
        "top10_leaders", "amount_top10", "pct_top10", "news", "zt_map", "updated_at"
    )}
    slim["id"] = mp.mainline_id(market)
    return sb_request("POST", "live_mainline?on_conflict=id", [slim],
                      prefer="resolution=merge-duplicates,return=minimal")


def get_subscribed_users(slot=None):
    """读取已绑定用户；slot 为 None 时返回全部"""
    path = "user_wechat_push?select=user_id,sendkey,send_time&enabled=eq.true&sendkey=neq."
    if slot:
        path += f"&send_time=like.*{urllib.parse.quote(slot)}*"
    rows = sb_request("GET", path)
    return rows if isinstance(rows, list) else []


def check_log(user_id, push_date, slot):
    r = sb_request("GET", f"wechat_push_log?select=status&user_id=eq.{urllib.parse.quote(str(user_id))}"
                          f"&push_date=eq.{push_date}&slot=eq.{slot}&limit=1")
    return isinstance(r, list) and bool(r)


def mark_log(user_id, push_date, slot, status="ok"):
    return sb_request("POST", "wechat_push_log", [{
        "user_id": str(user_id), "push_date": push_date, "slot": slot, "status": status
    }], prefer="resolution=ignore-duplicates,return=minimal")


def build_full_message(mainline, results=None, buy_date="", include_news=True):
    """
    合并推送内容：十大财经新闻 + 市场主线 + 热点板块 + 10大龙头股 + 6条件选股结果
    mainline 可传 mainline_core.analyze() 的完整 dict 或 Supabase live_mainline 行
    """
    if not mainline:
        mainline = mc.analyze()
    lines = [mc.build_wechat_block(mainline, include_leaders=True, include_news=include_news)]
    now = datetime.now(core.BEIJING_TZ).strftime("%Y-%m-%d %H:%M")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(f"### 🎯 主线龙头选股（信号日 {buy_date or mainline.get('date', '')}）")
    lines.append("")
    if results:
        lines.append(f"共 {len(results)} 只通过硬门槛（主线热点/并购 + 年线位置 + 30天排雷）并按统一潜力分从高到低排序，评级 S=8分/A=7分/B=6分/C=5分")
        lines.append("")
        for i, r in enumerate(results[:10], 1):
            lines.append(
                f"**{i}. {r['name']}（{r['code']}）** ¥{r['close']:.2f}"
                f"{('｜' + str(r.get('rating', '-')) + '级 ' + str(r.get('score')) + '分 ' + str(r.get('grade', '')) + ' 潜力' + str(r.get('potential', '-'))) if r.get('score') is not None else ''}\n"
                f"> {r['ma_desc']}｜MACD红柱连{r['macd_streak']}日｜J={r['j']:.1f}"
                f"{('｜买点:' + str(r.get('buy_type'))) if r.get('buy_type') else ''}"
                f"｜前3日{r.get('gain_3d', 0):+.2f}%｜当日{r.get('gain_day', 0):+.2f}%｜{r['source']}"
            )
            lines.append("")
    else:
        lines.append("> 当前参数下暂无达标标的；按主线与情绪周期档位执行，无信号即空仓")
        lines.append("")
    lines += [
        "---",
        "**执行纪律**：次日高开≥5% 9:30-9:35 分两笔卖；高开2%-5% 看9:35均价线；平/低开直接走；硬止损 -5%，单笔亏损 ≤ 总资金3%；高位换手>15%且涨幅<3%、KDJ J从>100回落减仓",
        "",
        "*以上为交易逻辑推演，不构成投资建议，短线交易风险极高，请自行决策并严格控制仓位*",
    ]
    title = f"📰主线+选股 {now[5:16]}"
    return title[:32], "\n\n".join(lines)


def _run_screen():
    """复用 signal_core 计算 6 条件选股结果（轻量，异常降级为空）"""
    try:
        trade_days = core.get_trade_days()
        pool = core.build_candidate_pool(trade_days)
        if not pool:
            return [], ""
        hist = core.fetch_history(trade_days, pool, core.HISTORY_TRADING_DAYS)
        reduction = core.get_reduction_codes(trade_days[-1])
        return core.screen(hist, pool, reduction), trade_days[-1]
    except Exception as e:
        log(f"⚠️ 6条件选股计算失败（本次仅推送主线/新闻/热点）: {str(e)[:120]}")
        return [], ""


def dispatch_slot(slot, dry_run=False, include_screen=True, force=False):
    """
    按 slot 推送给已绑定用户（含去重）；返回 (ok_cnt, total)。
    ECS 与 GitHub Actions 共用：任一侧成功即写 wechat_push_log，另一侧自动跳过。
    """
    today = datetime.now(core.BEIJING_TZ).strftime("%Y%m%d")
    users = get_subscribed_users(None if force else slot)
    if ADMIN_SENDKEY and (force or slot in ("09:00", "15:00")):
        users = list(users) + [{"user_id": "__admin__", "sendkey": ADMIN_SENDKEY, "send_time": slot or "09:00"}]
    users = [u for u in users if not (u.get("send_time") and slot and slot not in str(u["send_time"]))]
    if not users:
        log(f"[{slot}] 无待推送用户")
        return 0, 0
    pending = [u for u in users if force or not check_log(u["user_id"], today, slot)]
    if not pending:
        log(f"[{slot}] 全部 {len(users)} 位用户今日已推送，跳过")
        return 0, len(users)
    log(f"[{slot}] 待推送 {len(pending)}/{len(users)} 位用户，正在汇总主线/新闻/热点/龙头/选股...")
    mainline = load_mainline()
    if not mainline:
        mainline = mc.analyze()
        if not dry_run:
            save_mainline(mainline)
    results, buy_date = _run_screen() if include_screen else ([], "")
    title, desp = build_full_message(mainline, results, buy_date)
    ok_cnt = 0
    for u in pending:
        key = (u.get("sendkey") or "").strip()
        if not key:
            continue
        if dry_run:
            ok_cnt += 1
            continue
        ok, msg = core.send_wechat(key, title, desp, logger=log)
        mark_log(u["user_id"], today, slot, "ok" if ok else "fail")
        ok_cnt += 1 if ok else 0
    log(f"[{slot}] 推送完成: {ok_cnt}/{len(pending)} 成功（内容：十大新闻+市场主线+热点板块+10大龙头+6条件选股）")
    return ok_cnt, len(pending)


def tick(last_slot=None):
    """ECS 主循环调用：当前北京时间命中 PUSH_SLOTS 且未推送过则执行"""
    now = datetime.now(core.BEIJING_TZ)
    slot = now.strftime("%H:%M")
    if slot not in PUSH_SLOTS:
        return last_slot
    if slot == last_slot:
        return last_slot
    try:
        dispatch_slot(slot)
    except Exception as e:
        log(f"⚠️ 微信定时推送异常: {str(e)[:140]}")
    return slot


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", default="", help="指定推送时段，如 09:00；留空按当前时间")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-push", action="store_true")
    ap.add_argument("--no-screen", action="store_true")
    a = ap.parse_args()
    if a.slot:
        dispatch_slot(a.slot, dry_run=a.dry_run, include_screen=not a.no_screen, force=a.force_push)
    else:
        tick()
