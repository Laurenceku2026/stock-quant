#!/usr/bin/env python
"""
市场主线识别 + 短线龙头六维打分 + 微信推送内容组装（纯标准库）

四层证据链：
  ① 新闻催化（东方财富 7x24 快讯）
  ② 板块合力（行业/概念涨幅榜，成交额、涨跌家数、领涨股）
  ③ 涨停梯队（涨停池/炸板池，连板高度、封单、炸板、换手、流通市值）
  ④ 大资金（成交额 TOP10 / 涨幅 TOP10 与主线重合度）

原则：所有数字均来自接口返回，取不到写「未获取」，绝不编造。
DeepSeek 仅可用于对已取得的结构化事实做文字润色，禁止参与数字或标的判定。
"""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

BEIJING_TZ = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

# 统计性伪概念 / 宽基标签，不视为主线
FAKE_CONCEPTS = (
    "昨日", "融资融券", "标准普尔", "富时罗素", "MSCI", "深股通", "沪股通",
    "机构重仓", "QFII", "社保重仓", "基金重仓", "预盈预增", "高送转", "次新股",
    "ST股", "创业板", "科创板", "AH股", "转债标的", "央企", "国企改革",
    "2026一季报", "2025年报", "2026中报", "破净股", "低价股", "高价股",
    "养老金", "保险重仓", "券商重仓", "举牌", "股权激励", "认股权证",
)

# 新闻催化关键词 -> 板块关键词（用于把快讯命中映射到板块）
CATALYST_KEYWORDS = (
    "人工智能", "AI", "算力", "光模块", "光纤", "光通信", "数据中心", "液冷",
    "半导体", "芯片", "晶圆", "存储", "国产替代", "光刻",
    "机器人", "人形机器人", "减速器", "低空经济", "无人机", "商业航天", "卫星",
    "新能源", "光伏", "储能", "锂电", "固态电池", "风电", "电力", "电网",
    "医药", "创新药", "CXO", "医疗器械", "中药", "疫苗",
    "军工", "国防", "稀土", "有色", "黄金", "铜", "煤炭", "石油", "天然气",
    "汽车", "智能驾驶", "自动驾驶", "零部件", "轮胎",
    "消费", "零售", "旅游", "免税", "白酒", "食品", "农业", "种业", "粮食", "转基因",
    "地产", "房地产", "建材", "水泥", "玻璃", "玻纤", "钢铁",
    "通信", "5G", "6G", "F5G", "运营商", "软件", "信创", "数据安全", "网络安全",
    "关税", "贸易战", "加息", "降息", "美联储", "政策", "补贴", "并购", "重组",
)


PUSH2_HOSTS = ("push2.eastmoney.com", "82.push2.eastmoney.com", "push2.eastmoney.com")


def _http_json(url, timeout=10, encoding="utf-8", retries=3):
    last = None
    for i in range(retries + 1):
        u = url
        if "push2.eastmoney.com/" in url and i > 0:
            u = url.replace("push2.eastmoney.com", PUSH2_HOSTS[i % len(PUSH2_HOSTS)], 1)
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode(encoding, errors="ignore"))
        except Exception as e:
            last = e
            if i < retries:
                time.sleep(0.4 * (i + 1))
    raise last


def _num(x, default=0.0):
    try:
        v = float(x)
        return v if v == v else default  # NaN guard
    except (TypeError, ValueError):
        return default


def _is_fake(name):
    n = str(name or "")
    return any(k in n for k in FAKE_CONCEPTS)


def fetch_news(limit=10):
    """东方财富 7x24 快讯，返回 [{title, digest, showtime, link}]"""
    url = "https://newsapi.eastmoney.com/kuaixun/v1/getlist_102_ajaxResult_50_1_1.html"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
        j = json.loads(raw[raw.find("{"):])
        out = []
        for x in (j.get("LivesList") or []):
            title = (x.get("title") or "").strip()
            digest = (x.get("digest") or "").strip()
            if not title:
                continue
            out.append({
                "title": title,
                "digest": digest[:180],
                "showtime": x.get("showtime") or "",
                "link": x.get("url_w") or "",
            })
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print(f"[mainline] 快讯获取失败: {str(e)[:100]}")
        return []


