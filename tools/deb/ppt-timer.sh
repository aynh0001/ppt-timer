#!/bin/sh
# PPT 计时器 —— deb 安装后的启动入口（装在 /opt/ppt-timer）
#
# 直接用系统 python3 跑，图形库（PyQt5）由 deb 的依赖带上：
#   Depends: python3, python3-pyqt5     （apt 会自动装）
#   Recommends: python3-xlib            （WPS 全屏自动计时要用；缺了仍能手动计时）
#
# 想把程序装到别处（或打包自检时从解压目录直接跑），用环境变量指路：
#   PPT_TIMER_DIR=/path/to/ppt-timer ppt-timer
set -u

DIR="${PPT_TIMER_DIR:-/opt/ppt-timer}"

if [ ! -d "$DIR/ppt_timer" ]; then
    echo "找不到程序目录：$DIR" >&2
    echo "如果程序被搬到了别处，请用：PPT_TIMER_DIR=<程序目录> ppt-timer" >&2
    exit 1
fi

# 有桌面就把提示弹出来（从开始菜单双击时终端是看不见的）
warn() {
    if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v zenity >/dev/null 2>&1; then
        zenity --info --width=480 --title="PPT 计时器" --text="$1" 2>/dev/null || true
    fi
    printf '%s\n' "$1" >&2
}

# 挑解释器：**优先系统自带的 /usr/bin/python3**。
# 理由：本包 Depends 里的 python3-pyqt5 是系统软件包，只装在 /usr/bin/python3 名下；
# 而用户如果开了 conda / venv，PATH 里的 python3 往往是另一个解释器，
# 拿它跑会报"没有 PyQt5"。所以按 环境变量 -> /usr/bin/python3 -> PATH 的顺序试，
# 取第一个能 import PyQt5.QtWidgets 的。
PY=""
for cand in "${PPT_TIMER_PYTHON:-}" /usr/bin/python3 "$(command -v python3 2>/dev/null)"; do
    [ -n "$cand" ] || continue
    [ -x "$cand" ] || continue
    if "$cand" -c 'import PyQt5.QtWidgets' >/dev/null 2>&1; then
        PY="$cand"
        break
    fi
done

if [ -z "$PY" ]; then
    if ! command -v python3 >/dev/null 2>&1; then
        warn "没找到 python3。请先安装：
    sudo apt install python3 python3-pyqt5"
        exit 1
    fi
    warn "缺少图形界面库 PyQt5。请执行（需要管理员密码）：
    sudo apt install python3-pyqt5 python3-xlib"
    exit 1
fi

if ! "$PY" -c 'import Xlib' >/dev/null 2>&1; then
    warn "提示：未检测到 python3-xlib，WPS 全屏自动计时与「按 PPT 文件名配时长」会失效。
   装上即可恢复：sudo apt install python3-xlib"
fi

# exec 让进程直接接管，脚本退出不留残留
PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}" exec "$PY" -m ppt_timer "$@"
