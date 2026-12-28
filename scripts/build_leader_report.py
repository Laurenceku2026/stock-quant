# -*- coding: utf-8 -*-
"""基于 leader_research.json 生成浅底研报风 HTML（含 ECharts 图表）"""
import json
import os

SRC = os.path.join(os.path.dirname(__file__), "..", "leader_research.json")
SRC = os.path.abspath(SRC)
OUT = r"C:/Users/Laurence.LAPTOP-UEQKB3AO/WorkBuddy/2026-12-21-14-01-55/龙头股短线量化研究报告.html"

d = json.load(open(SRC, encoding="utf-8"))

BUY_ORDER = ["B2_二板确认", "B7_高位5板以上接力", "B1_首板放量站上MA20", "B3_烂板后弱转强",
             "B5_缩量回踩MA5", "B6_放量突破20日新高", "B8_MACD连红递增", "B4_连板后首阴不破MA5"]
SELL_ORDER = ["S3_高位换手超15滞涨", "S5_KDJ_J高位回落", "S6_MACD红柱缩短或死叉",
              "S2_断板未涨停", "S1_跌破MA5", "S4_炸板未回封", "S7_跌破前日最低"]
FEAT_ORDER = ["首板日", "二板日", "高位5板以上", "断板首阴", "缩量回踩MA5", "全部样本日"]

data = {
    "buy": {k: {"lead": d["buy_stats"].get(k), "ctrl": d["buy_stats_ctrl"].get(k)} for k in BUY_ORDER},
    "sell": {k: {"lead": d["sell_stats"].get(k), "ctrl": d["sell_stats_ctrl"].get(k)} for k in SELL_ORDER},
    "features": {k: d["features"].get(k) for k in FEAT_ORDER},
    "index": d["index_series"],
    "sentiment": d["month_sentiment"],
    "leaders": d["leaders"][:15],
    "cases": d["cases"],
    "strategy": {k: v for k, v in d["strategy"].items() if k != "sample_trades"},
    "sample": d["sample"],
    "window": d["window"],
}

# 数据卡
s = d["sample"]
idx = d["index_series"]
b1 = d["buy_stats"]["B1_首板放量站上MA20"]
b2 = d["buy_stats"]["B2_二板确认"]
b3 = d["buy_stats"]["B3_烂板后弱转强"]
b7 = d["buy_stats"]["B7_高位5板以上接力"]
s3 = d["sell_stats"]["S3_高位换手超15滞涨"]
s5 = d["sell_stats"]["S5_KDJ_J高位回落"]

def g(st, key, field="mean", default=0):
    x = (st.get(key) or {}).get(field)
    return default if x is None else x

def buy_rows():
    out = []
    for k in BUY_ORDER:
        v = d["buy_stats"].get(k, {})
        cv = d["buy_stats_ctrl"].get(k, {})
        t1, t5, t10 = v.get("f1") or {}, v.get("f5") or {}, v.get("f10") or {}
        o5, mdd = v.get("open_f5") or {}, v.get("mdd10") or {}
        ct5 = cv.get("f5") or {}
        out.append((k, t1.get("n", 0), g(v, "f1"), g(v, "f1", "win"), g(v, "f5"),
                    g(v, "f5", "win"), g(cv, "f5"), g(cv, "f5", "win"),
                    g(v, "f10"), g(v, "open_f5"), g(v, "mdd10")))
    return out

def sell_rows():
    out = []
    for k in SELL_ORDER:
        v = d["sell_stats"].get(k, {})
        cv = d["sell_stats_ctrl"].get(k, {})
        f1, f5, f10 = v.get("f1") or {}, v.get("f5") or {}, v.get("f10") or {}
        out.append((k, f5.get("n", 0), g(v, "f1"), g(v, "f5"), 100 - g(v, "f5", "win", 50),
                    g(cv, "f5"), g(v, "f10")))
    return out

def feat_rows():
    out = []
    for k in FEAT_ORDER:
        v = d["features"].get(k, {})
        out.append((k, v.get("n", 0), v.get("pct"), v.get("turn"), v.get("vol_ratio_5"),
                    v.get("gap"), v.get("ret20"), v.get("body_pct"), v.get("upper_shadow"),
                    v.get("above_ma20"), v.get("macd_up3"), v.get("kdj_j"), v.get("rsi14"), v.get("boll_pb")))
    return out

def cls(v):
    return "up" if v > 0 else ("down" if v < 0 else "")

def fmt(v, suffix="%", digits=2):
    return f"{v:+.{digits}f}{suffix}"

