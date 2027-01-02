"""真实邮箱监听器：轮询 IMAP → 转信号 → 灌入 Harness。

支持两类邮箱（按账号域名自动识别服务器）：
    QQ 邮箱：  OUTLOOK_IMAP_USER=123456@qq.com
               OUTLOOK_IMAP_PASS=<授权码>（QQ邮箱网页版→设置→账户→开启 IMAP/SMTP 后生成）
    outlook：  OUTLOOK_IMAP_USER=you@outlook.com（个人账号需 OAuth2 设备码）
    python scripts/outlook_imap_watch.py            # 常驻轮询，Ctrl+C 退出

安全：授权码/应用密码从环境变量读取，不落盘、不打印；日志只出现邮件主题。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 独立运行也需要读 .env（主服务由 load_dotenv 加载，脚本自身要补）
load_dotenv(ROOT / ".env")

from tools.outlook_imap import OutlookImapPoller, OutlookOAuthPoller, build_signal, default_host_for  # noqa: E402

BASE = os.getenv("HARNESS_BASE_URL", "http://127.0.0.1:8000")


def post_signal(payload: dict) -> dict:
    req = urllib.request.Request(
        BASE + "/api/harness/signals",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"error": exc.code, "body": exc.read().decode("utf-8", "replace")[:200]}
    except Exception as exc:
        return {"error": str(exc)[:200]}


def main() -> None:
    global BASE
    p = argparse.ArgumentParser(description="IMAP 邮箱轮询 → Harness 信号（支持 QQ / outlook）")
    p.add_argument("--user", default=os.getenv("OUTLOOK_IMAP_USER", ""))
    p.add_argument("--password", default=os.getenv("OUTLOOK_IMAP_PASS", ""))
    p.add_argument("--host", default=os.getenv("OUTLOOK_IMAP_HOST", ""))
    p.add_argument("--interval", type=float, default=float(os.getenv("OUTLOOK_IMAP_POLL_SECONDS", "30")))
    p.add_argument("--client-id", default=os.getenv("OUTLOOK_OAUTH_CLIENT_ID", ""))
    p.add_argument("--base", default=BASE)
    args = p.parse_args()
    BASE = args.base.rstrip("/")
    if not args.host:
        args.host = default_host_for(args.user)

    if not args.user:
        print("缺少邮箱账号：请设置 OUTLOOK_IMAP_USER")
        raise SystemExit(2)

    # OAuth2 仅用于 outlook 个人账号（微软禁用了基础认证）；
    # QQ 邮箱用授权码走基础认证，忽略 client_id。
    use_oauth = bool(args.client_id) and "outlook" in args.host
    if use_oauth:
        poller = OutlookOAuthPoller(user=args.user, client_id=args.client_id, host=args.host)
        mode = "OAuth2 设备码"
    else:
        if not args.password:
            print("缺少密码：QQ 邮箱请填授权码（OUTLOOK_IMAP_PASS）；outlook 个人账号需 OAuth2（OUTLOOK_OAUTH_CLIENT_ID）")
            raise SystemExit(2)
        poller = OutlookImapPoller(
            user=args.user, password=args.password,
            host=args.host, poll_seconds=args.interval,
        )
        mode = "基础认证（授权码/应用密码）"
    print(f"邮箱监听已启动：{args.user} @ {args.host}（{mode}），"
          f"每 {args.interval:.0f}s 轮询，信号发送至 {BASE}/api/harness/signals（Ctrl+C 退出）")
    total = accepted = 0
    try:
        while True:
            try:
                parsed_list = poller.fetch_new(limit=20)
            except Exception as exc:
                print(f"轮询失败（{exc}），{args.interval:.0f}s 后重试")
                time.sleep(args.interval)
                continue
            for parsed in parsed_list:
                signal = build_signal(parsed, user=args.user)
                result = post_signal(signal)
                total += 1
                ok = not result.get("error") and bool(result.get("accepted", True))
                accepted += ok
                subject = parsed.get("subject", "（无主题）")
                print(f"  {'✓' if ok else '✗'} {subject[:60]}")
            if parsed_list:
                print(f"  本轮 {len(parsed_list)} 封，累计发送 {total}（接受 {accepted}）")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"\n已停止：累计发送 {total} 条信号，接受 {accepted} 条")


if __name__ == "__main__":
    main()