def fetch_plates():
    """行业 + 概念板块榜（按涨幅前 40），剔除伪概念"""
    out = []
    specs = [("行业", "m:90+t:2+f:!50"), ("概念", "m:90+t:3+f:!50")]
    for kind, fs in specs:
        url = (
            "https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=40&po=1&np=1"
            f"&fltt=2&invt=2&fid=f3&fs={urllib.parse.quote(fs, safe='+:!,')}"
            "&fields=f12,f14,f2,f3,f6,f8,f104,f105,f128,f140,f136"
        )
        try:
            diff = (_http_json(url).get("data") or {}).get("diff") or []
            for x in diff:
                name = x.get("f14") or ""
                if not name or _is_fake(name):
                    continue
                out.append({
                    "code": x.get("f12"), "name": name, "kind": kind,
                    "pct": _num(x.get("f3")), "amount": _num(x.get("f6")),
                    "turnover": _num(x.get("f8")),
                    "up": int(_num(x.get("f104"))), "down": int(_num(x.get("f105"))),
                    "lead_name": x.get("f128") or "", "lead_code": x.get("f140") or "",
                    "lead_pct": _num(x.get("f136")),
                })
        except Exception as e:
            print(f"[mainline] {kind}板块获取失败: {str(e)[:100]}")
    return out


def fetch_top_stocks(fid="f6", limit=10):
    """成交额(f6) / 涨幅(f3) TOP N 个股"""
    fs = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
    params = (
        f"pn=1&pz=15&po=1&np=1&fltt=2&invt=2&fid={fid}"
        f"&fs={urllib.parse.quote(fs, safe='+:!,')}&fields=f12,f14,f2,f3,f6,f8,f20,f21,f62"
    )
    diff = []
    try:
        diff = (_http_json(f"https://push2.eastmoney.com/api/qt/clist/get?{params}").get("data") or {}).get("diff") or []
    except Exception as e:
        print(f"[mainline] 个股榜({fid}) 失败: {str(e)[:80]}")
    try:
        out = []
        for x in diff:
            code = str(x.get("f12") or "")
            name = str(x.get("f14") or "")
            if not code or not name:
                continue
            # 涨幅榜剔除 ST（风险标的，不进入短线主线）
            if fid == "f3" and ("ST" in name.upper() or "退" in name):
                continue
            out.append({
                "code": code, "name": name, "price": _num(x.get("f2")),
                "pct": _num(x.get("f3")), "amount": _num(x.get("f6")),
                "turnover": _num(x.get("f8")), "float_mv": _num(x.get("f21")),
                "main_net": _num(x.get("f62")),
            })
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print(f"[mainline] 个股榜({fid})获取失败: {str(e)[:100]}")
        return []


def fetch_limit_pool(date_str):
    """涨停池 + 炸板池，返回 (涨停列表, 炸板列表)"""
    ut = "7eea3edcaed734bea9cbfc24409ed989"
    out = []
    for kind, ep in [("zt", "getTopicZTPool"), ("zb", "getTopicZBPool")]:
        url = (
            f"https://push2ex.eastmoney.com/{ep}?ut={ut}&dpt=wz.ztzt"
            f"&Pageindex=0&pagesize=500&sort=fbt%3Aasc&date={date_str}"
        )
        try:
            pool = (_http_json(url, timeout=12).get("data") or {}).get("pool") or []
            for x in pool:
                x["_pool"] = kind
                out.append(x)
        except Exception as e:
            print(f"[mainline] {ep} 获取失败: {str(e)[:100]}")
    zt = [x for x in out if x.get("_pool") == "zt"]
    zb = [x for x in out if x.get("_pool") == "zb"]
    return zt, zb


