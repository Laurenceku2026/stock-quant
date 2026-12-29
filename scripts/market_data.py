#!/usr/bin/env python
"""
港美股统一行情与主线分析（纯标准库，App 与 ECS 共用）

数据源（实测可用，无需额外 token）：
  - 东方财富延时行情 push2delay.eastmoney.com：批量实时/延时快照、涨跌幅榜、成交额榜
  - 东方财富历史日线 push2his.eastmoney.com：港美股与恒指/标普日线
  - 富途 OpenD 板块指数（ECS 写入 live_hot_sectors rank 101..115 / 201..215）：实时热点板块

原则：所有数字来自接口返回，取不到写「未获取」，绝不编造；港美股不使用涨跌停/连板/封单/炸板口径。
"""

import json
import time
import urllib.parse
import urllib.request
from datetime import datetime

import market_profile as mp

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
QUOTE_HOST = "https://push2delay.eastmoney.com"
HIST_HOST = "https://push2his.eastmoney.com"
QUOTE_FIELDS = "f12,f13,f14,f2,f3,f4,f5,f6,f8,f10,f15,f16,f17,f18,f59"


def http_json(url, timeout=12, retries=2):
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Referer": "https://quote.eastmoney.com/"
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as e:
            last = e
            if i < retries:
                time.sleep(0.3 * (i + 1))
    raise last


def _num(v, default=0.0):
    try:
        x = float(v)
        return x if x == x else default
    except (TypeError, ValueError):
        return default


def _secid_by_market(code):
    """美股 NASDAQ(105) / NYSE(106) 候选 secid，按实测逐个回退"""
    s = mp.normalize_code(code)
    if "." in s:
        num, ex = s.split(".", 1)
        if ex == "HK":
            return [f"116.{num}"]
        if ex == "US":
            return [f"105.{num}", f"106.{num}"]
        if ex in ("SH", "BJ"):
            return [f"1.{num}"]
        return [f"0.{num}"]
    return []


def _row_to_quote(r, secid, code):
    return {
        "code": code, "secid": secid, "name": str(r.get("f14") or code),
        "close": _num(r.get("f2")), "pct": _num(r.get("f3")),
        "change": _num(r.get("f4")), "vol": _num(r.get("f5")),
        "amount": _num(r.get("f6")), "turnover_rate": _num(r.get("f8")),
        "volume_ratio": _num(r.get("f10")),
        "high": _num(r.get("f15")), "low": _num(r.get("f16")),
        "open": _num(r.get("f17")), "prev_close": _num(r.get("f18")),
    }


def em_quotes(codes):
    """批量取行情，返回 {app_code: quote_dict}；自动兼容美股 105/106"""
    codes = [mp.normalize_code(c) for c in (codes or []) if c]
    if not codes:
        return {}
    by_secid = {}
    for c in codes:
        for sid in _secid_by_market(c):
            by_secid[sid] = c
    out = {}
    secids = list(by_secid.keys())
    for i in range(0, len(secids), 80):
        batch = secids[i:i + 80]
        url = (f"{QUOTE_HOST}/api/qt/ulist.np/get?secids={','.join(batch)}"
               f"&fltt=2&invt=2&fields={QUOTE_FIELDS}")
        try:
            j = http_json(url, timeout=10)
            diff = ((j.get("data") or {}).get("diff") or [])
            rows = diff.values() if isinstance(diff, dict) else diff
            for r in rows:
                if not isinstance(r, dict):
                    continue
                sid = f"{r.get('f13')}.{r.get('f12')}"
                code = by_secid.get(sid)
                if not code:
                    continue
                q = _row_to_quote(r, sid, code)
                if q["close"] > 0:
                    out[code] = q
        except Exception:
            continue
    return out


def em_quote_one(code):
    return em_quotes([code]).get(mp.normalize_code(code), {})