# 表格 HTML
buy_tb = "".join(
    f"<tr><td class='name'>{r[0]}</td><td>{r[1]}</td>"
    f"<td class='{cls(r[2])}'>{fmt(r[2])}</td><td>{r[3]:.1f}%</td>"
    f"<td class='{cls(r[4])}'><b>{fmt(r[4])}</b></td><td>{r[5]:.1f}%</td>"
    f"<td class='{cls(r[6])}'>{fmt(r[6])}</td><td>{r[7]:.1f}%</td>"
    f"<td class='{cls(r[8])}'>{fmt(r[8])}</td><td class='{cls(r[9])}'>{fmt(r[9])}</td>"
    f"<td class='down'>{r[10]:.2f}%</td></tr>" for r in buy_rows()
)
sell_tb = "".join(
    f"<tr><td class='name'>{r[0]}</td><td>{r[1]}</td>"
    f"<td class='{cls(r[2])}'>{fmt(r[2])}</td>"
    f"<td class='{cls(r[3])}'><b>{fmt(r[3])}</b></td><td>{r[4]:.1f}%</td>"
    f"<td class='{cls(r[5])}'>{fmt(r[5])}</td>"
    f"<td class='{cls(r[6])}'>{fmt(r[6])}</td></tr>" for r in sell_rows()
)
feat_tb = "".join(
    f"<tr><td class='name'>{r[0]}</td><td>{r[1]:.0f}</td>"
    f"<td class='up'>{r[2]:+.2f}%</td><td>{r[3]:.2f}%</td><td>{r[4]:.2f}</td>"
    f"<td class='{cls(r[5])}'>{r[5]:+.2f}%</td><td class='up'>{r[6]:+.1f}%</td>"
    f"<td>{r[7]:.3f}</td><td>{r[8]:.3f}</td><td>{r[9]:.1f}%</td>"
    f"<td>{r[10]:.1f}%</td><td>{r[11]:.1f}</td><td>{r[12]:.1f}</td><td>{r[13]:.2f}</td></tr>"
    for r in feat_rows()
)
leader_tb = "".join(
    f"<tr><td>{i+1}</td><td class='name'>{r['name']}</td><td class='code'>{r['code']}</td>"
    f"<td>{r['industry']}</td><td class='up'><b>+{r['half_ret']:.1f}%</b></td>"
    f"<td>{r['limit_cnt']}</td><td>{r['max_board']}</td><td>{r['first_limit']}</td><td>{r['last_limit']}</td></tr>"
    for i, r in enumerate(d["leaders"][:15])
)
sent_tb = "".join(
    f"<tr><td>{m}</td><td>{v['days']}</td><td>{v['avg_limit']}</td><td>{v['avg_down']}</td>"
    f"<td>{v['avg_z']}</td><td>{v['seal_rate']:.1f}%</td><td>{v['board2']}</td>"
    f"<td>{v['board3plus']}</td><td>{v['max_board']}</td></tr>"
    for m, v in sorted(d["month_sentiment"].items())
)

case_btns = "".join(
    f"<button class='case-btn{' active' if i == 0 else ''}' data-code='{c}'>{obj['name']} {c[:6]}</button>"
    for i, (c, obj) in enumerate(d["cases"].items())
)

