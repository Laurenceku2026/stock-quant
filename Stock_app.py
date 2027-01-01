"""
AI量化股票系统 - 完整版本 v4.0
基于DFSS方法论 + 机器学习集成 + Tushare真实数据 + 掘金交易 + Stripe支付

更新内容（v4.0）：
- 板块缓存表支持（Supabase存储）
- Tushare热点板块同步（利用2126分积分）
- 用户自定义板块管理
- 回测参数保存到用户设置
- 清理调试代码
- 各模块独立权重配置（右上角自动保存）
- 市场简报增加上证指数技术指标
- 实操信号模块新增实操池增删功能

部署方式：
1. 将代码上传到GitHub
2. 在Streamlit Cloud部署
3. 配置Secrets（见下方secrets.toml）
"""

# ============================================================
# 第1部分：导入、配置、常量、多语言、Supabase连接、Tushare初始化
# 新增功能：
# - 板块缓存表常量定义
# - Tushare热点板块同步函数（sync_hot_sectors_to_db）
# - 板块缓存刷新函数
#===================
import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
import numpy as np
import random
import math
import requests
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Tuple, Optional
from collections import Counter
import plotly.express as px
import plotly.graph_objects as go
from plotly.subplots import make_subplots

import time
from functools import wraps

def tushare_request_with_retry(func):
    """一个装饰器，让所有调用Tushare的函数都自带延时、重试和错误处理"""
    @wraps(func)
    def wrapper(*args, **kwargs):
        max_retries = 3
        for attempt in range(max_retries):
            try:
                time.sleep(0.5)
                result = func(*args, **kwargs)
                if result is not None and not (hasattr(result, 'empty') and result.empty):
                    return result
                else:
                    print(f"Tushare请求返回空数据，尝试 {attempt+1}/{max_retries}")
                    time.sleep(1)
            except Exception as e:
                print(f"Tushare请求错误 (尝试 {attempt+1}/{max_retries}): {e}")
                time.sleep(2)
        return None
    return wrapper

# ==================== 分市场规则层（App 与 ECS 共用，纯标准库） ====================
import os as _os
import sys as _sys
_SCRIPTS_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "scripts")
if _SCRIPTS_DIR not in _sys.path:
    _sys.path.insert(0, _SCRIPTS_DIR)
import market_profile as mp
import market_data as mdata
import preset_store as preset_store
import futu_real_guard as real_guard

# ==================== 时区配置 ====================
from datetime import timezone

# 定义北京时间时区 (UTC+8)
BEIJING_TZ = timezone(timedelta(hours=8))

def get_beijing_time() -> datetime:
    """获取当前北京时间"""
    return datetime.now(BEIJING_TZ)

def get_current_time_str() -> str:
    """获取当前北京时间字符串（精确到分钟）"""
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M")

def get_beijing_trade_date(days_ago: int = 0) -> str:
    """获取北京时间交易日字符串 YYYYMMDD（供 Tushare 使用）"""
    return (get_beijing_time() - timedelta(days=days_ago)).strftime("%Y%m%d")

def encode_supabase_eq(value: str) -> str:
    """对 PostgREST eq 过滤值做 URL 编码（支持 光模块/CPO 等）"""
    import urllib.parse
    return urllib.parse.quote(str(value), safe="")

def utc_to_beijing_str(utc_time_str: str) -> str:
    """将UTC时间字符串转换为北京时间字符串"""
    if not utc_time_str:
        return ""
    try:
        # 处理不同格式的UTC时间
        if utc_time_str.endswith('Z'):
            utc_time_str = utc_time_str.replace('Z', '+00:00')
        utc_time = datetime.fromisoformat(utc_time_str)
        beijing_time = utc_time.astimezone(BEIJING_TZ)
        return beijing_time.strftime("%Y-%m-%d %H:%M:%S")
    except:
        return utc_time_str

# ==================== 页面配置 ====================
st.set_page_config(
    page_title="AI量化股票系统",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded"
)

# ==================== 自定义CSS ====================
st.markdown("""
<style>
    .main-header {
        text-align: center;
        margin-bottom: 1rem;
    }
    
    .sidebar-user-info {
        background-color: #f0f2f6;
        padding: 1rem;
        border-radius: 0.5rem;
        margin-bottom: 1rem;
    }
    
    .stButton button {
        border-radius: 0.5rem;
        transition: all 0.2s;
    }
    
    .stDataFrame {
        font-size: 0.9rem;
    }
    
    .stMetric {
        text-align: center;
    }

    /* 指标卡片：数值缩小并允许换行，避免「空头趋势」「发酵扩散下沿」「20%–30%」等长文本被省略号截断 */
    [data-testid="stMetricLabel"] {
        font-size: 0.82rem !important;
    }
    [data-testid="stMetricValueContainer"] {
        overflow: visible !important;
    }
    [data-testid="stMetricValue"],
    [data-testid="stMetricValue"] * {
        font-size: 1.25rem !important;
        line-height: 1.25 !important;
        white-space: normal !important;
        overflow: visible !important;
        text-overflow: clip !important;
        word-break: break-word !important;
    }
    [data-testid="stMetricDelta"] {
        font-size: 0.8rem !important;
        white-space: normal !important;
    }
    
    .signal-s { color: #ff4b4b; font-weight: bold; }
    .signal-a { color: #ff6b6b; font-weight: bold; }
    .signal-b { color: #ffaa00; font-weight: bold; }
    .signal-c { color: #ff8800; font-weight: bold; }
    .signal-d { color: #888888; font-weight: bold; }
    
    .market-selector {
        margin-bottom: 1rem;
        padding: 0.5rem;
        background-color: #f8f9fa;
        border-radius: 0.5rem;
    }

    /* 所有 Tab 区域加清晰可见外框（主 Tab 与子 Tab 均生效） */
    [data-testid="stTabs"] {
        border: 2px solid rgba(49, 51, 63, 0.38);
        border-radius: 0.75rem;
        padding: 0.65rem 0.75rem 0.45rem;
        margin: 0.6rem 0 1rem;
        background: rgba(127, 127, 127, 0.05);
    }
    [data-testid="stTabs"] [data-baseweb="tab-list"] {
        gap: 0.4rem;
        border-bottom: none;
        padding-bottom: 0.2rem;
    }
    [data-testid="stTabs"] [data-baseweb="tab"] {
        border: 1.5px solid rgba(49, 51, 63, 0.32);
        border-radius: 0.55rem;
        padding: 0.45rem 0.95rem;
        margin: 0;
    }
    [data-testid="stTabs"] [aria-selected="true"] {
        border-color: rgba(255, 75, 75, 0.85);
        background: rgba(255, 75, 75, 0.10);
        font-weight: 700;
    }
    [data-testid="stTabs"] [data-baseweb="tab-panel"] {
        border: 1.5px solid rgba(49, 51, 63, 0.30);
        border-radius: 0.55rem;
        padding: 1rem 1.1rem;
        margin-top: 0.55rem;
        background: rgba(255, 255, 255, 0.45);
    }
    @media (prefers-color-scheme: dark) {
        [data-testid="stTabs"] {
            border-color: rgba(230, 233, 239, 0.40);
            background: rgba(255, 255, 255, 0.03);
        }
        [data-testid="stTabs"] [data-baseweb="tab"],
        [data-testid="stTabs"] [data-baseweb="tab-panel"] {
            border-color: rgba(230, 233, 239, 0.32);
        }
        [data-testid="stTabs"] [data-baseweb="tab-panel"] {
            background: rgba(255, 255, 255, 0.03);
        }
    }
</style>
""", unsafe_allow_html=True)

# ==================== 强制初始化 Session State（必须在任何其他代码之前） ====================
if "kdj_k_fallback" not in st.session_state:
    st.session_state.kdj_k_fallback = 50
    st.session_state.kdj_d_fallback = 50
    st.session_state.kdj_j_fallback = 50

# 初始化所有必需的 session state 变量
_required_state = {
    "lang": "zh",
    "authenticated": False,
    "user_id": None,
    "user_email": None,
    "admin_mode": False,
    "show_admin_login": False,
    "show_register": False,
    "show_paywall": False,
    "analyze_code": "",
    "analyze_name": "",
    "market": "A股",
    "last_update_time": {},
    "stock_cache_loaded": False,
    "sector_cache_loaded": False,
    "edit_live_stock": None,
    "show_add_stocks_to_sector": False,
    "refresh_recommended_scores": False,
    "new_sector_name": "",
    "access_token": None,
    "refresh_token": None,
    "token_expiry": 0,
    "admin_previous_user_id": None,
    "admin_previous_user_email": None,
    "admin_previous_access_token": None,
    "admin_previous_refresh_token": None,
    "payment_url": None,
    "payment_type": None,
    "backtest_result": None,
    "admin_view_user_id": None,
    "admin_view_user_email": None,
}

for _key, _default in _required_state.items():
    if _key not in st.session_state:
        st.session_state[_key] = _default
# ==================== 管理员配置（必须放在 Streamlit secrets，勿硬编码） ====================
ADMIN_USERNAME = st.secrets.get("ADMIN_USERNAME", "Laurence_ku")
ADMIN_PASSWORD = st.secrets.get("ADMIN_PASSWORD", "")
ADMIN_EMAIL = st.secrets.get("ADMIN_EMAIL", "")
if not ADMIN_PASSWORD:
    print("⚠️ ADMIN_PASSWORD 未在 secrets 中配置，管理员登录将不可用")

# ==================== 常量定义 ====================
FREE_TRIAL_LIMIT = 30
MAX_RECOMMENDED_STOCKS = 30

# 技术指标权重（默认值）
TECH_WEIGHTS = {
    "macd": 0.25,
    "kdj": 0.20,
    "boll": 0.20,
    "rsi": 0.15,
    "volume_price": 0.20
}

# 综合评分默认权重（设计文档基准：先板块→再龙头→量价技术→长短期结合 40/30/20/10）
# 各模块仍可通过 UI 独立调整，此处仅作为未指定模块时的统一基准，避免"同一套评分五种标准"。
DEFAULT_MODULE_WEIGHTS = {
    "sector_heat": 0.40,
    "leader": 0.30,
    "technical": 0.20,
    "trend": 0.10
}

# 信号等级映射
SIGNAL_LEVELS = {
    "S": {"min_score": 85, "action": "强烈买入", "position": "10-15%", "color": "#ff4b4b"},
    "A": {"min_score": 70, "action": "买入", "position": "5-10%", "color": "#ff6b6b"},
    "B": {"min_score": 55, "action": "观望", "position": "0-5%", "color": "#ffaa00"},
    "C": {"min_score": 40, "action": "减持", "position": "减半", "color": "#ff8800"},
    "D": {"min_score": 0, "action": "清仓/回避", "position": "0%", "color": "#888888"}
}

# 预置热点板块（作为降级方案）
HOT_SECTORS = {
    "光模块/CPO": {
        "stocks": ["300308.SZ", "300394.SZ", "300502.SZ", "688313.SH", "301191.SZ"],
        "names": ["中际旭创", "天孚通信", "新易盛", "仕佳光子", "中瓷电子"]
    },
    "人工智能": {
        "stocks": ["002230.SZ", "002415.SZ", "300058.SZ", "002920.SZ"],
        "names": ["科大讯飞", "海康威视", "蓝色光标", "德赛西威"]
    },
    "半导体": {
        "stocks": ["688981.SH", "002371.SZ", "603986.SH", "300782.SZ"],
        "names": ["中芯国际", "北方华创", "兆易创新", "卓胜微"]
    },
    "算力": {
        "stocks": ["000977.SZ", "603019.SH", "300442.SZ", "002281.SZ"],
        "names": ["浪潮信息", "中科曙光", "普丽盛", "光迅科技"]
    },
    "机器人": {
        "stocks": ["300024.SZ", "300124.SZ", "002747.SZ", "688017.SH", "300161.SZ"],
        "names": ["机器人", "汇川技术", "埃斯顿", "绿的谐波", "华中数控"]
    }
}

# 市场选项（唯一真源在 market_profile）
MARKET_OPTIONS = list(mp.MARKET_PROFILES.keys())


def current_market():
    """当前生效市场（全局唯一真源：st.session_state.market）"""
    mk = st.session_state.get("market", "A股")
    return mk if mk in MARKET_OPTIONS else "A股"


def display_username(email: str) -> str:
    """登录后展示的用户名：取邮箱 @ 前部分并将首字母大写（其余字符原样保留）"""
    s = str(email or "").split("@")[0]
    return (s[:1].upper() + s[1:]) if s else s


def _on_market_change(widget_key):
    """任一处市场选择器变更，同步全局市场状态与所有选择器并清空旧市场结果"""
    new_mk = st.session_state.get(widget_key, "A股")
    st.session_state.market = new_mk
    for k in list(st.session_state.keys()):
        if k.startswith("_mkt_pick_"):
            st.session_state[k] = new_mk
    # 只清「结果/策略参数」缓存；_app_data_cache 的各 key 已按市场或代码隔离
    # （finance_news_v1_{market} / daily_{ts_code}_{days} / index_daily_{secid}_{days}），
    # 不清空可让切回已访问市场瞬时完成，避免重复抓 Google News 与日线导致约 10 秒卡顿。
    for k in ("scr_results", "scr_stats", "sim_result", "scr_cfg", "live_cfg", "back_cfg"):
        st.session_state.pop(k, None)


def render_market_selector(slot="sidebar", compact=True):
    """侧栏与各 Tab 共用的同步市场选择器（无重复 key，永远与左侧栏同步）"""
    mk = current_market()
    prof = mp.get_profile(mk)
    wkey = f"_mkt_pick_{slot}"
    if compact:
        c1, c2 = st.columns([1, 6], vertical_alignment="center")
        with c1:
            st.selectbox("市场", MARKET_OPTIONS, index=MARKET_OPTIONS.index(mk),
                         key=wkey, on_change=_on_market_change,
                         args=(wkey,), label_visibility="collapsed")
        with c2:
            st.caption(f"🌍 当前 **{mk}** ｜ {prof['currency']}计价 · {prof['trade_hours']} · "
                       f"{prof['leader_model'].split('（')[0]}")
    else:
        st.selectbox("🌍 市场选择", MARKET_OPTIONS, index=MARKET_OPTIONS.index(mk),
                     key=wkey, on_change=_on_market_change, args=(wkey,),
                     label_visibility="collapsed")
    return mk

# 股票名称缓存
STOCK_NAME_CACHE = {}

# ==================== 掘金板块数据获取 ====================

# ==================== Supabase 配置 ====================
SUPABASE_URL = st.secrets.get("SUPABASE_STOCK_URL", "")
SUPABASE_PUBLISHABLE_KEY = st.secrets.get("SUPABASE_STOCK_ANON_KEY", "")
SUPABASE_SECRET_KEY = st.secrets.get("SUPABASE_STOCK_SECRET_KEY", "")

# ==================== Stripe 配置 ====================
STRIPE_SECRET_KEY = st.secrets.get("STRIPE_SECRET_KEY", "")
STRIPE_PUBLISHABLE_KEY = st.secrets.get("STRIPE_PUBLISHABLE_KEY", "")
STRIPE_PRICE_MONTHLY = st.secrets.get("STRIPE_PRICE_MONTHLY", "")
STRIPE_PRICE_YEARLY = st.secrets.get("STRIPE_PRICE_YEARLY", "")

# 全局设置 Stripe API Key（参考TechLife Portal）
import stripe
stripe.api_key = STRIPE_SECRET_KEY

# ==================== DeepSeek 配置 ====================
DEEPSEEK_API_KEY = st.secrets.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = st.secrets.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = st.secrets.get("DEEPSEEK_MODEL", "deepseek-chat")
_DEEPSEEK_DISABLED = False  # 模型/密钥/额度异常时熔断，避免每个页面反复等待或中断主流程


def _deepseek_chat(prompt: str, max_tokens: int = 1200, timeout: int = 5) -> str:
    """DeepSeek 可选文本润色：模型错误时自动回退 deepseek-chat，全部失败则静默降级为空串。
    任何异常都不会向上抛出，绝不导致选股或页面退出。
    """
    global _DEEPSEEK_DISABLED
    if _DEEPSEEK_DISABLED or not DEEPSEEK_API_KEY:
        return ""
    import json as _json
    import urllib.error as _urllib_error
    import urllib.request as _urllib_request
    models = [DEEPSEEK_MODEL or "deepseek-chat"]
    if models[0] != "deepseek-chat":
        models.append("deepseek-chat")
    url = DEEPSEEK_BASE_URL.rstrip("/") + "/chat/completions"
    for model in models:
        try:
            payload = _json.dumps({
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
                "max_tokens": max_tokens,
            }).encode("utf-8")
            req = _urllib_request.Request(url, data=payload, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            })
            with _urllib_request.urlopen(req, timeout=timeout) as resp:
                j = _json.load(resp)
            return (j.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
        except _urllib_error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="ignore")[:200]
            except Exception:
                pass
            print(f"[deepseek] 模型 {model} 调用失败 HTTP {e.code}: {body}")
            if e.code in (400, 401, 403, 404):
                continue  # 模型名不存在 / 密钥或额度问题，尝试默认模型
        except Exception as e:
            print(f"[deepseek] 模型 {model} 调用跳过（降级）: {str(e)[:100]}")
            break
    _DEEPSEEK_DISABLED = True
    return ""

# ==================== Tushare 配置 ====================
TUSHARE_TOKEN = st.secrets.get("TUSHARE_TOKEN", "")
TUSHARE_AVAILABLE = False
TUSHARE_PRO = None
TUSHARE_INTEGRAL = 2126  # 当前积分

# ==================== 掘金配置 ====================
GM_TOKEN = st.secrets.get("GM_TOKEN", "")
GM_STRATEGY_ID = st.secrets.get("GM_STRATEGY_ID", "")
GM_ACCOUNT_ID = st.secrets.get("GM_ACCOUNT_ID", "")
GM_AVAILABLE = False

# ==================== 多语言文本 ====================
TEXTS = {
    "zh": {
        "app_title": "📊 AI量化股票系统",
        "login": "登录",
        "register": "注册",
        "logout": "登出",
        "email": "邮箱",
        "password": "密码",
        "confirm_password": "确认密码",
        "login_btn": "登录",
        "register_btn": "注册",
        "back_to_login": "返回登录",
        "welcome": "欢迎回来",
        "login_failed": "登录失败，请检查邮箱和密码",
        "register_success": "注册成功！请登录",
        "email_exists": "该邮箱已注册，请直接登录",
        "about_header": "📘 关于系统",
        "about_text": """
**AI量化股票系统 · 主线定方向 → 实时看盘口 → 日线做复盘**

- 🌍 **三市场统一框架 + 分市场规则层**：A股 / 港股 / 美股，左侧栏与各 Tab 市场选择器双向同步
- 🎯 **主线四层共振**：新闻催化 × 板块合力 × 强势梯队 × 大资金；A股看涨停/连板/封单，港美股看资金强度与板块共振
- 🐂 **六维龙头分级**：A股六维打板；港美股六维资金催化（成交额/相对强度/板块共振/量比/趋势/催化）
- 📐 **短线买卖规则**：三处统一预设可输入；通用止损止盈、高开分笔、分时均价线、放量滞涨、J回落、持有到期；港美股自动禁用涨跌停类规则
- 💼 **ECS 实时模拟盘 + 📈 历史回溯**：富途 OpenD 实时行情、东财港美股延时行情与日线、多用户共享扫描

数据源：Tushare（A股）、东方财富（港美股行情与日线）、富途 OpenD（实时板块/龙头）、Google News（市场定向新闻，英文附中文译文）。DeepSeek 仅润色事实文本，不参与判定。交易逻辑推演，不构成投资建议。
""",
        "contact_header": "📧 联系我们",
        "contact_email": "✉️ 电邮: Techlife2027@gmail.com",
        "guide_header": "📖 快速指南",
        "guide_text": """
1. **选市场**：左侧栏「🌍 市场选择」，也可在任一 Tab 顶部切换（自动同步）
2. **看简报**：📊 市场简报按当前市场展示大盘技术面 → 主线四层共振 → 富途实时热点 → 定向十大新闻
3. **选股票**：🎯 用户选股运行 6 条件 + 只做主线龙头；点击「➕关注」进入 ⭐ 推荐股票池
4. **看个股**：🔍 个股分析给出主线归属、六维分级与买卖点核查
5. **盯持仓**：⚡ 实操信号为持仓执行清单，不直接给买入
6. **做验证 / 自动买卖**：📈 历史回溯模拟验证参数；💼 实时模拟盘由 ECS 交易时段自动执行

💡 A股 ¥ / T+1 / 涨跌停；港股 HK$ / T+0 / 无涨跌停；美股 $ / T+0 / 无涨跌停。每次刷新消耗 1 次免费次数，升级专业版后无限使用。
""",
        "subscription": "订阅",
        "free_tier": "免费版",
        "pro_tier": "专业版",
        "remaining": "剩余次数",
        "unlimited": "无限",
        "upgrade": "升级专业版",
        "module1_title": "📊 市场简报",
        "module2_title": "⭐ 推荐股票池",
        "module3_title": "🔍 个股分析",
        "module4_title": "📈 回测功能",
        "module5_title": "⚡ 实操信号",
        "refresh": "🔄 刷新",
        "add_stock": "➕ 手动添加",
        "analyze": "分析",
        "place_order": "🤖 一键下单",
        "admin_panel": "管理员面板",
        "total_users": "总用户数",
        "pro_users": "专业版用户",
        "free_users": "免费版用户",
        "user_list": "用户列表",
        "reset_password": "重置密码",
        "send_email": "发送邮件",
        "paywall_title": "🔒 免费次数已用完",
        "paywall_desc": "升级到专业版，无限使用所有功能",
        "monthly": "月付 $29/月",
        "yearly": "年付 $299/年",
        "save_info": "年付立省$49",
        "buy": "买入",
        "sell": "卖出",
        "hold": "持有",
        "increase": "加仓",
        "reduce": "减仓",
        "chinese": "中文",
        "english": "English"
    },
    "en": {
        "app_title": "📊 AI Quant Stock System",
        "login": "Login",
        "register": "Register",
        "logout": "Logout",
        "email": "Email",
        "password": "Password",
        "confirm_password": "Confirm Password",
        "login_btn": "Login",
        "register_btn": "Register",
        "back_to_login": "Back to Login",
        "welcome": "Welcome back",
        "login_failed": "Login failed. Please check your email and password.",
        "register_success": "Registration successful! Please login.",
        "email_exists": "Email already registered. Please login.",
        "about_header": "📘 About System",
        "about_text": """
**AI Quant Stock System · Mainline sets direction → Live tape confirms → Daily chart reviews**

- 🌍 **One framework + per-market rules**: A-shares / HK / US, synced between sidebar and every tab
- 🎯 **4-layer mainline resonance**: news × sector × strong-stock ladder × big money; A-share limit-up ladder vs HK/US momentum & liquidity ladder
- 🐂 **Six-dimension leader grading**: A-share limit-up model; HK/US capital-catalyst model
- 📐 **Unified short-term rules**: editable presets; stop-loss/take-profit, high-open split, VWAP, volume stall, J pullback; limit-up rules auto-disabled for HK/US
- 💼 **ECS live paper trading + 📈 historical replay**: Futu OpenD, Eastmoney HK/US quotes & daily bars, shared multi-user scanning

Data: Tushare (A-share), Eastmoney (HK/US quotes & daily), Futu OpenD (live sectors/leaders), Google News (market-specific, EN titles with Chinese translation). Logic illustration only, not investment advice.
""",
        "contact_header": "📧 Contact Us",
        "contact_email": "✉️ Email: Techlife2027@gmail.com",
        "guide_header": "📖 Quick Guide",
        "guide_text": """
1. **Pick market** in the sidebar or any tab header (always synced)
2. **Read Brief**: index → 4-layer mainline → Futu live hot sectors → market news
3. **Screen**: 5 conditions + mainline leaders; star picks into Recommended Pool
4. **Inspect**: Stock Analysis shows mainline membership, 6D grade and entry/exit checks
5. **Execute**: Live Signals is a position-execution checklist, not buy recommendations
6. **Validate / Auto-trade**: Historical Replay for parameters; Live Paper Trading runs on ECS

💡 A-share ¥ / T+1 / price limits; HK HK$ / T+0 / no limits; US $ / T+0 / no limits.
""",
        "subscription": "Subscription",
        "free_tier": "Free",
        "pro_tier": "Pro",
        "remaining": "Remaining",
        "unlimited": "Unlimited",
        "upgrade": "Upgrade to Pro",
        "module1_title": "📊 Market Brief",
        "module2_title": "⭐ Recommended Pool",
        "module3_title": "🔍 Stock Analysis",
        "module4_title": "📈 Backtest",
        "module5_title": "⚡ Trading Signals",
        "refresh": "🔄 Refresh",
        "add_stock": "➕ Add Stock",
        "analyze": "Analyze",
        "place_order": "🤖 One-Click Order",
        "admin_panel": "Admin Panel",
        "total_users": "Total Users",
        "pro_users": "Pro Users",
        "free_users": "Free Users",
        "user_list": "User List",
        "reset_password": "Reset Password",
        "send_email": "Send Email",
        "paywall_title": "🔒 Free Trials Exhausted",
        "paywall_desc": "Upgrade to Pro for unlimited access",
        "monthly": "Monthly $29/mo",
        "yearly": "Yearly $299/yr",
        "save_info": "Save $49 per year",
        "buy": "Buy",
        "sell": "Sell",
        "hold": "Hold",
        "increase": "Increase",
        "reduce": "Reduce",
        "chinese": "中文",
        "english": "English"
    }
}


def t():
    """获取当前语言的文本"""
    lang = st.session_state.get("lang", "zh")
    return TEXTS[lang]


# ==================== 初始化Session State ====================
def init_session_state():
    """初始化所有session state变量"""
    if "lang" not in st.session_state:
        st.session_state.lang = "zh"
    if "authenticated" not in st.session_state:
        st.session_state.authenticated = False
    if "user_id" not in st.session_state:
        st.session_state.user_id = None
    if "user_email" not in st.session_state:
        st.session_state.user_email = None
    if "admin_mode" not in st.session_state:
        st.session_state.admin_mode = False
    if "show_admin_login" not in st.session_state:
        st.session_state.show_admin_login = False
    if "show_register" not in st.session_state:
        st.session_state.show_register = False
    if "show_paywall" not in st.session_state:
        st.session_state.show_paywall = False
    if "analyze_code" not in st.session_state:
        st.session_state.analyze_code = ""
    if "analyze_name" not in st.session_state:
        st.session_state.analyze_name = ""
    if "market" not in st.session_state:
        st.session_state.market = "A股"
    if "last_update_time" not in st.session_state:
        st.session_state.last_update_time = {}
    if "stock_cache_loaded" not in st.session_state:
        st.session_state.stock_cache_loaded = False
    if "sector_cache_loaded" not in st.session_state:
        st.session_state.sector_cache_loaded = False
    # 新增：板块管理页面状态
    # 新增：编辑实操池状态
    if "edit_live_stock" not in st.session_state:
        st.session_state.edit_live_stock = None
    # 新增：创建板块临时状态
    if "show_add_stocks_to_sector" not in st.session_state:
        st.session_state.show_add_stocks_to_sector = False
    if "new_sector_name" not in st.session_state:
        st.session_state.new_sector_name = ""

# ==================== 工具函数 ====================
def get_current_time_str() -> str:
    """获取当前北京时间字符串（精确到分钟）"""
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M")

def update_last_update_time(module_name: str):
    """更新模块的最后更新时间"""
    st.session_state.last_update_time[module_name] = get_current_time_str()


def get_last_update_time(module_name: str) -> str:
    """获取模块的最后更新时间"""
    return st.session_state.last_update_time.get(module_name, "未更新")


# ==================== 会话级数据缓存（避免每次 rerun 重复请求） ====================
# 日线/板块热度数据按交易日变化，缓存 2 小时即可；用户点「刷新」时手动清空强制更新。
# 关键：只在成功拿到有效数据时才写入缓存，失败时保留上一次成功的数据，不覆盖。
APP_DATA_CACHE_TTL = 7200  # 2 小时


def _get_session_cache(key: str, ttl: int = APP_DATA_CACHE_TTL):
    """命中返回缓存数据，未命中/过期返回 None"""
    cache = st.session_state.get("_app_data_cache", {})
    entry = cache.get(key)
    if entry and entry.get("ok") and (time.time() - entry["ts"] < ttl):
        return entry["val"]
    return None


def _set_session_cache(key: str, val):
    """仅当数据有效（非空）时写入缓存，失败时保留旧数据"""
    ok = (
        val is not None
        and not (hasattr(val, "empty") and val.empty)
        and not (isinstance(val, (list, dict)) and len(val) == 0)
    )
    if ok:
        cache = st.session_state.get("_app_data_cache", {})
        cache[key] = {"ts": time.time(), "val": val, "ok": True}
        st.session_state["_app_data_cache"] = cache


def clear_app_data_cache():
    """清空会话数据缓存（用户点刷新时调用，强制重新拉取）"""
    st.session_state["_app_data_cache"] = {}


def _supports_lazy_tabs() -> bool:
    """新版 Streamlit 支持 st.tabs(on_change=...) 与 .open，可只渲染当前选中的 Tab"""
    try:
        import inspect
        return "on_change" in inspect.signature(st.tabs).parameters
    except Exception:
        return False


def _supports_lazy_expander() -> bool:
    """新版 Streamlit 支持 st.expander(on_change=...) 与 .open，可只渲染展开的面板"""
    try:
        import inspect
        return "on_change" in inspect.signature(st.expander).parameters
    except Exception:
        return False


def _lazy_expander(label, expanded=False, key=None):
    """支持惰性展开；旧版 Streamlit 自动降级（open=None 时按原逻辑渲染）"""
    if _supports_lazy_expander():
        try:
            return st.expander(label, expanded=expanded, key=key, on_change="rerun")
        except Exception:
            pass
    return st.expander(label, expanded=expanded)


# ==================== Tushare 初始化 ====================
class TushareHttpClient:
    """
    纯 HTTP 直连 Tushare REST API 的轻量客户端（不依赖 tushare SDK）。
    云端 SDK 有时 import 失败或初始化异常，导致 TUSHARE_AVAILABLE 一直为 False，
    但 REST API 本身可用。此类提供与 pro_api 对象相同的调用接口
    （daily/dc_index/trade_cal/rt_k 等），作为 SDK 失败时的可靠降级。
    """
    API_URL = "http://api.tushare.pro"

    def __init__(self, token: str):
        self.token = token

    def _call(self, api_name: str, kwargs: dict, timeout=None) -> pd.DataFrame:
        params = dict(kwargs or {})
        fields = params.pop("fields", "")
        payload = {
            "api_name": api_name,
            "token": self.token,
            "params": params,
            "fields": fields,
        }
        try:
            resp = requests.post(self.API_URL, json=payload, timeout=timeout or (5, 20))
            data = resp.json()
            if data.get("code") != 0:
                return pd.DataFrame()
            d = data.get("data") or {}
            cols = d.get("fields") or []
            rows = d.get("items") or []
            return pd.DataFrame(rows, columns=cols)
        except Exception:
            return pd.DataFrame()

    # 与 pro_api 对齐的接口（全文件实际调用到的方法）
    def daily(self, **kw):           return self._call("daily", kw)
    def daily_basic(self, **kw):     return self._call("daily_basic", kw)
    def index_daily(self, **kw):     return self._call("index_daily", kw)
    def trade_cal(self, **kw):       return self._call("trade_cal", kw)
    def dc_index(self, **kw):        return self._call("dc_index", kw)
    def dc_member(self, **kw):       return self._call("dc_member", kw)
    def concept(self, **kw):         return self._call("concept", kw)
    def concept_detail(self, **kw):  return self._call("concept_detail", kw)
    def concept_member(self, **kw):  return self._call("concept_member", kw)
    def concept_daily(self, **kw):   return self._call("concept_daily", kw)
    def stock_basic(self, **kw):     return self._call("stock_basic", kw)
    def limit_cpt_list(self, **kw):  return self._call("limit_cpt_list", kw)
    def rt_k(self, **kw):            return self._call("rt_k", kw)
    def pro_bar(self, **kw):         return self._call("pro_bar", kw)


@st.cache_resource(show_spinner=False)
def _init_tushare_cached(token):
    """进程级缓存 Tushare 客户端与探测结果，避免每次 rerun 重复发 HTTP 探测请求"""
    if not token:
        return None, False

    # 方案A（优先）：纯 HTTP 直连。实测云端 SDK 常因 import/初始化异常
    # 导致 TUSHARE_AVAILABLE 一直为 False，而 REST API 本身稳定可用。
    try:
        client = TushareHttpClient(token)
        # 启动探测加短超时，避免 Tushare 偶发慢响应把首页拖到 30 秒以上
        probe = client._call(
            "daily", {"ts_code": "600519.SH", "fields": "ts_code,trade_date,close"},
            timeout=(3, 8),
        )
        if probe is not None and not probe.empty:
            print("✅ Tushare HTTP 直连初始化成功")
            return client, True
        print("⚠️ HTTP 直连探测无数据，尝试官方SDK")
    except Exception as e:
        print(f"⚠️ HTTP 直连初始化异常({e})，尝试官方SDK")

    # 方案B（降级）：官方 SDK
    try:
        import tushare as ts
        ts.set_token(token)
        client = ts.pro_api()
        print("✅ Tushare 官方SDK 初始化成功")
        return client, True
    except Exception as e:
        print(f"❌ Tushare 初始化全部失败: {e}")
        return None, False


def init_tushare():
    """初始化Tushare连接（HTTP 直连优先，进程级缓存，每次 rerun 不再重复探测）"""
    global TUSHARE_AVAILABLE, TUSHARE_PRO
    TUSHARE_PRO, TUSHARE_AVAILABLE = _init_tushare_cached(TUSHARE_TOKEN)


# ==================== 股票名称缓存（从Supabase读取） ====================

def sync_stock_basic_to_db():
    """
    从Tushare同步股票列表到Supabase
    只在管理员手动点击按钮时调用，APP启动时不调用
    返回: (success, count, message)
    """
    if not TUSHARE_AVAILABLE:
        return False, 0, "Tushare不可用，请检查配置"
    
    try:
        # 获取股票列表（包含名称）
        df = TUSHARE_PRO.stock_basic(exchange='', list_status='L', fields='ts_code,name')
        
        if df is None or df.empty:
            return False, 0, "获取股票列表失败"
        
        records = []
        for _, row in df.iterrows():
            records.append({
                "ts_code": row['ts_code'],
                "name": row['name'],
                "updated_at": datetime.now().isoformat()
            })
        
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/stock_basic_cache"
        
        # 先清空旧数据
        requests.delete(url, headers=headers)
        
        # 批量插入新数据
        inserted = 0
        for record in records:
            response = requests.post(url, headers=headers, json=record)
            if response.status_code in [200, 201]:
                inserted += 1
        
        print(f"✅ 成功同步 {inserted} 只股票到数据库")
        return True, inserted, f"成功同步 {inserted} 只股票"
        
    except Exception as e:
        print(f"同步股票列表失败: {e}")
        return False, 0, f"同步失败: {str(e)}"


def load_stock_name_cache() -> Dict[str, str]:
    """
    从Supabase加载股票名称缓存
    只从数据库读取，永不调用Tushare（避免频率超限）
    """
    global STOCK_NAME_CACHE
    
    if STOCK_NAME_CACHE:
        return STOCK_NAME_CACHE
    
    try:
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/stock_basic_cache"
        response = requests.get(url, headers=headers, timeout=(3, 8))
        
        if response.status_code == 200 and response.json():
            data = response.json()
            for row in data:
                STOCK_NAME_CACHE[row['ts_code']] = row['name']
            print(f"✅ 从数据库加载股票名称缓存成功，共{len(STOCK_NAME_CACHE)}只")
        else:
            print(f"⚠️ 数据库股票缓存为空，请管理员在后台同步")
        
        return STOCK_NAME_CACHE
        
    except Exception as e:
        print(f"从数据库读取缓存失败: {e}")
        return {}


def init_stock_cache_on_startup():
    """APP启动时加载股票名称缓存"""
    if not st.session_state.get("stock_cache_loaded", False):
        load_stock_name_cache()
        st.session_state.stock_cache_loaded = True


def get_stock_name_from_tushare(ts_code: str) -> str:
    """根据股票代码获取名称（支持按需缓存）"""
    global STOCK_NAME_CACHE

    # 1. 先从内存缓存里找（最快）
    if STOCK_NAME_CACHE and ts_code in STOCK_NAME_CACHE:
        return STOCK_NAME_CACHE[ts_code]

    # 港美股：走东财公开行情，不经 Tushare
    if mp.market_of_code(ts_code) != "A股":
        q = mdata.em_quote_one(ts_code)
        if q.get("name"):
            STOCK_NAME_CACHE[ts_code] = q["name"]
            return q["name"]
        return str(ts_code).split(".")[0]

    # 2. 内存里没有，就去数据库里找
    try:
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/stock_basic_cache?ts_code=eq.{ts_code}&select=name"
        response = requests.get(url, headers=headers, timeout=(3, 8))
        
        if response.status_code == 200 and response.json():
            name = response.json()[0]['name']
            STOCK_NAME_CACHE[ts_code] = name
            return name
    except Exception as e:
        print(f"从数据库读取缓存失败: {e}")

    # 3. 如果哪里都没有，就去Tushare查询这一只股票的信息
    if not TUSHARE_AVAILABLE:
        return ts_code.split('.')[0]

    try:
        df = TUSHARE_PRO.stock_basic(ts_code=ts_code, fields='ts_code,name')
        if df is not None and not df.empty:
            stock_name = df.iloc[0]['name']
            _save_stock_name_to_db(ts_code, stock_name)
            STOCK_NAME_CACHE[ts_code] = stock_name
            return stock_name
        else:
            return ts_code.split('.')[0]
    except Exception as e:
        print(f"从Tushare查询股票名称失败 {ts_code}: {e}")
        return ts_code.split('.')[0]

def _save_stock_name_to_db(ts_code: str, name: str):
    """内部函数：将查询到的股票名称存入数据库"""
    try:
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        data = {
            "ts_code": ts_code,
            "name": name,
            "updated_at": datetime.now().isoformat()
        }
        url = f"{SUPABASE_URL}/rest/v1/stock_basic_cache"
        response = requests.post(url, headers=headers, json=data)
        if response.status_code not in [200, 201]:
            print(f"保存股票名称失败: {response.text}")
    except Exception as e:
        print(f"保存股票名称到数据库失败: {e}")


# ==================== 板块缓存（从Supabase读取 + Tushare同步） ====================

def sync_hot_sectors_to_db() -> Tuple[bool, str]:
    """
    从Tushare同步热点板块到Supabase（需要2000+积分）
    使用 limit_cpt_list 接口获取涨停板块排名
    返回: (success, message)
    """
    if not TUSHARE_AVAILABLE:
        return False, "Tushare不可用"
    
    if TUSHARE_INTEGRAL < 2000:
        return False, f"积分不足（当前{TUSHARE_INTEGRAL}分，需要2000分）"
    
    try:
        trade_date = get_beijing_trade_date()
        df = TUSHARE_PRO.limit_cpt_list(trade_date=trade_date)
        
        if df is None or df.empty:
            return False, "获取涨停板块排名失败"
        
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/sector_cache"
        
        # 清空旧数据
        requests.delete(url, headers=headers)
        
        inserted = 0
        for _, row in df.iterrows():
            sector_name = row.get('name', '')
            if not sector_name:
                continue
            
            # 计算热度分数（基于涨停家数）
            limit_count = row.get('limit_count', 0)
            hot_score = min(100, 50 + limit_count * 5)
            
            record = {
                "sector_name": sector_name,
                "hot_score": hot_score,
                "source": "tushare",
                "updated_at": datetime.now().isoformat()
            }
            
            response = requests.post(url, headers=headers, json=record)
            if response.status_code in [200, 201]:
                inserted += 1
        
        print(f"✅ 成功同步 {inserted} 个热点板块到数据库")
        return True, f"成功同步 {inserted} 个热点板块"
        
    except Exception as e:
        print(f"同步热点板块失败: {e}")
        return False, f"同步失败: {str(e)}"


def refresh_sector_cache():
    """
    刷新板块缓存（每日自动或用户手动）
    如果Tushare失败，降级使用预置板块
    """
    success, msg = sync_hot_sectors_to_db()
    if not success:
        print(f"热点板块同步失败，使用预置板块: {msg}")
        # 降级：将预置板块写入缓存
        save_default_sectors_to_cache()
    return success


def save_default_sectors_to_cache():
    """将预置板块保存到缓存（降级方案）"""
    try:
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/sector_cache"
        
        requests.delete(url, headers=headers)
        
        for sector_name, sector_info in HOT_SECTORS.items():
            record = {
                "sector_name": sector_name,
                "stock_codes": sector_info["stocks"],
                "source": "default",
                "updated_at": datetime.now().isoformat()
            }
            requests.post(url, headers=headers, json=record)
        
        print("✅ 预置板块已保存到缓存")
    except Exception as e:
        print(f"保存预置板块失败: {e}")


def load_sector_cache() -> List[Dict]:
    """
    从Supabase加载板块缓存
    返回板块列表
    """
    try:
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/sector_cache"
        response = requests.get(url, headers=headers, timeout=(3, 8))
        
        if response.status_code == 200 and response.json():
            return response.json()
        return []
    except Exception as e:
        print(f"加载板块缓存失败: {e}")
        return []


def init_sector_cache_on_startup():
    """APP启动时加载板块缓存"""
    if not st.session_state.get("sector_cache_loaded", False):
        sectors = load_sector_cache()
        if not sectors:
            # 缓存为空，尝试同步
            refresh_sector_cache()
        st.session_state.sector_cache_loaded = True

def get_sector_members_from_cache(sector_name: str, limit: int = 10) -> List[Dict]:
    """从 sector_cache 表读取板块成分股"""
    try:
        headers = get_supabase_headers(use_secret=False)
        import urllib.parse
        encoded_name = urllib.parse.quote(sector_name)
        url = f"{SUPABASE_URL}/rest/v1/sector_cache?sector_name=eq.{encoded_name}"
        response = requests.get(url, headers=headers)
        
        if response.status_code == 200 and response.json():
            sector_data = response.json()[0]
            stock_codes = sector_data.get('stock_codes', [])
            stock_names = sector_data.get('stock_names', [])
            
            members = []
            for i, code in enumerate(stock_codes[:limit]):
                name = stock_names[i] if i < len(stock_names) else code
                members.append({
                    "stock_code": code,
                    "stock_name": name,
                    "rank": i + 1
                })
            return members
        return []
    except Exception as e:
        print(f"读取成分股缓存失败: {e}")
        return []
# ========================================
def get_sector_members_fallback(sector_name: str, limit: int = 10) -> List[Dict]:
    """
    备用方案：从 HOT_SECTORS 预置板块读取成分股
    当数据库缓存为空时使用
    """
    if sector_name in HOT_SECTORS:
        sector_info = HOT_SECTORS[sector_name]
        members = []
        stocks = sector_info.get("stocks", [])
        names = sector_info.get("names", [])
        for i, code in enumerate(stocks[:limit]):
            name = names[i] if i < len(names) else code
            members.append({
                "stock_code": code,
                "stock_name": name
            })
        return members
    return []
#==============
def sync_sector_members_to_cache() -> Tuple[bool, str]:
    """同步预置板块到 sector_members_cache 表（一行一只股票）"""
    try:
        print("🔄 开始同步预置板块成分股到缓存...")
        
        headers = get_supabase_headers(use_secret=True)
        url = f"{SUPABASE_URL}/rest/v1/sector_members_cache"
        
        # 清空旧数据
        requests.delete(url, headers=headers)
        
        member_count = 0
        
        for sector_name, sector_info in HOT_SECTORS.items():
            stocks = sector_info.get("stocks", [])
            names = sector_info.get("names", [])
            
            for rank, (code, name) in enumerate(zip(stocks, names)):
                data = {
                    "sector_name": sector_name,
                    "stock_code": code,
                    "stock_name": name,
                    "rank": rank + 1,
                    "updated_at": datetime.now().isoformat()
                }
                resp = requests.post(url, headers=headers, json=data)
                if resp.status_code in [200, 201]:
                    member_count += 1
            
            print(f"✅ 板块 {sector_name}: {len(stocks)} 只股票已缓存")
        
        return True, f"同步成功: {len(HOT_SECTORS)} 个板块, {member_count} 个成分股"
        
    except Exception as e:
        print(f"同步失败: {e}")
        return False, f"同步失败: {str(e)}"

# ==================== 掘金初始化 ====================
def init_gm():
    """初始化掘金连接"""
    global GM_AVAILABLE
    
    if not GM_TOKEN:
        print("❌ 掘金Token未配置")
        return
    
    try:
        from gm.api import set_token
        set_token(GM_TOKEN)
        GM_AVAILABLE = True
        print("✅ 掘金初始化成功")
    except ImportError:
        print("❌ 掘金SDK未安装，请运行: pip install gm")
    except Exception as e:
        print(f"❌ 掘金初始化失败: {e}")


# ==================== 板块表现获取（支持缓存） ====================

@st.cache_data(ttl=7200)
def get_cached_sector_performance():
    """缓存板块表现数据（领涨股显示名称）"""
    # 先从缓存表获取板块列表
    sectors = load_sector_cache()

    if not sectors:
        # 降级使用预置板块
        data = []
        for sector_name, sector_info in HOT_SECTORS.items():
            data.append({
                "板块": sector_name,
                "涨跌幅": 0,
                "领涨股": sector_info["names"][0] if sector_info["names"] else ""
            })
        return pd.DataFrame(data)

    data = []
    for sector in sectors:
        sector_name = sector.get("sector_name", "")
        stock_codes = sector.get("stock_codes", [])

        if not stock_codes:
            data.append({
                "板块": sector_name,
                "涨跌幅": 0,
                "领涨股": ""
            })
            continue

        try:
            performances = []
            leader_code = ""
            leader_name = ""
            leader_change = -100

            for ts_code in stock_codes[:5]:  # 只取前5只成分股
                df = get_stock_daily(ts_code, days=5)
                if not df.empty and len(df) >= 2:
                    latest_close = df['close'].iloc[-1]
                    prev_close = df['close'].iloc[-2]
                    change_pct = (latest_close - prev_close) / prev_close * 100
                    performances.append(change_pct)

                    if change_pct > leader_change:
                        leader_change = change_pct
                        leader_code = ts_code
                        # 🔧 关键修复：获取股票名称
                        leader_name = get_stock_name_from_tushare(ts_code)

            if performances:
                avg_change = np.mean(performances)
            else:
                avg_change = 0

            data.append({
                "板块": sector_name,
                "涨跌幅": round(avg_change, 2),
                # 🔧 优先显示名称，如果没有名称则显示代码
                "领涨股": leader_name if leader_name else leader_code
            })
        except Exception as e:
            data.append({
                "板块": sector_name,
                "涨跌幅": 0,
                "领涨股": ""
            })

    return pd.DataFrame(data)


# 执行初始化
init_tushare()
init_gm()


def probe_data_status() -> dict:
    """
    探测"数据是否真的可用"，与仅仅 import 成功的 TUSHARE_AVAILABLE 区分开。
    结果缓存在 session_state，每天/每次会话只探测一次，避免拖慢页面。
    返回: {"tushare": bool, "realtime": bool, "gm": bool, "detail": str}
    """
    cached = st.session_state.get("_data_status_probe")
    if cached:
        return cached

    result = {"tushare": False, "realtime": False, "gm": False, "detail": ""}

    # 1) Tushare 数据接口：用一次轻量日线请求确认能真正取到数据
    # 修复：原先用 get_beijing_trade_date(1)（自然日"昨天"），周末/节假日必然非交易日，
    # 导致接口返回空而误报 ❌。改为从今天起往前找最近交易日（最多回溯5天）。
    if TUSHARE_AVAILABLE and TUSHARE_PRO is not None:
        try:
            d = get_beijing_trade_date()
            for _ in range(5):
                d = get_previous_trade_date(d)
                probe = TUSHARE_PRO.daily(ts_code="600519.SH", trade_date=d,
                                          fields="ts_code,trade_date,close")
                if probe is not None and not probe.empty:
                    result["tushare"] = True
                    result["detail"] = f"数据截至 {d}"
                    break
            else:
                result["tushare"] = False
        except Exception:
            result["tushare"] = False
        # 2) 实时行情接口 rt_k（盘中快照）
        try:
            rt = get_realtime_quotes(["600519.SH"], cache_seconds=300)
            result["realtime"] = not rt.empty
        except Exception:
            result["realtime"] = False

    # 3) 掘金：SDK 可导入且 Token 已配置才算可用（不做真实下单探测）
    result["gm"] = bool(GM_AVAILABLE and GM_TOKEN)

    st.session_state["_data_status_probe"] = result
    return result


# ==================== AkShare 龙头股数据获取 ====================

# ==================== Tushare 板块数据获取（替代 AkShare） ====================

def get_concept_stocks_tushare(concept_name: str) -> List[Dict]:
    """
    使用 Tushare concept_detail 获取概念板块成分股
    2000积分即可使用
    """
    if not TUSHARE_AVAILABLE:
        return []
    
    try:
        # 1. 先获取概念板块的id
        concept_df = TUSHARE_PRO.concept()
        if concept_df is None or concept_df.empty:
            return []
        
        # 查找板块id
        concept_row = concept_df[concept_df['name'] == concept_name]
        if concept_row.empty:
            return []
        
        concept_id = concept_row.iloc[0]['code']
        
        # 2. 获取板块成分股
        df = TUSHARE_PRO.concept_detail(id=concept_id)
        
        if df is not None and not df.empty:
            result = []
            for _, row in df.iterrows():
                ts_code = row.get('ts_code', '')
                name = row.get('name', '')
                if ts_code:
                    result.append({
                        "code": ts_code,
                        "name": name,
                        "board_name": concept_name
                    })
            
            # 按代码排序（Tushare 没有直接提供涨跌幅，先返回原序）
            for i, stock in enumerate(result):
                stock['rank'] = i + 1
            
            return result
        return []
    except Exception as e:
        print(f"Tushare 获取板块成分失败 {concept_name}: {e}")
        return []

#-----
def get_hot_concepts_tushare(limit: int = 10) -> List[Dict]:
    """获取热门概念板块列表（只返回在 concept 中存在的板块）"""
    if not TUSHARE_AVAILABLE:
        return []
    
    try:
        # 获取概念板块列表
        concept_df = TUSHARE_PRO.concept()
        if concept_df is None or concept_df.empty:
            return []
        
        # 获取涨跌幅数据（需要另外获取）
        # 简化版：直接使用 concept 的板块名称，涨跌幅需要单独获取
        hot_concepts = []
        for _, row in concept_df.iterrows():
            concept_name = row.get('name', '')
            concept_code = row.get('code', '')
            
            # 可以在这里调用 dc_index 获取涨跌幅
            hot_concepts.append({
                "name": concept_name,
                "code": concept_code,
                "pct_chg": 0,  # 需要单独获取
                "hot_score": 50
            })
        
        return hot_concepts[:limit]
        
    except Exception as e:
        print(f"获取热门板块失败: {e}")
        return []


def get_leader_rank_in_concept(stock_code: str, concept_name: str) -> int:
    """获取股票在指定概念板块中的龙头排名"""
    try:
        members = get_concept_stocks_tushare(concept_name)
        for member in members:
            if member['code'] == stock_code:
                return member.get('rank', 0)
        return 0
    except Exception as e:
        print(f"获取龙头排名失败: {e}")
        return 0
# ==================== Tushare 板块数据获取 ====================

def get_tushare_concept_list() -> List[Dict]:
    """获取Tushare概念板块列表"""
    if not TUSHARE_AVAILABLE:
        return []
    
    try:
        df = TUSHARE_PRO.concept()
        if df is not None and not df.empty:
            return df.to_dict('records')
        return []
    except Exception as e:
        print(f"获取概念板块列表失败: {e}")
        return []


def get_tushare_concept_daily(concept_code: str, days: int = 5) -> pd.DataFrame:
    """获取概念板块日线行情"""
    if not TUSHARE_AVAILABLE:
        return pd.DataFrame()
    
    try:
        end_date = get_beijing_trade_date()
        start_date = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
        df = TUSHARE_PRO.concept_daily(concept_code=concept_code, start_date=start_date, end_date=end_date)
        if df is not None and not df.empty:
            return df.sort_values('trade_date')
        return pd.DataFrame()
    except Exception as e:
        print(f"获取板块行情失败 {concept_code}: {e}")
        return pd.DataFrame()


def get_tushare_concept_members(concept_code: str) -> List[str]:
    """获取概念板块成分股"""
    if not TUSHARE_AVAILABLE:
        return []
    
    try:
        df = TUSHARE_PRO.concept_member(concept_code=concept_code)
        if df is not None and not df.empty:
            return df['ts_code'].tolist()
        return []
    except Exception as e:
        print(f"获取板块成分失败: {e}")
        return []
# ==================== 用户热点板块管理 ====================

def get_system_hot_sectors_from_tushare(limit: int = 10) -> List[Dict]:
    """
    从 Tushare dc_index 接口获取系统热度板块（基于昨日涨跌幅）
    会话级缓存：登录后只拉一次，失败保留旧数据，避免每次 rerun 重复请求。
    返回: [{"name": "板块名称", "code": "板块代码", "pct_chg": 涨跌幅, "hot_score": 热度分, "leading_stock": 领涨股代码, "leading_name": 领涨股名称}, ...]
    """
    ck = f"sys_hot_{limit}"
    hit = _get_session_cache(ck)
    if hit is not None:
        return list(hit)
    res = _get_system_hot_sectors_uncached(limit)
    _set_session_cache(ck, res)
    return res


def _get_system_hot_sectors_uncached(limit: int = 10) -> List[Dict]:
    """获取系统热度板块（实际请求）"""
    if not TUSHARE_AVAILABLE:
        print("Tushare 不可用，无法获取系统热度板块")
        return []
    
    try:
        # 修复：原先用 concept() 接口做名称过滤，但该接口在无权限账户上返回
        # 40101「请指定正确的接口名」，导致整批返回空。改为复用真热点引擎的
        # 伪概念黑名单过滤（_is_pseudo_concept），不依赖额外接口权限。
        # 同时从最近交易日往前找最近有数据的日期，避免当天未入库返回空。
        dates = _get_recent_trade_dates(30)
        df_hot = None
        trade_date = None
        for dt in reversed(dates):
            try:
                candidate = TUSHARE_PRO.dc_index(trade_date=dt, idx_type='概念板块')
            except Exception:
                candidate = None
            if candidate is not None and not candidate.empty:
                df_hot = candidate
                trade_date = dt
                break
        if df_hot is None or df_hot.empty:
            # 交易日列表抓取失败时，退回按自然日往前试
            d = get_beijing_trade_date()
            for _ in range(5):
                d = get_previous_trade_date(d)
                candidate = TUSHARE_PRO.dc_index(trade_date=d, idx_type='概念板块')
                if candidate is not None and not candidate.empty:
                    df_hot = candidate
                    trade_date = d
                    break
        if df_hot is None or df_hot.empty:
            return []
        
        hot_sectors = []
        for _, row in df_hot.iterrows():
            hot_name = str(row.get('name', ''))
            # 剔除伪概念（昨日涨停/权重股/最近多板等技术标签），保证是真实行业题材
            if _is_pseudo_concept(hot_name):
                continue
            pct_chg = row.get('pct_change', 0)
            leading_code = row.get('leading_code', '')
            hot_score = min(100, max(0, 50 + pct_chg * 5))
            leading_name = ""
            if leading_code:
                leading_name = get_stock_name_from_tushare(leading_code)
            hot_sectors.append({
                "name": hot_name,
                "code": row.get('ts_code', row.get('code', '')),
                "pct_chg": round(pct_chg, 2),
                "hot_score": round(hot_score, 2),
                "leading_stock": leading_code,
                "leading_name": leading_name
            })
        
        hot_sectors.sort(key=lambda x: x.get('pct_chg', 0), reverse=True)
        return hot_sectors[:limit]
        
    except Exception as e:
        print(f"获取系统热度板块失败: {e}")
        import traceback
        traceback.print_exc()
        return []
#——-------------

# ==================== 真热点引擎：伪概念过滤 + 多周期共振 ====================
# 伪概念黑名单：这些是"技术状态标签/宽基成分"，不是可交易的行业题材，
# 会污染热度排名（例如"昨日涨停""权重股"天天在榜首）。主流量化做法第一步就是剔除它们。
PSEUDO_CONCEPT_BLACKLIST = [
    "昨日", "连板", "首板", "打二", "涨停", "跌停", "多板", "最近",
    "价值股", "权重股", "红利股", "融资融券", "机构重仓", "社保重仓", "基金重仓",
    "QFII", "预盈预增", "ST股", "创业板", "科创板", "次新股", "送转", "高送转",
    "破净股", "低价股", "高价股", "超级品牌", "AH股", "AB股", "回购", "增持",
    "减持", "举牌", "股权激励", "沪深300", "上证180", "深证100", "中证500",
    "MSCI", "富时", "标普", "茅指数", "宁组合", "成分股", "转融券", "注册制"
]

# 多周期采样点：相对最新交易日的回溯交易日偏移（约1周/1月/半年）
PERIOD_OFFSETS = {"short": 5, "mid": 22, "long": 120}


def _is_pseudo_concept(name: str) -> bool:
    """判断是否为伪概念（技术标签/宽基成分），应排除出真热点排名"""
    if not name:
        return True
    return any(kw in str(name) for kw in PSEUDO_CONCEPT_BLACKLIST)


def _get_recent_trade_dates(n: int = 130) -> List[str]:
    """获取最近 n 个交易日（升序），失败返回空列表（会话级缓存，交易日日历当天不变）"""
    ck = f"trade_dates_{n}"
    hit = _get_session_cache(ck, ttl=86400)
    if hit is not None:
        return list(hit)
    dates = _get_recent_trade_dates_uncached(n)
    _set_session_cache(ck, dates)
    return dates


def _get_recent_trade_dates_uncached(n: int = 130) -> List[str]:
    """获取最近 n 个交易日（实际请求）"""
    if not TUSHARE_AVAILABLE or TUSHARE_PRO is None:
        return []
    try:
        end = get_beijing_trade_date()
        start = (get_beijing_time() - timedelta(days=200)).strftime('%Y%m%d')
        df = TUSHARE_PRO.trade_cal(exchange='SSE', start_date=start, end_date=end, is_open='1',
                                   fields='cal_date')
        if df is None or df.empty:
            return []
        return sorted(df['cal_date'].astype(str).tolist())
    except Exception:
        return []


def get_true_hot_sectors(limit: int = 10) -> List[Dict]:
    """
    真热点板块 TOP N（多周期共振法）。
    逻辑（经实测验证，符合主流"持续性"理论）：
      1) 剔除伪概念（昨日涨停/权重股/宽基成分等）
      2) 取 4 个采样交易日：最新T、约1周前、约1月前、约半年前
      3) 每个板块在各周期算"分位排名"，短/中/长共振 = 真热点
      4) 真热度 = 日30% + 周35% + 月35%；resonance=四个周期均进前50%的个数
    返回字段含 short/mid/long 各自热度分与共振数，供UI分栏展示。
    会话级缓存：多周期计算较重，登录后只算一次，失败保留旧数据。
    """
    ck = f"true_hot_{limit}"
    hit = _get_session_cache(ck)
    if hit is not None:
        return list(hit)
    res = _get_true_hot_sectors_uncached(limit)
    _set_session_cache(ck, res)
    return res


def _get_true_hot_sectors_uncached(limit: int = 10) -> List[Dict]:
    """真热点板块 TOP N（实际计算）"""
    empty = []
    if not TUSHARE_AVAILABLE or TUSHARE_PRO is None:
        return empty

    dates = _get_recent_trade_dates(130)
    # 需至少覆盖半年采样点；不足则退化为用可用日期
    if len(dates) < 6:
        return empty

    def fetch_snapshot(dt):
        try:
            df = TUSHARE_PRO.dc_index(trade_date=dt, idx_type='概念板块',
                                      fields='ts_code,name,pct_change,total_mv,turnover_rate,up_num,down_num,leading,leading_code')
            if df is None or df.empty:
                return {}
            return {row['ts_code']: row for _, row in df.iterrows()}
        except Exception:
            return {}

    # 修复：当天（尤其盘中/盘后未入库时）dc_index 常查不到数据，
    # 原先固定取 dates[-1]=今天导致整批返回空。改为从最近交易日往前找
    # 最近一个真正有数据的交易日作为基准 T，再据此回溯各周期采样点。
    t_idx = None
    cur = {}
    for i in range(len(dates) - 1, max(-1, len(dates) - 8), -1):
        snap = fetch_snapshot(dates[i])
        if snap:
            t_idx = i
            cur = snap
            break
    if t_idx is None or not cur:
        return empty
    t_day = dates[t_idx]

    def pick(offset):
        idx = t_idx - offset
        return dates[max(0, idx)]

    w_day = pick(PERIOD_OFFSETS["short"])
    m_day = pick(PERIOD_OFFSETS["mid"])
    h_day = pick(PERIOD_OFFSETS["long"])
    sample_dates = [t_day, w_day, m_day, h_day]

    snaps = [cur] + [fetch_snapshot(dt) for dt in sample_dates[1:]]

    def fnum(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def day_score(row):
        pct = fnum(row.get('pct_change'))
        up = fnum(row.get('up_num'))
        down = fnum(row.get('down_num'))
        breadth = up / (up + down) if (up + down) > 0 else 0.5
        heat = min(100, max(0, 50 + pct * 5))
        return heat * 0.6 + breadth * 100 * 0.4

    def cum_pct(code, snap_list):
        total = 0.0
        for s in snap_list:
            row = s.get(code)
            if row is not None:
                total += fnum(row.get('pct_change'))
        return total

    rows = []
    for code, row in cur.items():
        name = str(row.get('name', ''))
        if _is_pseudo_concept(name):
            continue
        rows.append({
            "code": code, "name": name,
            "d": day_score(row),
            "w": cum_pct(code, [snaps[1], snaps[0]]),          # 近1周累计涨幅
            "m": cum_pct(code, [snaps[2], snaps[1], snaps[0]]),  # 近1月
            "h": cum_pct(code, snaps),                          # 近半年
            "pct_chg": fnum(row.get('pct_change')),
            "turnover_rate": fnum(row.get('turnover_rate')),
            "leading_name": str(row.get('leading', '') or ''),
            "leading_code": str(row.get('leading_code', '') or ''),
            "total_mv": fnum(row.get('total_mv')),
        })

    if not rows:
        return empty

    def rank_pct(key):
        ordered = sorted(rows, key=lambda x: x[key], reverse=True)
        n = len(ordered)
        return {r['code']: (n - i) / n * 100 for i, r in enumerate(ordered)}

    r_d, r_w, r_m, r_h = rank_pct('d'), rank_pct('w'), rank_pct('m'), rank_pct('h')
    for r in rows:
        r['s_day'] = r_d[r['code']]
        r['s_week'] = r_w[r['code']]
        r['s_month'] = r_m[r['code']]
        r['s_half'] = r_h[r['code']]
        r['true_heat'] = r['s_day'] * 0.30 + r['s_week'] * 0.35 + r['s_month'] * 0.35
        r['resonance'] = sum(1 for k in ('s_day', 's_week', 's_month', 's_half') if r[k] >= 50)
        r['trade_date'] = t_day

    rows.sort(key=lambda x: x['true_heat'], reverse=True)
    return rows[:limit]


def get_eastmoney_concept_list() -> List[Dict]:
    """
    获取东方财富概念板块列表（用于下拉菜单）
    返回: [{"name": "CPO概念", "code": "BK1128.DC"}, ...]
    """
    if not TUSHARE_AVAILABLE:
        return []
    
    try:
        # 获取上一个交易日日期
        today = get_beijing_trade_date()
        trade_date = get_previous_trade_date(today)
        
        # 从 dc_index 获取东方财富概念板块列表
        df = TUSHARE_PRO.dc_index(trade_date=trade_date, idx_type='概念板块')
        
        if df is None or df.empty:
            print("获取东方财富板块列表失败")
            return []
        
        result = []
        for _, row in df.iterrows():
            result.append({
                "name": row.get('name', ''),
                "code": row.get('ts_code', '')
            })
        
        print(f"✅ 获取到 {len(result)} 个东方财富板块")
        return result
        
    except Exception as e:
        print(f"获取东方财富板块列表失败: {e}")
        return []
#--------------------
def get_previous_trade_date(date_str: str) -> str:
    """
    获取上一个交易日（简单处理：如果是周一则返回上周五，否则返回昨天）
    实际使用建议调用 Tushare trade_cal 接口
    """
    from datetime import datetime, timedelta
    
    dt = datetime.strptime(date_str, "%Y%m%d")
    weekday = dt.weekday()
    
    if weekday == 0:  # 周一
        prev_dt = dt - timedelta(days=3)
    elif weekday == 6:  # 周日
        prev_dt = dt - timedelta(days=2)
    else:
        prev_dt = dt - timedelta(days=1)
    
    return prev_dt.strftime("%Y%m%d")

#-----
def get_user_preset_sectors_from_db(user_id: str, access_token: str = None) -> List[Dict]:
    """
    从数据库获取用户预设的板块（最多10个）
    返回: [{"sector_name": "光模块/CPO", "sector_code": "...", ...}, ...]
    """
    print(f"🔍 DEBUG: get_user_preset_sectors_from_db, user_id={user_id}")
    
    if not user_id or user_id == "admin":
        print(f"⚠️ 无效用户: {user_id}")
        return []
    
    try:
        # 直接使用 SUPABASE_SECRET_KEY 构建 headers，不依赖 get_supabase_headers
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/user_preset_sectors?user_id=eq.{user_id}&order=added_at.asc&limit=10"
        response = requests.get(url, headers=headers)
        
        if response.status_code == 200:
            result = response.json()
            print(f"📊 返回 {len(result)} 个预设板块")
            for item in result:
                print(f"   - {item.get('sector_name')}")
            return result
        else:
            print(f"❌ HTTP {response.status_code}: {response.text}")
            return []
    except Exception as e:
        print(f"❌ 获取用户预设板块失败: {e}")
        return []

#-----
def add_user_preset_sector(user_id: str, sector_name: str, sector_code: str = "", access_token: str = None) -> Tuple[bool, str]:
    """
    添加用户预设板块
    添加时自动从 Tushare 获取板块成分股并保存
    """
    if not user_id or user_id == "admin":
        return False, "无效用户"
    
    # 检查是否已满10个
    existing = get_user_preset_sectors_from_db(user_id, access_token)
    if len(existing) >= 10:
        return False, "预设板块已达上限（10个），请先删除一些"
    
    # 检查是否已存在
    for s in existing:
        if s.get('sector_name') == sector_name:
            return False, f"板块 {sector_name} 已在预设列表中"
    
    try:
        # 1. 先保存板块到预设表
        headers = get_supabase_headers(use_secret=True)
        data = {
            "user_id": user_id,
            "sector_name": sector_name,
            "sector_code": sector_code,
            "added_at": datetime.now().isoformat()
        }
        url = f"{SUPABASE_URL}/rest/v1/user_preset_sectors"
        response = requests.post(url, headers=headers, json=data)
        
        if response.status_code not in [200, 201]:
            return False, f"添加预设板块失败: {response.text}"
        
        # 2. 自动获取板块成分股
        print(f"🔄 正在获取板块 {sector_name} 的成分股...")
        stocks = fetch_sector_stocks_from_tushare(sector_name)
        
        if stocks:
            # 保存成分股到数据库
            save_sector_stocks_to_db(user_id, sector_name, stocks, access_token)
            print(f"✅ 已获取并保存板块 {sector_name} 的 {len(stocks)} 只成分股")
        else:
            # 如果没有获取到成分股，尝试从 HOT_SECTORS 获取
            if sector_name in HOT_SECTORS:
                sector_info = HOT_SECTORS[sector_name]
                fallback_stocks = []
                for i, code in enumerate(sector_info.get("stocks", [])):
                    name = sector_info.get("names", [])[i] if i < len(sector_info.get("names", [])) else code
                    fallback_stocks.append({
                        "stock_code": code,
                        "stock_name": name
                    })
                if fallback_stocks:
                    save_sector_stocks_to_db(user_id, sector_name, fallback_stocks, access_token)
                    print(f"⚠️ 使用预置数据保存板块 {sector_name} 的 {len(fallback_stocks)} 只成分股")
                else:
                    print(f"⚠️ 无法获取板块 {sector_name} 的成分股，龙头股将无法计算")
            else:
                print(f"⚠️ 无法获取板块 {sector_name} 的成分股，龙头股将无法计算")
        
        # 3. 添加成功后，重新合并热点板块
        merge_and_save_user_hot_sectors(user_id, access_token)
        
        return True, f"成功添加预设板块 {sector_name}"
        
    except Exception as e:
        print(f"添加预设板块失败: {e}")
        return False, f"添加失败: {str(e)}"


def delete_user_preset_sector(user_id: str, sector_name: str, access_token: str = None) -> Tuple[bool, str]:
    """
    删除用户预设板块
    同时删除该板块对应的成分股数据
    """
    try:
        headers = get_supabase_headers(use_secret=True)
        encoded = encode_supabase_eq(sector_name)
        
        # 1. 删除预设板块记录
        url = f"{SUPABASE_URL}/rest/v1/user_preset_sectors?user_id=eq.{user_id}&sector_name=eq.{encoded}"
        response = requests.delete(url, headers=headers)
        
        if response.status_code not in [200, 204]:
            return False, f"删除预设板块失败: {response.text}"
        
        # 2. 删除该板块的成分股数据
        stocks_url = f"{SUPABASE_URL}/rest/v1/user_sector_stocks?user_id=eq.{user_id}&sector_name=eq.{encoded}"
        requests.delete(stocks_url, headers=headers)
        
        # 3. 删除该板块的龙头股缓存
        cache_url = f"{SUPABASE_URL}/rest/v1/user_leader_stocks_cache?user_id=eq.{user_id}&sector_name=eq.{encoded}"
        requests.delete(cache_url, headers=headers)
        
        # 4. 重新合并热点板块（更新 user_hot_sectors 表）
        merge_and_save_user_hot_sectors(user_id, access_token)
        
        print(f"✅ 已删除板块 {sector_name} 及其成分股、龙头股缓存")
        return True, f"已删除预设板块 {sector_name}"
        
    except Exception as e:
        print(f"删除预设板块失败: {e}")
        return False, f"删除失败: {str(e)}"

#------
def merge_and_save_user_hot_sectors(user_id: str, access_token: str = None) -> Tuple[bool, str]:
    """
    合并用户预设板块 + 系统热度TOP10，保存到 user_hot_sectors 表
    所有板块都标记为 system 源，供 Tab2 读取
    如果预设板块不在系统热度中，单独查询东方财富获取数据
    """
    if not user_id:
        return False, "无效用户"
    
    if user_id == "admin":
        print("管理员模式下跳过热点板块同步")
        return True, "管理员模式无需同步"
    
    try:
        # 1. 获取用户预设板块
        preset_sectors = get_user_preset_sectors_from_db(user_id, access_token)
        preset_sectors = preset_sectors[:10]
        print(f"用户预设板块: {len(preset_sectors)} 个")
        
        # 2. 获取系统热度TOP30（扩大范围，确保覆盖更多板块）
        system_hot_sectors = get_system_hot_sectors_from_tushare(limit=30)
        print(f"系统热度板块: {len(system_hot_sectors)} 个")
        
        # 创建系统热度映射
        system_hot_map = {hs.get('name'): hs for hs in system_hot_sectors}
        
        # 3. 合并去重
        merged = []
        seen_names = set()
        
        # 先处理用户预设板块
        for idx, sector in enumerate(preset_sectors):
            sector_name = sector.get('sector_name')
            if not sector_name:
                continue
            
            if sector_name in seen_names:
                continue
            seen_names.add(sector_name)
            
            # 初始化默认值
            hot_score = 50
            pct_chg = 0
            leading_stock = ''
            leading_name = '--'
            
            # 检查是否在系统热度中
            if sector_name in system_hot_map:
                hs = system_hot_map[sector_name]
                hot_score = hs.get('hot_score', 50)
                pct_chg = hs.get('pct_chg', 0)
                leading_stock = hs.get('leading_stock', '')
                leading_name = hs.get('leading_name', '--')
                print(f"  ✅ {sector_name} 在系统热度中，使用缓存数据")
            else:
                # 不在系统热度中，单独查询东方财富
                print(f"  🔍 {sector_name} 不在系统热度中，单独查询...")
                
                try:
                    # 获取上一个交易日日期
                    from datetime import datetime, timedelta
                    today = get_beijing_trade_date()
                    dt = datetime.strptime(today, "%Y%m%d")
                    weekday = dt.weekday()
                    if weekday == 0:
                        prev_dt = dt - timedelta(days=3)
                    elif weekday == 6:
                        prev_dt = dt - timedelta(days=2)
                    else:
                        prev_dt = dt - timedelta(days=1)
                    trade_date = prev_dt.strftime("%Y%m%d")
                    
                    # 单独查询该板块
                    df = TUSHARE_PRO.dc_index(name=sector_name, idx_type='概念板块', trade_date=trade_date)
                    
                    if df is not None and not df.empty:
                        row = df.iloc[0]
                        pct_chg = row.get('pct_change', 0)
                        leading_code = row.get('leading_code', '')
                        hot_score = min(100, max(0, 50 + pct_chg * 5))
                        leading_stock = leading_code
                        leading_name = get_stock_name_from_tushare(leading_code) if leading_code else '--'
                        print(f"  ✅ {sector_name} 单独查询成功: 涨跌={pct_chg:.2f}%, 领涨={leading_name}")
                    else:
                        print(f"  ⚠️ {sector_name} 单独查询无数据，使用默认值")
                except Exception as e:
                    print(f"  ❌ {sector_name} 单独查询失败: {e}")
            
            merged.append({
                "sector_name": sector_name,
                "sector_code": sector.get('sector_code', ''),
                "hot_score": hot_score,
                "pct_chg": pct_chg,
                "leading_stock": leading_stock,
                "leading_name": leading_name,
                "source": "system",
                "rank_order": idx
            })
        
        # 再添加系统热度板块（去重）
        for idx, sector in enumerate(system_hot_sectors):
            sector_name = sector.get('name')
            if sector_name and sector_name not in seen_names:
                seen_names.add(sector_name)
                merged.append({
                    "sector_name": sector_name,
                    "sector_code": sector.get('code', ''),
                    "hot_score": sector.get('hot_score', 50),
                    "pct_chg": sector.get('pct_chg', 0),
                    "leading_stock": sector.get('leading_stock', ''),
                    "leading_name": sector.get('leading_name', '--'),
                    "source": "system",
                    "rank_order": len(merged)
                })
        
        # 4. 保存到数据库
        headers = get_supabase_headers(use_secret=True)
        url = f"{SUPABASE_URL}/rest/v1/user_hot_sectors"
        
        # 先删除旧数据
        requests.delete(url, headers=headers, params=f"user_id=eq.{user_id}")
        
        # 插入新数据
        for item in merged:
            data = {
                "user_id": user_id,
                "sector_name": item['sector_name'],
                "sector_code": item.get('sector_code', ''),
                "hot_score": item['hot_score'],
                "pct_chg": item['pct_chg'],
                "leading_stock": item['leading_stock'],
                "leading_name": item['leading_name'],
                "source": item['source'],
                "rank_order": item['rank_order'],
                "updated_at": datetime.now().isoformat()
            }
            response = requests.post(url, headers=headers, json=data)
            if response.status_code not in [200, 201]:
                print(f"保存热点板块失败: {response.text}")
        
        print(f"✅ 用户 {user_id} 热点板块合并完成，共 {len(merged)} 个板块")
        return True, f"热点板块已更新，共 {len(merged)} 个板块"
        
    except Exception as e:
        print(f"合并热点板块失败: {e}")
        import traceback
        traceback.print_exc()
        return False, f"合并失败: {str(e)}"

#----
def get_user_hot_sectors_from_db(user_id: str, access_token: str = None) -> List[Dict]:
    """
    获取用户合并后的热点板块（用于推荐股票池评分）
    返回: [{"sector_name": "...", "sector_code": "...", "hot_score": 85, "source": "user/system"}, ...]
    """
    if not user_id or user_id == "admin":
        return []
    
    try:
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/user_hot_sectors?user_id=eq.{user_id}&order=rank_order.asc"
        response = requests.get(url, headers=headers)
        
        if response.status_code == 200:
            return response.json()
        return []
    except Exception as e:
        print(f"获取用户热点板块失败: {e}")
        return []

#-------        
def get_sector_stocks_for_leader(user_id: str, sector_name: str, access_token: str = None) -> List[Dict]:
    """
    获取板块成分股（优先使用东方财富，降级使用本地缓存）
    """
    # 1. 优先从 user_sector_stocks 表读取
    members = get_user_sector_stocks_from_db(user_id, sector_name, access_token)
    if members:
        return members
    
    # 2. 从东方财富 dc_member 获取
    try:
        today = get_beijing_trade_date()
        trade_date = get_previous_trade_date(today)
        
        df_idx = TUSHARE_PRO.dc_index(trade_date=trade_date, idx_type='概念板块')
        if df_idx is not None and not df_idx.empty:
            matched = df_idx[df_idx['name'].str.contains(sector_name, na=False, case=False)]
            if matched.empty:
                matched = df_idx[df_idx['name'] == sector_name]
            
            if not matched.empty:
                ts_code = matched.iloc[0]['ts_code']
                df_member = TUSHARE_PRO.dc_member(ts_code=ts_code, trade_date=trade_date)
                
                if df_member is None or df_member.empty:
                    df_member = TUSHARE_PRO.dc_member(ts_code=ts_code)
                    if df_member is not None and not df_member.empty:
                        df_member = df_member.sort_values('trade_date', ascending=False).drop_duplicates('con_code')
                
                if df_member is not None and not df_member.empty:
                    result = []
                    for _, row in df_member.iterrows():
                        stock_code = row.get('con_code', '')
                        stock_name = row.get('name', '')
                        if stock_code:
                            if not stock_name:
                                stock_name = get_stock_name_from_tushare(stock_code)
                            result.append({
                                "stock_code": stock_code,
                                "stock_name": stock_name
                            })
                    if result:
                        # 保存到数据库
                        save_sector_stocks_to_db(user_id, sector_name, result, access_token)
                        return result
    except Exception as e:
        print(f"东方财富获取失败: {e}")
    
    # 3. 降级：从 HOT_SECTORS 获取
    if sector_name in HOT_SECTORS:
        sector_info = HOT_SECTORS[sector_name]
        stocks = sector_info.get("stocks", [])
        names = sector_info.get("names", [])
        result = []
        for i, code in enumerate(stocks):
            name = names[i] if i < len(names) else code
            result.append({
                "stock_code": code,
                "stock_name": name
            })
        # 保存到数据库
        save_sector_stocks_to_db(user_id, sector_name, result, access_token)
        return result
    
    return []
# ==================== 龙头股缓存函数 ====================

def save_leader_stocks_to_cache(user_id: str, access_token: str = None) -> Tuple[bool, str]:
    """
    计算用户所有热点板块的龙头股，并保存到缓存表
    优先使用东方财富 dc_member 获取成分股
    """
    if not user_id or user_id == "admin":
        return False, "无效用户"
    
    # 获取用户的预设板块
    preset_sectors = get_user_preset_sectors_from_db(user_id, access_token)
    
    if not preset_sectors:
        return False, "没有热点板块"
    
    headers = get_supabase_headers(use_secret=True)
    cache_url = f"{SUPABASE_URL}/rest/v1/user_leader_stocks_cache"
    
    # 先删除旧缓存
    requests.delete(cache_url, headers=headers, params=f"user_id=eq.{user_id}")
    
    leader_count = 0
    
    for sector in preset_sectors[:10]:
        sector_name = sector.get('sector_name')
        if not sector_name:
            continue
        
        # 获取板块成分股（优先使用东方财富）
        members = get_sector_stocks_for_leader(user_id, sector_name, access_token)
        
        if not members:
            continue
        
        # 计算每只股票的涨跌幅（扩大候选池，避免只看 rank 前 10）
        stock_performance = []
        for member in members[:30]:
            ts_code = member.get('stock_code')
            stock_name = member.get('stock_name')
            if not ts_code:
                continue
            
            if not stock_name or stock_name == ts_code:
                stock_name = get_stock_name_from_tushare(ts_code)
            
            try:
                df = get_stock_daily(ts_code, days=5)
                if not df.empty and len(df) >= 2:
                    pct_chg = (df['close'].iloc[-1] - df['close'].iloc[-2]) / df['close'].iloc[-2] * 100
                    stock_performance.append({
                        "code": ts_code,
                        "name": stock_name,
                        "pct_chg": pct_chg
                    })
                else:
                    stock_performance.append({
                        "code": ts_code,
                        "name": stock_name,
                        "pct_chg": 0
                    })
            except Exception:
                stock_performance.append({
                    "code": ts_code,
                    "name": stock_name,
                    "pct_chg": 0
                })
        
        if stock_performance:
            stock_performance.sort(key=lambda x: x.get('pct_chg', 0), reverse=True)
            leader = stock_performance[0]
            
            # 先删除该板块的旧记录
            encoded = encode_supabase_eq(sector_name)
            delete_url = f"{SUPABASE_URL}/rest/v1/user_leader_stocks_cache?user_id=eq.{user_id}&sector_name=eq.{encoded}"
            requests.delete(delete_url, headers=headers)
            
            data = {
                "user_id": user_id,
                "sector_name": sector_name,
                "leader_code": leader.get('code', ''),
                "leader_name": leader.get('name', ''),
                "leader_pct": round(leader.get('pct_chg', 0), 2),
                "calculated_at": datetime.now().isoformat()
            }
            response = requests.post(cache_url, headers=headers, json=data)
            if response.status_code in [200, 201]:
                leader_count += 1
    
    return True, f"龙头股已更新，共 {leader_count} 个板块"


def get_leader_stocks_from_cache(user_id: str, access_token: str = None) -> List[Dict]:
    """
    从缓存读取用户的龙头股数据
    返回: [{"sector_name": "光模块/CPO", "leader_name": "中际旭创", "leader_pct": 5.2}, ...]
    """
    if not user_id or user_id == "admin":
        return []
    
    try:
        headers = get_supabase_headers(access_token=access_token) if access_token else get_supabase_headers(use_secret=True)
        url = f"{SUPABASE_URL}/rest/v1/user_leader_stocks_cache?user_id=eq.{user_id}&order=sector_name.asc"
        response = requests.get(url, headers=headers)
        
        if response.status_code == 200:
            return response.json()
        return []
    except Exception as e:
        print(f"读取龙头股缓存失败: {e}")
        return []


def refresh_leader_stocks_for_user(user_id: str, access_token: str = None) -> Tuple[bool, str]:
    """
    刷新指定用户的龙头股缓存（供手动刷新和定时任务调用）
    """
    return save_leader_stocks_to_cache(user_id, access_token)


def refresh_leader_stocks_for_all_users() -> Tuple[bool, str]:
    """
    为所有用户刷新龙头股缓存（供定时任务调用）
    """
    try:
        users = get_all_users()
        if not users:
            return False, "没有找到任何用户"
        
        success_count = 0
        for user in users:
            user_id = user.get('user_id')
            if user_id and user_id != "admin":
                success, msg = save_leader_stocks_to_cache(user_id)
                if success:
                    success_count += 1
        
        return True, f"已为 {success_count} 个用户更新龙头股缓存"
        
    except Exception as e:
        return False, f"批量更新失败: {str(e)}"

# ==================== 从 Tushare 获取板块成分股 ====================

def fetch_sector_stocks_from_tushare(sector_name: str) -> List[Dict]:
    """
    从 Tushare 获取板块成分股
    优先使用 dc_member（东方财富，6000分），降级使用 concept_detail
    返回: [{"stock_code": "000001.SZ", "stock_name": "平安银行"}, ...]
    """
    st.write(f"🔍 [TUSHARE_DEBUG] 获取板块: {sector_name}")
    
    if not TUSHARE_AVAILABLE:
        st.error(f"❌ Tushare 不可用")
        return []
    
    # ========== 方法1: 使用 dc_member (东方财富，6000分) ==========
    try:
        # 1.1 获取 dc_index 板块列表，查找板块 ts_code
        st.write(f"📡 从东方财富获取板块 {sector_name} 信息...")
        
        # 获取最新交易日
        today = get_beijing_trade_date()
        trade_date = get_previous_trade_date(today)
        
        df_idx = TUSHARE_PRO.dc_index(trade_date=trade_date, idx_type='概念板块')
        
        if df_idx is not None and not df_idx.empty:
            # 查找匹配的板块
            matched = df_idx[df_idx['name'].str.contains(sector_name, na=False, case=False)]
            if matched.empty:
                # 尝试精确匹配
                matched = df_idx[df_idx['name'] == sector_name]
            
            if not matched.empty:
                ts_code = matched.iloc[0]['ts_code']
                matched_name = matched.iloc[0]['name']
                st.write(f"✅ 匹配到东方财富板块: {matched_name} (代码: {ts_code})")
                
                # 1.2 获取板块成分股
                df_member = TUSHARE_PRO.dc_member(ts_code=ts_code, trade_date=trade_date)
                
                if df_member is None or df_member.empty:
                    # 如果不指定日期，获取所有数据后取最新
                    df_member = TUSHARE_PRO.dc_member(ts_code=ts_code)
                    if df_member is not None and not df_member.empty:
                        # 按 trade_date 去重，取最新
                        df_member = df_member.sort_values('trade_date', ascending=False).drop_duplicates('con_code')
                
                if df_member is not None and not df_member.empty:
                    result = []
                    for _, row in df_member.iterrows():
                        ts_code_stock = row.get('con_code', '')
                        name = row.get('name', '')
                        if ts_code_stock:
                            if not name:
                                name = get_stock_name_from_tushare(ts_code_stock)
                            result.append({
                                "stock_code": ts_code_stock,
                                "stock_name": name
                            })
                    st.write(f"✅ 从东方财富获取到 {len(result)} 只成分股")
                    return result
                else:
                    st.write(f"⚠️ 东方财富板块 {sector_name} 无成分股数据")
            else:
                st.write(f"⚠️ 未找到匹配的东方财富板块: {sector_name}")
    except Exception as e:
        st.write(f"⚠️ 东方财富接口失败: {e}")
    
    # ========== 方法2: 降级使用 concept_detail (Tushare 自有，2000分) ==========
    st.write(f"📡 降级使用 Tushare concept_detail 获取 {sector_name} 成分股...")
    try:
        concept_df = TUSHARE_PRO.concept()
        if concept_df is not None and not concept_df.empty:
            concept_row = concept_df[concept_df['name'] == sector_name]
            if concept_row.empty:
                concept_row = concept_df[concept_df['name'].str.contains(sector_name, na=False, case=False)]
            
            if not concept_row.empty:
                concept_id = concept_row.iloc[0]['code']
                df = TUSHARE_PRO.concept_detail(id=concept_id)
                if df is not None and not df.empty:
                    result = []
                    for _, row in df.iterrows():
                        ts_code = row.get('ts_code', '')
                        name = row.get('name', '')
                        if ts_code:
                            if not name:
                                name = get_stock_name_from_tushare(ts_code)
                            result.append({
                                "stock_code": ts_code,
                                "stock_name": name
                            })
                    st.write(f"✅ 从 concept_detail 获取到 {len(result)} 只成分股")
                    return result
                else:
                    st.write(f"⚠️ concept_detail 无成分股数据")
            else:
                st.write(f"⚠️ 未找到板块: {sector_name}")
    except Exception as e:
        st.write(f"❌ concept_detail 失败: {e}")
    
    return []


def save_sector_stocks_to_db(user_id: str, sector_name: str, stocks: List[Dict], access_token: str = None) -> bool:
    """
    保存板块成分股到数据库
    先删除该用户该板块的旧数据，再插入新数据
    """
    if not user_id or user_id == "admin":
        return False
    
    try:
        headers = get_supabase_headers(use_secret=True)
        url = f"{SUPABASE_URL}/rest/v1/user_sector_stocks"
        
        # 先删除旧数据
        encoded = encode_supabase_eq(sector_name)
        delete_url = f"{SUPABASE_URL}/rest/v1/user_sector_stocks?user_id=eq.{user_id}&sector_name=eq.{encoded}"
        requests.delete(delete_url, headers=headers)
        
        if not stocks:
            return True
        
        # 插入新数据
        for idx, stock in enumerate(stocks):
            data = {
                "user_id": user_id,
                "sector_name": sector_name,
                "stock_code": stock.get('stock_code', ''),
                "stock_name": stock.get('stock_name', ''),
                "rank": idx + 1,
                "updated_at": datetime.now().isoformat()
            }
            response = requests.post(url, headers=headers, json=data)
            if response.status_code not in [200, 201]:
                print(f"保存成分股失败: {response.text}")
                return False
        
        print(f"✅ 保存板块 {sector_name} 成分股成功，共 {len(stocks)} 只")
        return True
        
    except Exception as e:
        print(f"保存成分股失败: {e}")
        return False

#---
def get_user_sector_stocks_from_db(user_id: str, sector_name: str, access_token: str = None) -> List[Dict]:
    """
    从数据库读取用户指定板块的成分股
    返回: [{"stock_code": "000001.SZ", "stock_name": "平安银行", "rank": 1}, ...]
    """
    if not user_id or user_id == "admin":
        return []
    
    try:
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        import urllib.parse
        encoded_name = urllib.parse.quote(sector_name)
        url = f"{SUPABASE_URL}/rest/v1/user_sector_stocks?user_id=eq.{user_id}&sector_name=eq.{encoded_name}&order=rank.asc"
        response = requests.get(url, headers=headers)
        
        if response.status_code == 200:
            return response.json()
        return []
    except Exception as e:
        print(f"读取成分股失败: {e}")
        return []

print("第1部分加载完成")
print("=" * 60)
# ============================================================
# ============================================================
# 第2部分：用户认证 + Supabase API封装 + 股票池操作 + 次数扣减 + Stripe支付
# 修复内容：
# - sign_up: 只创建Auth用户，不创建profile
# - sign_in: 登录时自动创建user_settings，保存refresh_token
# - 新增 Token 自动刷新机制（解决1小时过期问题）
# - consume_free_trial: 修复次数扣减逻辑
# - Stripe 支付函数
# - 删除所有调试代码（st.error）
# - 添加板块操作函数（获取用户板块、保存板块等）
# - 新增实操池操作函数（add_to_live_pool, remove_from_live_pool, get_live_pool）
# ============================================================

import time

# ==================== Supabase API 封装 ====================

def get_supabase_headers(use_secret=False, access_token=None):
    """
    获取Supabase API请求头
    use_secret: True=使用secret key（管理员操作）
    access_token: 用户登录后的JWT token（普通用户操作）
    """
    if use_secret:
        api_key = SUPABASE_SECRET_KEY
        auth = f"Bearer {SUPABASE_SECRET_KEY}"
    elif access_token:
        api_key = SUPABASE_PUBLISHABLE_KEY
        auth = f"Bearer {access_token}"
    else:
        api_key = SUPABASE_PUBLISHABLE_KEY
        auth = f"Bearer {SUPABASE_PUBLISHABLE_KEY}"
    
    return {
        "apikey": api_key,
        "Authorization": auth,
        "Content-Type": "application/json"
    }


def refresh_access_token() -> bool:
    """
    刷新 access_token
    返回: True=刷新成功，False=刷新失败
    """
    refresh_token = st.session_state.get("refresh_token")
    if not refresh_token:
        print("❌ 无 refresh_token，无法刷新")
        return False
    
    try:
        url = f"{SUPABASE_URL}/auth/v1/token?grant_type=refresh_token"
        headers = {
            "apikey": SUPABASE_PUBLISHABLE_KEY,
            "Content-Type": "application/json"
        }
        data = {"refresh_token": refresh_token}
        response = requests.post(url, headers=headers, json=data)
        
        if response.status_code == 200:
            resp_data = response.json()
            st.session_state.access_token = resp_data.get("access_token")
            st.session_state.refresh_token = resp_data.get("refresh_token")
            st.session_state.token_expiry = time.time() + 3600
            print("✅ Token 刷新成功")
            return True
        else:
            print(f"❌ Token 刷新失败: {response.text}")
            return False
    except Exception as e:
        print(f"❌ Token 刷新异常: {e}")
        return False


def ensure_valid_token():
    """确保 token 有效，如果过期则刷新"""
    token_expiry = st.session_state.get("token_expiry", 0)
    if time.time() > token_expiry - 60:  # 提前60秒刷新
        return refresh_access_token()
    return True


def supabase_request(method: str, endpoint: str, data=None, params=None, use_secret=False, access_token=None):
    """通用的Supabase REST API请求（支持自动token刷新）"""
    # 如果使用用户token且不是管理员，确保token有效
    if not use_secret and access_token is None and st.session_state.get("authenticated"):
        ensure_valid_token()
        access_token = st.session_state.get("access_token")
    
    url = f"{SUPABASE_URL}/rest/v1/{endpoint}"
    headers = get_supabase_headers(use_secret, access_token)
    
    if params:
        url += f"?{params}"
    
    if method == "GET":
        response = requests.get(url, headers=headers)
    elif method == "POST":
        response = requests.post(url, headers=headers, json=data)
    elif method == "PATCH":
        response = requests.patch(url, headers=headers, json=data)
    elif method == "DELETE":
        response = requests.delete(url, headers=headers)
    else:
        raise ValueError(f"Unsupported method: {method}")
    
    # 如果 token 过期，尝试刷新后重试一次
    if response.status_code == 401 and not use_secret:
        print("Token 可能过期，尝试刷新...")
        if refresh_access_token():
            headers = get_supabase_headers(use_secret, st.session_state.get("access_token"))
            if method == "GET":
                response = requests.get(url, headers=headers)
            elif method == "POST":
                response = requests.post(url, headers=headers, json=data)
            elif method == "PATCH":
                response = requests.patch(url, headers=headers, json=data)
            elif method == "DELETE":
                response = requests.delete(url, headers=headers)
    
    return response


# ==================== 用户认证 ====================

def sign_up(email: str, password: str) -> tuple:
    """
    用户注册 - 只创建Auth用户，不创建其他表
    user_settings 会在首次登录时自动创建
    返回: (success, message, user_id)
    """
    try:
        url = f"{SUPABASE_URL}/auth/v1/signup"
        headers = {
            "apikey": SUPABASE_PUBLISHABLE_KEY,
            "Content-Type": "application/json"
        }
        data = {
            "email": email,
            "password": password
        }
        response = requests.post(url, headers=headers, json=data)
        
        if response.status_code == 200:
            resp_data = response.json()
            user_id = resp_data.get("user", {}).get("id")
            return True, "注册成功，请登录", user_id
        else:
            error = response.json()
            if "User already registered" in str(error):
                return False, "该邮箱已注册，请直接登录", None
            return False, f"注册失败: {error.get('msg', '未知错误')}", None
    except Exception as e:
        return False, f"注册失败: {str(e)}", None


def ensure_user_settings(user_id: str, email: str, access_token: str = None) -> bool:
    """
    确保用户有设置记录（user_settings表）。
    只允许在“确认记录不存在”时创建；读取异常绝不按免费用户重建。
    返回: True=已有或创建成功，False=失败
    """
    try:
        headers = get_supabase_headers(use_secret=True)
        check_url = f"{SUPABASE_URL}/rest/v1/user_settings?user_id=eq.{user_id}&select=user_id"
        check_response = requests.get(check_url, headers=headers, timeout=(5, 10))
        if check_response.status_code != 200:
            print(f"读取用户设置失败，停止初始化: HTTP {check_response.status_code}")
            return False
        if check_response.json():
            return True

        settings_data = {
            "user_id": user_id,
            "email": email,
            "subscription_tier": "free",
            "free_trials_remaining": FREE_TRIAL_LIMIT,
            "created_at": datetime.now().isoformat()
        }
        insert_url = f"{SUPABASE_URL}/rest/v1/user_settings"
        insert_headers = {
            **headers,
            "Prefer": "resolution=ignore-duplicates,return=minimal",
        }
        insert_response = requests.post(
            insert_url, headers=insert_headers, json=settings_data, timeout=(5, 10)
        )
        # 并发登录时另一个请求可能已经创建；ignore-duplicates 不会覆盖其订阅字段。
        if insert_response.status_code in [200, 201, 204]:
            return True
        if insert_response.status_code == 409:
            verify = requests.get(check_url, headers=headers, timeout=(5, 10))
            return verify.status_code == 200 and bool(verify.json())
        print(f"创建用户设置失败: HTTP {insert_response.status_code}")
        return False
    except Exception as e:
        print(f"确保用户设置失败: {str(e)[:160]}")
        return False


# 复用 HTTPS 连接，避免每次登录/改密都重新进行 TCP + TLS 握手。
_AUTH_HTTP = requests.Session()


def _finish_login_bookkeeping(user_id: str, user_email: str, access_token: str) -> None:
    """登录后的非关键记录放在后台执行，不阻塞用户进入系统。"""
    try:
        if ensure_user_settings(user_id, user_email, access_token):
            # 此线程的用户身份已由登录 Auth 验证，直接补写登录时间，不访问 Streamlit session。
            headers = get_supabase_headers(use_secret=True)
            requests.patch(
                f"{SUPABASE_URL}/rest/v1/user_settings?user_id=eq.{user_id}",
                headers=headers,
                json={"last_sign_in_at": datetime.now().isoformat()},
                timeout=(5, 10),
            ).raise_for_status()
    except Exception as e:
        print(f"登录后资料更新失败（不影响登录）: {str(e)[:160]}")


def sign_in(email: str, password: str, progress=None) -> tuple:
    """
    用户登录：只等待 Auth 认证；用户设置与最后登录时间在后台补写。
    返回: (success, message, user_id, user_email, access_token, refresh_token)
    """
    def report(percent, label):
        if progress:
            progress(percent, label)
    try:
        report(15, "正在连接认证服务…")
        url = f"{SUPABASE_URL}/auth/v1/token?grant_type=password"
        headers = {
            "apikey": SUPABASE_PUBLISHABLE_KEY,
            "Content-Type": "application/json"
        }
        data = {
            "email": email,
            "password": password
        }
        report(55, "正在验证邮箱与密码…")
        response = _AUTH_HTTP.post(url, headers=headers, json=data, timeout=(5, 12))
        report(90, "正在建立登录会话…")

        if response.status_code == 200:
            resp_data = response.json()
            user_id = resp_data.get("user", {}).get("id")
            user_email = resp_data.get("user", {}).get("email")
            access_token = resp_data.get("access_token")
            refresh_token = resp_data.get("refresh_token")

            threading.Thread(
                target=_finish_login_bookkeeping,
                args=(user_id, user_email, access_token),
                daemon=True,
                name="login-bookkeeping",
            ).start()

            return True, "登录成功", user_id, user_email, access_token, refresh_token
        else:
            return False, "邮箱或密码错误", None, None, None, None
    except requests.Timeout:
        return False, "登录服务响应超时，请检查网络后重试；不要连续点击", None, None, None, None
    except Exception as e:
        return False, f"登录失败: {str(e)}", None, None, None, None


def change_password(current_password: str, new_password: str, progress=None) -> tuple:
    """
    已登录用户修改密码（Supabase Auth）
    先校验旧密码，再调用 PUT /auth/v1/user；若开启 Secure password change 则自动携带 nonce
    返回: (success, message)
    """
    token = st.session_state.get("access_token")
    email = st.session_state.get("user_email")
    if not token or not email or not st.session_state.get("authenticated"):
        return False, "请先登录后再修改密码"
    if not current_password:
        return False, "请填写当前密码"
    if len(new_password) < 6:
        return False, "新密码长度至少 6 位"
    if new_password == current_password:
        return False, "新密码不能与当前密码相同"
    def report(percent, label):
        if progress:
            progress(percent, label)
    report(15, "正在校验当前密码并获取安全凭证…")
    headers = {
        "apikey": SUPABASE_PUBLISHABLE_KEY,
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    try:
        # 1) 校验旧密码（直接调 Auth token 接口，不写 last_sign_in_at，避免污染登录记录）
        url = f"{SUPABASE_URL}/auth/v1/user"
        # 校验旧密码与读取 nonce 互不依赖，并行执行以减少一次网络往返。
        with ThreadPoolExecutor(max_workers=2) as pool:
            verify_future = pool.submit(
                _AUTH_HTTP.post,
                f"{SUPABASE_URL}/auth/v1/token?grant_type=password",
                headers={"apikey": SUPABASE_PUBLISHABLE_KEY, "Content-Type": "application/json"},
                json={"email": email, "password": current_password},
                timeout=(5, 12),
            )
            nonce_future = pool.submit(_AUTH_HTTP.get, url, headers=headers, timeout=(5, 12))
            vr = verify_future.result()
            gr = nonce_future.result()
        if vr.status_code != 200:
            return False, "当前密码不正确"

        # 更新密码（兼容 Supabase 的 Secure password change nonce 要求）
        report(60, "当前密码验证通过，正在设置新密码…")
        nonce = None
        if gr.status_code == 200:
            try:
                nonce = (gr.json() or {}).get("nonce")
            except Exception:
                nonce = None
        body = {"password": new_password}
        if nonce:
            body["nonce"] = nonce
        resp = _AUTH_HTTP.put(url, headers=headers, json=body, timeout=(5, 12))
        if resp.status_code in (200, 204):
            report(100, "密码修改完成")
            return True, "密码修改成功，下次登录请使用新密码"
        try:
            err = resp.json()
            msg = err.get("msg") or err.get("error_description") or err.get("message") or str(err)
        except Exception:
            msg = resp.text[:200]
        return False, f"修改密码失败: {msg}"
    except Exception as e:
        return False, f"修改密码失败: {str(e)}"


def request_password_reset(email: str, progress=None) -> tuple:
    """
    忘记密码：通过 Supabase Auth 发送密码重置邮件
    返回: (success, message)
    """
    email = str(email or "").strip()
    if not email or "@" not in email:
        return False, "请输入有效的注册邮箱"
    try:
        if progress:
            progress(20, "正在连接邮件服务…")
            progress(65, "正在生成并发送重置邮件，请耐心等待…")
        resp = _AUTH_HTTP.post(
            f"{SUPABASE_URL}/auth/v1/recover",
            headers={"apikey": SUPABASE_PUBLISHABLE_KEY, "Content-Type": "application/json"},
            json={"email": email, "redirect_to": "https://stock-quant-strategy.streamlit.app/"},
            timeout=(5, 25),
        )
        if resp.status_code in (200, 204):
            if progress:
                progress(100, "重置邮件已提交发送")
            return True, "重置密码邮件已发送，请查收邮箱（含垃圾邮件）并按邮件链接设置新密码"
        try:
            err = resp.json()
            msg = err.get("msg") or err.get("error_description") or err.get("message") or str(err)
        except Exception:
            msg = resp.text[:200]
        return False, f"发送失败: {msg}"
    except requests.Timeout:
        return False, "邮件服务响应超时，邮件可能仍在发送；请等待 1 分钟后检查收件箱，不要连续点击"
    except Exception as e:
        return False, f"发送失败: {str(e)}"


def set_password_with_token(access_token: str, new_password: str) -> tuple:
    """使用 Supabase recovery token 设置新密码（无需旧密码）"""
    if not access_token:
        return False, "重置链接无效，请重新获取"
    if len(new_password) < 6:
        return False, "新密码长度至少 6 位"
    headers = {
        "apikey": SUPABASE_PUBLISHABLE_KEY,
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    try:
        url = f"{SUPABASE_URL}/auth/v1/user"
        gr = requests.get(url, headers=headers, timeout=20)
        if gr.status_code != 200:
            return False, "重置链接无效或已过期，请重新发送重置邮件"
        try:
            nonce = (gr.json() or {}).get("nonce")
        except Exception:
            nonce = None
        body = {"password": new_password}
        if nonce:
            body["nonce"] = nonce
        resp = requests.put(url, headers=headers, json=body, timeout=20)
        if resp.status_code in (200, 204):
            return True, "密码已重置"
        try:
            err = resp.json()
            msg = err.get("msg") or err.get("error_description") or err.get("message") or str(err)
        except Exception:
            msg = resp.text[:200]
        return False, f"设置新密码失败: {msg}"
    except Exception as e:
        return False, f"设置新密码失败: {str(e)}"


# Supabase recovery 邮件链接默认把 access_token 放在 URL hash（#access_token=...&type=recovery），
# hash 不会发送到 Streamlit 服务端。用同源父页面 JS 把 hash 参数转成 query 参数并刷新，
# 随后 Python 读取 query params 完成重置密码；转换前先清掉 hash，降低 token 残留。
_AUTH_RECOVERY_REDIRECT_HTML = """
<script>
(function () {
  try {
    var loc = window.parent.location;
    var raw = loc.hash.replace(/^#/, '');
    if (!raw) return;
    var p = new URLSearchParams(raw);
    var type = p.get('type') || '';
    var isAuth = type === 'recovery' || p.has('access_token') ||
                 p.get('error_code') === 'otp_expired' ||
                 (p.get('error_description') || '').toLowerCase().indexOf('expired') >= 0 ||
                 (p.get('error_description') || '').toLowerCase().indexOf('invalid') >= 0;
    if (!isAuth) return;
    var q = new URLSearchParams(loc.search);
    q.set('_sb_auth_cb', '1');
    p.forEach(function (v, k) { q.set(k, v); });
    var target = loc.pathname + '?' + q.toString();
    try { window.parent.history.replaceState(null, '', loc.pathname + loc.search); } catch (e) {}
    window.parent.location.replace(target);
  } catch (e) {}
})();
</script>
"""


def _handle_auth_recovery_redirect():
    """注入同源 JS，把 Supabase 邮件回调的 hash 参数转为 Streamlit 可读的 query 参数"""
    if st.session_state.get("_auth_recovery_js_injected"):
        return
    components.html(_AUTH_RECOVERY_REDIRECT_HTML, height=0)
    st.session_state["_auth_recovery_js_injected"] = True


def _verify_recovery_token(token_hash: str = "", access_token: str = ""):
    """把 recovery token_hash 换成 access_token；旧版 access_token 链接也兼容。"""
    headers = {"apikey": SUPABASE_PUBLISHABLE_KEY, "Content-Type": "application/json"}
    try:
        if token_hash:
            resp = requests.post(
                f"{SUPABASE_URL}/auth/v1/verify",
                headers=headers,
                json={"type": "recovery", "token_hash": token_hash},
                timeout=20,
            )
            if resp.status_code == 200:
                data = resp.json() or {}
                return str(data.get("access_token") or "")
            return ""
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
            resp = requests.get(f"{SUPABASE_URL}/auth/v1/user", headers=headers, timeout=20)
            return access_token if resp.status_code == 200 else ""
    except Exception as e:
        print(f"验证密码重置链接失败: {str(e)[:160]}")
    return ""


def _process_auth_recovery_callback():
    """处理密码重置邮件回调：支持 token_hash（推荐）与旧版 access_token。"""
    qp = st.query_params
    callback_type = str(qp.get("type") or "")
    token_hash = str(qp.get("token_hash") or "")
    access_token = str(qp.get("access_token") or "")
    error_code = str(qp.get("error_code") or "")
    error_desc = str(qp.get("error_description") or "")
    is_recovery = callback_type == "recovery" and bool(token_hash or access_token)
    is_auth_error = qp.get("_sb_auth_cb") == "1" and (
        error_code == "otp_expired" or "expired" in error_desc.lower() or "invalid" in error_desc.lower()
    )
    if not is_recovery and not is_auth_error:
        return

    # 先把敏感参数从地址栏清除，再异步验证；验证失败时给出重新发送入口。
    try:
        st.query_params.clear()
    except Exception:
        pass
    if is_auth_error:
        st.session_state["_auth_notice"] = "重置密码链接已过期或无效，请重新发送重置邮件"
        _open_forgot_password_dialog()
        return

    token = _verify_recovery_token(token_hash=token_hash, access_token=access_token)
    if token:
        st.session_state["_recovery_access_token"] = token
        st.session_state["_recovery_pending"] = True
    else:
        st.session_state["_recovery_pending"] = False
        st.session_state["_recovery_access_token"] = None
        st.session_state["_auth_notice"] = "重置链接无效或已过期，请重新发送重置邮件"
        _open_forgot_password_dialog()


def render_reset_password_form():
    """recovery 链接验证通过后的整页设置新密码表单"""
    st.markdown("## 🔑 设置新密码")
    st.caption("重置链接已验证通过，请设置新密码（至少 6 位）。设置成功后请使用新密码重新登录。")
    with st.form("reset_password_form", border=True):
        new = st.text_input("新密码", type="password", key="reset_pwd_new")
        confirm = st.text_input("确认新密码", type="password", key="reset_pwd_confirm")
        submitted = st.form_submit_button("保存新密码", type="primary", use_container_width=True)
        if submitted:
            if not new:
                st.warning("请输入新密码")
            elif len(new) < 6:
                st.warning("新密码长度至少 6 位")
            elif new != confirm:
                st.warning("两次输入的新密码不一致")
            else:
                with st.spinner("正在设置新密码..."):
                    ok, msg = set_password_with_token(st.session_state.get("_recovery_access_token"), new)
                if ok:
                    st.session_state["_recovery_pending"] = False
                    st.session_state["_recovery_access_token"] = None
                    st.session_state["_recovery_done"] = True
                    st.rerun()
                else:
                    st.error(msg)
    if st.button("返回登录", use_container_width=True):
        st.session_state["_recovery_pending"] = False
        st.session_state["_recovery_access_token"] = None
        st.rerun()


def sign_out():
    """退出登录（普通用户）"""
    st.session_state.authenticated = False
    st.session_state.user_id = None
    st.session_state.user_email = None
    st.session_state.access_token = None
    st.session_state.refresh_token = None
    st.session_state.token_expiry = None
    st.session_state.admin_mode = False
    st.rerun()


def admin_sign_out():
    """管理员退出（返回到之前的登录状态）"""
    st.session_state.admin_mode = False
    st.rerun()


def check_admin_login(username: str, password: str) -> bool:
    """验证管理员登录"""
    if not ADMIN_PASSWORD:
        return False
    return hmac.compare_digest(str(username), str(ADMIN_USERNAME)) and hmac.compare_digest(
        str(password), str(ADMIN_PASSWORD)
    )


# ==================== 用户资料操作 ====================

def _can_access_user(user_id: str) -> bool:
    """
    应用层越权防护：普通登录用户只能访问自己的 user_id。
    管理员模式（service_role）不受限。数据库 RLS 仍应作为第二道防线开启。
    """
    if not st.session_state.get("authenticated") and not st.session_state.get("admin_mode"):
        return False
    if st.session_state.get("admin_mode"):
        return True
    return st.session_state.get("user_id") == user_id


def get_user_profile(user_id: str, access_token: str = None) -> dict:
    """获取用户资料（从 user_settings 表读取）"""
    if not user_id or user_id == "admin":
        return {
            "subscription_tier": "free",
            "free_trials_remaining": FREE_TRIAL_LIMIT,
            "subscription_expires_at": None,
            "last_sign_in_at": None
        }
    # 越权防护：只允许读取自己的资料
    if not _can_access_user(user_id):
        return {"subscription_tier": "free", "free_trials_remaining": 0,
                "subscription_expires_at": None, "last_sign_in_at": None}

    try:
        headers = get_supabase_headers(use_secret=True)
        url = f"{SUPABASE_URL}/rest/v1/user_settings?user_id=eq.{user_id}"
        response = requests.get(url, headers=headers, timeout=(5, 10))

        if response.status_code != 200:
            print(f"读取用户资料失败，不重建账号: HTTP {response.status_code}")
            return {
                "subscription_tier": "free",
                "free_trials_remaining": FREE_TRIAL_LIMIT,
                "subscription_expires_at": None,
                "last_sign_in_at": None,
                "_read_error": True,
            }

        rows = response.json()
        if rows:
            data = rows[0]
            return {
                "subscription_tier": data.get("subscription_tier", "free"),
                "free_trials_remaining": data.get("free_trials_remaining", FREE_TRIAL_LIMIT),
                "subscription_expires_at": data.get("subscription_expires_at"),
                "last_sign_in_at": data.get("last_sign_in_at")
            }

        # 仅当成功查询且确认无记录时，才创建免费账号；异常绝不触发创建。
        email = st.session_state.get("user_email", "unknown")
        if ensure_user_settings(user_id, email):
            return {
                "subscription_tier": "free",
                "free_trials_remaining": FREE_TRIAL_LIMIT,
                "subscription_expires_at": None,
                "last_sign_in_at": None
            }
        return {
            "subscription_tier": "free",
            "free_trials_remaining": FREE_TRIAL_LIMIT,
            "subscription_expires_at": None,
            "last_sign_in_at": None,
            "_read_error": True,
        }
    except Exception as e:
        print(f"获取用户资料失败: {e}")
    
    return {
        "subscription_tier": "free",
        "free_trials_remaining": FREE_TRIAL_LIMIT,
        "subscription_expires_at": None,
        "last_sign_in_at": None
    }


def update_user_profile(user_id: str, data: dict, access_token: str = None, trusted: bool = False) -> bool:
    """
    更新用户资料（更新 user_settings 表）。
    trusted=True 仅供已完成服务端校验的支付回调使用（此时用户可能尚未登录）。
    """
    if not trusted and not _can_access_user(user_id):
        return False
    try:
        headers = get_supabase_headers(use_secret=True)
        url = f"{SUPABASE_URL}/rest/v1/user_settings?user_id=eq.{user_id}"
        response = requests.patch(url, headers=headers, json=data, timeout=(5, 10))
        return response.status_code in [200, 204]
    except Exception as e:
        print(f"更新用户资料失败: {e}")
        return False

def get_remaining_trials(user_id: str, access_token: str = None) -> int:
    """获取剩余免费次数"""
    profile = get_user_profile(user_id, access_token)
    if profile.get("subscription_tier") == "pro":
        return -1
    return profile.get("free_trials_remaining", 0)


def consume_free_trial(user_id: str, access_token: str = None) -> bool:
    """
    消耗一次免费次数
    返回: True=有次数可用，False=次数已用完
    """
    profile = get_user_profile(user_id, access_token)
    
    if profile.get("subscription_tier") == "pro":
        return True
    
    remaining = profile.get("free_trials_remaining", 0)
    try:
        remaining = int(remaining) if remaining else 0
    except (ValueError, TypeError):
        remaining = 0
    
    if remaining > 0:
        new_remaining = remaining - 1
        success = update_user_profile(user_id, {"free_trials_remaining": new_remaining}, access_token)
        return success
    else:
        st.session_state.show_paywall = True
        return False


# ==================== 股票池操作 ====================

def get_recommended_pool(user_id: str, access_token: str = None) -> List[Dict]:
    """获取用户的推荐股票池"""
    if not user_id or user_id == "admin":
        return []
    
    try:
        response = supabase_request(
            "GET", 
            "recommended_pool", 
            params=f"user_id=eq.{user_id}&is_deleted=eq.false&order=current_score.desc",
            access_token=access_token
        )
        if response.status_code == 200:
            return response.json()
        return []
    except Exception as e:
        print(f"获取推荐池失败: {e}")
        return []


def add_to_recommended_pool(user_id: str, stock_code: str, stock_name: str, 
                            source: str = "user", score: float = 0, access_token: str = None) -> tuple:


    # 如果股票名称为空或等于股票代码，获取真实名称
    if not stock_name or stock_name == stock_code:
        stock_name = get_stock_name_from_tushare(stock_code)                                
    """添加股票到推荐池"""
    stocks = get_recommended_pool(user_id, access_token)
    if len(stocks) >= MAX_RECOMMENDED_STOCKS:
        return False, f"推荐池已达上限（{MAX_RECOMMENDED_STOCKS}只），请先删除部分股票"
    
    for s in stocks:
        if s.get("stock_code") == stock_code:
            return False, f"{stock_code} 已在推荐池中"
    
    try:
        data = {
            "user_id": user_id,
            "stock_code": stock_code,
            "stock_name": stock_name,
            "source": source,
            "current_score": score,
            "added_time": datetime.now().isoformat(),
            "added_date": datetime.now().date().isoformat(),
            "is_deleted": False
        }
        response = supabase_request("POST", "recommended_pool", data, access_token=access_token)
        if response.status_code in [200, 201]:
            return True, f"成功添加 {stock_code} ({stock_name})"
        return False, f"添加失败: {response.text}"
    except Exception as e:
        return False, f"添加失败: {str(e)}"


def remove_from_recommended_pool(user_id: str, stock_code: str, access_token: str = None) -> tuple:
    """从推荐池删除股票（物理删除）"""
    try:
        response = supabase_request(
            "DELETE", 
            "recommended_pool",
            params=f"user_id=eq.{user_id}&stock_code=eq.{stock_code}",
            access_token=access_token
        )
        if response.status_code in [200, 204]:
            return True, f"已删除 {stock_code}"
        return False, f"删除失败: {response.text}"
    except Exception as e:
        return False, f"删除失败: {str(e)}"


def get_backtest_pool(user_id: str, access_token: str = None) -> List[Dict]:
    """获取用户的回测股票池"""
    if not user_id or user_id == "admin":
        return []
    
    try:
        response = supabase_request(
            "GET", 
            "backtest_pool", 
            params=f"user_id=eq.{user_id}",
            access_token=access_token
        )
        if response.status_code == 200:
            return response.json()
        return []
    except Exception as e:
        print(f"获取回测池失败: {e}")
        return []


def add_to_backtest_pool(user_id: str, stock_code: str, stock_name: str, access_token: str = None) -> tuple:
    """添加股票到回测池（已删除调试代码）"""
    stocks = get_backtest_pool(user_id, access_token)
    for s in stocks:
        if s.get("stock_code") == stock_code:
            return False, f"{stock_code} 已在回测池中"
    
    try:
        data = {
            "user_id": user_id,
            "stock_code": stock_code,
            "stock_name": stock_name,
            "added_by": "user",
            "added_time": datetime.now().isoformat(),
            "added_date": datetime.now().date().isoformat(),
            "backtest_status": "pending"
        }
        
        response = supabase_request("POST", "backtest_pool", data, access_token=access_token)
        
        if response.status_code in [200, 201]:
            return True, f"成功添加 {stock_code} ({stock_name})"
        return False, f"添加失败: {response.text}"
    except Exception as e:
        return False, f"添加失败: {str(e)}"


def remove_from_backtest_pool(user_id: str, stock_code: str, access_token: str = None) -> tuple:
    """从回测池删除股票"""
    try:
        response = supabase_request(
            "DELETE", 
            "backtest_pool",
            params=f"user_id=eq.{user_id}&stock_code=eq.{stock_code}",
            access_token=access_token
        )
        if response.status_code in [200, 204]:
            return True, f"已删除 {stock_code}"
        return False, f"删除失败: {response.text}"
    except Exception as e:
        return False, f"删除失败: {str(e)}"


# ==================== 实操池操作函数（新增） ====================

def get_live_pool(user_id: str, access_token: str = None) -> List[Dict]:
    """获取用户的实操股票池"""
    if not user_id or user_id == "admin":
        return []
    
    try:
        response = supabase_request(
            "GET", 
            "live_pool", 
            params=f"user_id=eq.{user_id}",
            access_token=access_token
        )
        if response.status_code == 200:
            return response.json()
        return []
    except Exception as e:
        print(f"获取实操池失败: {e}")
        return []


def add_to_live_pool(user_id: str, stock_code: str, stock_name: str, 
                     shares: int = 0, avg_cost: float = 0, 
                     access_token: str = None) -> tuple:
    """
    添加股票到实操池
    参数:
        user_id: 用户ID
        stock_code: 股票代码
        stock_name: 股票名称
        shares: 持仓股数
        avg_cost: 平均成本价
    返回: (success, message)
    """
    # 如果股票名称为空或等于股票代码，获取真实名称
    if not stock_name or stock_name == stock_code:
        stock_name = get_stock_name_from_tushare(stock_code)
                         
    if not user_id or user_id == "admin":
        return False, "无效用户"
    
    # 检查是否已存在
    stocks = get_live_pool(user_id, access_token)
    for s in stocks:
        if s.get("stock_code") == stock_code:
            return False, f"{stock_code} 已在实操池中"
    
    try:
        data = {
            "user_id": user_id,
            "stock_code": stock_code,
            "stock_name": stock_name,
            "shares": shares,
            "avg_cost": avg_cost,
            "current_price": 0,  # 后续刷新时更新
            "added_time": datetime.now().isoformat(),
            "added_date": datetime.now().date().isoformat(),
            "updated_time": datetime.now().isoformat()
        }
        response = supabase_request("POST", "live_pool", data, access_token=access_token)
        if response.status_code in [200, 201]:
            return True, f"成功添加 {stock_code} ({stock_name}) 到实操池"
        return False, f"添加失败: {response.text}"
    except Exception as e:
        return False, f"添加失败: {str(e)}"


def update_live_pool_stock(user_id: str, stock_code: str, shares: int = None, 
                           avg_cost: float = None, access_token: str = None) -> tuple:
    """更新实操池中股票的持仓信息"""
    try:
        update_data = {}
        if shares is not None:
            update_data["shares"] = shares
        if avg_cost is not None:
            update_data["avg_cost"] = avg_cost
        update_data["updated_time"] = datetime.now().isoformat()
        
        if not update_data:
            return False, "无更新内容"
        
        response = supabase_request(
            "PATCH",
            "live_pool",
            data=update_data,
            params=f"user_id=eq.{user_id}&stock_code=eq.{stock_code}",
            access_token=access_token
        )
        if response.status_code in [200, 204]:
            return True, f"已更新 {stock_code}"
        return False, f"更新失败: {response.text}"
    except Exception as e:
        return False, f"更新失败: {str(e)}"


def remove_from_live_pool(user_id: str, stock_code: str, access_token: str = None) -> tuple:
    """从实操池删除股票"""
    try:
        response = supabase_request(
            "DELETE", 
            "live_pool",
            params=f"user_id=eq.{user_id}&stock_code=eq.{stock_code}",
            access_token=access_token
        )
        if response.status_code in [200, 204]:
            return True, f"已从实操池删除 {stock_code}"
        return False, f"删除失败: {response.text}"
    except Exception as e:
        return False, f"删除失败: {str(e)}"


def refresh_live_pool_prices(user_id: str, access_token: str = None) -> tuple:
    """刷新实操池中所有股票的当前价格"""
    stocks = get_live_pool(user_id, access_token)
    if not stocks:
        return True, "实操池为空"
    
    updated_count = 0
    for stock in stocks:
        ts_code = stock.get("stock_code")
        if ts_code:
            df = get_stock_daily(ts_code, days=1)
            if not df.empty:
                current_price = df['close'].iloc[-1]
                response = supabase_request(
                    "PATCH",
                    "live_pool",
                    data={"current_price": current_price, "updated_time": datetime.now().isoformat()},
                    params=f"user_id=eq.{user_id}&stock_code=eq.{ts_code}",
                    access_token=access_token
                )
                if response.status_code in [200, 204]:
                    updated_count += 1
    
    return True, f"已刷新 {updated_count} 只股票的价格"


# ==================== 自动推荐Top10（保留） ====================

def auto_recommend_top10(user_id: str, access_token: str = None) -> List[Dict]:
    """
    自动推荐Top10股票
    从用户热点板块表读取合并后的热点板块（用户预设 + 系统热度）
    """
    # 获取推荐股票池的模块权重（40%/30%/20%/10%）
    module_weights = get_module_weights("recommended")
    
    # 1. 从数据库获取用户合并后的热点板块
    hot_sectors = get_user_hot_sectors_from_db(user_id, access_token)
    
    if not hot_sectors:
        # 如果没有热点板块数据，尝试合并生成
        success, msg = merge_and_save_user_hot_sectors(user_id, access_token)
        if success:
            hot_sectors = get_user_hot_sectors_from_db(user_id, access_token)
        else:
            # 降级：使用预置板块
            return auto_recommend_top10_fallback(user_id, access_token)
    
    if not hot_sectors:
        return auto_recommend_top10_fallback(user_id, access_token)
    
    all_scored_stocks = []
    
    for sector in hot_sectors:
        sector_name = sector.get('sector_name')
        if not sector_name:
            continue
        
        # 2. 获取板块成分股
        members = get_sector_members_from_cache(sector_name, limit=10)
        if not members:
            members = get_sector_members_fallback(sector_name, limit=10)
        
        if not members:
            # 如果缓存没有成分股，从预置板块获取
            if sector_name in HOT_SECTORS:
                sector_info = HOT_SECTORS[sector_name]
                members = []
                for i, code in enumerate(sector_info.get("stocks", [])[:10]):
                    name = sector_info.get("names", [])[i] if i < len(sector_info.get("names", [])) else code
                    members.append({
                        "stock_code": code,
                        "stock_name": name
                    })
            else:
                continue
        
        for member in members[:5]:
            ts_code = member.get('stock_code')
            stock_name = member.get('stock_name')
            
            if not ts_code:
                continue
            
            # 确保股票名称有值
            if not stock_name or stock_name == ts_code:
                stock_name = get_stock_name_from_tushare(ts_code)
            
            # 计算评分
            score_result = get_stock_score(ts_code, stock_name, module_weights=module_weights, sector_name=sector_name)
            
            all_scored_stocks.append({
                "code": ts_code,
                "name": stock_name,
                "score": score_result["total_score"],
                "sector": sector_name
            })
    
    if not all_scored_stocks:
        return auto_recommend_top10_fallback(user_id, access_token)
    
    # 去重并排序
    seen = set()
    unique_stocks = []
    for stock in all_scored_stocks:
        if stock["code"] not in seen:
            seen.add(stock["code"])
            unique_stocks.append(stock)
    
    unique_stocks.sort(key=lambda x: x["score"], reverse=True)
    top10 = unique_stocks[:10]
    
    # 清空旧的AI推荐
    existing_stocks = get_recommended_pool(user_id, access_token)
    for s in existing_stocks:
        if s.get("source") == "ai":
            supabase_request("DELETE", "recommended_pool", params=f"id=eq.{s['id']}", access_token=access_token)
    
    # 添加新的推荐
    for stock in top10:
        add_to_recommended_pool(
            user_id, stock["code"], stock["name"], source="ai",
            score=stock["score"], access_token=access_token
        )
    
    return top10


def auto_recommend_top10_fallback(user_id: str, access_token: str = None) -> List[Dict]:
    """降级方案：使用预置板块"""
    all_stocks = []
    for sector_name, sector_info in HOT_SECTORS.items():
        for i, ts_code in enumerate(sector_info["stocks"]):
            stock_name = sector_info["names"][i] if i < len(sector_info["names"]) else ts_code
            all_stocks.append({
                "code": ts_code, 
                "name": stock_name, 
                "sector": sector_name
            })
    
    # 去重
    seen = set()
    unique_stocks = []
    for stock in all_stocks:
        if stock["code"] not in seen:
            seen.add(stock["code"])
            unique_stocks.append(stock)
    
    # 评分（传入板块名称）
    scored_stocks = []
    for stock in unique_stocks:
        score_result = get_stock_score(stock["code"], stock["name"], sector_name=stock["sector"])
        scored_stocks.append({
            "code": stock["code"],
            "name": stock["name"],
            "score": score_result["total_score"],
            "sector": stock["sector"]
        })
    
    scored_stocks.sort(key=lambda x: x["score"], reverse=True)
    top10 = scored_stocks[:10]
    
    # 清空旧的AI推荐
    existing_stocks = get_recommended_pool(user_id, access_token)
    for s in existing_stocks:
        if s.get("source") == "ai":
            supabase_request("DELETE", "recommended_pool", params=f"id=eq.{s['id']}", access_token=access_token)
    
    # 添加新的推荐
    for stock in top10:
        add_to_recommended_pool(
            user_id, stock["code"], stock["name"], source="ai",
            score=stock["score"], access_token=access_token
        )
    
    return top10


# ==================== 板块操作函数 ====================

def get_user_sectors(user_id: str, access_token: str = None) -> List[Dict]:
    """获取用户自定义板块"""
    if not user_id or user_id == "admin":
        return []
    
    try:
        response = supabase_request(
            "GET", 
            "user_sectors", 
            params=f"user_id=eq.{user_id}&is_active=eq.true",
            access_token=access_token
        )
        if response.status_code == 200:
            return response.json()
        return []
    except Exception as e:
        print(f"获取用户板块失败: {e}")
        return []


def add_user_sector(user_id: str, sector_name: str, stock_codes: List[str], 
                    stock_names: List[str], access_token: str = None) -> tuple:
    """添加用户自定义板块"""
    try:
        data = {
            "user_id": user_id,
            "sector_name": sector_name,
            "stock_codes": stock_codes,
            "stock_names": stock_names,
            "is_active": True,
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat()
        }
        response = supabase_request("POST", "user_sectors", data, access_token=access_token)
        if response.status_code in [200, 201]:
            return True, f"成功添加板块 {sector_name}"
        return False, f"添加失败: {response.text}"
    except Exception as e:
        return False, f"添加失败: {str(e)}"


def delete_user_sector(user_id: str, sector_id: str, access_token: str = None) -> tuple:
    """删除用户自定义板块"""
    try:
        response = supabase_request(
            "DELETE", 
            "user_sectors",
            params=f"id=eq.{sector_id}&user_id=eq.{user_id}",
            access_token=access_token
        )
        if response.status_code in [200, 204]:
            return True, "板块已删除"
        return False, f"删除失败: {response.text}"
    except Exception as e:
        return False, f"删除失败: {str(e)}"


# ==================== Stripe 支付函数 ====================
# 说明：支付相关的 create_checkout_session / handle_stripe_callback 统一定义在本文件后段，
#      此前的重复定义已删除，避免"后定义静默覆盖前定义"造成行为不可预测。


# ==================== 数据解析函数 ====================

def parse_stock_code(code: str) -> Tuple[str, str]:
    """
    解析股票代码，自动识别市场
    支持格式:
    - 6位数字: 000001 (自动识别: 000xxx,001xxx,002xxx,003xxx,300xxx为SZ，其他为SH)
    - 带后缀: 000001.SZ, 0700.HK, 600000.SH
    - 港股: 00700 (5位数字，自动加.HK)
    """
    code = code.strip().upper()
    
    # 如果已经有后缀，直接返回
    if code.endswith(".HK"):
        return "HK", code
    elif code.endswith(".SZ"):
        return "SZ", code
    elif code.endswith(".SH"):
        return "SH", code
    elif code.endswith(".US"):
        return "US", code
    
    # 纯数字，自动识别市场
    if code.isdigit():
        # 港股：5位数字（如 00700）
        if len(code) == 5:
            return "HK", f"{code}.HK"
        # A股：6位数字
        elif len(code) == 6:
            # 深圳市场：000xxx, 001xxx, 002xxx, 003xxx, 300xxx
            if code.startswith(('000', '001', '002', '003', '300')):
                return "SZ", f"{code}.SZ"
            # 上海市场：600xxx, 601xxx, 603xxx, 605xxx, 688xxx
            else:
                return "SH", f"{code}.SH"
        else:
            return "A", code
    
    # 美股字母代码（如 AAPL / NVDA / BRK.B / BRK-B）
    import re as _re
    if _re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,7}", code):
        return "US", f"{code}.US"

    # 无法识别
    return "UNKNOWN", code


def validate_stock_code(code: str) -> Tuple[bool, str]:
    """
    验证股票代码是否有效
    返回: (is_valid, formatted_code_or_error)
    """
    market, formatted = parse_stock_code(code)
    
    if market == "HK":
        num_part = formatted.split('.')[0]
        if num_part.isdigit() and len(num_part) in [4, 5]:
            return True, formatted
        else:
            return False, f"无效港股代码: {code}，应为4-5位数字"
    elif market == "SZ":
        num_part = formatted.split('.')[0]
        if num_part.isdigit() and len(num_part) == 6:
            return True, formatted
        else:
            return False, f"无效深市代码: {code}，应为6位数字"
    elif market == "SH":
        num_part = formatted.split('.')[0]
        if num_part.isdigit() and len(num_part) == 6:
            return True, formatted
        else:
            return False, f"无效沪市代码: {code}，应为6位数字"
    elif market == "US":
        num_part = formatted.split('.')[0]
        if num_part and len(num_part) <= 8:
            return True, formatted
        return False, f"无效美股代码: {code}"
    else:
        return False, f"无法识别股票代码: {code}，请检查后重试"


# ==================== 免登录浏览 + 操作弹窗登录 ====================

_ORIG_ST_BUTTON = st.button


def _apply_sign_in(user_id, user_email, access_token, refresh_token, action_hint=""):
    """登录成功后统一写入 session_state 并刷新页面"""
    st.session_state.authenticated = True
    st.session_state.user_id = user_id
    st.session_state.user_email = user_email
    st.session_state.access_token = access_token
    st.session_state.refresh_token = refresh_token
    st.session_state.token_expiry = time.time() + 3600
    st.session_state.show_paywall = False
    if action_hint:
        st.session_state["pending_action"] = action_hint
    st.rerun()


def _auth_submit_button(label: str, key: str):
    """提交按钮在处理期间禁用，避免用户连续点击重复请求。"""
    busy_key = f"_auth_busy_{key}"
    def mark_busy():
        st.session_state[busy_key] = True
    clicked = st.button(
        label,
        type="primary",
        use_container_width=True,
        disabled=bool(st.session_state.get(busy_key)),
        on_click=mark_busy,
        key=f"_auth_btn_{key}",
    )
    return clicked, busy_key


def _auth_progress_ui(title: str):
    """登录/改密使用普通按钮，确保进度条和状态在请求期间实时显示。"""
    bar = st.progress(0, text=title)
    status = st.status(title, expanded=True)
    def update(percent, label):
        bar.progress(percent, text=label)
        status.update(label=label)
    return status, update


@st.dialog("🔑 修改密码")
def _open_change_password_dialog():
    """已登录用户自助修改密码"""
    st.caption(f"当前账号：{st.session_state.get('user_email', '')}")
    st.caption("进度条会显示当前处理步骤，请等待完成，不要重复点击。")
    cur = st.text_input("当前密码", type="password", key="chg_pwd_cur")
    new = st.text_input("新密码（至少 6 位）", type="password", key="chg_pwd_new")
    confirm = st.text_input("确认新密码", type="password", key="chg_pwd_confirm")
    submitted, busy_key = _auth_submit_button("确认修改", "change_password")
    if submitted or st.session_state.get(busy_key):
        if not cur or not new:
            st.session_state[busy_key] = False
            st.warning("请填写当前密码与新密码")
        elif new != confirm:
            st.session_state[busy_key] = False
            st.warning("两次输入的新密码不一致")
        elif len(new) < 6:
            st.session_state[busy_key] = False
            st.warning("新密码长度至少 6 位")
        else:
            status, update = _auth_progress_ui("正在修改密码…")
            ok, msg = change_password(cur, new, progress=update)
            st.session_state[busy_key] = False
            status.update(state="complete" if ok else "error", label="修改完成" if ok else "修改未完成")
            if ok:
                st.success(msg)
            else:
                st.error(msg)


@st.dialog("🔑 忘记密码")
def _open_forgot_password_dialog():
    """未登录用户通过邮箱接收重置密码链接"""
    st.caption("输入注册邮箱，系统会发送一封重置密码邮件；按邮件内链接设置新密码后即可登录。")
    st.caption("邮件服务通常几秒内响应，慢时可能需要 20–30 秒。提交后请等待，不要连续点击。")
    email = st.text_input("注册邮箱", key="forgot_pwd_email")
    submitted, busy_key = _auth_submit_button("发送重置邮件", "forgot_dialog")
    if submitted or st.session_state.get(busy_key):
        status, update = _auth_progress_ui("正在发送重置邮件…")
        ok, msg = request_password_reset(email, progress=update)
        st.session_state[busy_key] = False
        status.update(state="complete" if ok else "error", label="邮件已发送" if ok else "发送未完成")
        if ok:
            st.success(msg)
        else:
            st.error(msg)
    st.caption(f"若邮件未收到（含垃圾邮件），请联系管理员：{ADMIN_EMAIL}")


@st.dialog("🔐 登录 / 注册")
def _open_login_dialog(action_hint: str = ""):
    """游客点击需登录的操作时弹出的登录窗口（复用 sign_in / sign_up）"""
    if action_hint:
        st.caption(f"登录后即可使用「{action_hint}」功能，您的个人配置将自动同步。")
    st.caption("提交后请等待验证完成，不要重复点击。")
    tab_login, tab_reg, tab_forgot = st.tabs([t()["login_btn"], t()["register"], "忘记密码"])
    with tab_login:
        email = st.text_input(t()["email"], key="dlg_login_email")
        password = st.text_input(t()["password"], type="password", key="dlg_login_pwd")
        submitted, busy_key = _auth_submit_button(t()["login_btn"], "dialog_login")
        if submitted or st.session_state.get(busy_key):
            if not email or not password:
                st.session_state[busy_key] = False
                st.warning("请填写邮箱和密码")
            else:
                status, update = _auth_progress_ui("正在登录…")
                success, msg, user_id, user_email, access_token, refresh_token = sign_in(email, password, progress=update)
                st.session_state[busy_key] = False
                status.update(state="complete" if success else "error", label="登录成功" if success else "登录未完成")
                if success:
                    _apply_sign_in(user_id, user_email, access_token, refresh_token, action_hint)
                else:
                    st.error(msg)
    with tab_reg:
        with st.form("dlg_register_form", border=False):
            email = st.text_input(t()["email"], key="dlg_reg_email")
            password = st.text_input(t()["password"], type="password", key="dlg_reg_pwd")
            confirm = st.text_input(t()["confirm_password"], type="password", key="dlg_reg_confirm")
            submitted = st.form_submit_button(t()["register_btn"], type="primary", use_container_width=True)
            if submitted:
                if not email or not password:
                    st.warning("请填写邮箱和密码")
                elif password != confirm:
                    st.warning("两次输入的密码不一致")
                elif len(password) < 6:
                    st.warning("密码长度至少6位")
                else:
                    with st.spinner("注册中..."):
                        success, msg, user_id = sign_up(email, password)
                        if success:
                            st.success(msg + "，请切换到「登录」标签登录")
                        else:
                            st.error(msg)
    with tab_forgot:
        st.caption("输入注册邮箱，系统会发送重置密码邮件；按邮件内链接设置新密码。")
        email = st.text_input(t()["email"], key="dlg_forgot_email")
        submitted, busy_key = _auth_submit_button("发送重置邮件", "forgot_tab")
        if submitted or st.session_state.get(busy_key):
            status, update = _auth_progress_ui("正在发送重置邮件…")
            ok, msg = request_password_reset(email, progress=update)
            st.session_state[busy_key] = False
            status.update(state="complete" if ok else "error", label="邮件已发送" if ok else "发送未完成")
            if ok:
                st.success(msg)
            else:
                st.error(msg)
        st.caption(f"若邮件未收到（含垃圾邮件），请联系管理员：{ADMIN_EMAIL}")


def guard_button(label, *args, **kwargs):
    """
    需登录的操作按钮：游客点击时弹出登录窗口且不执行操作；
    已登录用户点击行为与 st.button 完全一致。
    """
    clicked = _ORIG_ST_BUTTON(label, *args, **kwargs)
    if clicked and not st.session_state.get("authenticated"):
        _open_login_dialog(str(label))
        return False
    return clicked


# ==================== 登录/注册UI组件 ====================

def render_login_form():
    query_params = st.query_params
    
    # 支付回跳：必须校验 Stripe session，禁止仅凭 URL 参数假装升级成功
    if "session_id" in query_params:
        handle_stripe_callback()
    elif "payment_success" in query_params:
        st.info("检测到旧版支付回跳参数。请重新完成支付，或联系管理员核实订阅状态。")
        st.query_params.clear()
    
    #"""显示登录表单"""
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.markdown(f"<h1 style='text-align: center;'>{t()['app_title']}</h1>", unsafe_allow_html=True)
        st.caption("登录验证通常几秒内完成；提交后请等待，不要重复点击。")
        
        email = st.text_input(t()["email"], key="login_email")
        password = st.text_input(t()["password"], type="password", key="login_password")
        submitted, busy_key = _auth_submit_button(t()["login_btn"], "main_login")
        if submitted or st.session_state.get(busy_key):
            if not email or not password:
                st.session_state[busy_key] = False
                st.warning("请填写邮箱和密码")
            else:
                status, update = _auth_progress_ui("正在登录…")
                success, msg, user_id, user_email, access_token, refresh_token = sign_in(email, password, progress=update)
                st.session_state[busy_key] = False
                status.update(state="complete" if success else "error", label="登录成功" if success else "登录未完成")
                if success:
                    _apply_sign_in(user_id, user_email, access_token, refresh_token)
                else:
                    st.error(msg)
        
        col1, col2 = st.columns(2)
        with col1:
            if st.button(t()["register"], use_container_width=True):
                st.session_state.show_register = True
                st.rerun()
        with col2:
            if st.button("忘记密码？", use_container_width=True):
                _open_forgot_password_dialog()


def render_register_form():
    """显示注册表单"""
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.markdown(f"<h2 style='text-align: center;'>{t()['register']}</h2>", unsafe_allow_html=True)
        
        with st.form("register_form", border=True):
            email = st.text_input(t()["email"], key="reg_email")
            password = st.text_input(t()["password"], type="password", key="reg_password")
            confirm = st.text_input(t()["confirm_password"], type="password", key="reg_confirm")
            submitted = st.form_submit_button(t()["register_btn"], type="primary", use_container_width=True)
            
            if submitted:
                if not email or not password:
                    st.warning("请填写邮箱和密码")
                elif password != confirm:
                    st.warning("两次输入的密码不一致")
                elif len(password) < 6:
                    st.warning("密码长度至少6位")
                else:
                    with st.spinner("注册中..."):
                        success, msg, user_id = sign_up(email, password)
                        if success:
                            st.success(msg)
                            st.session_state.show_register = False
                            st.rerun()
                        else:
                            st.error(msg)
        
        if st.button(t()["back_to_login"], use_container_width=True):
            st.session_state.show_register = False
            st.rerun()


def render_admin_login_form():
    """显示管理员登录表单"""
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        st.markdown("<h2 style='text-align: center;'>管理员登录</h2>", unsafe_allow_html=True)
        
        with st.form("admin_login_form", border=True):
            username = st.text_input("用户名", key="admin_username")
            password = st.text_input("密码", type="password", key="admin_password")
            submitted = st.form_submit_button("登录", type="primary", use_container_width=True)
            
            if submitted:
                if check_admin_login(username, password):
                    st.session_state.admin_previous_user_id = st.session_state.get("user_id")
                    st.session_state.admin_previous_user_email = st.session_state.get("user_email")
                    st.session_state.admin_previous_access_token = st.session_state.get("access_token")
                    st.session_state.admin_previous_refresh_token = st.session_state.get("refresh_token")
                    
                    st.session_state.admin_mode = True
                    st.session_state.show_admin_login = False
                    st.session_state.authenticated = True
                    st.session_state.user_id = "admin"
                    st.session_state.user_email = ADMIN_EMAIL
                    st.rerun()
                else:
                    st.error("用户名或密码错误")
        
        if st.button("返回用户登录", use_container_width=True):
            st.session_state.show_admin_login = False
            st.rerun()


print("第2部分加载完成（已添加实操池操作函数）")
print("=" * 60)
# ============================================================
# ============================================================
# 第3部分：评分引擎（技术指标计算、板块热度、个股评分）
#         + 掘金下单函数 + Stripe支付函数 + 用户回测参数保存
# 修复内容：
# - 修复 run_real_backtest 函数中的日期比较错误
# - 保留所有其他函数不变
# - 添加用户回测参数保存/加载函数
# ============================================================

# ==================== Tushare 数据获取 ====================
def get_stock_daily(ts_code: str, days: int = 120) -> pd.DataFrame:
    """获取股票或指数日线数据：A股走 Tushare，港美股走东财公开日线（会话级缓存）"""
    ck = f"daily_{ts_code}_{days}"
    hit = _get_session_cache(ck)
    if hit is not None:
        return hit.copy()
    if mp.market_of_code(ts_code) != "A股":
        rows = mdata.em_kline(ts_code, days=days)
        df = pd.DataFrame(rows) if rows else pd.DataFrame()
    else:
        df = _get_stock_daily_uncached(ts_code, days)
    _set_session_cache(ck, df)
    return df


# 各市场大盘指数：A股走 Tushare；港美股走东财公开日线（secid 恒指100.HSI / 标普500 100.SPX）
MARKET_INDEX_MAP = {
    "A股": ("上证指数", "000001.SH", None),
    "港股": ("恒生指数", "100.HSI", "100.HSI"),
    "美股": ("标普500", "100.SPX", "100.SPX"),
}


def _get_market_index_daily(market: str, days: int = 120) -> pd.DataFrame:
    """按市场返回大盘指数日线；失败返回空 DataFrame，绝不使用模拟值"""
    index_name, code, secid = MARKET_INDEX_MAP.get(market, MARKET_INDEX_MAP["A股"])
    if secid is None:
        return get_stock_daily(code, days=days)
    ck = f"index_daily_{secid}_{days}"
    hit = _get_session_cache(ck)
    if hit is not None:
        return hit.copy()
    try:
        beg = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
        url = (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid={secid}&klt=101&fqt=1&beg={beg}&end=20500101"
            "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
        )
        resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        j = resp.json() or {}
        klines = ((j.get("data") or {}).get("klines") or [])
        rows = []
        for line in klines:
            p = str(line).split(",")
            if len(p) >= 6:
                rows.append({"date": p[0], "open": float(p[1]), "close": float(p[2]),
                             "high": float(p[3]), "low": float(p[4]), "volume": float(p[5])})
        df = pd.DataFrame(rows)
    except Exception as e:
        print(f"获取{index_name}日线失败: {str(e)[:120]}")
        df = pd.DataFrame()
    _set_session_cache(ck, df)
    return df


@tushare_request_with_retry
def _get_stock_daily_uncached(ts_code: str, days: int = 120) -> pd.DataFrame:
    """获取股票或指数日线数据（实际请求）"""
    if not TUSHARE_AVAILABLE or TUSHARE_PRO is None:
        return pd.DataFrame()  # 返回空 DataFrame，不是 None
    
    try:
        end_date = get_beijing_trade_date()
        start_date = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
        
        # 判断是否为指数代码
        index_code_map = {
            "000001.SH": "000001.SH",
        }
        
        if ts_code in index_code_map:
            real_code = index_code_map[ts_code]
            df = TUSHARE_PRO.index_daily(ts_code=real_code, start_date=start_date, end_date=end_date)
            if df is not None and not df.empty:
                df = df.sort_values('trade_date')
                df = df.rename(columns={'trade_date': 'date'})
                df['volume'] = 0
                return df
            else:
                return pd.DataFrame()  # 返回空 DataFrame
        else:
            df = TUSHARE_PRO.daily(ts_code=ts_code, start_date=start_date, end_date=end_date)
            if df is not None and not df.empty:
                df = df.sort_values('trade_date')
                df = df.rename(columns={'trade_date': 'date', 'vol': 'volume'})
                return df
            else:
                return pd.DataFrame()  # 返回空 DataFrame
        
    except Exception as e:
        print(f"获取数据失败 {ts_code}: {e}")
        return pd.DataFrame()  # 返回空 DataFrame，不是 None


# ==================== 实时盘中行情（Tushare rt_k） ====================
def is_trading_now(market: str = None) -> bool:
    """当前是否处于指定市场（默认当前选择市场）交易时段"""
    return mp.is_trading_now(market or current_market(), now=get_beijing_time())


def get_realtime_quotes(ts_codes, cache_seconds: int = 30) -> pd.DataFrame:
    """
    获取实时/延时行情：A股走 Tushare rt_k，港美股走东财延时行情。
    - 交易时段：盘中最新快照；非交易时段：最近一次收盘快照。
    - 按请求的股票集合缓存 cache_seconds 秒，避免触发接口限频。
    - 无权限/失败：返回空 DataFrame，由调用方降级，绝不使用伪造价格。
    返回字段: ts_code, name, pre_close, open, high, low, close(现价), vol, amount, pct_chg, turnover_rate, volume_ratio
    """
    if isinstance(ts_codes, str):
        ts_codes = [ts_codes]
    norm = [mp.normalize_code(c) for c in ts_codes if c]
    non_a = [c for c in norm if mp.market_of_code(c) != "A股"]
    a_codes = sorted(set(c for c in norm if mp.market_of_code(c) == "A股"))
    frames = []
    if non_a:
        qs = mdata.em_quotes(non_a)
        rows = []
        for code, q in qs.items():
            rows.append({
                "ts_code": code, "name": q["name"], "pre_close": q["prev_close"],
                "open": q["open"], "high": q["high"], "low": q["low"],
                "close": q["close"], "vol": q["vol"], "amount": q["amount"],
                "pct_chg": q["pct"], "turnover_rate": q["turnover_rate"],
                "volume_ratio": q["volume_ratio"],
            })
        if rows:
            frames.append(pd.DataFrame(rows))
    if a_codes:
        if TUSHARE_AVAILABLE and TUSHARE_PRO is not None:
            try:
                cache = st.session_state.get("_rt_quote_cache")
                if (cache and time.time() - cache.get("ts", 0) < cache_seconds
                        and set(a_codes).issubset(set(cache.get("codes", [])))):
                    frames.append(cache["df"].copy())
                else:
                    df_a = TUSHARE_PRO.rt_k(ts_code=",".join(a_codes))
                    if df_a is not None and not df_a.empty:
                        try:
                            st.session_state["_rt_quote_cache"] = {
                                "ts": time.time(), "codes": a_codes, "df": df_a.copy()
                            }
                        except Exception:
                            pass
                        frames.append(df_a)
            except Exception:
                pass
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def get_realtime_price(ts_code: str) -> Optional[float]:
    """取单只股票现价；不可用返回 None（调用方必须降级，禁止使用假价格）"""
    df = get_realtime_quotes([ts_code])
    if df.empty:
        return None
    row = df[df["ts_code"] == ts_code] if "ts_code" in df.columns else df
    if row.empty:
        return None
    try:
        price = float(row.iloc[0].get("close", 0))
        return price if price > 0 else None
    except (ValueError, TypeError):
        return None


def get_sector_performance() -> pd.DataFrame:
    """
    获取预置板块的实时表现
    返回: DataFrame包含板块名称、涨跌幅、领涨股等
    """
    if not TUSHARE_AVAILABLE or TUSHARE_PRO is None:
        # 数据源不可用时返回空表，绝不用随机数伪造涨跌幅误导用户
        return pd.DataFrame(columns=["板块", "涨跌幅", "领涨股"])
    
    data = []
    for sector_name, sector_info in HOT_SECTORS.items():
        try:
            performances = []
            sector_stocks = sector_info["stocks"]
            
            for ts_code in sector_stocks:
                df = get_stock_daily(ts_code, days=5)
                if not df.empty and len(df) >= 2:
                    latest_close = df['close'].iloc[-1]
                    prev_close = df['close'].iloc[-2]
                    change_pct = (latest_close - prev_close) / prev_close * 100
                    performances.append(change_pct)
            
            if performances:
                avg_change = np.mean(performances)
                max_idx = np.argmax(performances)
                leader = sector_info["names"][max_idx] if max_idx < len(sector_info["names"]) else sector_info["names"][0]
            else:
                avg_change = 0
                leader = sector_info["names"][0]
            
            data.append({
                "板块": sector_name,
                "涨跌幅": round(avg_change, 2),
                "领涨股": leader
            })
        except Exception as e:
            print(f"获取板块{sector_name}表现失败: {e}")
            data.append({
                "板块": sector_name,
                "涨跌幅": 0,
                "领涨股": sector_info["names"][0]
            })
    
    return pd.DataFrame(data)


# ==================== 用户回测参数操作 ====================

def get_user_backtest_settings(user_id: str, access_token: str = None) -> Dict:
    """
    获取用户保存的回测参数
    返回: {"tech_weights": {...}, "buy_threshold": 70, "sell_threshold": 40, ...}
    """
    if not user_id or user_id == "admin":
        return {
            "tech_weights": TECH_WEIGHTS.copy(),
            "buy_threshold": 70,
            "sell_threshold": 40,
            "max_hold_days": 0,
            "position_pct": 100,
            "max_positions": 3,
            "backtest_days": 365
        }
    
    try:
        headers = get_supabase_headers(use_secret=True)
        url = f"{SUPABASE_URL}/rest/v1/user_backtest_settings?user_id=eq.{user_id}"
        response = requests.get(url, headers=headers)
        
        if response.status_code == 200 and response.json():
            data = response.json()[0]
            tech_weights = data.get("tech_weights", {})
            # 确保所有权重键都存在
            for key in TECH_WEIGHTS.keys():
                if key not in tech_weights:
                    tech_weights[key] = TECH_WEIGHTS[key]
            
            return {
                "tech_weights": tech_weights,
                "buy_threshold": data.get("buy_threshold", 70),
                "sell_threshold": data.get("sell_threshold", 40),
                "max_hold_days": data.get("max_hold_days", 0),
                "position_pct": data.get("position_pct", 100),
                "max_positions": data.get("max_positions", 3),
                "backtest_days": data.get("backtest_days", 365)
            }
    except Exception as e:
        print(f"获取用户回测参数失败: {e}")
    
    return {
        "tech_weights": TECH_WEIGHTS.copy(),
        "buy_threshold": 70,
        "sell_threshold": 40,
        "max_hold_days": 0,
        "position_pct": 100,
        "max_positions": 3,
        "backtest_days": 365
    }


def save_user_backtest_settings(user_id: str, settings: Dict, access_token: str = None) -> bool:
    """
    保存用户回测参数
    settings: {"tech_weights": {...}, "buy_threshold": 70, ...}
    """
    if not user_id or user_id == "admin":
        return False
    
    try:
        headers = get_supabase_headers(use_secret=True)
        check_url = f"{SUPABASE_URL}/rest/v1/user_backtest_settings?user_id=eq.{user_id}"
        check_response = requests.get(check_url, headers=headers)
        
        data = {
            "user_id": user_id,
            "tech_weights": settings.get("tech_weights", TECH_WEIGHTS),
            "buy_threshold": settings.get("buy_threshold", 70),
            "sell_threshold": settings.get("sell_threshold", 40),
            "max_hold_days": settings.get("max_hold_days", 0),
            "position_pct": settings.get("position_pct", 100),
            "max_positions": settings.get("max_positions", 3),
            "backtest_days": settings.get("backtest_days", 365),
            "updated_at": datetime.now().isoformat()
        }
        
        if check_response.status_code == 200 and check_response.json():
            url = f"{SUPABASE_URL}/rest/v1/user_backtest_settings?user_id=eq.{user_id}"
            response = requests.patch(url, headers=headers, json=data)
        else:
            url = f"{SUPABASE_URL}/rest/v1/user_backtest_settings"
            response = requests.post(url, headers=headers, json=data)
        
        return response.status_code in [200, 201, 204]
    except Exception as e:
        print(f"保存用户回测参数失败: {e}")
        return False


def reset_user_backtest_settings(user_id: str, access_token: str = None) -> bool:
    """重置用户回测参数到默认值"""
    default_settings = {
        "tech_weights": TECH_WEIGHTS.copy(),
        "buy_threshold": 70,
        "sell_threshold": 40,
        "max_hold_days": 0,
        "position_pct": 100,
        "max_positions": 3,
        "backtest_days": 365
    }
    return save_user_backtest_settings(user_id, default_settings, access_token)


# ==================== 技术指标计算 ====================

def calculate_macd(df: pd.DataFrame, fast=12, slow=26, signal=9) -> Dict:
    """计算MACD指标"""
    if df.empty or len(df) < slow:
        return {"macd": 0, "signal": 0, "histogram": 0, "signal_level": "neutral", "score": 50}
    
    close = df['close'].values
    
    def ema(data, period):
        alpha = 2 / (period + 1)
        result = np.zeros_like(data)
        result[0] = data[0]
        for i in range(1, len(data)):
            result[i] = alpha * data[i] + (1 - alpha) * result[i-1]
        return result
    
    ema_fast = ema(close, fast)
    ema_slow = ema(close, slow)
    macd_line = ema_fast - ema_slow
    signal_line = ema(macd_line, signal)
    histogram = macd_line - signal_line
    
    if macd_line[-1] > signal_line[-1] and macd_line[-2] <= signal_line[-2]:
        signal_level = "golden_cross"
        score = 100
    elif macd_line[-1] < signal_line[-1] and macd_line[-2] >= signal_line[-2]:
        signal_level = "death_cross"
        score = 0
    elif macd_line[-1] > 0 and signal_line[-1] > 0:
        signal_level = "bullish"
        score = 75
    elif macd_line[-1] < 0 and signal_line[-1] < 0:
        signal_level = "bearish"
        score = 25
    else:
        signal_level = "neutral"
        score = 50
    
    return {
        "macd": macd_line[-1],
        "signal": signal_line[-1],
        "histogram": histogram[-1],
        "signal_level": signal_level,
        "score": score
    }


def calculate_kdj(df: pd.DataFrame, n=9, m1=3, m2=3) -> Dict:
    """计算KDJ指标"""
    # 默认返回值
    default_result = {"k": 50.0, "d": 50.0, "j": 50.0, "signal_level": "neutral", "score": 50}
    
    if df.empty or len(df) < n:
        return default_result
    
    try:
        low = df['low'].values
        high = df['high'].values
        close = df['close'].values
        
        k_values = []
        d_values = []
        
        for i in range(len(df)):
            if i < n - 1:
                k_values.append(50.0)
                d_values.append(50.0)
                continue
            
            low_n = min(low[i-n+1:i+1])
            high_n = max(high[i-n+1:i+1])
            if high_n != low_n:
                rsv = (close[i] - low_n) / (high_n - low_n) * 100
            else:
                rsv = 50.0
            
            if i == n - 1:
                k = 50.0
                d = 50.0
            else:
                k = (2/3) * k_values[-1] + (1/3) * rsv
                d = (2/3) * d_values[-1] + (1/3) * k
            
            k_values.append(k)
            d_values.append(d)
        
        k = k_values[-1]
        d = d_values[-1]
        j = 3 * k - 2 * d
        
        if k < 20 and d < 20 and k > d:
            signal_level = "oversold_golden"
            score = 100
        elif k > 80 and d > 80 and k < d:
            signal_level = "overbought_death"
            score = 0
        elif k > d:
            signal_level = "bullish"
            score = 70
        else:
            signal_level = "bearish"
            score = 30
        
        return {
            "k": float(k),
            "d": float(d),
            "j": float(j),
            "signal_level": signal_level,
            "score": score
        }
    except Exception as e:
        print(f"KDJ计算错误: {e}")
        return default_result


def calculate_bollinger_bands(df: pd.DataFrame, period=20, std_dev=2) -> Dict:
    """计算布林带"""
    if df.empty or len(df) < period:
        return {"upper": 0, "middle": 0, "lower": 0, "position": 0.5, "signal_level": "neutral", "score": 50}
    
    close = df['close'].values
    middle = np.mean(close[-period:])
    std = np.std(close[-period:])
    
    upper = middle + std_dev * std
    lower = middle - std_dev * std
    current = close[-1]
    
    if upper > lower:
        position = (current - lower) / (upper - lower)
    else:
        position = 0.5
    
    if current > upper:
        signal_level = "above_upper"
        score = 80
    elif current < lower:
        signal_level = "below_lower"
        score = 20
    elif position > 0.7:
        signal_level = "near_upper"
        score = 70
    elif position < 0.3:
        signal_level = "near_lower"
        score = 30
    else:
        signal_level = "neutral"
        score = 50
    
    return {"upper": upper, "middle": middle, "lower": lower, 
            "position": position, "signal_level": signal_level, "score": score}


def calculate_rsi(df: pd.DataFrame, period=14) -> Dict:
    """计算RSI指标"""
    if df.empty or len(df) < period + 1:
        return {"rsi": 50, "signal_level": "neutral", "score": 50}
    
    close = df['close'].values
    gains = []
    losses = []
    
    for i in range(1, len(close)):
        diff = close[i] - close[i-1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    
    avg_gain = np.mean(gains[-period:])
    avg_loss = np.mean(losses[-period:])
    
    if avg_loss == 0:
        rsi = 100
    else:
        rs = avg_gain / avg_loss
        rsi = 100 - (100 / (1 + rs))
    
    if rsi > 70:
        signal_level = "overbought"
        score = 30
    elif rsi < 30:
        signal_level = "oversold"
        score = 80
    else:
        signal_level = "neutral"
        score = 50 + (50 - abs(rsi - 50)) / 2
    
    return {"rsi": rsi, "signal_level": signal_level, "score": score}


def calculate_volume_price(df: pd.DataFrame) -> Dict:
    """计算量价配合度"""
    if df.empty or len(df) < 5:
        return {"score": 50, "signal_level": "neutral"}
    
    price_change = df['close'].pct_change().values[-5:]
    volume_change = df['volume'].pct_change().values[-5:]
    
    scores = []
    for i in range(len(price_change)):
        if np.isnan(price_change[i]) or np.isnan(volume_change[i]):
            continue
        if price_change[i] > 0:
            if volume_change[i] > 0:
                scores.append(100)
            else:
                scores.append(30)
        else:
            if volume_change[i] < 0:
                scores.append(70)
            else:
                scores.append(40)
    
    if not scores:
        return {"score": 50, "signal_level": "neutral"}
    
    avg_score = np.mean(scores)
    
    if avg_score > 60:
        signal_level = "bullish"
    elif avg_score < 40:
        signal_level = "bearish"
    else:
        signal_level = "neutral"
    
    return {"score": avg_score, "signal_level": signal_level}


def calculate_technical_score(df: pd.DataFrame, tech_weights: Dict = None) -> Dict:
    """
    计算综合技术指标得分（0-100）
    支持自定义权重
    """
    if df.empty:
        return {"score": 50, "level": "D", "details": {}}
    
    if tech_weights is None:
        tech_weights = TECH_WEIGHTS
    
    details = {}
    
    macd = calculate_macd(df)
    details["macd"] = macd["score"]
    
    kdj = calculate_kdj(df)
    details["kdj"] = kdj["score"]
    
    boll = calculate_bollinger_bands(df)
    details["boll"] = boll["score"]
    
    rsi = calculate_rsi(df)
    details["rsi"] = rsi["score"]
    
    vp = calculate_volume_price(df)
    details["volume_price"] = vp["score"]
    
    total_score = (
        macd["score"] * tech_weights.get("macd", 0.25) +
        kdj["score"] * tech_weights.get("kdj", 0.20) +
        boll["score"] * tech_weights.get("boll", 0.20) +
        rsi["score"] * tech_weights.get("rsi", 0.15) +
        vp["score"] * tech_weights.get("volume_price", 0.20)
    )
    
    level = "D"
    for lvl, config in SIGNAL_LEVELS.items():
        if total_score >= config["min_score"]:
            level = lvl
            break
    
    return {
        "score": round(total_score, 2),
        "level": level,
        "details": details
    }

# ==================== 完整评分引擎（板块热度 + 龙头识别 + 技术指标 + 长短期趋势） ====================

def calculate_sector_heat_score(sector_code: str = None, sector_name: str = None) -> float:
    """
    计算板块热度得分（占综合评分 40%）。
    真实因子（来自 Tushare dc_index 概念板块当日行情）：
      - 板块涨跌幅 pct_change  35%
      - 板块内涨跌家数比 up_num/(up_num+down_num)  25%
      - 板块换手率 turnover_rate（横向分位）  20%
      - 板块总成交额/市值活跃度 total_mv  20%
    接口不可用时使用缓存表降级，最后才返回中性分 50，绝不再用硬编码假分数。
    """
    final_name = sector_name if sector_name else sector_code
    if not final_name:
        return 50.0

    # 1) 优先用当日真实的 dc_index 数据计算
    if TUSHARE_AVAILABLE and TUSHARE_PRO is not None:
        try:
            trade_date = get_beijing_trade_date()
            df = TUSHARE_PRO.dc_index(trade_date=trade_date, idx_type='概念板块')
            if df is None or df.empty:
                # 当日尚未入库（如盘前/周末），回退最近交易日
                df = TUSHARE_PRO.dc_index(trade_date=get_beijing_trade_date(1), idx_type='概念板块')
            if df is not None and not df.empty:
                hit = None
                if 'name' in df.columns:
                    exact = df[df['name'].astype(str) == str(final_name)]
                    if not exact.empty:
                        hit = exact.iloc[0]
                    else:
                        fuzzy = df[df['name'].astype(str).str.contains(str(final_name), na=False)]
                        if fuzzy.empty:
                            fuzzy = df[df['name'].astype(str).apply(
                                lambda x: str(final_name) in str(x) or str(x) in str(final_name))]
                        if not fuzzy.empty:
                            hit = fuzzy.iloc[0]
                if hit is not None:
                    # 涨跌幅分：[-5%, +5%] 线性映射到 [0,100]
                    pct = float(hit.get('pct_change', 0) or 0)
                    pct_score = min(100.0, max(0.0, (pct + 5) / 10 * 100))

                    # 涨跌家数比分
                    up = float(hit.get('up_num', 0) or 0)
                    down = float(hit.get('down_num', 0) or 0)
                    breadth = up / (up + down) if (up + down) > 0 else 0.5
                    breadth_score = breadth * 100

                    # 换手率横向分位（相对全部概念板块）
                    tr = float(hit.get('turnover_rate', 0) or 0)
                    if 'turnover_rate' in df.columns and len(df) > 1:
                        tr_pct = (pd.to_numeric(df['turnover_rate'], errors='coerce').fillna(0) <= tr).mean() * 100
                    else:
                        tr_pct = 50.0

                    # 板块市值活跃度横向分位
                    mv = float(hit.get('total_mv', 0) or 0)
                    if 'total_mv' in df.columns and len(df) > 1:
                        mv_pct = (pd.to_numeric(df['total_mv'], errors='coerce').fillna(0) <= mv).mean() * 100
                    else:
                        mv_pct = 50.0

                    score = pct_score * 0.35 + breadth_score * 0.25 + tr_pct * 0.20 + mv_pct * 0.20
                    return round(min(100.0, max(0.0, score)), 2)
        except Exception:
            pass

    # 2) 降级：使用 Supabase 缓存表（每日由 sync_hot_sectors_to_db 更新）
    try:
        headers = {
            "apikey": SUPABASE_SECRET_KEY,
            "Authorization": f"Bearer {SUPABASE_SECRET_KEY}",
            "Content-Type": "application/json"
        }
        url = f"{SUPABASE_URL}/rest/v1/sector_cache?name=eq.{encode_supabase_eq(final_name)}&select=hot_score"
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code == 200 and resp.json():
            return round(float(resp.json()[0].get('hot_score', 50)), 2)
    except Exception:
        pass

    # 3) 最后才返回中性分，并明确标注为无数据
    return 50.0
#------------------

def calculate_leader_score(stock_code: str, sector_name: str = None) -> float:
    """
    计算龙头识别得分
    权重：占综合评分的 30%
    从数据库缓存动态读取（每日更新）
    """
    """
    真实因子（Tushare daily_basic + 板块内横向排名）：
      - 总市值 total_mv：板块内分位 40%（龙头＝大市值）
      - 换手率 turnover_rate：板块内分位 25%（活跃度）
      - 量比 volume_ratio：板块内分位 20%
      - 相对强度（近5日涨幅）15%
    接口不可用时回退缓存排名，最后返回中性分 50。
    """
    if not TUSHARE_AVAILABLE or TUSHARE_PRO is None or not stock_code:
        return _leader_score_from_cache(stock_code, sector_name)

    try:
        trade_date = get_beijing_trade_date()
        df = TUSHARE_PRO.daily_basic(trade_date=trade_date, fields='ts_code,total_mv,turnover_rate,volume_ratio')
        if df is None or df.empty:
            df = TUSHARE_PRO.daily_basic(trade_date=get_beijing_trade_date(1),
                                         fields='ts_code,total_mv,turnover_rate,volume_ratio')

        # 限定在同板块成分股内比较，更贴近"板块龙头"定义
        universe = df
        if sector_name:
            try:
                members = get_sector_members_from_cache(sector_name, limit=80)
                member_codes = [m.get('stock_code') for m in members if m.get('stock_code')]
                if member_codes:
                    sub = df[df['ts_code'].isin(member_codes)]
                    if not sub.empty:
                        universe = sub
            except Exception:
                pass

        if universe is None or universe.empty or stock_code not in set(universe['ts_code']):
            return _leader_score_from_cache(stock_code, sector_name)

        def pct_rank(col):
            s = pd.to_numeric(universe[col], errors='coerce').fillna(0)
            if len(s) <= 1:
                return 50.0
            val = pd.to_numeric(universe.loc[universe['ts_code'] == stock_code, col], errors='coerce')
            if val.empty or pd.isna(val.iloc[0]):
                return 50.0
            return float((s <= val.iloc[0]).mean() * 100)

        mv_score = pct_rank('total_mv') * 0.40
        tr_score = pct_rank('turnover_rate') * 0.25
        vr_score = pct_rank('volume_ratio') * 0.20

        try:
            px = get_stock_daily(stock_code, days=12)
            rs_score = 50.0
            if px is not None and len(px) >= 5:
                ret5 = (float(px['close'].iloc[-1]) / float(px['close'].iloc[-5]) - 1) * 100
                rs_score = min(100.0, max(0.0, (ret5 + 10) / 20 * 100))
        except Exception:
            rs_score = 50.0

        score = mv_score + tr_score + vr_score + rs_score * 0.15
        return round(min(100.0, max(0.0, score)), 2)
    except Exception:
        return _leader_score_from_cache(stock_code, sector_name)


def _leader_score_from_cache(stock_code: str, sector_name: str) -> float:
    """降级：从缓存排名 / HOT_SECTORS 预置列表折算，不再打印调试日志"""
    try:
        if sector_name:
            members = get_sector_members_from_cache(sector_name, limit=50)
            if members:
                codes = [m.get('stock_code') for m in members]
                if stock_code in codes:
                    return round(100 * (1 - codes.index(stock_code) / len(codes)), 2)
        return get_leader_score_fallback(stock_code, sector_name)
    except Exception:
        return 50.0

def get_leader_score_fallback(stock_code: str, sector_name: str) -> float:
    """降级方案：从 HOT_SECTORS 预置数据读取"""
    if sector_name in HOT_SECTORS:
        sector_info = HOT_SECTORS[sector_name]
        stocks = sector_info.get("stocks", [])
        for idx, code in enumerate(stocks):
            if code == stock_code:
                score = 100 * (1 - idx / len(stocks))
                return round(score, 2)
    return 50.0

def calculate_trend_score(df: pd.DataFrame) -> float:
    """
    计算长短期趋势得分（10%权重）
    因子：
    - 长期趋势（30%）：MA60斜率
    - 波动率（15%）：历史波动率
    - 突破信号（30%）：近期放量突破
    - 短线动能（25%）：RSI + KDJ
    """
    if df.empty or len(df) < 60:
        return 50.0
    
    try:
        close = df['close'].values
        
        # 1. 长期趋势（30%）
        ma60 = df['close'].rolling(60).mean().iloc[-1]
        ma120 = df['close'].rolling(120).mean().iloc[-1] if len(df) >= 120 else ma60
        if ma120 > 0:
            ma_slope = (ma60 - ma120) / ma120 * 100
        else:
            ma_slope = 0
        trend_score = min(100, max(0, (ma_slope + 10) * 5))
        
        # 2. 波动率（15%）
        returns = close[-20:] / close[-21:-1] - 1 if len(close) > 21 else [0]
        volatility = np.std(returns) * np.sqrt(252) * 100
        volatility_score = min(100, max(0, 100 - volatility))  # 波动率越小分越高
        
        # 3. 突破信号（30%）
        volume = df['volume'].values
        if len(volume) >= 20:
            avg_volume = np.mean(volume[-20:-5])
            latest_volume = volume[-1]
            volume_ratio = latest_volume / avg_volume if avg_volume > 0 else 1
            break_score = min(100, volume_ratio * 50)
        else:
            break_score = 50
        
        # 4. 短线动能（25%）
        rsi_data = calculate_rsi(df)
        kdj_data = calculate_kdj(df)
        momentum_score = (rsi_data.get('score', 50) + kdj_data.get('score', 50)) / 2
        
        total_score = trend_score * 0.30 + volatility_score * 0.15 + break_score * 0.30 + momentum_score * 0.25
        return round(total_score, 2)
        
    except Exception as e:
        print(f"计算趋势得分失败: {e}")
        return 50.0

def calculate_full_score(
    ts_code: str, 
    sector_code: str = None, 
    sector_name: str = None,
    user_weights: Dict = None
) -> Dict:
    """
    完整评分引擎
    支持4层权重：板块热度、龙头识别、技术指标、长短期趋势
    """
    # 如果没有传入权重，使用默认值（个股分析风格）
    if user_weights is None:
        user_weights = DEFAULT_MODULE_WEIGHTS.copy()
    
    # 1. 板块热度得分
    sector_heat_score = calculate_sector_heat_score(sector_code, sector_name)
    
    # 2. 龙头识别得分
    leader_score = calculate_leader_score(ts_code, sector_name if sector_name else sector_code)
   
    # 3. 技术指标得分 + 趋势得分
    df = get_stock_daily(ts_code, days=120)
    
    if df is None or df.empty:
        tech_score = 50
        tech_details = {}
        trend_score = 50
    else:
        tech_sub_weights = user_weights.get("tech_weights", TECH_WEIGHTS)
        tech_result = calculate_technical_score(df, tech_sub_weights)
        tech_score = tech_result['score']
        tech_details = tech_result['details']
        trend_score = calculate_trend_score(df)
    
    # 4. 使用4层权重计算总分
    total_score = (
        sector_heat_score * user_weights.get("sector_heat", 0.25) +
        leader_score * user_weights.get("leader", 0.15) +
        tech_score * user_weights.get("technical", 0.40) +
        trend_score * user_weights.get("trend", 0.20)
    )
    
    # 确定等级
    level = "D"
    action = "观望"
    position = "0%"
    for lvl, config in SIGNAL_LEVELS.items():
        if total_score >= config["min_score"]:
            level = lvl
            action = config["action"]
            position = config["position"]
            break
    
    return {
        "total_score": round(total_score, 2),
        "level": level,
        "action": action,
        "position": position,
        "sector_heat_score": round(sector_heat_score, 2),
        "leader_score": round(leader_score, 2),
        "tech_score": round(tech_score, 2),
        "trend_score": round(trend_score, 2),
        "tech_details": tech_details,
        "user_weights": user_weights
    }

def get_stock_score(ts_code: str, stock_name: str = "", module_weights: Dict = None, sector_name: str = None) -> Dict:
    """
    获取个股综合评分（完整版：板块热度+龙头识别+技术指标+趋势）
    module_weights: 包含4层权重的字典（板块热度、龙头识别、技术指标、趋势）
    sector_name: 板块名称
    """
    import inspect
    # 如果没有传入模块权重，使用默认值（个股分析风格）
    if module_weights is None:
        module_weights = {
            "sector_heat": 0.25,
            "leader": 0.15,
            "technical": 0.40,
            "trend": 0.20,
            "tech_weights": TECH_WEIGHTS  # 技术指标子权重
        }
    elif "tech_weights" not in module_weights:
        # 如果模块权重中没有技术指标子权重，添加默认值
        module_weights["tech_weights"] = TECH_WEIGHTS
    
    result = calculate_full_score(ts_code, sector_name=sector_name, user_weights=module_weights)
    result["stock_code"] = ts_code
    result["stock_name"] = stock_name if stock_name else get_stock_name_from_tushare(ts_code)
    result["reasons"] = generate_score_reasons(result["total_score"])
    return result


def generate_score_reasons(score: float) -> str:
    """生成得分原因说明"""
    if score >= 85:
        return "技术指标共振（MACD金叉+KDJ低位+放量）"
    elif score >= 70:
        return "技术指标偏多，量价配合良好"
    elif score >= 55:
        return "符合基本筛选条件"
    elif score >= 40:
        return "技术指标偏空，建议等待"
    else:
        return "技术指标空头，建议回避"

#--------------
def score_batch_stocks(stock_list: List[Dict], module_weights: Dict = None) -> List[Dict]:
    """
    批量计算股票得分
    module_weights: 包含4层权重的字典
    """
    results = []
    for stock in stock_list:
        # 注意：这里的 stock 可能没有 sector_name 信息
        # 需要从数据库中获取该股票所属的板块
        sector_name = stock.get('sector_name')  # 尝试获取
        if not sector_name:
            # 如果 stock 中没有，尝试从 HOT_SECTORS 查找
            for sec_name, sec_info in HOT_SECTORS.items():
                if stock["code"] in sec_info.get("stocks", []):
                    sector_name = sec_name
                    break
        
        score_result = get_stock_score(stock["code"], stock.get("name", ""), module_weights=module_weights, sector_name=sector_name)
        results.append(score_result)
    return sorted(results, key=lambda x: x["total_score"], reverse=True)


# ==================== 掘金下单函数 ====================
# 下单函数统一定义在本文件后段（含风控校验）：此处的早期重复定义已删除。


# ==================== Stripe支付函数 ====================

def create_checkout_session(user_id: str, user_email: str, price_id: str) -> Tuple[Optional[str], Optional[str]]:
    """
    创建Stripe Checkout Session。
    返回: (session_url, error_message)
    """
    if not STRIPE_SECRET_KEY:
        return None, "Stripe密钥未配置"
    # 服务端校验 price_id，防止前端传入任意价格
    if price_id not in (STRIPE_PRICE_MONTHLY, STRIPE_PRICE_YEARLY) or not price_id:
        return None, "非法的价格方案"

    try:
        import stripe
        stripe.api_key = STRIPE_SECRET_KEY

        base_url = "https://stock-quant-strategy.streamlit.app"
        success_url = f"{base_url}?session_id={{CHECKOUT_SESSION_ID}}"
        cancel_url = f"{base_url}?canceled=true"

        session = stripe.checkout.Session.create(
            customer_email=user_email,
            client_reference_id=user_id,  # 服务端绑定用户，回调以此为准
            payment_method_types=['card'],
            line_items=[{'price': price_id, 'quantity': 1}],
            mode='subscription',
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={'user_id': user_id, 'price_id': price_id}
        )
        return session.url, None
    except Exception as e:
        return None, str(e)


def handle_stripe_callback():
    """
    处理Stripe支付回调。
    安全策略：
      1) 以服务端 STRIPE_SECRET_KEY 向 Stripe 拉取 session（前端 session_id 无法伪造支付状态）
      2) 校验 payment_status=paid 且 mode=subscription
      3) 校验 price_id 属于本系统配置的套餐
      4) 用户身份以服务端写入的 client_reference_id/metadata 为准，禁止前端传入
      5) 校验当前登录用户与 session 绑定用户一致，防止 A 的 session 升级 B 的账号
    """
    query_params = st.query_params
    if "session_id" not in query_params:
        return

    session_id = query_params["session_id"]
    try:
        import stripe
        stripe.api_key = STRIPE_SECRET_KEY
        session = stripe.checkout.Session.retrieve(session_id)

        # 1) 服务端确认支付状态与模式
        if session.get("payment_status") != "paid" or session.get("mode") != "subscription":
            st.info("支付尚未完成，请完成支付后刷新页面。")
            return

        # 2) 校验套餐价格合法性
        price_id = (session.get("metadata") or {}).get("price_id")
        if price_id not in (STRIPE_PRICE_MONTHLY, STRIPE_PRICE_YEARLY) or not price_id:
            st.error("支付套餐校验失败，请联系管理员。")
            return

        # 3) 用户身份只认服务端写入的字段
        session_user = session.get("client_reference_id") or (session.get("metadata") or {}).get("user_id")
        if not session_user or session_user == "admin":
            st.warning("支付成功，但用户信息验证失败，请联系管理员。")
            return

        # 4) 防止跨账号冒用：已登录用户必须与 session 绑定用户一致
        current_user = st.session_state.get("user_id")
        if current_user and current_user != session_user:
            st.error("支付会话与当前登录账号不一致，请用支付时的账号登录后再试。")
            return

        # 5) 服务端落库升级
        if update_user_profile(session_user, {"subscription_tier": "pro"}, trusted=True):
            if current_user == session_user:
                st.session_state.subscription_tier = "pro"
            st.success("✅ 支付成功！您已是专业版用户")
            st.balloons()
            st.query_params.clear()
            st.rerun()
        else:
            st.error("订阅状态写入失败，请联系管理员并保留支付凭证。")
    except Exception as e:
        st.error(f"验证支付状态失败: {e}")


# ==================== 回测函数 ====================

# 已移除 run_backtest_simple：该函数用随机数伪造收益/夏普/回撤指标，
# 且无任何调用方。回测一律使用 run_real_backtest（基于真实日线数据）。


def show_paywall():
    """显示付费墙（红底白字按钮）"""
    st.markdown("---")
    st.error("🔒 您的免费使用次数已用完")
    
    st.markdown(f"""
    ### 💎 {t()['upgrade']}
    
    | 功能 | 免费版 | 专业版 |
    |------|--------|--------|
    | 使用次数 | 30次 | **无限** |
    | 市场简报 | ✅ | ✅ |
    | 推荐股票池 | ✅ | ✅ |
    | 个股分析 | ✅ | ✅ |
    | 回测功能 | ✅ | ✅ |
    | 实操信号+一键下单 | ✅ | ✅ |
    """)
    
    col1, col2 = st.columns(2)
    
    with col1:
        # 月付按钮 - 点击后生成支付链接
        if st.button("💎 月付 $29/月", key="monthly_btn", use_container_width=True):
            url, error = create_checkout_session(
                st.session_state.user_id, 
                st.session_state.user_email, 
                STRIPE_PRICE_MONTHLY
            )
            if url:
                st.session_state.payment_url = url
                st.session_state.payment_type = "monthly"
                st.rerun()
            else:
                st.error(f"创建支付会话失败: {error}")
        
        # 显示支付链接按钮（红底白字）
        if st.session_state.get("payment_url") and st.session_state.get("payment_type") == "monthly":
            st.markdown(f'''
            <a href="{st.session_state.payment_url}" target="_blank" style="
                display: block;
                width: 100%;
                padding: 0.6rem;
                background-color: #ff4b4b;
                color: white;
                text-align: center;
                text-decoration: none;
                border-radius: 0.5rem;
                font-weight: bold;
                font-size: 1rem;
                margin-top: 0.5rem;
                border: none;
                cursor: pointer;
            " onmouseover="this.style.backgroundColor='#e04343'" onmouseout="this.style.backgroundColor='#ff4b4b'">
                💳 前往Stripe支付（月付$29）
            </a>
            ''', unsafe_allow_html=True)
    
    with col2:
        # 年付按钮 - 点击后生成支付链接
        if st.button("💎 年付 $299/年", key="yearly_btn", use_container_width=True):
            url, error = create_checkout_session(
                st.session_state.user_id, 
                st.session_state.user_email, 
                STRIPE_PRICE_YEARLY
            )
            if url:
                st.session_state.payment_url = url
                st.session_state.payment_type = "yearly"
                st.rerun()
            else:
                st.error(f"创建支付会话失败: {error}")
        
        # 显示支付链接按钮（红底白字）
        if st.session_state.get("payment_url") and st.session_state.get("payment_type") == "yearly":
            st.markdown(f'''
            <a href="{st.session_state.payment_url}" target="_blank" style="
                display: block;
                width: 100%;
                padding: 0.6rem;
                background-color: #ff4b4b;
                color: white;
                text-align: center;
                text-decoration: none;
                border-radius: 0.5rem;
                font-weight: bold;
                font-size: 1rem;
                margin-top: 0.5rem;
                border: none;
                cursor: pointer;
            " onmouseover="this.style.backgroundColor='#e04343'" onmouseout="this.style.backgroundColor='#ff4b4b'">
                💳 前往Stripe支付（年付$299）
            </a>
            ''', unsafe_allow_html=True)
    
    if st.button("返回", use_container_width=True):
        st.session_state.show_paywall = False
        st.session_state.payment_url = None
        st.rerun()


# ==================== 真实回测函数（修复日期比较错误） ====================

def calculate_annual_return(total_return: float, days: int) -> float:
    """
    计算年化收益率
    total_return: 总收益率（百分比）
    days: 回测天数
    """
    if days <= 0:
        return 0
    years = days / 365
    if years <= 0:
        return total_return
    return ((1 + total_return / 100) ** (1 / years) - 1) * 100


def calculate_sharpe_ratio(returns: List[float], risk_free_rate: float = 0.025) -> float:
    """
    计算夏普比率
    returns: 每日收益率列表
    risk_free_rate: 无风险利率（年化2.5%）
    """
    if len(returns) < 2:
        return 0
    
    returns_array = np.array(returns)
    daily_rf = (1 + risk_free_rate) ** (1/365) - 1
    excess_returns = returns_array - daily_rf
    
    if np.std(excess_returns) == 0:
        return 0
    
    sharpe = (np.mean(excess_returns) / np.std(excess_returns)) * np.sqrt(252)
    return round(sharpe, 2)


def calculate_max_drawdown(values: List[float]) -> float:
    """
    计算最大回撤
    values: 每日资产净值列表
    """
    if len(values) < 2:
        return 0
    
    peak = values[0]
    max_dd = 0
    
    for value in values:
        if value > peak:
            peak = value
        dd = (peak - value) / peak * 100
        if dd > max_dd:
            max_dd = dd
    
    return round(max_dd, 2)


def run_real_backtest(
    stock_codes: List[str],
    start_date: str,
    end_date: str,
    initial_capital: float = 100000,
    buy_threshold: float = 70,
    sell_threshold: float = 40,
    position_pct: float = 100,
    max_positions: int = 3,
    tech_weights: Dict = None,
    max_hold_days: int = 0
) -> Dict:
    """
    真实回测函数（修复日期比较错误，支持自定义权重和最大持仓天数）
    
    参数:
        stock_codes: 股票代码列表
        start_date: 开始日期 (YYYYMMDD)
        end_date: 结束日期 (YYYYMMDD)
        initial_capital: 初始资金
        buy_threshold: 买入阈值
        sell_threshold: 卖出阈值
        position_pct: 单笔仓位百分比
        max_positions: 最大持仓数量
        tech_weights: 技术指标权重
        max_hold_days: 最大持仓天数（0表示不限）
    """
    
    if not stock_codes:
        return {
            "success": False,
            "error": "回测池为空"
        }
    
    if tech_weights is None:
        tech_weights = TECH_WEIGHTS
    
    try:
        # 1. 获取所有股票的历史数据
        stock_data = {}
        for ts_code in stock_codes:
            df = get_stock_daily(ts_code, days=500)
            if not df.empty:
                if not pd.api.types.is_datetime64_any_dtype(df['date']):
                    df['date'] = pd.to_datetime(df['date'])
                stock_data[ts_code] = df
        
        if not stock_data:
            return {
                "success": False,
                "error": "无法获取历史数据，请检查Tushare连接"
            }
        
        # 2. 确定回测日期范围（统一转换为datetime对象）
        all_dates = []
        for df in stock_data.values():
            for d in df['date'].tolist():
                if isinstance(d, pd.Timestamp):
                    all_dates.append(d.to_pydatetime())
                elif isinstance(d, datetime):
                    all_dates.append(d)
                elif isinstance(d, str):
                    try:
                        all_dates.append(datetime.strptime(d, '%Y-%m-%d'))
                    except:
                        pass
        
        all_dates = sorted(set(all_dates))
        
        if len(all_dates) < 10:
            return {
                "success": False,
                "error": "历史数据不足，需要至少10个交易日"
            }
        
        # 3. 过滤日期范围
        start_datetime = None
        end_datetime = None
        
        if start_date:
            try:
                start_datetime = datetime.strptime(start_date, '%Y%m%d')
            except:
                start_datetime = None
        
        if end_date:
            try:
                end_datetime = datetime.strptime(end_date, '%Y%m%d')
            except:
                end_datetime = None
        
        filtered_dates = []
        for d in all_dates:
            if start_datetime and d < start_datetime:
                continue
            if end_datetime and d > end_datetime:
                continue
            filtered_dates.append(d)
        
        all_dates = filtered_dates
        
        if len(all_dates) < 10:
            return {
                "success": False,
                "error": "指定日期范围内数据不足"
            }
        
        # 4. 回测初始化
        capital = initial_capital
        positions = {}
        hold_days = {}  # 记录持仓天数
        portfolio_values = []
        trade_logs = []
        daily_returns = []
        
        # 5. 逐日回测
        for day_idx, current_date in enumerate(all_dates):
            # 获取当日各股票的价格和评分
            available_stocks = []
            for ts_code, df in stock_data.items():
                day_data = df[df['date'] == current_date]
                if day_data.empty:
                    continue
                
                close_price = day_data['close'].iloc[0]
                
                df_until_date = df[df['date'] <= current_date]
                if df_until_date.empty:
                    score = 50
                else:
                    tech_result = calculate_technical_score(df_until_date, tech_weights)
                    score = tech_result["score"]
                
                available_stocks.append({
                    "ts_code": ts_code,
                    "price": close_price,
                    "score": score,
                    "name": get_stock_name_from_tushare(ts_code)
                })
            
            available_stocks.sort(key=lambda x: x["score"], reverse=True)
            
            # 检查卖出条件
            for ts_code in list(positions.keys()):
                stock_info = next((s for s in available_stocks if s["ts_code"] == ts_code), None)
                if stock_info:
                    current_price = stock_info["price"]
                    current_score = stock_info["score"]
                    position = positions[ts_code]
                    
                    # 更新持仓天数
                    hold_days[ts_code] = hold_days.get(ts_code, 0) + 1
                    
                    # 卖出条件：评分低于卖出阈值 或 超过最大持仓天数
                    should_sell = current_score <= sell_threshold
                    if max_hold_days > 0 and hold_days[ts_code] >= max_hold_days:
                        should_sell = True
                    
                    if should_sell:
                        sell_value = position["shares"] * current_price
                        capital += sell_value
                        
                        profit_pct = (current_price - position["buy_price"]) / position["buy_price"] * 100
                        
                        trade_logs.append({
                            "date": current_date.strftime("%Y-%m-%d"),
                            "stock_code": ts_code,
                            "stock_name": stock_info["name"],
                            "action": "卖出",
                            "price": round(current_price, 2),
                            "shares": position["shares"],
                            "amount": round(sell_value, 2),
                            "profit_pct": round(profit_pct, 2),
                            "hold_days": hold_days[ts_code]
                        })
                        
                        del positions[ts_code]
                        del hold_days[ts_code]
            
            # 检查买入条件
            if len(positions) < max_positions:
                available_capital = capital * (position_pct / 100)
                
                for stock in available_stocks:
                    if len(positions) >= max_positions:
                        break
                    
                    if stock["ts_code"] in positions:
                        continue
                    
                    if stock["score"] >= buy_threshold:
                        shares = int(available_capital // stock["price"])
                        if shares > 0:
                            buy_value = shares * stock["price"]
                            capital -= buy_value
                            
                            positions[stock["ts_code"]] = {
                                "shares": shares,
                                "buy_price": stock["price"],
                                "buy_date": current_date
                            }
                            hold_days[stock["ts_code"]] = 0
                            
                            trade_logs.append({
                                "date": current_date.strftime("%Y-%m-%d"),
                                "stock_code": stock["ts_code"],
                                "stock_name": stock["name"],
                                "action": "买入",
                                "price": round(stock["price"], 2),
                                "shares": shares,
                                "amount": round(buy_value, 2)
                            })
            
            # 计算当日资产净值
            portfolio_value = capital
            for ts_code, position in positions.items():
                stock_info = next((s for s in available_stocks if s["ts_code"] == ts_code), None)
                if stock_info:
                    portfolio_value += position["shares"] * stock_info["price"]
            
            portfolio_values.append(portfolio_value)
        
        # 6. 回测结束时平仓
        if positions:
            last_date = all_dates[-1] if all_dates else None
            if last_date:
                for ts_code, position in list(positions.items()):
                    df = stock_data.get(ts_code)
                    if df is not None:
                        last_data = df[df['date'] == last_date]
                        if not last_data.empty:
                            last_price = last_data['close'].iloc[0]
                            sell_value = position["shares"] * last_price
                            capital += sell_value
                            
                            profit_pct = (last_price - position["buy_price"]) / position["buy_price"] * 100
                            
                            trade_logs.append({
                                "date": last_date.strftime("%Y-%m-%d"),
                                "stock_code": ts_code,
                                "stock_name": get_stock_name_from_tushare(ts_code),
                                "action": "平仓",
                                "price": round(last_price, 2),
                                "shares": position["shares"],
                                "amount": round(sell_value, 2),
                                "profit_pct": round(profit_pct, 2),
                                "hold_days": hold_days.get(ts_code, 0)
                            })
            
            positions.clear()
            portfolio_values.append(capital)
        
        # 7. 计算回测指标
        final_value = portfolio_values[-1] if portfolio_values else initial_capital
        total_return = (final_value - initial_capital) / initial_capital * 100
        
        for i in range(1, len(portfolio_values)):
            if portfolio_values[i-1] > 0:
                daily_return = (portfolio_values[i] - portfolio_values[i-1]) / portfolio_values[i-1] * 100
                daily_returns.append(daily_return)
        
        days = len(all_dates)
        annual_return = calculate_annual_return(total_return, days)
        sharpe = calculate_sharpe_ratio(daily_returns)
        max_drawdown = calculate_max_drawdown(portfolio_values)
        
        win_trades = [t for t in trade_logs if t["action"] in ["卖出", "平仓"] and t.get("profit_pct", 0) > 0]
        loss_trades = [t for t in trade_logs if t["action"] in ["卖出", "平仓"] and t.get("profit_pct", 0) <= 0]
        win_rate = len(win_trades) / (len(win_trades) + len(loss_trades)) * 100 if (len(win_trades) + len(loss_trades)) > 0 else 0
        
        date_strings = [d.strftime("%Y-%m-%d") for d in all_dates]
        
        return {
            "success": True,
            "total_return": round(total_return, 2),
            "annual_return": round(annual_return, 2),
            "sharpe": sharpe,
            "max_drawdown": max_drawdown,
            "win_rate": round(win_rate, 2),
            "total_trades": len([t for t in trade_logs if t["action"] in ["卖出", "平仓"]]),
            "buy_trades": len([t for t in trade_logs if t["action"] == "买入"]),
            "sell_trades": len([t for t in trade_logs if t["action"] in ["卖出", "平仓"]]),
            "initial_capital": initial_capital,
            "final_value": round(final_value, 2),
            "days": days,
            "trade_logs": trade_logs,
            "portfolio_values": portfolio_values,
            "dates": date_strings
        }
        
    except Exception as e:
        print(f"回测失败: {e}")
        return {
            "success": False,
            "error": f"回测失败: {str(e)}"
        }


# 保留原有的简化回测函数作为备用
# 已移除 run_backtest_simple_fallback：该函数用随机数伪造回测指标，
# 且无任何调用方。回测一律使用 run_real_backtest（基于真实日线数据）。

print("第3部分加载完成")
print("=" * 60)
# ============================================================
# ============================================================
# 第4部分：5个功能模块 + 掘金一键下单集成 + 板块管理 + 回测参数保存
# 修复内容：
# - 修复 render_live_signals 中的 score 类型转换
# - 集成掘金一键下单功能
# - 优化各模块的缓存使用
# - 回测周期改为天数选择（30天、90天、180天、365天、自定义）
# - 回测池无论是否有股票都显示区域
# - 新增板块管理界面（Tab：我的板块、系统板块、市场热点）
# - 回测参数支持用户保存和重置
# - 新增各模块独立权重配置（右上角自动保存）
# - 市场简报增加上证指数技术指标
# - 实操信号模块新增实操池增删功能 + 独立权重配置
# ============================================================

# ==================== 模块权重管理辅助函数 ====================

# 定义5个模块的权重键名
MODULE_WEIGHT_KEYS = {
    "market_brief": "weights_market_brief",      # 市场简报权重
    "recommended": "weights_recommended",         # 推荐股票池权重
    "stock_analysis": "weights_stock_analysis",   # 个股分析权重
    "backtest": "weights_backtest",               # 回测功能权重
    "live_signals": "weights_live_signals"        # 实操信号权重
}

# 各模块的默认权重（4个层级）
MODULE_DEFAULT_WEIGHTS = {
    "market_brief": {      # 市场简报
        "sector_heat": 0.40,
        "leader": 0.30,
        "technical": 0.20,
        "trend": 0.10
    },
    "recommended": {       # 推荐股票池
        "sector_heat": 0.40,
        "leader": 0.30,
        "technical": 0.20,
        "trend": 0.10
    },
    "stock_analysis": {    # 个股分析
        "sector_heat": 0.25,
        "leader": 0.15,
        "technical": 0.40,
        "trend": 0.20
    },
    "backtest": {          # 回测功能
        "sector_heat": 0.25,
        "leader": 0.15,
        "technical": 0.40,
        "trend": 0.20
    },
    "live_signals": {      # 实操信号
        "sector_heat": 0.25,
        "leader": 0.15,
        "technical": 0.40,
        "trend": 0.20
    }
}

# 各层级的可调范围
WEIGHT_RANGES = {
    "sector_heat": (0, 60),   # (min%, max%)
    "leader": (0, 50),
    "technical": (0, 40),
    "trend": (0, 30)
}

def get_module_default_weights(module_name: str) -> Dict:
    """获取模块的默认权重"""
    return MODULE_DEFAULT_WEIGHTS.get(module_name, {
        "sector_heat": 0.25,
        "leader": 0.15,
        "technical": 0.40,
        "trend": 0.20
    }).copy()

def get_module_weights(module_name: str) -> Dict:
    key = MODULE_WEIGHT_KEYS.get(module_name)
    if not key:
        return {
            "sector_heat": 0.40,
            "leader": 0.30,
            "technical": 0.20,
            "trend": 0.10
        }
    
    weights = st.session_state.get(key)
    if weights is None:
        weights = {
            "sector_heat": 0.40,
            "leader": 0.30,
            "technical": 0.20,
            "trend": 0.10
        }
        st.session_state[key] = weights
    
    # 确保所有键都存在（兼容旧数据）
    default_keys = {"sector_heat": 0.40, "leader": 0.30, "technical": 0.20, "trend": 0.10}
    for k, default_val in default_keys.items():
        if k not in weights:
            weights[k] = default_val
    
    return weights


def save_module_weights(module_name: str, weights: Dict):
    """
    保存指定模块的权重配置（自动触发）
    """
    key = MODULE_WEIGHT_KEYS.get(module_name)
    if key:
        st.session_state[key] = weights.copy()


def render_weight_config_popover(module_name: str, target_module_title: str):
    """
    渲染权重配置弹出框（支持4个层级，各模块独立配置）
    """
    current_weights = get_module_weights(module_name)
    default_weights = get_module_default_weights(module_name)
    
    with st.popover("⚙️ 权重配置", use_container_width=False):
        st.markdown(f"**{target_module_title} - 权重配置**")
        st.caption("调整各层级的权重（自动保存，总和应为100%）")
        
        # 获取当前权重值（百分比）
        sector_pct = current_weights.get("sector_heat", 0.25) * 100
        leader_pct = current_weights.get("leader", 0.15) * 100
        tech_pct = current_weights.get("technical", 0.40) * 100
        trend_pct = current_weights.get("trend", 0.20) * 100
        
        # 获取范围限制
        sector_min, sector_max = WEIGHT_RANGES["sector_heat"]
        leader_min, leader_max = WEIGHT_RANGES["leader"]
        tech_min, tech_max = WEIGHT_RANGES["technical"]
        trend_min, trend_max = WEIGHT_RANGES["trend"]
        
        col1, col2 = st.columns(2)
        with col1:
            new_sector = st.slider(
                "板块热度权重", 
                sector_min, sector_max, 
                value=int(sector_pct), 
                step=5,
                key=f"{module_name}_sector"
            )
            new_leader = st.slider(
                "龙头识别权重", 
                leader_min, leader_max, 
                value=int(leader_pct), 
                step=5,
                key=f"{module_name}_leader"
            )
        with col2:
            new_tech = st.slider(
                "技术指标权重", 
                tech_min, tech_max, 
                value=int(tech_pct), 
                step=5,
                key=f"{module_name}_tech"
            )
            new_trend = st.slider(
                "长短期趋势权重", 
                trend_min, trend_max, 
                value=int(trend_pct), 
                step=5,
                key=f"{module_name}_trend"
            )
        
        # 显示总和
        total = new_sector + new_leader + new_tech + new_trend
        if total != 100:
            st.warning(f"⚠️ 当前总和为 {total}%，建议调整为 100%")
        else:
            st.success(f"✅ 总和为 {total}%")
        
        # 归一化保存（如果用户手动调整到100%，直接使用；否则按比例归一化）
        if total > 0:
            new_weights = {
                "sector_heat": new_sector / total,
                "leader": new_leader / total,
                "technical": new_tech / total,
                "trend": new_trend / total
            }
            save_module_weights(module_name, new_weights)
        
        # 重置按钮（重置为该模块的默认权重；权重仅存 session_state，游客可用）
        if st.button("重置为默认值", key=f"{module_name}_reset_weights", use_container_width=True):
            save_module_weights(module_name, get_module_default_weights(module_name))
            st.rerun()


# ==================== 大盘指数技术指标函数 ====================

def get_index_technical_indicators(index_code: str = "000001.SH") -> Dict:
    """
    获取大盘指数的技术指标
    返回: {
        "macd": {...}, "kdj": {...}, "boll": {...}, "rsi": {...},
        "trend": "多头/空头/震荡",
        "trend_score": 0-100,
        "summary": "简要总结"
    }
    """
    # 默认返回结构（确保始终是字典）
    default_result = {
        "macd": {"signal_level": "neutral", "score": 50},
        "kdj": {"k": 50, "d": 50, "j": 50, "signal_level": "neutral", "score": 50},
        "boll": {"signal_level": "neutral", "position": 0.5, "score": 50},
        "rsi": {"rsi": 50, "signal_level": "neutral", "score": 50},
        "trend": "数据不可用",
        "trend_score": 50,
        "summary": "Tushare未连接，无法获取大盘指标",
        "index_code": index_code,
        "index_name": "上证指数"
    }
    
    if not TUSHARE_AVAILABLE:
        return default_result
    
    try:
        df = get_stock_daily(index_code, days=120)
        if df.empty:
            return default_result
        
        # 计算各技术指标
        macd = calculate_macd(df)
        kdj = calculate_kdj(df)
        boll = calculate_bollinger_bands(df)
        rsi = calculate_rsi(df)
        
        # 计算综合趋势得分
        trend_score = (
            macd.get("score", 50) * 0.30 +
            kdj.get("score", 50) * 0.25 +
            boll.get("score", 50) * 0.20 +
            rsi.get("score", 50) * 0.25
        )
        
        # 判断趋势
        if trend_score >= 70:
            trend = "多头趋势 ↑"
            trend_color = "🟢"
        elif trend_score >= 55:
            trend = "震荡偏多 ↗"
            trend_color = "🟡"
        elif trend_score >= 40:
            trend = "震荡偏空 ↘"
            trend_color = "🟠"
        else:
            trend = "空头趋势 ↓"
            trend_color = "🔴"
        
        # 生成简要总结
        signals = []
        macd_signal = macd.get("signal_level", "neutral")
        if macd_signal in ["golden_cross", "bullish"]:
            signals.append("MACD偏多")
        elif macd_signal in ["death_cross", "bearish"]:
            signals.append("MACD偏空")
        
        kdj_signal = kdj.get("signal_level", "neutral")
        if kdj_signal in ["oversold_golden", "bullish"]:
            signals.append("KDJ金叉")
        elif kdj_signal in ["overbought_death", "bearish"]:
            signals.append("KDJ死叉")
        
        rsi_val = rsi.get("rsi", 50)
        if rsi_val > 70:
            signals.append("RSI超买")
        elif rsi_val < 30:
            signals.append("RSI超卖")
        
        summary = f"{trend_color} {trend} | " + (" | ".join(signals) if signals else "指标中性")
        
        return {
            "macd": macd,
            "kdj": kdj,
            "boll": boll,
            "rsi": rsi,
            "trend": trend,
            "trend_score": round(trend_score, 1),
            "summary": summary,
            "index_code": index_code,
            "index_name": "上证指数"
        }
        
    except Exception as e:
        print(f"获取大盘指标失败: {e}")
        return default_result


# ==================== 模块1：市场简报 ====================

# ==================== 10大重点财经新闻（Google News RSS） ====================
# 无需 API Key，聚合美联储/加息、关税、贸易战、中美最新政策等主题；
# 用标准库解析 RSS，缓存 30 分钟，失败保留上一次成功数据，避免拖慢页面。
# (主题标签, 查询词, hl, gl, ceid, TOP10 配额) —— 按市场分别取新闻，避免港/美市场看到 A 股口径
FINANCE_NEWS_QUERIES_BY_MARKET = {
    "A股": [
        ("🏦 美联储/加息", "Federal Reserve interest rate OR Fed rate hike OR FOMC when:2d", "en-US", "US", "US:en", 3),
        ("⚔️ 关税/贸易战", "tariff OR trade war when:2d", "en-US", "US", "US:en", 3),
        ("🏛️ 美国政策", "White House OR US policy OR executive order when:2d", "en-US", "US", "US:en", 2),
        ("🇨🇳 政策/宏观", "美联储 OR 加息 OR 降息 OR 关税 OR 贸易战 OR 央行 OR 降准 OR A股 OR 美股 when:2d", "zh-CN", "CN", "CN:zh-Hans", 2),
    ],
    "港股": [
        ("🇭🇰 恒指/恒生科技", "Hang Seng Index OR Hang Seng TECH OR HSI when:2d", "en-US", "US", "US:en", 3),
        ("💰 南向资金/港股通", "南向资金 OR 港股通 OR 港股 OR 恒生指数 when:2d", "zh-CN", "CN", "CN:zh-Hans", 3),
        ("🏢 港股龙头/财报", "Hong Kong stocks OR HKEX OR Tencent OR Alibaba OR Meituan earnings when:2d", "en-US", "US", "US:en", 2),
        ("🏛️ 政策/流动性", "Hong Kong monetary authority OR HKD OR China stimulus when:2d", "en-US", "US", "US:en", 2),
    ],
    "美股": [
        ("🏦 美联储/利率", "Federal Reserve interest rate OR FOMC OR inflation when:2d", "en-US", "US", "US:en", 3),
        ("📊 美股大盘/财报", "S&P 500 OR Nasdaq OR Wall Street OR earnings when:2d", "en-US", "US", "US:en", 3),
        ("🤖 科技龙头", "Nvidia OR Apple OR Microsoft OR Tesla OR Amazon when:2d", "en-US", "US", "US:en", 2),
        ("⚔️ 关税/政策", "tariff OR White House OR US policy OR executive order when:2d", "en-US", "US", "US:en", 2),
    ],
}

# 过滤明显无关或敏感的噪声条目，保证财经简报纯粹
_FINANCE_NEWS_EXCLUDE = (
    "住房公积金", "入境游", "学术论坛", "研讨会", "旅行", "旅游", "彩票",
    "藏人", "达赖", "同化政策", "宗教", "球赛", "明星", "娱乐",
)


def _fetch_finance_news_uncached(limit: int = 10, market: str = "A股") -> List[Dict]:
    """抓取 Google News RSS 多主题财经新闻（按市场切换主题），按配额+时间排序、去重、过滤噪声"""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    import urllib.parse

    queries = FINANCE_NEWS_QUERIES_BY_MARKET.get(market, FINANCE_NEWS_QUERIES_BY_MARKET["A股"])
    buckets: Dict[str, List[Dict]] = {}

    def _fetch_one_topic(item):
        topic, q, hl, gl, ceid, _quota = item
        url = ("https://news.google.com/rss/search?q="
               + urllib.parse.quote(q) + f"&hl={hl}&gl={gl}&ceid={ceid}")
        bucket = []
        root = None
        # Google News 偶发返回限流页（"Sorry..."），最多重试一次；并发抓取显著缩短切市场耗时
        for attempt in range(2):
            try:
                resp = requests.get(url, timeout=(3, 4), headers={"User-Agent": "Mozilla/5.0"})
                if resp.status_code == 200 and resp.content.lstrip().startswith(b"<?xml"):
                    root = ET.fromstring(resp.content)
                    break
            except Exception as e:
                print(f"抓取财经新闻失败 [{topic}] 第{attempt+1}次: {e}")
            if attempt == 0:
                time.sleep(0.2)
        if root is None:
            return topic, bucket
        try:
            for item in root.findall(".//item"):
                raw_title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                src_el = item.find("source")
                source = (src_el.text or "").strip() if src_el is not None else ""
                if not raw_title or not link:
                    continue
                # 去掉标题末尾的 " - 来源"（来源单独展示）
                title = raw_title
                if source and title.endswith(" - " + source):
                    title = title[:-(len(source) + 3)].strip()
                if any(kw in title for kw in _FINANCE_NEWS_EXCLUDE):
                    continue
                try:
                    dt = parsedate_to_datetime(pub)
                    ts = dt.timestamp()
                    pub_bj = dt.astimezone(BEIJING_TZ).strftime("%m-%d %H:%M")
                except Exception:
                    ts, pub_bj = 0.0, ""
                bucket.append({
                    "title": title, "source": source, "link": link,
                    "pub_date": pub_bj, "topic": topic, "ts": ts,
                })
        except Exception as e:
            print(f"抓取财经新闻失败 [{topic}]: {e}")
        bucket.sort(key=lambda x: x["ts"], reverse=True)
        return topic, bucket

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(6, len(queries))) as pool:
        for topic, bucket in pool.map(_fetch_one_topic, queries):
            buckets[topic] = bucket

    # 按主题配额取，保证 TOP10 覆盖美联储/加息、关税/贸易战、美国政策、中国宏观
    picked = []
    used = set()
    seen_titles = set()

    def _add(n):
        tkey = (n.get("title") or "").lower()
        if n["link"] in used or tkey in seen_titles:
            return
        picked.append(n)
        used.add(n["link"])
        seen_titles.add(tkey)

    for topic, _q, _hl, _gl, _ceid, quota in queries:
        for n in buckets.get(topic, [])[:quota]:
            _add(n)
    # 不足 limit 时从剩余按时间补齐
    if len(picked) < limit:
        rest = [n for b in buckets.values() for n in b]
        rest.sort(key=lambda x: x["ts"], reverse=True)
        for n in rest:
            if len(picked) >= limit:
                break
            _add(n)
    picked.sort(key=lambda x: x["ts"], reverse=True)
    return picked[:limit]


def _is_english_title(title: str) -> bool:
    """判断是否以英文为主的新闻标题"""
    import re as _re
    s = str(title or "")
    return len(_re.findall(r"[A-Za-z]", s)) >= 8 and len(_re.findall(r"[\u4e00-\u9fff]", s)) < 3


@st.cache_data(ttl=86400, show_spinner=False)
def _deepseek_translate_titles_batch(lines: str):
    """批量英译中并按批次进程级缓存，避免每个新访客重复等待 DeepSeek 拖慢首页"""
    if not DEEPSEEK_API_KEY or not lines:
        return {}
    import re as _re
    count = len(lines.splitlines())
    prompt = (
        "你是财经新闻编译。把下列英文财经标题逐条译成简体中文，保留公司名、指数、数字与代码原意，"
        "不增改事实，不写解释。严格按「序号. 译文」每行一条输出，共 "
        f"{count} 条：\n{lines}"
    )
    text = _deepseek_chat(prompt, max_tokens=1200, timeout=5)
    if not text:
        return {}
    mapped = {}
    for line in str(text).splitlines():
        m = _re.match(r"^\s*(\d+)\s*[.、)]\s*(.+)$", line)
        if m:
            k = int(m.group(1)) - 1
            if 0 <= k < count:
                mapped[k] = m.group(2).strip()
    return mapped


def _translate_news_titles(news: List[Dict]) -> List[Dict]:
    """英文标题用 DeepSeek 译成简体中文，保留英文原题（中英文对照）。
    无 Key / 超时 / 失败时静默降级为英文原题，绝不伪造译文。
    """
    if not DEEPSEEK_API_KEY or not news:
        return news
    import hashlib
    cache = st.session_state.setdefault("_news_title_trans", {})
    todo = []
    for i, n in enumerate(news):
        title = n.get("title") or ""
        if not _is_english_title(title):
            continue
        key = hashlib.md5(title.encode("utf-8")).hexdigest()
        if key in cache:
            n["title_zh"] = cache[key]
        else:
            todo.append((i, key, title))
    if not todo:
        return news
    lines = "\n".join(f"{idx + 1}. {title}" for idx, (_i, _k, title) in enumerate(todo))
    mapped = _deepseek_translate_titles_batch(lines) or {}
    for k, (i, key, _title) in enumerate(todo):
        zh = mapped.get(k, "")
        if zh and not _is_english_title(zh):
            cache[key] = zh
            news[i]["title_zh"] = zh
    return news


def get_finance_news(limit: int = 10, market: str = None) -> List[Dict]:
    """获取10大重点财经新闻（按市场隔离缓存30分钟；英文标题附中文翻译）"""
    market = market or st.session_state.get("market", "A股")
    ck = f"finance_news_v1_{market}"
    hit = _get_session_cache(ck, ttl=1800)
    if hit is not None:
        return _translate_news_titles(list(hit)[:limit])
    res = _fetch_finance_news_uncached(max(limit, 30), market=market)
    if res:
        _set_session_cache(ck, res)
        return _translate_news_titles(res[:limit])
    # 兜底：返回上一次成功的缓存（即使已过期），避免空白
    entry = st.session_state.get("_app_data_cache", {}).get(ck)
    if entry and entry.get("ok"):
        return _translate_news_titles(list(entry["val"])[:limit])
    return []


# ==================== 用户选股（6条件 + 自定义参数，与每日提醒共用核心） ====================

PUSH_SETTINGS_TABLE = "user_wechat_push"


def _load_signal_core():
    """加载与 GitHub Actions 共用的筛选核心"""
    import os, sys
    root = os.path.dirname(os.path.abspath(__file__))
    if root not in sys.path:
        sys.path.insert(0, root)
    scripts_dir = os.path.join(root, "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import signal_core as core
    core.set_token(TUSHARE_TOKEN)
    return core


def get_mainline_scope(market=None):
    """主线范围：市场主线 + 热点板块 TOP10 + 10大龙头 + 富途实时热点成分与龙头
    返回 (allowed_sectors, allowed_codes)，按当前市场隔离，供用户选股/实时监控/历史回溯共用
    """
    market = market or current_market()
    allowed = set()
    codes = set()
    try:
        m = get_live_mainline(market)
        ml = m.get("mainline") or {}
        if ml.get("name"):
            allowed.add(str(ml["name"]))
        for k in ("mainline_names",):
            for n in (m.get(k) or []):
                allowed.add(str(n))
        for s in (m.get("hot_sectors") or [])[:10]:
            if s.get("name"):
                allowed.add(str(s["name"]))
        for r in (m.get("top10_leaders") or []):
            if r.get("code"):
                codes.add(str(r["code"]))
            if r.get("sector"):
                allowed.add(str(r["sector"]))
    except Exception:
        pass
    try:
        for sec in get_futu_live_hot(market):
            if sec.get("sector_name"):
                allowed.add(str(sec["sector_name"]))
            if sec.get("leader_code"):
                codes.add(str(sec["leader_code"]))
            for mem in (sec.get("top_members") or []):
                if mem.get("code"):
                    codes.add(str(mem["code"]))
    except Exception:
        pass
    return allowed, codes


def _mainline_context(market=None):
    """统一评级上下文：返回 (leader_map, mainline_codes, live_mainline)，供选股/推荐池/个股分析/实操信号共用"""
    mk = market or current_market()
    m = get_live_mainline(mk)
    leader_map = {}
    for x in (m.get("top10_leaders") or []):
        c = _norm_code(x.get("code"))
        if c:
            leader_map[c] = x
    _sectors, codes = get_mainline_scope(mk)
    return leader_map, set(_norm_code(c) for c in (codes or [])), m


def _apply_unified_rating(items, market=None, *, strict_mode=False):
    """用 _load_signal_core 的统一评级函数，为列表注入 rating/potential 并从高到低排序"""
    leader_map, mainline_codes, _m = _mainline_context(market)
    core = _load_signal_core()
    return core.apply_rating(items, leader_map, mainline_codes=mainline_codes, strict_mode=strict_mode)


def _global_hot_members(market):
    """港美股实时热点板块成分与龙头映射 {code: {name, sector}}"""
    out = {}
    for sec in get_futu_live_hot(market):
        sname = str(sec.get("sector_name") or "")
        for mem in (sec.get("top_members") or []):
            c = _norm_code(mem.get("code"))
            if c:
                out[c] = {"name": mem.get("name") or c, "sector": sname}
        lc = _norm_code(sec.get("leader_code"))
        if lc:
            out[lc] = {"name": sec.get("leader_name") or lc, "sector": sname}
    return out


# ==================== A股全市场日线云端快照（ECS 每日导出 → Supabase Storage） ====================
# 背景：网页端选股原先每次冷启动都要从 Tushare 按交易日拉 265 天全市场日线（约 40–60 秒）。
# 现在 ECS 引擎每日把同一份 hist_all 导出为 numpy 压缩包（约 12MB）上传到 Supabase Storage，
# 网页端直接下载并本地还原候选池日线（约 3–5 秒）；快照缺失/过期/下载失败时自动回退 Tushare。

_HIST_PACK_BUCKET = "stock-cache"
_HIST_PACK_OBJECT = "hist_pack.npz"
_HIST_PACK_CACHE = {}   # {"etag": str, "pack": dict, "ts": float}
_HIST_PACK_LOCK = threading.Lock()


def _hist_pack_url():
    return f"{(SUPABASE_URL or '').rstrip('/')}/storage/v1/object/{_HIST_PACK_BUCKET}/{_HIST_PACK_OBJECT}"


def _hist_pack_headers():
    return {"Authorization": f"Bearer {SUPABASE_SECRET_KEY}", "apikey": SUPABASE_SECRET_KEY}


def _load_hist_pack():
    """读取最新云端日线快照（进程内按 ETag 缓存 6 小时）；失败返回 None，由调用方回退 Tushare"""
    if not SUPABASE_URL or not SUPABASE_SECRET_KEY:
        return None
    now = time.time()
    with _HIST_PACK_LOCK:
        cached = _HIST_PACK_CACHE.get("pack")
        if cached is not None and now - _HIST_PACK_CACHE.get("ts", 0) < 21600:
            return cached
    try:
        url = _hist_pack_url()
        head = requests.head(url, headers=_hist_pack_headers(), timeout=(5, 10))
        if head.status_code != 200:
            return None
        etag = head.headers.get("ETag") or head.headers.get("etag") or ""
        with _HIST_PACK_LOCK:
            cached = _HIST_PACK_CACHE.get("pack")
            if cached is not None and etag and etag == _HIST_PACK_CACHE.get("etag"):
                _HIST_PACK_CACHE["ts"] = now
                return cached
        resp = requests.get(url, headers=_hist_pack_headers(), timeout=(5, 30))
        if resp.status_code != 200 or len(resp.content) < 1024:
            return None
        import io
        z = np.load(io.BytesIO(resp.content), allow_pickle=False)
        codes = [str(x) for x in z["codes"].tolist()]
        pack = {
            "day": str(z["day"][0]) if "day" in z else "",
            "last_trade_day": str(z["last_trade_day"][0]) if "last_trade_day" in z else "",
            "dates": [str(x) for x in z["dates"].tolist()],
            "codes": codes,
            "row": {c: i for i, c in enumerate(codes)},
            "bars": z["bars"],                                  # (n_stock, n_day*4) int32：高/低/收(分)、量
            "valid": [int(v) for v in z["valid"].tolist()],     # 剔除上市前占位后的有效日线数
        }
        with _HIST_PACK_LOCK:
            _HIST_PACK_CACHE.update({"etag": etag, "pack": pack, "ts": now})
        return pack
    except Exception as e:
        print(f"云端日线快照读取失败（回退 Tushare）: {str(e)[:140]}")
        return None


def _hist_from_pack(pack, pool):
    """把云端快照还原为 core.screen 需要的 {code: [bar,...]}（仅候选池股票，跳过上市前占位）"""
    dates = pack.get("dates") or []
    if not dates:
        return None
    n_d = len(dates)
    bars_mat = pack["bars"]
    rows = pack["row"]
    valid = pack["valid"]
    hist = {}
    for code in pool:
        r = rows.get(code)
        if r is None:
            hist[code] = []
            continue
        start = n_d - max(0, int(valid[r]))
        if start >= n_d:
            hist[code] = []
            continue
        row = bars_mat[r]
        out = []
        for j in range(start, n_d):
            b = j * 4
            hi, lo, cl = int(row[b]), int(row[b + 1]), int(row[b + 2])
            if cl <= 0:
                continue
            out.append({
                "date": dates[j],
                "high": hi / 100.0, "low": lo / 100.0, "close": cl / 100.0,
                "vol": float(row[b + 3]),
            })
        hist[code] = out
    return hist


# ---- 云端解禁数据缓存包（unlock_pack）：选股/回测的解禁查询从 Tushare 数十秒降到秒级 ----

_UNLOCK_PACK_OBJECT = "unlock_pack.json.gz"
_UNLOCK_PACK_STATE = {"ts": 0.0, "ok": False}


def _ensure_unlock_pack(core):
    """从 Supabase Storage 预载解禁数据包到 signal_core 月缓存（进程内缓存：成功 6 小时 / 失败 10 分钟重试）。
    pack 缺失、过期（超过 3 天）或下载失败时静默回退 Tushare，不影响功能。"""
    if not SUPABASE_URL or not SUPABASE_SECRET_KEY or core is None:
        return False
    ttl = 21600 if _UNLOCK_PACK_STATE.get("ok") else 600
    if time.time() - _UNLOCK_PACK_STATE.get("ts", 0.0) < ttl:
        return bool(_UNLOCK_PACK_STATE.get("ok"))
    ok = False
    try:
        import gzip as _gzip
        url = f"{SUPABASE_URL.rstrip('/')}/storage/v1/object/{_HIST_PACK_BUCKET}/{_UNLOCK_PACK_OBJECT}"
        resp = requests.get(url, headers=_hist_pack_headers(), timeout=(5, 20))
        if resp.status_code == 200 and len(resp.content) >= 64:
            data = json.loads(_gzip.decompress(resp.content))
            gen = float(data.get("generated_at") or 0)
            # 超过 3 天视为过期（新公告未包含，会影响 ann_date<=信号日 的过滤），回退 Tushare 保证准确
            if gen > 0 and time.time() - gen <= 3 * 86400:
                ok = core.install_unlock_pack(data.get("day_buckets") or {}) > 0
    except Exception:
        ok = False
    _UNLOCK_PACK_STATE.update({"ts": time.time(), "ok": ok})
    return ok


def run_user_screener(
    *,
    hot_days=3,
    topn=15,
    max_members=30,
    year_ma=250,
    half_ma=120,
    breakout_pct=3.0,
    min_streak=3,
    j_threshold=80,
    reduction_days=30,
    unlock_days=30,
    check_unlock=True,
    max_3day_gain=7.0,
    max_day_gain=3.0,
    include_hot_sectors=True,
    include_leaders=True,
    include_ma=True,
    resonance_min=0,
    check_reduction=True,
    use_futu_live=True,
    mainline_only=True,
    macd_strict=False,
    strict_mode=True,
    min_score=5,
    progress=None,
):
    """执行用户自定义选股，返回 (results, stats)；A股走 Tushare，港美股走东财+富途热点适配口径
    progress: 可选回调 (pct:int, text:str)，用于页面实时进度条
    """
    def _report(pct, text):
        if progress:
            try:
                progress(max(0, min(100, int(pct))), text)
            except Exception:
                pass

    mk = current_market()
    if mk != "A股":
        _report(5, f"正在获取 {mk} 主线与热点板块…")
        hot_members = _global_hot_members(mk)
        _allowed, _codes = get_mainline_scope(mk)
        _report(20, f"正在拉取 {mk} 候选股日线行情…")
        res = mdata.screen_global_market(
            mk, hot_days=hot_days, topn=topn, max_members=max_members,
            year_ma=year_ma, half_ma=half_ma, breakout_pct=breakout_pct,
            min_streak=min_streak, j_threshold=j_threshold,
            max_3day_gain=max_3day_gain, max_day_gain=max_day_gain,
            include_hot_sectors=include_hot_sectors, include_leaders=include_leaders,
            mainline_only=mainline_only, allowed_codes=_codes, hot_members=hot_members,
            strict_mode=strict_mode, min_score=min_score,
            macd_strict=macd_strict,
        )
        _report(100, f"{mk} 选股完成")
        return res
    _report(2, "正在读取 A 股交易日历…")
    core = _load_signal_core()
    _ensure_unlock_pack(core)
    trade_days = core.get_trade_days()
    if len(trade_days) < max(year_ma + 15, 100):
        return [], {"error": f"交易日不足（仅 {len(trade_days)} 天）"}
    buy_date = trade_days[-1]
    _report(5, f"信号交易日 {buy_date}，正在并行启动未来解禁与热点数据查询…")
    # 解禁查询与热点/日线准备并行，避免把数分钟等待串行叠加。
    unlock_pool = ThreadPoolExecutor(max_workers=1) if check_unlock else None
    unlock_future = unlock_pool.submit(core.get_unlock_codes, buy_date, unlock_days) if unlock_pool else None
    # 云端日线快照与候选池构建并行下载，避免串行等待
    pack_pool = ThreadPoolExecutor(max_workers=1)
    pack_future = pack_pool.submit(_load_hist_pack)

    resonance_sectors = None
    if resonance_min > 0:
        try:
            _report(6, "正在计算真热点多周期共振…")
            true_hot = get_true_hot_sectors(limit=300)
            resonance_sectors = {str(r.get("name", "")): int(r.get("resonance", 0)) for r in true_hot}
        except Exception:
            resonance_sectors = None

    if not (include_hot_sectors or include_leaders or include_ma):
        if unlock_pool:
            unlock_pool.shutdown(wait=False)
        return [], {"error": "请至少勾选一种候选范围"}

    pool = core.build_candidate_pool(
        trade_days,
        topn=topn,
        max_members=max_members,
        lookback_days=hot_days,
        include_hot_sectors=include_hot_sectors,
        include_leaders=include_leaders,
        include_ma=include_ma,
        resonance_min=resonance_min,
        resonance_sectors=resonance_sectors,
        progress=lambda p, t: _report(5 + p * 0.20, t),
    )
    futu_live_count = 0
    if use_futu_live:
        _report(26, "正在融合富途实时热点与主线龙头…")
        # 双源融合：从 Supabase 读取 ECS 富途实时热点 TOP15 + 实时龙头，无需 App 直连 ECS
        try:
            for sec in get_futu_live_hot():
                sname = str(sec.get("sector_name") or "")
                if not sname:
                    continue
                for m in (sec.get("top_members") or []):
                    code = m.get("code")
                    if not code:
                        continue
                    if not (include_hot_sectors or include_leaders):
                        continue
                    e = pool.setdefault(code, {
                        "name": m.get("name") or code, "hot_sectors": set(),
                        "is_ma": False, "is_leader": False,
                    })
                    e["hot_sectors"].add(sname)
                    if code == sec.get("leader_code") and include_leaders:
                        e["is_leader"] = True
                    futu_live_count += 1
                if include_leaders and sec.get("leader_code"):
                    lc = sec["leader_code"]
                    e = pool.setdefault(lc, {
                        "name": sec.get("leader_name") or lc, "hot_sectors": set(),
                        "is_ma": False, "is_leader": True,
                    })
                    e["is_leader"] = True
                    e["hot_sectors"].add(sname)
        except Exception as e:
            print(f"融合富途实时热点失败（降级为 Tushare 日线热点）: {e}")

    if mainline_only:
        _report(28, "正在限定主线龙头与热点板块范围…")
        # 只保留市场主线 / 热点板块 / 10大龙头 / 富途实时热点成分与龙头
        allowed, allowed_codes = get_mainline_scope()
        pool = {
            c: e for c, e in pool.items()
            if (set(e.get("hot_sectors") or set()) & allowed)
            or c in allowed_codes or e.get("is_leader")
        }
        futu_live_count = len(pool)

    if not pool:
        if unlock_pool:
            unlock_pool.shutdown(wait=False)
        return [], {"error": "候选池为空，请检查 Tushare 数据或放宽参数"}

    hist_days = max(core.HISTORY_TRADING_DAYS, year_ma + 15)
    hist = None
    hist_source = "tushare"
    pack = None
    try:
        pack = pack_future.result(timeout=25)
    except Exception:
        pack = None
    pack_pool.shutdown(wait=False)
    if pack:
        dates = pack.get("dates") or []
        # 快照最后日期至少要到上一交易日（盘中当日日线本就未出）；过期或长度不足则回退 Tushare
        need_last = trade_days[-2] if len(trade_days) >= 2 else trade_days[-1]
        if len(dates) >= hist_days and dates[-1] >= need_last:
            _report(56, "命中云端日线快照，正在本地还原候选池行情…")
            hist = _hist_from_pack(pack, pool)
            if hist is not None:
                hist_source = "cloud_snapshot"
                _report(72, "云端日线快照还原完成")
    if hist is None:
        _report(30, f"正在拉取 {len(pool)} 只候选股近 {hist_days} 个交易日日线（最耗时的一步）…")
        hist = core.fetch_history(
            trade_days, pool, hist_days,
            progress=lambda p, t: _report(30 + p * 0.40, t),
        )
    reduction_codes = set()
    if check_reduction:
        _report(72, f"正在查询未来 {reduction_days} 天内减持公告…")
        reduction_codes = core.get_reduction_codes(buy_date, lookback_days=reduction_days)
    if unlock_future:
        _report(76, "正在等待未来解禁数据核对…")
        unlock_codes = unlock_future.result()
    else:
        unlock_codes = set()
    if unlock_pool:
        unlock_pool.shutdown(wait=False)
    _report(86, "正在按 6 条件逐只筛选并计算指标…")
    results, funnel = core.screen(
        hist, pool, reduction_codes,
        year_ma=year_ma,
        half_ma=half_ma,
        breakout_near_pct=breakout_pct / 100.0,
        min_streak=min_streak,
        j_threshold=j_threshold,
        check_reduction=check_reduction,
        check_unlock=check_unlock,
        unlock_days=unlock_days,
        unlock_codes=unlock_codes,
        max_3day_gain=max_3day_gain,
        max_day_gain=max_day_gain,
        macd_strict=macd_strict,
        strict_mode=strict_mode,
        min_score=min_score,
        return_stats=True,
    )
    if check_unlock and core.LAST_UNLOCK_ERROR:
        return [], {
            "buy_date": buy_date, "pool": len(pool), "reduction": len(reduction_codes),
            "error": f"未来解禁数据查询失败，已停止筛选（数据未知不视为通过）：{core.LAST_UNLOCK_ERROR}",
        }
    stats = {
        "buy_date": buy_date,
        "pool": len(pool),
        "reduction": len(reduction_codes),
        "unlock_error": core.LAST_UNLOCK_ERROR,
        "resonance_sectors": len(resonance_sectors) if resonance_sectors else 0,
        "futu_live": futu_live_count,
        "hist_source": hist_source,
        "funnel": funnel,
    }
    _report(100, f"选股完成，符合条件 {len(results)} 只")
    return results, stats


STRATEGY_DEFAULTS = {
    # 选股 6 条件与候选范围（三处统一预设，用户可输入）
    "hot_days": 3, "topn": 15, "max_members": 30,
    "year_ma": 250, "half_ma": 120, "breakout_pct": 3.0,
    "min_streak": 3, "j_threshold": 80, "reduction_days": 30,
    "macd_strict": False, "strict_mode": True, "min_score": 5,
    "unlock_days": 30, "check_unlock": True,
    "max_3day_gain": 7.0, "max_day_gain": 3.0,
    "include_hot_sectors": True, "include_leaders": True, "include_ma": True,
    "resonance_min": 0, "check_reduction": True, "mainline_only": True,
    # 短线买卖规则（预设可输入）
    "short_rules": True, "leader_core_score": 9,
    "buy_min_open_pct": 3.0, "buy_max_broken": 1,
    "buy_min_seal_ratio": 0.5, "buy_min_sector_zt": 2,
    "sell_high_open_1_pct": 5.0, "sell_high_open_2_pct": 2.0,
    "sell_turnover_pct": 15.0, "sell_stall_pct": 3.0, "sell_j_high": 100.0,
    "risk_off": True, "no_chase_zt": True, "single_risk_pct": 3.0,
    # 资金与风控
    "start_cash": 50000.0, "sim_days": 60, "max_positions": 5,
    "position_pct": 0.20, "max_new_per_day": 2, "max_hold_days": 20,
    "stop_loss_pct": 0.05, "take_profit_pct": 0.20,
    "buy_on": "next_open", "slippage_pct": 0.001,
    "commission_rate": 0.00025, "min_commission": 5.0,
    "stamp_tax_rate": 0.0005, "t_plus_1": True,
    "_rule_version": 3,
}


def _fmt_sim_date(v):
    """把 20261228 / 20261228 09:30 / 20261228 盘中 / 2026-12-28 09:31:25 统一显示为可读格式"""
    s = str(v or "").strip()
    if not s:
        return "-"
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) > 9 and s[:8].isdigit() and s[8] == " ":
        return f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[9:].strip()}"
    return s


def _format_sim_table(rows, kind="positions"):
    """隐藏 user_id 并美化持仓/成交表；buydate 带时间"""
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df = df.drop(columns=[c for c in ("user_id",) if c in df.columns])
    if "buy_date" in df.columns:
        df["buy_date"] = df["buy_date"].map(_fmt_sim_date)
    if "sell_date" in df.columns:
        df["sell_date"] = df["sell_date"].map(lambda v: "-" if not v else _fmt_sim_date(v))
    if "created_at" in df.columns:
        df["created_at"] = df["created_at"].map(_fmt_sim_date)
    rename = {
        "ts_code": "代码", "name": "名称", "shares": "股数",
        "buy_price": "买入价", "buy_fee": "买入费", "buy_date": "买入时间",
        "sell_date": "卖出时间", "sell_price": "卖出价", "pnl": "盈亏",
        "pnl_pct": "盈亏%", "hold_days": "持有天数", "reason": "原因/状态",
        "source": "来源", "created_at": "记录时间", "trade_date": "日期",
        "equity": "总资产", "cash": "现金", "positions": "持仓数",
    }
    df = df.rename(columns={k: v for k, v in rename.items() if k in df.columns})
    if kind == "positions":
        cols = ["代码", "名称", "股数", "买入价", "买入费", "买入时间", "来源"]
        for c in cols:
            if c not in df.columns:
                df[c] = "-"
        return df[cols]
    cols = ["代码", "名称", "买入时间", "卖出时间", "股数", "买入价", "卖出价", "盈亏%", "持有天数", "原因/状态"]
    return df[[c for c in cols if c in df.columns]]


def render_short_term_rules_panel(results=None, rules=None, market=None):
    """短线买卖规则面板：六维打分 + 买点/卖点/止损/仓位纪律（按市场切换 A股打板 / 港美股资金催化）"""
    mk = market or current_market()
    prof = mp.get_profile(mk)
    r = {**market_strategy_defaults(mk), **(rules or {})}
    m = get_live_mainline(mk)
    sent = m.get("sentiment") or {}
    leaders = {_norm_code(x.get("code")): x for x in (m.get("top10_leaders") or [])}
    is_a = mk == "A股"
    with st.expander(f"📐 短线买卖规则（{'六维打分 + ' if is_a else '六维资金催化 + '}买入/卖出条件 + 仓位纪律）", expanded=False):
        st.caption(f"🌍 **{mk}口径** ｜ {prof['currency']}计价 · {prof['trade_hours']} · {prof['leader_model']}")
        if is_a:
            st.caption(
                f"情绪周期 **{sent.get('stage','未获取')}** ｜ 建议仓位 **{sent.get('position_band','未获取')}** ｜ "
                f"单票上限 **{sent.get('single_cap','未获取')}** ｜ 封板率 **{sent.get('seal_rate','未获取')}%** ｜ "
                f"昨涨停溢价 **{sent.get('prev_premium_txt','未获取')}**"
            )
        else:
            st.caption(
                f"盘面 **{sent.get('stage','未获取')}** ｜ 建议仓位 **{sent.get('position_band','未获取')}** ｜ "
                f"单票上限 **{sent.get('single_cap','未获取')}** ｜ 指数涨跌 **{sent.get('index_pct','未获取')}%** ｜ "
                f"上涨占比 **{sent.get('up_ratio','未获取')}%**（无涨跌停/连板/封板率）"
            )
        st.markdown(f"**主线判定：{m.get('verdict', f'{mk}主线快照未就绪')}** ｜ "
                    f"范围：{'仅主线龙头（主线+热点板块+10大龙头）' if r.get('mainline_only') else '全部候选池'}")
        if results:
            rows = []
            for x in results[:10]:
                code = _norm_code(x.get("code"))
                lead = leaders.get(code)
                row = {
                    "代码": code, "名称": x.get("name"),
                    "选股评级": x.get("rating") or "-",
                    "质量分": x.get("score") if x.get("score") is not None else "-",
                    "六维评分": lead.get("score") if lead else "未评分",
                    "六维分级": lead.get("grade") if lead else "未入10大龙头",
                    "换手%": lead.get("turnover") if lead else "-",
                    "买点条件": lead.get("buy_cond") if lead else (
                        f"主线内高开≥{r['buy_min_open_pct']:.0f}%、放量突破且不追高"
                        if not is_a else f"主线内高开≥{r['buy_min_open_pct']:.0f}%、放量突破且不封死"),
                    "止损": f"-{r['stop_loss_pct']*100:.0f}%（单笔≤总资金{r['single_risk_pct']:.0f}%）",
                }
                if is_a:
                    row["连板"] = lead.get("lbc") if lead else 0
                    row["封单/流通%"] = lead.get("seal_ratio") if lead else "-"
                else:
                    row["量比"] = lead.get("volume_ratio") if lead else "-"
                    row["成交额"] = lead.get("note") if lead else "-"
                rows.append(row)
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**✅ 买入条件（短线规则开启时生效）**")
            if is_a:
                st.markdown(
                    f"- 只做主线/热点板块内核心标的（六维 ≥{r['leader_core_score']} 核心，7–8 备选，≤6 剔除）；"
                    f"{'已勾选「只做主线龙头」' if r.get('mainline_only') else '未限制主线范围'}\n"
                    f"- 次日高开 ≥{r['buy_min_open_pct']:.0f}%、炸板 ≤{r['buy_max_broken']} 次、"
                    f"封单/流通 ≥{r['buy_min_seal_ratio']:.1f}%、板块内 ≥{r['buy_min_sector_zt']} 只同步涨停\n"
                    f"- 扫板（涨停前 1–2 档主动吃卖单）或回封打板；"
                    f"{'已封死不排板追高' if r.get('no_chase_zt') else '允许排板追高'}\n"
                    f"- {'退潮期或昨涨停溢价转负 → 不开新仓' if r.get('risk_off') else '未启用退潮期禁开新仓'}"
                )
            else:
                st.markdown(
                    f"- 只做主线/热点板块内核心标的（六维资金催化 ≥{r['leader_core_score']} 核心，7–8 备选，≤6 剔除）；"
                    f"{'已勾选「只做主线龙头」' if r.get('mainline_only') else '未限制主线范围'}\n"
                    f"- 次日高开 ≥{r['buy_min_open_pct']:.0f}%、成交额放量突破，且不在急拉高位追价\n"
                    f"- {mk}无涨跌停、无封单/炸板/同步涨停概念，已自动禁用打板类参数；按 {prof['trade_hours']} 执行\n"
                    f"- {'盘面退潮/避险档 → 不开新仓' if r.get('risk_off') else '未启用退潮期禁开新仓'}"
                )
        with c2:
            st.markdown("**🛑 卖出条件（全部可输入调整）**")
            st.markdown(
                f"- 高开 ≥{r['sell_high_open_1_pct']:.0f}%：开盘初期分两笔卖；"
                f"高开 {r['sell_high_open_2_pct']:.0f}%–{r['sell_high_open_1_pct']:.0f}%：站不稳分时均价线即走\n"
                f"- {'平开/低开直接走；次日不涨停即走；' if is_a else '冲高走弱、跌破分时均价线即走；'}"
                f"硬止损 **-{r['stop_loss_pct']*100:.1f}%**，止盈 **+{r['take_profit_pct']*100:.1f}%**，"
                f"单笔亏损 ≤ 总资金 **{r['single_risk_pct']:.0f}%**\n"
                f"- 高位放量滞涨（{'换手' if mk != '美股' else '量比'} >{r['sell_turnover_pct']:.0f}"
                f"{'%' if mk != '美股' else '倍'} 且涨幅 <{r['sell_stall_pct']:.0f}%）、"
                f"KDJ J 从 >{r['sell_j_high']:.0f} 回落 → 减仓/清仓\n"
                f"- 最长持有 {r['max_hold_days']} 个交易日；{'连亏 2 笔次日降档 50%，连亏 3 笔空仓 1 日' if is_a else '按单笔风险与情绪档位动态降仓'}"
            )
        st.caption("短线规则开关关闭时仅按硬止损/止盈/到期执行；所有数字来自真实行情，交易逻辑推演不构成投资建议。")


# 策略数值输入的安全边界（与 render_strategy_settings 中每个 st.number_input 的 min/max 一一对应）
# 防止历史脏参数（单位误存、越界值）触发 StreamlitValueAboveMaxError
_STRATEGY_NUM_BOUNDS = {
    "hot_days": (1, 10, True), "topn": (5, 50, True), "max_members": (5, 100, True),
    "year_ma": (100, 500, True), "half_ma": (30, 250, True), "breakout_pct": (0.5, 10.0, False),
    "min_streak": (1, 10, True), "j_threshold": (20, 100, True), "reduction_days": (7, 365, True),
    "unlock_days": (7, 365, True), "min_score": (4, 8, True),
    "max_3day_gain": (0.0, 30.0, False), "max_day_gain": (0.0, 10.0, False),
    "leader_core_score": (6, 12, True), "buy_min_open_pct": (0.0, 10.0, False),
    "buy_min_seal_ratio": (0.0, 5.0, False), "buy_max_broken": (0, 5, True),
    "buy_min_sector_zt": (1, 10, True), "single_risk_pct": (0.5, 10.0, False),
    "stop_loss_pct": (0.01, 0.30, False), "take_profit_pct": (0.01, 2.00, False),
    "sell_high_open_1_pct": (1.0, 20.0, False), "sell_high_open_2_pct": (0.0, 15.0, False),
    "sell_turnover_pct": (5.0, 50.0, False), "sell_stall_pct": (0.0, 15.0, False),
    "sell_j_high": (80.0, 150.0, False), "max_hold_days": (1, 120, True),
    "start_cash": (1000.0, 10000000.0, False), "max_positions": (1, 20, True),
    "position_pct": (0.05, 1.00, False), "max_new_per_day": (1, 10, True),
    "slippage_pct": (0.0, 0.010, False), "commission_rate": (0.0, 0.005, False),
    "stamp_tax_rate": (0.0, 0.005, False), "sim_days": (10, 1000, True),
}


def _sanitize_strategy_defaults(d):
    """修正历史脏参数并 clamp 到控件边界：兼容把小数比例误存为百分比的情况"""
    out = dict(d or {})
    # 兼容旧账户把止盈/止损/仓位误存为百分比数值（如 20.0 实为 20% -> 0.20）
    for key, upper in (("take_profit_pct", 2.0), ("stop_loss_pct", 0.30), ("position_pct", 1.0)):
        try:
            v = float(out.get(key, 0))
        except (TypeError, ValueError):
            v = 0.0
        if v > upper and v <= upper * 100:
            out[key] = v / 100.0
    for key, (lo, hi, is_int) in _STRATEGY_NUM_BOUNDS.items():
        try:
            v = float(out.get(key, lo))
        except (TypeError, ValueError):
            v = float(lo)
        v = max(lo, min(hi, v))
        out[key] = int(round(v)) if is_int else v
    return out


def market_strategy_defaults(market="A股"):
    """按市场返回默认策略参数（港美股自动禁用 A 股涨跌停/减持/T+1 口径）"""
    prof = mp.get_profile(market)
    d = dict(STRATEGY_DEFAULTS)
    d["market"] = market
    # 三个市场统一默认严格 6 条 AND（港美股回测实测严格档远优于质量分档，且与 ECS 实时引擎默认口径一致）
    d["strict_mode"] = True
    d["t_plus_1"] = prof["t_plus_1"]
    d["stamp_tax_rate"] = prof["stamp_tax_rate"]
    d["commission_rate"] = prof["commission_rate"]
    d["min_commission"] = prof["min_commission"]
    if market != "A股":
        d["check_reduction"] = False
        d["check_unlock"] = False
        d["include_ma"] = False
        d["no_chase_zt"] = False
        d["risk_off"] = True
    # 三个市场均由后台月度评估/季度评审版本化更新；云端不可用时回退对应市场 baseline-v1
    _preset = preset_store.load_current_preset(SUPABASE_URL, SUPABASE_SECRET_KEY, market=market)
    for _k, _v in (_preset.get("params") or {}).items():
        if _k in d and _k not in ("start_cash", "sim_days"):
            d[_k] = _v
    d["_preset_version"] = _preset.get("version", "baseline-v1")
    d["_preset_updated_at"] = _preset.get("generated_at", "")
    return d


def render_strategy_settings(prefix="cfg", defaults=None, *, screen_expanded=False, rules_expanded=False, risk_expanded=False, show_backtest_days=False, show_fund_cost=True):
    """三处（用户选股 / 实时监控 / 历史回溯）统一策略设置：按市场隔离参数与规则，预设全部可输入"""
    mk = current_market()
    prof = mp.get_profile(mk)
    d = market_strategy_defaults(mk)
    if not defaults:
        # 用户选股 / 历史回溯：默认沿用本人已保存的策略方案；个人方案优先于自动预设
        _uid = st.session_state.get("user_id")
        _saved = _user_strategy_profile(_uid, mk) if _uid else {}
        if _saved:
            d.update({kk: vv for kk, vv in _saved.items() if kk in d})
    d = {**d, **(defaults or {})}
    if d.get("market") and d["market"] != mk:
        d = market_strategy_defaults(mk)  # 切换市场后不沿用旧市场的费用/T+1口径
    d = _sanitize_strategy_defaults(d)
    ver = int(st.session_state.get(f"_cfgver_{mk}", 0))
    k = lambda name: f"{prefix}_{mk}_{ver}_{name}"
    is_a = mk == "A股"

    _render_auto_profile_bar(mk)

    with st.expander(f"⚙️ 选股规则（严格 6 条 AND · {mk}，预设可改）", expanded=screen_expanded):
        st.caption("✅ 默认口径（已回测验证优于放松档）：**严格 6 条 AND 一票否决** —— 年线位置、主线题材、"
                   "MACD 红柱连续且近3日递增、KDJ J<阈值、不追高、无减持/未来30天解禁。"
                   "取消勾选「严格模式」可切到实验档：主线硬门槛 + 质量分（回测弱于严格档，仅供对照）。")
        strict_mode = st.checkbox("严格模式（默认推荐）：朋友 6 条全部一票否决",
                                  bool(d.get("strict_mode", True)), key=k("strict_mode"))
        min_score = st.slider("最低质量分（推荐 5；≥7 核心候选）", 4, 8, int(d.get("min_score", 5)),
                              key=k("min_score")) if not strict_mode else int(d.get("min_score", 5))
        c1, c2, c3 = st.columns(3)
        with c1:
            hot_days = st.number_input("热点回溯交易日", 1, 10, int(d["hot_days"]), key=k("hot_days"))
            topn = st.number_input("每日热点板块 TOP N", 5, 50, int(d["topn"]), key=k("topn"))
            max_members = st.number_input("每板块成分股上限", 5, 100, int(d["max_members"]), key=k("max_members"))
        with c2:
            year_ma = st.number_input("年线 MA 天数", 100, 500, int(d["year_ma"]), key=k("year_ma"))
            half_ma = int(d["half_ma"])
            max_3day_gain = st.number_input("前3日累计涨幅≤(%)", 0.0, 30.0, float(d["max_3day_gain"]), 0.5, key=k("gain3"))
            breakout_pct = st.number_input("面临突破阈值(%)", 0.5, 10.0, float(d["breakout_pct"]), 0.5, key=k("breakout"))
        with c3:
            min_streak = st.number_input("MACD红柱连续天数", 1, 10, int(d["min_streak"]), key=k("streak"))
            j_threshold = st.number_input("KDJ J 上限", 20, 100, int(d["j_threshold"]), key=k("j"))
            reduction_days = st.number_input("未来无减持的天数", 7, 365, int(d["reduction_days"]), key=k("red_days")) if is_a else int(d["reduction_days"])
        b1, b2, b3, b4 = st.columns(4)
        with b1:
            inc_hot = st.checkbox("基于热点板块成分股", bool(d["include_hot_sectors"]), key=k("inc_hot"))
        with b2:
            inc_leader = st.checkbox("基于热点板块龙头股", bool(d["include_leaders"]), key=k("inc_leader"))
        with b3:
            inc_ma = st.checkbox("含并购题材", bool(d["include_ma"]), key=k("inc_ma")) if is_a else False
        with b4:
            use_res = st.checkbox("短中长共振", int(d.get("resonance_min", 0)) > 0, key=k("use_res"))
        resonance_min = st.slider("最少共振周期数（满分4）", 2, 4, int(d.get("resonance_min", 3) or 3), key=k("res_min")) if use_res else 0
        check_reduction = st.checkbox(f"排除未来 {int(reduction_days)} 天内减持", bool(d["check_reduction"]), key=k("chk_red")) if is_a else False
        macd_strict = st.checkbox("MACD 整段红柱逐日递增（仅在严格模式生效）", bool(d.get("macd_strict", False)), key=k("macd_strict")) if strict_mode else False
        check_unlock = st.checkbox(f"排除未来 {int(d['unlock_days'])} 天内已公告解禁", bool(d["check_unlock"]), key=k("chk_unlock")) if is_a else False
        r1, r2 = st.columns(2)
        with r1:
            max_day_gain = st.number_input("信号日涨幅≤(%)", 0.0, 10.0, float(d["max_day_gain"]), 0.5, key=k("gain_day"))
        with r2:
            unlock_days = st.number_input("未来解禁排除天数", 7, 365, int(d["unlock_days"]), key=k("unlock_days")) if is_a else int(d["unlock_days"])
        mainline_only = st.checkbox("只做主线龙头（主线+热点板块+10大龙头成分内筛选）", bool(d["mainline_only"]), key=k("mainline_only"))
        st.caption(f"📌 {prof['screener_desc']}")
        st.caption("为何切回严格档：同一批数据回测，严格 6 条 AND 胜率约 60–65%、每笔期望为正；"
                   "放宽为质量分≥5 后信号暴增（18→463 个）、胜率降至 43% 左右、扣成本后为负。"
                   "严格档易空仓属正常，宁缺毋滥。")
        if is_a:
            st.caption("减持/解禁口径：仅排除已公告且尚未结束的减持与未来已公告解禁日（默认 30 天）；"
                       "未来是否临时减持无法事前预知，故不作事后条件。解禁数据缺失时会停止筛选并提示。")

    with st.expander(f"📐 短线买卖规则（{'六维' if is_a else '六维资金催化'}买入+卖出条件，预设可改）", expanded=rules_expanded):
        short_rules = st.checkbox(
            "启用短线买卖规则（主线/退潮降档 + " + ("盘口过滤 + 次日卖出条件" if is_a else "量能过滤 + 均价线卖出条件") + "）",
            bool(d["short_rules"]), key=k("short_rules"))
        b1, b2, b3, b4 = st.columns(4)
        with b1:
            leader_core_score = st.number_input("六维核心分阈值(≥)", 6, 12, int(d["leader_core_score"]), key=k("core_score"))
            buy_min_open_pct = st.number_input("买点：次日高开≥(%)", 0.0, 10.0, float(d["buy_min_open_pct"]), 0.5, key=k("buy_open"))
            buy_min_seal_ratio = st.number_input("买点：封单/流通≥(%)", 0.0, 5.0, float(d["buy_min_seal_ratio"]), 0.1, key=k("buy_seal")) if is_a else float(d["buy_min_seal_ratio"])
        with b2:
            buy_max_broken = st.number_input("买点：炸板≤(次)", 0, 5, int(d["buy_max_broken"]), key=k("buy_broken")) if is_a else int(d["buy_max_broken"])
            buy_min_sector_zt = st.number_input("买点：板块同步涨停≥(只)", 1, 10, int(d["buy_min_sector_zt"]), key=k("buy_zt")) if is_a else int(d["buy_min_sector_zt"])
            single_risk_pct = st.number_input("单笔亏损≤总资金(%)", 0.5, 10.0, float(d["single_risk_pct"]), 0.5, key=k("single_risk"))
        with b3:
            stop_loss_pct = st.number_input("卖出：硬止损(%)", 1.0, 30.0, float(d["stop_loss_pct"]) * 100, 0.5, key=k("stop")) / 100.0
            take_profit_pct = st.number_input("卖出：止盈(%)", 1.0, 200.0, float(d["take_profit_pct"]) * 100, 1.0, key=k("tp")) / 100.0
            sell_high_open_1_pct = st.number_input("卖出：高开≥(%)分两笔卖", 1.0, 20.0, float(d["sell_high_open_1_pct"]), 0.5, key=k("sell_ho1"))
        with b4:
            sell_high_open_2_pct = st.number_input("卖出：高开≥(%)看均价线", 0.0, 15.0, float(d["sell_high_open_2_pct"]), 0.5, key=k("sell_ho2"))
            sell_turnover_pct = st.number_input("卖出：高位换手>(%)" if mk != "美股" else "卖出：高位量比>(倍)",
                                                5.0, 50.0, float(d["sell_turnover_pct"]), 1.0, key=k("sell_hs"))
            sell_stall_pct = st.number_input("卖出：且涨幅<(%)", 0.0, 15.0, float(d["sell_stall_pct"]), 0.5, key=k("sell_stall"))
        c5, c6, c7, c8 = st.columns(4)
        with c5:
            sell_j_high = st.number_input("卖出：J 从 > 回落", 80.0, 150.0, float(d["sell_j_high"]), 1.0, key=k("sell_j"))
        with c6:
            max_hold_days = st.number_input("最长持有交易日", 1, 120, int(d["max_hold_days"]), key=k("hold_days"))
        with c7:
            risk_off = st.checkbox("退潮/昨涨停溢价转负不开新仓" if is_a else "盘面退潮/避险档不开新仓",
                                   bool(d["risk_off"]), key=k("risk_off"))
        with c8:
            no_chase_zt = st.checkbox("已封涨停不追排板", bool(d["no_chase_zt"]), key=k("no_chase")) if is_a else False
        if not is_a:
            st.caption(f"⚠️ {mk}无涨跌停/连板/封单/炸板，已自动隐藏并禁用打板类参数；保留通用止损止盈、高开分笔、均价线、放量滞涨、J回落与持有到期。")

    if show_fund_cost:
        with st.expander(f"💰 资金与交易成本（{prof['currency']}，预设可改）", expanded=risk_expanded):
            c1, c2, c3, c4 = st.columns(4)
            with c1:
                start_cash = st.number_input(f"起始资金（{prof['money_unit']}）", 1000.0, 10000000.0, float(d["start_cash"]), 1000.0, key=k("cash"))
                max_positions = st.number_input("最大持仓只数", 1, 20, int(d["max_positions"]), key=k("max_pos"))
            with c2:
                position_pct = st.number_input("单票仓位上限(%)", 5.0, 100.0, float(d["position_pct"]) * 100, 1.0, key=k("pos_pct")) / 100.0
                max_new_per_day = st.number_input("每日最多新开仓", 1, 10, int(d["max_new_per_day"]), key=k("max_new"))
            with c3:
                slippage_pct = st.number_input("单边滑点(‰)", 0.0, 10.0, float(d["slippage_pct"]) * 1000, 0.1, key=k("slip")) / 1000.0
                commission_rate = st.number_input(f"佣金(‰，最低{prof['currency']}{prof['min_commission']:.0f})",
                                                  0.0, 5.0, float(d["commission_rate"]) * 1000, 0.05, key=k("comm")) / 1000.0
                stamp_tax_rate = st.number_input("卖出印花税(‰)" if is_a else "印花税(‰)",
                                                 0.0, 5.0, float(d["stamp_tax_rate"]) * 1000, 0.1, key=k("tax")) / 1000.0
            with c4:
                buy_on = st.selectbox("买入价基准", ["next_open", "signal_close"],
                                      index=0 if d.get("buy_on", "next_open") == "next_open" else 1,
                                      format_func=lambda x: "次日开盘价" if x == "next_open" else "信号日收盘价",
                                      key=k("buy_on"))
                t_plus_1 = st.checkbox("T+1 限制（A股）", bool(d["t_plus_1"]), key=k("tplus1")) if is_a else False
                sim_days = st.number_input("模拟交易日数", 10, 1000, int(d["sim_days"]), key=k("days")) if show_backtest_days else int(d["sim_days"])
            st.caption(f"🕒 {prof['trade_hours']} ｜ {prof['cost_desc']}")
    else:
        start_cash, max_positions, position_pct = float(d["start_cash"]), int(d["max_positions"]), float(d["position_pct"])
        max_new_per_day, slippage_pct = int(d["max_new_per_day"]), float(d["slippage_pct"])
        commission_rate, stamp_tax_rate = float(d["commission_rate"]), float(d["stamp_tax_rate"])
        buy_on, t_plus_1, sim_days = d.get("buy_on", "next_open"), bool(d["t_plus_1"]), int(d["sim_days"])

    cfg = {
        "market": mk,
        "hot_days": hot_days, "topn": topn, "max_members": max_members,
        "year_ma": year_ma, "half_ma": half_ma, "breakout_pct": breakout_pct,
        "min_streak": min_streak, "j_threshold": j_threshold, "reduction_days": reduction_days,
        "macd_strict": macd_strict, "strict_mode": strict_mode, "min_score": min_score,
        "unlock_days": unlock_days, "check_unlock": check_unlock,
        "max_3day_gain": max_3day_gain, "max_day_gain": max_day_gain,
        "include_hot_sectors": inc_hot, "include_leaders": inc_leader, "include_ma": inc_ma,
        "resonance_min": resonance_min, "check_reduction": check_reduction,
        "mainline_only": mainline_only,
        "short_rules": short_rules, "leader_core_score": leader_core_score,
        "buy_min_open_pct": buy_min_open_pct, "buy_max_broken": buy_max_broken,
        "buy_min_seal_ratio": buy_min_seal_ratio, "buy_min_sector_zt": buy_min_sector_zt,
        "sell_high_open_1_pct": sell_high_open_1_pct, "sell_high_open_2_pct": sell_high_open_2_pct,
        "sell_turnover_pct": sell_turnover_pct, "sell_stall_pct": sell_stall_pct,
        "sell_j_high": sell_j_high, "risk_off": risk_off, "no_chase_zt": no_chase_zt,
        "single_risk_pct": single_risk_pct,
        "start_cash": start_cash, "sim_days": sim_days,
        "max_positions": max_positions, "position_pct": position_pct,
        "max_new_per_day": max_new_per_day, "max_hold_days": max_hold_days,
        "stop_loss_pct": stop_loss_pct, "take_profit_pct": take_profit_pct,
        "buy_on": buy_on, "slippage_pct": slippage_pct,
        "commission_rate": commission_rate, "min_commission": float(prof["min_commission"]),
        "stamp_tax_rate": stamp_tax_rate, "t_plus_1": t_plus_1,
        "_rule_version": int(d.get("_rule_version", 4)),
        "_profile_source": d.get("_profile_source", ""),
        "_profile_applied_at": d.get("_profile_applied_at", ""),
        "_preset_version": d.get("_preset_version", ""),
        "_preset_updated_at": d.get("_preset_updated_at", ""),
    }
    st.session_state[f"{prefix}_cfg"] = cfg
    return cfg


def get_effective_rules():
    """返回当前市场生效的短线买卖规则（三处面板共享，绝不跨市场串用）"""
    mk = current_market()
    for key in ("scr_cfg", "live_cfg", "back_cfg"):
        c = st.session_state.get(key)
        if c and c.get("market", "A股") == mk:
            return c
    return market_strategy_defaults(mk)


def render_sim_params(prefix="sim", *, screen_expanded=False, risk_expanded=True, defaults=None, show_backtest_days=False):
    """兼容旧调用：统一策略设置，返回 (screen_kwargs, sim_kwargs)"""
    s = render_strategy_settings(prefix, defaults, screen_expanded=screen_expanded,
                                 rules_expanded=False, risk_expanded=risk_expanded,
                                 show_backtest_days=show_backtest_days)
    return s, s


def render_user_screener():
    """用户选股：与实时监控/历史回溯共用同一套可输入预设（按市场切换口径）"""
    mk = render_market_selector("screener", compact=True)
    prof = mp.get_profile(mk)
    st.markdown(f"#### 🎯 用户选股 · {mk}")
    st.caption(f"当前 {mk} 口径：{prof['screener_desc']} ｜ 预设与「实时监控 / 历史回溯模拟」完全一致，均可自由输入")

    # 规则说明（默认折起）放在最上方，紧接着是可改的短线买卖规则参数；用户选股不涉及资金与交易成本
    render_short_term_rules_panel(rules=st.session_state.get("scr_cfg"))
    cfg = render_strategy_settings("scr", screen_expanded=True, rules_expanded=True, risk_expanded=False, show_fund_cost=False)

    col_run, col_note = st.columns([1, 4], vertical_alignment="center")
    with col_run:
        run_btn = guard_button("🔍 开始选股", type="primary", key="scr_run_btn", use_container_width=True)
    with col_note:
        st.caption("专业版无限使用，免费用户可试用 30 次 · 日线 265 交易日；命中云端快照约 5–15 秒，快照不可用时自动回退 Tushare 约 40–60 秒")

    if run_btn:
        if not consume_free_trial(st.session_state.user_id, st.session_state.get("access_token")):
            st.warning("免费 30 次已用完，请升级专业版")
        else:
            # 选股为多步网络计算，使用实时进度条让用户看到每一步，避免误以为卡死而重复点击
            _bar = st.progress(0)
            _label = st.empty()
            _label.caption("⏳ 正在准备选股任务…")
            def _scr_progress(pct, text):
                _bar.progress(max(0, min(100, int(pct))))
                _label.caption(f"⏳ {text}")
            try:
                res, stats = run_user_screener(
                    hot_days=cfg["hot_days"], topn=cfg["topn"], max_members=cfg["max_members"],
                    year_ma=cfg["year_ma"], half_ma=cfg["half_ma"], breakout_pct=cfg["breakout_pct"],
                    min_streak=cfg["min_streak"], j_threshold=cfg["j_threshold"],
                    reduction_days=cfg["reduction_days"],
                    unlock_days=cfg["unlock_days"], check_unlock=cfg["check_unlock"],
                    max_3day_gain=cfg["max_3day_gain"], max_day_gain=cfg["max_day_gain"],
                    include_hot_sectors=cfg["include_hot_sectors"], include_leaders=cfg["include_leaders"],
                    include_ma=cfg["include_ma"], resonance_min=cfg["resonance_min"],
                    check_reduction=cfg["check_reduction"], mainline_only=cfg["mainline_only"],
                    macd_strict=cfg.get("macd_strict", False),
                    strict_mode=cfg.get("strict_mode", False),
                    min_score=cfg.get("min_score", 5),
                    progress=_scr_progress,
                )
                _bar.progress(100)
                _label.caption("✅ 选股计算完成")
                st.session_state["scr_results"] = res
                st.session_state["scr_stats"] = stats
                st.session_state["scr_cfg"] = cfg
            except Exception as e:
                _bar.empty()
                _label.empty()
                st.session_state["scr_results"] = []
                st.session_state["scr_stats"] = {"error": str(e)[:200]}

    stats = st.session_state.get("scr_stats") or {}
    if stats.get("error"):
        st.warning(f"选股未完成：{stats['error']}")
        return
    if not st.session_state.get("scr_results") and not stats:
        return

    is_strict = bool((st.session_state.get("scr_cfg") or {}).get("strict_mode", False))
    # 注入当日 10 大龙头六维身位，按统一潜力分从高到低排序（与推荐池/模拟盘/实操信号同源）
    results = _apply_unified_rating(list(st.session_state.get("scr_results") or []), mk, strict_mode=is_strict)
    st.session_state["scr_results"] = results
    if stats:
        st.caption(
            f"📅 信号交易日 {stats.get('buy_date','-')} | 候选池 {stats.get('pool',0)} 只"
            f"（富途实时热点融合 {stats.get('futu_live',0)} 条） | "
            f"日线源：{'☁️ 云端快照' if stats.get('hist_source') == 'cloud_snapshot' else 'Tushare'} | "
            f"排除减持 {stats.get('reduction',0)} 只 | "
            f"{'严格全条件通过' if is_strict else '质量分达标'} {len(results)} 只"
        )
    funnel = stats.get("funnel") or {}
    if funnel:
        st.caption("🔎 逐条件淘汰：" + " ｜ ".join(f"{k} {v}" for k, v in funnel.items()))
    if not results:
        if is_strict:
            st.info("严格模式下 6 条全部一票否决，当前无股票同时达标属正常（常态空仓、宁缺毋滥）。"
                    "可对照上方「逐条件淘汰」定位主要卡点，适当放宽对应参数；不建议为凑信号切到放松档。")
        else:
            st.info("当前参数下无达标股票。请对照上方「逐条件淘汰」找出主要卡点，再放宽对应参数重试。")
        return

    df = pd.DataFrame([{
        "代码": r["code"], "名称": r["name"], f"收盘价({prof['currency']})": round(r["close"], 2),
        **({"评级": r.get("rating", "-"), "潜力分": r.get("potential", "-"),
            "质量分": r.get("score", "-"), "分级": r.get("grade", "-"),
            "买点": r.get("buy_type", "-")} if not is_strict else {}),
        "均线信号": r["ma_desc"], "MACD红柱天数": r["macd_streak"],
        "KDJ J": round(r["j"], 1),
        "前3日涨幅%": round(r.get("gain_3d", 0), 2),
        "当日涨幅%": round(r.get("gain_day", 0), 2),
        "止损参考": r.get("stop_loss", "-") if not is_strict else "-",
        "未来解禁": "已排除" if r.get("unlock_clear") else "不适用",
        "来源": r["source"],
    } for r in results])
    st.dataframe(df, use_container_width=True, hide_index=True)
    if not is_strict:
        st.caption("⭐ 评级：S=8分核心优选 / A=7分核心候选 / B=6分备选观察 / C=5分低配观察；"
                   "按**统一潜力分**从高到低排序（质量分 60% + 六维龙头身位 25% + 主线归属 15%），"
                   "止损参考取「跌破年线」与「买入价 -4%」的较高者。仍须结合富途盘口与情绪周期决策。")

    st.caption("➕ 关注写入推荐股票池（需登录）；每日定时由 ECS 准时推送十大财经新闻 + 市场主线 + 热点板块 + 10大龙头 + 选股结果")
    for i, r in enumerate(results[:10]):
        c1, c2 = st.columns([5, 1], vertical_alignment="center")
        with c1:
            st.markdown(f"**{i+1}. {r['name']}（{r['code']}）** {prof['currency']}{r['close']:.2f} · {r['ma_desc']} · 红柱{r['macd_streak']}日 · J={r['j']:.1f} · {r['source']}")
        with c2:
            if guard_button("➕关注", key=f"scr_add_{i}_{r['code']}", use_container_width=True):
                ok, msg = add_to_recommended_pool(
                    st.session_state.user_id, r["code"], r["name"], source="screener",
                    access_token=st.session_state.get("access_token"),
                )
                if ok:
                    st.success(msg)
                else:
                    st.error(msg)


# ==================== 实时模拟盘 ====================

def run_simulator(screen_kwargs, sim_kwargs, progress=None):
    """基于用户选股 6 条件 + 资金风控参数运行最近 N 个交易日的模拟盘（A股 Tushare / 港美股东财）
    progress: 可选回调 (pct:int, text:str)，用于页面实时进度条
    """
    def _report(pct, text):
        if progress:
            try:
                progress(max(0, min(100, int(pct))), text)
            except Exception:
                pass

    mk = current_market()
    if mk != "A股":
        _report(2, f"正在读取 {mk} 主线范围与候选池…")
        _allowed, _codes = get_mainline_scope(mk)
        res = mdata.run_global_simulation(
            mk, {**screen_kwargs, **sim_kwargs},
            allowed_codes=_codes, hot_members=_global_hot_members(mk),
            progress=_report,
        )
        return res
    core = _load_signal_core()
    _ensure_unlock_pack(core)
    import sim_trader

    _report(2, "正在读取 A 股交易日历…")
    end = datetime.now()
    start_date = str(sim_kwargs.get("start_date") or "").strip()
    end_date = str(sim_kwargs.get("end_date") or "").strip()
    cal_end = end_date or end.strftime("%Y%m%d")
    try:
        cal_end_dt = datetime.strptime(cal_end, "%Y%m%d")
    except Exception:
        cal_end_dt = end
    cal_start = min(end, cal_end_dt) - timedelta(days=1000)
    warmup = int(screen_kwargs["year_ma"]) + int(sim_kwargs["sim_days"]) + 60
    cal_start = min(cal_start, cal_end_dt - timedelta(days=warmup))
    if start_date:
        try:
            cal_start = min(cal_start, datetime.strptime(start_date, "%Y%m%d") - timedelta(days=warmup))
        except Exception:
            pass
    cal_rows = core.tushare_call(
        "trade_cal",
        {"exchange": "SSE", "start_date": cal_start.strftime("%Y%m%d"), "end_date": cal_end, "is_open": "1"},
        "cal_date",
    )
    trade_days = sorted({r["cal_date"] for r in cal_rows if r.get("cal_date")})
    if len(trade_days) < int(screen_kwargs["year_ma"]) + 10:
        return {"error": "交易日数据不足，请缩短回溯区间或降低年线天数"}
    sim_dates = [d for d in trade_days if (not start_date or d >= start_date) and (not end_date or d <= end_date)]
    if len(sim_dates) < 10:
        return {"error": "所选回溯区间交易日不足 10 天，请放宽起止日期"}
    sim_kwargs = {**sim_kwargs, "sim_days": len(sim_dates)}

    resonance_sectors = None
    if screen_kwargs.get("resonance_min", 0) > 0:
        try:
            true_hot = get_true_hot_sectors(limit=300)
            resonance_sectors = {str(r.get("name", "")): int(r.get("resonance", 0)) for r in true_hot}
        except Exception:
            resonance_sectors = None

    _report(6, "正在构建候选池（热点板块成分 + 龙头 + 年线）…")
    pool = core.build_candidate_pool(
        trade_days,
        topn=int(screen_kwargs["topn"]),
        max_members=int(screen_kwargs["max_members"]),
        lookback_days=int(screen_kwargs["hot_days"]),
        include_hot_sectors=screen_kwargs["include_hot_sectors"],
        include_leaders=screen_kwargs["include_leaders"],
        include_ma=screen_kwargs["include_ma"],
        resonance_min=int(screen_kwargs.get("resonance_min", 0)),
        resonance_sectors=resonance_sectors,
        progress=lambda p, t: _report(6 + p * 0.16, t),
    )
    if not pool:
        return {"error": "候选池为空，请检查 Tushare 数据"}

    # 与用户选股/实时监控一致：只做主线龙头（主线+热点板块+10大龙头成分内）
    if screen_kwargs.get("mainline_only", True):
        _report(22, "正在限定主线龙头与热点板块范围…")
        allowed, allowed_codes = get_mainline_scope()
        pool = {
            c: e for c, e in pool.items()
            if (set(e.get("hot_sectors") or set()) & allowed)
            or c in allowed_codes or e.get("is_leader")
        }
        if not pool:
            return {"error": "主线范围为空，请确认 ECS 主线快照已就绪或取消「只做主线龙头」"}

    hist_days = int(screen_kwargs["year_ma"]) + 35 + int(sim_kwargs["sim_days"])
    _report(26, f"正在拉取 {len(pool)} 只候选股近 {hist_days} 个交易日日线（最耗时的一步）…")
    hist = core.fetch_history(
        trade_days, pool, hist_days,
        progress=lambda p, t: _report(26 + p * 0.38, t),
    )
    _report(66, f"正在查询近 {int(screen_kwargs['reduction_days'])} 天减持公告…")
    reduction_codes = (
        core.get_reduction_codes(trade_days[-1], lookback_days=int(screen_kwargs["reduction_days"]))
        if screen_kwargs.get("check_reduction", True) else set()
    )
    if screen_kwargs.get("check_unlock", True):
        _report(70, "正在查询未来解禁数据…")
        unlock_check = core.get_unlock_codes(sim_dates[0], int(screen_kwargs.get("unlock_days", 30)))
        if unlock_check is None:
            return {"error": f"未来解禁数据查询失败，回溯已停止（数据未知不视为通过）：{core.LAST_UNLOCK_ERROR}"}
    _report(76, "数据就绪，正在逐日回测模拟（T-1 出信号 · 次日开盘买入）…")
    res = sim_trader.run_simulation(
        trade_days, pool, hist, reduction_codes,
        sim_dates=sim_dates,
        progress=lambda p, t: _report(76 + p * 0.24, t),
        sim_params={**sim_kwargs, **{k: v for k, v in screen_kwargs.items()
                                    if k in ("short_rules", "sell_high_open_1_pct", "sell_high_open_2_pct",
                                             "sell_turnover_pct", "sell_stall_pct", "sell_j_high",
                                             "risk_off", "no_chase_zt", "single_risk_pct",
                                             "buy_min_open_pct", "buy_max_broken", "buy_min_seal_ratio",
                                             "leader_core_score", "mainline_only")}},
        screen_params={
            "year_ma": int(screen_kwargs["year_ma"]),
            "half_ma": int(screen_kwargs["half_ma"]),
            "breakout_near_pct": float(screen_kwargs["breakout_pct"]) / 100.0,
            "min_streak": int(screen_kwargs["min_streak"]),
            "j_threshold": float(screen_kwargs["j_threshold"]),
            "check_reduction": bool(screen_kwargs.get("check_reduction", True)),
            "check_unlock": bool(screen_kwargs.get("check_unlock", True)),
            "unlock_days": int(screen_kwargs.get("unlock_days", 30)),
            "max_3day_gain": float(screen_kwargs.get("max_3day_gain", 7.0)),
            "max_day_gain": float(screen_kwargs.get("max_day_gain", 3.0)),
            "strict_mode": bool(screen_kwargs.get("strict_mode", True)),
            "min_score": int(screen_kwargs.get("min_score", 5)),
            "macd_strict": bool(screen_kwargs.get("macd_strict", False)),
        },
    )
    _report(100, "模拟盘运行完成")
    return res


def _sim_uid(user_id, market="A股"):
    """模拟账户按市场隔离：A股沿用原 user_id（兼容历史账户），港美股加市场后缀实现独立子账户。
    无需新增表字段；ECS 按 params.market 分市场扫描，现金/持仓/成交/净值完全隔离。
    """
    uid = str(user_id)
    return uid if market == "A股" else f"{uid}::{market}"


def _sim_params_defaults(user_id, market="A股"):
    """读取用户已保存的指定市场实时模拟盘参数；旧版账户参数自动补齐新版短线规则预设"""
    if not user_id:
        return {}
    try:
        rows = _sim_sb_get(f"sim_accounts?user_id=eq.{encode_supabase_eq(_sim_uid(user_id, market))}&select=start_cash,params")
        if rows:
            p = dict(rows[0].get("params") or {})
            p["start_cash"] = rows[0].get("start_cash", 50000)
            if p.get("_rule_version", 0) < 3:
                for k in ("mainline_only", "short_rules", "leader_core_score",
                          "buy_min_open_pct", "buy_max_broken", "buy_min_seal_ratio",
                          "buy_min_sector_zt", "sell_high_open_1_pct", "sell_high_open_2_pct",
                          "sell_turnover_pct", "sell_stall_pct", "sell_j_high",
                          "risk_off", "no_chase_zt", "single_risk_pct",
                          "strict_mode", "unlock_days", "check_unlock"):
                    p.setdefault(k, STRATEGY_DEFAULTS[k])
                p.setdefault("stop_loss_pct", STRATEGY_DEFAULTS["stop_loss_pct"])
                # v3 起 A股默认改为「严格 6 条 AND + 解禁 30 天」，存量模拟账户同步迁移
                p["strict_mode"] = True
                p["unlock_days"] = 30
                p["_rule_version"] = 3
            # 基线账户自动跟随当前系统预设；个人 optimized/custom/original 方案不动
            p = preset_store.resolve_strategy_params(
                p, market, SUPABASE_URL, SUPABASE_SECRET_KEY,
                base=market_strategy_defaults(market),
            )
            return p
    except Exception:
        pass
    return {}


# ---- 个人策略方案：按用户与市场隔离；默认跟随自动预设 ----

def _profile_cache_key(user_id, market):
    return f"_strategy_profile::{user_id}::{market}"


def _user_strategy_profile(user_id, market="A股", refresh=False):
    """当前登录用户本人已保存的策略参数（按 user_id + 市场隔离）；未保存过返回 {}，带会话缓存"""
    if not user_id:
        return {}
    ck = _profile_cache_key(user_id, market)
    if not refresh and ck in st.session_state:
        return st.session_state[ck]
    p = _sim_params_defaults(user_id, market) or {}
    st.session_state[ck] = p
    return p


def _save_user_strategy_profile(user_id, market, params):
    """只写当前登录用户自己的 sim_accounts 行（user_id 精确匹配），不影响其他用户，
    也不改动该账户的资金/持仓/启停状态；返回 (ok, msg)"""
    if not user_id:
        return False, "请先登录"
    uid = _sim_uid(user_id, market)
    eq = encode_supabase_eq(uid)
    payload = {**params, "market": market}
    payload.setdefault("_rule_version", STRATEGY_DEFAULTS.get("_rule_version", 3))
    try:
        rows = _sim_sb_get(f"sim_accounts?user_id=eq.{eq}&select=user_id")
        if rows:
            resp = requests.patch(
                f"{SUPABASE_URL}/rest/v1/sim_accounts?user_id=eq.{eq}",
                headers={**get_supabase_headers(use_secret=True), "Prefer": "return=minimal"},
                json={"params": payload, "updated_at": datetime.now().isoformat()},
                timeout=(5, 15),
            )
        else:
            resp = _sim_sb_upsert("sim_accounts", {
                "user_id": uid,
                "start_cash": float(payload.get("start_cash", STRATEGY_DEFAULTS["start_cash"])),
                "enabled": False, "params": payload, "updated_at": datetime.now().isoformat(),
            }, "user_id")
    except Exception as e:
        return False, str(e)[:150]
    ok = resp.status_code in (200, 201, 204)
    if ok:
        st.session_state.pop(_profile_cache_key(user_id, market), None)
    return ok, resp.text[:150]


def _bump_cfg_version(market):
    """参数方案变更后让各页参数控件按新默认值重建（避免旧控件状态残留）"""
    key = f"_cfgver_{market}"
    st.session_state[key] = int(st.session_state.get(key, 0)) + 1


def _sync_session_cfgs(market, params):
    """把新方案同步进本次会话里其他 Tab 已生成的 cfg（推荐池/实操信号等直接读 get_effective_rules，
    若不刷新会沿用切换方案前的旧 j_threshold/高开阈值直到该 Tab 重新渲染）"""
    for key in ("scr_cfg", "live_cfg", "back_cfg"):
        c = st.session_state.get(key)
        if isinstance(c, dict) and c.get("market", "A股") == market:
            c.update({k: v for k, v in params.items() if k in c or k.startswith("_profile")})


def _render_auto_profile_bar(market):
    """自动预设状态条：可停止跟随并恢复原始设置，也可重新启用自动优化。"""
    user_id = st.session_state.get("user_id")
    preset = preset_store.load_current_preset(SUPABASE_URL, SUPABASE_SECRET_KEY, market=market)
    saved = _user_strategy_profile(user_id, market) if user_id else {}
    source = str(saved.get("_profile_source") or "")
    following = source not in ("optimized", "custom", "original")
    preset_ver = str(preset.get("version") or "baseline-v1")
    state_key = f"_active_preset_version_{market}"
    prev_ver = st.session_state.get(state_key)
    if prev_ver and prev_ver != preset_ver and following:
        st.session_state[state_key] = preset_ver
        _bump_cfg_version(market)
        st.rerun()
    st.session_state[state_key] = preset_ver

    confirm_key = f"_confirm_stop_auto_{market}"
    armed = bool(st.session_state.get(confirm_key)) and following
    if not following:
        st.session_state.pop(confirm_key, None)

    with st.container(border=True):
        st.markdown(f"**🤖 自动策略预设 · {market}**")
        if source == "optimized":
            st.info(f"当前：**{market} 旧版个人优化参数**（{saved.get('_profile_applied_at') or '-'}），不随自动预设更新。"
                    f"如需跟随自动预设，请点击“重新启用自动优化”。")
        elif source == "custom":
            st.info(f"当前：**{market} 个人自定义参数**，不随自动预设更新。"
                    f"如需跟随自动预设，请点击“重新启用自动优化”。")
        elif source == "original":
            st.info(f"当前：**已停止自动优化，使用 {market} 原始设置**（{saved.get('_profile_applied_at') or '-'}）。"
                    f"后台仍会评估，但不会覆盖当前账号；可随时重新启用。")
        else:
            st.success(f"当前：**{market} 自动预设 {preset_ver}**，将随后台达标结果自动更新。")
        st.caption("后台每月评估、每季度评审；只有连续两月通过验收且冷却期满才升级，未通过保持原预设。"
                   "停止后仅当前账号恢复原始设置，不影响其他用户；起始资金与回测天数始终保留。")
        c1, c2 = st.columns([1.8, 5.2], vertical_alignment="center")
        with c1:
            if following:
                stop_label = "⚠️ 确认停止并恢复原始设置" if armed else "⏹ 停止自动优化并恢复原始设置"
                stop_clicked = guard_button(stop_label, key=f"prof_auto_stop_{market}",
                                            disabled=not user_id, use_container_width=True)
                resume_clicked = False
            else:
                stop_clicked = False
                resume_clicked = guard_button("▶️ 重新启用自动优化", key=f"prof_auto_resume_{market}",
                                              disabled=not user_id, use_container_width=True)
        with c2:
            if following:
                st.caption("停止后，用户选股、历史回溯与实时模拟盘都会改用原始基线参数。")
            else:
                st.caption("重新启用后，当前账号将跟随该市场后续验收通过的自动预设。")
            st.caption(f"生效时间：{str(preset.get('effective_at') or preset.get('generated_at') or '-')[:19].replace('T', ' ')}"
                       f" ｜ 变更原因：{preset.get('change_reason') or '基线预设'}")
        if armed:
            st.warning("此操作会覆盖当前账号的策略参数。再次点击左侧按钮确认停止并恢复原始设置。")
        if preset.get("history"):
            with st.expander("🗂️ 自动预设版本记录", expanded=False):
                rows = []
                for h in list(preset.get("history") or [])[-12:]:
                    p = h.get("params") or {}
                    rows.append({
                        "版本": h.get("version", ""),
                        "生成时间": str(h.get("generated_at") or "")[:16].replace("T", " "),
                        "上一版": h.get("previous_version", ""),
                        "J上限": p.get("j_threshold", ""),
                        "高开卖①/②": f"{p.get('sell_high_open_1_pct', '')}/{p.get('sell_high_open_2_pct', '')}",
                        "突破%": p.get("breakout_pct", ""),
                        "3日/当日涨幅": f"{p.get('max_3day_gain', '')}/{p.get('max_day_gain', '')}",
                        "变更原因": h.get("change_reason", ""),
                    })
                st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    if stop_clicked and user_id:
        if not armed:
            st.session_state[confirm_key] = True
            st.rerun()
            return
        base = preset_store.baseline_params(market)
        base["start_cash"] = float(saved.get("start_cash", STRATEGY_DEFAULTS["start_cash"]))
        base["sim_days"] = int(saved.get("sim_days", STRATEGY_DEFAULTS["sim_days"]))
        base.update({"market": market, "_profile_source": "original",
                     "_profile_auto_follow": False,
                     "_profile_applied_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                     "_profile_report_at": ""})
        ok, msg = _save_user_strategy_profile(user_id, market, base)
        if ok:
            st.session_state.pop(confirm_key, None)
            _sync_session_cfgs(market, base)
            _bump_cfg_version(market)
            st.rerun()
        else:
            st.error(f"恢复原始设置失败：{msg}")

    if resume_clicked and user_id:
        base = market_strategy_defaults(market)
        base["start_cash"] = float(saved.get("start_cash", STRATEGY_DEFAULTS["start_cash"]))
        base["sim_days"] = int(saved.get("sim_days", STRATEGY_DEFAULTS["sim_days"]))
        base.update({"market": market, "_profile_source": "baseline",
                     "_profile_auto_follow": True,
                     "_profile_applied_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                     "_profile_report_at": ""})
        ok, msg = _save_user_strategy_profile(user_id, market, base)
        if ok:
            st.session_state.pop(confirm_key, None)
            _sync_session_cfgs(market, base)
            _bump_cfg_version(market)
            st.rerun()
        else:
            st.error(f"重新启用自动优化失败：{msg}")


def _render_profile_bar(market):
    """兼容旧引用：统一使用自动预设状态条，不再提供手动应用入口。"""
    return _render_auto_profile_bar(market)


# ---- 实时模拟盘 Supabase 读写 ----

def _sim_sb_get(path):
    """GET Supabase 并解析为 list[dict]；supabase_request 返回 requests.Response"""
    try:
        resp = supabase_request("GET", path, use_secret=True)
        if resp is None or not getattr(resp, "ok", False):
            return []
        data = resp.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return [data]
        return []
    except Exception:
        return []


def _sim_sb_upsert(table, data, on_conflict):
    headers = get_supabase_headers(use_secret=True)
    headers["Prefer"] = "resolution=merge-duplicates,return=representation"
    return requests.post(f"{SUPABASE_URL}/rest/v1/{table}?on_conflict={on_conflict}", headers=headers, json=data)


def _sim_save_account(user_id, start_cash, params, enabled):
    market = str((params or {}).get("market", "A股"))
    payload = dict(params or {})
    if not payload.get("_profile_source"):
        # 新保存的参数若与当前系统预设一致，标记 baseline，之后可自动跟随版本升级；否则视为个人自定义
        _preset = preset_store.load_current_preset(SUPABASE_URL, SUPABASE_SECRET_KEY, market=market)
        payload["_profile_source"] = "baseline" if preset_store.is_baselike(
            payload, preset_store.baseline_params(market)) else "custom"
    return _sim_sb_upsert("sim_accounts", {
        "user_id": _sim_uid(user_id, market), "start_cash": float(start_cash),
        "enabled": bool(enabled), "params": payload,
        "updated_at": datetime.now().isoformat(),
    }, "user_id")


def _sim_reset_account(user_id, start_cash, market="A股"):
    uid = encode_supabase_eq(_sim_uid(user_id, market))
    for tbl in ("sim_positions", "sim_trades", "sim_equity"):
        supabase_request("DELETE", f"{tbl}?user_id=eq.{uid}", use_secret=True)
    _sim_sb_upsert("sim_accounts", {
        "user_id": _sim_uid(user_id, market), "start_cash": float(start_cash),
        "cash": float(start_cash), "enabled": False, "params": {"market": market},
        "last_scan_at": None, "updated_at": datetime.now().isoformat(),
    }, "user_id")


def render_live_sim():
    """实时监控 Tab：ECS 常驻引擎盘中每 30 秒共享扫描，按市场规则自动买卖"""
    mk = render_market_selector("livesim", compact=True)
    prof = mp.get_profile(mk)
    st.markdown(f"### 🟢 实时模拟盘 · {mk}")
    st.caption(f"当前按 **{mk}** 规则执行：{prof['leader_model']} ｜ {prof['trade_hours']} ｜ {prof['cost_desc']}。ECS 每 30 秒共享一次行情与信号，盘中满足条件自动买卖，关掉网页后仍继续运行。")
    render_mainline_summary_panel(compact=True, market=mk)
    render_futu_live_hot_panel(compact=True, market=mk)
    m = get_live_mainline(mk)
    sent = m.get("sentiment") or {}
    if sent:
        st.caption(
            f"📐 当前{mk}盘面：{sent.get('stage','-')} → 仓位 {sent.get('position_band','-')}（单票上限 {sent.get('single_cap','-')}）；"
            "具体买卖阈值见下方「短线买卖规则」，参数全部可输入并与用户选股/历史回溯一致"
        )

    if not st.session_state.get("authenticated"):
        st.info("请登录后配置并查看你的实时模拟账户。")
        return

    user_id = st.session_state.user_id
    sim_uid = _sim_uid(user_id, mk)
    uid = encode_supabase_eq(sim_uid)
    accounts = _sim_sb_get(f"sim_accounts?user_id=eq.{uid}&select=*")
    acc = accounts[0] if accounts else {}
    has_account = bool(accounts)
    saved = _sim_params_defaults(user_id, mk) or acc.get("params") or {}
    if saved.get("market") != mk:
        saved = market_strategy_defaults(mk)
    defaults = {**saved, "start_cash": acc.get("start_cash", 50000)}

    # 引擎在线状态（只看当前市场子账户）
    last_scan = acc.get("last_scan_at")
    online = False
    if last_scan:
        try:
            online = (datetime.now() - datetime.fromisoformat(last_scan.replace("Z", "+00:00")).replace(tzinfo=None)).total_seconds() < 180
        except Exception:
            online = False
    if online:
        st.markdown("🟢 **ECS 引擎在线**（最近扫描：" + str(last_scan)[11:19] + "）")
    elif has_account:
        st.markdown(f"🟡 **引擎待机 / 非交易时段**（{mk}交易时段 {prof['trade_hours']} 自动扫描）")
    else:
        st.markdown(f"⚪ **{mk} 独立模拟账户尚未开通**（与 A股账户资金、持仓与净值完全隔离）")

    cfg = render_strategy_settings("live", defaults, screen_expanded=False, rules_expanded=True, risk_expanded=True)
    render_short_term_rules_panel(rules=cfg, market=mk)

    # 模拟盘启停状态：预设不启动，单一操作入口，避免勾选框与按钮语义重复
    is_running = bool(acc.get("enabled", False))
    if is_running:
        st.success("🟢 **模拟盘已启动**：ECS 引擎盘中每 30 秒自动扫描并买卖")
    else:
        st.info("⚪ **模拟盘未启动（预设）**：设置好参数后点「▶️ 启动模拟盘」开始自动买卖")

    def _live_save(enabled_flag):
        return _sim_save_account(user_id, cfg["start_cash"], cfg, enabled_flag)

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        if is_running:
            if guard_button("💾 更新参数", type="primary", key="live_sim_save", use_container_width=True):
                resp = _live_save(True)
                if resp.status_code in (200, 201, 204):
                    st.success("✅ 参数已更新，ECS 引擎继续按新参数执行")
                else:
                    st.error(f"保存失败：{resp.text[:150]}")
        else:
            if guard_button("▶️ 启动模拟盘", type="primary", key="live_sim_start", use_container_width=True):
                resp = _live_save(True)
                if resp.status_code in (200, 201, 204):
                    st.success("✅ 模拟盘已启动，ECS 引擎将在交易时段自动买卖")
                    st.rerun()
                else:
                    st.error(f"启动失败：{resp.text[:150]}")
    with c2:
        if is_running:
            if guard_button("⏸ 暂停模拟盘", key="live_sim_pause", use_container_width=True):
                resp = _live_save(False)
                if resp.status_code in (200, 201, 204):
                    st.success("✅ 模拟盘已暂停，ECS 引擎停止自动买卖")
                    st.rerun()
                else:
                    st.error(f"暂停失败：{resp.text[:150]}")
        else:
            if guard_button("💾 仅保存参数", key="live_sim_save_only", use_container_width=True):
                resp = _live_save(False)
                if resp.status_code in (200, 201, 204):
                    st.success("✅ 参数已保存，模拟盘保持未启动")
                else:
                    st.error(f"保存失败：{resp.text[:150]}")
    with c3:
        if guard_button("🔄 刷新账户", key="live_sim_refresh", use_container_width=True):
            st.rerun()
    with c4:
        if guard_button("♻️ 重置为起始资金", key="live_sim_reset", use_container_width=True):
            _sim_reset_account(user_id, cfg["start_cash"], mk)
            st.success("✅ 已清空持仓/成交/净值，账户重置")
            st.rerun()

    st.markdown("---")
    all_positions = _sim_sb_get(f"sim_positions?user_id=eq.{uid}&order=buy_date.desc")
    all_trades = _sim_sb_get(f"sim_trades?user_id=eq.{uid}&order=id.desc&limit=200")
    equity = _sim_sb_get(f"sim_equity?user_id=eq.{uid}&order=trade_date.asc")
    # 按当前市场隔离持仓与成交，避免 A股/港股/美股 混显
    positions = [x for x in all_positions if mp.market_of_code(x.get("ts_code", "")) == mk]
    trades = [x for x in all_trades if mp.market_of_code(x.get("ts_code", "")) == mk]
    cur = prof["currency"]

    if has_account:
        cash = float(acc.get("cash", cfg["start_cash"]))
        start_cash = float(acc.get("start_cash", cfg["start_cash"]))
        pos_value = sum(float(x.get("buy_price", 0)) * int(x.get("shares", 0)) for x in positions)
        total = cash + pos_value
        closed = [x for x in trades if x.get("sell_date")]
        wins = [x for x in closed if float(x.get("pnl", 0)) > 0]
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("可用现金", f"{cur}{cash:,.2f}")
        m2.metric("账户总资产", f"{cur}{total:,.2f}")
        m3.metric("累计收益率", f"{(total / start_cash - 1) * 100:+.2f}%", delta_color="inverse")
        m4.metric("当前持仓", f"{len(positions)} 只")
        m5.metric("已平仓胜率", f"{(len(wins) / len(closed) * 100) if closed else 0:.1f}%", f"{len(wins)}/{len(closed)} 笔")
        st.caption(f"注：以上仅统计 **{mk} 独立模拟账户**（共 {len(trades)} 条成交：买入 {len(trades)-len(closed)} / 已平仓 {len(closed)}）；"
                   "现金、持仓与净值与其他市场完全隔离，持仓市值按买入价估算。")

        if equity:
            df_eq = pd.DataFrame(equity)
            fig = go.Figure()
            fig.add_trace(go.Scatter(
                x=df_eq["trade_date"], y=df_eq["equity"], mode="lines", name="总资产",
                fill="tozeroy", fillcolor="rgba(255,75,75,0.10)", line=dict(color="#ff4b4b", width=2),
            ))
            fig.update_layout(title=f"实时模拟盘净值曲线（{mk} · {cur}）", height=300,
                              margin=dict(l=20, r=20, t=45, b=20),
                              xaxis_title="交易日", yaxis_title=f"资产（{prof['money_unit']}）")
            st.plotly_chart(fig, use_container_width=True)
    else:
        st.info(f"🪙 **{mk} 尚未启用独立模拟盘**：上方参数已按 {mk} 规则就绪，点「▶️ 启动模拟盘」后将以 "
                f"{cur}{cfg['start_cash']:,.2f} 独立起算，与 A股账户资金、持仓、净值完全隔离，不会显示 A股账户金额。")

    sub_pos, sub_log = st.tabs(["📌 当前持仓", "📋 自动成交记录"])
    with sub_pos:
        if positions:
            st.dataframe(_format_sim_table(positions, "positions"), use_container_width=True, hide_index=True)
        else:
            st.info(f"当前 {mk} 空仓，等待盘中买点信号")
    with sub_log:
        if trades:
            st.dataframe(_format_sim_table(trades, "trades"), use_container_width=True, hide_index=True)
        else:
            st.info(f"暂无 {mk} 自动成交记录（ECS 盘中触发买入/卖出后会自动写入）")


def render_backtest_sim():
    """历史回溯 Tab：可输入任意过往起止日期（默认近半年），按市场口径验证参数"""
    mk = render_market_selector("backtest", compact=True)
    prof = mp.get_profile(mk)
    st.markdown(f"### 📈 历史回溯模拟 · {mk}")
    st.caption(f"用与「用户选股 / 实时监控」完全相同的 6 条件 + 短线买卖规则回测指定过往区间（默认近半年）；{mk}口径：{prof['cost_desc']}；信号用 T-1 收盘数据，买入按次日开盘")

    # 回溯时间区间：预设半年，用户可自由输入任意过往起止日期
    today = datetime.now().date()
    default_start = today - timedelta(days=180)
    date_key = f"back_{mk}_date_range"
    if date_key not in st.session_state:
        st.session_state[date_key] = (default_start, today)
    st.markdown("#### 🕒 回溯时间区间")
    d1, d2, d3 = st.columns([1, 2, 2], vertical_alignment="center")
    with d1:
        st.caption("起止日期可自行输入")
    with d2:
        dates = st.date_input("模拟过往时间", value=st.session_state[date_key],
                              min_value=datetime(2020, 1, 1).date(), max_value=today,
                              key=date_key)
    if isinstance(dates, (tuple, list)) and len(dates) == 2:
        start_d, end_d = dates
    else:
        start_d, end_d = default_start, today
    if start_d > end_d:
        st.error("起始日期不能晚于结束日期，请重新选择")
        return
    span = (end_d - start_d).days + 1
    est_days = max(10, min(1000, int(round(span * 5 / 7))))
    with d3:
        st.info(f"**{start_d} ~ {end_d}** ｜ {span} 个自然日（约 {est_days} 个交易日）")

    cfg = render_strategy_settings("back", screen_expanded=False, rules_expanded=True, risk_expanded=True, show_backtest_days=False)
    cfg["start_date"] = start_d.strftime("%Y%m%d")
    cfg["end_date"] = end_d.strftime("%Y%m%d")
    cfg["sim_days"] = est_days
    st.session_state["back_cfg"] = cfg
    render_short_term_rules_panel(rules=cfg, market=mk)

    col_run, col_note = st.columns([1, 4], vertical_alignment="center")
    with col_run:
        run_btn = guard_button("▶️ 运行模拟盘", type="primary", key="sim_run_btn", use_container_width=True)
    with col_note:
        st.caption("并发拉取日线，约 60–90 秒 · 专业版无限使用，免费用户可试用 30 次")

    if run_btn:
        if not consume_free_trial(st.session_state.user_id, st.session_state.get("access_token")):
            st.warning("免费 30 次已用完，请升级专业版")
        else:
            # 与用户选股一致的实时进度条：逐阶段提示，避免误以为卡死而重复点击
            _bar = st.progress(0)
            _label = st.empty()
            _label.caption("⏳ 正在准备历史回溯模拟…")

            def _sim_progress(pct, text):
                _bar.progress(max(0, min(100, int(pct))))
                _label.caption(f"⏳ {text}")

            try:
                res = run_simulator(cfg, cfg, progress=_sim_progress)
                _bar.progress(100)
                _label.caption("✅ 模拟盘运行完成")
                st.session_state["sim_result"] = res
                st.session_state["sim_params"] = cfg
            except Exception as e:
                _bar.empty()
                _label.empty()
                st.session_state["sim_result"] = {"error": str(e)[:200]}

    res = st.session_state.get("sim_result")
    if not res:
        return
    run_cfg = st.session_state.get("sim_params") or {}
    if (run_cfg.get("start_date") != cfg["start_date"]
            or run_cfg.get("end_date") != cfg["end_date"]
            or run_cfg.get("market") != mk):
        st.info("回溯时间区间或市场已变更，请重新点击「▶️ 运行模拟盘」刷新结果。")
        return
    if res.get("error"):
        st.warning(f"模拟盘未完成：{res['error']}")
        return

    cur = prof["currency"]
    st.caption(f"📅 模拟区间 {res['period']} | 起始 {cur}{res['start_cash']:,.2f} | 买点信号 {res['signals_count']} 次")
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("期末总资产", f"{cur}{res['end_equity']:,.2f}")
    m2.metric("总收益率", f"{res['total_return']:+.2f}%", delta_color="inverse")
    m3.metric("最大回撤", f"-{res['max_drawdown']:.2f}%")
    m4.metric("已平仓胜率", f"{res['win_rate']:.1f}%", f"{res['wins']}/{res['trades']} 笔")
    m5.metric("当前持仓", f"{len(res['positions'])} 只")

    eq = pd.DataFrame(res["equity_curve"])
    if not eq.empty:
        fig = go.Figure()
        fig.add_trace(go.Scatter(
            x=eq["date"], y=eq["equity"], mode="lines", name="总资产",
            fill="tozeroy", fillcolor="rgba(255,75,75,0.10)",
            line=dict(color="#ff4b4b", width=2),
        ))
        fig.update_layout(
            title=f"模拟盘净值曲线（{mk}）", height=320,
            margin=dict(l=20, r=20, t=45, b=20),
            xaxis_title="交易日", yaxis_title=f"资产（{prof['money_unit']}）",
        )
        st.plotly_chart(fig, use_container_width=True)

    sub_pos, sub_log = st.tabs(["📌 当前持仓", "📋 交易明细"])
    with sub_pos:
        if res["positions"]:
            pos_df = pd.DataFrame(res["positions"])
            if "买入时间" in pos_df.columns:
                pos_df["买入时间"] = pos_df["买入时间"].map(_fmt_sim_date)
            st.dataframe(pos_df, use_container_width=True, hide_index=True)
        else:
            st.info("当前空仓")
    with sub_log:
        if res["trade_log"]:
            log_df = pd.DataFrame(res["trade_log"])
            for _c in ("买入时间", "卖出时间"):
                if _c in log_df.columns:
                    log_df[_c] = log_df[_c].map(_fmt_sim_date)
            # 列顺序：代码/名称在前，时间带具体时点（09:30 开盘 / 15:00 收盘 / 盘中触发），与实时模拟盘成交表口径一致
            _order = ["代码", "名称", "方向", "买入时间", "卖出时间", "股数",
                      "买入价", "卖出价", "盈亏", "盈亏%", "持有天数", "原因"]
            _cols = [_c for _c in _order if _c in log_df.columns] + [_c for _c in log_df.columns if _c not in _order]
            st.dataframe(log_df[_cols], use_container_width=True, hide_index=True)
        else:
            st.info("模拟区间内尚无成交记录")
    st.caption("⚠️ 交易明细含买入/卖出方向；日线数据不含盘中分时均价与封单，高开/滞涨/J回落等卖点按日线可观测字段近似，退潮期与封板盘口过滤以实时监控为准。模拟结果仅供策略研究参考，不构成投资建议。")


def render_simulator():
    """实时模拟盘主入口：ECS 自动买卖（历史回溯模拟已提为顶层同级 Tab）"""
    render_live_sim()


# ==================== 微信提醒绑定（用户自助，数据存 Supabase） ====================

PUSH_TIME_LABELS = {
    "08:30": "08:30 盘前早",
    "09:00": "09:00 盘前（推荐）",
    "09:30": "09:30 开盘",
    "10:30": "10:30 早盘中",
    "11:30": "11:30 午间",
    "13:30": "13:30 午后开盘",
    "14:30": "14:30 尾盘前",
    "15:00": "15:00 收盘",
    "18:00": "18:00 盘后",
}
MAX_PUSH_TIMES = 5


def _parse_push_times(raw):
    """解析逗号分隔的发送时间，兼容旧的单值 09:00"""
    import re
    items = re.split(r"[,，\s]+", str(raw or "09:00"))
    times = [x.strip() for x in items if x.strip() in PUSH_TIME_LABELS]
    return list(dict.fromkeys(times))[:MAX_PUSH_TIMES] or ["09:00"]


def get_wechat_push_setting(user_id, access_token=None):
    """读取当前用户的微信提醒设置"""
    default = {"sendkey": "", "enabled": True, "send_time": "09:00", "send_times": ["09:00"]}
    try:
        resp = supabase_request(
            "GET", f"{PUSH_SETTINGS_TABLE}?user_id=eq.{encode_supabase_eq(str(user_id))}&select=*",
            use_secret=True,
        )
        if resp.status_code == 200:
            rows = resp.json() or []
            if rows:
                r = dict(default)
                r.update(rows[0])
                times = _parse_push_times(r.get("send_time"))
                r["send_times"] = times
                r["send_time"] = ",".join(times)
                return r
    except Exception:
        pass
    return default


def save_wechat_push_setting(user_id, sendkey, enabled=True, send_times=None):
    """保存用户 SendKey、开关与最多 5 个发送时间（逗号分隔存 send_time）"""
    times = _parse_push_times(send_times if isinstance(send_times, str) else ",".join(send_times or []))
    try:
        payload = {
            "user_id": str(user_id),
            "sendkey": (sendkey or "").strip(),
            "enabled": bool(enabled),
            "send_time": ",".join(times),
            "updated_at": datetime.now().isoformat(),
        }
        headers = get_supabase_headers(use_secret=True)
        headers["Prefer"] = "resolution=merge-duplicates,return=representation"
        url = f"{SUPABASE_URL}/rest/v1/{PUSH_SETTINGS_TABLE}?on_conflict=user_id"
        resp = requests.post(url, headers=headers, json=payload)
        if resp.status_code == 400 and "42703" in resp.text:
            payload.pop("send_time")
            resp = requests.post(url, headers=headers, json=payload)
            if resp.status_code in (200, 201, 204):
                return True, "已保存，但发送时间未生效；请在 Supabase 执行 ALTER TABLE 添加 send_time 列"
        if resp.status_code in (200, 201, 204):
            return True, "已保存"
        return False, f"保存失败({resp.status_code}): {resp.text[:120]}"
    except Exception as e:
        return False, str(e)[:120]


def _load_mainline_core():
    import os as _os, sys as _sys
    root = _os.path.dirname(_os.path.abspath(__file__))
    scripts = _os.path.join(root, "scripts")
    if scripts not in _sys.path:
        _sys.path.insert(0, scripts)
    import mainline_core as _mc
    return _mc


def build_test_push_message(news, results, buy_date="", params_desc="", mainline=None):
    """组装「推送」消息：十大财经新闻 + 市场主线 + 热点板块 + 10大龙头股 + 用户选股结果"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    mc = _load_mainline_core()
    m = mainline or get_live_mainline()
    if m:
        lines = [mc.build_wechat_block(m, include_leaders=True, include_news=True)]
    else:
        lines = [f"### 📰 十大重点财经新闻（{now}）", ""]
        if news:
            for i, n in enumerate(news[:10], 1):
                title = (n.get("title") or "").replace("|", "｜")
                src = (n.get("source") or "未知来源").replace("|", "｜")
                lines.append(f"{i}. [{title}]({n.get('link', '')})")
                lines.append(f"> {n.get('topic', '')} · {src} · {n.get('pub_date', '')}")
                lines.append("")
        else:
            lines.append("> 新闻暂时无法获取，请稍后在 App 重试")
            lines.append("")
    lines += ["---", "", f"### 🎯 用户选股结果（{params_desc or '默认6条件'}）", ""]
    if results:
        lines.append(f"信号日 {buy_date}，共 {len(results)} 只符合：")
        lines.append("")
        for i, r in enumerate(results[:10], 1):
            lines.append(
                f"**{i}. {r['name']}（{r['code']}）** ¥{r['close']:.2f}"
                f"{('｜' + str(r.get('rating', '-')) + '级 ' + str(r.get('score')) + '分 潜力' + str(r.get('potential', '-'))) if r.get('score') is not None else ''}\n"
                f"> {r['ma_desc']}｜MACD红柱连{r['macd_streak']}日递增｜J={r['j']:.1f}｜前3日{r.get('gain_3d', 0):+.2f}%｜当日{r.get('gain_day', 0):+.2f}%｜{r['source']}"
            )
            lines.append("")
    else:
        lines.append("> 当前参数下暂无达标标的，可在「用户选股」调整质量分或参数后再测")
        lines.append("")
    lines.append("---\n**执行纪律**：次日高开≥5% 9:30-9:35 分两笔卖；高开2%-5% 看9:35均价线；平/低开直接走；硬止损 -5%，单笔亏损 ≤ 总资金3%；高位换手>15%且涨幅<3%、KDJ J从>100回落减仓")
    lines.append("\n*以上为交易逻辑推演，不构成投资建议，短线交易风险极高，请自行决策并严格控制仓位*")
    return f"📰主线+选股 {now[5:16]}"[:32], "\n\n".join(lines)


def render_wechat_push_settings():
    """左侧栏：输入 SendKey、最多选 5 个发送时间、测试推送、开关每日提醒"""
    st.markdown("#### 🔔 微信买点提醒")
    st.caption("微信扫码关注「方糖 Connect」→ 复制 SendKey 粘贴下方，绑定一次即自动推送")
    st.markdown("[获取 SendKey（10秒）](https://sct.ftqq.com/sendkey)")

    if not st.session_state.get("authenticated"):
        if guard_button("🔐 登录后绑定微信提醒", key="wx_login_guard", use_container_width=True):
            pass
        return

    user_id = st.session_state.user_id
    setting = get_wechat_push_setting(user_id)
    sendkey = st.text_input(
        "微信 SendKey（SCT 开头）",
        value=setting.get("sendkey", ""),
        type="password",
        key="wx_sendkey_input",
        placeholder="SCT51219...",
    )
    time_keys = list(PUSH_TIME_LABELS.keys())
    selected_times = st.multiselect(
        f"每日发送时间（最多选 {MAX_PUSH_TIMES} 个）",
        options=time_keys,
        default=setting.get("send_times", ["09:00"]),
        max_selections=MAX_PUSH_TIMES,
        format_func=lambda k: PUSH_TIME_LABELS[k],
        key="wx_send_times",
        help="Server酱免费版每天 5 条，勾选最多 5 个时间点；同一交易日多次提醒基于同一份日线信号，内容相同",
    )
    if not selected_times:
        selected_times = ["09:00"]
    enabled = st.checkbox("开启每日微信提醒", value=bool(setting.get("enabled", True)), key="wx_enabled")
    st.caption("点「推送」立即发送十大财经新闻 + 市场主线 + 热点板块 + 10大龙头股 + 用户选股结果；每日定时推送由 ECS 准时执行（不再受 GitHub Actions 调度延迟影响）")

    c1, c2 = st.columns(2)
    with c1:
        if guard_button("💾 保存", key="wx_save_btn", use_container_width=True):
            if not (sendkey or "").strip():
                st.warning("请先填写 SendKey")
            elif not consume_free_trial(user_id, st.session_state.get("access_token")):
                st.warning("免费 30 次已用完，请升级专业版")
            else:
                ok, msg = save_wechat_push_setting(user_id, sendkey, enabled, selected_times)
                if ok:
                    st.success(f"✅ {msg}（{', '.join(selected_times)}）")
                else:
                    st.error(msg)
    with c2:
        if guard_button("📤 推送", key="wx_test_btn", use_container_width=True):
            if not (sendkey or "").strip():
                st.warning("请先填写 SendKey")
            else:
                with st.spinner("正在汇总十大财经新闻 + 市场主线 + 热点板块 + 10大龙头 + 选股结果，首次约需 40–60 秒..."):
                    news = get_finance_news(limit=10)
                    mainline = get_live_mainline()
                    if not mainline:
                        try:
                            mc = _load_mainline_core()
                            ml = mc.analyze(news=news)
                            slim = {k: ml.get(k) for k in (
                                "verdict", "sentiment", "mainline", "hot_sectors",
                                "top10_leaders", "amount_top10", "pct_top10", "news", "zt_map", "updated_at"
                            )}
                            slim["id"] = 1
                            _sim_sb_upsert("live_mainline", [slim], "id")
                            mainline = ml
                        except Exception as e:
                            print(f"即时主线分析失败（降级为仅新闻+选股）: {e}")
                    cached = st.session_state.get("scr_results") or []
                    if cached:
                        results = cached
                        stats = st.session_state.get("scr_stats") or {}
                        buy_date = stats.get("buy_date", "")
                        params_desc = "当前用户选股参数"
                    else:
                        try:
                            results, stats = run_user_screener()
                            buy_date = stats.get("buy_date", "")
                            params_desc = "默认6条件（热点板块+龙头股）"
                        except Exception as e:
                            results, stats = [], {"error": str(e)[:120]}
                            buy_date, params_desc = "", "默认6条件"
                    core = _load_signal_core()
                    title, desp = build_test_push_message(news, results, buy_date, params_desc, mainline=mainline)
                    ok, msg = core.send_wechat(sendkey.strip(), title, desp)
                if ok:
                    st.success(
                        f"✅ 已推送：十大财经新闻（{len(news)}条）+ 市场主线 + 热点板块 + 10大龙头股 + "
                        f"选股结果（{len(results)}只），请查看微信「方糖 Connect」服务号"
                    )
                    save_wechat_push_setting(user_id, sendkey.strip(), enabled, selected_times)
                else:
                    st.error(f"推送失败：{msg}")


# ==================== 市场主线总结（ECS 四层共振写入 Supabase，App 只读） ====================

@st.cache_data(ttl=60)
def get_live_mainline(market="A股"):
    """读取当前市场的 ECS 主线快照（A股 id=1 / 港股 id=2 / 美股 id=3，60秒缓存）"""
    try:
        mid = mp.mainline_id(market)
        rows = _sim_sb_get(f"live_mainline?select=*&id=eq.{mid}&limit=1")
        return rows[0] if rows else {}
    except Exception:
        return {}


@st.cache_data(ttl=600)
def _deepseek_mainline_note(snapshot_json):
    """DeepSeek 仅做文字润色：只传入已核实事实，禁止新增数字或标的；失败返回空串降级"""
    if not DEEPSEEK_API_KEY:
        return ""
    try:
        import json as _json
        facts = _json.loads(snapshot_json)
        prompt = (
            "你是A股超短线交易助手。仅根据下列已核实的真实事实，写一段不超过80字的中文盘面主线解读，"
            "语言简洁、只陈述事实与条件，不预测涨跌、不推荐买卖、不新增任何数字或股票名称、不使用绝对化措辞。\n"
            "事实：" + _json.dumps(facts, ensure_ascii=False)
        )
        text = _deepseek_chat(prompt, max_tokens=160, timeout=6)
        return text.strip()[:200]
    except Exception:
        return ""


def _mainline_json_for_llm(m):
    """只保留可核实事实，供 DeepSeek 润色，不传推测"""
    sent = m.get("sentiment") or {}
    return json.dumps({
        "date": m.get("date"), "verdict": m.get("verdict"),
        "stage": sent.get("stage"), "position_band": sent.get("position_band"),
        "seal_rate": sent.get("seal_rate"), "max_board": sent.get("max_board"),
        "prev_premium": sent.get("prev_premium_txt"),
        "mainline": (m.get("mainline") or {}).get("name"),
        "hot_top3": [x.get("name") for x in (m.get("hot_sectors") or [])[:3]],
        "leader_top3": [x.get("name") for x in (m.get("top10_leaders") or [])[:3]],
    }, ensure_ascii=False)


def render_mainline_summary_panel(compact=False, market=None):
    """市场主线总结：按市场切换四层共振口径（A股涨停梯队 / 港美股资金催化梯队）"""
    mk = market or current_market()
    prof = mp.get_profile(mk)
    cur = prof["currency"]
    is_a = mk == "A股"
    m = get_live_mainline(mk)
    if not m:
        if not compact:
            st.info(f"🎯 {mk}主线快照暂未就绪（ECS 引擎每 5 分钟刷新一次并写入 Supabase）；下方富途实时热点与行情榜单仍可参考。")
        return
    sent = m.get("sentiment") or {}
    verdict = m.get("verdict") or "主线未获取"
    ml = m.get("mainline") or {}
    updated = str(m.get("updated_at") or "")[11:19] or "--:--:--"
    if compact:
        st.caption(f"🎯 {mk}主线：{verdict} ｜ {sent.get('stage','-')} ｜ 仓位 {sent.get('position_band','-')}")
        return

    c_title, c_src = st.columns([6, 4], vertical_alignment="center")
    with c_title:
        st.markdown(f"#### 🎯 {mk}市场主线总结（四层共振）")
    with c_src:
        st.caption((f"数据源：东财快讯+板块榜+涨停池+十大成交" if is_a else
                    f"数据源：东财快讯+富途板块+涨幅/成交额榜（无涨停梯队）") + f" · 更新 {updated} · 盘中每 5 分钟刷新")
    st.caption("主线 = 新闻催化 × 板块合力 × " + ("涨停梯队" if is_a else "资金强势梯队") +
               " × 大资金，至少 3 层命中；情绪周期决定仓位，不硬凑主线")

    note = _deepseek_mainline_note(_mainline_json_for_llm(m))
    if note:
        st.info(f"🤖 AI 解读（仅基于上述真实数据润色）：{note}")

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("情绪周期", sent.get("stage", "-"))
    k2.metric("建议仓位", sent.get("position_band", "-"))
    if is_a:
        k3.metric("封板率", f"{sent.get('seal_rate', '-')}%")
        k4.metric("最高连板", f"{sent.get('max_board', '-')} 板")
        k5.metric("昨涨停溢价", sent.get("prev_premium_txt", "未获取"))
        st.caption(f"涨停 {sent.get('limit_up','-')} 家 / 炸板 {sent.get('broken_board','-')} 家 ｜ "
                   f"单票上限 {sent.get('single_cap','-')} ｜ 可做模式：{sent.get('mode','-')}")
    else:
        k3.metric("指数涨跌", f"{sent.get('index_pct', '-')}%")
        k4.metric("上涨占比", f"{sent.get('up_ratio', '-')}%")
        k5.metric("单票上限", sent.get("single_cap", "-"))
        st.caption(f"{mk}无涨跌停/连板/封板率，以指数强弱、上涨广度与成交额替代涨停梯队 ｜ 可做模式：{sent.get('mode','-')}")
    st.markdown(f"**结论：{verdict}**")
    if ml:
        st.caption(
            f"主线证据：新闻催化 {ml.get('c1',0)}/2 · 板块合力 {ml.get('c2',0)}/2 · "
            f"{'涨停梯队' if is_a else '资金梯队'} {ml.get('c3',0)}/2 · 大资金 {ml.get('c4',0)}/2 ｜ "
            f"领涨 {ml.get('lead_name') or '--'}"
            + (f" ｜ 涨停 {ml.get('zt_cnt',0)} 家" if is_a else "")
        )

    with st.expander("🔥 热点板块 + 10大龙头股 + 十大成交/涨幅（点击展开）", expanded=False):
        hot = m.get("hot_sectors") or []
        if hot:
            st.markdown("**热点板块（四层评分 TOP10）**")
            rows = [{
                "排名": i, "板块": s.get("name"), "类型": s.get("kind"),
                "涨幅%": round(float(s.get("pct") or 0), 2),
                "成交额(亿)": round(float(s.get("amount") or 0) / 1e8, 1),
                "领涨股": s.get("lead_name") or "--", "共振层数": f"{s.get('layers',0)}/4",
            } for i, s in enumerate(hot[:10], 1)]
            if is_a:
                for r, s in zip(rows, hot[:10]):
                    r["涨停家数"] = s.get("zt_cnt", 0)
                    r["最高连板"] = s.get("max_lbc", 0)
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        leaders = m.get("top10_leaders") or []
        if leaders:
            st.markdown(f"**🐂 10大龙头股（{'六维打板' if is_a else '六维资金催化'}打分，满分12；≥9核心、7–8备选）**")
            rows = [{
                "代码": r.get("code"), "名称": r.get("name"), "题材": r.get("sector"),
                "评分": r.get("score"), "分级": r.get("grade"),
                "换手%": r.get("turnover"), "买点": r.get("buy_cond"), "止损": r.get("stop_loss"),
            } for r in leaders[:10]]
            if is_a:
                for r, x in zip(rows, leaders[:10]):
                    r["连板"] = x.get("lbc")
                    r["封单(亿)"] = x.get("fund_yi")
                    r["封单/流通%"] = x.get("seal_ratio")
                    r["流通(亿)"] = x.get("float_yi")
                    r["炸板"] = x.get("zbc")
            else:
                for r, x in zip(rows, leaders[:10]):
                    r["量比"] = x.get("volume_ratio")
                    r[f"成交额({cur}亿)"] = round(float(x.get("amount") or 0) / 1e8, 2)
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
            st.caption("注：以上为交易逻辑推演，不构成投资建议。")
        amt = m.get("amount_top10") or []
        pct = m.get("pct_top10") or []
        if amt or pct:
            st.markdown("**📊 十大成交额 / 十大涨幅（交叉验证主线）**")
            if amt:
                st.caption("成交额TOP10：" + "、".join(
                    f"{x['name']} {cur}{float(x.get('amount') or 0)/1e8:.1f}亿({float(x.get('pct') or 0):+.2f}%)"
                    for x in amt[:10]))
            if pct:
                st.caption("涨幅TOP10（已剔除ST/低流动性/ETF）：" + "、".join(
                    f"{x['name']} {float(x.get('pct') or 0):+.2f}%" for x in pct[:10]))


@st.cache_data(ttl=60)
def get_futu_live_hot(market="A股"):
    """读取当前市场 ECS 富途实时引擎写入的「实时热点板块 TOP15 + 实时龙头股」"""
    try:
        lo, hi = mp.rank_range(market)
        rows = _sim_sb_get(f"live_hot_sectors?rank_no=gte.{lo}&rank_no=lte.{hi}&order=rank_no.asc")
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def render_futu_live_hot_panel(compact=False, market=None):
    """展示当前市场富途 OpenD 实时热点板块 TOP15 + 板块内实时龙头股"""
    mk = market or current_market()
    cur = mp.get_profile(mk)["currency"]
    rows = get_futu_live_hot(mk)
    if not rows:
        if not compact:
            st.info(f"⚡ {mk}富途实时热点暂未就绪（ECS 引擎交易时段每 60 秒刷新一次）；主线与行情榜单仍可参考。")
        return
    updated = str(rows[0].get("updated_at") or "")[11:19] or "--:--:--"
    if compact:
        top3 = " ｜ ".join(
            f"{r.get('sector_name', '')} {float(r.get('pct_change') or 0):+.2f}% → "
            f"{r.get('leader_name') or '--'}({float(r.get('leader_pct') or 0):+.2f}%)"
            for r in rows[:3]
        )
        st.caption(f"⚡ {mk}富途实时热点（{updated}）：{top3}")
        return

    c_title, c_src = st.columns([6, 4], vertical_alignment="center")
    with c_title:
        st.markdown(f"#### ⚡ {mk}富途实时热点 TOP15 + 实时龙头股")
    with c_src:
        st.caption(f"数据源：富途 OpenD 实时（{mp.get_profile(mk)['futu_market']}）· 更新 {updated} · 盘中每 60 秒刷新")
    st.caption("板块涨幅由富途板块指数实时计算；实时龙头=板块成分股中涨幅与成交额综合分最高，已剔除伪概念")
    df = pd.DataFrame([
        {
            "排名": r.get("rank_no"),
            "板块": r.get("sector_name"),
            "板块涨幅%": round(float(r.get("pct_change") or 0), 2),
            f"成交额({cur}亿)": round(float(r.get("turnover") or 0) / 1e8, 1),
            "实时龙头": r.get("leader_name") or "--",
            "龙头代码": r.get("leader_code") or "--",
            "龙头涨幅%": round(float(r.get("leader_pct") or 0), 2),
            f"龙头现价({cur})": round(float(r.get("leader_price") or 0), 2),
        }
        for r in rows
    ])
    st.dataframe(df, use_container_width=True, hide_index=True)


def render_finance_news():
    """十大重点财经新闻 Tab（按左侧市场选择切换主题，英文标题附中文译文）"""
    market = render_market_selector("news", compact=True)
    st.markdown(f"#### 📰 十大重点财经新闻（{market}）")
    st.caption(
        f"当前按 **{market}** 定向提取："
        + {"A股": "美联储/关税 + 中国宏观政策", "港股": "恒指/恒生科技 + 南向资金 + 港股龙头财报", "美股": "美联储/利率 + 标普纳指财报 + 科技龙头"}.get(market, "全球宏观")
        + " · 英文标题附简体中文译文（中英文对照） · 来源 Google News，每 30 分钟更新"
    )
    with st.spinner("正在获取最新财经新闻..."):
        news = get_finance_news(limit=10, market=market)
    if not news:
        st.info("财经新闻暂时无法获取，请稍后点击刷新重试。")
        return
    for i, n in enumerate(news, 1):
        title_en = (n["title"] or "").replace("|", "｜")
        title_zh = (n.get("title_zh") or "").replace("|", "｜")
        src = (n["source"] or "未知来源").replace("|", "｜")
        head = f"[{title_zh}]({n['link']})" if title_zh else f"[{title_en}]({n['link']})"
        sub = f"　<span style='color:#888;font-size:0.85em;'>{title_en}</span>" if title_zh else ""
        st.markdown(
            f"{i}. **{head}**{sub}  \n"
            f"   <span style='color:#888;font-size:0.85em;'>{n['topic']} · {src} · {n['pub_date']}</span>",
            unsafe_allow_html=True,
        )


def render_market_brief():
    """市场简报模块：按市场切换指数、主线四层共振、富途实时热点、新闻与日线复盘口径"""
    market = render_market_selector("brief", compact=True)
    # 标题与刷新/权重按钮同一行，按钮靠最右
    col_title, col_refresh, col_weight = st.columns([8, 1, 1], vertical_alignment="center")
    with col_title:
        st.markdown(f"### {t()['module1_title']}（{market}）")
    with col_weight:
        render_weight_config_popover("market_brief", "市场简报")
    with col_refresh:
        refresh_btn = guard_button(t()["refresh"], key="refresh_brief", use_container_width=True)

    last_update = get_last_update_time("market_brief")
    st.caption(f"📅 最后更新: {last_update}")
    if market == "A股":
        st.caption("✅ 当前 A 股口径：大盘技术面（上证指数）+ 东财主线四层共振（涨停梯队）+ 富途实时热点 + Tushare 日线复盘 + 十大财经新闻，决策链完整。")
    else:
        st.caption(
            f"✅ 当前 **{market}** 口径：大盘技术面（{mp.get_profile(market)['index_name']}）+ {market}主线四层共振（资金强势梯队替代涨停梯队）"
            f"+ 富途 {market}实时热点 + {market}定向财经新闻，已全链切换；{mp.get_profile(market)['leader_model']}。"
        )

    if refresh_btn:
        if not consume_free_trial(st.session_state.user_id, st.session_state.get("access_token")):
            st.warning("免费次数已用完，请升级到专业版")
            return
        clear_app_data_cache()  # 强制重新拉取日线/板块热度/真热点数据
        refresh_sector_cache()
        update_last_update_time("market_brief")
        st.rerun()

    with st.spinner("正在获取市场数据..."):
        # ===== 大盘指数技术指标（按市场切换） =====
        index_name = MARKET_INDEX_MAP.get(market, MARKET_INDEX_MAP["A股"])[0]
        st.markdown(f"**📈 大盘技术分析（{index_name}）**")

        # 准备一个备用数据，确保任何情况下都有内容显示
        default_indicators = {
            "trend_word": "趋势待定", "trend_score": 50,
            "macd_display": "中性", "macd_score": 50,
            "kdj_display": "K:50/D:50", "kdj_score": 50,
            "rsi_val": 50, "boll_display": "中轨", "boll_score": 50,
            "summary_text": "未能获取实时数据，当前展示为模拟参考值。"
        }
        indicators = default_indicators.copy()

        try:
            df_idx = _get_market_index_daily(market, days=120)

            # 明确标注数据截止日：大盘技术指标基于日线，非盘中实时
            if not df_idx.empty:
                try:
                    latest_date = str(df_idx['date'].iloc[-1])
                    st.caption(f"📊 数据截止交易日：{latest_date}（大盘指标基于日线，非盘中实时；个股页提供实时快照）")
                except Exception:
                    pass

            if not df_idx.empty:
                # 如果获取成功，计算各项指标
                macd_data = calculate_macd(df_idx)
                kdj_data = calculate_kdj(df_idx)
                boll_data = calculate_bollinger_bands(df_idx)
                rsi_data = calculate_rsi(df_idx)

                # 趋势得分
                trend_score_val = (
                    macd_data.get("score", 50) * 0.30 +
                    kdj_data.get("score", 50) * 0.25 +
                    boll_data.get("score", 50) * 0.20 +
                    rsi_data.get("score", 50) * 0.25
                )

                # 趋势文字
                if trend_score_val >= 70:
                    trend_word = "多头趋势 ↑"
                elif trend_score_val >= 55:
                    trend_word = "震荡偏多 ↗"
                elif trend_score_val >= 40:
                    trend_word = "震荡偏空 ↘"
                else:
                    trend_word = "空头趋势 ↓"

                # 处理MACD
                macd_sig = macd_data.get("signal_level", "neutral")
                if macd_sig == "golden_cross":
                    macd_display = "金叉"
                elif macd_sig == "death_cross":
                    macd_display = "死叉"
                elif macd_sig == "bullish":
                    macd_display = "多头"
                elif macd_sig == "bearish":
                    macd_display = "空头"
                else:
                    macd_display = "中性"

                # 处理KDJ
                k_val = kdj_data.get("k", 50)
                d_val = kdj_data.get("d", 50)
                kdj_display = f"K:{k_val:.0f}/D:{d_val:.0f}"

                # 处理RSI
                rsi_val = rsi_data.get("rsi", 50)

                # 处理布林带
                boll_pos = boll_data.get("position", 0.5)
                if boll_pos > 0.7:
                    boll_display = "上轨"
                elif boll_pos < 0.3:
                    boll_display = "下轨"
                else:
                    boll_display = "中轨"

                # 更新为真实数据
                indicators.update({
                    "trend_word": trend_word, "trend_score": trend_score_val,
                    "macd_display": macd_display, "macd_score": macd_data.get("score", 50),
                    "kdj_display": kdj_display, "kdj_score": kdj_data.get("score", 50),
                    "rsi_val": rsi_val, "boll_display": boll_display, "boll_score": boll_data.get("score", 50),
                    "summary_text": f"{trend_word} | " + (" | ".join(filter(None, [
                        "MACD偏多" if macd_sig in ["golden_cross", "bullish"] else "MACD偏空" if macd_sig in ["death_cross", "bearish"] else None,
                        "KDJ金叉" if kdj_data.get("signal_level") in ["oversold_golden", "bullish"] else "KDJ死叉" if kdj_data.get("signal_level") in ["overbought_death", "bearish"] else None,
                        "RSI超买" if rsi_val > 70 else "RSI超卖" if rsi_val < 30 else None
                    ]) if any([macd_sig in ["golden_cross", "bullish", "death_cross", "bearish"], 
                               kdj_data.get("signal_level") in ["oversold_golden", "bullish", "overbought_death", "bearish"], 
                               rsi_val > 70 or rsi_val < 30]) else "指标中性"))
                })

        except Exception as err:
            df_idx = pd.DataFrame()
            print(f"获取{index_name}指数数据失败: {err}")

        if df_idx.empty:
            st.warning(f"⚠️ {index_name} 日线暂不可用，已跳过技术面（不展示模拟参考值）。")
        else:
            # 显示5个卡片（仅使用真实日线计算结果）
            col_a, col_b, col_c, col_d, col_e = st.columns(5)

            with col_a:
                st.metric("趋势判断", indicators["trend_word"], delta=f"得分 {indicators['trend_score']:.0f}")

            with col_b:
                st.metric("MACD", indicators["macd_display"], delta=f"{indicators['macd_score']:.0f}分")

            with col_c:
                st.metric("KDJ", indicators["kdj_display"], delta=f"{indicators['kdj_score']:.0f}分")

            with col_d:
                rsi_delta = "超买" if indicators["rsi_val"] > 70 else "超卖" if indicators["rsi_val"] < 30 else "正常"
                st.metric("RSI", f"{indicators['rsi_val']:.0f}", delta=rsi_delta)

            with col_e:
                st.metric("布林带", indicators["boll_display"], delta=f"{indicators['boll_score']:.0f}分")

            st.caption(f"📝 {indicators['summary_text']}")
        st.markdown("---")

    # ==================== 市场主线总结（大盘技术分析之后、富途实时热点之前） ====================
    render_mainline_summary_panel(market=market)

    # ==================== 富途实时热点 + 实时龙头（ECS 富途引擎） ====================
    render_futu_live_hot_panel(market=market)

    # ==================== 口径说明（默认折起，进入简报即可看到） ====================
    with st.expander("📖 三套热点口径怎么读（点击展开）", expanded=False):
        st.markdown(
            f"- **① {market}市场主线总结（四层共振，盘中每 5 分钟）**：定方向、定仓位、定 10 大龙头，是买卖规则的唯一准绳。"
            + ("第③层为涨停/连板/封单梯队。" if market == "A股" else "第③层为资金强势梯队（涨幅×成交额），无涨跌停/连板/封单。") + "\n"
            f"- **② 富途 {market}实时热点 TOP15（富途 OpenD，盘中每 60 秒）**：实时验证主线热度与龙头强弱，盘中最快。\n"
            + ("- **③ 日线热度与自选板块（Tushare 日线，每日收盘后）**：真热点看多周期持续性、过滤一日游；单日榜做当日复盘；我的板块与龙头股关注是自选观察池。**不用于盘中打板决策**。"
               if market == "A股" else
               "- **③ 港美股日线复盘**：Tushare 日线热度仅覆盖 A 股；港美股请以上方主线四层共振 + 富途实时热点 + 「🎯 用户选股」为准。")
        )

    # ==================== 日线热度与自选板块（仅 A 股 Tushare 盘后复盘，默认折起） ====================
    if market != "A股":
        st.caption(f"📚 {market}盘后复盘请使用上方主线四层共振与富途 {market}实时热点；Tushare 真热点/我的板块为 A 股专属口径，已自动隐藏。")
        return
    # 折叠时跳过整个盘后复盘区（真热点/热度榜需多次调用 Tushare），避免拖慢首页加载
    _dr_exp = _lazy_expander(
        "📚 日线热度与自选板块（真热点多周期 / 单日TOP10 / 我的板块 / 龙头股关注 · 盘后辅助）",
        expanded=False, key="daily_review_exp",
    )
    if getattr(_dr_exp, "open", None) is False:
        return
    with _dr_exp:
        with st.container():
            # 三个Tab：真热点(多周期共振) / 单日热度榜 / 我的热点板块
            tab_true, tab_hot, tab_my = st.tabs(["🔥 真热点(多周期)", "📊 单日热度TOP10", "⭐ 我的热点板块"])

            # ==================== Tab0: 真热点(多周期共振) ====================
            with tab_true:
                with st.expander("📖 什么是「真热点(多周期)」？（点击展开）", expanded=False):
                    st.markdown(
                        "**定义**：用 Tushare 日线对板块做 4 周期分位共振（短 1 周、中 1 月、长半年 + 当日），"
                        "剔除「昨日涨停/权重股」等伪概念；**真热度 = 日 30% + 周 35% + 月 35%** 分位，"
                        "共振 4/4 表示四个周期都在前 50%，用于**过滤一日游、验证持续性**。\n\n"
                        "**与上方两块的差别**：市场主线（东财四层共振，5 分钟）定当日方向与仓位；"
                        "富途实时热点（60 秒）看盘中实时强弱；本区是**收盘后日线口径**，用于复盘与波段筛选，"
                        "不作为盘中打板依据。"
                    )
                with st.spinner("正在计算多周期真热点..."):
                    true_hot = get_true_hot_sectors(limit=10)
                if true_hot:
                    st.markdown(f"**数据截止交易日：{true_hot[0].get('trade_date', '--')}**")
                    for idx, s in enumerate(true_hot, 1):
                        with st.container(border=True):
                            c1, c2, c3, c4 = st.columns([2.2, 1, 1.4, 1.4])
                            with c1:
                                res = s.get('resonance', 0)
                                badge = "🟢真热" if res >= 3 else "🟡待确认"
                                st.markdown(f"**{idx}. {s['name']}** {badge}")
                                st.caption(f"共振 {res}/4 周期")
                            with c2:
                                st.markdown(f"真热度 **{s['true_heat']:.0f}**")
                                st.caption(f"当日 {s['pct_chg']:+.2f}%")
                            with c3:
                                st.caption(
                                    f"周 {s['s_week']:.0f} / 月 {s['s_month']:.0f}\n"
                                    f"半年 {s['s_half']:.0f}"
                                )
                            with c4:
                                st.caption(f"领涨: {s.get('leading_name') or '--'}")
                                lcode = s.get('leading_code', '')
                                if lcode and guard_button("➕关注", key=f"truehot_add_{idx}_{s['code']}"):
                                    _code = lcode if lcode.endswith(('.SH','.SZ')) else lcode
                                    ok, msg = add_to_recommended_pool(
                                        st.session_state.user_id, _code, s.get('leading_name',''),
                                        source="真热点", score=s['true_heat'],
                                        access_token=st.session_state.get("access_token"))
                                    (st.success if ok else st.error)(msg)
                    st.caption("💡 概率参考，非投资建议。")
                else:
                    st.info("真热点数据暂不可用（需 Tushare 接口权限），可看右侧「单日热度TOP10」。")

            # ==================== Tab1: 市场热度TOP10 ====================
            with tab_hot:
                st.caption("基于最近交易日市场数据的板块热度排名（每日可手动刷新）")
                st.caption("说明：此列表 = 系统热度榜 + 你「我的热点板块」中关注的板块合并，因此条目可能多于10个；下方已按热度分排序并只展示前10名。")
            
                # 刷新按钮
                col1, col2, col3 = st.columns([2, 1, 2])
                with col2:
                    if guard_button("🔄 刷新热度", key="refresh_main_hot", use_container_width=True):
                        with st.spinner("正在获取最新板块热度..."):
                            # 调用 Tushare 获取最新数据并更新数据库
                            success, msg = merge_and_save_user_hot_sectors(
                                st.session_state.user_id,
                                st.session_state.get("access_token")
                            )
                            if success:
                                st.success("热度数据已更新")
                                st.rerun()
                            else:
                                st.error(msg)
            
                # 从数据库读取用户的市场热度TOP10（source='system'）
                user_hot_sectors = get_user_hot_sectors_from_db(
                    st.session_state.user_id,
                    st.session_state.get("access_token")
                )
            
                # 筛选出 system 来源的板块，按热度分降序，严格只取前10名
                system_hot_sectors = [s for s in user_hot_sectors if s.get('source') == 'system'] if user_hot_sectors else []
                system_hot_sectors = sorted(
                    system_hot_sectors,
                    key=lambda s: s.get('hot_score', 0) or 0,
                    reverse=True
                )[:10]

                # 游客无个人缓存，直接展示公开的系统热度榜（与登录用户可见内容一致）
                if not system_hot_sectors and not st.session_state.get("authenticated"):
                    public_hot = get_system_hot_sectors_from_tushare(limit=10)
                    system_hot_sectors = [
                        {
                            "sector_name": s.get("name", ""),
                            "sector_code": s.get("code", ""),
                            "hot_score": s.get("hot_score", 50),
                            "pct_chg": s.get("pct_chg", 0),
                            "leading_name": s.get("leading_name", "--"),
                        }
                        for s in public_hot
                    ]
            
                # 获取当前用户的预设板块名称列表（用于判断是否已添加）
                preset_sectors = get_user_preset_sectors_from_db(
                    st.session_state.user_id,
                    st.session_state.get("access_token")
                )
                preset_names = [s.get('sector_name') for s in preset_sectors] if preset_sectors else []
            
                if system_hot_sectors:
                    # 显示热度数据，每个板块带添加按钮（包含涨跌幅和领涨股）
                    for idx, sector in enumerate(system_hot_sectors):
                        with st.container(border=True):
                            col1, col2, col3, col4, col5 = st.columns([2, 1, 1.5, 1.5, 1])
                        
                            with col1:
                                st.markdown(f"**{idx+1}. {sector.get('sector_name', '')}**")
                        
                            with col2:
                                hot_score = sector.get('hot_score', 50)
                                st.markdown(f"热度: **{hot_score:.0f}**分")
                        
                            with col3:
                                pct_chg = sector.get('pct_chg', 0)
                                if pct_chg > 0:
                                    pct_display = f"🟢 +{pct_chg:.2f}%"
                                elif pct_chg < 0:
                                    pct_display = f"🔴 {pct_chg:.2f}%"
                                else:
                                    pct_display = f"⚪ 0.00%"
                                st.markdown(pct_display)
                        
                            with col4:
                                leading_name = sector.get('leading_name', '--')
                                st.caption(f"领涨: {leading_name}")
                        
                            with col5:
                                sector_name = sector.get('sector_name', '')
                                if sector_name in preset_names:
                                    st.success("✅ 已添加")
                                else:
                                    if guard_button("➕ 添加", key=f"add_hot_main_{idx}_{sector_name}"):
                                        success, msg = add_user_preset_sector(
                                            st.session_state.user_id,
                                            sector_name,
                                            sector.get('sector_code', ''),
                                            st.session_state.get("access_token")
                                        )
                                        if success:
                                            st.success(msg)
                                            st.rerun()
                                        else:
                                            st.error(msg)
                
                    st.caption("💡 热度分计算方式：涨10%得100分，跌10%得0分，中性50分")
                    st.caption("📌 点击刷新按钮可获取最新市场热度数据，点击添加可将板块加入「我的热点板块」")
                else:
                    st.info("暂无热度数据，请点击刷新按钮获取")
            
                st.markdown("---")
        
            #-----------
            # ==================== Tab2: 我的热点板块 ====================
            with tab_my:
                st.caption("你自己选的关注板块，用于「龙头股关注」与日线热度筛选；盘中短线决策以市场主线与富途实时热点为准")
            
                # 刷新按钮（手动更新缓存数据）
                col_refresh1, col_refresh2, col_refresh3 = st.columns([3, 1, 3])
                with col_refresh2:
                    if guard_button("🔄 刷新板块数据", key="refresh_tab2_data", use_container_width=True):
                        with st.spinner("正在获取最新板块数据..."):
                            # 调用 merge_and_save_user_hot_sectors 更新缓存
                            success, msg = merge_and_save_user_hot_sectors(
                                st.session_state.user_id,
                                st.session_state.get("access_token")
                            )
                            if success:
                                st.success("板块数据已更新")
                                st.rerun()
                            else:
                                st.error(f"更新失败: {msg}")
            
                # 获取最新的预设板块列表
                preset_sectors = get_user_preset_sectors_from_db(
                    st.session_state.user_id, 
                    st.session_state.get("access_token")
                )
            
                if not preset_sectors:
                    # 修复：原逻辑每次为空都写库并 st.rerun()，游客 user_id=None 写不进库、
                    # 读回仍为空 → 无限 rerun 死循环，页面一直"加载数据中"且永远走不到后面的
                    # 财经新闻模块。改为：游客直接本地默认展示；登录用户一会话只尝试恢复一次。
                    default_sectors = ["CPO概念", "人工智能", "半导体", "算力", "机器人"]
                    is_authed = bool(st.session_state.get("authenticated"))
                    if is_authed and not st.session_state.get("_preset_restore_attempted", False):
                        st.session_state["_preset_restore_attempted"] = True
                        for sector_name in default_sectors:
                            add_user_preset_sector(
                                st.session_state.user_id,
                                sector_name,
                                sector_name,
                                st.session_state.get("access_token")
                            )
                        preset_sectors = get_user_preset_sectors_from_db(
                            st.session_state.user_id,
                            st.session_state.get("access_token")
                        )
                        if preset_sectors:
                            st.rerun()
                    if not preset_sectors:
                        # 本地兜底展示，绝不写库、绝不 rerun
                        preset_sectors = [{"sector_name": s, "sector_code": s} for s in default_sectors]
            
                # 从缓存读取板块热度数据（不再实时调用 Tushare）
                user_hot_sectors = get_user_hot_sectors_from_db(
                    st.session_state.user_id,
                    st.session_state.get("access_token")
                )
            
                # 创建板块名称到数据的映射（从缓存中获取）
                sector_cache_map = {}
                if user_hot_sectors:
                    for s in user_hot_sectors:
                        sector_cache_map[s.get('sector_name')] = {
                            "hot_score": s.get('hot_score', 50),
                            "pct_chg": s.get('pct_chg', 0),
                            "leading_name": s.get('leading_name', '--')
                        }
            
                # 添加板块区域（带搜索的下拉菜单）
                st.markdown("**➕ 添加板块**")
            
                # 获取所有可选板块（从缓存中获取，不调用 Tushare）
                all_sectors = get_user_hot_sectors_from_db(
                    st.session_state.user_id,
                    st.session_state.get("access_token")
                )
                # 筛选出 system 来源的板块作为可选列表
                system_sectors = [s for s in all_sectors if s.get('source') == 'system'] if all_sectors else []
            
                if not system_sectors:
                    # 降级使用预置板块名称
                    system_sectors = [
                        {"name": "CPO概念", "code": "BK1128.DC"},
                        {"name": "人工智能", "code": "BK0800.DC"},
                        {"name": "半导体", "code": "BK0800.DC"},
                        {"name": "算力", "code": "BK0800.DC"},
                        {"name": "机器人", "code": "BK0800.DC"}
                    ]
            
                sector_options = [s.get('sector_name') if isinstance(s, dict) else s for s in system_sectors]
            
                # 过滤掉已添加的
                preset_names = [s.get('sector_name') for s in preset_sectors] if preset_sectors else []
                available_options = [opt for opt in sector_options if opt not in preset_names]
            
                if available_options:
                    col1, col2 = st.columns([3, 1])
                    with col1:
                        selected_sector = st.selectbox(
                            "搜索并选择板块",
                            options=available_options,
                            key="add_sector_main",
                            help="输入关键词搜索板块"
                        )
                    with col2:
                        if guard_button("➕ 添加到列表", key="add_sector_btn_main", use_container_width=True):
                            if len(preset_sectors) >= 20:
                                st.warning("热点板块已达上限（20个）")
                            else:
                                success, msg = add_user_preset_sector(
                                    st.session_state.user_id,
                                    selected_sector,
                                    selected_sector,
                                    st.session_state.get("access_token")
                                )
                                if success:
                                    st.success(msg)
                                    st.rerun()
                                else:
                                    st.error(msg)
                else:
                    st.info("所有板块都已添加")
            
                st.markdown("---")
            
                # 显示当前热点板块列表（带表头）
                if preset_sectors:
                    display_sectors = []
                    for sector in preset_sectors:
                        sector_name = sector.get('sector_name')
                        cache_info = sector_cache_map.get(sector_name, {"hot_score": 50, "pct_chg": 0, "leading_name": "--"})
                    
                        display_sectors.append({
                            "sector_name": sector_name,
                            "sector_code": sector.get('sector_code', ''),
                            "hot_score": cache_info.get("hot_score", 50),
                            "pct_chg": cache_info.get("pct_chg", 0),
                            "leading_name": cache_info.get("leading_name", "--")
                        })
                    # 按热度分排序
                    display_sectors.sort(key=lambda x: x.get('hot_score', 50), reverse=True)
                
                    st.markdown(f"**当前热点板块（共 {len(display_sectors)} 个）**")
                    st.caption("💡 热度分计算方式：涨10%得100分，跌10%得0分，中性50分")
                
                    # 表头
                    col1, col2, col3, col4, col5 = st.columns([0.5, 2.5, 1.2, 1.8, 1])
                    with col1:
                        st.markdown("**#**")
                    with col2:
                        st.markdown("**板块**")
                    with col3:
                        st.markdown("**热度**")
                    with col4:
                        st.markdown("**涨跌 / 领涨股**")
                    with col5:
                        st.markdown("**操作**")
                
                    st.divider()
                
                    # 显示数据行
                    for idx, sector in enumerate(display_sectors):
                        col1, col2, col3, col4, col5 = st.columns([0.5, 2.5, 1.2, 1.8, 1])
                    
                        with col1:
                            st.write(f"{idx+1}.")
                    
                        with col2:
                            st.write(f"**{sector.get('sector_name')}**")
                    
                        with col3:
                            st.write(f"{sector.get('hot_score', 50):.0f}分")
                    
                        with col4:
                            pct_chg = sector.get('pct_chg', 0)
                            if pct_chg > 0:
                                pct_display = f"🟢 +{pct_chg:.2f}%"
                            elif pct_chg < 0:
                                pct_display = f"🔴 {pct_chg:.2f}%"
                            else:
                                pct_display = f"⚪ 0.00%"
                        
                            leading_name = sector.get('leading_name', '--')
                            if leading_name != '--':
                                st.write(f"{pct_display} | {leading_name}")
                            else:
                                st.write(pct_display)
                    
                        with col5:
                            if guard_button("🗑️", key=f"del_main_{sector.get('sector_name')}_{idx}"):
                                success, msg = delete_user_preset_sector(
                                    st.session_state.user_id,
                                    sector.get('sector_name'),
                                    st.session_state.get("access_token")
                                )
                                if success:
                                    st.success(msg)
                                    st.rerun()
                                else:
                                    st.error(msg)
                else:
                    st.info("暂无热点板块，请从上方添加")
            
                # 提示上限
                if len(preset_sectors) >= 20:
                    st.warning("⚠️ 热点板块已达上限（20个）")
        # ====================End of Tab2: 我的热点板块 ====================

        # ==================== 龙头股关注模块（三栏：我关注的 / 当前热门 / 真热点板块） ====================
        with st.container():
            # 标题与刷新按钮同一行，按钮靠最右
            col_title, col_refresh = st.columns([9, 1], vertical_alignment="center")
            with col_title:
                st.markdown("#### 🎯 龙头股关注")
            with col_refresh:
                if guard_button("🔄 刷新龙头股", key="refresh_leader_stocks", use_container_width=True):
                    with st.spinner("正在重新计算龙头股..."):
                        success, msg = refresh_leader_stocks_for_user(
                            st.session_state.user_id, st.session_state.get("access_token"))
                    (st.success if success else st.error)(msg)
                    if success:
                        st.rerun()
            st.caption("日线口径 · 分三类查看：您关注的板块龙头、当前市场热门龙头、来自多周期真热点板块的龙头（盘后复盘用，非盘中打板依据）")

            def _leader_card(sector, name, pct, code="", tag="", key_suffix=""):
                with st.container(border=True):
                    st.markdown(f"**{sector}** {tag}")
                    st.markdown(f"### {name}")
                    if pct is None:
                        st.caption("涨跌: --")
                    elif pct > 0:
                        st.caption(f"🟢 +{pct:.2f}%")
                    elif pct < 0:
                        st.caption(f"🔴 {pct:.2f}%")
                    else:
                        st.caption("⚪ 0.00%")
                    # key 必须全局唯一：三个 Tab 可能出现相同板块+龙头，需带 Tab 与序号前缀
                    _btn_key = f"lead_add_{key_suffix or 'x'}_{sector}_{name}"
                    if code and guard_button("➕关注", key=_btn_key):
                        ok, msg = add_to_recommended_pool(
                            st.session_state.user_id, code, name, source="龙头关注",
                            access_token=st.session_state.get("access_token"))
                        (st.success if ok else st.error)(msg)

            tab_mine, tab_now, tab_true = st.tabs(["⭐ 我关注的", "🔥 当前市场热门", "💎 来自真热点板块"])

            # ---- 栏1：我关注的板块龙头（从缓存） ----
            with tab_mine:
                leader_stocks = get_leader_stocks_from_cache(
                    st.session_state.user_id, st.session_state.get("access_token"))
                if leader_stocks:
                    cols = st.columns(2)
                    for i, item in enumerate(leader_stocks):
                        with cols[i % 2]:
                            _leader_card(item.get('sector_name', ''), item.get('leader_name', '--'),
                                         item.get('leader_pct', 0), tag="(我的)", key_suffix=f"mine_{i}")
                    last_update = leader_stocks[0].get('calculated_at', '')
                    if last_update:
                        st.caption(f"📅 更新: {last_update[:16]}")
                else:
                    st.info("暂无数据，请先在「我的热点板块」添加板块并点击「刷新龙头股」")

            # ---- 栏2：当前市场热门龙头（单日榜） ----
            with tab_now:
                with st.spinner("获取当日热门龙头..."):
                    now_hot = get_system_hot_sectors_from_tushare(limit=10)
                if now_hot:
                    cols = st.columns(2)
                    for i, s in enumerate(now_hot):
                        with cols[i % 2]:
                            _leader_card(s.get('name', ''), s.get('leading_name') or '--',
                                         s.get('pct_chg'), s.get('leading_stock', ''), tag="(当日)",
                                         key_suffix=f"now_{i}")
                else:
                    st.info("当日热门龙头暂不可用（需 Tushare 接口权限）")

            # ---- 栏3：来自真热点板块的龙头（多周期共振） ----
            with tab_true:
                with st.spinner("获取真热点板块龙头..."):
                    true_hot = get_true_hot_sectors(limit=10)
                if true_hot:
                    st.caption("这些板块在短/中/长周期均居前，龙头持续性更强")
                    cols = st.columns(2)
                    for i, s in enumerate(true_hot):
                        with cols[i % 2]:
                            _leader_card(s.get('name', ''), s.get('leading_name') or '--',
                                         s.get('pct_chg'), s.get('leading_code', ''),
                                         tag=f"(共振{s.get('resonance',0)}/4)", key_suffix=f"true_{i}")
                else:
                    st.info("真热点数据暂不可用")

            st.markdown("---")

# ==================End of 龙头股关注模块（三栏） ====================

# ==================== 模块2：推荐股票池 ====================

def _norm_code(code):
    """统一代码口径：A股 6 位数字（兼容 600868 与 600868.SH）；港美股带 .HK/.US 后缀"""
    import re as _re
    s = str(code or "").strip().upper()
    if not s:
        return ""
    if s.startswith(("HK.", "US.", "SH.", "SZ.", "BJ.")):
        ex, num = s.split(".", 1)
        if ex in ("HK", "US"):
            return f"{num.zfill(5)}.{ex}" if ex == "HK" else f"{num}.{ex}"
        return num[:6] if num[:6].isdigit() else num
    if "." in s:
        num, ex = s.split(".", 1)
        if ex == "HK":
            return f"{num.zfill(5)}.HK"
        if ex == "US":
            return f"{num}.US"
        return num[:6] if num[:6].isdigit() else num
    if s.isdigit() and len(s) == 5:
        return f"{s.zfill(5)}.HK"
    if _re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,8}", s):
        return f"{s}.US"
    return s[:6] if len(s) >= 6 and s[:6].isdigit() else s


def build_recommended_candidates(m, scr_results, manual, rules, market=None):
    """纯函数：汇总 10大龙头 + 用户选股 + 手动自选，按市场隔离、代码去重，
    统一按潜力分（质量分60% + 六维身位25% + 主线归属15%）从高到低排序"""
    mk = market or current_market()
    sent = m.get("sentiment") or {}
    leaders = m.get("top10_leaders") or []
    core_score = int(rules.get("leader_core_score", 9))
    sl_txt = f"-{float(rules.get('stop_loss_pct', 0.05)) * 100:.0f}%"
    is_a = mk == "A股"
    leader_map = {}
    for x in leaders:
        c = _norm_code(x.get("code"))
        if c:
            leader_map[c] = x
    _sectors, mainline_codes = get_mainline_scope(mk)
    mainline_codes = set(_norm_code(c) for c in (mainline_codes or set()))
    candidates = {}

    # 1) 用户选股：继承 8 分质量分 / 评级 / 买点 / 止损
    for x in scr_results or []:
        code = _norm_code(x.get("code"))
        if not code:
            continue
        q = x.get("quality_score")
        if q is None:
            q = x.get("score")
        candidates[code] = {
            "stock_code": code, "stock_name": x.get("name") or code,
            "score": q, "quality_score": q,
            "grade": x.get("grade") or "质量分候选",
            "rating": x.get("rating") or "-",
            "action": "用户选股达标", "position": sent.get("single_cap", "-"),
            "reason": f"{x.get('ma_desc', '')} · MACD红柱{x.get('macd_streak', '-')}日 · J={float(x.get('j') or 0):.1f}"
                      + (f" · {x.get('tags')}" if x.get("tags") else ""),
            "buy_cond": x.get("buy_type") or ("按短线买点触发后执行（高开/盘口/板块同步涨停）" if is_a
                                              else "按短线买点触发后执行（高开/放量/均价线）"),
            "stop_loss": str(x.get("stop_loss")) if x.get("stop_loss") not in (None, "") else sl_txt,
            "source": "用户选股", "manual_id": None,
            "is_leader": bool(x.get("is_leader")),
            "hot_sectors": bool(x.get("hot_sectors")),
        }
    # 2) 10 大龙头：六维身位；若同时被用户选股命中则叠加质量分（双口径共振）
    for x in leaders:
        code = _norm_code(x.get("code"))
        if not code:
            continue
        score = float(x.get("score") or 0)
        reason = (f"{x.get('sector') or '主线'} · {x.get('lbc', 0)}板 · 六维{score:.0f}/12 · 炸板{x.get('zbc', 0)}次"
                  if is_a else f"{x.get('sector') or '主线'} · 六维资金催化{score:.0f}/12 · {x.get('note') or ''}")
        existing = candidates.get(code)
        if existing:
            existing["leader_score"] = score
            existing["is_leader"] = True
            existing["source"] = "10大龙头+用户选股"
            existing["reason"] = f"六维{score:.0f}/12 · {reason} ｜ " + existing["reason"]
            if x.get("buy_cond"):
                existing["buy_cond"] = x.get("buy_cond")
            if x.get("stop_loss"):
                existing["stop_loss"] = x.get("stop_loss")
            continue
        candidates[code] = {
            "stock_code": code, "stock_name": x.get("name") or code,
            "score": None, "quality_score": None, "leader_score": score,
            "grade": x.get("grade") or ("核心" if score >= core_score else "备选"),
            "action": "核心候选" if score >= core_score else "备选观察",
            "position": sent.get("single_cap", "-"),
            "reason": reason,
            "buy_cond": x.get("buy_cond") or ("主线内次日高开≥3%、放量且不封死" if is_a
                                              else "主线内次日高开≥3%、放量突破不追高"),
            "stop_loss": x.get("stop_loss") or sl_txt,
            "source": "10大龙头", "manual_id": None, "is_leader": True,
        }
    # 3) 手动自选：保留用户关注，无质量分时用六维（若命中龙头）折算 rating
    for s in manual or []:
        code = _norm_code(s.get("stock_code"))
        if not code or mp.market_of_code(code) != mk:
            continue
        if code in candidates:
            candidates[code]["manual_id"] = s.get("id")
            continue
        candidates[code] = {
            "stock_code": code, "stock_name": s.get("stock_name") or code,
            "score": None, "quality_score": None, "grade": "自选",
            "action": "手动观察", "position": "-",
            "reason": "手动自选（须自行确认是否属于当日主线）",
            "buy_cond": "需满足短线买点条件，退潮期不开新仓",
            "stop_loss": sl_txt,
            "source": "手动自选", "manual_id": s.get("id"),
        }
    core = _load_signal_core()
    out = core.apply_rating(list(candidates.values()), leader_map, mainline_codes=mainline_codes)
    for it in out:
        if it["source"] == "手动自选":
            it["action"] = "手动观察"
    return out


def render_recommended_pool():
    """推荐股票池：当前市场主线龙头观察池（与 🎯 用户选股 / 💼 实时模拟盘同源）"""
    mk = render_market_selector("pool", compact=True)
    m = get_live_mainline(mk)
    sent = m.get("sentiment") or {}
    rules = get_effective_rules()
    leaders = m.get("top10_leaders") or []
    scr_results = [r for r in (st.session_state.get("scr_results") or [])
                   if mp.market_of_code(r.get("code", "")) == mk]
    all_manual = get_recommended_pool(st.session_state.user_id, st.session_state.get("access_token"))
    # 手动自选 = 用户主动添加/关注的所有记录；仅排除系统旧自动推荐(ai)，并按当前市场隔离
    manual = [s for s in all_manual if s.get("source") != "ai"
              and mp.market_of_code(s.get("stock_code", "")) == mk]

    col_title, col_refresh = st.columns([9, 1], vertical_alignment="center")
    with col_title:
        st.markdown(f"### {t()['module2_title']}（{mk}）")
    with col_refresh:
        if guard_button(t()["refresh"], key="refresh_pool", use_container_width=True):
            update_last_update_time("recommended_pool")
            st.rerun()

    st.caption(
        f"🎯 {mk}主线内候选观察池｜{m.get('verdict') or '主线快照未就绪'} ｜ {sent.get('stage', '-')} · "
        f"仓位 **{sent.get('position_band', '-')}** · 单票上限 **{sent.get('single_cap', '-')}**"
    )
    st.caption("来源：当日 10 大龙头（六维评分）+ 🎯 用户选股结果（主线硬门槛 + 8分质量分 → S/A/B/C评级）+ 手动自选（你点「➕关注/添加」才有，未选则为空）；统一按潜力分排序（质量分60% + 六维身位25% + 主线归属15%），已移除系统固定预置与旧自动推荐。买点/卖点执行见「⚡ 实操信号」与「💼 实时模拟盘」。")
    # 进入本 Tab 即可看到（默认折起），不放在页面最下方
    render_short_term_rules_panel(rules=rules, market=mk)

    col1, col2 = st.columns([3, 1], vertical_alignment="center")
    with col1:
        new_stock = st.text_input(
            f"添加 {mk} 手动自选",
            placeholder={"A股": "如: 000001.SZ", "港股": "如: 00700.HK 或 700", "美股": "如: AAPL 或 NVDA.US"}[mk],
            key=f"add_stock_input_{mk}",
            label_visibility="collapsed"
        )
    with col2:
        if guard_button("➕ 添加", key="add_stock_btn", use_container_width=True):
            if new_stock:
                is_valid, formatted_code = validate_stock_code(new_stock)
                if is_valid:
                    stock_name = get_stock_name_from_tushare(formatted_code)
                    success, msg = add_to_recommended_pool(
                        st.session_state.user_id, formatted_code, stock_name, source="user",
                        access_token=st.session_state.get("access_token")
                    )
                    if success:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)
                else:
                    st.error(formatted_code)

    scored_stocks = build_recommended_candidates(m, scr_results, manual, rules, market=mk)
    st.caption(f"📌 当前候选 {len(scored_stocks)} 只（10大龙头 {len(leaders)} · 用户选股 {len(scr_results)} · 手动自选 {len(manual)}）"
               "｜已按**统一潜力分**从高到低排序：质量分60% + 六维身位25% + 主线归属15%")
    if not scored_stocks:
        st.info("主线快照与选股结果尚未就绪，可先在「🎯 用户选股」运行一次筛选，或手动添加自选股。")
        return

    for idx, stock in enumerate(scored_stocks):
        with st.container(border=True):
            c1, c2, c3, c4, c5, c6 = st.columns([1.5, 1.15, 1.1, 2.4, 1.1, 0.8])
            with c1:
                st.markdown(f"**{stock['stock_code']}**")
                st.caption(stock["stock_name"])
            with c2:
                rating = stock.get("rating") or "-"
                pot = float(stock.get("potential") or 0)
                color = {"S": "#ff4b4b", "A": "#ff6b6b", "B": "#ffaa00", "C": "#ff8800"}.get(rating, "#888888")
                st.markdown(
                    f"<h3 style='color:{color}; margin:0;'>{rating} · {pot:.0f}</h3>",
                    unsafe_allow_html=True,
                )
                parts = []
                if stock.get("quality_score") is not None:
                    parts.append(f"质量分 {float(stock['quality_score']):.0f}/8")
                if stock.get("leader_score") is not None:
                    parts.append(f"六维 {float(stock['leader_score']):.0f}/12")
                st.caption(" · ".join(parts) if parts else stock["grade"])
            with c3:
                st.markdown(f"**{stock['action']}**")
                st.caption(f"单票上限: {stock['position']}")
            with c4:
                st.caption(stock["reason"])
                st.caption(f"买点：{stock['buy_cond']}｜止损：{stock['stop_loss']}")
            with c5:
                if guard_button("📊 分析", key=f"analyze_{stock['stock_code']}_{idx}", use_container_width=True):
                    st.session_state.analyze_code = stock["stock_code"]
                    st.session_state.analyze_name = stock["stock_name"]
                    st.rerun()
            with c6:
                if stock["manual_id"] is not None and guard_button("🗑️", key=f"del_{stock['stock_code']}_{idx}", use_container_width=True):
                    supabase_request(
                        "DELETE",
                        "recommended_pool",
                        params=f"id=eq.{stock['manual_id']}",
                        access_token=st.session_state.get("access_token")
                    )
                    st.rerun()

    if manual:
        col1, col2 = st.columns([1, 3], vertical_alignment="center")
        with col1:
            if guard_button("🗑️ 清空自选", key="clear_pool", use_container_width=True):
                for s in manual:
                    supabase_request(
                        "DELETE", "recommended_pool",
                        params=f"id=eq.{s['id']}",
                        access_token=st.session_state.get("access_token")
                    )
                st.rerun()
        with col2:
            st.caption("历史参数验证见「📈 历史回溯模拟」，与选股/实操信号共用同一套主线与短线买卖规则。")


# ==================== 模块3：个股分析 ====================

def _calc_stock_rating(stock_code, market=None, scr_results=None):
    """个股分析统一评级：优先复用用户选股结果，否则用近 420 自然日日线按同一 8 分口径现算"""
    code = _norm_code(stock_code)
    for r in (scr_results or []):
        if _norm_code(r.get("code")) == code:
            return dict(r)
    try:
        core = _load_signal_core()
        df = get_cached_stock_data(stock_code, days=max(420, int(core.YEAR_MA) + 90))
        if df is None or df.empty or len(df) < int(core.YEAR_MA):
            return None
        if "date" in df.columns:
            df = df.sort_values("date")
        highs = [float(x) for x in df["high"].tolist()]
        lows = [float(x) for x in df["low"].tolist()]
        closes = [float(x) for x in df["close"].tolist()]
        vols = [float(x or 0) for x in df["volume"].tolist()] if "volume" in df.columns else None
        sc = core.score_candidate_arr(highs, lows, closes, vols)
        if not sc:
            return None
        return {
            "code": code, "score": sc["score"], "quality_score": sc["score"],
            "rating": sc["rating"], "grade": sc["grade"], "buy_type": sc["buy_type"],
            "stop_loss": sc["stop_loss"], "tags": " / ".join(sc["tags"]),
            "macd_streak": sc["macd_streak"], "j": sc["j"], "gain_3d": sc["gain_3d"],
            "gain_day": sc["gain_day"], "vol_ratio": sc["vol_ratio"], "_origin": "日线现算",
        }
    except Exception:
        return None


def render_stock_analysis():
    """个股分析：当前市场主线龙头体检 + 短线买卖点核查（与主线/选股/实操信号/模拟盘同源）"""
    mk = render_market_selector("analysis", compact=True)
    prof = mp.get_profile(mk)
    cur = prof["currency"]
    is_a = mk == "A股"
    st.markdown(f"### 🔍 个股分析（{mk}主线龙头体检 + 买卖点核查）")
    st.caption(f"定位：与「用户选股」同源的 S/A/B/C 评级 + 质量分 + 统一潜力分，再看 {mk}主线归属与六维分级，最后核短线买点/卖点；日线技术指标仅作辅助，不参与评级。")
    last_update = get_last_update_time("stock_analysis")
    st.caption(f"📅 最后更新: {last_update}")

    m = get_live_mainline(mk)
    rules = get_effective_rules()
    sent = m.get("sentiment") or {}
    leaders = {_norm_code(x.get("code")): x for x in (m.get("top10_leaders") or [])}

    col1, col2, col3 = st.columns([2, 1, 3])
    with col1:
        stock_code = st.text_input(
            "股票代码", 
            value=st.session_state.get("analyze_code", ""),
            placeholder={"A股": "如: 000001.SZ", "港股": "如: 00700.HK 或 700", "美股": "如: AAPL 或 NVDA.US"}[mk],
            key="analyze_input",
            label_visibility="collapsed"
        )
    with col2:
        if guard_button("🔍 分析", key="analyze_btn", use_container_width=True):
            if stock_code:
                is_valid, formatted = validate_stock_code(stock_code)
                if is_valid:
                    if not consume_free_trial(st.session_state.user_id, st.session_state.get("access_token")):
                        st.warning("免费次数已用完，请升级到专业版")
                    else:
                        st.session_state.analyze_code = formatted
                        st.session_state.analyze_name = ""
                        update_last_update_time("stock_analysis")
                        st.rerun()
                else:
                    st.error(formatted)

    if st.session_state.get("analyze_code"):
        stock_code = st.session_state.analyze_code
        stock_name = st.session_state.get("analyze_name", "") or get_stock_name_from_tushare(stock_code)
        st.markdown(f"### 📈 正在分析: **{stock_code}** ({stock_name})")

        lead = leaders.get(_norm_code(stock_code))
        stage = str(sent.get("stage") or "")
        risk_off = bool(rules.get("risk_off", True)) and (
            ("退潮" in stage) or ("避险" in stage) or
            (is_a and sent.get("prev_premium") is not None and float(sent.get("prev_premium")) < 0)
        )
        with st.spinner("正在读取日线..."):
            df = get_cached_stock_data(stock_code, days=60)

        # 与用户选股/推荐池/模拟盘/回测同一套 8 分质量分 + 评级 + 统一潜力分
        rating_info = _calc_stock_rating(stock_code, mk, st.session_state.get("scr_results"))
        if rating_info:
            rating_info = _apply_unified_rating([rating_info], mk)[0]

        m1, m2, m3, m4, m5 = st.columns(5)
        with m1:
            st.metric("主线归属", f"{lead['grade']} {lead['score']:.0f}/12" if lead else "非当日10大龙头")
        with m2:
            st.metric("选股评级", f"{rating_info.get('rating', '-')}级 · {rating_info.get('score', 0):.0f}分"
                      if rating_info else "数据不足")
        with m3:
            st.metric("统一潜力分", f"{float(rating_info.get('potential') or 0):.0f}"
                      if rating_info else "-")
        with m4:
            st.metric("情绪周期", stage or "-")
        with m5:
            st.metric("操作结论", "⛔ 退潮禁开新仓" if risk_off else ("🟡 待买点触发" if lead else "⚪ 仅复盘观察"))

        if lead:
            detail = (f"**{lead.get('lbc',0)}板** · 换手 **{lead.get('turnover','-')}%** · "
                      f"封单/流通 **{lead.get('seal_ratio','-')}%** · 炸板 **{lead.get('zbc','-')}** 次"
                      if is_a else
                      f"**{lead.get('note') or ''}** · 量比 **{lead.get('volume_ratio','-')}** · 换手 **{lead.get('turnover','-')}%**（无涨跌停）")
            st.info(
                f"**{lead['name']}（{lead['code']}）** · 板块 **{lead.get('sector','-')}** · {detail} ｜ "
                f"买点：{lead.get('buy_cond','-')}｜止损：{lead.get('stop_loss','-')}"
            )
        else:
            st.warning(f"该股不在当日 {mk} 主线 10 大龙头内；按「只做主线龙头」规则不进入买点候选，以下仅作日线复盘观察。")

        if rating_info:
            st.info(
                f"**选股口径（与用户选股/推荐池/模拟盘/回测一致）**：{rating_info.get('rating', '-')}级 · "
                f"质量分 **{rating_info.get('score', 0)}/8** · 潜力分 **{rating_info.get('potential', '-')}** ｜ "
                f"分级：{rating_info.get('grade', '-')} ｜ 买点：{rating_info.get('buy_type', '-')} ｜ "
                f"止损参考：{rating_info.get('stop_loss', '-')} ｜ 标签：{rating_info.get('tags', '-')}"
            )
        else:
            st.caption("选股评级：日线不足或数据不可用，暂无法按 8 分口径计算。")

        # 与选股/实操信号/实时模拟盘同一套短线买卖规则（进入即可见，默认折起）
        render_short_term_rules_panel(
            results=[{"code": _norm_code(stock_code), "name": stock_name,
                      "rating": rating_info.get("rating") if rating_info else None,
                      "score": rating_info.get("score") if rating_info else None}],
            rules=rules, market=mk,
        )

        # 实时/延时行情（A股 Tushare rt_k，港美股东财延时）
        rt = get_realtime_quotes([stock_code])
        if not rt.empty:
            try:
                r = rt.iloc[0]
                last = float(r.get('close', 0) or 0)
                prev = float(r.get('pre_close', 0) or 0)
                chg = last - prev
                pct = (chg / prev * 100) if prev > 0 else 0
                tag = ("🟢 盘中实时" if is_trading_now(mk) else "⚪ 最近收盘快照") + ("" if is_a else "（东财延时）")
                st.info(f"{tag}｜现价 {cur}{last:.2f}　涨跌 {chg:+.2f} ({pct:+.2f}%)　"
                        f"今开 {cur}{float(r.get('open', 0) or 0):.2f}　最高 {cur}{float(r.get('high', 0) or 0):.2f}　"
                        f"最低 {cur}{float(r.get('low', 0) or 0):.2f}")
            except Exception:
                pass
        else:
            st.caption("ℹ️ 实时/延时行情暂不可用，评分基于日线数据。")
        
        # K线图
        if not df.empty:
            st.markdown("**📈 K线走势图**")
            
            df = df.sort_values('date').reset_index(drop=True)
            x_numeric = list(range(len(df)))
            tick_interval = max(1, len(df) // 10)
            tick_vals = list(range(0, len(df), tick_interval))
            tick_text = [df['date'].iloc[i].strftime('%m/%d') if isinstance(df['date'].iloc[i], pd.Timestamp) 
                        else str(df['date'].iloc[i]) for i in tick_vals]
            
            fig = make_subplots(rows=2, cols=1, shared_xaxes=True, 
                                 vertical_spacing=0.05, 
                                 row_heights=[0.7, 0.3])
            
            fig.add_trace(go.Candlestick(
                x=x_numeric,
                open=df['open'],
                high=df['high'],
                low=df['low'],
                close=df['close'],
                name='价格',
                increasing_line_color='red',
                decreasing_line_color='green'
            ), row=1, col=1)
            
            colors = ['red' if close >= open else 'green' 
                      for close, open in zip(df['close'], df['open'])]
            
            fig.add_trace(go.Bar(
                x=x_numeric,
                y=df['volume'],
                name='成交量',
                marker_color=colors
            ), row=2, col=1)
            
            fig.update_layout(
                height=500,
                xaxis=dict(tickmode='array', tickvals=tick_vals, ticktext=tick_text, title_text='日期'),
                xaxis2=dict(tickmode='array', tickvals=tick_vals, ticktext=tick_text, title_text='日期'),
                showlegend=False,
                margin=dict(l=40, r=40, t=40, b=40)
            )
            fig.update_yaxes(title_text=f"价格 ({cur})", row=1, col=1)
            fig.update_yaxes(title_text="成交量", row=2, col=1)
            
            st.plotly_chart(fig, use_container_width=True)
        
        # 六维龙头雷达（仅当日主线 10 大龙头有六维数据）
        if lead and lead.get("dims"):
            dims = list(lead["dims"])[:6]
            dims += [0] * (6 - len(dims))
            theta = (["题材硬度", "连板身位", "换手承接", "封单结构", "席位性质", "流通盘/流动性"]
                     if is_a else
                     ["成交额/流动性", "相对强度", "板块共振", "量比/资金流", "趋势结构", "催化硬度"])
            fig = go.Figure(data=go.Scatterpolar(
                r=dims,
                theta=theta,
                fill='toself',
                marker=dict(color='#ff4b4b' if lead.get("grade") == "核心" else '#ffaa00')
            ))
            fig.update_layout(
                title=f"{'六维打板' if is_a else '六维资金催化'}：{lead['score']:.0f}/12（{lead.get('grade','-')}）",
                polar=dict(radialaxis=dict(visible=True, range=[0, 2])),
                height=320,
                margin=dict(l=40, r=40, t=45, b=20)
            )
            st.plotly_chart(fig, use_container_width=True)

        with st.expander("📊 日线技术指标详情（辅助复盘）"):
            tech_details = calculate_technical_score(df, get_module_weights("stock_analysis")).get("details", {}) if not df.empty else {}
            if tech_details:
                detail_df = pd.DataFrame([
                    {"指标": "MACD", "得分": f"{tech_details.get('macd', 50):.0f}"},
                    {"指标": "KDJ", "得分": f"{tech_details.get('kdj', 50):.0f}"},
                    {"指标": "布林带", "得分": f"{tech_details.get('boll', 50):.0f}"},
                    {"指标": "RSI", "得分": f"{tech_details.get('rsi', 50):.0f}"},
                    {"指标": "量价配合", "得分": f"{tech_details.get('volume_price', 50):.0f}"}
                ])
                st.dataframe(detail_df, use_container_width=True, hide_index=True)
            else:
                st.caption("暂无详细技术指标数据")
        
        col1, col2 = st.columns([3, 1])
        with col1:
            if guard_button("➕ 添加到推荐池（手动自选）", use_container_width=True):
                success, msg = add_to_recommended_pool(
                    st.session_state.user_id, stock_code, stock_name, source="user",
                    score=lead.get("score") if lead else None,
                    access_token=st.session_state.get("access_token")
                )
                if success:
                    st.success(msg)
                else:
                    st.error(msg)
        with col2:
            if guard_button("清除", key="clear_analyze", use_container_width=True):
                st.session_state.analyze_code = ""
                st.rerun()


# ==================== 模块4：回测功能 ====================

def render_backtest():
    """回测功能模块（天数选择版 + 参数保存 + 独立权重配置）"""
    # 标题与权重按钮同一行，按钮靠最右
    col_title, col_weight = st.columns([9, 1], vertical_alignment="center")
    with col_title:
        st.markdown(f"### {t()['module4_title']}")
    with col_weight:
        render_weight_config_popover("backtest", "回测功能")
    
    last_update = get_last_update_time("backtest")
    st.caption(f"📅 最后更新: {last_update}")
    
    # 获取用户保存的回测参数
    user_backtest_settings = get_user_backtest_settings(st.session_state.user_id, st.session_state.get("access_token"))
    
    # ===== 手动添加股票到回测池 =====
    st.markdown("**➕ 手动添加股票到回测池**")
    col1, col2 = st.columns([3, 1])
    with col1:
        add_stock_code = st.text_input(
            "股票代码", 
            placeholder="如: 000001.SZ", 
            key="backtest_add_stock", 
            label_visibility="collapsed"
        )
    with col2:
        if guard_button("添加", key="backtest_add_btn", use_container_width=True):
            if add_stock_code:
                is_valid, formatted = validate_stock_code(add_stock_code)
                if is_valid:
                    stock_name = get_stock_name_from_tushare(formatted)
                    success, msg = add_to_backtest_pool(
                        st.session_state.user_id, formatted, stock_name,
                        st.session_state.get("access_token")
                    )
                    if success:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)
                else:
                    st.error(formatted)
    
    st.markdown("---")
    
    # 获取回测池
    stocks = get_backtest_pool(st.session_state.user_id, st.session_state.get("access_token"))
    
    # 显示回测池（始终显示）
    st.markdown("**📋 回测池股票**")
    if not stocks:
        st.info("暂无股票，请从推荐池添加或手动添加上方")
    else:
        for stock in stocks:
            col1, col2, col3 = st.columns([3, 1, 1])
            with col1:
                st.write(f"{stock['stock_code']} ({stock.get('stock_name', '')})")
            with col2:
                if guard_button("🗑️", key=f"del_backtest_{stock['stock_code']}"):
                    remove_from_backtest_pool(st.session_state.user_id, stock['stock_code'], st.session_state.get("access_token"))
                    st.rerun()
        st.caption(f"共 {len(stocks)} 只股票")
    
    if not stocks:
        return
    
    # ==================== 回测参数配置 ====================
    st.markdown("**⚙️ 回测参数设置**")
    
    # 使用session_state保存临时修改的参数
    if "temp_backtest_params" not in st.session_state:
        st.session_state.temp_backtest_params = {
            "buy_threshold": user_backtest_settings.get("buy_threshold", 70),
            "sell_threshold": user_backtest_settings.get("sell_threshold", 40),
            "position_pct": user_backtest_settings.get("position_pct", 100),
            "max_positions": user_backtest_settings.get("max_positions", 3),
            "backtest_days": user_backtest_settings.get("backtest_days", 365),
            "max_hold_days": user_backtest_settings.get("max_hold_days", 0)
        }
    
    col1, col2, col3 = st.columns(3)
    with col1:
        backtest_days = st.number_input(
            "回测周期（天）",
            min_value=1,
            max_value=1095,
            value=st.session_state.temp_backtest_params["backtest_days"],
            step=30,
            key="backtest_days_input"
        )
        st.session_state.temp_backtest_params["backtest_days"] = backtest_days
        
        initial_capital = st.number_input(
            "初始资金 (元)",
            min_value=10000,
            max_value=10000000,
            value=user_backtest_settings.get("initial_capital", 100000),
            step=10000,
            key="backtest_capital"
        )
    
    with col2:
        buy_threshold = st.slider(
            "买入阈值 (得分 ≥ )",
            min_value=50,
            max_value=90,
            value=st.session_state.temp_backtest_params["buy_threshold"],
            step=5,
            key="backtest_buy_threshold"
        )
        st.session_state.temp_backtest_params["buy_threshold"] = buy_threshold
        
        sell_threshold = st.slider(
            "卖出阈值 (得分 ≤ )",
            min_value=20,
            max_value=60,
            value=st.session_state.temp_backtest_params["sell_threshold"],
            step=5,
            key="backtest_sell_threshold"
        )
        st.session_state.temp_backtest_params["sell_threshold"] = sell_threshold
    
    with col3:
        position_pct = st.slider(
            "单笔仓位 (%)",
            min_value=10,
            max_value=100,
            value=st.session_state.temp_backtest_params["position_pct"],
            step=10,
            key="backtest_position_pct"
        )
        st.session_state.temp_backtest_params["position_pct"] = position_pct
        
        max_positions = st.number_input(
            "最大持仓数量",
            min_value=1,
            max_value=10,
            value=st.session_state.temp_backtest_params["max_positions"],
            step=1,
            key="backtest_max_positions"
        )
        st.session_state.temp_backtest_params["max_positions"] = max_positions
        
        max_hold_days = st.number_input(
            "最大持仓天数 (0=不限)",
            min_value=0,
            max_value=365,
            value=st.session_state.temp_backtest_params["max_hold_days"],
            step=5,
            key="backtest_max_hold_days"
        )
        st.session_state.temp_backtest_params["max_hold_days"] = max_hold_days
    
    # 参数操作按钮（只保留保存和重置，权重配置已移到右上角）
    col1, col2 = st.columns(2)
    with col1:
        if guard_button("💾 保存参数", key="save_backtest_params", use_container_width=True):
            save_data = {
                "tech_weights": get_module_weights("backtest"),  # 使用模块权重
                "buy_threshold": st.session_state.temp_backtest_params["buy_threshold"],
                "sell_threshold": st.session_state.temp_backtest_params["sell_threshold"],
                "position_pct": st.session_state.temp_backtest_params["position_pct"],
                "max_positions": st.session_state.temp_backtest_params["max_positions"],
                "backtest_days": st.session_state.temp_backtest_params["backtest_days"],
                "max_hold_days": st.session_state.temp_backtest_params["max_hold_days"]
            }
            if save_user_backtest_settings(st.session_state.user_id, save_data, st.session_state.get("access_token")):
                st.success("参数已保存")
                st.rerun()
            else:
                st.error("保存失败")
    
    with col2:
        if guard_button("🔄 重置默认", key="reset_backtest_params", use_container_width=True):
            if reset_user_backtest_settings(st.session_state.user_id, st.session_state.get("access_token")):
                # 同时重置模块权重
                save_module_weights("backtest", TECH_WEIGHTS.copy())
                st.session_state.temp_backtest_params = {
                    "buy_threshold": 70,
                    "sell_threshold": 40,
                    "position_pct": 100,
                    "max_positions": 3,
                    "backtest_days": 365,
                    "max_hold_days": 0
                }
                st.success("已重置为默认值")
                st.rerun()
            else:
                st.error("重置失败")
    
    # 运行回测按钮
    col1, col2 = st.columns([1, 4])
    with col1:
        run_btn = guard_button("📊 运行回测", key="run_backtest", use_container_width=True, type="primary")
    
    if run_btn:
        if not stocks:
            st.warning("回测池为空，请先从推荐池添加股票")
            return
        
        if not consume_free_trial(st.session_state.user_id, st.session_state.get("access_token")):
            st.warning("免费次数已用完，请升级到专业版")
            return
        
        end_date = get_beijing_trade_date()
        start_date = (datetime.now() - timedelta(days=st.session_state.temp_backtest_params["backtest_days"])).strftime("%Y%m%d")
        
        with st.spinner("正在运行回测，请稍候..."):
            stock_codes = [s["stock_code"] for s in stocks]
            
            # 获取回测模块的独立权重
            backtest_weights = get_module_weights("backtest")
            
            result = run_real_backtest(
                stock_codes=stock_codes,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                buy_threshold=st.session_state.temp_backtest_params["buy_threshold"],
                sell_threshold=st.session_state.temp_backtest_params["sell_threshold"],
                position_pct=st.session_state.temp_backtest_params["position_pct"],
                max_positions=st.session_state.temp_backtest_params["max_positions"],
                tech_weights=backtest_weights,
                max_hold_days=st.session_state.temp_backtest_params["max_hold_days"]
            )
            
            st.session_state.backtest_result = result
            update_last_update_time("backtest")
        
        if result.get("success"):
            st.success(f"✅ 回测完成！共 {result.get('days', 0)} 个交易日")
        else:
            st.error(f"❌ 回测失败: {result.get('error', '未知错误')}")
            return
    
    # 显示回测结果
    if st.session_state.get("backtest_result"):
        result = st.session_state.backtest_result
        
        if not result.get("success"):
            st.error(f"回测失败: {result.get('error', '未知错误')}")
            return
        
        st.markdown("---")
        st.markdown("**📈 回测报告**")
        
        col1, col2, col3, col4 = st.columns(4)
        with col1:
            st.metric("总收益率", f"{result.get('total_return', 0):+.1f}%")
            st.metric("年化收益率", f"{result.get('annual_return', 0):+.1f}%")
        
        with col2:
            st.metric("夏普比率", f"{result.get('sharpe', 0):.2f}")
            st.metric("最大回撤", f"-{result.get('max_drawdown', 0):.1f}%")
        
        with col3:
            st.metric("胜率", f"{result.get('win_rate', 0):.1f}%")
            st.metric("交易次数", f"{result.get('total_trades', 0)}次")
        
        with col4:
            st.metric("初始资金", f"¥{result.get('initial_capital', 0):,.0f}")
            st.metric("最终资金", f"¥{result.get('final_value', 0):,.0f}")
        
        # 资金曲线图
        portfolio_values = result.get('portfolio_values', [])
        dates = result.get('dates', [])
        
        if portfolio_values and dates:
            st.markdown("**📈 资金曲线图**")
            
            portfolio_values_clean = [float(v) if hasattr(v, '__float__') else v for v in portfolio_values]
            
            if len(portfolio_values_clean) > 200:
                step = len(portfolio_values_clean) // 200
                display_values = portfolio_values_clean[::step]
                display_dates = dates[::step]
            else:
                display_values = portfolio_values_clean
                display_dates = dates
            
            fig = go.Figure()
            fig.add_trace(go.Scatter(
                x=display_dates,
                y=display_values,
                mode='lines',
                name='资产净值',
                line=dict(color='#4facfe', width=2),
                fill='tozeroy',
                fillcolor='rgba(79, 172, 254, 0.1)'
            ))
            
            initial = result.get('initial_capital', 0)
            fig.add_hline(y=initial, line_dash="dash", line_color="gray", annotation_text=f"初始资金 ¥{initial:,.0f}")
            
            fig.update_layout(
                title="账户资产净值变化",
                xaxis_title="日期",
                yaxis_title="资产净值 (元)",
                height=400,
                hovermode='x unified'
            )
            fig.update_yaxes(tickformat=",.0f")
            
            st.plotly_chart(fig, use_container_width=True)
        
        # 交易明细
        trade_logs = result.get('trade_logs', [])
        if trade_logs:
            with st.expander(f"📋 交易明细 ({len(trade_logs)}笔)"):
                trade_df = pd.DataFrame(trade_logs)
                display_columns = ['date', 'stock_code', 'stock_name', 'action', 'price', 'shares', 'amount', 'profit_pct']
                if all(col in trade_df.columns for col in display_columns):
                    trade_df = trade_df[display_columns]
                
                st.dataframe(
                    trade_df,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        'date': '日期',
                        'stock_code': '股票代码',
                        'stock_name': '股票名称',
                        'action': '操作',
                        'price': st.column_config.NumberColumn('价格', format="¥%.2f"),
                        'shares': '数量',
                        'amount': st.column_config.NumberColumn('金额', format="¥%.2f"),
                        'profit_pct': st.column_config.NumberColumn('盈亏', format="%.2f%%")
                    }
                )
        
        # 回测参数摘要
        with st.expander("⚙️ 回测参数摘要"):
            st.markdown(f"""
            - **回测周期**: {st.session_state.temp_backtest_params['backtest_days']}天
            - **初始资金**: ¥{initial_capital:,.0f}
            - **买入阈值**: {st.session_state.temp_backtest_params['buy_threshold']}分
            - **卖出阈值**: {st.session_state.temp_backtest_params['sell_threshold']}分
            - **单笔仓位**: {st.session_state.temp_backtest_params['position_pct']}%
            - **最大持仓**: {st.session_state.temp_backtest_params['max_positions']}只
            - **最大持仓天数**: {st.session_state.temp_backtest_params['max_hold_days']}天
            - **交易天数**: {result.get('days', 0)}天
            - **买入次数**: {result.get('buy_trades', 0)}次
            - **卖出次数**: {result.get('sell_trades', 0)}次
            """)
        
        st.caption("⚠️ 回测结果基于历史数据，不代表未来表现。实际交易可能存在滑点、手续费等差异。")


# ==================== 掘金下单函数 ====================

def place_gm_order(stock_code: str, volume: int, price: float, side: str = "buy") -> Tuple[bool, str]:
    """
    通过掘金API下单（含服务端风控校验）。
    side: 'buy' 或 'sell'
    返回: (success, message)
    """
    # ---------- 风控校验 ----------
    if not GM_AVAILABLE:
        return False, "掘金SDK未就绪，请确保已安装gm库并配置Token"
    if side not in ("buy", "sell"):
        return False, "下单方向非法"
    if not isinstance(volume, int) or volume < 100 or volume % 100 != 0:
        return False, "下单数量必须为100的整数倍且不少于100股"
    if volume > 10000:
        return False, "单笔下单不得超过10000股，请手动下单或联系管理员"
    try:
        price = float(price)
    except (TypeError, ValueError):
        return False, "下单价格无效"
    if price <= 0 or price > 100000:
        return False, "下单价格不合理（须在 0 ~ 100000 元之间），拒绝下单"

    try:
        from gm.api import set_token, order_volume, OrderSide_Buy, OrderSide_Sell, OrderType_Limit

        set_token(GM_TOKEN)

        if stock_code.endswith('.SH'):
            symbol = f"SHSE.{stock_code.replace('.SH', '')}"
        elif stock_code.endswith('.SZ'):
            symbol = f"SZSE.{stock_code.replace('.SZ', '')}"
        else:
            symbol = stock_code

        order_side = OrderSide_Buy if side == "buy" else OrderSide_Sell

        order = order_volume(
            symbol=symbol,
            volume=volume,
            side=order_side,
            order_type=OrderType_Limit,
            position_effect=1,
            price=price
        )

        return True, f"下单成功！订单号: {order}"
    except Exception as e:
        return False, f"下单失败: {str(e)}"


# ==================== 模块5：实操信号 + 掘金下单 + 实操池管理 ====================

def build_live_execution_signals(live_stocks, m, rules, market=None, scr_results=None):
    """纯函数：按当前市场的短线卖出规则为实盘持仓生成执行信号（带统一评级/质量分/潜力分）"""
    mk = market or current_market()
    is_a = mk == "A股"
    stop_loss_pct = float(rules.get("stop_loss_pct", 0.05)) * 100
    take_profit_pct = float(rules.get("take_profit_pct", 0.20)) * 100
    ho1 = float(rules.get("sell_high_open_1_pct", 5.0))
    ho2 = float(rules.get("sell_high_open_2_pct", 2.0))
    leader_map = {_norm_code(x.get("code")): x for x in (m.get("top10_leaders") or [])}
    if scr_results is None:
        scr_results = st.session_state.get("scr_results") or []
    scr_map = {_norm_code(x.get("code")): x for x in scr_results if x.get("code")}
    core = _load_signal_core()
    signals = []
    for stock in live_stocks or []:
        code = stock["stock_code"]
        cur = float(stock.get("current_price") or 0)
        cost = float(stock.get("avg_cost") or 0)
        pnl_pct = (cur - cost) / cost * 100 if cost > 0 and cur > 0 else 0.0
        leader = leader_map.get(_norm_code(code))
        q_info = scr_map.get(_norm_code(code)) or {}
        if cost > 0 and cur > 0:
            if pnl_pct <= -stop_loss_pct:
                action, color, detail = "🔴 硬止损", "#ff4b4b", f"跌破 -{stop_loss_pct:.1f}% 止损线，触线即走（单笔亏损≤总资金{rules.get('single_risk_pct', 3):.1f}%）"
            elif pnl_pct >= take_profit_pct:
                action, color, detail = "🟢 止盈", "#22b573", f"达到 +{take_profit_pct:.1f}% 止盈线，分批兑现"
            elif pnl_pct >= ho1:
                action, color, detail = "🟢 高开分笔卖", "#22b573", f"高开≥{ho1:.1f}%：{'9:30–9:35' if is_a else '开盘初期'}分两笔卖出"
            elif pnl_pct >= ho2:
                action, color, detail = "🟡 均价线止盈", "#ffaa00", f"高开 {ho2:.1f}%–{ho1:.1f}%：站不稳分时均价线即走"
            elif pnl_pct > 0:
                action, color, detail = (
                    "⚪ 次日不涨停即走", "#ffaa00", "封板可留，未封板冲高/尾盘走；高位换手>15%且涨幅<3%或 J 从高位回落减仓"
                ) if is_a else (
                    "⚪ 冲高走弱减仓", "#ffaa00", f"放量滞涨（量比>{rules.get('sell_turnover_pct', 15):.0f}倍且涨幅<{rules.get('sell_stall_pct', 3):.0f}%）或 J 从高位回落减仓；{mk}无涨跌停，不设次日不涨停条件"
                )
            else:
                action, color, detail = "⚪ 持有观察", "#888888", f"未触发卖点；跌破 -{stop_loss_pct:.1f}% 止损，最长持有 {rules.get('max_hold_days', 20)} 个交易日"
        else:
            action, color, detail = "⚪ 待补成本/现价", "#888888", "录入成本价并刷新现价后生成执行信号"
        signals.append({
            "stock_code": code, "stock_name": stock.get("stock_name", ""),
            "action": action, "color": color, "detail": detail,
            "pnl_pct": pnl_pct, "shares": int(stock.get("shares") or 0),
            "cur": cur, "leader": leader,
            "code": _norm_code(code),
            "quality_score": q_info.get("quality_score", q_info.get("score")),
            "leader_score": leader.get("score") if leader else None,
            "is_leader": bool(leader),
            "scr_grade": q_info.get("grade"),
        })
    if signals:
        core.apply_rating(signals, leader_map, sort=False)
    return signals


def render_live_signals():
    """实操信号：当前市场实盘持仓执行清单（与 🎯 用户选股 / 💼 实时模拟盘 共用同一套短线买卖规则）"""
    mk = render_market_selector("signals", compact=True)
    prof = mp.get_profile(mk)
    cur = prof["currency"]
    is_a = mk == "A股"
    rules = get_effective_rules()
    m = get_live_mainline(mk)
    sent = m.get("sentiment") or {}
    stage = str(sent.get("stage") or "")
    prev_premium = sent.get("prev_premium")
    risk_off = bool(rules.get("risk_off", True)) and (
        ("退潮" in stage) or ("避险" in stage) or
        (is_a and prev_premium is not None and float(prev_premium) < 0)
    )

    col_title, col_refresh = st.columns([9, 1], vertical_alignment="center")
    with col_title:
        st.markdown(f"### {t()['module5_title']}（{mk}）")
    with col_refresh:
        if guard_button(t()["refresh"], key="refresh_signals", use_container_width=True):
            refresh_live_pool_prices(st.session_state.user_id, st.session_state.get("access_token"))
            update_last_update_time("live_signals")
            st.rerun()

    last_update = get_last_update_time("live_signals")
    st.caption(
        f"📅 最后更新: {last_update} ｜ {mk} {stage or '-'} · 仓位 **{sent.get('position_band', '-')}** · "
        f"单票上限 **{sent.get('single_cap', '-')}** ｜ {'⛔ 退潮/避险：不开新仓' if risk_off else '✅ 可执行买点'}"
    )
    st.caption(
        f"定位：{mk}实盘持仓执行清单（按统一短线卖出规则给动作）｜当前依据：硬止损 -{float(rules['stop_loss_pct'])*100:.1f}%、"
        f"止盈 +{float(rules['take_profit_pct'])*100:.1f}%、高开≥{float(rules['sell_high_open_1_pct']):.0f}%分两笔卖、"
        f"≥{float(rules['sell_high_open_2_pct']):.0f}%看均价线、"
        + ("次日不涨停即走" if is_a else "放量滞涨/J高位回落减仓（无涨跌停）")
        + "；参数在「🎯 用户选股」或「💼 实时模拟盘」修改。本页不直接给买入，模拟盘自动交易见「💼 实时模拟盘」。"
    )
    
    # ===== 实操池管理 =====
    st.markdown(f"**📋 我的{mk}实操池**")
    
    # 添加股票到实操池
    col1, col2, col3, col4 = st.columns([2, 1, 1, 2])
    with col1:
        add_live_stock = st.text_input(
            "股票代码", 
            placeholder={"A股": "如: 000001.SZ", "港股": "如: 00700.HK 或 700", "美股": "如: AAPL 或 NVDA.US"}[mk],
            key="add_live_input",
            label_visibility="collapsed"
        )
    with col2:
        shares_input = st.number_input("股数", min_value=0, value=100, step=100, key="live_shares", label_visibility="collapsed")
    with col3:
        price_input = st.number_input("成本价", min_value=0.0, value=0.0, step=0.5, key="live_price", label_visibility="collapsed")
    with col4:
        if guard_button("➕ 添加到实操池", key="add_live_btn", use_container_width=True):
            if add_live_stock:
                is_valid, formatted = validate_stock_code(add_live_stock)
                if is_valid:
                    stock_name = get_stock_name_from_tushare(formatted)
                    success, msg = add_to_live_pool(
                        st.session_state.user_id, formatted, stock_name,
                        shares=int(shares_input), avg_cost=float(price_input),
                        access_token=st.session_state.get("access_token")
                    )
                    if success:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)
                else:
                    st.error(formatted)
    
    # 获取实操池股票并按当前市场隔离
    live_stocks = [s for s in (get_live_pool(st.session_state.user_id, st.session_state.get("access_token")) or [])
                   if mp.market_of_code(s.get("stock_code", "")) == mk]
    
    # 显示实操池
    if live_stocks:
        # 刷新当前价格
        for stock in live_stocks:
            ts_code = stock.get("stock_code")
            if ts_code:
                df = get_stock_daily(ts_code, days=1)
                # 防御：旧版本 get_stock_daily 异常时可能返回 None，
                # 直接 df.empty 会抛 AttributeError 导致整个页面崩溃。
                if df is not None and not df.empty and 'close' in df.columns:
                    stock["current_price"] = df['close'].iloc[-1]
        
        # 显示实操池表格
        live_df = []
        for stock in live_stocks:
            current_price = stock.get("current_price", 0)
            avg_cost = stock.get("avg_cost", 0)
            shares = stock.get("shares", 0)
            profit_pct = ((current_price - avg_cost) / avg_cost * 100) if avg_cost > 0 and current_price > 0 else 0
            market_value = current_price * shares if current_price > 0 else 0
            
            live_df.append({
                "股票代码": stock["stock_code"],
                "股票名称": stock.get("stock_name", ""),
                "持仓股数": shares,
                "成本价": f"{cur}{avg_cost:.2f}" if avg_cost > 0 else "-",
                "现价": f"{cur}{current_price:.2f}" if current_price > 0 else "-",
                "盈亏": f"{profit_pct:+.1f}%" if avg_cost > 0 else "-",
                "市值": f"{cur}{market_value:,.0f}" if market_value > 0 else "-"
            })
        
        if live_df:
            st.dataframe(pd.DataFrame(live_df), use_container_width=True, hide_index=True)
        
        # 删除实操池股票
        for stock in live_stocks:
            col1, col2, col3 = st.columns([3, 1, 1])
            with col1:
                st.caption(f"{stock['stock_code']} ({stock.get('stock_name', '')})")
            with col2:
                if guard_button("编辑", key=f"edit_live_{stock['stock_code']}"):
                    st.session_state.edit_live_stock = stock
            with col3:
                if guard_button("删除", key=f"del_live_{stock['stock_code']}"):
                    remove_from_live_pool(st.session_state.user_id, stock['stock_code'], st.session_state.get("access_token"))
                    st.rerun()
        
        # 编辑持仓（简化版）
        if st.session_state.get("edit_live_stock"):
            edit_stock = st.session_state.edit_live_stock
            st.markdown(f"**编辑 {edit_stock['stock_code']}**")
            col1, col2 = st.columns(2)
            with col1:
                new_shares = st.number_input("股数", value=edit_stock.get("shares", 0), step=100, key="edit_shares")
            with col2:
                new_avg_cost = st.number_input("成本价", value=float(edit_stock.get("avg_cost", 0)), step=0.5, key="edit_avg_cost")
            if guard_button("保存修改", key="save_edit_live"):
                update_live_pool_prices(st.session_state.user_id, edit_stock['stock_code'], new_shares, new_avg_cost, st.session_state.get("access_token"))
                st.session_state.edit_live_stock = None
                st.rerun()
            if guard_button("取消", key="cancel_edit_live"):
                st.session_state.edit_live_stock = None
                st.rerun()
    else:
        st.info("暂无实操股票，请上方添加")
    
    st.markdown("---")
    
    # ===== 实盘持仓执行信号（与用户选股 / 实时模拟盘同一套短线卖出规则） =====
    st.markdown("**💡 持仓执行信号（按短线买卖规则）**")
    signals = build_live_execution_signals(live_stocks, m, rules, market=mk)

    if not signals:
        st.info("实操池暂无真实持仓。可在上方添加已持有股票记录成本，或到「💼 实时模拟盘」查看 ECS 自动买卖。")
    for idx, sig in enumerate(signals):
        with st.container(border=True):
            c1, c2, c3, c4, c5 = st.columns([1.5, 1.2, 1.6, 2.8, 1.2])
            with c1:
                st.markdown(f"**{sig['stock_code']}**")
                st.caption(sig["stock_name"])
            with c2:
                lead = sig["leader"]
                st.markdown(f"**{sig.get('rating', '-')}级 · 潜力{float(sig.get('potential') or 0):.0f}**")
                parts = []
                if sig.get("quality_score") is not None:
                    parts.append(f"质量分{float(sig['quality_score']):.0f}/8")
                if lead:
                    parts.append(f"六维{lead['score']:.0f}/12 {lead.get('grade', '')}")
                if parts:
                    st.caption(" · ".join(parts))
                st.caption(f"浮盈 {sig['pnl_pct']:+.1f}% · {sig['shares']}股")
            with c3:
                st.markdown(f"<span style='color:{sig['color']};font-weight:700;'>{sig['action']}</span>", unsafe_allow_html=True)
            with c4:
                st.caption(sig["detail"])
            with c5:
                if sig["action"] != "⚪ 待补成本/现价" and "持有观察" not in sig["action"] and GM_AVAILABLE:
                    price = get_realtime_price(sig["stock_code"])
                    price_source = "实时价"
                    if price is None:
                        df = get_stock_daily(sig["stock_code"], days=1)
                        price = float(df["close"].iloc[-1]) if df is not None and not df.empty else None
                        price_source = "日线收盘价(非实时)"
                    st.caption(f"{price_source}: {cur}{price:.2f}" if price else "价格不可用")
                    confirm_key = f"confirm_order_{sig['stock_code']}_{idx}"
                    confirmed = st.checkbox("确认下单", key=confirm_key, help="勾选后才会真正向券商卖出")
                    if guard_button("🤖 卖出", key=f"order_{sig['stock_code']}_{idx}", use_container_width=True, disabled=not confirmed):
                        if price is None:
                            st.error("无法获取有效价格，已拒绝下单")
                        else:
                            ok, msg = place_gm_order(sig["stock_code"], 100, price, "sell")
                            st.success(msg) if ok else st.error(msg)
                        st.session_state[confirm_key] = False
                elif GM_AVAILABLE:
                    st.caption("持有/观察，无下单动作")
                else:
                    st.caption("⚙️ 掘金未配置")

    # ===== 主线龙头 + 用户选股待买点触发（不直接给买入，须满足盘口/情绪条件） =====
    st.markdown("---")
    st.markdown("**🎯 待买点触发（10大龙头 + 用户选股达标，按统一潜力分从高到低）**")
    if risk_off:
        st.warning("⛔ 当前退潮/避险档：按规则不开新仓，仅做观察。" if not is_a else "⛔ 当前退潮或昨涨停溢价转负：按规则不开新仓，仅做观察。")
    scr_results = [r for r in (st.session_state.get("scr_results") or [])
                   if mp.market_of_code(r.get("code", "")) == mk]
    pending = build_recommended_candidates(m, scr_results, [], rules, market=mk)[:8]
    if pending:
        for idx, it in enumerate(pending):
            with st.container(border=True):
                c1, c2, c3, c4 = st.columns([1.5, 1.25, 1.1, 3.0])
                with c1:
                    st.markdown(f"**{it.get('stock_name', '')}（{it.get('stock_code', '')}）**")
                    st.caption(it.get("source", "-"))
                with c2:
                    st.markdown(f"**{it.get('rating', '-')}级 · 潜力{float(it.get('potential') or 0):.0f}**")
                    parts = []
                    if it.get("quality_score") is not None:
                        parts.append(f"质量分{float(it['quality_score']):.0f}/8")
                    if it.get("leader_score") is not None:
                        parts.append(f"六维{float(it['leader_score']):.0f}/12")
                    st.caption(" · ".join(parts) if parts else "-")
                with c3:
                    st.markdown("**⛔ 禁开新仓**" if risk_off else "**🟡 待买点**")
                with c4:
                    st.caption(f"{it.get('reason', '')} ｜ 买点：{it.get('buy_cond', '-')}｜止损：{it.get('stop_loss', '-')}")
    else:
        st.info(f"{mk}主线快照未就绪，且暂无用户选股达标标的；ECS 每 5 分钟刷新一次。")

    st.markdown("---")
    st.markdown("### 📖 操作指引")
    st.markdown(f"""
    1. 在【我的{mk}实操池】添加已持有的股票与成本，用于真实持仓纪律管理
    2. 「持仓执行信号」按{mk}短线卖出规则给出动作（止损/止盈/高开分笔/均价线/{"次日不涨停/J高位回落" if is_a else "放量滞涨/J高位回落"}）
    3. 「待买点触发」= 当日 10 大龙头 + 用户选股达标标的，按统一潜力分（质量分60% + 六维25% + 主线15%）从高到低；须满足情绪档位、{"盘口与板块同步涨停" if is_a else "量能与板块共振"}，退潮期不开新仓
    4. 模拟盘自动买卖与净值记录见「💼 实时模拟盘」；勾选「确认下单」后才可通过掘金真实卖出

    ⚠️ 投资有风险，信号仅为交易逻辑推演，不构成投资建议
    """)
print("第4部分加载完成")
print("=" * 60)
# ============================================================
# ============================================================
# 第5部分：主入口 + 侧边栏 + 顶部按钮 + 页面路由 + 管理员面板
# 修复内容：
# - 侧边栏只显示用户名（不显示邮箱后缀）
# - 管理员退出后返回原登录状态
# - 添加缓存机制优化性能
# - 添加股票名称缓存加载（解决Tushare频率超限）
# - 管理员面板添加股票列表同步按钮
# - 添加板块缓存初始化
# - 添加板块管理入口
# - 添加各模块权重初始化
# ============================================================

# ==================== 缓存优化函数 ====================

@st.cache_data(ttl=3600)  # 缓存1小时
def get_cached_stock_data(ts_code: str, days: int = 120):
    """缓存股票日线数据"""
    return get_stock_daily(ts_code, days)


@st.cache_data(ttl=3600)  # 缓存1小时
def get_cached_stock_score(ts_code: str, stock_name: str = ""):
    """缓存股票评分结果"""
    return get_stock_score(ts_code, stock_name)


# ==================== 各模块权重初始化 ====================

def init_all_module_weights():
    """
    初始化所有5个模块的独立权重配置（4个层级）
    每个模块使用各自的默认权重
    """
    # 定义各模块的4层权重默认值
    modules_to_init = [
        ("weights_market_brief", {      # 市场简报
            "sector_heat": 0.40,
            "leader": 0.30,
            "technical": 0.20,
            "trend": 0.10
        }),
        ("weights_recommended", {       # 推荐股票池
            "sector_heat": 0.40,
            "leader": 0.30,
            "technical": 0.20,
            "trend": 0.10
        }),
        ("weights_stock_analysis", {    # 个股分析
            "sector_heat": 0.25,
            "leader": 0.15,
            "technical": 0.40,
            "trend": 0.20
        }),
        ("weights_backtest", {          # 回测功能
            "sector_heat": 0.25,
            "leader": 0.15,
            "technical": 0.40,
            "trend": 0.20
        }),
        ("weights_live_signals", {      # 实操信号
            "sector_heat": 0.25,
            "leader": 0.15,
            "technical": 0.40,
            "trend": 0.20
        })
    ]
    
    for key, default_weights in modules_to_init:
        if st.session_state.get(key) is None:
            st.session_state[key] = default_weights


# ==================== 管理员辅助函数 ====================

def get_all_users() -> list:
    """获取所有用户列表（管理员用）"""
    try:
        response = supabase_request("GET", "user_settings", use_secret=True)
        if response.status_code == 200:
            return response.json()
        return []
    except Exception as e:
        print(f"获取用户列表失败: {e}")
        return []


def _fmt_auth_time(v) -> str:
    """把 Supabase Auth 的 UTC ISO 时间转为北京时间「日期+时间」；无时区信息则直接格式化"""
    s = str(v or "").strip()
    if not s:
        return "-"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return s[:19]


def get_user_auth_details(user_id: str) -> Dict:
    """获取用户的认证详细信息"""
    try:
        url = f"{SUPABASE_URL}/auth/v1/admin/users"
        headers = get_supabase_headers(use_secret=True)
        response = requests.get(url, headers=headers)
        
        if response.status_code == 200:
            users = response.json().get("users", [])
            for user in users:
                if user.get("id") == user_id:
                    return {
                        "created_at": user.get("created_at", ""),
                        "last_sign_in_at": user.get("last_sign_in_at", ""),
                        "email_confirmed_at": user.get("email_confirmed_at", "")
                    }
    except Exception as e:
        print(f"获取用户认证信息失败: {e}")
    
    return {"created_at": "", "last_sign_in_at": "", "email_confirmed_at": ""}


def get_user_stock_summary(user_id: str) -> Dict:
    """获取用户的股票池摘要"""
    access_token = st.session_state.get("access_token") if not st.session_state.admin_mode else None
    recommended = get_recommended_pool(user_id, access_token)
    backtest = get_backtest_pool(user_id, access_token)
    live = get_live_pool(user_id, access_token)
    
    return {
        "recommended_count": len(recommended),
        "backtest_count": len(backtest),
        "live_count": len(live)
    }


def admin_delete_user(user_id: str, user_email: str) -> tuple:
    """管理员删除用户"""
    try:
        url = f"{SUPABASE_URL}/auth/v1/admin/users/{user_id}"
        headers = get_supabase_headers(use_secret=True)
        response = requests.delete(url, headers=headers)
        
        if response.status_code in [200, 204]:
            settings_url = f"{SUPABASE_URL}/rest/v1/user_settings?user_id=eq.{user_id}"
            requests.delete(settings_url, headers=headers)
            return True, f"用户 {user_email} 已删除"
        else:
            return False, f"删除失败: {response.text}"
    except Exception as e:
        return False, f"删除失败: {str(e)}"


def admin_reset_user_trials(user_id: str, new_trials: int = FREE_TRIAL_LIMIT) -> tuple:
    """重置用户的免费次数"""
    try:
        success = update_user_profile(user_id, {"free_trials_remaining": new_trials})
        if success:
            return True, f"已重置免费次数为 {new_trials}"
        return False, "重置失败"
    except Exception as e:
        return False, f"重置失败: {str(e)}"


def admin_set_subscription(user_id: str, tier: str, months: int = 1) -> tuple:
    """设置用户订阅等级"""
    try:
        data = {"subscription_tier": tier}
        
        if tier == "pro":
            expires_at = (datetime.now() + timedelta(days=30 * months)).isoformat()
            data["subscription_expires_at"] = expires_at
        else:
            data["subscription_expires_at"] = None
        
        success = update_user_profile(user_id, data)
        if success:
            return True, f"用户订阅已设置为 {tier}"
        return False, "设置失败"
    except Exception as e:
        return False, f"设置失败: {str(e)}"


def send_password_reset_email(email: str) -> tuple:
    """发送密码重置邮件"""
    try:
        url = f"{SUPABASE_URL}/auth/v1/recover"
        headers = {
            "apikey": SUPABASE_PUBLISHABLE_KEY,
            "Content-Type": "application/json"
        }
        data = {"email": email, "redirect_to": "https://stock-quant-strategy.streamlit.app/"}
        response = requests.post(url, headers=headers, json=data, timeout=20)
        
        if response.status_code == 200:
            return True, f"密码重置邮件已发送至 {email}"
        else:
            return False, f"发送失败: {response.text}"
    except Exception as e:
        return False, f"发送失败: {str(e)}"


def update_live_pool_prices(user_id: str, stock_code: str, shares: int = None, 
                            avg_cost: float = None, access_token: str = None) -> tuple:
    """更新实操池中股票的持仓信息（辅助函数）"""
    try:
        update_data = {}
        if shares is not None:
            update_data["shares"] = shares
        if avg_cost is not None:
            update_data["avg_cost"] = avg_cost
        update_data["updated_time"] = datetime.now().isoformat()
        
        if not update_data:
            return False, "无更新内容"
        
        response = supabase_request(
            "PATCH",
            "live_pool",
            data=update_data,
            params=f"user_id=eq.{user_id}&stock_code=eq.{stock_code}",
            access_token=access_token
        )
        if response.status_code in [200, 204]:
            return True, f"已更新 {stock_code}"
        return False, f"更新失败: {response.text}"
    except Exception as e:
        return False, f"更新失败: {str(e)}"


# ==================== 管理员专属：实盘执行 ====================

def _admin_real_mirror_positions(mirror_user_id):
    """只读管理员本人模拟盘持仓，作为实盘镜像目标。"""
    if not mirror_user_id or not SUPABASE_URL or not SUPABASE_SECRET_KEY:
        return []
    try:
        headers = {"apikey": SUPABASE_SECRET_KEY, "Authorization": f"Bearer {SUPABASE_SECRET_KEY}"}
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/sim_positions",
            params={"select": "ts_code,name,shares,buy_price", "user_id": f"eq.{mirror_user_id}"},
            headers=headers, timeout=15,
        )
        if r.status_code == 200:
            return r.json() or []
    except Exception:
        pass
    return []


def _admin_real_audit(entry):
    """审计写入失败不影响控制状态变更（尤其不能阻碍一键急停）。"""
    try:
        real_guard.append_audit(entry, SUPABASE_URL, SUPABASE_SECRET_KEY)
    except Exception:
        pass


def _admin_real_save(ctrl):
    """写入实盘控制状态；云端异常只返回错误信息，绝不抛出拖垮整个 App。"""
    try:
        out = real_guard.save_control(ctrl, SUPABASE_URL, SUPABASE_SECRET_KEY, updated_by=ADMIN_USERNAME)
        return True, out
    except Exception as e:
        return False, str(e)


def render_admin_live_execution():
    """仅管理员可打开的实盘执行控制台：凭证零接触、默认模拟盘、二次确认开闸。"""
    if not st.session_state.get("admin_mode"):
        st.error("无权访问：仅管理员可打开此页面")
        return
    try:
        ctrl = real_guard.load_control(SUPABASE_URL, SUPABASE_SECRET_KEY)
        ctrl_error = ""
    except Exception as e:
        ctrl = dict(real_guard.DEFAULT_CONTROL)
        ctrl_error = str(e)
    st.markdown("## 🔴 实盘执行 · 仅管理员")
    st.caption("仅镜像管理员本人模拟盘持仓；App 不接收、不保存任何券商账号或交易密码，"
               "交易解锁须由本人在 ECS 的富途 OpenD 侧完成。默认模拟盘模式，所有下单经硬性风控闸门。")
    if ctrl_error:
        st.warning(f"云端控制状态读取失败，已按安全默认值（模拟盘 / 关闸）显示：{ctrl_error}")

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric("执行模式", "实盘" if ctrl.get("mode") == "futu_real" else "模拟盘")
    with c2:
        st.metric("开闸状态", "已启用" if ctrl.get("enabled") else "已关闭")
    with c3:
        st.metric("一键急停", "生效中" if ctrl.get("kill_switch") else "未触发")
    with c4:
        st.metric("最后心跳", str(ctrl.get("last_heartbeat") or "-")[:19].replace("T", " "))

    with st.container(border=True):
        st.markdown("**白名单与风控阈值**")
        e1, e2, e3, e4 = st.columns(4)
        with e1:
            mirror_uid = st.text_input("镜像用户 ID（本人模拟账户）", value=str(ctrl.get("mirror_user_id") or ""),
                                       key="real_mirror_uid")
        with e2:
            acc_id = st.text_input("富途账户 ID 白名单", value=str(ctrl.get("account_id") or ""),
                                   key="real_acc_id")
        with e3:
            max_order = st.number_input("单笔金额上限", min_value=1000.0, max_value=500000.0, step=1000.0,
                                        value=float(ctrl.get("max_order_value") or 20000.0), key="real_max_order")
        with e4:
            daily_loss = st.number_input("单日亏损熔断(%)", min_value=0.5, max_value=20.0, step=0.5,
                                         value=float(ctrl.get("daily_loss_limit_pct") or 3.0), key="real_daily_loss")
        if st.button("💾 保存白名单与风控设置", key="real_save_cfg", use_container_width=True):
            ctrl.update({"mirror_user_id": mirror_uid.strip(), "account_id": acc_id.strip(),
                         "max_order_value": float(max_order), "daily_loss_limit_pct": float(daily_loss)})
            ok, msg = _admin_real_save(ctrl)
            if ok:
                st.success("已保存")
                st.rerun()
            else:
                st.error(f"保存失败：{msg}")

    with st.container(border=True):
        st.markdown("**开闸与急停**")
        ack = st.checkbox("我确认已自行在 ECS 富途 OpenD 解锁交易，并知悉实盘风险", key="real_ack")
        confirm_pwd = st.text_input("输入管理员密码二次确认", type="password", key="real_confirm_pwd")
        b1, b2, b3 = st.columns(3)
        with b1:
            enable_clicked = st.button("🔴 启用实盘执行", key="real_enable", disabled=not ack,
                                       use_container_width=True)
        with b2:
            stop_clicked = st.button("⏹ 一键急停", key="real_kill", use_container_width=True)
        with b3:
            paper_clicked = st.button("↩️ 恢复模拟盘", key="real_paper", use_container_width=True)

        if enable_clicked:
            if not hmac.compare_digest(str(confirm_pwd or ""), str(ADMIN_PASSWORD or "")):
                st.error("管理员密码不正确，未开闸")
            elif not ctrl.get("mirror_user_id") or not ctrl.get("account_id"):
                st.error("请先填写镜像用户 ID 与富途账户 ID 白名单")
            else:
                _admin_real_audit({"action": "enable", "account_id": ctrl["account_id"],
                                   "mirror_user_id": ctrl["mirror_user_id"]})
                ok, msg = _admin_real_save({**ctrl, "mode": "futu_real", "enabled": True, "kill_switch": False})
                if ok:
                    st.success("已开闸：ECS 执行器在下一轮按白名单执行")
                    st.rerun()
                else:
                    st.error(f"开闸失败：{msg}")
        if stop_clicked:
            _admin_real_audit({"action": "kill_switch", "account_id": ctrl.get("account_id", "")})
            ok, msg = _admin_real_save({**ctrl, "enabled": False, "kill_switch": True})
            if ok:
                st.warning("已触发一键急停：所有真实下单立即停止")
                st.rerun()
            else:
                st.error(f"急停写入失败：{msg}")
        if paper_clicked:
            _admin_real_audit({"action": "back_to_paper"})
            ok, msg = _admin_real_save({**ctrl, "mode": "paper", "enabled": False, "kill_switch": False})
            if ok:
                st.success("已恢复模拟盘模式")
                st.rerun()
            else:
                st.error(f"恢复失败：{msg}")

    st.markdown("**镜像目标持仓（本人模拟盘）**")
    rows = _admin_real_mirror_positions(ctrl.get("mirror_user_id"))
    if rows:
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    else:
        st.caption("暂无持仓或未配置镜像用户 ID")

    st.markdown("**执行审计记录**")
    try:
        audit = real_guard.load_audit(SUPABASE_URL, SUPABASE_SECRET_KEY, limit=40)
    except Exception:
        audit = []
    if audit:
        st.dataframe(pd.DataFrame(audit), use_container_width=True, hide_index=True)
    else:
        st.caption("暂无审计记录")
    if ctrl.get("last_error"):
        st.error(f"执行器最近错误：{ctrl['last_error']}")


# ==================== 管理员面板 ====================

def render_admin_panel():
    """管理员面板主界面"""
    st.markdown(f"## ⚙️ {t()['admin_panel']}")
    
    users = get_all_users()
    
    if not users:
        st.info("暂无用户数据")
        if st.button("退出管理员模式", use_container_width=True):
            admin_sign_out()
            st.rerun()
        return
    
    users_with_details = []
    for user in users:
        auth_details = get_user_auth_details(user.get("user_id", ""))
        stock_summary = get_user_stock_summary(user.get("user_id", ""))
        
        users_with_details.append({
            "id": user.get("user_id"),
            "email": user.get("email", ""),
            "subscription_tier": user.get("subscription_tier", "free"),
            "free_trials_remaining": user.get("free_trials_remaining", FREE_TRIAL_LIMIT),
            "subscription_expires_at": user.get("subscription_expires_at", "")[:10] if user.get("subscription_expires_at") else "-",
            "created_at": auth_details.get("created_at", "")[:10] if auth_details.get("created_at") else "-",
            "last_sign_in_at": _fmt_auth_time(auth_details.get("last_sign_in_at")),
            "email_confirmed": "✅" if auth_details.get("email_confirmed_at") else "❌",
            "recommended_count": stock_summary["recommended_count"],
            "backtest_count": stock_summary["backtest_count"],
            "live_count": stock_summary["live_count"]
        })
    
    # 统计卡片
    st.markdown("### 📊 系统统计")
    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric(t()["total_users"], len(users))
    with col2:
        pro_count = sum(1 for u in users_with_details if u["subscription_tier"] == "pro")
        st.metric(t()["pro_users"], pro_count)
    with col3:
        free_count = len(users) - pro_count
        st.metric(t()["free_users"], free_count)
    with col4:
        total_recommended = sum(u["recommended_count"] for u in users_with_details)
        st.metric("总推荐股票数", total_recommended)
    
    st.markdown("---")
    
    # 用户列表
    st.markdown(f"### 👥 {t()['user_list']}")
    df_users = pd.DataFrame(users_with_details)
    display_columns = ["email", "subscription_tier", "free_trials_remaining", 
                       "subscription_expires_at", "created_at", "last_sign_in_at",
                       "email_confirmed", "recommended_count", "backtest_count", "live_count"]
    
    st.dataframe(
        df_users[display_columns],
        use_container_width=True,
        hide_index=True,
        column_config={
            "email": "邮箱",
            "subscription_tier": "订阅等级",
            "free_trials_remaining": "剩余次数",
            "subscription_expires_at": "到期时间",
            "created_at": "注册时间",
            "last_sign_in_at": "最后登录",
            "email_confirmed": "邮箱确认",
            "recommended_count": "推荐池",
            "backtest_count": "回测池",
            "live_count": "实操池"
        }
    )
    
    st.markdown("---")
    
    # 用户管理
    st.markdown("### 🔧 用户管理")
    user_options = [f"{u['email']} ({u['subscription_tier']})" for u in users_with_details]
    selected_user_str = st.selectbox("选择用户", user_options, key="admin_select_user")
    selected_email = selected_user_str.split(" ")[0]
    selected_user = next((u for u in users_with_details if u["email"] == selected_email), None)
    
    if selected_user:
        st.markdown(f"**当前用户**: {selected_user['email']}")
        
        col1, col2 = st.columns(2)
        with col1:
            st.markdown("#### 📝 修改订阅")
            new_tier = st.selectbox("订阅等级", ["free", "pro"], 
                                    index=0 if selected_user["subscription_tier"] == "free" else 1, key="admin_new_tier")
            pro_months = 1
            if new_tier == "pro":
                pro_months = st.number_input("月数", min_value=1, max_value=12, value=1, key="admin_months")
            
            if st.button("更新订阅", key="admin_update_subscription", use_container_width=True):
                success, msg = admin_set_subscription(selected_user["id"], new_tier, pro_months)
                if success:
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)
        
        with col2:
            st.markdown("#### 🎫 免费次数")
            new_trials = st.number_input("设置剩余次数", min_value=0, max_value=100, 
                                          value=selected_user["free_trials_remaining"], key="admin_new_trials")
            if st.button("重置次数", key="admin_reset_trials", use_container_width=True):
                success, msg = admin_reset_user_trials(selected_user["id"], new_trials)
                if success:
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)
        
        st.markdown("#### ⚠️ 操作")
        col1, col2, col3 = st.columns(3)
        with col1:
            if st.button("📧 发送重置邮件", key="admin_send_reset", use_container_width=True):
                success, msg = send_password_reset_email(selected_user["email"])
                if success:
                    st.success(msg)
                else:
                    st.error(msg)
        with col2:
            if st.button("🔑 删除用户", key="admin_delete_user", use_container_width=True):
                success, msg = admin_delete_user(selected_user["id"], selected_user["email"])
                if success:
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)
        with col3:
            if st.button("👤 查看股票池", key="admin_view_stocks_btn", use_container_width=True):
                st.session_state.admin_view_user_id = selected_user["id"]
                st.session_state.admin_view_user_email = selected_user["email"]
                st.rerun()
    
    # 查看用户股票池
    if st.session_state.get("admin_view_user_id"):
        st.markdown("---")
        st.markdown(f"### 📊 查看股票池: {st.session_state.admin_view_user_email}")
        
        view_user_id = st.session_state.admin_view_user_id
        
        tab1, tab2, tab3 = st.tabs(["推荐股票池", "回测股票池", "实操股票池"])
        
        with tab1:
            stocks = get_recommended_pool(view_user_id)
            if stocks:
                st.dataframe(pd.DataFrame(stocks), use_container_width=True, hide_index=True)
                st.caption(f"共 {len(stocks)} 只股票")
            else:
                st.info("暂无推荐股票")
        
        with tab2:
            stocks = get_backtest_pool(view_user_id)
            if stocks:
                st.dataframe(pd.DataFrame(stocks), use_container_width=True, hide_index=True)
                st.caption(f"共 {len(stocks)} 只股票")
            else:
                st.info("暂无回测股票")
        
        with tab3:
            stocks = get_live_pool(view_user_id)
            if stocks:
                st.dataframe(pd.DataFrame(stocks), use_container_width=True, hide_index=True)
                st.caption(f"共 {len(stocks)} 只股票")
            else:
                st.info("暂无实操股票")
        
        if st.button("关闭", key="close_view_stocks"):
            st.session_state.admin_view_user_id = None
            st.session_state.admin_view_user_email = None
            st.rerun()
    
    st.markdown("---")
    
    # 批量操作
    st.markdown("### 🔄 批量操作")
    col1, col2 = st.columns(2)
    with col1:
        if st.button("重置所有免费用户次数", key="admin_reset_all_free", use_container_width=True):
            count = 0
            for user in users_with_details:
                if user["subscription_tier"] == "free":
                    admin_reset_user_trials(user["id"], FREE_TRIAL_LIMIT)
                    count += 1
            st.success(f"已重置 {count} 位免费用户的次数")
            st.rerun()
    
    with col2:
        if st.button("导出用户数据(CSV)", key="admin_export_csv", use_container_width=True):
            csv = df_users.to_csv(index=False).encode('utf-8')
            st.download_button(label="下载CSV", data=csv, 
                              file_name=f"users_{datetime.now().strftime('%Y%m%d')}.csv",
                              mime="text/csv", key="admin_download_csv")
    
    st.markdown("---")
    
    # 数据管理（股票列表同步）
    st.markdown("### 📊 数据管理")
    col1, col2, col3, col4 = st.columns(4)
    
    with col1:
        if st.button("🔄 同步股票列表", key="sync_stocks", use_container_width=True):
            with st.spinner("正在同步股票列表（可能需要1分钟）..."):
                global STOCK_NAME_CACHE
                STOCK_NAME_CACHE = {}
                if sync_stock_basic_to_db():
                    st.success("✅ 股票列表同步成功！")
                    st.session_state.stock_cache_loaded = False
                    st.rerun()
                else:
                    st.error("❌ 同步失败，请检查Tushare连接")
    
    with col2:
        if st.button("🔄 同步预置板块", key="sync_default_sectors", use_container_width=True):
            with st.spinner("正在同步预置板块..."):
                try:
                    save_default_sectors_to_cache()
                    st.success("✅ 预置板块已同步到缓存")
                    st.session_state.sector_cache_loaded = False
                    st.rerun()
                except Exception as e:
                    st.error(f"同步失败: {e}")
    
    with col3:
        if st.button("🔄 同步成分股", key="sync_members_btn", use_container_width=True):
            with st.spinner("正在同步成分股（需要2-3分钟）..."):
                success, msg = sync_sector_members_to_cache()
                if success:
                    st.success(msg)
                    st.balloons()
                    st.session_state.sector_cache_loaded = False
                    st.rerun()
                else:
                    st.error(msg)
    
    #-------
    with col4:
        if st.button("🔥 同步系统热度", key="sync_system_hot", use_container_width=True):
            with st.spinner("正在获取板块热度数据..."):
                # 获取所有普通用户
                users = get_all_users()
                success_count = 0
                for user in users:
                    uid = user.get('user_id')
                    if uid and uid != "admin":
                        success, msg = merge_and_save_user_hot_sectors(uid)
                        if success:
                            success_count += 1
                if success_count > 0:
                    st.success(f"✅ 已为 {success_count} 个用户同步系统热度")
                    st.balloons()
                    st.rerun()
                else:
                    st.error("同步失败或无用户")
    
    
    # 分隔线放在所有按钮之后，与 with col4 同一缩进级别
    st.markdown("---")
    
    if st.button("退出管理员模式", use_container_width=True):
        prev_user_id = st.session_state.get("admin_previous_user_id")
        prev_user_email = st.session_state.get("admin_previous_user_email")
        prev_access_token = st.session_state.get("admin_previous_access_token")
        prev_refresh_token = st.session_state.get("admin_previous_refresh_token")
        
        if prev_user_id and prev_user_email:
            st.session_state.authenticated = True
            st.session_state.user_id = prev_user_id
            st.session_state.user_email = prev_user_email
            st.session_state.access_token = prev_access_token
            st.session_state.refresh_token = prev_refresh_token
            st.session_state.token_expiry = time.time() + 3600
        else:
            st.session_state.authenticated = False
            st.session_state.user_id = None
            st.session_state.user_email = None
            st.session_state.access_token = None
            st.session_state.refresh_token = None
            st.session_state.token_expiry = None
        
        st.session_state.admin_mode = False
        st.session_state.admin_previous_user_id = None
        st.session_state.admin_previous_user_email = None
        st.session_state.admin_previous_access_token = None
        st.session_state.admin_previous_refresh_token = None
        st.rerun()


# ==================== 侧边栏 ====================

def render_sidebar():
    """渲染侧边栏"""
    with st.sidebar:
        # 1) 标题
        st.markdown("## 📊 AI量化股票系统")
        st.markdown("---")

        # 2) 登录用户 / 访客入口
        if st.session_state.authenticated and not st.session_state.admin_mode:
            user_email = st.session_state.user_email
            username = display_username(user_email)
            user_id = st.session_state.user_id
            access_token = st.session_state.get("access_token")

            profile = get_user_profile(user_id, access_token)

            tier = profile.get("subscription_tier", "free")
            remaining = profile.get("free_trials_remaining", 0)

            try:
                remaining = int(remaining) if remaining else 0
            except (ValueError, TypeError):
                remaining = 0

            if profile.get("_read_error"):
                st.warning("暂时无法读取订阅状态，请刷新页面重试；这不代表您的订阅已降级。")
            tier_display = "💎 专业版" if tier == "pro" else "🔒 免费版"
            remaining_display = "∞" if remaining == -1 else str(remaining)

            st.markdown(f"""
            <div class="sidebar-user-info">
                <strong>👤 {username}</strong><br>
            📋 {t()['subscription']}: {tier_display}
            {f"<br>🎫 {t()['remaining']}: {remaining_display}" if tier != "pro" else ""}
            </div>
            """, unsafe_allow_html=True)

            if tier == "free":
                if st.button("💎 " + t()["upgrade"], key="sidebar_upgrade", use_container_width=True):
                    st.session_state.show_paywall = True
                    st.rerun()
            if st.button("🔑 修改密码", key="sidebar_change_pwd", use_container_width=True):
                _open_change_password_dialog()
        elif not st.session_state.get("admin_mode"):
            st.markdown('<div class="sidebar-user-info"><strong>👤 访客模式</strong><br>免登录浏览公开数据</div>', unsafe_allow_html=True)
            if st.button("🔐 登录 / 注册", key="sidebar_guest_login", use_container_width=True):
                _open_login_dialog()
        st.markdown("---")

        # 3) 市场选择（紧跟访客模式/登录信息；与各 Tab 顶部选择器双向同步）
        st.markdown("### 🌍 市场选择")
        render_market_selector("sidebar", compact=False)
        st.caption(f"当前：{current_market()} · {mp.get_profile(current_market())['currency']}计价 · "
                   f"{mp.get_profile(current_market())['trade_hours']}")
        st.markdown("---")

        # 4) 关于系统
        with st.expander(t()["about_header"], expanded=True):
            st.markdown(t()["about_text"])

        # 5) 快速指南（默认折起）
        with st.expander(t()["guide_header"], expanded=False):
            st.markdown(t()["guide_text"])
        st.markdown("---")

        # 6) 微信买点提醒
        render_wechat_push_settings()
        st.markdown("---")

        # 7) 连接状态（默认折起，紧邻联系我们上方；折叠时不探测接口）
        _conn_exp = _lazy_expander("🔌 连接状态", expanded=False, key="conn_status_exp")
        if getattr(_conn_exp, "open", None) is not False:
            with _conn_exp:
                st.caption("（探测真实接口，非仅看SDK）")
                try:
                    _ds = probe_data_status()
                except Exception:
                    _ds = {"tushare": TUSHARE_AVAILABLE, "realtime": False, "gm": GM_AVAILABLE}

                st.markdown("🟢 A股日线正常" if _ds["tushare"] else "🔴 A股日线不可用")
                st.markdown("🟢 实时行情" if _ds["realtime"] else "🟡 实时行情不可用(用日线)")
                st.markdown("🟢 掘金已连接" if _ds["gm"] else "🟡 掘金未连接(仅影响一键下单)")
                try:
                    _hk_q = mdata.em_quote_one("00700.HK")
                    _us_q = mdata.em_quote_one("AAPL.US")
                    st.markdown("🟢 港美股行情正常" if (_hk_q.get("close") and _us_q.get("close")) else "🟡 港美股行情暂不可用")
                except Exception:
                    st.markdown("🟡 港美股行情暂不可用")
                if not _ds["tushare"] and not TUSHARE_TOKEN:
                    st.caption("⚠️ 云端未配置 TUSHARE_TOKEN，请在 Streamlit Secrets 添加（不影响港美股行情）")
                elif not _ds["tushare"]:
                    st.caption("⚠️ Token 已配置但接口取数失败，检查积分/网络")
        st.markdown("---")

        # 8) 联系我们（默认展开，可折起）
        with st.expander(t()["contact_header"], expanded=True):
            st.markdown(t()["contact_email"])

        st.markdown("---")
        st.caption("v5.0 | TechLife · 三市场统一框架")
        st.caption("数据: Tushare / 东财 / 富途 OpenD | 交易: 掘金 | 支付: Stripe")


# ==================== 右上角按钮 ====================

def render_top_buttons():
    """渲染右上角按钮"""
    col1, col2, col3, col4, col5 = st.columns([8, 1.2, 1.2, 1.2, 1])
    
    with col2:
        if st.button("中文", key="zh_btn", use_container_width=True):
            if st.session_state.lang != "zh":
                st.session_state.lang = "zh"
                st.rerun()
    
    with col3:
        if st.button("English", key="en_btn", use_container_width=True):
            if st.session_state.lang != "en":
                st.session_state.lang = "en"
                st.rerun()
    
    with col4:
        if st.button("⚙️", key="gear_btn", help="管理员登录", use_container_width=True):
            st.session_state.show_admin_login = True
            st.rerun()
    
    with col5:
        if st.session_state.authenticated:
            if st.session_state.admin_mode:
                if st.button("👤 返回用户", key="back_to_user_btn", help="退出管理员模式", use_container_width=True):
                    admin_sign_out()
                    st.rerun()
            else:
                if st.button("🚪", key="logout_btn", help="退出登录", use_container_width=True):
                    sign_out()
                    st.rerun()
        elif not st.session_state.get("show_admin_login"):
            if st.button("🔐", key="guest_login_btn", help="登录 / 注册", use_container_width=True):
                _open_login_dialog()


# ==================== 主页面 ====================

def render_main_app():
    """渲染主页面（5个模块）"""
    query_params = st.query_params
    
    # 支付成功：用 Stripe session_id 校验后再升级（勿仅凭 payment_success）
    if "session_id" in query_params:
        handle_stripe_callback()
        return
    
    if "payment_success" in query_params:
        st.warning("检测到旧版支付回跳。请重新发起支付，系统会通过 session_id 自动升级专业版。")
        st.query_params.clear()
    
    # 支付取消回调
    if "payment_canceled" in query_params or "canceled" in query_params:
        st.info("支付已取消")
        st.query_params.clear()
    
    # 付费墙
    if st.session_state.get("show_paywall", False):
        show_paywall()
        return
    
    is_guest = not st.session_state.get("authenticated")
    access_token = st.session_state.get("access_token")
    user_id = st.session_state.user_id

    if is_guest:
        # 游客免登录浏览：不显示任何提示横幅，直接呈现简报
        # 点击刷新/添加/分析等操作时弹窗登录
        pending_action = st.session_state.pop("pending_action", "")
        if pending_action:
            st.toast(f"✅ 登录成功，请再次点击「{pending_action}」继续操作")
    else:
        username = display_username(st.session_state.user_email)
        st.markdown(f"<h3 style='text-align: left;'>{t()['welcome']}, {username}</h3>", unsafe_allow_html=True)
        profile = get_user_profile(user_id, access_token)
        if profile.get("subscription_tier") == "free":
            remaining = get_remaining_trials(user_id, access_token)
            st.caption(f"📋 剩余免费次数: {remaining} | 升级专业版后无限使用")
    
    st.markdown("---")

    with st.spinner("加载数据中..."):
        if TUSHARE_AVAILABLE and not STOCK_NAME_CACHE:
            load_stock_name_cache()
        if not st.session_state.get("sector_cache_loaded", False):
            init_sector_cache_on_startup()
            st.session_state.sector_cache_loaded = True
        # 初始化各模块权重
        init_all_module_weights()

    _mk = current_market()
    _prof = mp.get_profile(_mk)
    st.caption(
        f"🌍 当前市场：**{_mk}** ｜ {_prof['currency']}计价 · {_prof['trade_hours']} · "
        f"{_prof['leader_model']} ｜ 全站 8 个模块已按 {_mk} 口径联动；左侧栏与各 Tab 顶部市场选择器双向同步。"
    )

    # 主页面 8 个独立平铺 Tab（「📈 历史回溯模拟」与「💼 实时模拟盘」同级；旧「🧪 回测功能」已下线）
    # 新版 Streamlit 开启惰性 Tab：仅执行当前选中的 Tab，避免进入首页时把 8 个模块的网络请求全部跑一遍
    tab_labels = [
        "📰 十大重点财经新闻",
        "📊 市场简报",
        "⭐ 推荐股票池",
        "🎯 用户选股",
        "🔍 个股分析",
        "⚡ 实操信号",
        "📈 历史回溯模拟",
        "💼 实时模拟盘",
    ]
    tab_renderers = [
        render_finance_news,
        render_market_brief,
        render_recommended_pool,
        render_user_screener,
        render_stock_analysis,
        render_live_signals,
        render_backtest_sim,
        render_simulator,
    ]
    lazy_tabs = _supports_lazy_tabs()
    try:
        tabs = st.tabs(tab_labels, on_change="rerun", key="main_tabs") if lazy_tabs else st.tabs(tab_labels)
    except Exception:
        lazy_tabs = False
        tabs = st.tabs(tab_labels)
    for _tab, _render in zip(tabs, tab_renderers):
        if lazy_tabs and getattr(_tab, "open", None) is False:
            continue
        with _tab:
            _render()

    st.caption("⚠️ 本系统仅供学术研究和娱乐参考。股市有风险，投资需谨慎。所有AI建议不构成投资建议。")


# ==================== 主函数 ====================

def main():
    """主函数：控制页面流程"""
    
    init_session_state()

    # 密码重置邮件回调优先处理：hash -> query -> 验证 recovery token -> 设置新密码
    _handle_auth_recovery_redirect()
    _process_auth_recovery_callback()
    if st.session_state.get("_recovery_pending"):
        render_reset_password_form()
        return
    if st.session_state.get("_recovery_done"):
        st.session_state["_recovery_done"] = False
        st.success("密码已重置，请使用新密码登录")
        _open_login_dialog()
    if st.session_state.get("_auth_notice"):
        st.warning(st.session_state["_auth_notice"])
        st.session_state["_auth_notice"] = None

    # ===== 重要：在任何页面渲染之前处理支付回调 =====
    # ================================================
    
    # 加载缓存
    if not st.session_state.get("stock_cache_loaded", False):
        with st.spinner("加载股票数据..."):
            load_stock_name_cache()
            st.session_state.stock_cache_loaded = True
    
    render_sidebar()
    # 游客免登录直进主页面后，原登录页标题不再显示，这里补回主标题，避免顶部大块空白
    st.markdown(f"<h1 style='text-align:center;margin:0.4rem 0 0.2rem;'>{t()['app_title']}</h1>", unsafe_allow_html=True)
    render_top_buttons()
    
    if st.session_state.get("show_admin_login", False):
        render_admin_login_form()
        return
    
    if st.session_state.get("admin_mode", False):
        _admin_tab_panel, _admin_tab_real = st.tabs(["⚙️ 管理员面板", "🔴 实盘执行"])
        with _admin_tab_panel:
            render_admin_panel()
        with _admin_tab_real:
            render_admin_live_execution()
        return
    
    # 免登录浏览：游客直接进入主页面，操作按钮通过 guard_button 弹窗登录
    render_main_app()


if __name__ == "__main__":
    main()

print("第5部分加载完成")
print("=" * 60)
print("所有代码加载完成！AI量化股票系统 v4.0 已就绪。")
print("更新内容：")
print("  - 5个模块独立权重配置（右上角自动保存）")
print("  - 市场简报增加上证指数技术指标")
print("  - 实操信号模块新增实操池增删功能")
print("=" * 60)
