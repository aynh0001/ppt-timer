"""计时核心逻辑单元测试（纯 stdlib，无需 Qt / 显示环境）。

运行：python tests/test_core.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ppt_timer.core import (TimerCore, NORMAL, WARN, OVERTIME_L, OVERTIME,
                            IDLE, RUNNING, PAUSED)


def main():
    c = TimerCore()
    c.set_target(3000)
    c.set_warn(1000)

    # 起始
    assert c.state == IDLE and c.warning_level == NORMAL

    # 开始
    c.start()
    assert c.state == RUNNING
    time.sleep(0.2)
    r, e = c.tick()
    assert e > 100, f"elapsed 过小: {e}"
    assert c.state == RUNNING

    # 接近设定点 -> WARN（已过 >=2000ms，剩余 <=1000ms）
    time.sleep(1.9)
    r, e = c.tick()
    assert c.warning_level == WARN, f"应为 WARN，实际 {c.warning_level}"

    # 超过设定点 -> OVERTIME（状态与预警）
    time.sleep(1.0)
    r, e = c.tick()
    assert c.warning_level == OVERTIME_L, f"应为 OVERTIME，实际 {c.warning_level}"
    assert c.state == OVERTIME, f"状态应为 overtime，实际 {c.state}"
    assert r <= 0, "超时后 remaining 应 <= 0"

    # 暂停不计入时长
    c.pause()
    assert c.state == PAUSED
    frozen = c.elapsed()
    time.sleep(0.5)
    assert abs(c.elapsed() - frozen) < 5, "暂停期间 elapsed 不应增长"

    # 继续计时（从 OVERTIME 暂停恢复，回到 OVERTIME 继续计超时）
    c.resume()
    assert c.state in (RUNNING, OVERTIME)
    time.sleep(0.2)
    assert c.elapsed() > frozen, "恢复后 elapsed 应继续增长"

    # 重置
    c.reset()
    assert c.state == IDLE and c.warning_level == NORMAL

    # 正计时模式无预警
    c.mode = "countup"
    c.start()
    time.sleep(0.1)
    c.tick()
    assert c.warning_level == NORMAL

    print("CORE LOGIC TEST PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
