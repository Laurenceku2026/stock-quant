"""用真实无头浏览器唤醒全部 Streamlit Cloud 应用，防止 12 小时休眠。

原理：Streamlit Community Cloud 的休眠计时器只在「真实浏览器会话建立
/_stcore/stream WebSocket、启动 Python 容器」时重置。裸 HTTP GET 只返回
静态 SPA 外壳 (<div id="root"></div>)，不会启动容器，因此无法保活。

本脚本用 Playwright + Chromium 逐个访问应用：
  1. 若出现休眠门 ("Yes, get this app back up!") 则自动点击唤醒；
  2. 以是否成功建立 /_stcore/stream WebSocket 作为「真正唤醒」的判据。
"""

import re
import sys
import time
from playwright.sync_api import sync_playwright

APPS = [
    "https://stock-quant-strategy.streamlit.app/",
    "https://techlife-app.streamlit.app/",
    "https://sigma-bazi.streamlit.app/",
    "https://hkjc-horse-racing.streamlit.app/",
    "https://marksix-ml.streamlit.app/",
    "https://double-color-ball.streamlit.app/",
    "https://ai-app-design-dfmea.streamlit.app/",
    "https://appuct-feasibility-analysis.streamlit.app/",
    "https://ai-design-dfmea.streamlit.app/",
    "https://dfss-stack-tolerance-analysis.streamlit.app/",
    "https://healthy-light-calculator.streamlit.app/",
    "https://innovation-analysis.streamlit.app/",
    "https://ai-fa-8d.streamlit.app/",
]

WAKE_RE = re.compile(
    r"get this app back up|wake.{0,10}up|唤醒|重新(启动|运行|打开)|back up",
    re.I,
)


def _try_click_wake_gate(page):
    for sel in (
        page.get_by_role("button", name=WAKE_RE),
        page.locator("button", has_text=WAKE_RE),
        page.get_by_text(WAKE_RE),
    ):
        try:
            if sel.count() > 0 and sel.first.is_visible(timeout=800):
                sel.first.click(timeout=5000)
                return True
        except Exception:
            pass
    return False


def wake_one(context, url):
    name = url.split("//", 1)[1].rstrip("/")
    ws_urls = []
    page = context.new_page()
    page.on("websocket", lambda ws: ws_urls.append(ws.url))
    clicked = False
    status, detail = "WARN", "no websocket (container not started)"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        # 最多两轮：冷启动特别慢时，点过休眠门后 reload 再等一轮
        for attempt in range(2):
            deadline = time.time() + (45 if attempt == 0 else 40)
            while time.time() < deadline:
                if any("/_stcore/stream" in u for u in ws_urls):
                    status = "OK"
                    detail = ("clicked wake gate, " if clicked else "") + "ws connected"
                    break
                if not clicked:
                    if _try_click_wake_gate(page):
                        clicked = True
                        detail = "clicked wake gate, waiting ws"
                        page.wait_for_timeout(1200)
                page.wait_for_timeout(500)
            if status == "OK":
                break
            # 第一轮未连上 WebSocket：reload 后再尝试一次（应对冷启动超时）
            if attempt == 0:
                try:
                    page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
    except Exception as e:
        status, detail = "ERR", str(e).splitlines()[0][:120]
    finally:
        page.close()
    print(f"{status:4s} {name} -> {detail}", flush=True)
    return status == "OK"


def main():
    ok = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            )
        )
        for url in APPS:
            if wake_one(context, url):
                ok += 1
        browser.close()
    print("---", flush=True)
    print(f"woke/ok = {ok} / {len(APPS)}", flush=True)
    if ok < len(APPS):
        sys.exit(1)


if __name__ == "__main__":
    main()
