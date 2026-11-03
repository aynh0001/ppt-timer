#!/bin/bash
# PPT 计时器 · 便携版自检脚本（英文名主脚本）
#
# 用途：在**新电脑**上先跑一遍，几秒钟就能知道这套包能不能用。
#   ① 冒烟测试（无显示器也能跑）：能否建起窗口、正常退出
#   ② 纯逻辑单测：计时/配置/文件名匹配/闪烁次数等
#      （发版用的打包测试默认跳过 —— 要 100MB+ 空间、20 秒，用户自检用不上；
#        想跑就 `PPT_TIMER_FORCE_PACK_TESTS=1 ./selftest.sh`）
#
# 用法：终端里执行  ./selftest.sh（或双击「自检.sh」；不行就 bash selftest.sh）
set -u

SELF="$0"
if command -v readlink >/dev/null 2>&1; then
    SELF="$(readlink -f "$0" 2>/dev/null || echo "$0")"
fi
HERE="$(cd "$(dirname "$SELF")" && pwd)"
cd "$HERE" || exit 1

# 与 run.sh 用同一套挑解释器的规则（挑「带图形库」的那个，见 _pick_python.sh）
if [ -f "$HERE/_pick_python.sh" ]; then
    . "$HERE/_pick_python.sh"
    PY="$(ppt_pick_python)" || PY=""
else
    PY="${PYTHON:-python3}"
    command -v "$PY" >/dev/null 2>&1 || PY=/usr/bin/python3
fi

[ -n "$PY" ] || { echo "没找到 Python 3.7+，请先安装：sudo apt install python3"; exit 1; }

echo "== 解释器：$("$PY" -V 2>&1)（$PY）=="
"$PY" - <<'EOF' || exit 1
import sys
if sys.version_info[:2] < (3, 7):
    raise SystemExit("Python 版本太低（需要 3.7+）")
EOF

echo
echo "== ① 冒烟测试（offscreen，不需要显示器）=="
if ! "$PY" -m ppt_timer --smoke; then
    echo "冒烟测试失败 ❌"
    if ! "$PY" -c 'import PyQt5.QtWidgets' >/dev/null 2>&1 &&
       ! "$PY" -c 'import PySide6.QtWidgets' >/dev/null 2>&1; then
        echo "原因：这台电脑上没有可用的图形界面库。请执行（需要管理员密码、联网）："
        echo "    sudo apt install python3-pyqt5 python3-xlib"
        echo "若你想指定别的解释器（例如自己装的 Python 3.11）："
        echo "    PYTHON=/path/to/python3 ./selftest.sh"
    else
        echo "程序起不来，但图形库是有的 —— 请把上面的输出反馈给开发。"
    fi
    exit 1
fi

echo
echo "== ② 逻辑单测 =="
# 打包测试（真打一次便携版 / 组装一次 AppDir）是发版时用的：要 100MB+ 空间、
# 20 秒左右，还会在当前目录下建 build/。用户自检只需要「逻辑对不对」，
# 所以这里跳过它们（想跑就设 PPT_TIMER_FORCE_PACK_TESTS=1）。
export PPT_TIMER_SKIP_PACK_TESTS=1
fails=0
for t in tests/test_core.py tests/test_m2.py tests/test_m3.py; do
    if [ -f "$t" ]; then
        log="${TMPDIR:-/tmp}/ppt_timer-$(basename "$t" .py).log"
        if "$PY" "$t" >"$log" 2>&1; then
            echo "  PASS  $t"
            rm -f "$log" 2>/dev/null || true
        else
            echo "  FAIL  $t（详情：$log）"
            tail -5 "$log"
            fails=$((fails + 1))
        fi
    fi
done

echo
if [ "$fails" -eq 0 ]; then
    echo "自检通过 ✅  这套包在本机可以正常使用。"
    echo "接着运行 ./run.sh 即可（双击「启动PPT计时器.sh」也行；想固定到开始菜单就先跑一次 ./install-menu.sh）。"
else
    echo "自检有 $fails 项失败 ❌  请把上面的输出反馈给开发。"
fi
exit "$fails"