def fetch_prev_limit_premium(date_str, lookback=6):
    """取最近一个交易日的涨停池，用今日报价算昨涨停今日平均溢价"""
    for back in range(1, lookback + 1):
        d = (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=back)).strftime("%Y%m%d")
        zt, _ = fetch_limit_pool(d)
        if not zt:
            continue
        codes = [x["c"] for x in zt if x.get("c")]
        secids = ",".join(("1." if c.startswith("6") else "0.") + c for c in codes)
        url = (
            "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
            f"&fields=f12,f14,f3&secids={secids}"
        )
        try:
            diff = (_http_json(url).get("data") or {}).get("diff") or []
            pcts = [_num(x.get("f3")) for x in diff if isinstance(x.get("f3"), (int, float))]
            if pcts:
                return {
                    "prev_date": d, "count": len(pcts),
                    "premium": round(sum(pcts) / len(pcts), 2),
                    "up_ratio": round(100 * sum(1 for v in pcts if v > 0) / len(pcts), 1),
                }
        except Exception:
            pass
        return {"prev_date": d, "count": 0, "premium": None, "up_ratio": None}
    return {"prev_date": "", "count": 0, "premium": None, "up_ratio": None}


def _catalyst_hits(news):
    """快讯催化关键词命中统计"""
    text = " ".join((n.get("title") or "") + " " + (n.get("digest") or "") for n in news)
    hits = defaultdict(int)
    for kw in CATALYST_KEYWORDS:
        c = text.count(kw)
        if c:
            hits[kw] += c
    return dict(hits)


def _sector_catalyst_score(name, hits):
    """板块与新闻催化的文本匹配分（0~2）"""
    s = 0
    for kw, cnt in hits.items():
        if kw in name or name in kw:
            s += min(2, cnt)
        elif len(kw) >= 2 and kw[:2] in name:
            s += 1
    return min(2, s)


def judge_sentiment(zt, zb, premium_info):
    """情绪周期六指标定位与仓位档位"""
    n_zt, n_zb = len(zt), len(zb)
    seal = round(100 * n_zt / max(n_zt + n_zb, 1), 1)
    boards = [int(_num(x.get("lbc"), 1)) for x in zt]
    max_board = max(boards) if boards else 0
    board2 = sum(1 for b in boards if b >= 2)
    broken = sum(1 for x in zt if int(_num(x.get("zbc"))) >= 1)
    prem = premium_info.get("premium")
    if prem is None:
        prem_txt = "未获取"
    else:
        prem_txt = f"{prem:+.2f}%"
    if n_zt < 30 or seal < 60 or (prem is not None and prem < 0):
        stage, band, single, mode = "退潮分歧", "0%–10%（空仓观望）", "5%", "只观察，不给买入仓位"
    elif n_zt < 40 and max_board <= 3:
        stage, band, single, mode = "冰点修复", "20%–30%（试仓）", "10%", "首板低吸 / 半路"
    elif n_zt > 80 and seal > 85 and max_board >= 6:
        stage, band, single, mode = "高潮一致", "40%–50%（边打边撤）", "15%", "只做打板，不追一字"
    else:
        stage, band, single, mode = "发酵扩散", "60%–80%", "25%", "打板 / 半路 / 低吸全开"
    return {
        "stage": stage, "position_band": band, "single_cap": single, "mode": mode,
        "limit_up": n_zt, "limit_down_na": "未获取", "broken_board": n_zb,
        "seal_rate": seal, "max_board": max_board, "board2_cnt": board2,
        "zt_broken_cnt": broken, "prev_premium": prem, "prev_premium_txt": prem_txt,
        "prev_date": premium_info.get("prev_date", ""),
    }


