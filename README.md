# PPT 计时器（类 Flyclock）

悬浮在 PPT/WPS 全屏放映之上的自动计时器，用于内部会议 / 汇报 / 答辩。当前版本 **1.15.2**（托盘右键「关于」可见，版本号定义在 `ppt_timer/__init__.py` 的 `VERSION`）。

> **只想拿去用、不想配环境？** 见下方「[打包与分发](#打包与分发)」：拷一个 **AppImage** 过去 `chmod +x` 双击即可，目标机不用装 Python 和 PyQt5；要装进系统（开始菜单可搜到、终端敲 `ppt-timer`）用 **deb 安装包**。

## 运行环境与安装

- UOS Desktop 20 / 其他 Linux（aarch64 或 x86_64），Python 3.7+，PyQt5（Qt5）或 PySide6（Qt6），代码自动探测双兼容。
- 提示音默认走 Qt 音频，未装 `python3-pyqt5.qtmultimedia` 时自动回退系统播放器（`paplay` / `aplay`）。

```bash
sudo apt install python3-pyqt5 python3-xlib
python3 -m ppt_timer
```

> UOS 20 系统自带 Qt 5.11.3 与 Python 3.7.3，直接用系统 `python3`，不要用项目里的 `.venv`。

## 功能

- **悬浮窗**：无边框 / 半透明 / 可拖拽，八方向拖拽缩放，字号随窗口高度等比缩放；支持全屏大字。
- **计时**：倒计时 + 正计时双模式，倒计时到 0 自动转正计时（超时红色 `+MM:SS`）；开始 / 暂停 / 重置，暂停时长不计入。
- **预警与提示音**：接近目标变黄 + 提示音（闪 7 次后停），超时变红 + 提示音 + 持续闪烁；可在设置里调提示音音量（0 = 静音）、选内置预设或自定义文件、试听。
- **WPS 全屏自动计时**：探测 `wpp` 全屏状态，进全屏清零重新计时、退出全屏复位，每场独立；按窗口标题识别 PPT，支持按文件名设置不同倒计时时长（时长填 `0` 表示该份「不计时」，固定显示 `00:00`），多标签页切换跟随。
- **设置面板**（右键 / 托盘「设置…」）：计时 / 外观 / 提示音 / 按PPT时长 / 打赏五个选项卡，即时预览，「保存」落盘、「取消」回滚。配置存 `~/.config/ppt_timer/config.json`，每场用时记入 `sessions`（最近 50 条）。
- **托盘驻留**：显示/隐藏窗口、开始/暂停、重置、全屏、自动开始开关、关于、退出；悬停提示当前文档与所用时长配置。

内置 9 个提示音（`ding` / `double_ding` / `bell` / `chime` / `beep` / `beep_low` / `triple_beep` / `alert` / `ending`），其中 `ending.wav` 是 16 秒温和结束音；同一时刻只响一个。

## 打包与分发

三个脚本共用 `tools/pack_common.py`，产物统一落在 `dist/`，并一起重算 `dist/SHA256SUMS.txt`。

| 想要什么 | 命令 | 目标机需装 | 包体 |
|---|---|---|---|
| 拷过去双击就跑、不装任何东西 | `python3 tools/make_appimage.py` | 无 | 约 39 MB |
| 装进系统、开始菜单可搜到、终端敲 `ppt-timer` | `python3 tools/make_deb.py` | 无（apt 自动装 python3-pyqt5） | 约 1.4 MB |
| 只要源码、目标机已有 Python+PyQt5 | `python3 tools/make_portable.py` | `python3-pyqt5 python3-xlib` | 约 1.8 MB |

deb 安装：`sudo apt install ./ppt-timer_<版本>_all.deb`；卸载 `sudo apt remove ppt-timer`（不动 `~/.config/ppt_timer/`）。各脚本加 `--list` 可只列出会打进包的文件。

## 主要文件

```
ppt_timer/core.py             纯 Python 计时状态机 + 几何 + 文件名归一化（无 Qt，可独立单测）
ppt_timer/engine.py           Qt 信号桥接 + 定时驱动 + 全屏轮询
ppt_timer/window.py           悬浮窗 UI、交互、托盘
ppt_timer/settings_dialog.py  设置面板（含按文件名配时长的表格）
ppt_timer/config.py           配置持久化 + 尺寸解析 + 文件名匹配
ppt_timer/wps_monitor.py      WPS 全屏探测 + 文档识别（X11/EWMH）
ppt_timer/sound.py            提示音播放（单路播放器 + 内置预设 + 自定义文件）
ppt_timer/sounds/*.wav        9 个内置提示音（tools/make_sounds.py 生成）
tools/                        提示音合成、便携版 / AppImage / deb 打包脚本
tests/                        核心逻辑、配置与监视器、设置面板单测与打包测试
```

## 测试

```bash
python3 tests/test_core.py
python3 tests/test_m2.py
python3 tests/test_m3.py     # 打包测试约 30 秒，用户自检可加 PPT_TIMER_SKIP_PACK_TESTS=1 跳过
python3 -m ppt_timer --smoke # 无显示环境冒烟启动
python3 tools/make_sounds.py # 重新生成内置提示音（可选）
```

## 实现说明

- **全屏置顶**：用 `Qt.X11BypassWindowManagerHint`（override-redirect 窗口）恒定浮于全屏窗口之上；不用 `WindowStaysOnTopHint`（KWin 下 `FULLSCREEN` 层高于 `ABOVE` 层会遮挡），也不在全屏切换回调里抢焦点，避免 KWin 重新弹出任务栏盖住 PPT 底部。
- **全屏规则**：轮询 800ms，仅在全屏状态跳变时执行动作；一段计时结束记一条 `sessions`，暂停与复位不重复记。
- **配置一致性**：`~/.config/ppt_timer/config.json` 为唯一真相来源，窗口尺寸与字号统一由 `config.resolve_window()` 解出，面板显示数值实时取自引擎。
