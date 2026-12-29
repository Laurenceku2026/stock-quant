#!/usr/bin/env python
"""
富途 OpenD 实时热点板块 + 实时龙头股引擎（纯 futu-api，供 ECS 常驻进程使用）

关键约束（实测 ECS OpenD 10.12.7208）：
  - 单个连接「正股」订阅额度 300（板块指数也占该额度）
  - Basic 订阅至少满 60 秒才能退订，不能高频换池
  - 板块指数（如 SH.LIST0301）可直接 subscribe + get_stock_quote 取实时涨幅/成交额
  - get_plate_list(Market.SH, Plate.CONCEPT/INDUSTRY) 返回全市场 813 概念 + 131 行业清单
  - get_plate_stock(plate_code) 返回成分股代码与名称（不含涨跌幅）

因此采用「稳定订阅池 + 滚动替换」：
  - 约 140 个活跃板块指数长期订阅，每 60 秒计算实时涨幅 TOP15
  - 约 150 只个股额度（持仓 + TOP15 板块龙头候选 + 高评分候选），每 60 秒滚动替换
  - 所有用户共享同一份行情与同一份订阅池，天然适配多用户
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

BEIJING_TZ = timezone(timedelta(hours=8))
BATCH_SIZE = 100
DEFAULT_SUB_LIMIT = 290      # 300 额度留 10 安全余量
DEFAULT_UNSUB_COOLDOWN = 62  # 富途 Basic 订阅需满 60 秒才能退订

PSEUDO_KEYWORDS = (
    "昨日涨停", "昨日连板", "昨日跌停", "昨日首板", "首板", "连板", "炸板",
    "权重股", "融资融券", "转融券", "融资标的", "融券标的", "转债标的",
    "沪深300", "上证50", "中证500", "中证1000", "科创50", "创业板指",
    "深证成指", "上证180", "MSCI", "富时罗素", "标普道琼斯", "AH股",
    "机构重仓", "基金重仓", "社保重仓", "QFII重仓", "北上重仓", "预盈预增",
    "高送转", "次新股", "ST股", "退市", "破净股", "低价股", "高价股",
    "沪股通", "深股通", "白马股", "沪伦通", "中字头",
)


def is_pseudo_plate(name):
    return any(k in (name or "") for k in PSEUDO_KEYWORDS)


def to_futu(code):
    """600519.SH -> SH.600519；00700.HK -> HK.00700；AAPL.US -> US.AAPL；SH.LIST0301 原样"""
    s = str(code or "").strip().upper()
    if "." in s:
        left, right = s.split(".", 1)
        if left in ("SH", "SZ", "BJ", "HK", "US"):
            return s
        if right in ("SH", "SZ", "BJ", "HK", "US"):
            return f"{right}.{left}"
        return s
    return s


def to_tushare(code):
    """SH.600519 -> 600519.SH；HK.00700 -> 00700.HK；US.AAPL -> AAPL.US"""
    ex, num = str(code or "").split(".", 1)
    if ex == "HK":
        return f"{num.zfill(5)}.HK"
    return f"{num}.{ex}"


def _records(df):
    if df is None:
        return []
    if hasattr(df, "to_dict"):
        return df.to_dict("records")
    return list(df)


class FutuQuoteClient:
    """管理富途连接、订阅额度与 60 秒退订冷却的稳定行情客户端"""

    def __init__(self, host="127.0.0.1", port=11111, log_fn=None,
                 sub_limit=DEFAULT_SUB_LIMIT, cooldown=DEFAULT_UNSUB_COOLDOWN):
        self.host = host
        self.port = port
        self.log = log_fn or (lambda m: print(m, flush=True))
        self.sub_limit = sub_limit
        self.cooldown = cooldown
        self.ctx = None
        self.subs = {}  # futu_code -> subscribe_ts(monotonic)
        self._blacklist = set()  # 富途不支持的代码（如部分北交所 BJ.920xxx）

    def ensure(self):
        if self.ctx is not None:
            return self.ctx
        from futu import OpenQuoteContext
        self.ctx = OpenQuoteContext(host=self.host, port=self.port)
        self.log(f"已连接富途 OpenD {self.host}:{self.port}")
        return self.ctx

    def close(self):
        if self.ctx is not None:
            try:
                self.ctx.close()
            except Exception:
                pass
        self.ctx = None
        self.subs = {}

    def _subscribe_batches(self, codes):
        from futu import RET_OK, SubType
        ctx = self.ensure()
        ok = []
        for i in range(0, len(codes), BATCH_SIZE):
            batch = [c for c in codes[i:i + BATCH_SIZE] if c not in self._blacklist]
            for _ in range(5):
                if not batch:
                    break
                try:
                    ret, msg = ctx.subscribe(batch, [SubType.QUOTE], subscribe_push=False)
                except Exception as e:
                    self.log(f"⚠️ 富途订阅异常: {str(e)[:120]}")
                    self.close()
                    return ok
                if ret == RET_OK:
                    now = time.monotonic()
                    for c in batch:
                        self.subs[c] = now
                    ok.extend(batch)
                    break
                # 单只代码格式不支持（如部分北交所 BJ.920xxx）会拖垮整批，剔除后重试
                m = re.search(r"code (\S+) is wrong", str(msg or ""))
                if m and m.group(1) in batch:
                    bad = m.group(1)
                    self._blacklist.add(bad)
                    batch.remove(bad)
                    continue
                self.log(f"⚠️ 富途订阅失败({len(batch)}只): {str(msg)[:120]}")
                break
        return ok

    def _unsubscribe(self, codes):
        from futu import RET_OK, SubType
        if not codes:
            return 0
        ctx = self.ensure()
        done = 0
        for i in range(0, len(codes), BATCH_SIZE):
            batch = codes[i:i + BATCH_SIZE]
            try:
                ret, msg = ctx.unsubscribe(batch, [SubType.QUOTE])
            except Exception:
                break
            if ret != RET_OK:
                # 例如「Basic订阅时间过短」：跳过该批，不强制断连
                continue
            for c in batch:
                self.subs.pop(c, None)
            done += len(batch)
        return done

    def sync_subscriptions(self, target_codes, protected=()):
        """
        将订阅池滚动调整到 target_codes（保护 protected 不被退订）。
        遵守 60 秒退订冷却和 300 额度上限；返回已订阅代码集合。
        """
        from futu import RET_OK, SubType  # noqa: F401  (提前校验依赖)
        target_set = sorted({to_futu(c) for c in target_codes
                             if c and "." in str(c) and to_futu(c) not in self._blacklist})
        protect = {to_futu(c) for c in protected if c and "." in str(c)}
        # 受保护代码（持仓等）排最前，确保额度紧张时不被截断
        targets = [c for c in sorted(protect) if c in target_set] + \
                  [c for c in target_set if c not in protect]
        if len(targets) > self.sub_limit:
            targets = targets[:self.sub_limit]
        # 目标中已被订阅的都视为受保护，避免本轮新订阅刚完成就被换出
        protect.update(targets)

        now = time.monotonic()
        # 1) 退订不在目标里、且满冷却期的旧订阅
        stale = [
            c for c, ts in self.subs.items()
            if c not in protect and now - ts >= self.cooldown
        ]
        if stale:
            self._unsubscribe(stale)

        # 2) 若仍超额度，退订最老的非保护订阅（满冷却）
        overflow = len(self.subs) + len(set(targets) - set(self.subs)) - self.sub_limit
        if overflow > 0:
            extra = sorted(
                (c for c, ts in self.subs.items()
                 if c not in protect and now - ts >= self.cooldown),
                key=lambda c: self.subs[c],
            )[:overflow]
            if extra:
                self._unsubscribe(extra)

        # 3) 订阅缺失目标（以剩余额度为限）
        missing = [c for c in targets if c not in self.subs]
        room = max(0, self.sub_limit - len(self.subs))
        if missing and room > 0:
            self._subscribe_batches(missing[:room])
        return set(self.subs.keys())

    def quotes(self, codes):
        """返回 {futu_code: {name,open,high,low,close,prev_close,vol,turnover,turnover_rate,pct_change}}"""
        from futu import RET_OK
        want = sorted({to_futu(c) for c in codes if c and "." in str(c)})
        if not want:
            return {}
        # 仅取已订阅代码，避免触发额度不足
        ready = [c for c in want if c in self.subs]
        if not ready:
            return {}
        ctx = self.ensure()
        out = {}
        for i in range(0, len(ready), BATCH_SIZE):
            batch = ready[i:i + BATCH_SIZE]
            try:
                ret, df = ctx.get_stock_quote(batch)
            except Exception as e:
                self.log(f"⚠️ 富途取价异常（将重连）: {str(e)[:120]}")
                self.close()
                return out
            if ret != RET_OK or df is None or len(df) == 0:
                continue
            for r in _records(df):
                code = r.get("code")
                if not code:
                    continue
                try:
                    last = float(r.get("last_price") or 0)
                    prev = float(r.get("prev_close_price") or last)
                    if last <= 0 or prev <= 0:
                        continue
                    out[code] = {
                        "name": str(r.get("name") or ""),
                        "open": float(r.get("open_price") or last),
                        "high": float(r.get("high_price") or last),
                        "low": float(r.get("low_price") or last),
                        "close": last,
                        "prev_close": prev,
                        "vol": float(r.get("volume") or 0),
                        "turnover": float(r.get("turnover") or 0),
                        "turnover_rate": float(r.get("turnover_rate") or 0),
                        "pct_change": (last / prev - 1) * 100,
                    }
                except (TypeError, ValueError):
                    continue
        return out


def load_plate_list(client, cache_path, max_age=86400, market="SH"):
    """富途指定市场（SH/HK/US）概念+行业板块清单（本地缓存 1 天），返回 [{code, name, kind}]"""
    if os.path.exists(cache_path) and time.time() - os.path.getmtime(cache_path) < max_age:
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("plates"):
                return data["plates"]
        except Exception:
            pass
    from futu import Market, Plate, RET_OK
    ctx = client.ensure()
    mkt = getattr(Market, market, Market.SH)
    plates = []
    seen = set()
    for kind, pcls in (("概念", Plate.CONCEPT), ("行业", Plate.INDUSTRY)):
        try:
            ret, df = ctx.get_plate_list(mkt, pcls)
        except Exception:
            continue
        if ret != RET_OK or df is None:
            continue
        for r in _records(df):
            code = str(r.get("code") or "")
            name = str(r.get("plate_name") or "")
            if code and code not in seen and name and not is_pseudo_plate(name):
                seen.add(code)
                plates.append({"code": code, "name": name, "kind": kind})
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    tmp = cache_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated": time.time(), "market": market, "plates": plates}, f, ensure_ascii=False)
    os.replace(tmp, cache_path)
    return plates


def pick_plate_targets(plates, limit=140, hot_names=None):
    """
    从全部板块中挑选长期订阅的活跃板块指数：
      - 优先命中近 20 日 Tushare dc_index 活跃板块名（按成交额/涨幅）
      - 其余按概念板块顺序均匀补足，保证覆盖足够多的概念与行业
    """
    hot = set(hot_names or [])
    primary = [p for p in plates if p["name"] in hot]
    rest = [p for p in plates if p["name"] not in hot]
    # 概念优先，再行业
    rest_concept = [p for p in rest if p["kind"] == "概念"]
    rest_industry = [p for p in rest if p["kind"] == "行业"]
    picked = primary[:limit]
    if len(picked) < limit:
        need = limit - len(picked)
        n_concept = min(len(rest_concept), int(need * 0.8))
        picked += rest_concept[:n_concept]
        picked += rest_industry[:need - n_concept]
    return [p["code"] for p in picked[:limit]]


def rank_hot_sectors(plate_quotes, plates, topn=15, min_turnover=1e8):
    """按富途板块指数实时涨幅排序取 TOP N（剔除伪概念与过低成交额）"""
    by_code = {p["code"]: p for p in plates}
    rows = []
    for code, q in plate_quotes.items():
        meta = by_code.get(code)
        if not meta or q.get("pct_change") is None:
            continue
        if q.get("turnover", 0) < min_turnover:
            continue
        rows.append({
            "plate_code": code,
            "sector_name": meta["name"],
            "kind": meta["kind"],
            "pct_change": round(q["pct_change"], 2),
            "turnover": round(q.get("turnover") or 0, 2),
            "turnover_rate": round(q.get("turnover_rate") or 0, 2),
        })
    rows.sort(key=lambda x: (x["pct_change"], x["turnover"]), reverse=True)
    return rows[:topn]


def load_plate_members(client, cache_dir, plate_code, max_age=86400):
    """板块成分股映射 {futu_code: stock_name}，按板块缓存 1 天"""
    path = os.path.join(cache_dir, f"plate_{plate_code.replace('.', '_')}.json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    from futu import RET_OK
    ctx = client.ensure()
    ret, df = ctx.get_plate_stock(plate_code)
    if ret != RET_OK or df is None or len(df) == 0:
        return {}
    members = {}
    for r in _records(df):
        code = str(r.get("code") or "")
        if code.startswith(("SH.", "SZ.", "BJ.", "HK.", "US.")):
            members[code] = str(r.get("stock_name") or "")
    os.makedirs(cache_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(members, f, ensure_ascii=False)
    os.replace(tmp, path)
    return members


def build_sector_leaders(top_sectors, member_map, stock_quotes, per_sector=3):
    """
    根据富途实时报价，为每个热点板块选出实时龙头股与 TOP3 成分。
    实时龙头 = 板块内涨幅与成交额综合分最高（涨幅 70% + 成交额分位 30%）。
    """
    enriched = []
    for sec in top_sectors:
        members = member_map.get(sec["plate_code"], {})
        candidates = []
        for fcode, name in members.items():
            q = stock_quotes.get(fcode)
            if not q or q.get("pct_change") is None:
                continue
            candidates.append({
                "code": to_tushare(fcode),
                "futu_code": fcode,
                "name": q.get("name") or name or to_tushare(fcode),
                "pct_change": round(q["pct_change"], 2),
                "price": round(q["close"], 3),
                "turnover": round(q.get("turnover") or 0, 2),
            })
        if not candidates:
            sec = dict(sec, leader_code="", leader_name="", leader_pct=0,
                       leader_price=0, top_members=[])
            enriched.append(sec)
            continue
        candidates.sort(key=lambda x: x["turnover"], reverse=True)
        max_turn = max(1.0, candidates[0]["turnover"])
        for c in candidates:
            c["_score"] = c["pct_change"] * 0.7 + (c["turnover"] / max_turn) * 10 * 0.3
        candidates.sort(key=lambda x: x["_score"], reverse=True)
        top = candidates[:per_sector]
        lead = top[0]
        sec = dict(sec,
                   leader_code=lead["code"],
                   leader_name=lead["name"],
                   leader_pct=lead["pct_change"],
                   leader_price=lead["price"],
                   top_members=[{k: v for k, v in c.items() if not k.startswith("_")} for c in top])
        enriched.append(sec)
    return enriched