def _score_leaders(zt, mainline_names, hot_names, top_amount_codes, top_pct_codes):
    """六维打分（题材硬度/连板身位/换手承接/封单结构/席位性质/流通盘），满分12"""
    by_industry = defaultdict(int)
    for x in zt:
        by_industry[str(x.get("hybk") or "")] += 1
    max_board = max([int(_num(x.get("lbc"), 1)) for x in zt], default=0)
    leaders = []
    for x in zt:
        code = str(x.get("c") or "")
        name = str(x.get("n") or "")
        if not code or "ST" in name.upper() or "退" in name:
            continue
        ind = str(x.get("hybk") or "")
        lbc = int(_num(x.get("lbc"), 1))
        hs = _num(x.get("hs"))
        fund = _num(x.get("fund"))
        ltsz = _num(x.get("ltsz"))
        zbc = int(_num(x.get("zbc")))
        amt = _num(x.get("amount"))
        fbt = int(_num(x.get("fbt")))

        # 1 题材硬度：主线板块 2 / 热点板块 1 / 仅当日涨停 0
        d1 = 2 if (ind in mainline_names or any(m in ind or ind in m for m in mainline_names)) else (
            1 if (ind in hot_names or by_industry[ind] >= 3) else 0)
        # 2 连板高度与身位
        d2 = 2 if (max_board >= 2 and lbc >= max_board) or (lbc >= 3) else (1 if lbc == 2 else 0)
        # 3 换手承接
        d3 = 2 if 10 <= hs <= 25 else (1 if 5 <= hs < 10 or 25 < hs <= 35 else 0)
        # 4 封单结构（封单/流通市值）
        fr = fund / ltsz * 100 if ltsz > 0 else 0
        d4 = 2 if (fr >= 1.0 and zbc <= 1) else (1 if fr >= 0.3 else 0)
        # 5 席位性质：本次未接入龙虎榜逐票映射，按中性 1 分并标注
        d5 = 1
        # 6 流通盘与流动性
        d6 = 2 if (30 <= ltsz / 1e8 <= 100 and amt >= 2e8) else (
            1 if (10 <= ltsz / 1e8 <= 300 and amt >= 2e8) else 0)
        total = d1 + d2 + d3 + d4 + d5 + d6
        if total <= 6:
            continue
        if code in top_amount_codes or code in top_pct_codes:
            total += 0  # 榜单共振仅用于说明，不额外加分，保持 12 分上限
        leaders.append({
            "code": code, "name": name, "sector": ind, "lbc": lbc,
            "pct": round(_num(x.get("zdp")), 2), "turnover": round(hs, 2),
            "fund_yi": round(fund / 1e8, 2), "float_yi": round(ltsz / 1e8, 1),
            "amount_yi": round(amt / 1e8, 2), "zbc": zbc, "fbt": fbt,
            "seal_ratio": round(fr, 2), "score": total,
            "dims": [d1, d2, d3, d4, d5, d6],
            "grade": "核心" if total >= 9 else "备选",
            "seat_note": "席位未获取（中性1分）",
            "buy_cond": "次日高开≥3%、早盘封板、炸板≤1次、封单/流通≥0.5%、板块≥2只涨停",
            "stop_loss": "-5%（单笔亏损≤总资金3%）",
        })
    leaders.sort(key=lambda r: (r["score"], r["lbc"], r["fund_yi"]), reverse=True)
    return leaders[:10]


