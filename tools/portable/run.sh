#!/bin/bash
# PPT 计时器 · 便携版启动脚本（英文名主脚本）
#
# 用法（任选其一）：
#   · 双击「启动PPT计时器.sh」（中文名入口，内部就是转发到这里）
#   · 文件管理器里右键 run.sh → 以程序运行
#   · 终端里执行：  ./run.sh
#   · 兜底（脚本丢了可执行位、或中文名乱码时都能用）：
#         bash run.sh
#
# 它会做三件事：找一个够新的 python3 → 检查图形库在不在 → 启动程序。
# 不需要安装、不写系统目录；配置文件仍然存在 ~/.config/ppt_timer/config.json。
set -u

# ---- 定位本脚本所在目录（双击运行时当前目录可能不是包目录，必须自己算）----
SELF="$0"
if command -v readlink >/dev/null 2>&1; then
    SELF="$(readlink -f "$0" 2>/dev/null || echo "$0")"
fi
HERE="$(cd "$(dirname "$SELF")" && pwd)"
cd "$HERE" || exit 1

# ---- 提示信息：有桌面就在窗口里弹出来（双击启动时终端看不见）----
warn() {
    if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v zenity >/dev/null 2>&1; then
        zenity --info --width=480 --title="PPT 计时器" --text="$1" 2>/dev/null || true
    fi
    printf '%s\n' "$1"
}

# ---- 挑解释器：优先 $PYTHON，其次 python3，最后 /usr/bin/python3 ----
# ⚠️ 必须挑「带图形库」的那个：一台电脑上常有多个 python3，
# PATH 里第一个不一定装了 PyQt5（真机踩过），只认第一个会导致"包好像坏了"。
# 挑法见同目录 _pick_python.sh（run.sh / selftest.sh 共用同一套规则）。
if [ -f "$HERE/_pick_python.sh" ]; then
    . "$HERE/_pick_python.sh"
else
    ppt_pick_python() {
        for cand in "${PYTHON:-}" python3 /usr/bin/python3; do
            [ -n "$cand" ] || continue
            command -v "$cand" >/dev/null 2>&1 || continue
            "$cand" -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 7) else 1)' \
                >/dev/null 2>&1 && { printf '%s' "$cand"; return 0; }
        done
        return 1
    }
fi

PY="$(ppt_pick_python)" || {
    warn "没找到 Python 3.7 或更新的版本，无法运行。

请先安装（需要联网）：
    sudo apt install python3"
    exit 1
}

# ---- 图形库检查：PyQt5 或 PySide6 任有其一即可 ----
if ! "$PY" -c 'import PyQt5.QtWidgets' >/dev/null 2>&1 &&
   ! "$PY" -c 'import PySide6.QtWidgets' >/dev/null 2>&1; then
    warn "这台电脑上没找到可用的图形界面库（已试过：$PY）。

请在终端执行（需要管理员密码、需要联网）：
    sudo apt install python3-pyqt5 python3-xlib

装好后再运行本脚本即可。
若你用的是自己装的 Python（conda、源码编译等），请给它装 PyQt5：
    $PY -m pip install PyQt5"

    exit 1
fi

# ---- X11 探测库：缺了程序仍能启动，但 WPS 全屏自动计时/按文件名配时长会失效 ----
if ! "$PY" -c 'import Xlib' >/dev/null 2>&1; then
    warn "提示：未检测到 python3-xlib，WPS 全屏自动计时可能不可用。
如需完整功能，请执行：sudo apt install python3-xlib

程序仍会继续启动……"
fi

# ---- 启动（exec 让进程直接接管，脚本退出不留残留）----
exec "$PY" -m ppt_timer "$@"
