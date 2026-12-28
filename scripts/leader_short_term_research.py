# -*- coding: utf-8 -*-
"""
近半年 A 股龙头股 K 线特性与短线买卖点量化研究（在 ECS 上运行）
数据源：Tushare Pro（daily / daily_basic / limit_list_d / stock_basic / index_daily）
窗口：2026-06-29 ~ 2026-12-28（热身数据自 2025-11-01）
输出：/opt/ashare-live-sim/cache/leader_research.json
"""
import gzip
import json
import os
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

ENV = "/opt/ashare-live-sim/.env"
OUT = "/opt/ashare-live-sim/cache/leader_research.json"
HIST = "/opt/ashare-live-sim/cache/hist_all.json.gz"
START = "20260629"
END = "20261228"
WARM = "20251101"
URL = "https://api.tushare.pro"

TOKEN = None
for line in open(ENV, encoding="utf-8"):
    if line.startswith("TUSHARE_TOKEN="):
        TOKEN = line.split("=", 1)[1].strip().strip('"')
        break
assert TOKEN, "TUSHARE_TOKEN missing"


def ts(api, params, fields="", retry=3):
    payload = {"api_name": api, "token": TOKEN, "params": params, "fields": fields}
    for i in range(retry):
        try:
            r = requests.post(URL, json=payload, timeout=40).json()
            if r.get("code") == 0 and r.get("data"):
                d = r["data"]
                return pd.DataFrame(d["items"], columns=d["fields"])
            if r.get("code") == 0:
                return pd.DataFrame()
        except Exception as e:
            if i == retry - 1:
                print("TS_ERR", api, params, str(e)[:100], flush=True)
        time.sleep(0.4 * (i + 1))
    return pd.DataFrame()


def par_map(fn, items, workers=12):
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(fn, items))


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------- 1. 交易日历与涨停池 ----------
cal = ts("trade_cal", {"start_date": WARM, "end_date": END, "exchange": "SSE"}, "cal_date,is_open")
cal = sorted(cal[cal["is_open"] == 1]["cal_date"].astype(str).tolist())
half_days = [d for d in cal if START <= d <= END]
warm_days = [d for d in cal if WARM <= d < START]
log("trade_days", len(cal), "half", len(half_days), half_days[0], half_days[-1])


def fetch_limit(d):
    df = ts("limit_list_d", {"trade_date": d}, retry=5)
    if not len(df):
        time.sleep(0.8)
        df = ts("limit_list_d", {"trade_date": d}, retry=5)
    if len(df):
        df["trade_date"] = d
    return df


lim_parts = par_map(fetch_limit, half_days, 8)
miss = [d for d, x in zip(half_days, lim_parts) if not len(x)]
if miss:
    log("retry_missing_limit_days", len(miss))
    for d in miss:
        time.sleep(0.5)
        x = fetch_limit(d)
        if len(x):
            lim_parts[half_days.index(d)] = x
miss = [d for d, x in zip(half_days, lim_parts) if not len(x)]
log("limit_days_ok", len(half_days) - len(miss), "/", len(half_days), "missing", miss)
limits = pd.concat([x for x in lim_parts if len(x)], ignore_index=True)
limits_u = limits[limits["limit"] == "U"].copy()   # 仅涨停封板
limits_z = limits[limits["limit"] == "Z"].copy()   # 炸板
limits_d = limits[limits["limit"] == "D"].copy()   # 跌停
for df in (limits_u, limits_z, limits_d):
    df["up_stat"] = df["up_stat"].astype(str)
    df["limit_times"] = pd.to_numeric(df["limit_times"], errors="coerce").fillna(0).astype(int)
    df["open_times"] = pd.to_numeric(df["open_times"], errors="coerce").fillna(0).astype(int)
    df["turnover_ratio"] = pd.to_numeric(df["turnover_ratio"], errors="coerce").fillna(0)
limits_u = limits_u.sort_values(["ts_code", "trade_date"])
log("limit_rows", len(limits_u), "U", "Z", len(limits_z), "D", len(limits_d), "unique_codes", limits_u["ts_code"].nunique())

# 每只股票连板/涨停统计
lim_by_code = {c: g.reset_index(drop=True) for c, g in limits_u.groupby("ts_code")}