def analyze(date_str=None, news=None):
    """主入口：四层共振识别主线，返回完整结构化 dict"""
    now = datetime.now(BEIJING_TZ)
    date_str = date_str or now.strftime("%Y%m%d")
    news = news if news is not None else fetch_news(10)
    hits = _catalyst_hits(news)
    plates = fetch_plates()
    time.sleep(0.25)
    zt, zb = fetch_limit_pool(date_str)
    time.sleep(0.25)
    premium_info = fetch_prev_limit_premium(date_str)
    time.sleep(0.25)
    amount_top = fetch_top_stocks("f6", 10)
    time.sleep(0.25)
    pct_top = fetch_top_stocks("f3", 10)
    sent = judge_sentiment(zt, zb, premium_info)

    # 按行业/概念聚合涨停梯队
    ind_cnt = defaultdict(int)
    ind_board = defaultdict(int)
    ind_fund = defaultdict(float)
    for x in zt:
        ind = str(x.get("hybk") or "")
        if not ind or _is_fake(ind):
            continue
        ind_cnt[ind] += 1
        ind_board[ind] = max(ind_board[ind], int(_num(x.get("lbc"), 1)))
        ind_fund[ind] += _num(x.get("fund"))
    amount_codes = {x["code"] for x in amount_top}
    pct_codes = {x["code"] for x in pct_top}

    scored = []
    for p in plates:
        name = p["name"]
        c1 = _sector_catalyst_score(name, hits)
        c2 = (2 if (p["pct"] >= 2 and p["amount"] >= 5e9 and p["up"] >= max(p["down"], 1) * 2)
              else 1 if (p["pct"] >= 1 and p["amount"] >= 1e9) else 0)
        c3 = (2 if (ind_cnt.get(name, 0) >= 3 and ind_board.get(name, 0) >= 2)
              else 1 if ind_cnt.get(name, 0) >= 1 else 0)
        # 板块领涨股或成分股是否进入十大成交/涨幅
        lead_code = str(p.get("lead_code") or "")
        c4 = 2 if (lead_code in amount_codes or lead_code in pct_codes) else 0
        total = c1 + c2 + c3 + c4
        hit_n = sum(1 for c in (c1, c2, c3, c4) if c >= 1)
        scored.append({**p, "c1": c1, "c2": c2, "c3": c3, "c4": c4,
                       "score": total, "layers": hit_n,
                       "zt_cnt": ind_cnt.get(name, 0), "max_lbc": ind_board.get(name, 0),
                       "zt_fund_yi": round(ind_fund.get(name, 0) / 1e8, 2)})
    scored.sort(key=lambda r: (r["layers"], r["score"], r["pct"], r["amount"]), reverse=True)
    main = [r for r in scored if r["layers"] >= 3 and r["c3"] >= 1]
    mainline = main[0] if main else None
    hot_sectors = scored[:10]

    mainline_names = [r["name"] for r in main[:3]]
    hot_names = {r["name"] for r in hot_sectors}
    leaders = _score_leaders(zt, set(mainline_names), hot_names, amount_codes, pct_codes)

    # 主线本质判定
    if mainline:
        verdict = f"主线指向「{mainline['name']}」：{mainline['layers']}/4 层共振，板块 {mainline['pct']:+.2f}%、成交 ¥{mainline['amount']/1e8:.1f}亿、涨停 {mainline['zt_cnt']} 家、最高 {mainline['max_lbc']} 板"
    elif scored and scored[0]["layers"] >= 2:
        verdict = f"当日无四层共振强主线，最强方向为「{scored[0]['name']}」（{scored[0]['layers']}/4 层），属轮动试错日，降档执行"
    else:
        verdict = "当日主线不清晰，按纪律降档或空仓，不硬凑标的"

    # 主线不集中 / 连板高度不足时，按纪律降一档（不硬凑标的）
    if not mainline or sent.get("max_board", 0) <= 3:
        sent = dict(sent)
        sent["stage"] = "发酵扩散下沿（主线不集中）" if sent["stage"] == "发酵扩散" else sent["stage"]
        sent["position_band"] = "20%–30%（试仓）" if not mainline else "30%–40%（轻仓）"
        sent["single_cap"] = "10%"
        sent["mode"] = "只做主线内确认标的，不硬凑；无信号即空仓"

    zt_map = {str(x.get("c")): x for x in zt if x.get("c")}
    return {
        "date": date_str, "updated_at": now.isoformat(),
        "sentiment": sent, "verdict": verdict,
        "mainline": mainline, "mainline_names": mainline_names,
        "hot_sectors": hot_sectors, "top10_leaders": leaders,
        "amount_top10": amount_top, "pct_top10": pct_top,
        "news": news[:10], "catalyst_hits": dict(sorted(hits.items(), key=lambda kv: -kv[1])[:12]),
        "zt_map": zt_map, "zt_total": len(zt), "zb_total": len(zb),
        "data_status": {
            "news": "已获取" if news else "未获取",
            "plates": "已获取" if plates else "未获取",
            "limit_pool": "已获取" if zt else "未获取",
            "prev_premium": sent["prev_premium_txt"],
            "seat": "未获取（六维第5项按中性1分）",
        },
    }