def em_kline(code, days=120):
    """返回按日期升序的日线列表 [{date,open,close,high,low,volume,amount,pct,turnover}]"""
    code = mp.normalize_code(code)
    beg = (datetime.now() - __import__("datetime").timedelta(days=max(days * 2, 200))).strftime("%Y%m%d")
    for sid in _secid_by_market(code):
        url = (
            f"{HIST_HOST}/api/qt/stock/kline/get?secid={sid}&klt=101&fqt=1"
            f"&beg={beg}&end=20500101&fields1=f1,f2,f3,f4,f5,f6"
            "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
        )
        try:
            j = http_json(url, timeout=12)
            klines = ((j.get("data") or {}).get("klines") or [])
            rows = []
            for line in klines:
                p = str(line).split(",")
                if len(p) >= 6:
                    rows.append({
                        "date": p[0], "open": _num(p[1]), "close": _num(p[2]),
                        "high": _num(p[3]), "low": _num(p[4]), "volume": _num(p[5]),
                        "amount": _num(p[6]) if len(p) > 6 else 0.0,
                        "pct": _num(p[8]) if len(p) > 8 else 0.0,
                        "turnover": _num(p[10]) if len(p) > 10 else 0.0,
                    })
            if rows:
                return rows[-days:]
        except Exception:
            continue
    return []


def em_index_kline(market, days=120):
    """大盘指数日线（恒指 100.HSI / 标普500 100.SPX / 上证 1.000001）"""
    sid = mp.get_profile(market)["index_secid"]
    beg = (datetime.now() - __import__("datetime").timedelta(days=max(days * 2, 200))).strftime("%Y%m%d")
    url = (
        f"{HIST_HOST}/api/qt/stock/kline/get?secid={sid}&klt=101&fqt=1"
        f"&beg={beg}&end=20500101&fields1=f1,f2,f3,f4,f5,f6"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
    )
    try:
        j = http_json(url, timeout=12)
        klines = ((j.get("data") or {}).get("klines") or [])
        rows = []
        for line in klines:
            p = str(line).split(",")
            if len(p) >= 6:
                rows.append({
                    "date": p[0], "open": _num(p[1]), "close": _num(p[2]),
                    "high": _num(p[3]), "low": _num(p[4]), "volume": _num(p[5]),
                })
        return rows[-days:]
    except Exception:
        return []