# ---------- 2. 用本地缓存初筛全市场半年涨幅 ----------
cache = json.load(gzip.open(HIST, "rt", encoding="utf-8"))
dates = cache["dates"]
di = {d: i for i, d in enumerate(dates)}
i0, i1 = di.get(START), di.get(END)
assert i0 is not None and i1 is not None, "hist cache does not cover half year"
bars = cache["bars"]

basic = ts("stock_basic", {"list_status": "L"}, "ts_code,name,list_date,market,industry")
basic["list_date"] = basic["list_date"].astype(str).str.replace("-", "", regex=False)
info = basic.set_index("ts_code").to_dict("index")

lim_stat = {}
for c, g in lim_by_code.items():
    lt = g["limit_times"].tolist()
    max_board = max(lt) if lt else 0
    lim_stat[c] = {
        "limit_cnt": len(g),
        "max_board": max_board,
        "max_open_times": int(g["open_times"].max()),
        "first_limit": g["trade_date"].iloc[0],
        "last_limit": g["trade_date"].iloc[-1],
        "industry": g["industry"].iloc[0] if "industry" in g.columns else "",
        "name": g["name"].iloc[0],
    }

rows = []
for c, arr in bars.items():
    if len(arr) < (i1 + 1) * 5:
        continue
    p0 = arr[5 * i0 + 3]
    p1 = arr[5 * i1 + 3]
    if p0 <= 0 or p1 <= 0:
        continue
    ret = (p1 / p0 - 1) * 100
    st = lim_stat.get(c, {})
    inf = info.get(c, {})
    rows.append({
        "ts_code": c, "name": inf.get("name", st.get("name", c)),
        "list_date": inf.get("list_date", "19900101"),
        "half_ret": ret, "limit_cnt": st.get("limit_cnt", 0),
        "max_board": st.get("max_board", 0),
        "industry": inf.get("industry", st.get("industry", "")),
    })
cand = pd.DataFrame(rows)
cand = cand[~cand["name"].str.contains("ST|退", na=False)]
cand = cand[cand["list_date"] <= "20260401"]  # 上市满约 60 交易日
cand_all = cand.copy()
cand = cand[((cand["half_ret"] >= 40) & (cand["limit_cnt"] >= 2)) | (cand["max_board"] >= 4)]
cand["score"] = cand["half_ret"].rank(pct=True) * 0.55 + cand["limit_cnt"].rank(pct=True) * 0.25 + cand["max_board"].rank(pct=True) * 0.20
cand = cand.sort_values("score", ascending=False).head(300).reset_index(drop=True)
leader_codes = set(cand["ts_code"])
# 全市场随机对照组（排除龙头候选），用于剔除"事后选股偏差"
rng = np.random.default_rng(2026)
ctrl_pool = cand_all[~cand_all["ts_code"].isin(leader_codes)]
ctrl_codes = ctrl_pool["ts_code"].tolist()
ctrl_codes = list(rng.choice(ctrl_codes, size=min(400, len(ctrl_codes)), replace=False))
log("candidates", len(cand), "median_half_ret", round(cand["half_ret"].median(), 1), "control", len(ctrl_codes))

# ---------- 3. 精确拉取候选股日线 + 估值/换手/量比 ----------
def fetch_one(c):
    d = ts("daily", {"ts_code": c, "start_date": WARM, "end_date": END},
           "ts_code,trade_date,open,high,low,close,pre_close,change,pct_chg,vol,amount")
    b = ts("daily_basic", {"ts_code": c, "start_date": WARM, "end_date": END},
           "ts_code,trade_date,turnover_rate,volume_ratio,circ_mv")
    if len(d):
        d = d.merge(b[["trade_date", "turnover_rate", "volume_ratio", "circ_mv"]], on="trade_date", how="left")
        d = d.sort_values("trade_date").reset_index(drop=True)
    return c, d


pairs = par_map(fetch_one, cand["ts_code"].tolist() + ctrl_codes, 12)
stock_data = {c: d for c, d in pairs if len(d) >= 160}
log("loaded_stocks", len(stock_data))

