#!/bin/bash
# PPT 计时器 · 便携版「安装到开始菜单」（英文名主脚本）
#
# 运行一次即可（双击「安装到开始菜单.sh」，或终端 ./install-menu.sh）：
#   · 在「开始菜单 → 办公/实用工具」里加一项「PPT 计时器」
#   · 若存在桌面目录，同时放一个桌面快捷方式
# 只是写两个 .desktop 小文件到你自己的家目录，不动系统文件、不需要管理员权限。
# 不想要了：删掉 ~/.local/share/applications/ppt-timer.desktop 和桌面上的同名文件即可。
set -u

SELF="$0"
if command -v readlink >/dev/null 2>&1; then
    SELF="$(readlink -f "$0" 2>/dev/null || echo "$0")"
fi
HERE="$(cd "$(dirname "$SELF")" && pwd)"

info() {
    if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v zenity >/dev/null 2>&1; then
        zenity --info --width=480 --title="PPT 计时器" --text="$1" 2>/dev/null || true
    fi
    printf '%s\n' "$1"
}

APP_DIR="$HOME/.local/share/applications"
mkdir -p "$APP_DIR" || exit 1
DESK="$APP_DIR/ppt-timer.desktop"

# Exec/Icon 用绝对路径 —— .desktop 里不支持相对路径，也不认 shell 变量。
# Exec 指向 ASCII 名的 run.sh（中文名脚本只是个转发入口，用它更稳）。
cat > "$DESK" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=PPT 计时器
Comment=悬浮倒计时（WPS 全屏自动计时）
Exec="$HERE/run.sh"
Path=$HERE
Icon=$HERE/ppt-timer.svg
Terminal=false
Categories=Office;Utility;
StartupNotify=false
EOF
chmod 755 "$DESK"

placed=""
for d in "$HOME/Desktop" "$HOME/桌面"; do
    if [ -d "$d" ]; then
        cp -f "$DESK" "$d/ppt-timer.desktop" 2>/dev/null || continue
        chmod 755 "$d/ppt-timer.desktop"
        placed="$placed$d/ppt-timer.desktop
"
        # 部分桌面环境要求标记为「可信任」才允许双击启动
        if command -v gio >/dev/null 2>&1; then
            gio set "$d/ppt-timer.desktop" metadata::trusted true 2>/dev/null || true
        fi
    fi
done

msg="已安装到开始菜单：
  $DESK
"
if [ -n "$placed" ]; then
    msg="$msg
并创建了桌面快捷方式：
$placed"
fi
msg="$msg
（若开始菜单里暂时看不到，注销/重新登录一次即可。）
不想要了就把上面这些 ppt-timer.desktop 文件删掉。"
info "$msg"