def em_rank(market, by="pct", limit=100, min_price=1.0, min_turnover=None):
    """按涨幅 / 成交额取港美股榜单（自动翻页，过滤仙股/ETF/极低流动性）"""
    p = mp.get_profile(market)
    # 非交易时段/集合竞价当日成交额可能极小，只过滤极端低流动性，避免盘前空池
    min_turnover = min_turnover if min_turnover is not None else p["min_turnover"] / 20.0
    fid = "f3" if by == "pct" else "f6"
    fs = urllib.parse.quote(p["em_clist_fs"], safe="+:!,")
    all_rows = []
    for pn in range(1, min(4, (limit // 100) + 2)):
        url = (
            f"{QUOTE_HOST}/api/qt/clist/get?pn={pn}&pz=100&po=1&np=1"
            f"&fltt=2&invt=2&fid={fid}&fs={fs}&{QUOTE_FIELDS}"
        )
        try:
            j = http_json(url, timeout=12)
            diff = ((j.get("data") or {}).get("diff") or [])
            rows = diff.values() if isinstance(diff, dict) else diff
            if not rows:
                break
            all_rows.extend(rows)
        except Exception:
            break
    out = []
    for r in all_rows:
        if not isinstance(r, dict):
            continue
        price = _num(r.get("f2"))
        amount = _num(r.get("f6"))
        if price < min_price or amount < min_turnover:
            continue
        name = str(r.get("f14") or "")
        if any(k in name for k in ("ST", "退市", "Wt", "Warrant", "Right", "RTS", "UNITS", "ETF", "基金", "信托")):
            continue
        if market == "港股" and r.get("f12") and str(r["f12"]).startswith(("028", "030", "031", "032", "072", "073")):
            continue
        if market == "美股" and name.endswith(("ETF", "ETF-SPDR", "ETF-Invesco")):
            continue
        sid = f"{r.get('f13')}.{r.get('f12')}"
        code = mp.normalize_code(f"{r.get('f12')}.{mp.get_profile(market)['futu_market']}")
        out.append(_row_to_quote(r, sid, code))
        if len(out) >= limit:
            break
    return out


def _score_leaders(market, candidates, hot_names=None, index_pct=0.0, news_titles=None):
    """港美股六维资金催化打分（满分12，≥9核心、7–8备选）"""
    if not candidates:
        return []
    hot = set(hot_names or [])
    titles = " ".join(news_titles or [])
    max_amt = max([_num(x.get("amount")) for x in candidates] or [1.0]) or 1.0
    scored = []
    for x in candidates:
        amt = _num(x.get("amount"))
        pct = _num(x.get("pct"))
        vr = _num(x.get("volume_ratio"))
        tr = _num(x.get("turnover_rate"))
        name = str(x.get("name") or "")
        d1 = 2 if amt >= max_amt * 0.35 else 1 if amt >= max_amt * 0.12 else 0
        excess = pct - index_pct
        d2 = 2 if excess >= 5 else 1 if excess >= 1.5 else 0
        d3 = 2 if (hot and name in hot) else 0
        d4 = 2 if vr >= 2 else 1 if vr >= 1.2 or tr >= 3 else 0
        d5 = 1 if pct > 0 and _num(x.get("close")) >= _num(x.get("prev_close")) else 0
        d6 = 1 if (name and name in titles) else 0
        score = d1 + d2 + d3 + d4 + d5 + d6
        grade = "核心" if score >= 9 else "备选" if score >= 7 else "剔除"
        cur = mp.get_profile(market)["currency"]
        scored.append({
            "code": x["code"], "name": name, "sector": (sorted(hot)[0] if hot else "强势行业未获取"),
            "pct": round(pct, 2), "price": round(_num(x.get("close")), 2),
            "amount": round(amt, 2), "score": score, "grade": grade,
            "turnover": round(tr, 2), "volume_ratio": round(vr, 2),
            "buy_cond": f"次日高开≥3%、放量突破且不追高（{market}无涨跌停，不设封单/炸板条件）",
            "stop_loss": "-5%（单笔亏损≤总资金3%）",
            "note": f"六维资金催化 {score}/12 · 成交额{cur}{amt/1e8:.1f}亿",
        })
    scored.sort(key=lambda r: (r["score"], r["amount"]), reverse=True)
    return scored[:10]


def screen_global_market(market, *, hot_days=3, topn=15, max_members=30,
                         year_ma=250, half_ma=120, breakout_pct=3.0,
                         min_streak=3, j_threshold=80,
                         max_3day_gain=7.0, max_day_gain=3.0,
                         include_hot_sectors=True, include_leaders=True,
                         mainline_only=True, allowed_codes=None,
                         hot_members=None, max_candidates=90,
                         strict_mode=False, min_score=5, macd_strict=False):
    """
    港美股 6 条件适配版选股：
      ① 年线/半年线（与 A 股同一公式）
      ② 主线/热点板块成分或强势榜（以富途实时热点 + 涨幅/成交额榜为源）
      ③ MACD 红柱连续递增（同一公式）
      ④ KDJ J < 阈值（同一公式）
      ⑤ 流动性过滤（替代 A 股减持公告条件）
    返回 (results, stats)
    """
    from concurrent.futures import ThreadPoolExecutor
    import signal_core as core

    p = mp.get_profile(market)
    quotes = {}
    for by in ("pct", "amount"):
        for r in em_rank(market, by, limit=max(60, topn * 3)):
            quotes.setdefault(r["code"], r)
    if hot_members:
        for c, info in hot_members.items():
            if c not in quotes:
                quotes[c] = {"code": c, "name": info.get("name") or c,
                             "close": 0, "pct": 0, "amount": p["min_turnover"]}
    allowed = set(str(x) for x in (allowed_codes or []))
    if mainline_only and allowed:
        quotes = {c: q for c, q in quotes.items() if c in allowed}
    if not quotes:
        return [], {"error": f"{market}候选池为空（主线快照未就绪或流动性过滤过严）"}

    # 按成交额与涨幅综合排序，控制日线请求量
    ordered = sorted(quotes.values(),
                     key=lambda q: (q.get("amount", 0) * (1 + abs(q.get("pct", 0)) / 20.0)),
                     reverse=True)[:max_candidates]
    need_days = max(year_ma + 20, 280)

    def _check(q):
        code = q["code"]
        bars = em_kline(code, days=need_days)
        if len(bars) < year_ma:
            return None
        if bars[-1]["amount"] < p["min_turnover"]:
            return None
        closes = [b["close"] for b in bars]
        highs = [b["high"] for b in bars]
        lows = [b["low"] for b in bars]
        vols = [b.get("volume") or 0 for b in bars]
        ok1, ma_desc = core.condition1_ma_arr(closes, year_ma, half_ma, breakout_pct / 100.0)
        if not ok1:
            return None
        sc = core.score_candidate_arr(
            highs, lows, closes, vols,
            min_streak=min_streak, j_threshold=j_threshold,
            max_3day_gain=max_3day_gain, max_day_gain=max_day_gain, year_ma=year_ma,
            macd_strict=macd_strict,
        )
        if not sc:
            return None
        if strict_mode:
            if not (sc["macd_ok"] and sc["j_ok"] and sc["gain_ok"]):
                return None
        elif sc["score"] < min_score:
            return None
        src = []
        if q.get("name") and hot_members and code in hot_members:
            src.append("实时热点板块")
        if q.get("amount", 0) >= p["min_turnover"] * 10:
            src.append("资金活跃")
        src.append(f"成交额{p['currency']}{q.get('amount', 0)/1e8:.1f}亿")
        return {
            "code": code, "name": q.get("name") or code,
            "close": closes[-1], "ma_desc": ma_desc,
            "macd_streak": sc["macd_streak"], "j": float(sc["j"]),
            "gain_3d": sc["gain_3d"], "gain_day": sc["gain_day"], "unlock_clear": None,
            "source": " · ".join(src),
            "pct": round(float(q.get("pct") or 0), 2),
            "score": sc["score"], "quality_score": sc["score"],
            "rating": sc["rating"], "grade": sc["grade"], "buy_type": sc["buy_type"],
            "stop_loss": sc["stop_loss"],
            "is_leader": bool((hot_members or {}).get(code, {}).get("is_leader")),
            "hot_sectors": bool((hot_members or {}).get(code)),
        }

    results = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for r in ex.map(_check, ordered):
            if r:
                results.append(r)
    core.apply_rating(results, strict_mode=strict_mode)
    return results[:40], {
        "buy_date": bar_date(ordered),
        "pool": len(ordered), "reduction": 0, "futu_live": len(hot_members or {}),
        "mainline_filtered": bool(mainline_only and allowed),
        "market": market,
    }


def run_global_simulation(market, cfg, allowed_codes=None, hot_members=None, progress=None, preloaded=None):
    """
    港美股历史回溯模拟（与用户选股/实操信号/实时模拟盘共用同一套主线与短线规则）
    - T-1 收盘出信号，次日开盘买入；T+0、无涨跌停、按市场费率与股数单位
    - 卖出仅用通用规则：止损/止盈/高开分笔/均价线近似/放量滞涨/J回落/到期
    progress: 可选回调 (pct:int, text:str)，用于页面进度条（0-100）
    """
    import signal_core as core

    def _report(pct, text):
        if progress:
            try:
                progress(max(0, min(100, int(pct))), text)
            except Exception:
                pass
    p = mp.get_profile(market)
    year_ma = int(cfg.get("year_ma", 250))
    half_ma = int(cfg.get("half_ma", 120))
    sim_days = int(cfg.get("sim_days", 60))
    start_cash = float(cfg.get("start_cash", 50000))
    start_date = str(cfg.get("start_date") or "").strip()
    end_date = str(cfg.get("end_date") or "").strip()
    end_offset = 0
    if end_date:
        try:
            end_offset = max(0, (datetime.now().date() - datetime.strptime(end_date, "%Y%m%d").date()).days)
        except Exception:
            end_date = ""
    lookback = min(2500, max(year_ma + 20, 280) + end_offset + 30)
    allowed = set(str(x) for x in (allowed_codes or []))

    _pre = preloaded or {}
    if _pre.get("quotes") and _pre.get("bars_map"):
        # 离线优化器使用预先缓存好的候选池与日线，避免重复请求东财
        quotes = {q["code"]: q for q in _pre["quotes"]}
        if cfg.get("mainline_only", True) and allowed:
            quotes = {c: q for c, q in quotes.items() if c in allowed}
        ordered = sorted(quotes.values(), key=lambda q: q.get("amount", 0), reverse=True)[:60]
        bars_map = {q["code"]: _pre["bars_map"][q["code"]] for q in ordered
                    if q["code"] in _pre["bars_map"]}
    else:
        _report(3, f"正在获取 {market} 候选池（涨幅/成交额榜 + 热点成分）…")
        quotes = {}
        for by in ("pct", "amount"):
            for r in em_rank(market, by, limit=100):
                quotes.setdefault(r["code"], r)
        for c, info in (hot_members or {}).items():
            quotes.setdefault(c, {"code": c, "name": info.get("name") or c, "amount": p["min_turnover"]})
        if cfg.get("mainline_only", True) and allowed:
            quotes = {c: q for c, q in quotes.items() if c in allowed}
        ordered = sorted(quotes.values(), key=lambda q: q.get("amount", 0), reverse=True)[:60]
        if not ordered:
            return {"error": f"{market}候选池为空，请确认主线快照或放宽条件"}

        _report(12, f"正在并发拉取 {len(ordered)} 只候选股近 {lookback} 日线（最耗时的一步）…")
        bars_map = {}
        with __import__("concurrent.futures").futures.ThreadPoolExecutor(max_workers=8) as ex:
            for q, bars in zip(ordered, ex.map(lambda x: em_kline(x["code"], days=lookback), ordered)):
                if bars:
                    bars_map[q["code"]] = bars
    if not ordered or not bars_map:
        return {"error": f"{market}日线数据获取失败"}
    dates = sorted({b["date"] for bars in bars_map.values() for b in bars})
    if len(dates) < year_ma + 5:
        return {"error": f"{market}历史交易日不足（{len(dates)}天），请降低年线天数"}
    # 起止日期统一去掉分隔符后再比较（页面传 YYYYMMDD，东财日线为 YYYY-MM-DD）
    _norm = lambda x: str(x or "").replace("-", "")
    _start, _end = _norm(start_date), _norm(end_date)
    if _end:
        dates = [d for d in dates if _norm(d) <= _end]
    if _start:
        dates = [d for d in dates if _norm(d) >= _start]
    if len(dates) < 10:
        return {"error": f"{market}所选区间交易日不足（{len(dates)}天），请放宽起止日期"}
    trade_days = dates if (start_date or end_date) else dates[-(sim_days + 1):]
    _report(22, f"日线已就绪，正在逐日回测（共 {len(trade_days) - 1} 个交易日）…")

    cash = start_cash
    positions = {}
    trade_log = []
    equity_curve = []
    signals_count = 0
    slippage = float(cfg.get("slippage_pct", 0.001))
    comm_rate = float(cfg.get("commission_rate", p["commission_rate"]))
    min_comm = float(cfg.get("min_commission", p["min_commission"]))
    tax_rate = float(cfg.get("stamp_tax_rate", p["stamp_tax_rate"]))
    stop_loss = float(cfg.get("stop_loss_pct", 0.05))
    take_profit = float(cfg.get("take_profit_pct", 0.20))
    ho1 = float(cfg.get("sell_high_open_1_pct", 5.0))
    ho2 = float(cfg.get("sell_high_open_2_pct", 2.0))
    hs_th = float(cfg.get("sell_turnover_pct", 15.0))
    stall_pct = float(cfg.get("sell_stall_pct", 3.0))
    j_hi = float(cfg.get("sell_j_high", 100.0))
    max_hold = int(cfg.get("max_hold_days", 20))
    max_positions = int(cfg.get("max_positions", 5))
    pos_cap = float(cfg.get("position_pct", 0.20))
    max_new = int(cfg.get("max_new_per_day", 2))
    single_risk = float(cfg.get("single_risk_pct", 3.0))
    lot = int(p["lot_size"])
    cur = p["currency"]

    def fee_buy(a):
        return max(a * comm_rate, min_comm)
    def fee_sell(a):
        return max(a * comm_rate, min_comm) + a * tax_rate

    n_steps = max(1, len(trade_days) - 1)
    report_every = max(1, n_steps // 50)
    for i in range(1, len(trade_days)):
        if i == 1 or i % report_every == 0 or i == len(trade_days) - 1:
            _report(22 + i / n_steps * 76,
                    f"正在逐日回测 {trade_days[i]}（第 {i}/{n_steps} 个交易日）…")
        sig_day = trade_days[i - 1]
        buy_day = trade_days[i]
        # 1) 先处理当日持仓卖出
        for code in list(positions.keys()):
            pos = positions[code]
            bar = next((b for b in bars_map.get(code, []) if b["date"] == buy_day), None)
            if not bar:
                continue
            hold = len([d for d in trade_days[:i + 1] if d >= pos["buy_date"]])
            buy_px = pos["buy_price"]
            gap_pct = (bar["open"] / buy_px - 1) * 100
            prev_close = bar["open"]
            reason, raw_px = None, None
            if cfg.get("short_rules", True) and hold >= 1:
                if gap_pct >= ho1:
                    reason, raw_px = f"高开≥{ho1:.0f}%分两笔卖", bar["open"]
                elif ho2 <= gap_pct < ho1 and bar["close"] < (bar["open"] + bar["high"] + bar["low"] + bar["close"]) / 4:
                    reason, raw_px = f"高开{ho2:.0f}%-{ho1:.0f}%站不稳均价近似线", bar["close"]
            if reason is None and bar["low"] <= buy_px * (1 - stop_loss):
                reason, raw_px = "止损", min(bar["open"], buy_px * (1 - stop_loss))
            elif reason is None and bar["high"] >= buy_px * (1 + take_profit):
                reason, raw_px = "止盈", max(bar["open"], buy_px * (1 + take_profit))
            elif reason is None and cfg.get("short_rules", True):
                vol_ratio = bar["volume"] / max(1.0, pos["avg_vol"])
                if vol_ratio > hs_th and bar["pct"] < stall_pct:
                    reason, raw_px = f"放量滞涨(量比>{hs_th:.0f}涨幅<{stall_pct:.0f}%)", bar["close"]
                else:
                    bh = bars_map[code]
                    idx = next((j for j, b in enumerate(bh) if b["date"] == buy_day), -1)
                    if idx >= 10:
                        js = core.kdj_j_arr([b["high"] for b in bh[:idx+1]],
                                            [b["low"] for b in bh[:idx+1]],
                                            [b["close"] for b in bh[:idx+1]], 9)
                        if len(js) >= 2 and js[-2] > j_hi and js[-1] < js[-2]:
                            reason, raw_px = f"J高位回落(>{j_hi:.0f})", bar["close"]
            if reason is None and hold >= max_hold:
                reason, raw_px = "到期", bar["close"]
            if reason is None:
                continue
            sell_px = raw_px * (1 - slippage)
            amount = sell_px * pos["shares"]
            fee = fee_sell(amount)
            pnl = (sell_px - buy_px) * pos["shares"] - fee - pos["buy_fee"]
            cash += amount - fee
            trade_log.append({
                "方向": "卖出", "日期": buy_day, "代码": code, "名称": pos["name"],
                "股数": pos["shares"], "价格": round(sell_px, 3),
                "盈亏": round(pnl, 2), "盈亏%": round(pnl / (buy_px * pos["shares"] + pos["buy_fee"]) * 100, 2),
                "原因": reason,
            })
            del positions[code]

        # 2) T-1 收盘出买点信号
        candidates = []
        for code, bars in bars_map.items():
            hist = [b for b in bars if b["date"] <= sig_day]
            if len(hist) < year_ma:
                continue
            closes = [b["close"] for b in hist]
            if closes[-1] <= 0:
                continue
            ok1, _ = core.condition1_ma_arr(closes, year_ma, half_ma, float(cfg.get("breakout_pct", 3.0)) / 100.0)
            if not ok1:
                continue
            sc = core.score_candidate_arr(
                [b["high"] for b in hist], [b["low"] for b in hist], closes,
                [b.get("volume") or 0 for b in hist],
                min_streak=int(cfg.get("min_streak", 3)),
                j_threshold=float(cfg.get("j_threshold", 80)),
                max_3day_gain=float(cfg.get("max_3day_gain", 7.0)),
                max_day_gain=float(cfg.get("max_day_gain", 3.0)),
                year_ma=year_ma,
                macd_strict=bool(cfg.get("macd_strict", False)),
            )
            if not sc:
                continue
            if cfg.get("strict_mode", False):
                if not (sc["macd_ok"] and sc["j_ok"] and sc["gain_ok"]):
                    continue
            elif sc["score"] < int(cfg.get("min_score", 5)):
                continue
            is_leader = bool(allowed and code in allowed)
            candidates.append({
                "code": code, "score": sc["score"], "quality_score": sc["score"],
                "rating": sc["rating"], "macd_streak": sc["macd_streak"],
                "gain_day": sc["gain_day"], "is_leader": is_leader,
                "hot_sectors": bool(allowed and code in allowed),
            })
        core.apply_rating(candidates, strict_mode=bool(cfg.get("strict_mode", False)))
        signals_count += len(candidates)
        equity = cash + sum(pos["buy_price"] * pos["shares"] for pos in positions.values())
        risk_cap = equity * single_risk / 100.0 / max(stop_loss, 0.01)
        slots = min(max_new, max_positions - len(positions))
        bought = 0
        for cand in candidates:
            code = cand["code"]
            if bought >= slots:
                break
            if code in positions:
                continue
            bar = next((b for b in bars_map[code] if b["date"] == buy_day), None)
            if not bar or bar["open"] <= 0:
                continue
            buy_px = bar["open"] * (1 + slippage)
            alloc = min(cash / max(1, slots - bought), equity * pos_cap, risk_cap)
            shares = int(alloc / (buy_px * (1 + comm_rate)) // lot) * lot
            if shares < lot:
                continue
            amount = buy_px * shares
            fee = fee_buy(amount)
            if amount + fee > cash:
                shares = max(0, int((cash - fee) / buy_px // lot) * lot)
                if shares < lot:
                    continue
                amount = buy_px * shares
                fee = fee_buy(amount)
            cash -= amount + fee
            prev_vol = sum(b["volume"] for b in bars_map[code] if b["date"] <= sig_day) / max(1, len([b for b in bars_map[code] if b["date"] <= sig_day]))
            positions[code] = {
                "code": code, "name": quotes.get(code, {}).get("name") or code,
                "shares": shares, "buy_price": buy_px, "buy_fee": fee,
                "buy_date": buy_day, "avg_vol": max(1.0, prev_vol),
            }
            trade_log.append({
                "方向": "买入", "日期": buy_day, "代码": code, "名称": positions[code]["name"],
                "股数": shares, "价格": round(buy_px, 3),
                "盈亏": 0, "盈亏%": 0,
                "原因": f"{market}主线{cand['rating']}级信号(潜力{cand['potential']:.0f})",
            })
            bought += 1

        mark = {}
        for code, pos in positions.items():
            b = next((x for x in bars_map.get(code, []) if x["date"] == buy_day), None)
            mark[code] = (b["close"] if b else pos["buy_price"]) * pos["shares"]
        eq = cash + sum(mark.values())
        equity_curve.append({"date": buy_day, "equity": round(eq, 2)})

    _report(100, f"{market} 模拟盘运行完成")
    end_equity = equity_curve[-1]["equity"] if equity_curve else start_cash
    peak, mdd = start_cash, 0.0
    for e in equity_curve:
        peak = max(peak, e["equity"])
        mdd = max(mdd, (peak - e["equity"]) / peak * 100)
    closed = [x for x in trade_log if x["方向"] == "卖出"]
    wins = sum(1 for x in closed if x["盈亏"] > 0)
    return {
        "market": market, "currency": cur,
        "period": f"{trade_days[0]} ~ {trade_days[-1]}",
        "start_cash": start_cash, "end_equity": end_equity,
        "total_return": (end_equity / start_cash - 1) * 100,
        "max_drawdown": mdd, "win_rate": (wins / len(closed) * 100) if closed else 0.0,
        "wins": wins, "trades": len(closed), "signals_count": signals_count,
        "positions": [{"代码": c, "名称": v["name"], "股数": v["shares"],
                       "买入价": round(v["buy_price"], 3), "买入日期": v["buy_date"]}
                      for c, v in positions.items()],
        "equity_curve": equity_curve,
        "trade_log": trade_log,
    }


def bar_date(rows):
    return datetime.now().strftime("%Y-%m-%d")


def analyze_market(market, hot_sectors=None, news_titles=None):
    """
    港美股主线四层证据链（与 A 股 mainline_core.analyze 输出结构兼容，但口径独立）：
      ① 新闻催化（东财快讯命中行业/个股名）
      ② 板块合力（富途板块指数实时涨幅 / 热点板块）
      ③ 强势梯队（涨幅与成交额双高的资金合力，替代涨停梯队）
      ④ 大资金（成交额 TOP10 / 涨幅 TOP10 与主线重合度）
    """
    p = mp.get_profile(market)
    try:
        import mainline_core as mc
        news = mc.fetch_news(25)
    except Exception:
        news = []
    titles = [str(n.get("title") or "") for n in news]
    if news_titles:
        titles += list(news_titles)

    idx_kl = em_index_kline(market, days=10)
    idx_pct = ((idx_kl[-1]["close"] / idx_kl[-2]["close"] - 1) * 100) if len(idx_kl) >= 2 else 0.0

    top_pct = em_rank(market, "pct", limit=60)
    top_amt = em_rank(market, "amount", limit=60)
    hot = hot_sectors or []
    hot_names = [str(s.get("sector_name") or s.get("name") or "") for s in hot[:10]]

    # 板块合力：富途板块热点名次 + 涨幅
    c2 = 2 if hot and any(_num(s.get("pct_change") or s.get("pct")) > 1.5 for s in hot) else 1 if hot else 0
    # 强势梯队：涨幅榜中涨幅>5% 且成交额达阈值的数量
    strong = [x for x in top_pct if x["pct"] >= 5 and x["amount"] >= p["min_turnover"] / 10.0]
    c3 = 2 if len(strong) >= 5 else 1 if len(strong) >= 2 else 0
    # 大资金：成交额榜与涨幅榜重合
    amt_codes = {x["code"] for x in top_amt[:10]}
    pct_codes = {x["code"] for x in top_pct[:10]}
    overlap = len(amt_codes & pct_codes)
    c4 = 2 if overlap >= 3 else 1 if overlap >= 1 else 0
    # 新闻催化：东财快讯命中个股或高频行业词
    kw = ("AI", "算力", "芯片", "半导体", "降息", "美联储", "财报", "关税", "科技", "新能源", "医药", "黄金")
    c1 = 2 if any(any(k in t for k in kw) for t in titles) else 0

    # 主线结论：4 层各 0–2 分（满分 8），至少 3 层命中且 ≥5 分，不硬凑
    score8 = c1 + c2 + c3 + c4
    layers = sum(1 for c in (c1, c2, c3, c4) if c >= 1)
    main_name = hot_names[0] if hot_names else ("资金合力（板块热点待同步）" if c3 + c4 >= 3 else "未形成明确主线")
    verdict = (f"{market}主线：{main_name}（{score8}/8 分 · {layers}/4 层命中：新闻{c1} 板块{c2} 强势梯队{c3} 大资金{c4}）"
               if layers >= 3 and score8 >= 5 else
               f"{market}主线不集中（{score8}/8 分 · {layers}/4 层），以观察与轻仓试错为主")

    # 情绪与仓位（港美股无涨停/连板/封板率，改用指数与广度）
    up_ratio = (sum(1 for x in top_pct if x["pct"] > 0) / max(1, len(top_pct))) * 100
    if idx_pct >= 1.0 and up_ratio >= 60 and c3 == 2:
        stage, band, cap, mode = "强势进攻", "70%–90%", "20%", "趋势跟随+回踩低吸"
    elif idx_pct >= 0 and up_ratio >= 45:
        stage, band, cap, mode = "均衡轮动", "40%–60%", "15%", "主线低吸/高抛"
    elif idx_pct < -1.0 or up_ratio < 30:
        stage, band, cap, mode = "退潮/避险", "0%–20%", "10%", "禁开新仓/减仓"
    else:
        stage, band, cap, mode = "试仓观察", "20%–40%", "10%", "轻仓试错"

    # 候选取涨幅榜与成交额榜并集，按六维打分
    seen = {}
    for x in top_pct[:40] + top_amt[:40]:
        seen.setdefault(x["code"], x)
    leaders = _score_leaders(market, list(seen.values()), hot_names, idx_pct, titles)

    hot_rows = [{
        "name": str(s.get("sector_name") or s.get("name") or ""),
        "kind": str(s.get("kind") or "板块"),
        "pct": round(_num(s.get("pct_change") or s.get("pct")), 2),
        "amount": round(_num(s.get("turnover") or s.get("amount")), 2),
        "layers": c2 + c4,
        "lead_name": str(s.get("leader_name") or "--"),
    } for s in hot[:10]]

    def _simple_rows(rows, key):
        return [{
            "code": r["code"], "name": r["name"], "price": round(_num(r.get("close")), 2),
            "pct": round(_num(r.get("pct")), 2), "amount": round(_num(r.get("amount")), 2),
            key: round(_num(r.get("amount")), 2),
        } for r in rows[:10]]

    now = datetime.now()
    return {
        "date": now.strftime("%Y-%m-%d"),
        "market": market,
        "verdict": verdict,
        "sentiment": {
            "stage": stage, "position_band": band, "single_cap": cap, "mode": mode,
            "seal_rate": "-", "max_board": "-", "prev_premium": None, "prev_premium_txt": "未获取",
            "limit_up": "-", "broken_board": "-", "index_pct": round(idx_pct, 2),
            "up_ratio": round(up_ratio, 1),
        },
        "mainline": {
            "name": main_name, "c1": c1, "c2": c2, "c3": c3, "c4": c4,
            "lead_name": leaders[0]["name"] if leaders else "--",
            "zt_cnt": 0, "model": p["leader_model"],
        },
        "hot_sectors": hot_rows,
        "top10_leaders": leaders,
        "amount_top10": _simple_rows(top_amt, "amount"),
        "pct_top10": _simple_rows(top_pct, "pct"),
        "news": news[:10],
        "zt_map": {},
        "updated_at": now.isoformat(),
    }