# ---------- 4. 复权价格与指标 ----------
def build_frame(c, d):
    d = d.copy()
    d["date"] = d["trade_date"].astype(str)
    # 用 pct_chg 重建前复权价（自然处理除权除息）
    pct = pd.to_numeric(d["pct_chg"], errors="coerce").fillna(0).values
    raw_c = pd.to_numeric(d["close"], errors="coerce").values
    adj_c = np.zeros(len(d))
    adj_c[0] = raw_c[0]
    for i in range(1, len(d)):
        adj_c[i] = adj_c[i - 1] * (1 + pct[i] / 100.0)
    k = adj_c / np.where(raw_c > 0, raw_c, 1.0)
    d["c"] = adj_c
    d["o"] = pd.to_numeric(d["open"], errors="coerce").values * k
    d["h"] = pd.to_numeric(d["high"], errors="coerce").values * k
    d["l"] = pd.to_numeric(d["low"], errors="coerce").values * k
    d["v"] = pd.to_numeric(d["vol"], errors="coerce").fillna(0).values
    d["amt"] = pd.to_numeric(d["amount"], errors="coerce").fillna(0).values
    d["pct"] = pct
    d["turn"] = pd.to_numeric(d["turnover_rate"], errors="coerce").fillna(0).values
    d["vr"] = pd.to_numeric(d["volume_ratio"], errors="coerce").fillna(0).values
    d["circ_mv"] = pd.to_numeric(d["circ_mv"], errors="coerce").fillna(0).values

    c_s = d["c"]
    d["ma5"] = c_s.rolling(5).mean()
    d["ma10"] = c_s.rolling(10).mean()
    d["ma20"] = c_s.rolling(20).mean()
    d["ma60"] = c_s.rolling(60).mean()
    d["ma120"] = c_s.rolling(120).mean()
    d["vma5"] = d["v"].rolling(5).mean().shift(1)
    d["vol_ratio_5"] = d["v"] / d["vma5"].replace(0, np.nan)
    d["hh20"] = d["h"].rolling(20).max().shift(1)
    d["cc20"] = d["c"].rolling(20).max().shift(1)
    d["ret20"] = c_s / c_s.shift(20) - 1
    d["ret5"] = c_s / c_s.shift(5) - 1
    d["dd20"] = c_s / d["h"].rolling(20).max() - 1

    # MACD(12,26,9)
    e12 = c_s.ewm(span=12, adjust=False).mean()
    e26 = c_s.ewm(span=26, adjust=False).mean()
    dif = e12 - e26
    dea = dif.ewm(span=9, adjust=False).mean()
    d["macd"] = 2 * (dif - dea)
    # 红柱连续递增天数
    streak_inc = np.zeros(len(d), dtype=int)
    for i in range(1, len(d)):
        if d["macd"].iat[i] > 0 and d["macd"].iat[i] > d["macd"].iat[i - 1]:
            streak_inc[i] = streak_inc[i - 1] + 1
    d["macd_up"] = streak_inc

    # KDJ(9,3,3)
    low9 = d["l"].rolling(9).min()
    high9 = d["h"].rolling(9).max()
    rsv = (d["c"] - low9) / (high9 - low9).replace(0, np.nan) * 100
    rsv = rsv.fillna(50)
    K, D = [], []
    kk, dd = 50.0, 50.0
    for x in rsv.values:
        kk = (2 * kk + x) / 3
        dd = (2 * dd + kk) / 3
        K.append(kk); D.append(dd)
    d["K"] = K; d["D"] = D; d["J"] = 3 * np.array(K) - 2 * np.array(D)

    # RSI14
    delta = c_s.diff()
    up = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    dn = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    d["rsi14"] = 100 - 100 / (1 + up / dn.replace(0, np.nan))

    # 布林带
    mb = c_s.rolling(20).mean()
    sd = c_s.rolling(20).std()
    d["boll_pb"] = (c_s - (mb - 2 * sd)) / ((mb + 2 * sd) - (mb - 2 * sd)).replace(0, np.nan)

    # K 线形态
    rng = (d["h"] - d["l"]).replace(0, np.nan)
    d["body_pct"] = (d["c"] - d["o"]).abs() / rng
    d["upper_shadow"] = (d["h"] - np.maximum(d["o"], d["c"])) / rng
    d["lower_shadow"] = (np.minimum(d["o"], d["c"]) - d["l"]) / rng
    d["gap"] = d["o"] / d["c"].shift(1) - 1

    # 涨停/连板/炸板（用 pct_chg 与 limit_list_d 双重确认）
    lim = lim_by_code.get(c)
    lim_map = {}
    if lim is not None:
        for _, r in lim.iterrows():
            lim_map[r["trade_date"]] = {
                "times": int(r["limit_times"]), "open_times": int(r["open_times"]),
                "up_stat": r["up_stat"], "turn": float(r["turnover_ratio"]),
                "fd": float(r["fd_amount"]) if pd.notna(r["fd_amount"]) else 0.0,
                "first_time": str(r["first_time"]), "industry": r["industry"],
            }
    d["is_limit"] = [1 if x in lim_map else 0 for x in d["date"]]
    d["board"] = [lim_map[x]["times"] if x in lim_map else 0 for x in d["date"]]
    d["open_times"] = [lim_map[x]["open_times"] if x in lim_map else 0 for x in d["date"]]
    d["limit_turn"] = [lim_map[x]["turn"] if x in lim_map else np.nan for x in d["date"]]
    d["fd_amount"] = [lim_map[x]["fd"] if x in lim_map else np.nan for x in d["date"]]
    d["first_time"] = [lim_map[x]["first_time"] if x in lim_map else "" for x in d["date"]]
    # 理论涨停阈值
    pre6 = c[:6]
    th = 29.5 if pre6.startswith(("43", "83", "87", "92")) else (19.5 if pre6.startswith(("30", "68")) else 9.5)
    d["touch_limit"] = ((d["pct"] >= th) | (d["is_limit"] == 1)).astype(int)
    d["broken_limit"] = ((d["touch_limit"] == 1) & (d["is_limit"] == 0)).astype(int)
    # 过去 10 日涨停次数 / 最高连板
    d["lim_cnt10"] = d["is_limit"].rolling(10).sum().shift(1).fillna(0)
    d["max_board5"] = d["board"].rolling(5).max().shift(1).fillna(0)
    d["code"] = c
    d["name"] = info.get(c, {}).get("name", c)
    d["industry"] = info.get(c, {}).get("industry", lim_map.get(d["date"].iat[0], {}).get("industry", ""))
    return d


