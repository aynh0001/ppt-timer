#!/bin/bash
# 中文名入口 —— 只是转发给同目录的 install-menu.sh
# （中文文件名在个别解压工具下可能乱码或丢可执行位，所以主脚本一律用英文名；
#   若本脚本双击没反应，直接在终端执行：bash install-menu.sh）
HERE="$(cd "$(dirname "$0")" && pwd)"
exec "$HERE/install-menu.sh" "$@"
