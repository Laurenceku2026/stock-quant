#!/usr/bin/env python
"""
一键部署「ECS 常驻实时模拟盘引擎」到现有阿里云 ECS（富途 OpenD 所在机器）。

用法：
  ECS_PW=<SSH密码> python scripts/deploy_live_sim.py
  ECS_PW=<SSH密码> python scripts/deploy_live_sim.py --check-only   # 只做只读检查

依赖：paramiko（本地）；ECS 上复用 /opt/hsi-options-dashboard/.venv（已装 futu-api）。
密钥从 ../APP/Secret.txt 读取，不会写入仓库。
"""

import argparse
import os
import re
import sys

HOST = "115.29.227.169"
# 访问通路：默认直连 22；备用通路由 ECS_ALT_HOST / ECS_ALT_PORT 注入（例如 443 加密隧道）
# 运行环境可用 ECS_HOST / ECS_PORT 覆盖主通路，脚本按顺序自动择优
USER = "root"
REMOTE_DIR = "/opt/ashare-live-sim"
VENV_PY = "/opt/hsi-options-dashboard/.venv/bin/python"
FILES = ["signal_core.py", "futu_hot.py", "sim_trader.py", "live_sim_engine.py",
         "mainline_core.py", "wechat_dispatcher.py", "live_mainline_schema.sql",
         "daily_signal.py", "market_profile.py", "market_data.py",
         "param_optimizer.py", "param_optimizer_global.py", "preset_store.py",
         "rolling_optimizer.py", "rolling_optimizer_global.py",
         "futu_real_guard.py", "futu_live_executor.py"]

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_secrets():
    path = os.path.join(ROOT, "..", "APP", "Secret.txt")
    d = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8", errors="ignore"):
            s = line.strip()
            if "=" in s and not s.startswith("#"):
                k, v = s.split("=", 1)
                d[k.strip()] = v.strip().strip('"').strip("'")
    return {
        "SUPABASE_URL": d.get("SUPABASE_STOCK_URL", ""),
        "SUPABASE_SECRET_KEY": d.get("SUPABASE_STOCK_SECRET_KEY", ""),
        "TUSHARE_TOKEN": d.get("TUSHARE_TOKEN", ""),
        "FUTU_HOST": "127.0.0.1",
        "FUTU_PORT": "11111",
        "SIM_CACHE_DIR": f"{REMOTE_DIR}/cache",
        "SIM_SCAN_INTERVAL": "30",
        "SIM_BUY_SCAN_INTERVAL": "300",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check-only", action="store_true", help="只检查 ECS 环境，不部署")
    ap.add_argument("--host", default=os.environ.get("ECS_HOST", HOST), help="主通路主机（默认 115.29.227.169）")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ECS_PORT", "22")), help="主通路端口（默认 22）")
    args = ap.parse_args()
    pw = os.environ.get("ECS_PW")
    if not pw:
        print("ERROR: 请先设置 ECS_PW 环境变量（ECS root SSH 密码）", file=sys.stderr)
        return 1

    import paramiko

    paths = [("直连", args.host, args.port)]
    alt_host = os.environ.get("ECS_ALT_HOST", "").strip()
    if alt_host and alt_host != args.host:
        paths.append(("备用通路", alt_host, int(os.environ.get("ECS_ALT_PORT", "443"))))

    client = None
    for label, host, port in paths:
        try:
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            c.connect(host, port, USER, pw, timeout=12)
            client = c
            print(f"=== 选用通路：{label} {host}:{port} ===")
            break
        except Exception as e:
            print(f"通路不可用：{label} {host}:{port}（{type(e).__name__}）")
    if client is None:
        print("ERROR: 所有访问通路均不可用，请检查阿里云安全组是否已放行当前出口 IP 的 SSH 端口",
              file=sys.stderr)
        return 1
    sftp = client.open_sftp()

    def run(cmd):
        _, stdout, stderr = client.exec_command(cmd, timeout=60)
        out = stdout.read().decode("utf-8", errors="ignore")
        err = stderr.read().decode("utf-8", errors="ignore")
        return out.strip(), err.strip()

    print("=== ECS 环境检查 ===")
    out, err = run(f"{VENV_PY} -c 'import futu; print(\"futu-api OK\")' 2>&1")
    print("futu:", out or err)
    out, err = run("systemctl is-active futu-opend 2>/dev/null || ss -lnt | grep 11111 || true")
    print("OpenD:", out or "未检测到 11111 监听")
    out, err = run("git -C /opt/hsi-options-dashboard log -1 --oneline 2>/dev/null || true")
    print("现有看板:", out or "(未安装)")

    if args.check_only:
        client.close()
        return 0

    secrets = read_secrets()
    missing = [k for k in ("SUPABASE_URL", "SUPABASE_SECRET_KEY", "TUSHARE_TOKEN") if not secrets[k]]
    if missing:
        print("ERROR: Secret.txt 缺少 " + ", ".join(missing), file=sys.stderr)
        client.close()
        return 1

    run(f"mkdir -p {REMOTE_DIR}/cache")
    for name in FILES:
        local = os.path.join(ROOT, "scripts", name)
        sftp.put(local, f"{REMOTE_DIR}/{name}")
        print("上传", name)

    env_text = "\n".join(f'{k}="{v}"' for k, v in secrets.items()) + "\n"
    with sftp.open(f"{REMOTE_DIR}/.env", "w") as f:
        f.write(env_text)
    run(f"chmod 600 {REMOTE_DIR}/.env")

    unit = f"""[Unit]
Description=A-Share Live Paper Trading Simulator (Futu OpenD)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={REMOTE_DIR}
EnvironmentFile={REMOTE_DIR}/.env
Environment=HOME=/root
ExecStart={VENV_PY} {REMOTE_DIR}/live_sim_engine.py
Restart=always
RestartSec=15
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""
    with sftp.open("/etc/systemd/system/ashare-live-sim.service", "w") as f:
        f.write(unit)

    # 月度评估 / 季度评审：每月第一个周六 09:00（ECS 已为 Asia/Shanghai）
    optimizer_unit = f"""[Unit]
Description=A-Share Rolling Preset Optimizer (Monthly Eval / Quarterly Review)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory={REMOTE_DIR}
EnvironmentFile={REMOTE_DIR}/.env
Environment=HOME=/root
ExecStart={VENV_PY} {REMOTE_DIR}/rolling_optimizer.py
TimeoutStartSec=1800
StandardOutput=journal
StandardError=journal
"""
    optimizer_timer = f"""[Unit]
Description=Monthly A-Share Preset Evaluation Timer

[Timer]
OnCalendar=Sat *-*-01..07 09:00:00
Persistent=true
AccuracySec=1min
Unit=ashare-preset-optimizer.service

[Install]
WantedBy=timers.target
"""
    with sftp.open("/etc/systemd/system/ashare-preset-optimizer.service", "w") as f:
        f.write(optimizer_unit)
    with sftp.open("/etc/systemd/system/ashare-preset-optimizer.timer", "w") as f:
        f.write(optimizer_timer)

    global_optimizer_unit = f"""[Unit]
Description=HK/US Rolling Preset Optimizer (Monthly Eval / Quarterly Review)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory={REMOTE_DIR}
EnvironmentFile={REMOTE_DIR}/.env
Environment=HOME=/root
ExecStart={VENV_PY} {REMOTE_DIR}/rolling_optimizer_global.py
TimeoutStartSec=3600
StandardOutput=journal
StandardError=journal
"""
    global_optimizer_timer = f"""[Unit]
Description=Monthly HK/US Preset Evaluation Timer

[Timer]
OnCalendar=Sat *-*-01..07 09:30:00
Persistent=true
AccuracySec=1min
Unit=ashare-global-preset-optimizer.service

[Install]
WantedBy=timers.target
"""
    with sftp.open("/etc/systemd/system/ashare-global-preset-optimizer.service", "w") as f:
        f.write(global_optimizer_unit)
    with sftp.open("/etc/systemd/system/ashare-global-preset-optimizer.timer", "w") as f:
        f.write(global_optimizer_timer)

    out, err = run(
        "systemctl daemon-reload && systemctl enable ashare-live-sim && "
        "systemctl enable --now ashare-preset-optimizer.timer && "
        "systemctl enable --now ashare-global-preset-optimizer.timer && "
        "systemctl restart ashare-live-sim && sleep 3 && "
        "systemctl --no-pager status ashare-live-sim | head -12 && "
        "systemctl list-timers ashare-preset-optimizer.timer ashare-global-preset-optimizer.timer --no-pager"
    )
    print("\n=== 服务状态 ===")
    print(out or err)
    out, _ = run("journalctl -u ashare-live-sim -n 15 --no-pager")
    print("\n=== 最近日志 ===")
    print(out)
    client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
