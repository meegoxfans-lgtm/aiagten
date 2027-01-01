"""run_final_test.py — 自包含终测：起服务 → 等就绪 → 跑 200 题教练评测 → 收尾。

背景：后台服务进程在跨工具调用边界时可能被环境回收（exit 127），
导致长评测中途断连。把服务生命周期包进同一个任务，避免中途被杀。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))


def wait_ready(timeout: float = 90.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8000/api/health", timeout=3) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return False


def main() -> int:
    already_running = wait_ready()
    proc = None
    if not already_running:
        try:
            proc = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT,
                                  stdout=open(os.path.join(ROOT, "data", "server_final.log"), "w"),
                                  stderr=subprocess.STDOUT)
        except Exception as exc:  # noqa: BLE001
            print(f"启动失败: {exc}")
            return 1
    try:
        if not wait_ready():
            print("服务 90 秒内未就绪，放弃")
            return 1
        print("服务就绪，跑 200 题终测...")
        result = subprocess.run([sys.executable, "-u", "coach_agent.py", "--cases", "200"],
                               cwd=ROOT, timeout=3600)
        print(f"终测退出码: {result.returncode}")
        return result.returncode
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