def deepseek_polish(data, api_key="", base_url="https://api.deepseek.com", model="deepseek-chat", timeout=8):
    """
    可选：仅把已取得的结构化事实润色成 1-2 句人话；禁止新增数字或标的。
    返回 (ok, text)；无 key 或失败时调用方使用规则模板 verdict。
    """
    if not api_key:
        return False, ""
    facts = {
        "date": data.get("date"),
        "verdict": data.get("verdict"),
        "stage": (data.get("sentiment") or {}).get("stage"),
        "position_band": (data.get("sentiment") or {}).get("position_band"),
        "seal_rate": (data.get("sentiment") or {}).get("seal_rate"),
        "max_board": (data.get("sentiment") or {}).get("max_board"),
        "prev_premium": (data.get("sentiment") or {}).get("prev_premium_txt"),
        "mainline": (data.get("mainline") or {}).get("name"),
        "hot_top3": [x["name"] for x in (data.get("hot_sectors") or [])[:3]],
        "leader_top3": [x["name"] for x in (data.get("top10_leaders") or [])[:3]],
    }
    prompt = (
        "你是A股超短线交易助手。仅根据下列已核实的真实事实，写一段不超过80字的中文盘面主线解读，"
        "语言简洁、只陈述事实与条件，不预测涨跌、不推荐买卖、不新增任何数字或股票名称、不使用绝对化措辞。\n"
        "事实：" + json.dumps(facts, ensure_ascii=False)
    )
    models = [model or "deepseek-chat"]
    if models[0] != "deepseek-chat":
        models.append("deepseek-chat")
    url = base_url.rstrip("/") + "/chat/completions"
    for m in models:
        try:
            payload = json.dumps({
                "model": m, "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2, "max_tokens": 160,
            }).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={
                "Content-Type": "application/json", "Authorization": f"Bearer {api_key}"
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                j = json.load(resp)
            text = (j.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
            return bool(text), text[:200]
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="ignore")[:160]
            except Exception:
                pass
            print(f"[mainline] DeepSeek 模型 {m} 失败 HTTP {e.code}: {body}")
            if e.code in (400, 401, 403, 404):
                continue
        except Exception as e:
            print(f"[mainline] DeepSeek 润色跳过（降级为规则结论）: {str(e)[:100]}")
            break
    return False, ""


def build_wechat_block(data, include_leaders=True, include_news=True):
    """组装微信推送用 Markdown 段落：十大财经新闻 + 市场主线 + 热点板块 + 10大龙头股"""
    lines = []
    sent = data.get("sentiment") or {}
    now = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M")

    if include_news:
        lines += [f"### 📰 十大重点财经新闻（{now}）", ""]
        news = data.get("news") or []
        if news:
            for i, n in enumerate(news[:10], 1):
                t = (n.get("title") or "").replace("|", "｜")
                lines.append(f"{i}. [{t}]({n.get('link', '')})")
                if n.get("showtime"):
                    lines.append(f"> {n['showtime']}")
        else:
            lines.append("> 财经新闻未获取")
        lines.append("")

    lines += ["---", "", "### 🎯 市场主线总结（四层共振）", ""]
    lines.append(f"**{data.get('verdict') or '主线未获取'}**")
    lines.append("")
    lines.append(
        f"> 情绪周期：**{sent.get('stage', '未获取')}** ｜ 建议仓位：**{sent.get('position_band', '未获取')}**"
        f" ｜ 单票上限 **{sent.get('single_cap', '未获取')}**"
    )
    lines.append(
        f"> 涨停 {sent.get('limit_up', '未获取')} 家 / 炸板 {sent.get('broken_board', '未获取')} 家"
        f" ｜ 封板率 **{sent.get('seal_rate', '未获取')}%** ｜ 最高 **{sent.get('max_board', '未获取')} 板**"
        f" ｜ 昨涨停溢价 **{sent.get('prev_premium_txt', '未获取')}**"
    )
    ml = data.get("mainline")
    if ml:
        lines.append(
            f"> 主线证据：新闻催化 {ml['c1']}/2 · 板块合力 {ml['c2']}/2 · 涨停梯队 {ml['c3']}/2 · 大资金 {ml['c4']}/2"
            f" ｜ 领涨 {ml.get('lead_name') or '--'}"
        )
    lines.append("")

    lines += ["**🔥 热点板块（四层评分 TOP10）**", ""]
    for i, s in enumerate((data.get("hot_sectors") or [])[:10], 1):
        lines.append(
            f"{i}. {s['name']}（{s['kind']}）{s['pct']:+.2f}% ｜ 成交 ¥{s['amount']/1e8:.1f}亿"
            f" ｜ 涨停 {s['zt_cnt']} 家 / 最高 {s['max_lbc']} 板 ｜ 领涨 {s.get('lead_name') or '--'} ｜ {s['layers']}/4层"
        )
    lines.append("")

    lines += ["**📊 十大成交额 / 十大涨幅**", ""]
    amt = "、".join(f"{x['name']} ¥{x['amount']/1e8:.1f}亿({x['pct']:+.2f}%)" for x in (data.get("amount_top10") or [])[:10])
    pct = "、".join(f"{x['name']} {x['pct']:+.2f}%" for x in (data.get("pct_top10") or [])[:10])
    lines.append(f"> 成交额TOP10：{amt or '未获取'}")
    lines.append(f"> 涨幅TOP10（已剔除ST）：{pct or '未获取'}")
    lines.append("")

    if include_leaders:
        lines += ["**🐂 10大龙头股（六维打分，满分12）**", ""]
        leaders = data.get("top10_leaders") or []
        if leaders:
            for i, r in enumerate(leaders[:10], 1):
                lines.append(
                    f"{i}. {r['name']}({r['code']}) {r['sector']} · {r['lbc']}板 · {r['score']}分({r['grade']})\n"
                    f"> 换手 {r['turnover']}% · 封单 ¥{r['fund_yi']}亿({r['seal_ratio']}%流通) · 流通 ¥{r['float_yi']}亿 · 炸板 {r['zbc']}次\n"
                    f"> 买点：{r['buy_cond']}｜止损：{r['stop_loss']}"
                )
        else:
            lines.append("> 当日无评分 ≥7 分的涨停龙头，宁可空仓")
        lines += ["", "> 席位性质本次未获取，六维第5项按中性1分；以上为交易逻辑推演，不构成投资建议。"]
    return "\n".join(lines)


def analyze_market(market, hot_sectors=None):
    """
    港美股主线四层共振（与 A 股 analyze() 输出结构兼容，口径独立）
    hot_sectors 可传 ECS 富途按市场写入的实时热点板块快照
    """
    import market_data as md
    # ECS 富途热点快照为 {"updated_at":..., "sectors":[...]} 字典，旧缓存可能为列表；统一normalized
    if isinstance(hot_sectors, dict):
        hot_sectors = hot_sectors.get("sectors") or hot_sectors.get("hot_sectors") or []
    norm_hot = []
    for s in (hot_sectors or []):
        if not isinstance(s, dict):
            continue
        norm_hot.append({
            "sector_name": s.get("sector_name") or s.get("name") or "",
            "kind": s.get("kind") or "板块",
            "pct_change": s.get("pct_change") or s.get("pct") or 0,
            "turnover": s.get("turnover") or s.get("amount") or 0,
            "leader_name": s.get("leader_name") or "",
        })
    return md.analyze_market(market, hot_sectors=norm_hot)


if __name__ == "__main__":
    d = analyze()
    print(json.dumps({
        "date": d["date"], "verdict": d["verdict"], "sentiment": d["sentiment"],
        "mainline": d["mainline"], "hot_top5": d["hot_sectors"][:5],
        "leaders": d["top10_leaders"][:5], "data_status": d["data_status"],
    }, ensure_ascii=False, indent=2))