frames = {c: build_frame(c, d) for c, d in stock_data.items()}
log("frames_ready", len(frames))

# ---------- 5. 事件定义 ----------
def ev_buy(df, i):
    """返回当日触发的买点列表（只用截至 i 日收盘的数据）"""
    r = df.iloc[i]
    if i < 60 or not (START <= r["date"] <= END):
        return []
    prev = df.iloc[i - 1]
    out = []
    # B1 首板放量启动
    if r["is_limit"] == 1 and r["board"] == 1 and r["vol_ratio_5"] >= 1.5 and r["c"] > r["ma20"]:
        out.append("B1_首板放量站上MA20")
    # B2 二板确认
    if r["is_limit"] == 1 and r["board"] == 2 and prev["is_limit"] == 1:
        out.append("B2_二板确认")
    # B3 分歧转一致（前日炸板或高开弱转强后封板）
    if r["is_limit"] == 1 and r["board"] >= 2 and (prev["broken_limit"] == 1 or prev["open_times"] >= 2):
        out.append("B3_烂板后弱转强")
    # B4 龙头首阴低吸（近5日有≥2连板，今日断板收阴不破MA5）
    if r["is_limit"] == 0 and prev["max_board5"] >= 2 and r["c"] < r["o"] and r["c"] >= r["ma5"] and r["pct"] > -7:
        out.append("B4_连板后首阴不破MA5")
    # B5 缩量回踩5日线（近10日有涨停）
    if (r["lim_cnt10"] >= 1 and prev["c"] >= prev["ma5"] and r["l"] <= r["ma5"] < r["c"]
            and r["vol_ratio_5"] < 0.85):
        out.append("B5_缩量回踩MA5")
    # B6 放量突破20日新高（非涨停）
    if (r["is_limit"] == 0 and r["c"] >= r["cc20"] and 3 <= r["pct"] <= 11
            and r["vol_ratio_5"] >= 1.8 and r["c"] > r["ma20"] and r["c"] > r["ma60"]):
        out.append("B6_放量突破20日新高")
    # B7 高位接力（反例对照）
    if r["is_limit"] == 1 and r["board"] >= 5:
        out.append("B7_高位5板以上接力")
    # B8 MACD红柱连增+站上MA60
    if (r["macd_up"] >= 3 and r["c"] > r["ma60"] and r["c"] > r["ma20"]
            and r["vol_ratio_5"] >= 1.2 and r["is_limit"] == 0):
        out.append("B8_MACD连红递增")
    return out


