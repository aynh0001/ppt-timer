#!/bin/bash
# 便携版内部工具：挑一个合适的 python3（被 run.sh / selftest.sh source 使用）
#
# 为什么要挑：一台电脑上可能有好几个 python3（系统自带的、conda/pyenv 装的、
# 后来自行安装的…）。只认"PATH 里第一个"很容易选中一个**没装 PyQt5** 的解释器，
# 于是程序起不来、用户却以为包坏了。这里的规则是：
#   ① 版本必须 >= 3.7；② 优先选**能 import PyQt5 或 PySide6** 的那个。
# 全都没有图形库时，返回第一个版本够新的，让调用方给出"该装什么"的明确提示。
#
# 也可用环境变量 PYTHON 强制指定：PYTHON=/usr/bin/python3 ./run.sh

ppt_python_candidates() {
    for cand in "${PYTHON:-}" python3 /usr/bin/python3 python; do
        [ -n "$cand" ] || continue
        command -v "$cand" >/dev/null 2>&1 || continue
        printf '%s\n' "$cand"
    done
}

# 版本 >= 3.7
ppt_python_ok() {
    "$1" -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 7) else 1)' >/dev/null 2>&1
}

# 能 import 图形库（PyQt5 / PySide6 任有其一）
ppt_python_has_qt() {
    "$1" -c 'import PyQt5.QtWidgets' >/dev/null 2>&1 ||
        "$1" -c 'import PySide6.QtWidgets' >/dev/null 2>&1
}

# 成功时把解释器路径打到 stdout；返回 1 表示一个够新的解释器都没找到
ppt_pick_python() {
    local first="" py
    while IFS= read -r py; do
        [ -n "$py" ] || continue
        ppt_python_ok "$py" || continue
        [ -n "$first" ] || first="$py"
        if ppt_python_has_qt "$py"; then
            printf '%s' "$py"
            return 0
        fi
    done <<< "$(ppt_python_candidates)"
    if [ -n "$first" ]; then
        printf '%s' "$first"
        return 0
    fi
    return 1
}
