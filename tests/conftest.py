"""pytest 兼容层：让 tests/ 里的自执行脚本（模块级断言 + sys.exit）能被 pytest 一键收集运行。

自执行脚本在 pytest 收集阶段执行模块级代码，其中的 sys.exit 会触发
INTERNALERROR 中断整个回归。这里把 sys.exit 换成记录器：模块级断言照常
执行（stdout 可见），失败码在 sessionfinish 汇总为整体失败。
pytest 风格的测试（class TestXxx / def test_xxx）不受影响。
"""

import os
import sys
import tempfile


def pytest_configure(config):
    """测试用独立 DB：运行中的服务进程可能持有 data/tasks.sqlite3 的
    WAL 锁，pytest 与之并发打开会偶发 sqlite3 readonly 竞态。
    必须在 task_queue 被 import（收集阶段）之前设置环境变量。"""
    tmp = tempfile.mkdtemp(prefix="pytest-tasks-")
    os.environ.setdefault("TASK_DB_PATH", os.path.join(tmp, "tasks.sqlite3"))

# 需要服务在线的端到端脚本：模块级代码直接连 HTTP，pytest 收集阶段会失败。
# 它们由 run_all.py 或手动 `python tests/<name>.py` 运行（先起服务）。
collect_ignore = ["test_clarify_sim.py", "test_interrupt_repro.py"]

_original_exit = sys.exit
_script_failures = []


def _patched_exit(code=0):
    """吞掉模块级 sys.exit，记录非零退出码（脚本失败）。"""
    if code:
        _script_failures.append(int(code))
    return None


sys.exit = _patched_exit


def pytest_sessionfinish(session, exitstatus):
    if _script_failures:
        print(
            f"\n[conftest] {len(_script_failures)} 个自执行脚本失败，"
            f"整体回归判定为失败",
            file=sys.stderr,
        )
        session.exitstatus = 1