def ev_sell(df, i):
    r = df.iloc[i]
    if i < 60 or not (START <= r["date"] <= END):
        return []
    prev = df.iloc[i - 1]
    active = r["lim_cnt10"] >= 1 or prev["max_board5"] >= 1
    if not active:
        return []
    out = []
    if prev["c"] >= prev["ma5"] and r["c"] < r["ma5"]:
        out.append("S1_跌破MA5")
    if prev["is_limit"] == 1 and r["is_limit"] == 0:
        out.append("S2_断板未涨停")
    if r["turn"] >= 15 and r["pct"] < 3 and (r["ret20"] >= 0.25 or r["max_board5"] >= 2):
        out.append("S3_高位换手超15滞涨")
    if r["broken_limit"] == 1 and prev["lim_cnt10"] >= 1:
        out.append("S4_炸板未回封")
    if prev["J"] > 100 and r["J"] < prev["J"] and r["ret20"] >= 0.20:
        out.append("S5_KDJ_J高位回落")
    if (0 < r["macd"] < prev["macd"] or r["macd"] <= 0 < prev["macd"]) and r["ret20"] >= 0.20:
        out.append("S6_MACD红柱缩短或死叉")
    if r["c"] < prev["l"]:
        out.append("S7_跌破前日最低")
    return out


def make_fwd(cc, oo, ll, hh, dates_arr, i, code, name, industry):
    base = cc[i]
    rec = {"code": code, "name": name, "industry": industry, "date": str(dates_arr[i]),
           "close": round(float(base), 3), "next_open": round(float(oo[i + 1]) if i + 1 < len(cc) else float(base), 3)}
    for k in (1, 2, 3, 5, 10):
        rec[f"f{k}"] = round((cc[i + k] / base - 1) * 100, 2) if i + k < len(cc) else None
    rec["open_f1"] = round((cc[i + 1] / oo[i + 1] - 1) * 100, 2) if i + 1 < len(cc) else None
    rec["open_f5"] = round((cc[i + 5] / oo[i + 1] - 1) * 100, 2) if i + 5 < len(cc) else None
    rec["mdd10"] = round((min(ll[i + 1:i + 11]) / base - 1) * 100, 2) if i + 1 < len(cc) else None
    return rec


buy_ev = defaultdict(list)
sell_ev = defaultdict(list)
buy_ev_ctrl = defaultdict(list)
sell_ev_ctrl = defaultdict(list)
all_buy = []
all_sell = []

for c, df in frames.items():
    n = len(df)
    cc = df["c"].values
    oo = df["o"].values
    ll = df["l"].values
    hh = df["h"].values
    dates_arr = df["date"].values
    is_leader = c in leader_codes
    for i in range(60, n - 1):
        bs = ev_buy(df, i)
        ss = ev_sell(df, i)
        for ev in bs:
            rec = make_fwd(cc, oo, ll, hh, dates_arr, i, c, df["name"].iat[i], df["industry"].iat[i])
            if is_leader:
                buy_ev[ev].append(rec)
                all_buy.append((ev, rec))
            else:
                buy_ev_ctrl[ev].append(rec)
        for ev in ss:
            rec = make_fwd(cc, oo, ll, hh, dates_arr, i, c, df["name"].iat[i], df["industry"].iat[i])
            (sell_ev if is_leader else sell_ev_ctrl)[ev].append(rec)


def summarize(records):
    out = {}
    for k in ("f1", "f2", "f3", "f5", "f10", "open_f1", "open_f5", "mdd10"):
        vals = [r[k] for r in records if r.get(k) is not None]
        if not vals:
            out[k] = None; continue
        arr = np.array(vals)
        out[k] = {
            "n": len(vals),
            "mean": round(float(arr.mean()), 2),
            "median": round(float(np.median(arr)), 2),
            "win": round(float((arr > 0).mean() * 100), 1) if k != "mdd10" else None,
        }
    out["codes"] = len({r["code"] for r in records})
    return out


buy_stats = {k: summarize(v) for k, v in sorted(buy_ev.items())}
sell_stats = {k: summarize(v) for k, v in sorted(sell_ev.items())}
buy_stats_ctrl = {k: summarize(v) for k, v in sorted(buy_ev_ctrl.items())}
sell_stats_ctrl = {k: summarize(v) for k, v in sorted(sell_ev_ctrl.items())}
log("buy_events", sum(len(v) for v in buy_ev.values()), "sell_events", sum(len(v) for v in sell_ev.values()),
    "ctrl_buy", sum(len(v) for v in buy_ev_ctrl.values()))