html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>近半年A股龙头股K线特性与短线买卖点量化研究</title>
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<style>
:root{--bg:#f5f7fa;--card:#ffffff;--ink:#1c2938;--muted:#5b6b7c;--line:#e2e8f0;--blue:#1e4e79;--up:#c62828;--down:#2e7d32;--accent:#e8f0f8;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.65 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1200px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:27px;margin:0 0 6px;color:var(--blue);letter-spacing:.3px}
h2{font-size:19px;margin:34px 0 12px;padding-left:10px;border-left:4px solid var(--blue);color:var(--blue)}
h3{font-size:15px;margin:18px 0 8px;color:#2b3d50}
.sub{color:var(--muted);font-size:13px;margin-bottom:16px}
.badge{display:inline-block;background:var(--accent);color:var(--blue);padding:3px 9px;border-radius:4px;font-size:12px;margin:0 6px 6px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin:14px 0;box-shadow:0 1px 3px rgba(20,40,70,.04)}
.tldr{background:linear-gradient(180deg,#f0f6fc,#ffffff);border-left:4px solid var(--blue)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin:14px 0}
.kpi{background:#fff;border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.kpi .lbl{font-size:12px;color:var(--muted)}
.kpi .val{font-size:22px;font-weight:700;margin:3px 0}
.kpi .note{font-size:11px;color:var(--muted)}
.up{color:var(--up)} .down{color:var(--down)} .name{font-weight:600} .code{font-family:Consolas,monospace;color:var(--muted)}
table{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:8px}
th,td{padding:7px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th{background:#eef3f8;color:#33485e;font-weight:600;text-align:right}
th:first-child,td:first-child{text-align:left}
td.name,td.code,td:nth-child(4){text-align:left}
tr:hover td{background:#f8fbff}
.scroll{overflow-x:auto}
.chart{width:100%;height:360px}
.chart-sm{width:100%;height:300px}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 4px}
.tab,.case-btn{border:1px solid #cbd8e6;background:#fff;color:#33485e;padding:5px 12px;border-radius:5px;cursor:pointer;font-size:12.5px}
.tab.active,.case-btn.active{background:var(--blue);color:#fff;border-color:var(--blue)}
.hidden{display:none}
.rule{border-left:3px solid var(--up);background:#fff7f7;padding:10px 14px;margin:10px 0;border-radius:0 6px 6px 0}
.rule.sell{border-left-color:var(--down);background:#f3faf5}
.rule b{color:var(--blue)}
ul{padding-left:20px;margin:8px 0}
li{margin:5px 0}
.warn{background:#fff9e8;border:1px solid #f2dfa8;border-radius:8px;padding:12px 16px;margin:14px 0;font-size:13px}
.src{font-size:11.5px;color:var(--muted);margin-top:8px}
.disclaimer{margin-top:32px;padding:16px 18px;background:#f0f2f5;border:1px solid #dde3ea;border-radius:8px;font-size:12.5px;color:#445}
</style>
</head>
<body>
<div class="wrap">
<h1>近半年 A 股龙头股 K 线特性与短线买卖点量化研究</h1>
<div class="sub">研究窗口 __START__ — __END__（125 个交易日）｜数据截止 2026-12-28 收盘｜数据源：Tushare Pro（daily / daily_basic / limit_list_d / stock_basic / index_daily）</div>
<div>
<span class="badge">龙头样本 __LEAD__ 只</span><span class="badge">全市场对照 __CTRL__ 只</span>
<span class="badge">封板涨停 __LIM__ 条</span><span class="badge">炸板 __Z__ / 跌停 __D__</span>
<span class="badge">买点事件 __BE__ 次</span><span class="badge">卖点事件 __SE__ 次</span>
</div>

<div class="card tldr">
<h3 style="margin-top:0">核心结论（先看这里）</h3>
<p><b>1. 半年是"指数熊、龙头牛"的极端分化市</b>：上证 __IDX0__、创业板 __IDX1__、科创50 __IDX2__，而 187 只龙头样本半年涨幅中位数 <b class="up">+31.9%</b>。短线收益来自"先选对主线与龙头地位"，不是来自指标或大盘 Beta。</p>
<p><b>2. 真正有 Alpha 的买点是涨停结构与量价，不是 MACD/KDJ/均线突破</b>：二板确认 T+5 <b class="up">+12.93%</b>（胜率 66.2%）、首板放量站上 MA20 <b class="up">+9.71%</b>（60.1%）、烂板后弱转强 T+1 胜率 <b>73.2%</b>；而"MACD 红柱连增""放量突破 20 日新高""缩量回踩 MA5""连板后首阴"T+5 收益均在 <b>±2.3% 以内甚至为负</b>。同一买点在 400 只全市场对照组上普遍为 -1% ~ -7%，说明<b>脱离龙头地位谈买点，信号完全失效</b>。</p>
<p><b>3. 技术指标在高位应当作"拥挤度温度计"，而不是买入依据</b>：从首板到 ≥5 板，换手 9.89%→<b>17.18%</b>、量比 1.65→<b>3.51</b>、KDJ J 75.2→<b>115.6</b>、RSI 61.4→<b>84.6</b>、布林 %B 0.869→1.191、实体占比 0.875→0.445。J&gt;100 + 换手&gt;15% + 实体缩小 = 加速赶顶与派发前兆。</p>
<p><b>4. 最有效的卖出是"高位换手滞涨 + J 高位回落 + MACD 红柱缩短"三重温度信号</b>：触发后 T+10 分别 <b class="down">-5.41%</b> / <b class="down">-4.95%</b> / <b class="down">-3.06%</b>；而"跌破前日最低"T+10 反而 <b class="up">+1.16%</b>、"跌破 MA5"仅 -0.48%，机械破位在龙头上容易洗盘卖飞。</p>
</div>

<div class="kpis">
<div class="kpi"><div class="lbl">最强买点 · 二板确认</div><div class="val up">+12.93%</div><div class="note">T+5 均值｜胜率 66.2%｜n=275</div></div>
<div class="kpi"><div class="lbl">全市场对照 · 同信号</div><div class="val down">-4.30%</div><div class="note">T+5 均值｜胜率 26.6%</div></div>
<div class="kpi"><div class="lbl">最强卖点 · 高位换手&gt;15%滞涨</div><div class="val down">-5.41%</div><div class="note">触发后 T+10｜n=784</div></div>
<div class="kpi"><div class="lbl">样本内组合策略</div><div class="val up">63.7%</div><div class="note">146 笔｜均收益 +8.01%｜盈亏比 3.96</div></div>
</div>

<h2>一、研究方法与口径</h2>
<div class="card">
<ul>
<li><b>样本</b>：从全市场剔除 ST/退市与上市不足约 60 交易日新股，按近半年涨幅与涨停/连板强度筛出 187 只龙头候选（半年涨幅中位数 +31.9%），另随机抽取 400 只非候选股作为<b>全市场对照组</b>，用于识别"事后选股偏差"。</li>
<li><b>涨停口径</b>：严格取 Tushare <code>limit_list_d</code> 中 <code>limit='U'</code>（封板涨停 8,586 条），<code>'Z'</code>（炸板 3,258 条）与 <code>'D'</code>（跌停 2,735 条）单列统计，不混入涨停。连板数取 <code>limit_times</code>，炸板次数取 <code>open_times</code>。</li>
<li><b>复权与指标</b>：用 <code>pct_chg</code> 重建前复权价格序列处理除权；计算 MA5/20/60、量比（vol / 前 5 日均量）、换手率、MACD(12,26,9)、KDJ(9,3,3)、RSI14、布林 %B、跳空、实体与上影占比。</li>
<li><b>事件收益</b>：所有条件仅用截至事件日收盘数据，无未来函数；统一以<b>事件日收盘价</b>为基准计算 T+1/T+3/T+5/T+10 收益，另给"次日开盘买入"口径以衡量打板/追高摩擦；MDD10 为后 10 日最低价相对基准的最大回撤。</li>
<li><b>局限</b>：龙头池由半年表现筛出，存在幸存者/事后选择偏差；事件收益在样本内统计，持有期可能重叠；未计涨跌停无法成交、滑点、佣金与冲击成本。<b>数字用于比较信号相对强弱，不能当作可复制的实盘收益预期。</b></li>
</ul>
<div class="src">数据来源：Tushare Pro，窗口 2026-06-29 至 2026-12-28，计算时间 __GEN__。</div>
</div>

<h2>二、半年市场环境：指数熊、龙头牛</h2>
<div class="card">
<div class="tabs"><button class="tab active" data-target="idx-chart">图</button><button class="tab" data-target="idx-table">表</button></div>
<div id="idx-chart"><div id="c-index" class="chart"></div></div>
<div id="idx-table" class="hidden scroll"><table><tr><th>指数</th><th>半年涨跌幅</th></tr>__IDX_TB__</table></div>
<div class="src">来源：Tushare Pro index_daily，2026-06-29 至 2026-12-28 收盘，起点归一化为 100。</div>
</div>
<div class="card">
<h3 style="margin-top:0">月度情绪周期（封板涨停 / 跌停 / 封板率）</h3>
<div class="tabs"><button class="tab active" data-target="sent-chart">图</button><button class="tab" data-target="sent-table">表</button></div>
<div id="sent-chart"><div id="c-sent" class="chart-sm"></div></div>
<div id="sent-table" class="hidden scroll"><table>
<tr><th>月份</th><th>交易日</th><th>日均封板</th><th>日均跌停</th><th>日均炸板</th><th>封板率</th><th>2板+次</th><th>3板+次</th><th>最高板</th></tr>__SENT_TB__
</table></div>
<div class="src">来源：Tushare Pro limit_list_d，按 U/Z/D 分类统计；202606 仅含 6/29—6/30 两日。封板率 = U/(U+Z)。</div>
</div>

<h2>三、半年龙头榜 TOP15（前复权）</h2>
<div class="card scroll">
<table><tr><th>#</th><th>名称</th><th>代码</th><th>行业</th><th>半年涨幅</th><th>涨停次数</th><th>最高连板</th><th>首次涨停</th><th>末次涨停</th></tr>__LEADER_TB__</table>
<div class="src">来源：Tushare Pro daily + limit_list_d，2026-06-29 至 2026-12-28；按半年涨幅 + 涨停次数×3 综合排序，已剔除 ST 与次新。</div>
</div>

<h2>四、龙头股 K 线特性：从首板到高位的五段演化</h2>
<div class="card">
<div id="c-feat" class="chart"></div>
<div class="scroll"><table>
<tr><th>阶段</th><th>样本日</th><th>平均涨幅</th><th>换手率</th><th>量比</th><th>跳空</th><th>20日涨幅</th><th>实体占比</th><th>上影占比</th><th>站上MA20</th><th>MACD连红≥3</th><th>KDJ J</th><th>RSI14</th><th>布林%B</th></tr>__FEAT_TB__
</table></div>
<div class="src">来源：Tushare Pro daily + daily_basic + limit_list_d，187 只龙头样本，2026-06-29 至 2026-12-28；各阶段按股票等权平均。</div>
</div>
<div class="card">
<h3 style="margin-top:0">形态画像</h3>
<ul>
<li><b>首板启动</b>：平均涨幅 +11.51%、实体占比 <b>0.875</b>（光头光脚大阳/一字或早盘速封）、换手 9.89%、量比 1.65、84.2% 站上 MA20、J=75.2。特征是"放量 + 实体饱满 + 脱离底部"。</li>
<li><b>二板确认</b>：跳空高开 <b>+6.27%</b>、换手反而降至 <b>8.95%</b>（缩量锁筹）、97.4% 站上 MA20、J 升至 99.5、%B=1.095。这是"分歧最小、合力最强"的一段，也是 T+5 收益最高的买点。</li>
<li><b>高位 ≥5 板</b>：换手 <b>17.18%</b>、量比 <b>3.51</b>、20 日涨幅 <b>+68.8%</b>、J=<b>115.6</b>、RSI=<b>84.6</b>、实体占比降到 <b>0.445</b>。价仍在涨但筹码剧烈交换，属于惯性冲顶区，T+10 收益从 +11.51% 骤降至 +2.34%。</li>
<li><b>断板首阴</b>：平均 <b>-5.35%</b>、换手 <b>18.57%</b>、上影占比 0.305、20 日涨幅仍 +39.1% —— 高位放量长上影是典型派发形态，因此"首阴低吸"在本样本中 T+5 为 <b>-2.26%</b>，并不成立。</li>
<li><b>缩量回踩 MA5</b>：换手 7.78%、量比 0.696、J=59.1，是健康中继形态，但独立作为买点 T+5 仅 +0.49%，<b>必须依附于更强的前置连板/题材地位才有意义</b>。</li>
</ul>
</div>

<h2>五、买点事件研究：龙头 vs 全市场对照</h2>
<div class="card">
<div class="tabs"><button class="tab active" data-target="buy-chart">图</button><button class="tab" data-target="buy-table">表</button></div>
<div id="buy-chart"><div id="c-buy" class="chart"></div></div>
<div id="buy-table" class="hidden scroll"><table>
<tr><th>买点事件</th><th>事件数</th><th>T+1均值</th><th>T+1胜率</th><th>T+5均值(龙头)</th><th>T+5胜率</th><th>T+5均值(对照)</th><th>对照胜率</th><th>T+10均值</th><th>次日开买T+5</th><th>10日MDD</th></tr>__BUY_TB__
</table></div>
<div class="src">来源：Tushare Pro 事件研究，事件日收盘价为基准；对照列为 400 只全市场随机样本同信号表现。红=正收益，绿=负收益。</div>
</div>
<div class="warn"><b>执行落差提醒</b>：B1/B2/B3/B7 触发当日均为封板涨停，收盘价基准包含"买入难"的乐观假设。改用<b>次日开盘买入</b>后，二板确认 T+5 从 +12.93% 降至 <b>+7.85%</b>、高位接力从 +11.51% 降至 <b>+7.42%</b>、首板从 +9.71% 降至 <b>+7.21%</b>，仍然为正但需扣除打板/高开成本与无法成交的情形。</div>

<h2>六、卖点事件研究：什么信号真的能保护利润</h2>
<div class="card">
<div class="tabs"><button class="tab active" data-target="sell-chart">图</button><button class="tab" data-target="sell-table">表</button></div>
<div id="sell-chart"><div id="c-sell" class="chart"></div></div>
<div id="sell-table" class="hidden scroll"><table>
<tr><th>卖出/风险事件</th><th>事件数</th><th>触发后T+1</th><th>触发后T+5</th><th>T+5下跌占比</th><th>对照T+5</th><th>触发后T+10</th></tr>__SELL_TB__
</table></div>
<div class="src">来源：Tushare Pro 事件研究；数值为事件后继续持有的收益，越负说明该信号越能提示离场。S4 样本仅 21 次，统计稳定性弱。</div>
</div>

<h2>七、典型龙头前复权 K 线（可选标的）</h2>
<div class="card">
<div class="tabs" id="case-tabs">__CASE_BTNS__</div>
<div id="c-kline" class="chart" style="height:440px"></div>
<div class="src">来源：Tushare Pro daily 前复权 + limit_list_d 连板标记；红烛=涨、绿烛=跌；圆点为封板涨停日，虚线为 MA5/MA20，副图为换手率(%)。</div>
</div>

<h2>八、可执行的短线买卖框架（条件 → 动作 → 风控）</h2>
<div class="card">
<h3 style="margin-top:0">前提（先确认，再看个股）</h3>
<ul>
<li>市场环境：半年实证显示，<b>大盘走弱并不妨碍龙头行情，但决定仓位上限</b>。按月度封板率与跌停数分档：封板率 ≥75% 且日均跌停 &lt;15（如 8 月）→ 主升，总仓 5–7 成；封板率 68%–75%（9/11 月）→ 结构轮动，2–4 成；封板率 &lt;68% 且日均跌停 &gt;20（7/10/12 月）→ 退潮/分化，≤1–2 成或空仓。</li>
<li>题材地位：只做当日最强 1–2 条主线的龙头/卡位股，要求"板块涨它先涨、板块跌它抗跌、板块有 ≥3 只梯队跟涨"，不做无板块支撑的独苗涨停。</li>
<li>风险偏好与资金：下列规则面向能承受单笔 -5% 止损、每日盯盘、可执行打板/条件单的短线账户；不适合不能盯盘或低风险偏好的资金。</li>
</ul>

<h3>买入条件（按优先级，满足高位各项才入场）</h3>
<div class="rule"><b>B2 二板确认（样本最优，T+5 +12.93% / 胜率 66.2%）</b>：首板次日高开 ≥3% 且放量不破开盘价、早盘封二板；要求封板时间早、炸板次数 ≤1、所属主线前一日有梯队。仓位 20–30%，次日不连板即减半。<br><span class="src">对照样本同信号 T+5 为 -4.30%，因此必须先确认是主线龙头而非随机首板股。</span></div>
<div class="rule"><b>B1 首板放量站上 MA20（T+5 +9.71% / 胜率 60.1%）</b>：当日封板、量比 ≥1.5、收盘 &gt; MA20、实体占比 ≥0.7、换手 6%–15%、20 日涨幅不过热（&lt;30%）。试错仓 10–20%，以次日能否弱转强决定加仓。<br><span class="src">对照样本 T+5 为 -1.42%；首板只做"题材启动日"的第一批，不做尾盘偷袭板。</span></div>
<div class="rule"><b>B3 烂板后弱转强（T+1 胜率 73.2%，适合隔日套利）</b>：前一日炸板/多次开板，次日高开 ≥2% 且竞价放量、30 分钟内回封。仅做 T+1/T+2，T+5 收益降至 +6.51% 且 10 日 MDD -11.37%，不宜恋战。</div>
<div class="rule"><b>B7 高位 ≥5 板接力（仅限高手，T+5 +11.51% 但 T+10 仅 +2.34%）</b>：必须同时确认空间板地位、板块梯队完整、无监管问询/严重异动公告、换手 12%–20% 而非缩量加速；仓位 ≤10%，<b>不涨停即走</b>。对照组几乎无此信号，属龙头专属 high-beta 博弈。</div>
<div class="warn"><b>明确不做（已被半年数据证伪）</b>：① "连板后首阴低吸"（T+5 -2.26%、MDD -16.33%）；② 单靠 MACD 红柱连增（+0.55%、胜率 46.1%）；③ 单靠放量突破 20 日新高（+0.62%、胜率 45.5%）；④ 无涨停基因的缩量回踩 MA5（+0.49%）。这些指标可以作为<b>过滤项</b>，不能作为<b>触发项</b>。</div>

<h3>卖出条件（按触发强度执行）</h3>
<div class="rule sell"><b>一级离场 · 高位换手 &gt;15% 且涨幅 &lt;3%（T+10 -5.41%）</b>：出现于 20 日涨幅 ≥25% 或连板 ≥2 之后，代表放量滞涨/派发。立即减仓 50%–100%，不等破位。</div>
<div class="rule sell"><b>一级离场 · KDJ J 从 &gt;100 回落 + MACD 红柱缩短/死叉（T+10 -4.95% / -3.06%）</b>：两者同时出现时是拥挤度拐点，先卖 50%；若次日龙头断板且跟风批量炸板，清仓。</div>
<div class="rule sell"><b>纪律离场 · 封板买入次日不涨停（T+5 -0.97%）</b>：打板/二板买入的票，当日未封板或次日 9:35 前不能转强即减仓，不把短线做成中线。</div>
<div class="rule sell"><b>止损 · -5% 硬止损 / 持有满 5 个交易日</b>：样本内 42 笔止损单平均 -8.70%（含跳空滑点），说明<b>必须靠早判定降低触发率</b>，而不是靠扛单；75 笔 +12% 止盈平均 +19.73%，让利润奔跑比频繁止盈更有效。</div>
<div class="rule sell"><b>不要用"S7 跌破前日最低"或机械"跌破 MA5"单独清仓</b>：前者触发后 T+10 反而 +1.16%，后者仅 -0.48%，在强势龙头上多为盘中洗盘。把 MA5 作为<b>减仓/观察线</b>，把"高位滞涨 + 指标降温 + 情绪退潮"作为清仓线。</div>

<h3>样本内组合策略验证（仅作信号强弱对照）</h3>
<div class="card" style="box-shadow:none;background:#fafcfd">
<p>在 187 只龙头池内，按 B3 &gt; B2 &gt; B1 &gt; B4 &gt; B5 &gt; B6 优先级、最多同时持 3 只、-5% 止损 / +12% 止盈 / 跌破 MA5 / 满 5 日离场，共 146 笔交易：胜率 <b>63.7%</b>、单笔平均 <b class="up">+8.01%</b>、中位数 <b>+12.43%</b>、盈亏比 <b>3.96</b>。分信号：二板确认 42 笔胜率 78.6% 均 +13.21%，首板 24 笔 70.8% 均 +8.40%，烂板弱转强 72 笔 56.9% 均 +6.25%。<br><span class="src">注：样本内、含事后选股池、收盘价成交假设、未计涨停买不进与交易成本，不可视为实盘预期。</span></p>
</div>
</div>

<h2>九、反向声音与风险</h2>
<div class="card">
<ul>
<li><b>最大风险不是选错指标，而是主线切换</b>：2026 年 6 月牛股集中在半导体材料/设备，7 月变成重组与小盘医药，10 月切传媒与机器人，12 月是网络安全与机器人。任何因子月度间都难以延续，<b>先判主线阶段、再谈个股买点</b>的顺序不能颠倒。</li>
<li><b>交易拥挤度是全年最致命变量</b>：高位 5 板以上接力 T+5 +11.51% 但 T+10 只剩 +2.34%、10 日 MDD -11.90%；高位追涨的赔率在 5 日后急剧恶化。媒体复盘（财联社 2026-12-28、上海证券报 2026-07-31）同样显示，7 月与 10 月双创指数两次单月跌超 20%，拥挤交易出清时流动性会瞬间消失。</li>
<li><b>样本偏差必须正视</b>：187 只龙头是从半年赢家中筛出来的，B7 的亮眼表现含幸存者偏差；对照组结果提醒我们，同样的二板信号在普通股票上是 -4.30%。实盘事前无法知道谁会成为半年龙头，只能靠"当日主线地位 + 梯队 + 封板质量"动态识别，并严格止损。</li>
<li><b>数据源与时点</b>：全部行情与涨停统计来自 Tushare Pro，区间 2026-06-29 至 2026-12-28 收盘；市场背景叙述参考财联社 2026-12-28、上海证券报 2026-07-31、中国基金报 2026-07-17 等公开报道（非一手来源，涉及具体指数/个股数字已用 Tushare 独立复核，媒体解读观点需核实原文）。</li>
</ul>
</div>

<div class="disclaimer">**免责声明**：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。</div>
</div>

<script>
const DATA = __DATA__;
const UP = '#c62828', DOWN = '#2e7d32', BLUE = '#1e4e79', MUTED = '#5b6b7c';

function initCharts(){
  // 1) 指数归一化
  const idx = DATA.index;
  const names = Object.keys(idx);
  const baseDates = idx[names[0]].dates;
  const idxSeries = names.map((nm, i) => ({
    name: nm, type: 'line', showSymbol: false, smooth: false,
    lineStyle: { width: i === 0 ? 2.4 : 1.8 },
    data: idx[nm].close.map(v => +(v / idx[nm].close[0] * 100).toFixed(2))
  }));
  echarts.init(document.getElementById('c-index')).setOption({
    tooltip: { trigger: 'axis' },
    legend: { data: names, top: 0 },
    grid: { left: 48, right: 20, top: 36, bottom: 30 },
    xAxis: { type: 'category', data: baseDates, axisLabel: { interval: 19 } },
    yAxis: { type: 'value', name: '起点=100', scale: true },
    series: idxSeries
  });

  // 2) 月度情绪
  const ms = Object.keys(DATA.sentiment).map(m => m.slice(4) + '月');
  const mv = Object.keys(DATA.sentiment).map(m => DATA.sentiment[m]);
  echarts.init(document.getElementById('c-sent')).setOption({
    tooltip: { trigger: 'axis' },
    legend: { data: ['日均封板涨停', '日均跌停', '封板率(%)'], top: 0 },
    grid: { left: 48, right: 50, top: 36, bottom: 30 },
    xAxis: { type: 'category', data: ms },
    yAxis: [{ type: 'value', name: '家数' }, { type: 'value', name: '封板率%', min: 50, max: 90 }],
    series: [
      { name: '日均封板涨停', type: 'bar', data: mv.map(v => v.avg_limit), itemStyle: { color: UP } },
      { name: '日均跌停', type: 'bar', data: mv.map(v => v.avg_down), itemStyle: { color: DOWN } },
      { name: '封板率(%)', type: 'line', yAxisIndex: 1, data: mv.map(v => v.seal_rate), lineStyle: { color: BLUE, width: 2 }, itemStyle: { color: BLUE } }
    ]
  });

  // 3) K线阶段特征
  const fkeys = Object.keys(DATA.features);
  echarts.init(document.getElementById('c-feat')).setOption({
    tooltip: { trigger: 'axis' },
    legend: { data: ['换手率(%)', '量比', 'KDJ J'], top: 0 },
    grid: { left: 48, right: 50, top: 36, bottom: 30 },
    xAxis: { type: 'category', data: fkeys },
    yAxis: [{ type: 'value', name: '换手率% / J' }, { type: 'value', name: '量比' }],
    series: [
      { name: '换手率(%)', type: 'bar', data: fkeys.map(k => DATA.features[k].turn), itemStyle: { color: UP } },
      { name: 'KDJ J', type: 'bar', data: fkeys.map(k => DATA.features[k].kdj_j), itemStyle: { color: '#e69f3a' } },
      { name: '量比', type: 'line', yAxisIndex: 1, data: fkeys.map(k => DATA.features[k].vol_ratio_5), lineStyle: { color: BLUE, width: 2.5 }, itemStyle: { color: BLUE } }
    ]
  });

  // 4) 买点：龙头 vs 对照
  const bk = Object.keys(DATA.buy);
  const lead5 = bk.map(k => (DATA.buy[k].lead && DATA.buy[k].lead.f5) ? DATA.buy[k].lead.f5.mean : 0);
  const ctrl5 = bk.map(k => (DATA.buy[k].ctrl && DATA.buy[k].ctrl.f5) ? DATA.buy[k].ctrl.f5.mean : 0);
  const lead1 = bk.map(k => (DATA.buy[k].lead && DATA.buy[k].lead.f1) ? DATA.buy[k].lead.f1.mean : 0);
  echarts.init(document.getElementById('c-buy')).setOption({
    tooltip: { trigger: 'axis', valueFormatter: v => v + '%' },
    legend: { data: ['龙头 T+5', '龙头 T+1', '全市场对照 T+5'], top: 0 },
    grid: { left: 48, right: 20, top: 36, bottom: 78 },
    xAxis: { type: 'category', data: bk, axisLabel: { rotate: 24, interval: 0 } },
    yAxis: { type: 'value', name: '平均收益%' },
    series: [
      { name: '龙头 T+5', type: 'bar', data: lead5.map(v => ({ value: v, itemStyle: { color: v >= 0 ? UP : DOWN } })) },
      { name: '龙头 T+1', type: 'bar', data: lead1.map(v => ({ value: v, itemStyle: { color: '#e69f3a' } })) },
      { name: '全市场对照 T+5', type: 'bar', data: ctrl5.map(v => ({ value: v, itemStyle: { color: '#8fa8bf' } })) }
    ]
  });

  // 5) 卖点：触发后收益
  const sk = Object.keys(DATA.sell);
  const s5 = sk.map(k => (DATA.sell[k].lead && DATA.sell[k].lead.f5) ? DATA.sell[k].lead.f5.mean : 0);
  const s10 = sk.map(k => (DATA.sell[k].lead && DATA.sell[k].lead.f10) ? DATA.sell[k].lead.f10.mean : 0);
  echarts.init(document.getElementById('c-sell')).setOption({
    tooltip: { trigger: 'axis', valueFormatter: v => v + '%' },
    legend: { data: ['触发后 T+5', '触发后 T+10'], top: 0 },
    grid: { left: 48, right: 20, top: 36, bottom: 78 },
    xAxis: { type: 'category', data: sk, axisLabel: { rotate: 24, interval: 0 } },
    yAxis: { type: 'value', name: '继续持有收益%' },
    series: [
      { name: '触发后 T+5', type: 'bar', data: s5.map(v => ({ value: v, itemStyle: { color: v >= 0 ? UP : DOWN } })) },
      { name: '触发后 T+10', type: 'bar', data: s10.map(v => ({ value: v, itemStyle: { color: v >= 0 ? '#e08a8a' : '#7ab892' } })) }
    ]
  });

  renderCase(Object.keys(DATA.cases)[0]);
}

function renderCase(code){
  const o = DATA.cases[code];
  if (!o) return;
  const limitPts = o.dates.map((dt, i) => o.board[i] > 0 ? [dt, o.ohlc[i][1]] : '-').filter(x => x !== '-');
  echarts.init(document.getElementById('c-kline')).dispose();
  const chart = echarts.init(document.getElementById('c-kline'));
  chart.setOption({
    tooltip: { trigger: 'axis', axisPointer: { type: 'cross' } },
    legend: { data: ['日K', 'MA5', 'MA20', '涨停', '换手率'], top: 0 },
    grid: [{ left: 52, right: 20, top: 36, height: '58%' }, { left: 52, right: 20, top: '74%', height: '16%' }],
    xAxis: [
      { type: 'category', data: o.dates, axisLabel: { interval: 19 }, gridIndex: 0 },
      { type: 'category', data: o.dates, axisLabel: { show: false }, gridIndex: 1 }
    ],
    yAxis: [
      { scale: true, gridIndex: 0, name: '前复权价' },
      { scale: true, gridIndex: 1, name: '换手%' }
    ],
    dataZoom: [{ type: 'inside', xAxisIndex: [0, 1] }, { type: 'slider', xAxisIndex: [0, 1], bottom: 2, height: 18 }],
    series: [
      { name: '日K', type: 'candlestick', xAxisIndex: 0, yAxisIndex: 0, data: o.ohlc,
        itemStyle: { color: UP, color0: DOWN, borderColor: UP, borderColor0: DOWN } },
      { name: 'MA5', type: 'line', xAxisIndex: 0, yAxisIndex: 0, data: o.ma5, showSymbol: false, lineStyle: { width: 1.2, color: '#e6a23c' } },
      { name: 'MA20', type: 'line', xAxisIndex: 0, yAxisIndex: 0, data: o.ma20, showSymbol: false, lineStyle: { width: 1.2, color: BLUE } },
      { name: '涨停', type: 'scatter', xAxisIndex: 0, yAxisIndex: 0, data: limitPts, symbolSize: 7,
        itemStyle: { color: '#ff6b6b', borderColor: '#fff', borderWidth: 1 } },
      { name: '换手率', type: 'bar', xAxisIndex: 1, yAxisIndex: 1, data: o.turn, itemStyle: { color: '#9fb8cc' } }
    ]
  });
}

document.querySelectorAll('.tab[data-target]').forEach(btn => {
  btn.addEventListener('click', () => {
    const box = btn.closest('.card');
    box.querySelectorAll('.tab[data-target]').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    box.querySelectorAll('[id$="-chart"],[id$="-table"]').forEach(p => p.classList.add('hidden'));
    document.getElementById(btn.dataset.target).classList.remove('hidden');
    if (btn.dataset.target.endsWith('-chart')) { window.dispatchEvent(new Event('resize')); }
  });
});
document.querySelectorAll('.case-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.case-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    renderCase(btn.dataset.code);
  });
});
window.addEventListener('load', initCharts);
</script>
</body>
</html>
"""

repl = {
    "__START__": d["window"]["start"][:4] + "-" + d["window"]["start"][4:6] + "-" + d["window"]["start"][6:],
    "__END__": d["window"]["end"][:4] + "-" + d["window"]["end"][4:6] + "-" + d["window"]["end"][6:],
    "__LEAD__": str(s["candidates"]), "__CTRL__": str(s["control"]),
    "__LIM__": f"{s['limit_records']:,}", "__Z__": str(s["broken_records"]), "__D__": str(s["down_records"]),
    "__BE__": f"{sum((v.get('f5') or {}).get('n', 0) for v in d['buy_stats'].values()):,}",
    "__SE__": f"{sum((v.get('f5') or {}).get('n', 0) for v in d['sell_stats'].values()):,}",
    "__IDX0__": fmt(idx["上证指数"]["half_ret"]), "__IDX1__": fmt(idx["创业板指"]["half_ret"]),
    "__IDX2__": fmt(idx["科创50"]["half_ret"]),
    "__IDX_TB__": "".join(f"<tr><td class='name'>{k}</td><td class='{cls(v['half_ret'])}'>{fmt(v['half_ret'])}</td></tr>" for k, v in idx.items()),
    "__GEN__": d["window"]["generated"],
    "__SENT_TB__": sent_tb, "__LEADER_TB__": leader_tb, "__FEAT_TB__": feat_tb,
    "__BUY_TB__": buy_tb, "__SELL_TB__": sell_tb, "__CASE_BTNS__": case_btns,
    "__DATA__": json.dumps(data, ensure_ascii=False, separators=(",", ":")),
}
for k, v in repl.items():
    html = html.replace(k, v)

with open(OUT, "w", encoding="utf-8") as f:
    f.write(html)
print("WROTE", OUT, len(html))