# ---------- 6. 特征对比：启动前 vs 高位 vs 全样本 ----------
def nanavg(x):
    vals = [v for v in x if pd.notna(v)]
    return float(np.mean(vals)) if vals else float("nan")


def feat_profile(df, idxs):
    if not idxs:
        return {}
    d = df.iloc[idxs]
    return {
        "n": len(idxs),
        "pct": round(float(d["pct"].mean()), 2),
        "turn": round(float(d["turn"].mean()), 2),
        "vol_ratio_5": round(float(d["vol_ratio_5"].mean()), 2),
        "body_pct": round(nanavg(d["body_pct"]), 3),
        "upper_shadow": round(nanavg(d["upper_shadow"]), 3),
        "gap": round(float(d["gap"].mean() * 100), 2),
        "ret20": round(float(d["ret20"].mean() * 100), 2),
        "dd20": round(float(d["dd20"].mean() * 100), 2),
        "above_ma20": round(float((d["c"] > d["ma20"]).mean() * 100), 1),
        "above_ma60": round(float((d["c"] > d["ma60"]).mean() * 100), 1),
        "macd_red": round(float((d["macd"] > 0).mean() * 100), 1),
        "macd_up3": round(float((d["macd_up"] >= 3).mean() * 100), 1),
        "kdj_j": round(float(d["J"].mean()), 1),
        "rsi14": round(float(d["rsi14"].mean()), 1),
        "boll_pb": round(float(d["boll_pb"].mean()), 2),
        "ma5_gt_ma20": round(float((d["ma5"] > d["ma20"]).mean() * 100), 1),
    }


# 按全局汇总（跨股票需逐股算再平均，仅龙头样本）
def cross_profile(pred):
    profs = []
    for c, df in frames.items():
        if c not in leader_codes:
            continue
        idxs = [i for i in range(60, len(df)) if START <= df["date"].iat[i] <= END and pred(df, i)]
        if idxs:
            p = feat_profile(df, idxs)
            p["code"] = c; p["name"] = info.get(c, {}).get("name", c)
            profs.append(p)
    if not profs:
        return {}
    keys = [k for k in profs[0] if k not in ("code", "name")]
    agg = {"n": sum(p["n"] for p in profs), "stocks": len(profs)}
    for k in keys:
        agg[k] = round(nanavg([p[k] for p in profs]), 3)
    return agg


features = {
    "首板日": cross_profile(lambda df, i: df["is_limit"].iat[i] == 1 and df["board"].iat[i] == 1),
    "二板日": cross_profile(lambda df, i: df["is_limit"].iat[i] == 1 and df["board"].iat[i] == 2),
    "高位5板以上": cross_profile(lambda df, i: df["is_limit"].iat[i] == 1 and df["board"].iat[i] >= 5),
    "断板首阴": cross_profile(lambda df, i: df["is_limit"].iat[i] == 0 and df["max_board5"].iat[i] >= 2 and df["c"].iat[i] < df["o"].iat[i]),
    "缩量回踩MA5": cross_profile(lambda df, i: df["lim_cnt10"].iat[i] >= 1 and df["l"].iat[i] <= df["ma5"].iat[i] < df["c"].iat[i] and df["vol_ratio_5"].iat[i] < 0.85),
    "全部样本日": cross_profile(lambda df, i: True),
}

# ---------- 7. 半年龙头榜 + 典型案例日线 ----------
leader_rows = []
for c, df in frames.items():
    if c not in leader_codes:
        continue
    sub = df[(df["date"] >= START) & (df["date"] <= END)]
    if len(sub) < 20:
        continue
    st = lim_stat.get(c, {})
    leader_rows.append({
        "code": c, "name": info.get(c, {}).get("name", c),
        "industry": info.get(c, {}).get("industry", st.get("industry", "")),
        "half_ret": round((float(sub["c"].iat[-1]) / float(sub["c"].iat[0]) - 1) * 100, 1),
        "limit_cnt": int(sub["is_limit"].sum()), "max_board": int(sub["board"].max()),
        "first_limit": st.get("first_limit", ""), "last_limit": st.get("last_limit", ""),
    })
leader_rows.sort(key=lambda x: (x["half_ret"] + x["limit_cnt"] * 3), reverse=True)

# 典型龙头K线（按半年涨幅+涨停次数综合挑 6 只，输出半年日线供图表）
case_codes = [r["code"] for r in leader_rows[:6]]
cases = {}
for c in case_codes:
    df = frames.get(c)
    if df is None:
        continue
    sub = df[(df["date"] >= START) & (df["date"] <= END)]
    cases[c] = {
        "name": info.get(c, {}).get("name", c),
        "dates": sub["date"].astype(str).tolist(),
        "close": [round(float(x), 2) for x in sub["c"]],
        "pct": [round(float(x), 2) for x in sub["pct"]],
        "turn": [round(float(x), 2) for x in sub["turn"]],
        "ma5": [round(float(x), 2) if pd.notna(x) else None for x in sub["ma5"]],
        "ma20": [round(float(x), 2) if pd.notna(x) else None for x in sub["ma20"]],
        "board": [int(x) for x in sub["board"]],
        "macd": [round(float(x), 3) for x in sub["macd"]],
        "j": [round(float(x), 1) for x in sub["J"]],
    }

# ---------- 8. 市场情绪（涨停/跌停家数月度） ----------
month_sent = defaultdict(lambda: {"days": 0, "limit_sum": 0, "down_sum": 0, "z_sum": 0,
                                  "board2": 0, "board3plus": 0, "broken_sum": 0, "max_board": 0})
for d in half_days:
    sub = limits_u[limits_u["trade_date"] == d]
    m = d[:6]
    month_sent[m]["days"] += 1
    month_sent[m]["limit_sum"] += len(sub)
    month_sent[m]["down_sum"] += int((limits_d["trade_date"] == d).sum())
    month_sent[m]["z_sum"] += int((limits_z["trade_date"] == d).sum())
    if len(sub):
        month_sent[m]["board2"] += int((sub["limit_times"] >= 2).sum())
        month_sent[m]["board3plus"] += int((sub["limit_times"] >= 3).sum())
        month_sent[m]["max_board"] = max(month_sent[m]["max_board"], int(sub["limit_times"].max()))
        month_sent[m]["broken_sum"] += int((sub["open_times"] >= 1).sum())
for m, v in month_sent.items():
    if v["days"]:
        for key, out in [("limit_sum", "avg_limit"), ("down_sum", "avg_down"),
                         ("z_sum", "avg_z"), ("broken_sum", "avg_broken")]:
            v[out] = round(v[key] / v["days"], 1)
        v["seal_rate"] = round(v["limit_sum"] / max(1, v["limit_sum"] + v["z_sum"]) * 100, 1)

# 指数半年走势
idx_series = {}
for code, nm in [("000001.SH", "上证指数"), ("399006.SZ", "创业板指"), ("000688.SH", "科创50")]:
    df = ts("index_daily", {"ts_code": code, "start_date": START, "end_date": END}, "trade_date,close,pct_chg")
    if len(df):
        df = df.sort_values("trade_date")
        idx_series[nm] = {
            "dates": df["trade_date"].astype(str).tolist(),
            "close": [round(float(x), 2) for x in df["close"]],
            "half_ret": round((float(df["close"].iat[-1]) / float(df["close"].iat[0]) - 1) * 100, 2),
        }

# ---------- 9. 组合策略样本内回测 ----------
# 规则：在龙头样本池内，每个交易日按优先级 B3 > B2 > B1 > B4 > B5 > B6 生成候选，
# 最多持有 3 只，单只 5 个交易日或触发 -5% 止损 / +12% 止盈 / 跌破 MA5 离场。
sig_by_day = defaultdict(list)
for ev, rec in all_buy:
    if ev.startswith(("B1", "B2", "B3", "B4", "B5", "B6")):
        sig_by_day[rec["date"]].append((ev, rec))

trades = []
pos = {}  # code -> dict
for d in half_days:
    # 先处理持仓（以当日收盘判定离场，次日开盘近似不可成交，统一收盘口径）
    for c in list(pos.keys()):
        p = pos[c]
        df = frames[c]
        ii = df.index[df["date"] == d]
        if not len(ii):
            continue
        i = int(ii[0])
        px = float(df["c"].iat[i])
        ret = (px / p["entry"] - 1) * 100
        hold = i - p["entry_i"]
        reason = ""
        if ret <= -5:
            reason = "止损-5%"
        elif ret >= 12:
            reason = "止盈+12%"
        elif px < float(df["ma5"].iat[i]) and hold >= 1:
            reason = "跌破MA5"
        elif hold >= 5:
            reason = "持有5日到期"
        if reason:
            trades.append({**p, "exit_date": d, "exit": round(px, 3), "ret": round(ret, 2), "hold": hold, "reason": reason})
            del pos[c]
    # 再开新仓（收盘价成交，剩余仓位）
    cands = sorted(sig_by_day.get(d, []), key=lambda x: ["B3", "B2", "B1", "B4", "B5", "B6"].index(x[0][:2]))
    for ev, rec in cands:
        if len(pos) >= 3 or rec["code"] in pos:
            continue
        c = rec["code"]
        df = frames[c]
        ii = df.index[df["date"] == d]
        if not len(ii):
            continue
        pos[c] = {"code": c, "name": rec["name"], "entry_date": d, "entry": rec["close"],
                  "entry_i": int(ii[0]), "signal": ev}
for c, p in pos.items():
    df = frames[c]
    px = float(df["c"].iat[-1])
    ret = (px / p["entry"] - 1) * 100
    trades.append({**p, "exit_date": str(df["date"].iat[-1]), "exit": round(px, 3),
                   "ret": round(ret, 2), "hold": len(df) - 1 - p["entry_i"], "reason": "期末平仓"})

t_df = pd.DataFrame(trades)
strategy = {
    "trades": int(len(t_df)),
    "win_rate": round(float((t_df["ret"] > 0).mean() * 100), 1) if len(t_df) else 0,
    "mean_ret": round(float(t_df["ret"].mean()), 2) if len(t_df) else 0,
    "median_ret": round(float(t_df["ret"].median()), 2) if len(t_df) else 0,
    "profit_factor": round(float(t_df[t_df["ret"] > 0]["ret"].sum() / abs(t_df[t_df["ret"] < 0]["ret"].sum())), 2) if len(t_df[(t_df["ret"] > 0)]) else 0,
    "by_signal": {},
    "by_reason": {},
    "sample_trades": t_df.sort_values("entry_date").tail(25).to_dict("records") if len(t_df) else [],
}
if len(t_df):
    for k, g in t_df.groupby("signal"):
        strategy["by_signal"][k] = {"n": len(g), "win": round(float((g["ret"] > 0).mean() * 100), 1), "mean": round(float(g["ret"].mean()), 2)}
    for k, g in t_df.groupby("reason"):
        strategy["by_reason"][k] = {"n": len(g), "mean": round(float(g["ret"].mean()), 2)}

# 基准：所有首板信号次日收盘买入持有5日
bench = buy_ev.get("B1_首板放量站上MA20", [])
bench_valid = [r["f5"] for r in bench if r.get("f5") is not None]
strategy["benchmark_first_limit_5d"] = {
    "n": len(bench_valid),
    "mean": round(float(np.mean(bench_valid)), 2) if bench_valid else 0,
    "win": round(float((np.array(bench_valid) > 0).mean() * 100), 1) if bench_valid else 0,
}

result = {
    "window": {"start": START, "end": END, "half_days": len(half_days), "warm_start": WARM,
               "source": "Tushare Pro (daily/daily_basic/limit_list_d/stock_basic/index_daily)",
               "generated": time.strftime("%Y-%m-%d %H:%M:%S")},
    "sample": {"candidates": int(len(cand)), "control": len(ctrl_codes), "loaded": len(frames),
               "limit_records": int(len(limits_u)), "down_records": int(len(limits_d)),
               "broken_records": int(len(limits_z)), "limit_codes": int(limits_u["ts_code"].nunique()),
               "median_half_ret": round(float(cand["half_ret"].median()), 1)},
    "buy_stats": buy_stats,
    "sell_stats": sell_stats,
    "buy_stats_ctrl": buy_stats_ctrl,
    "sell_stats_ctrl": sell_stats_ctrl,
    "features": features,
    "leaders": leader_rows,
    "cases": cases,
    "month_sentiment": dict(sorted(month_sent.items())),
    "index_series": idx_series,
    "strategy": strategy,
    "top_signals_detail": {k: sorted(v, key=lambda x: x.get("f5") or -999, reverse=True)[:5] for k, v in buy_ev.items()},
}

with open(OUT, "w", encoding="utf-8") as f:
    json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
log("DONE", OUT, os.path.getsize(OUT))
