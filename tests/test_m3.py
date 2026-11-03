"""M3 新增逻辑单测（Qt-free）：配置 persist/回滚、配置一致性、缩放几何、
wps_monitor 导入与文档识别、全屏计时规则、按 PPT 文件名设置时长、
版本号、字号往返、内置提示音、便携版打包。"""
import os
import sys
import re
import json
import wave
import shutil
import struct
import tarfile
import tempfile
import zipfile
import subprocess
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ppt_timer
from ppt_timer.core import (TimerCore, font_pt_for_height, height_for_font_pt,
                            hit_test, resize_geometry, name_stem,
                            blink_tick_limit, blink_should_continue,
                            BLINK_TIMES, BLINK_TICKS_PER_TIME,
                            NORMAL, WARN, OVERTIME_L,
                            FONT_PER_HEIGHT, FONT_MIN_PT, FONT_MAX_PT)
from ppt_timer.config import (Config, resolve_window, font_pt_for_config,
                              match_ppt_target, match_ppt_target_detail,
                              clean_ppt_targets, iter_ppt_targets,
                              normalize_target_min, ppt_name_from_path,
                              ppt_no_timer,
                              PRESENTATION_FILTER,
                              TARGET_MIN_MIN, TARGET_MIN_MAX, NO_TIMER_MIN)
import ppt_timer.config as config_mod
from ppt_timer.wps_monitor import (parse_document, document_key, document_stem,
                                   usable_document, pick_title, fullscreen_action,
                                   ACTION_START, ACTION_RESET, ACTION_RESET_START)
from ppt_timer.sound import (list_presets, preset_name_of, presets_dir,
                             SoundPlayer)

EDGE, CORNER = 6, 22
MIN_W, MIN_H = 120, 48


def test_font_height_ratio():
    """字号与窗口高度等比：默认 92px -> 46pt，缩放后同比例。"""
    assert font_pt_for_height(92) == 46, font_pt_for_height(92)
    assert font_pt_for_height(184) == 92          # 放大一倍，字号也一倍
    assert font_pt_for_height(1080) == 540        # 全屏（1080p）等比例
    # 下限 / 上限钳制
    assert font_pt_for_height(1) == FONT_MIN_PT
    assert font_pt_for_height(100000) == FONT_MAX_PT
    # 反推：字号 -> 高度，与正推自洽
    assert height_for_font_pt(46) == 92
    assert height_for_font_pt(92) == 184
    # 比例常量与默认值一致（46 / 92）
    assert abs(FONT_PER_HEIGHT - 0.5) < 1e-9
    print("FONT/HEIGHT RATIO TEST PASS")


def test_config_persist_reload():
    fd, p = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.remove(p)
    try:
        cfg = Config(path=p)
        # persist=False：只改内存、不落盘
        cfg.set("opacity", 0.5, persist=False)
        assert not os.path.exists(p)
        # persist=True：落盘
        cfg.set("opacity", 0.7, persist=True)
        assert os.path.exists(p)
        # 内存改了但未保存
        cfg.set("opacity", 0.3, persist=False)
        assert cfg.get("opacity") == 0.3
        # reload：丢弃未保存改动，回到上次落盘值
        cfg.reload()
        assert cfg.get("opacity") == 0.7
        # 默认颜色 / 提示音文件键存在
        assert cfg.get("bg_color", "").startswith("#")
        assert cfg.get("font_color", "").startswith("#")
        assert "sound_warn_file" in cfg.data
        assert "sound_overtime_file" in cfg.data
    finally:
        if os.path.exists(p):
            os.remove(p)
    print("CONFIG PERSIST TEST PASS")


def test_version_defined():
    """自 1.0.0 起必须存在合法语义化版本号。"""
    v = ppt_timer.VERSION
    assert isinstance(v, str) and v
    # 形如 1.0.0 / 1.2.3
    assert re.fullmatch(r"\d+\.\d+\.\d+", v), v
    print("VERSION TEST PASS:", v)


def test_font_size_roundtrip():
    """字号 <-> 高度互为整数倍：设置 Npt 往返后仍是 Npt（无四舍五入漂移）。

    这是修复「重启后设置面板里的字号和保存的不一样」的关键不变量：
    set_font_size 把目标高度精确化为 height_for_font_pt(n) == 2n，
    重新打开时 font_pt_for_height(2n) == n。
    """
    for n in range(FONT_MIN_PT, FONT_MIN_PT + 200):
        h = height_for_font_pt(n)
        back = font_pt_for_height(h)
        assert back == n, (n, h, back)
    # 边界钳制后仍自洽
    assert font_pt_for_height(height_for_font_pt(FONT_MAX_PT)) == FONT_MAX_PT
    print("FONT SIZE ROUNDTRIP TEST PASS")


def test_resolve_window():
    """config.resolve_window 是"打开时加载"与"设置里显示"的共同真相来源。"""
    # 老配置只有 font_size -> 由字号反推尺寸
    w, h = resolve_window({"font_size": 46})
    assert (w, h) == (220, 92), (w, h)
    # 有 win_w/win_h -> 原样使用（用户拖拽缩放的结果）
    assert resolve_window({"font_size": 46, "win_w": 300, "win_h": 150}) == (300, 150)
    # 只有 win_h、缺 win_w -> 按默认宽高比换算
    w, h = resolve_window({"win_h": 184})
    assert h == 184 and w == int(round(184 * 220 / 92.0)), (w, h)
    # 设置面板显示的字号 == 由同一尺寸解出的字号
    assert font_pt_for_config({"font_size": 120}) == 120
    assert font_pt_for_config({"win_w": 574, "win_h": 240}) == 120
    # 非法值不应炸，且退回默认尺寸
    assert resolve_window({"win_w": 0, "win_h": None, "font_size": "x"}) == (220, 92)
    print("RESOLVE WINDOW TEST PASS")


def test_saved_config_is_what_reopens():
    """回归：在设置里保存的值 == 重新打开软件后加载并且设置里显示的值。

    覆盖用户反馈"每次打开和设置里面的配置不一样"的配置侧不变量：
    保存 -> 新建 Config（等价于重启）-> 目标时长/预警/背景色/尺寸/字号全部一致。
    """
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "config.json"
        c = Config(p)
        # 模拟设置面板里的改动：目标 12 分钟、预警 20 秒、背景 #203040、字号 120pt
        c.set("target_ms", 12 * 60 * 1000)
        c.set("warn_ms", 20 * 1000)
        c.set("bg_color", "#203040")
        c.set("font_size", 120)
        w, h = resolve_window(c)          # set_font_size 会落这两个键
        c.set("win_w", w)
        c.set("win_h", h)
        assert c.save() is True

        c2 = Config(p)                    # 重启：启动加载的配置
        assert c2.get("target_ms") == 12 * 60 * 1000
        assert c2.get("warn_ms") == 20 * 1000
        assert c2.get("bg_color") == "#203040"
        # 启动窗口尺寸 == 设置面板显示的尺寸/字号（同一函数解出，必然相同）
        assert resolve_window(c2) == (w, h) == (574, 240)
        assert font_pt_for_config(c2) == 120
    print("SAVED CONFIG REOPEN TEST PASS")


def test_defaults_not_polluted():
    """DEFAULTS 不能被实例改动污染（sessions 是可变列表，必须深拷贝）。"""
    assert config_mod.DEFAULTS["sessions"] == []
    with tempfile.TemporaryDirectory() as d:
        c = Config(Path(d) / "c.json")
        c.add_session(5, 1000, False)
        assert len(c.get("sessions")) == 1
        # reload 回到"磁盘上的"状态（add_session 会立即落盘），而不是清空
        c.reload()
        assert len(c.get("sessions")) == 1, "reload 应从磁盘读回已保存的记录"
        # 新实例（模拟重启）也只能看到自己文件里的记录
        assert len(Config(Path(d) / "c.json").get("sessions")) == 1
    assert config_mod.DEFAULTS["sessions"] == [], "实例写入污染了模块级 DEFAULTS"
    print("DEFAULTS ISOLATION TEST PASS")


def test_hit_test():
    """四边 + 四角都能被识别为缩放热区（鼠标贴近边框要能看到缩放光标）。"""
    w, h = 220, 92
    assert hit_test(110, 46, w, h, EDGE, CORNER) is None      # 正中：拖拽移动
    assert hit_test(0, 46, w, h, EDGE, CORNER) == "l"         # 左边
    assert hit_test(w - 1, 46, w, h, EDGE, CORNER) == "r"     # 右边
    assert hit_test(110, 0, w, h, EDGE, CORNER) == "t"        # 上边
    assert hit_test(110, h - 1, w, h, EDGE, CORNER) == "b"    # 下边
    assert hit_test(1, 1, w, h, EDGE, CORNER) == "lt"         # 左上角
    assert hit_test(w - 2, 1, w, h, EDGE, CORNER) == "rt"     # 右上角
    assert hit_test(1, h - 2, w, h, EDGE, CORNER) == "lb"     # 左下角
    assert hit_test(w - 2, h - 2, w, h, EDGE, CORNER) == "rb"  # 右下角
    # 角上热区比边宽（22 > 6）：距离角 20px 处仍算角
    assert hit_test(20, 20, w, h, EDGE, CORNER) == "lt"
    assert hit_test(20, 40, w, h, EDGE, CORNER) is None       # 20,40 离上边 40px -> 中间
    print("HIT TEST PASS")


def test_resize_geometry():
    """八方向缩放的几何计算：对边固定 + 尺寸下限（最容易算错的部分）。"""
    x, y, w, h = 1000, 500, 220, 92
    # 右边缘：左上角固定，加宽
    assert resize_geometry("r", x, y, w, h, 60, 0, MIN_W, MIN_H) == (1000, 500, 280, 92)
    # 下边缘：上边固定，加高（字号由高度推出）
    assert resize_geometry("b", x, y, w, h, 0, 40, MIN_W, MIN_H) == (1000, 500, 220, 132)
    # 左边缘：右边固定 -> x 移动，宽度变化
    assert resize_geometry("l", x, y, w, h, -80, 0, MIN_W, MIN_H) == (920, 500, 300, 92)
    # 上边缘：下边固定 -> y 移动，高度变化
    assert resize_geometry("t", x, y, w, h, 0, -30, MIN_W, MIN_H) == (1000, 470, 220, 122)
    # 右下角：左上角固定，宽高同时变
    assert resize_geometry("rb", x, y, w, h, 20, 20, MIN_W, MIN_H) == (1000, 500, 240, 112)
    # 左上角：x/y 移动
    assert resize_geometry("lt", x, y, w, h, -20, -20, MIN_W, MIN_H) == (980, 480, 240, 112)
    # 下限：拖到比最小尺寸还小，尺寸钳在 MIN，且对边固定（左边缘 -> x = 右边界 - MIN_W）
    gx, gy, gw, gh = resize_geometry("l", x, y, w, h, 9999, 0, MIN_W, MIN_H)
    assert (gw, gh) == (MIN_W, 92) and gx == x + w - MIN_W
    _, _, gw, gh = resize_geometry("b", x, y, w, h, 0, -9999, MIN_W, MIN_H)
    assert (gw, gh) == (220, MIN_H)
    # 左上角同时触发两个下限
    gx, gy, gw, gh = resize_geometry("lt", x, y, w, h, 9999, 9999, MIN_W, MIN_H)
    assert (gw, gh) == (MIN_W, MIN_H) and gx == x + w - MIN_W and gy == y + h - MIN_H
    # mode=None（非缩放）：原样返回
    assert resize_geometry(None, x, y, w, h, 10, 10, MIN_W, MIN_H) == (x, y, w, h)
    # 拖拽缩放与字号模型一致：高度 h -> 字号 h*0.5
    _, _, _, nh = resize_geometry("b", x, y, w, h, 0, 40, MIN_W, MIN_H)
    assert font_pt_for_height(nh) == 66      # 132 * 0.5
    print("RESIZE GEOMETRY TEST PASS")


def test_qt_message_filter():
    """控制台噪声过滤：只丢弃已知无害的定时器警告，其它消息照常输出。

    无 Qt 绑定的环境（如开发沙箱）跳过——该逻辑在真机上才有意义。
    """
    try:
        from ppt_timer.qt_compat import should_drop_qt_message, _QUIET_QT_MESSAGES
    except ImportError:
        print("QT MESSAGE FILTER TEST SKIP（本机无 PyQt5/PySide6）")
        return
    assert should_drop_qt_message(
        "QObject::startTimer: Timers can only be used with threads "
        "started with QThread")
    assert should_drop_qt_message("QObject::startTimer: Timers cannot be "
                                  "started from another thread")
    # 真实报错绝不放过
    assert not should_drop_qt_message("Something went wrong: file not found")
    assert not should_drop_qt_message("")
    assert _QUIET_QT_MESSAGES, "白名单不应为空"
    print("QT MESSAGE FILTER TEST PASS")


def test_window_reads_engine_live():
    """回归守卫：窗口显示的倒计时必须实时取自引擎，不得缓存。

    旧代码在 __init__ 里 `self._remaining = self.engine.target_ms`，而该行执行在
    `engine.set_target(配置值)` 之前、信号连接之前 —— 启动时窗口永远显示引擎里
    硬编码的 05:00，与设置里保存的目标时长"看起来不一样"。改为属性直接读引擎后，
    这类"缓存过期"不可能再发生。
    """
    src = (Path(__file__).resolve().parent.parent / "ppt_timer" / "window.py"
           ).read_text(encoding="utf-8")
    assert "self._remaining = " not in src, "倒计时值又被缓存了"
    assert "self._elapsed = " not in src, "已用时间又被缓存了"
    assert "engine.remaining_ms" in src and "engine.elapsed_ms" in src
    print("WINDOW LIVE DISPLAY TEST PASS")


def test_panel_api_and_config_keys():
    """源码级交叉校验：设置面板调用的窗口方法、配置键必须真实存在。

    本机无 PyQt5/PySide6，GUI 跑不起来，"面板里把方法名/配置键打错"这种问题
    平时只能在真机上点击才崩。这里做静态校验，把这类低级错误挡在上真机之前：
      1. settings_dialog 里 `self.window.xxx` 用到的每个成员，window.py 里必须有定义；
      2. 各模块 config.get/set 用到的键，必须在 config.DEFAULTS 里
         （win_w / win_h 是**故意不写进 DEFAULTS** 的几何键，见 window._persist_geometry）。
    """
    root = Path(__file__).resolve().parent.parent
    src = {name: (root / "ppt_timer" / name).read_text(encoding="utf-8")
           for name in ("settings_dialog.py", "window.py", "engine.py", "config.py")}

    # 1) 面板用到的窗口成员
    used = set(re.findall(r"self\.window\.([A-Za-z_]\w*)", src["settings_dialog.py"]))
    assert used, "没有解析到 self.window.* 调用，正则可能失效了"
    missing = sorted(n for n in used
                     if not re.search(r"\bdef %s\b|\b%s\s*=" % (n, n), src["window.py"]))
    assert not missing, "设置面板调用了 window 上不存在的成员：%s" % missing

    # 2) 配置键：只看"配置对象上的 get/set"（self.config / window.config / cfg），
    #    免得把 ppt_targets 条目自己的字段（name / target_min）当成配置键。
    keys = set()
    for name in ("settings_dialog.py", "window.py", "engine.py"):
        keys |= set(re.findall(
            r'(?:self\.config|window\.config|\bcfg)\.(?:get|set)\(\s*"([a-z_]+)"',
            src[name]))
    assert keys, "没有解析到配置键，正则可能失效了"
    known = set(config_mod.DEFAULTS) | {"win_w", "win_h"}
    assert not (keys - known), "用到了 DEFAULTS 里没有的配置键：%s" % sorted(keys - known)

    # 3) 面板与窗口必须共用同一套代码（防止有人又写一套尺寸反推逻辑）
    assert "resolve_window" in src["settings_dialog.py"]
    assert "resolve_window" in src["window.py"]
    print("PANEL API / CONFIG KEYS TEST PASS（窗口成员 %d 个，配置键 %d 个）"
          % (len(used), len(keys)))


def test_panel_ppt_add_ui():
    """源码级校验：设置面板必须能"自己直接添加 PPT"，不必先放映一遍。

    本机无 Qt 跑不起面板，所以静态检查这条链路是否完整：
    选文件按钮 -> QFileDialog.getOpenFileNames(带演示文稿过滤器) -> 只取名入库；
    以及表格支持拖入文件（dropEvent 覆写齐全）。
    """
    root = Path(__file__).resolve().parent.parent
    src = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")

    # 1) 面板里要有"选文件"入口，且用多选 + 演示文稿过滤器
    for name in ("_pick_files", "_add_files", "_find_ppt_row", "_set_ppt_status"):
        assert re.search(r"\bdef %s\b" % name, src), "设置面板缺少 %s" % name
    assert "getOpenFileNames" in src, "选文件必须是多选（可一次加一批）"
    assert "PRESENTATION_FILTER" in src, "文件框应带上演示文稿过滤器"
    assert re.search(r'QPushButton\("选择 PPT 文件', src), "缺少「选择 PPT 文件…」按钮"
    # 1b) 用户要求：删掉「添加一行」（手动加空行），并且保存/取消按钮必须是中文
    assert "添加一行" not in src, "「添加一行」按钮已按用户要求删除"
    assert '_add_ppt_row("", self._default_min())' not in src, "不该再有加空行的入口"
    # ⚠️ 按钮必须走 `addButton(文字, 角色)` 建**自定义**按钮，**不能**用
    #    `QDialogButtonBox.Save | Cancel` 再 setText：标准按钮收到 Qt 全局
    #    `LanguageChange` 事件会被 retranslateStrings() 重译回英文（实测：
    #    QPixmap.save() 就会触发；用户第 7 轮报过"按钮时而中文时而英文"）。
    assert re.search(r'addButton\("保存",\s*QDialogButtonBox\.AcceptRole\)', src), \
        "保存按钮没改成自定义中文按钮（标准按钮会被重译回英文）"
    assert re.search(r'addButton\("取消",\s*QDialogButtonBox\.RejectRole\)', src), \
        "取消按钮没改成自定义中文按钮（标准按钮会被重译回英文）"
    # 去掉注释与文档字符串后再查，免得被解释这段 bug 的注释误伤
    code = re.sub(r'"""(?:.|\n)*?"""', "", src)
    code = re.sub(r"^[ \t]*#.*$", "", code, flags=re.M)
    assert not re.search(r"QDialogButtonBox\.(Save|Cancel)\b", code), \
        "不该再用 Save/Cancel 标准按钮（会被 LanguageChange 重译回英文）"
    # 2) 表格支持把文件拖进来
    for name in ("dragEnterEvent", "dragMoveEvent", "dropEvent", "_local_files"):
        assert re.search(r"\bdef %s\b" % name, src), "拖拽支持缺少 %s" % name
    assert "isLocalFile" in src and "acceptProposedAction" in src
    # 3) 入库的条目必须只留文件名（走 ppt_name_from_path），否则匹配不上放映标题
    read_rows = src.split("def _read_ppt_rows", 1)[1].split("def ", 1)[0]
    assert "ppt_name_from_path" in read_rows, "存盘前没把路径归一化成文件名"
    print("PANEL PPT ADD UI TEST PASS")


def test_msgbox_zh_buttons():
    """源码级校验：所有自己弹的消息框，「确定」也必须是自定义按钮。

    与 settings_dialog._make_buttons 同一个坑：`QMessageBox.setStandardButtons(Ok)`
    建的是**标准按钮**，收到 Qt 全局 `LanguageChange` 会重译回 "OK"/"Save"/"Cancel"。
    所以「关于」框与 qt_compat.notify 都必须 `addButton("确定", AcceptRole)`，
    并且先 `setStandardButtons(NoButton)` 把标准按钮关掉。
    """
    root = Path(__file__).resolve().parent.parent
    win = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")
    compat = (root / "ppt_timer" / "qt_compat.py").read_text(encoding="utf-8")

    # 「关于」框的构造已抽成 _make_about_box（_show_about 只负责弹出来）
    about = win.split("def _make_about_box", 1)[1].split("\n    def ", 1)[0]
    assert 'addButton("确定"' in about, "「关于」框的确定键没改成自定义中文按钮"
    assert "setStandardButtons(QMessageBox.NoButton)" in about, \
        "「关于」框没有先清掉标准按钮（会被重译回英文）"

    notify = compat.split("def notify", 1)[1].split("\ndef ", 1)[0]
    assert 'addButton("确定"' in notify, "notify() 的确定键没改成自定义中文按钮"
    assert "setStandardButtons(QMessageBox.NoButton)" in notify, \
        "notify() 没有先清掉标准按钮（会被重译回英文）"
    print("MSGBOX ZH BUTTONS TEST PASS（关于框/notify 的确定键恒中文）")



def test_qt_zh_translation():
    """标准对话框（文件框/消息框）按钮中文化：入口装 Qt 自带的中文翻译文件。

    本机没有 Qt（qt_compat 都 import 不了），所以只能做源码级校验：
    候选路径确实是 zh_CN 的 qt/qtbase 翻译文件、QTranslator 两个绑定分支都导出了、
    装上后必须持引用（否则被 GC 回收翻译立刻失效）、入口在 QApplication 之后调用。
    """
    root = Path(__file__).resolve().parent.parent
    compat_src = (root / "ppt_timer" / "qt_compat.py").read_text(encoding="utf-8")
    main_src = (root / "ppt_timer" / "__main__.py").read_text(encoding="utf-8")

    # 1) 候选路径来自发行版 Qt 翻译目录，且是中文的 qt/qtbase 两个文件名
    assert '"/usr/share/qt5/translations"' in compat_src
    assert "qt_%s.qm" in compat_src and "qtbase_%s.qm" in compat_src
    assert re.search(r'_ZH_LOCALES\s*=\s*\(\s*"zh_CN"', compat_src)
    assert re.search(r"def zh_translation_candidates", compat_src)
    # 2) 安装函数：文件必须真实存在才 load，装上后持全局引用防 GC
    assert re.search(r"def install_zh_translations", compat_src)
    assert "os.path.exists(qm)" in compat_src, "应先确认文件存在再 load"
    assert "app.installTranslator(tr)" in compat_src
    assert "_qt_translator = tr" in compat_src, "必须持引用，否则翻译会被 GC 掉"
    # 3) 两个绑定分支都要导出 QTranslator（PyQt5 真机上才有效）
    assert compat_src.count("QTranslator") >= 4, "QTranslator 导入/使用点太少"
    # 4) 入口必须在 QApplication 创建之后安装（顺序反了没效果）
    assert "install_zh_translations(app)" in main_src, "入口没有安装中文翻译"
    assert main_src.index("install_zh_translations(app)") > main_src.index(
        "QApplication(sys.argv)"), "必须在 QApplication 之后安装"
    print("QT ZH TRANSLATION TEST PASS")


def test_qt_names_available():
    """源码级校验：UI 里用到的每个 QXxx 都必须在 qt_compat 里导出。

    本机没有 PyQt5/PySide6，UI 跑不起来 —— "面板里用了没导入的控件类"这种错误
    只有真机点开设置才会崩。这里静态比对一次：把 qt_compat 两个绑定分支
    （PySide6 / PyQt5）实际 import 的名字都收集起来，再对照 UI 模块里出现的
    \\bQ[A-Z]\\w*\\b，两边分支缺任何一个都算不合格。
    """
    root = Path(__file__).resolve().parent.parent
    compat = (root / "ppt_timer" / "qt_compat.py").read_text(encoding="utf-8")
    head, sep, tail = compat.partition("except ImportError:")
    assert sep, "qt_compat 结构变了，请更新本测试"
    # tail 里还挂着"两个绑定都试一遍"的共享块（qInstallMessageHandler），
    # 它不属于 PyQt5 分支，切掉它，免得把共享导出算成 PyQt5 独有。
    tail = tail.split("# qInstallMessageHandler", 1)[0]

    def exported_of(text):
        names = set()
        for m in re.finditer(r"from Py\w+\.Qt\w+ import \(([^)]*)\)", text, re.S):
            for n in m.group(1).split(","):
                n = n.strip()
                if n:
                    names.add(n.split(" as ")[-1].strip())
        for m in re.finditer(r"from Py\w+\.Qt\w+ import ([^(\n]+)", text):
            for n in m.group(1).split(","):
                n = n.strip()
                if n:
                    names.add(n.split(" as ")[-1].strip())
        return names

    qt6_names = exported_of(head)      # PySide6 分支
    qt5_names = exported_of(tail)      # PyQt5 分支（UOS 真机走这条）
    assert "QWidget" in qt5_names and "QWidget" in qt6_names, "解析 qt_compat 失败"

    bad = []
    for fname in ("settings_dialog.py", "window.py", "engine.py", "sound.py"):
        text = (root / "ppt_timer" / fname).read_text(encoding="utf-8")
        # 先剥掉注释与文档字符串：只在**说明文字**里提到的 Qt 名字不算真用
        # （例如 settings_dialog 讲 QGridLayout / QEvent 的坑时那两句），
        # 否则一写注释就得跟着往 qt_compat 里加没用的导出。
        text = re.sub(r'"""(?:.|\n)*?"""', "", text)
        text = re.sub(r"'''(?:.|\n)*?'''", "", text)
        text = re.sub(r"^[ \t]*#.*$", "", text, flags=re.M)
        # ⚠️ 还要剥掉**字符串字面量**：写在字符串里的 Qt 名字不是符号引用，不可能
        #    因为"没导出"而崩。最典型的是样式表 —— 打赏页/选项卡那两处
        #    `"QTabBar::tab { padding: ... }"`，QTabBar 只是个选择器名字，
        #    既不需要 import、也不该逼着往 qt_compat 里加一条没用的导出。
        text = re.sub(r'"(?:[^"\\\n]|\\.)*"', '""', text)
        text = re.sub(r"'(?:[^'\\\n]|\\.)*'", "''", text)
        # ⚠️ 光看"Q + 大写字母"会把**本文件自己定义的常量**也算成 Qt 类：
        #    打赏页的 QR_SIZE / QR_BIG / QR_BORDER 全中招（Q + R 就匹配上了），
        #    于是报"qt_compat 没导出 QR_SIZE"。所以先把本文件顶层定义过的
        #    全大写常量排除掉 —— Qt 类绝不可能在模块顶层被赋值，这个过滤是安全的。
        defined = set(re.findall(r"^([A-Z][A-Z0-9_]*)\s*=", text, re.M))
        for n in sorted(set(re.findall(r"\bQ[A-Z][A-Za-z0-9_]*\b", text)) - defined):
            if n not in qt5_names or n not in qt6_names:
                bad.append("%s: %s" % (fname, n))
    assert not bad, "这些 Qt 名字 qt_compat 没有导出（真机才会崩）：%s" % bad
    print("QT NAMES TEST PASS（PyQt5 导出 %d 个 / PySide6 导出 %d 个）"
          % (len(qt5_names), len(qt6_names)))


def test_wps_monitor_import():
    # 无 X 显示时仍应安全导入且 available=False，不影响手动计时
    import ppt_timer.wps_monitor as wm
    m = wm.WpsMonitor()
    assert m.available in (True, False)
    assert m.is_wps_fullscreen() is False
    print("WPS MONITOR IMPORT PASS")
def test_quiet_x11_swallows_fd2():
    """验证 _quiet_x11 能在 fd 2（OS 文件描述符）层面静默输出。

    旧版只在 sys.stderr（Python 层）重定向，拦不住 libX11 在 C 层用
    fprintf 写到 fd 2 的 "Length N runs past end of data"；本测试用
    os.write(2, ...) 模拟 C 层写入，确认在上下文内被吞掉。
    """
    import ppt_timer.wps_monitor as wm
    payload = b"Length 2 runs past end of data\n"
    real = os.dup(2)          # 保存真实 stderr
    r, w = os.pipe()           # 接管 fd 2，用于事后断言
    os.dup2(w, 2)
    try:
        with wm._quiet_x11():
            os.write(2, payload)   # 模拟 C 层告警
    finally:
        os.dup2(real, 2)
        os.close(real)
        os.close(w)
        got = os.read(r, 4096)
        os.close(r)
    assert got == b"", f"fd 2 输出未被静默: {got!r}"
    print("QUIET X11 FD2 TEST PASS")


def test_document_identity():
    """从放映窗口标题识别"是哪一份 PPT"：翻页/格式变化不能当成换文件。"""
    # 带扩展名的文件名：最可靠的信号
    k, c = parse_document("语文课件.pptx - WPS 演示")
    assert (k, c) == ("语文课件.pptx", True), (k, c)
    k, c = parse_document("幻灯片放映 - 数学复习.pptx")
    assert (k, c) == ("数学复习.pptx", True), (k, c)
    # 页码会变 —— 但文件名不变，因此身份必须稳定（这是最关键的一条）
    assert document_key("第 3 页 - 语文课件.pptx") == "语文课件.pptx"
    assert document_key("第 4 页 - 语文课件.pptx") == "语文课件.pptx"
    assert (document_key("3 / 12 - 语文课件.pptx")
            == document_key("4 / 12 - 语文课件.pptx"))
    # "未保存"星号不影响身份
    assert document_key("语文课件.pptx *") == "语文课件.pptx"
    # 编辑器加的状态前缀（"只读"）要剥掉，否则按文件名配的时长会匹配不上
    assert document_key("只读 - 正文.pptx - WPS 演示") == "正文.pptx"
    assert document_key("只读模式 - 正文.pptx") == "正文.pptx"
    assert document_key("只读 - 正文 - WPS 演示") == "正文"
    # 但真的叫"只读"的文件名不能被切坏（没有"前缀 + 分隔符"的形式就不动它）
    assert document_key("只读.pptx") == "只读.pptx"
    assert document_key("正文 - 副本.pptx") == "正文 - 副本.pptx"
    # 无扩展名：退化用清理后的标题（弱身份），仍能区分不同文件
    assert document_key("语文课件 - WPS 演示") == "语文课件"
    assert parse_document("语文课件")[1] is False
    # 通用编辑器名/纯页码不构成身份（避免误判成"换了文件"）
    assert document_key("WPS 演示") is None
    assert document_key("演示文稿1") is None
    assert document_key("第 3 页") is None
    assert document_key("") is None and document_key(None) is None
    # 同一份文件的两种写法视为同一份（不会误判）
    assert document_stem("语文课件") == document_stem("语文课件.PPTX")
    assert document_stem("A B") == document_stem("ab")
    # ---- 文件名里的括号必须原样保留（（副本）/ [1] / 【复习】…）----
    # 根因：标题切分曾把 ()（）[]【】{}《》 也算成"前缀分隔符"，于是
    # "1简单的见（副本）.pptx" 只切出 ".pptx" -> 退化成弱身份 -> 编辑态认不出来，
    # 「加入当前打开的 PPT」因此读不到它（用户实际踩到过）。
    # 现在只按"文件名里出现不了"的字符切分，括号一律保留。
    assert document_key(
        "wps presentation slide show [1简单的见（副本）.pptx]") == "1简单的见（副本）.pptx"
    assert parse_document(
        "wps presentation slide show [1简单的见（副本）.pptx]")[1] is True
    assert document_key("1简单的见（副本）.pptx - WPS 演示") == "1简单的见（副本）.pptx"
    assert document_key("[1简单的见（副本）.pptx]") == "1简单的见（副本）.pptx"
    assert document_key("正文（副本）.pptx") == "正文（副本）.pptx"
    assert document_key("复习(1).pptx") == "复习(1).pptx"
    assert document_key("【复习】课件.pptx") == "【复习】课件.pptx"      # 配对的括号不动它
    assert document_key("语文课件.pptx - wps presentation slide show") \
        == "语文课件.pptx"
    # 英文版 WPS 的"只有应用名"的标题不能当身份（否则时长会被带跑偏）
    assert document_key("wps presentation slide show") is None
    assert document_key("wps presentation slide show - ") is None
    # ---- 编辑态（非全屏）只采纳"带演示扩展名的强识别" ----
    # 理由：非全屏时活动窗口可能是 WPS 文字/表格，标题里的弱身份是噪声
    assert usable_document("语文课件.pptx", True, False) == "语文课件.pptx"
    assert usable_document("语文课件", False, True) == "语文课件"      # 放映中弱身份也认
    assert usable_document("语文课件", False, False) is None         # 编辑态丢弃弱身份
    assert usable_document(None, False, True) is None
    assert usable_document("", True, True) is None
    # ---- 两个标题属性里挑最优 ----
    # WPS 常把 _NET_WM_NAME 设成通用名，真文件名在 WM_NAME 里 -> 必须挑带文件名的那个
    assert pick_title(["WPS 演示", "语文课件.pptx - WPS 演示"]) == "语文课件.pptx - WPS 演示"
    assert pick_title(["语文课件.pptx - WPS 演示", "WPS 演示"]) == "语文课件.pptx - WPS 演示"
    assert pick_title(["WPS 演示", "语文课件 - WPS 演示"]) == "语文课件 - WPS 演示"
    assert pick_title(["WPS 演示", ""]) == "WPS 演示"                # 都没有强身份时取最长
    assert pick_title(["", None, "  "]) == ""
    assert pick_title([]) == "" and pick_title(None) == ""
    print("DOCUMENT IDENTITY TEST PASS")


def test_fullscreen_reset_rule():
    """默认规则：退出全屏就复位、进入全屏就重新计时。

    规则只看**全屏状态的跳变**，不再比较"是不是同一份 PPT"。
    最容易写错的是"每轮轮询都清零"——那会让计时永远停在 0，所以这里专门断言
    "状态没变 -> none"。
    """
    # 进入全屏：无论上一场是什么状态，都清零重来
    assert fullscreen_action("idle", False, True) == ACTION_RESET_START
    assert fullscreen_action("paused", False, True) == ACTION_RESET_START
    assert fullscreen_action("running", False, True) == ACTION_RESET_START
    assert fullscreen_action("overtime", False, True) == ACTION_RESET_START
    # 退出全屏：复位（清零）
    assert fullscreen_action("running", True, False) == ACTION_RESET
    assert fullscreen_action("overtime", True, False) == ACTION_RESET
    assert fullscreen_action("paused", True, False) == ACTION_RESET
    # 全屏状态没变 -> 什么都不做（否则 800ms 一次的轮询会把计时反复清零）
    assert fullscreen_action("running", True, True) == "none"
    assert fullscreen_action("idle", False, False) == "none"
    assert fullscreen_action("paused", False, False) == "none"
    # 首次探测：程序启动时正好在放映 -> 直接开始（不清零，反正一开始就是 0）
    assert fullscreen_action("idle", None, True) == ACTION_START
    assert fullscreen_action("idle", None, False) == "none"
    print("FULLSCREEN RESET RULE TEST PASS")


def test_ppt_name_from_path():
    """用户直接添加 PPT：无论选文件、拖文件还是粘贴路径，入库都只留文件名。

    这一步一旦漏掉，配置里会存进整条路径，而放映标题里只有文件名，
    core.name_stem 又会把路径分隔符一起吞掉 -> 配好的时长永远不生效。
    """
    f = ppt_name_from_path
    # 各种路径写法都只留最后一段文件名
    assert f("/home/u/课件/语文课件.pptx") == "语文课件.pptx"
    assert f("D:\\课件\\语文课件.pptx") == "语文课件.pptx"
    assert f("file:///home/u/课件/语文课件.pptx") == "语文课件.pptx"
    assert f('"/home/u/课件/语文课件.pptx"') == "语文课件.pptx"   # 粘贴自带引号
    assert f("  /home/u/课件/语文课件.pptx  ") == "语文课件.pptx"
    assert f("语文课件.pptx") == "语文课件.pptx"                  # 本来就是文件名
    assert f("语文课件") == "语文课件"                            # 无扩展名也留着
    assert f("") == "" and f(None) == "" and f(123) == "123"
    assert PRESENTATION_FILTER.startswith("演示文稿")
    assert "*.pptx" in PRESENTATION_FILTER and "*.ppt" in PRESENTATION_FILTER
    # 端到端：按"选文件"的方式存下来的条目，必须能被放映标题匹配上
    entry = {"name": f("/home/u/课件/语文课件.pptx"), "target_min": 45}
    key, _conf = parse_document("语文课件.pptx - WPS 演示")
    assert match_ppt_target([entry], key) == 45
    # 反例：若没做这一步（原样存路径），匹配必然落空 —— 说明这步是必要的
    bad = {"name": "/home/u/课件/语文课件.pptx", "target_min": 45}
    assert match_ppt_target([bad], key) is None
    print("PPT NAME FROM PATH TEST PASS")


def test_ppt_target_match():
    """按 PPT 文件名设置时长：**只认精确匹配**（归一化后完全相等）。

    曾经还做过"包含匹配"，结果配了「简单.pptx」会让没配过的「1简单.pptx」也用它的时长
    （用户实际反馈的 bug），所以现在名字不同就是不同文件，互不影响。
    """
    entries = [
        {"name": "语文课件.pptx", "target_min": 45},
        {"name": "数学复习", "target_min": 30},
        {"name": "语文", "target_min": 20},
    ]
    # 精确匹配（扩展名可省、大小写/空格无关）
    assert match_ppt_target(entries, "语文课件.pptx") == 45
    assert match_ppt_target(entries, "语文课件") == 45
    assert match_ppt_target(entries, "  语文 课件.PPTX ") == 45
    assert match_ppt_target(entries, "数学复习.pptx") == 30
    # ⚠️ 只认精确匹配：名字不同的文件**绝不能**互相顶替（用户实际踩过的坑）
    #    配了「简单.pptx」= 2 分钟，没配过的「1简单.pptx」必须是默认时长
    simple = [{"name": "简单.pptx", "target_min": 2}]
    assert match_ppt_target(simple, "简单.pptx") == 2
    assert match_ppt_target(simple, "简单") == 2          # 扩展名可省
    assert match_ppt_target(simple, "1简单.pptx") is None, "1简单.pptx 不该命中「简单」"
    assert match_ppt_target(simple, "简单的见.pptx") is None
    assert match_ppt_target(simple, "简单2.pptx") is None
    assert match_ppt_target(simple, "很简单的.pptx") is None
    # 同理：配「语文」不等于配「语文复习」，配「语文复习」也不等于配「语文」
    assert match_ppt_target([{"name": "语文", "target_min": 20}],
                            "语文复习.pptx") is None
    assert match_ppt_target([{"name": "语文复习", "target_min": 33}],
                            "语文.pptx") is None
    # 没配过的文件 -> None（引擎据此回到全局默认时长）
    assert match_ppt_target(entries, "英语课件.pptx") is None
    assert match_ppt_target(entries, "") is None
    assert match_ppt_target(entries, None) is None
    assert match_ppt_target([], "语文课件.pptx") is None
    assert match_ppt_target(None, "语文课件.pptx") is None
    # 坏数据不能炸：缺字段 / 非法分钟 / 非列表
    assert match_ppt_target([{"name": "x"}, {"target_min": 10}, "bad",
                             {"name": "语文课件.pptx", "target_min": "45"}],
                            "语文课件.pptx") == 45
    assert match_ppt_target({"语文课件": 12}, "语文课件.pptx") == 12
    assert match_ppt_target("不是列表", "语文课件.pptx") is None
    # 分钟数收敛到合法区间
    # 0 是**合法值**，含义是"这份不计时"（见 config.NO_TIMER_MIN）；
    # 负数、非数字、bool 仍然非法，0.9 这种会被截断成 0 的小数也仍然非法
    # （否则"小数点写错"就变成"不计时"这个静默的行为跳变）。
    assert normalize_target_min(0) == NO_TIMER_MIN
    assert normalize_target_min("0") == NO_TIMER_MIN
    assert normalize_target_min(0.0) == NO_TIMER_MIN
    assert normalize_target_min(-3) is None
    assert normalize_target_min(-0.5) is None
    assert normalize_target_min(0.9) is None
    assert normalize_target_min("abc") is None
    assert normalize_target_min(True) is None
    assert normalize_target_min(None) is None
    assert normalize_target_min(45.6) == 45
    assert normalize_target_min(9999) == TARGET_MIN_MAX
    assert normalize_target_min(1) == TARGET_MIN_MIN
    # 「不计时」不能在各处被判成"没配"（0 在 Python 里是假值，写 `if m:` 就会漏）
    no_timer = [{"name": "课间休息.pptx", "target_min": 0},
                {"name": "语文课件.pptx", "target_min": 45}]
    assert list(iter_ppt_targets(no_timer)) == [("课间休息.pptx", 0),
                                                ("语文课件.pptx", 45)]
    assert match_ppt_target(no_timer, "课间休息.pptx") == 0
    assert match_ppt_target(no_timer, "课间休息.PPTX") == 0      # 归一化后同名
    assert match_ppt_target_detail(no_timer, "课间休息.pptx") == (0, "课间休息.pptx")
    assert ppt_no_timer(no_timer, "课间休息.pptx") is True
    assert ppt_no_timer(no_timer, "语文课件.pptx") is False
    assert ppt_no_timer(no_timer, "没配过.pptx") is False
    assert ppt_no_timer([], "课间休息.pptx") is False
    # 整理/去重时 0 的条目也要留住（曾经会被当成"空值"丢掉）
    assert clean_ppt_targets(no_timer) == no_timer
    assert clean_ppt_targets([{"name": "课间休息", "target_min": 0},
                              {"name": "课间休息.pptx", "target_min": 0}]) \
        == [{"name": "课间休息.pptx", "target_min": 0}]
    # 整理：同名去重（后配覆盖先配，保留后配的写法）、丢空行、按名字归一化
    cleaned = clean_ppt_targets([{"name": "语文课件.pptx", "target_min": 45},
                                 {"name": "", "target_min": 9},
                                 {"name": "语文 课件", "target_min": 50},
                                 {"name": "数学", "target_min": ""}])
    assert cleaned == [{"name": "语文 课件", "target_min": 50}], cleaned
    assert clean_ppt_targets(None) == []
    # 名字归一化：扩展名/大小写/空白与分隔符都不影响比较
    assert name_stem("语文课件.pptx") == name_stem("语文 课件.PPTX") == "语文课件"
    assert name_stem("A-B_C.pptx") == "abc"
    assert name_stem(None) == "" and name_stem("") == ""
    # 带括号的文件名：括号原样参与比较（（副本）不是分隔符，不会被抹掉）
    paren = [{"name": "1简单的见（副本）", "target_min": 2},
             {"name": "1简单的见", "target_min": 45}]
    assert match_ppt_target(paren, "1简单的见（副本）.pptx") == 2
    assert match_ppt_target(paren, "1简单的见.pptx") == 45
    # 端到端：从"英文版 WPS 那句放映标题"一路走到时长（曾经这里读不出名字）
    assert match_ppt_target(paren, document_key(
        "wps presentation slide show [1简单的见（副本）.pptx]")) == 2
    print("PPT TARGET MATCH TEST PASS")


def test_ppt_target_detail():
    """托盘提示用：命中哪一条也要能报出来（名字对上才用专属时长）。"""
    entries = [{"name": "简单.pptx", "target_min": 2},
               {"name": "1简单的见", "target_min": 45}]
    # 精确命中：连"命中的是哪条配置"一起返回（托盘悬停要显示它）
    assert match_ppt_target_detail(entries, "简单.pptx") == (2, "简单.pptx")
    assert match_ppt_target_detail(entries, "简单") == (2, "简单.pptx")
    assert match_ppt_target_detail(entries, "1简单的见.pptx") == (45, "1简单的见")
    # 名字对不上 -> (None, None)：调用方据此回默认时长（绝不猜）
    assert match_ppt_target_detail(entries, "1简单.pptx") == (None, None)
    assert match_ppt_target_detail(entries, "简单的见.pptx") == (None, None)
    assert match_ppt_target_detail(entries, "") == (None, None)
    assert match_ppt_target_detail(entries, None) == (None, None)
    assert match_ppt_target_detail([], "简单.pptx") == (None, None)
    assert match_ppt_target_detail(None, "简单.pptx") == (None, None)
    # 不能识别出文件名（纯页码 / 通用编辑器名）时也不命中
    assert match_ppt_target_detail(entries, "第 3 页 - WPS 演示")[0] is None
    # 与 match_ppt_target 同源：前者恒等于后者的 [0]，不会两套规则漂移
    for doc in ("简单.pptx", "1简单的见.pptx", "1简单.pptx", "", None, "语文课件"):
        assert match_ppt_target(entries, doc) == match_ppt_target_detail(entries, doc)[0]
    print("PPT TARGET DETAIL TEST PASS")


def test_preset_sounds():
    """内置提示音：文件真实存在、能被 wave 解析、下拉列表可见。"""
    presets = list_presets()
    assert len(presets) >= 6, len(presets)
    seen = set()
    for label, path in presets:
        assert label and os.path.exists(path), path
        assert path not in seen
        seen.add(path)
        with wave.open(path) as w:
            assert w.getnchannels() == 1
            assert w.getsampwidth() == 2
            assert w.getframerate() >= 8000
            assert w.getnframes() > 0
    # 至少包含"叮 / 警报"这类常用音色
    names = [os.path.basename(p) for _l, p in presets]
    assert "ding.wav" in names and "alert.wav" in names
    # 16 秒温和结束音：文件在、时长真的是 16 秒、而且比其它提示音轻（不刺耳）
    assert "ending.wav" in names
    ending = [p for _l, p in presets if os.path.basename(p) == "ending.wav"][0]
    with wave.open(ending) as w:
        nf, fr = w.getnframes(), w.getframerate()
        vals = struct.unpack("<%dh" % nf, w.readframes(nf))
    assert abs(nf / float(fr) - 16.0) < 0.05, nf / float(fr)     # 正好 16 秒
    peak = max(abs(v) for v in vals) / 32767.0
    assert peak < 0.62, "结束音应比其它提示音轻，当前峰值 %r" % peak
    # 结尾必须是淡出的（末尾 20ms 已经基本归零），否则收尾会有"咔"的一声
    assert max(abs(v) for v in vals[-882:]) < 200, "结束音结尾没有淡出"
    # 起音也必须是柔和的（前 10ms 幅度很小，不是"啪"的一下）
    assert max(abs(v) for v in vals[:441]) / 32767.0 < 0.2, "结束音起音太硬"
    # 路径 -> 预设名 的还原（设置面板按配置回显时用）
    ding = [p for _l, p in presets if os.path.basename(p) == "ding.wav"][0]
    assert preset_name_of(ding) == "ding.wav"
    assert preset_name_of("/tmp/not_a_preset.wav") is None
    assert preset_name_of("") is None
    assert os.path.isdir(presets_dir())
    print("PRESET SOUNDS TEST PASS: %d 个内置提示音" % len(presets))


class _FakeEffect:
    """假的 QSoundEffect：只需 stop() / isPlaying() 就能验证"只响一个"。"""

    def __init__(self):
        self.playing = True
        self.stops = 0

    def stop(self):
        self.stops += 1
        self.playing = False

    def isPlaying(self):
        return self.playing


class _FakeProc:
    """假的外部播放器进程（回退路径）。"""

    def __init__(self):
        self.alive = True
        self.terminated = 0

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.terminated += 1
        self.alive = False

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.alive = False


def test_sound_single_player():
    """提示音**单路播放**：同一时刻只响一个（用户反馈"几个音乐同时响"的 bug）。

    原实现每次播放都新建播放器且不留停止句柄，于是"选了个长提示音、听了一点又点
    试听/换下一个"会几个声音叠在一起（16 秒结束音最明显），点「保存」后还在响。
    这里用假播放器验证 SoundPlayer 的独占语义：播新的先停旧的、stop() 立即静音、
    播放失败不打断正在响的声音、系统播放器回退路径同样只留一个。
    """
    import ppt_timer.sound as snd
    a = os.path.join(presets_dir(), "ding.wav")
    b = os.path.join(presets_dir(), "ending.wav")
    assert os.path.exists(a) and os.path.exists(b)

    made = []

    def qt_play(path):
        fx = _FakeEffect()
        made.append(fx)
        return fx

    sp = SoundPlayer(qt_play, lambda path: None)
    assert sp.play(a) is True
    assert len(made) == 1 and sp.is_playing()
    # 播第二个 -> 第一个必须被停掉（这正是"叠在一起"的根因）
    assert sp.play(b) is True
    assert len(made) == 2
    assert made[0].stops == 1 and not made[0].playing
    assert made[1].playing and sp.is_playing()
    # stop() 立即静音，且幂等
    sp.stop()
    assert made[1].stops == 1 and sp.is_playing() is False
    sp.stop()
    # 空路径 / 不存在的文件：不播，而且**不会**打断正在响的声音
    assert sp.play("") is False
    assert sp.play("/tmp/ppt_timer_not_exist_9f3a.wav") is False
    assert sp.play(a) is True
    assert sp.play("") is False
    assert sp.is_playing() is True, "播放失败不该把正在响的声音停掉"

    # 回退到系统播放器时同样只留一个（终止上一个进程）
    procs = []

    def sys_play(path):
        p = _FakeProc()
        procs.append(p)
        return p

    sp2 = SoundPlayer(lambda path: None, sys_play)
    assert sp2.play(a) is True and sp2.is_playing()
    assert sp2.play(b) is True
    assert procs[0].terminated >= 1 and procs[0].alive is False
    assert procs[1].alive is True and sp2.is_playing()
    sp2.stop()
    assert procs[1].terminated >= 1 and sp2.is_playing() is False
    # 一个播放器都没有时：返回 False（调用方据此回退内置蜂鸣）
    sp3 = SoundPlayer(lambda path: None, lambda path: None)
    assert sp3.play(a) is False

    # 模块级 API 都走同一个播放器：设置里的"试听"与运行时提示音也不会叠音
    assert isinstance(snd.PLAYER, SoundPlayer)
    snd.stop_sound()
    assert snd.is_playing() is False
    assert snd.play_file("") is False
    snd.stop_sound()
    print("SOUND SINGLE PLAYER TEST PASS")


def test_panel_sound_stop_and_no_verify():
    """源码级校验（本机无 Qt）：

    ① 用户要求：**删除「核对当前 PPT」**（按钮 + 高亮 + 核对逻辑都不留）；
    ② 保存、取消/关窗口都会立即停掉正在播放的提示音（用户要求）。
    """
    root = Path(__file__).resolve().parent.parent
    src = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")
    snd = (root / "ppt_timer" / "sound.py").read_text(encoding="utf-8")

    # ① 核对功能已彻底删除
    assert "核对" not in src, "「核对当前 PPT」的文案应已删除"
    for gone in ("_verify_rows", "_highlight_row", "_clear_row_marks",
                 "match_ppt_target_detail", "BackgroundRole"):
        assert gone not in src, "核对功能残留：%s" % gone
    assert re.search(r"\bdef _current_doc\b", src), "识别到的名字仍要能显示出来"
    # 加入当前打开的 PPT 仍可用（只是不再高亮核对）
    assert re.search(r"\bdef _add_current_doc\b", src)
    # ② 保存/取消即停
    # ⚠️ 锚点必须写到 `def _save(self)` 这么多字：只写 "def _save" 会被任何
    #    `def _save_xxx` 抢先命中（实测：新加的 `_save_qr` 排在前面，于是这里
    #    切到的是它的函数体 —— 断言在检查**另一个函数**，既可能假红也可能假绿）。
    save_body = src.split("def _save(self)", 1)[1].split("\n    def ", 1)[0]
    assert "_stop_audition()" in save_body, "点保存必须立即停掉试听中的提示音"
    reject_body = src.split("def reject", 1)[1].split("\n    def ", 1)[0]
    assert "_stop_audition()" in reject_body, "取消/关窗口也必须立即停掉"
    assert re.search(r"def _stop_audition", src)
    # ③ 单路播放：play() 内部必须先 stop()
    play_body = snd.split("def play(self, path)", 1)[1].split("\n    def ", 1)[0]
    assert "self.stop()" in play_body, "播新的之前必须先停旧的"
    assert re.search(r"def stop\(self\)", snd)
    assert "PLAYER = SoundPlayer()" in snd, "全程序必须共用同一个播放器"
    print("PANEL SOUND STOP / NO VERIFY TEST PASS")


def _pack_tmpdir(prefix):
    """打包测试的临时目录。

    ⚠️ 绝不能落到默认的 /tmp：那常常是 10MB 的 tmpfs，而 AppImage 的 AppDir
    光 Python 标准库就 100MB+，会以 "No space left on device" 失败。
    统一放项目盘的 build/test-tmp 下（跑完就删）。
    """
    root = Path(__file__).resolve().parent.parent
    base = root / "build" / "test-tmp"
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(base)))


def _pack_cleanup(path):
    """删掉打包测试的临时目录。

    ⚠️ 删不掉不能算测试失败：受限环境会拦批量删除（本沙箱就是），
    真机上也可能遇到权限/占用问题 —— 清理失败只提示，不影响结论。
    """
    try:
        shutil.rmtree(str(path), ignore_errors=True)
    except Exception:
        pass
    if os.path.exists(str(path)):
        print("  （提示：临时目录没删干净，可手动删除 %s）" % path)


def _isolate_home():
    """把 HOME 指到临时目录，返回 (旧值, 临时目录)。用完调 _restore_home 还原。

    ⚠️ **建 TimerWindow 之前必须先隔离**，否则会写脏用户的真实配置：
    `Config()` 在 __init__ 里就按 `Path.home()/.config/ppt_timer/config.json` 读盘，
    而 `engine.pause()` / `engine.reset()` 会调 `config.add_session()` ——
    这个方法是**立即落盘**的（不受设置面板那套"保存才落盘"的保护）。
    于是每跑一次单测就往用户真实配置里塞几条假场次记录：本机实测被塞满 50 条上限
    （`add_session` 只留最近 50 条），把真实使用记录全挤掉了。

    只改 `w.config.path` 不够 —— 那只能防"之后写盘"，窗口创建时读的还是用户那份，
    并且 `config.set()` 之类仍会往内存里的用户数据上叠。
    """
    tmp = tempfile.mkdtemp(prefix="ppt-timer-home-")
    old = os.environ.get("HOME")
    os.environ["HOME"] = tmp
    return old, tmp


def _restore_home(old, tmp=None):
    if old is None:
        os.environ.pop("HOME", None)
    else:
        os.environ["HOME"] = old
    if tmp:
        shutil.rmtree(str(tmp), ignore_errors=True)


_APP = None


def _qapp():
    """整个测试进程**共用一个** QApplication，而且永远不销毁。

    ⚠️ 别改回「每个用例各自 `QApplication.instance() or QApplication([])` + 结尾
    `del app`」：那样 `del` 之后下一个用例会**再新建**一个 QApplication。
    一个进程里反复重建它，Qt 就不再读平台主题，应用字体退化成回退字体 —— 实测
    同一份代码，「目标时长（默认）」的文字宽度量到过 136px（正常）和 104px（退化），
    下拉框自然高量到过 33 / 40 / 27，于是所有按真实字体/几何做的断言
    都随"前面跑过哪些用例"乱抖。共用一个实例后这些度量才是稳的。
    """
    global _APP
    if _APP is None:
        from PyQt5.QtWidgets import QApplication
        _APP = QApplication.instance() or QApplication([])
    return _APP


def test_portable_pack():
    """便携版打包：文件名带 cp320f-arm、解压即可运行、.sh 权限位正确。

    真的调一次打包脚本（输出到临时目录），再把 tar.gz / zip 读回来检查 ——
    "用户拿到的那个包到底对不对"只有这样才能验证。
    """
    root = Path(__file__).resolve().parent.parent
    script = root / "tools" / "make_portable.py"
    assert script.exists(), "缺少打包脚本 tools/make_portable.py"
    # 平台标记只有一处定义（tools/pack_common.py，三个打包脚本共用）——
    # 以前各写一份，改架构时会漏掉其中一个，几个产物的名字就不一致了。
    common = (root / "tools" / "pack_common.py").read_text(encoding="utf-8")
    assert 'PLATFORM_TAG = "cp320f-arm"' in common, \
        "平台标记必须是 cp320f-arm（要出现在文件名里），且只在 pack_common 里定义一次"
    src = script.read_text(encoding="utf-8")
    assert "PLATFORM_TAG" in src, "打包脚本要用 pack_common 里的平台标记"

    # 随包文件：缺一个，用户在新电脑上就会卡住
    port = root / "tools" / "portable"
    for name in ("run.sh", "selftest.sh", "install-menu.sh",
                 "启动PPT计时器.sh", "自检.sh", "安装到开始菜单.sh",
                 "使用说明.txt", "ppt-timer.svg"):
        assert (port / name).exists(), "缺少便携版随包文件 %s" % name
    launcher = (port / "run.sh").read_text(encoding="utf-8")
    assert "-m ppt_timer" in launcher, "启动脚本要能直接拉起程序"
    assert "python3-pyqt5" in launcher, "启动脚本要能提示装依赖"
    assert "--smoke" in (port / "selftest.sh").read_text(encoding="utf-8"), "自检脚本要跑冒烟测试"
    # 中文名入口只做转发：主脚本一律用 ASCII 名 —— 中文文件名在个别解压工具下
    # 会乱码或丢可执行位（本机 unzip 在 C locale 下就把"PPT计时器…"解成了"PPT"）
    for cn, en in (("启动PPT计时器.sh", "run.sh"), ("自检.sh", "selftest.sh"),
                   ("安装到开始菜单.sh", "install-menu.sh")):
        body = (port / cn).read_text(encoding="utf-8")
        assert en in body and "exec" in body, "%s 应转发到 %s" % (cn, en)
    menu = (port / "install-menu.sh").read_text(encoding="utf-8")
    assert 'Exec="$HERE/run.sh"' in menu, "菜单项应指向 ASCII 名的 run.sh"

    # 无托盘支持（offscreen 下建托盘会段错误，冒烟自检靠它才能跑通）
    win = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")
    assert re.search(r"def __init__\(self, with_tray=True\)", win), "TimerWindow 要能关掉托盘"
    assert "self.tray = None" in win
    main_src = (root / "ppt_timer" / "__main__.py").read_text(encoding="utf-8")
    assert "--no-tray" in main_src and "offscreen" in main_src
    assert "TimerWindow(with_tray=with_tray)" in main_src, "入口要按平台决定是否建托盘"
    assert 'os.environ["QT_QPA_PLATFORM"] = "offscreen"' in main_src, \
        "--smoke 必须强制 offscreen（UOS 环境预设 QT_QPA_PLATFORM=xcb，setdefault 会被挡掉）"

    # 真打一次包，检查产出
    tmp = _pack_tmpdir("ppt_timer_pack_")
    name = "PPT计时器-%s-cp320f-arm" % ppt_timer.VERSION
    try:
        r = subprocess.run([sys.executable, str(script), "--out", str(tmp)],
                           cwd=str(root), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT)
        out = r.stdout.decode("utf-8", "replace")
        assert r.returncode == 0, "打包失败：\n%s" % out

        pkg = Path(tmp) / name
        assert pkg.is_dir(), "没产出便携目录 %s\n%s" % (name, out)
        assert (pkg / "ppt_timer" / "core.py").exists(), "少了程序源码"
        assert (pkg / "ppt_timer" / "sounds" / "ending.wav").exists(), "提示音必须打进包"
        # 用权限位判断（root 下 os.access 不可靠，root 几乎什么都能执行）
        for sh in ("run.sh", "selftest.sh", "install-menu.sh", "启动PPT计时器.sh"):
            assert (pkg / sh).exists(), "包里缺 %s" % sh
            assert (pkg / sh).stat().st_mode & 0o111, "%s 要可执行" % sh
        txt = (pkg / "使用说明.txt").read_text(encoding="utf-8")
        assert ppt_timer.VERSION in txt, "使用说明里没填版本号"
        assert "__VERSION__" not in txt and "__PLATFORM__" not in txt, "占位符没替换干净"
        assert not list(pkg.rglob("__pycache__")), "不该把 __pycache__ 打进包"
        assert not (pkg / ".workbuddy").exists(), "不该把 .workbuddy 打进包"

        tgz = Path(tmp) / (name + ".tar.gz")
        zp = Path(tmp) / (name + ".zip")
        assert tgz.exists() and zp.exists(), "tar.gz 与 zip 都要产出"
        with tarfile.open(str(tgz)) as tf:
            members = [m for m in tf.getmembers() if m.name.endswith("/run.sh")]
            modes = [m.mode for m in members]
        assert modes, "tar.gz 里找不到 run.sh"
        assert all(m & 0o111 for m in modes), "tar.gz 丢了可执行位"
        # 不能把打包机的 uid/gid 带出去：用户机器上没这个 uid 时，
        # 解压会刷 "Cannot change ownership to uid 1000"，还会让 tar 返回非 0
        assert members[0].uid == 0 and members[0].gid == 0 and not members[0].uname, \
            "tar 成员要清掉 uid/gid/属主名（否则别的机器解压报错）"
        with zipfile.ZipFile(str(zp)) as zf:
            perm = [i for i in zf.infolist() if i.filename.endswith("/run.sh")]
        assert perm, "zip 里找不到 run.sh"
        assert perm[0].external_attr >> 16 & 0o111, \
            "zip 里的 .sh 没有可执行位（解压后双击跑不了）"
        assert perm[0].flag_bits & 0x800, "中文文件名要带 UTF-8 标志，否则解压乱码"
        sums = (Path(tmp) / "SHA256SUMS.txt").read_text(encoding="utf-8")
        assert (name + ".tar.gz") in sums and (name + ".zip") in sums, "缺校验值"
    finally:
        _pack_cleanup(tmp)
    print("PORTABLE PACK TEST PASS（%s 的 tar.gz/zip 已产出且可直接解压运行）" % name)


def test_appimage_pack():
    """AppImage 打包：单文件自带 Python + PyQt5，目标机什么都不用装。

    分两层验：
      ① 静态检查 —— 打包脚本 / AppRun / .desktop / 说明模板是否齐全，
         以及**踩过的坑**是否已经写死在代码里（少 sip、放错 site-packages…）；
      ② 真组装一次 AppDir —— 不调 appimagetool（那要联网下载），
         但把"包里到底有没有 Python、PyQt5、sip、Xlib、Qt 平台插件"全查一遍。
    """
    root = Path(__file__).resolve().parent.parent
    script = root / "tools" / "make_appimage.py"
    assert script.exists(), "缺少 AppImage 打包脚本 tools/make_appimage.py"
    src = script.read_text(encoding="utf-8")

    # ① EXTRA_MODULES：sip 是 PyQt5 二进制扩展的依赖。少带它，import PyQt5.QtCore
    #    直接 ModuleNotFoundError: No module named 'sip'，整个 AppImage 起不来。
    m = re.search(r"^EXTRA_MODULES\s*=\s*\(([^)]*)\)", src, re.M)
    assert m, "找不到 EXTRA_MODULES 定义"
    mods = re.findall(r'"([^"]+)"', m.group(1))
    for need in ("Xlib", "six", "sip"):
        assert need in mods, "EXTRA_MODULES 少了 %s（打成 AppImage 会起不来）" % need
    # 包要按 __path__ 取目录：Xlib.__file__ 指向包里的 __init__.py，
    # 当成单文件拷的话整个包会变成一个孤零零的 __init__.py
    assert "__path__" in src, "包目录必须用 __path__ 取，否则只会拷到一个 __init__.py"
    assert "_module_present" in src, "拷完要有「到底进没进去」的自检"

    # ② 第三方库必须落进 dist-packages：Debian/UOS 的 python 不认 site-packages
    assert '"python3", "dist-packages"' in src, "第三方库必须打进 dist-packages"
    # ③ 不再 import PyQt5.QtSvg（本机没装 python3-pyqt5.qtsvg，渲染 svg 会 ImportError）
    assert not re.search(r"(from|import)\s+PyQt5\.QtSvg", src), \
        "图标不该再依赖 PyQt5.QtSvg（很多机器没装这个子模块）"
    # ④ 成品必须给可执行位（用户要双击运行）
    assert "os.chmod(out_path, 0o755)" in src, "打出来的 .AppImage 要 chmod 755"

    # 模板齐全
    ai = root / "tools" / "appimage"
    for name in ("AppRun", "ppt-timer.desktop", "使用说明.txt"):
        assert (ai / name).exists(), "缺少 AppImage 模板 tools/appimage/%s" % name
    apprun = (ai / "AppRun").read_text(encoding="utf-8")
    for token in ("PYTHONHOME", "dist-packages", "QT_PLUGIN_PATH", "-m ppt_timer"):
        assert token in apprun, "AppRun 少了 %s" % token
    assert "python__PYVER__" in apprun, "AppRun 的解释器名要留占位符，打包时替换"
    # 只允许出现 QT_QPA_PLATFORM_PLUGIN_PATH（插件路径）；不允许直接改 QT_QPA_PLATFORM
    # ——那是用户桌面环境的事，--smoke 由程序自己强制 offscreen
    assert not re.search(r"QT_QPA_PLATFORM\s*=", apprun), \
        "AppRun 不该硬改 QT_QPA_PLATFORM（--smoke 由程序自己强制 offscreen）"
    desktop = (ai / "ppt-timer.desktop").read_text(encoding="utf-8")
    assert "Exec=AppRun" in desktop and "Icon=ppt-timer" in desktop
    assert "__VERSION__" in desktop, "desktop 里版本号要留占位符"

    # ⑤ 图标：纯标准库画的，不依赖任何东西
    sys.path.insert(0, str(root / "tools"))
    try:
        import make_appimage as mai
    finally:
        sys.path.pop(0)

    def _px(raw, size, x, y):
        off = y * (1 + size * 4) + 1 + x * 4
        return tuple(raw[off:off + 4])

    raw = mai._icon_pixels(size=32, ss=2)
    assert len(raw) == 32 * (1 + 32 * 4), "像素缓冲区行长不对（PNG 会解不开）"
    assert _px(raw, 32, 0, 0)[3] == 0, "圆角外的像素应当透明"
    assert _px(raw, 32, 16, 16)[3] == 255, "中心像素应当不透明"
    assert any(_px(raw, 32, x, y)[:3] == (255, 255, 255)
               for y in range(6, 11) for x in range(11, 21)), "没画出白色的钟面"
    assert mai.PLATFORM_TAG == "cp320f-arm", "平台标记必须是 cp320f-arm"

    # ⑥ 真组装一次 AppDir —— 用的是当前解释器；它没有 PyQt5 就跳过（CI 环境常见）
    info = mai.probe_python(sys.executable)
    if not info.get("pyqt5"):
        print("APPIMAGE PACK TEST PASS（静态检查通过；%s 没装 PyQt5，跳过 AppDir 组装）"
              % sys.executable)
        return
    plugin_root = mai.qt_plugin_root()
    assert plugin_root, "找不到 Qt 插件目录，窗口开不出来"

    tmp = _pack_tmpdir("ppt_timer_appimg_")
    try:
        appdir = tmp / (mai.package_name() + ".AppDir")
        count, nlibs = mai.build_appdir(str(appdir), info, plugin_root,
                                        log=lambda *_a: None)
        assert count > 200, "AppDir 文件数太少（%d），组装明显不完整" % count
        assert nlibs >= 3, "自带的 Qt/ICU 库太少（%d）" % nlibs

        # 自己带的 Python 解释器
        assert (appdir / "usr" / "bin" / ("python%s" % info["version"])).is_file(), \
            "没把 Python 解释器打进包"
        assert (appdir / "usr" / ("lib" / Path("python%s" % info["version"]))).is_dir(), \
            "没把 Python 标准库打进包"

        # ★ 这两个目录名是命门
        dp = appdir / "usr" / "lib" / "python3" / "dist-packages"
        assert dp.is_dir(), "第三方库要放在 dist-packages（Debian 不认 site-packages）"
        assert (dp / "PyQt5" / "__init__.py").is_file(), "PyQt5 没进包"
        assert any(p.name.startswith("sip.") and p.name.endswith(".so")
                   for p in dp.iterdir()), "sip 扩展没进包（PyQt5 import 会失败）"
        assert (dp / "six.py").is_file(), "six 没进包（Xlib 依赖它）"
        assert (dp / "Xlib" / "__init__.py").is_file(), \
            "Xlib 没进包（WPS 全屏检测会静默失效）"
        assert (dp / "Xlib" / "display.py").is_file(), "Xlib 只拷到了一个 __init__.py"

        # Qt 平台插件（platforms 少了窗口都开不出来）
        assert (appdir / "usr" / "lib" / "qt5" / "plugins" / "platforms").is_dir(), \
            "没带 Qt platforms 插件"
        assert list((appdir / "usr" / "lib" / "qt5" / "plugins" / "platforms")
                    .glob("*xcb*")), "缺 xcb 平台插件（桌面上根本开不出窗口）"

        # 程序源码 + 入口 + 图标 + desktop
        assert (appdir / "usr" / "share" / "ppt-timer" / "ppt_timer" / "core.py").is_file()
        apprun_out = (appdir / "AppRun").read_text(encoding="utf-8")
        assert "__PYVER__" not in apprun_out, "AppRun 的 __PYVER__ 占位符没替换"
        assert ("python%s" % info["version"]) in apprun_out
        assert (appdir / "AppRun").stat().st_mode & 0o111, "AppRun 要可执行"
        dsk = (appdir / "ppt-timer.desktop").read_text(encoding="utf-8")
        assert ppt_timer.VERSION in dsk, "desktop 里的版本号没替换"
        png = (appdir / "ppt-timer.png").read_bytes()
        assert png[:8] == b"\x89PNG\r\n\x1a\n", "图标不是合法 PNG"
        assert int.from_bytes(png[16:20], "big") == 256, "图标应当是 256px"

        # Qt 的**中文翻译**必须打进包（v1.12.0 新增）：Qt 的翻译目录是编译期写死的
        # 系统路径（实测 /usr/share/qt5/translations），目标机没装 qttranslations5-l10n
        # 时，选文件框/取色板这些标准对话框会变成英文 —— 自带一份并优先加载。
        tr = appdir / "usr" / "share" / "ppt-timer" / "translations"
        assert (tr / "qt_zh_CN.qm").is_file(), "AppImage 没自带 Qt 中文翻译（标准对话框会是英文）"
        assert (tr / "qtbase_zh_CN.qm").is_file(), "少了 qtbase 的中文翻译"
        assert "translations" in (appdir / "usr" / "share" / "ppt-timer"
                                  / "ppt_timer" / "qt_compat.py").read_text(encoding="utf-8"), \
            "qt_compat 要能找到包内的翻译目录"
    finally:
        _pack_cleanup(tmp)
    print("APPIMAGE PACK TEST PASS（AppDir %d 个文件，含 Python/PyQt5/sip/Xlib/Qt 插件/中文翻译）"
          % count)


def test_deb_pack():
    """deb 安装包：真打一次，验结构、control 字段、以及"能不能从包内跑起来"。

    deb 与另外两种包的定位不同 —— 它**不自带** Python/PyQt5，而是装进系统、
    用系统的 python3 + python3-pyqt5（依赖写在 control 里交给 apt）。
    所以这里要验的东西也不一样：装到哪、菜单项对不对、依赖声明全不全、
    以及最关键的"从 /opt/ppt-timer 那个位置能不能真的启动"（PYTHONPATH / 解释器）。
    """
    root = Path(__file__).resolve().parent.parent
    script = root / "tools" / "make_deb.py"
    assert script.exists(), "缺少 deb 打包脚本 tools/make_deb.py"

    # ---- 静态：模板与关键接线 ----
    assets = root / "tools" / "deb"
    for name in ("ppt-timer.desktop", "ppt-timer.sh", "copyright", "postinst",
                 "使用说明.txt"):
        assert (assets / name).exists(), "缺少 deb 模板 tools/deb/%s" % name
    dsk = (assets / "ppt-timer.desktop").read_text(encoding="utf-8")
    assert "Exec=ppt-timer" in dsk and "Icon=ppt-timer" in dsk, \
        "菜单项要指向 /usr/bin/ppt-timer 与同名图标（否则开始菜单里是缺图标的空项）"
    launcher = (assets / "ppt-timer.sh").read_text(encoding="utf-8")
    assert "/opt/ppt-timer" in launcher, "启动脚本默认要去 /opt/ppt-timer 找程序"
    assert "exec" in launcher and "-m ppt_timer" in launcher, "启动脚本要能直接拉起程序"
    # ⚠️ 解释器必须自己挑：系统包 python3-pyqt5 只装在 /usr/bin/python3 名下，
    #    用户若是开着 conda/venv，PATH 里的 python3 会 import 不到 PyQt5。
    assert "/usr/bin/python3" in launcher, \
        "启动脚本要优先用系统 /usr/bin/python3（否则 conda/venv 用户会报缺 PyQt5）"
    assert "PyQt5.QtWidgets" in launcher, "启动脚本要真试一下能不能 import PyQt5"
    assert "PPT_TIMER_PYTHON" in launcher, "要留一个显式指定解释器的后门"

    # ---- 静态：control 字段 ----
    sys.path.insert(0, str(root / "tools"))
    import make_deb                                    # noqa: E402
    import pack_common                                 # noqa: E402
    ctl = make_deb._control_text(1234, "9.9.9")
    for want in ("Package: ppt-timer", "Version: 9.9.9", "Architecture: all",
                 "Installed-Size: 1234", "Depends: python3 (>= 3.7), python3-pyqt5"):
        assert want in ctl, "control 里少了：%s\n%s" % (want, ctl)
    assert "python3-xlib" in ctl, "Recommends 里要有 python3-xlib（全屏自动计时要用）"
    # 包名只能是 Debian 规范的小写 ASCII；文件名带架构后缀
    assert make_deb.PKG == make_deb.PKG.lower() and make_deb.PKG.isascii(), \
        "deb 包名必须是小写 ASCII（大写或非 ASCII 会被 dpkg 拒绝）"
    assert make_deb.deb_name() == "ppt-timer_%s_all.deb" % ppt_timer.VERSION, \
        make_deb.deb_name()
    # 校验文件要覆盖 deb（否则 AppImage 与 deb 两个脚本互相覆盖对方的记录）
    assert "*.deb" in pack_common.DIST_PATTERNS, "SHA256SUMS 必须把 deb 也扫进去"

    # ---- 真打一次（要 dpkg-deb；没有就跳过，别把没装 dpkg-dev 的机器判成失败）----
    if not shutil.which("dpkg-deb"):
        print("DEB PACK TEST PARTIAL（本机没有 dpkg-deb，仅静态检查）")
        return
    tmp = _pack_tmpdir("ppt_timer_deb_")
    name = make_deb.deb_name()
    try:
        r = subprocess.run([sys.executable, str(script), "--out", str(tmp)],
                           cwd=str(root), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT)
        out = r.stdout.decode("utf-8", "replace")
        assert r.returncode == 0, "deb 打包或自查失败：\n%s" % out
        deb = Path(tmp) / name
        assert deb.exists(), "没产出 %s\n%s" % (name, out)
        assert "自查通过" in out, "打包脚本没跑包自查（结构 + 从包内启动）：\n%s" % out

        info = subprocess.run(["dpkg-deb", "--info", str(deb)], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT).stdout.decode("utf-8", "replace")
        assert "Package: ppt-timer" in info and "Architecture: all" in info, info
        assert "Version: %s" % ppt_timer.VERSION in info, info
        contents = subprocess.run(["dpkg-deb", "--contents", str(deb)],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT).stdout.decode("utf-8", "replace")
        for want in ("/usr/bin/ppt-timer", "/usr/share/applications/ppt-timer.desktop",
                     "/opt/ppt-timer/ppt_timer/core.py", "/opt/ppt-timer/ppt_timer/sounds/ending.wav",
                     "/usr/share/pixmaps/ppt-timer.png", "/usr/share/doc/ppt-timer/README"):
            assert want in contents, "deb 里缺 %s" % want
        # 使用说明也要跟着产出（用户拿到 deb 时旁边就有怎么用）
        doc = Path(tmp) / ("使用说明-deb-%s.txt" % make_deb.ARCH)
        assert doc.is_file(), "没产出 deb 的使用说明"
        txt = doc.read_text(encoding="utf-8")
        assert ppt_timer.VERSION in txt and "__DEBFILE__" not in txt, "说明里的占位符没替换干净"
    finally:
        _pack_cleanup(tmp)
    print("DEB PACK TEST PASS（%s 已产出：结构 / control / 从包内启动 全部通过）" % name)


def test_retime_and_blink_crash():
    """改目标时长后的状态重算 + "直达超时"不再崩溃（两个用户可踩的 bug，已修）。

    ① core.TimerCore.reevaluate：目标时长/预警值改动后必须重算预警级别与超时状态。
       改长（1 分钟 -> 10 分钟）后不能还停在预警黄/超时红并继续闪；
       改短（5 分钟 -> 1 分钟且已跑超）后必须立刻变超时（红 + 持续闪）。
    ② window._start_blink：**没经过预警阶段直达超时**时不得抛 TypeError。
       成因：超时的闪烁上限是 None（无限），而 self._blink_limit 的初值也是 None，
       老代码写 `self._blink_limit == limit and self._blink_ticks >= limit`，
       两个 None 相等就走到 `int >= None` -> TypeError。PyQt 在槽函数里遇到
       未捕获异常会直接 abort（进程消失，实测 core dumped），属于致命缺陷。
    """
    from ppt_timer.core import IDLE, RUNNING, PAUSED, OVERTIME

    core = TimerCore()
    core.set_warn(30 * 1000)

    # ---- ① 改长：超时态要退回正常 ----
    core.set_target(60 * 1000)
    core.start()
    core._accum_ms = 90 * 1000.0            # 已跑 90 秒，超过 1 分钟目标
    core.tick()
    assert core.state == "overtime" and core.warning_level == OVERTIME_L
    core.set_target(10 * 60 * 1000)         # 改长到 10 分钟
    assert core.state == RUNNING, "改长后不该还算超时，实际 %s" % core.state
    assert core.warning_level == NORMAL, "改长后应回到正常（白字），实际 %s" % core.warning_level

    # 暂停中改长 -> "恢复后要去哪"也要跟着改回 RUNNING
    core.pause()
    assert core.state == PAUSED
    core.set_target(60 * 1000)
    core._accum_ms = 90 * 1000.0
    core.tick()
    core.pause()                            # 先进入"暂停于超时"的状态
    core._accum_ms = 90 * 1000.0
    core._resume_state = OVERTIME
    core.set_target(10 * 60 * 1000)         # 改长
    core.resume()
    assert core.state == RUNNING, "暂停中改长后再继续，不该仍是超时态"

    # ---- ② 改短：立刻进入超时 ----
    core.reset()
    core.set_target(5 * 60 * 1000)
    core.start()
    core._accum_ms = 100 * 1000.0
    core.set_target(60 * 1000)
    assert core.state == "overtime", "改短到已跑时间内应立刻超时"
    assert core.warning_level == OVERTIME_L

    # 纯函数语义：None = 无限，永远算"没闪够"（这条正是崩溃的根源）
    assert blink_should_continue(None, 0) is True
    assert blink_should_continue(None, 10 ** 6) is True
    assert blink_should_continue(14, 13) is True
    assert blink_should_continue(14, 14) is False

    # ---- ③ 源码级：守住接线，别把崩溃写法写回去 ----
    root = Path(__file__).resolve().parent.parent
    win = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")
    start_blink = win.split("def _start_blink", 1)[1].split("\n    def ", 1)[0]
    # 先剥掉注释行：说明文字里会引用那段"错误写法"作为反例，不该被当成真代码
    start_blink_code = re.sub(r"^[ \t]*#.*$", "", start_blink, flags=re.M)
    assert "blink_should_continue" in start_blink_code, \
        "_start_blink 必须用 blink_should_continue 判定是否闪够（None 安全）"
    assert not re.search(r">=\s*limit\b", start_blink_code), \
        "_start_blink 里不能直接和 limit 比大小（limit 可能是 None -> TypeError 崩溃）"

    core_src = (root / "ppt_timer" / "core.py").read_text(encoding="utf-8")
    for name in ("set_target", "set_warn"):
        body = core_src.split("def %s" % name, 1)[1].split("\n    def ", 1)[0]
        assert "reevaluate" in body, "%s 必须重算预警/超时状态" % name
    eng_src = (root / "ppt_timer" / "engine.py").read_text(encoding="utf-8")
    et = eng_src.split("def set_target", 1)[1].split("\n    def ", 1)[0]
    assert "_diff_emit" in et and "_emit()" in et, \
        "engine.set_target 必须把状态/预警变化发出去（否则界面颜色不刷新）"
    assert "self._timer.stop()" in eng_src.split("def set_mode", 1)[1].split("\n    def ", 1)[0], \
        "换模式后要停掉驱动定时器（否则 idle 状态还在空转）"

    # ---- ④ 有 Qt 就真跑一遍崩溃路径 ----
    try:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtWidgets import QApplication          # noqa: F401
        _has_qt = True
    except Exception:
        _has_qt = False
    if not _has_qt:
        print("RETIME & BLINK GUARD TEST PASS（无 Qt：仅纯逻辑 + 源码级）")
        return
    app = _qapp()
    from ppt_timer.window import TimerWindow
    # ⚠️ 建窗口**之前**隔离 HOME：本测试会 pause() -> add_session() 立即落盘，
    #    不隔离就会往用户的 ~/.config/ppt_timer/config.json 里塞假场次记录。
    _home_old, _home_tmp = _isolate_home()
    w = TimerWindow(with_tray=False)
    w.engine._timer.stop()
    w.engine._poll.stop()
    eng = w.engine
    try:
        eng.set_target(60 * 1000)
        eng.start()
        eng._core._accum_ms = 90 * 1000.0
        eng._on_tick()                       # <- 老代码在这里 abort（未经过预警直达超时）
        assert eng.state == "overtime" and w._blink.isActive(), "直达超时应红着闪"
        eng.pause()
        eng.set_target(10 * 60 * 1000)       # 改长
        assert eng.warning_level == NORMAL and not w._blink.isActive(), \
            "改长后应停止闪烁、颜色回正常"
        assert abs(eng.remaining_ms - (10 * 60 - 90) * 1000) < 2000, \
            "改长后剩余时间应约 8:30，实际 %s ms" % eng.remaining_ms
        assert w.label.text() in ("08:29", "08:30"), w.label.text()
        eng.resume()
        assert eng.state == "running"
        eng._core._accum_ms = 700 * 1000.0
        eng.set_target(60 * 1000)            # 改短
        assert eng.warning_level == OVERTIME_L and w._blink.isActive(), \
            "改短到已跑时间内应立刻红着闪"
    finally:
        w.engine._timer.stop()
        w.close()
        _restore_home(_home_old, _home_tmp)
    print("RETIME & BLINK GUARD TEST PASS（含 Qt 实跑：直达超时/改长/改短）")


def test_round17_blink_session_mode():
    """1.11.0 守住三条（都是"界面上看得见"的错，其中一条是上一轮修崩溃时引入的回归）。

    ① **超时不再闪烁**（回归，最要命的一条）：预警阶段闪满 7 次会自己停下，
       停的时候 `_blink_limit`/`_blink_ticks` 都留在 14 没有复位；随后走到超时
       （limit 变成 None，无限闪）时，若只判 `blink_should_continue(14, 14)`
       就会得出"已经闪够了" -> `return` -> **超时那一下完全不闪**。
       红字静静地挂着，最重要的收尾信号丢了。判定必须同时带上 `_blink_limit == limit`
       （同一级别重复通知不重来；上限变了就必须重新起闪）。
    ② **暂停后还在闪**：超时的上限是"无限"，只有预警级别变化才会动到闪烁定时器，
       按暂停时级别仍是超时 -> 定时器继续 500ms 一翻，暂停了数字还在闪。
       暂停/复位应当停闪（暂停＝"我已经看到了，先停下说两句"），
       恢复计时时按当前级别重新起闪（超时仍然一直闪）。
    ③ **场次记录用时恒为 0**：engine.reset() 先 `core.reset()`（把累计用时清零）
       再读 `elapsed()` -> 每条场次记录都是"用时 0 秒"，分场次统计全是废数据。
       必须在清零**之前**把用时抓下来。
    """
    root = Path(__file__).resolve().parent.parent
    win_src = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")
    eng_src = (root / "ppt_timer" / "engine.py").read_text(encoding="utf-8")
    core_src = (root / "ppt_timer" / "core.py").read_text(encoding="utf-8")

    # ---- 源码级：三条接线都不许被改回去（无 Qt 也能跑）----
    sb = win_src.split("def _start_blink", 1)[1].split("\n    def ", 1)[0]
    sb_code = re.sub(r"^[ \t]*#.*$", "", sb, flags=re.M)     # 先剥注释（说明里有反例）
    assert "blink_should_continue" in sb_code, "_start_blink 要用 None 安全的判定"
    assert re.search(r"_blink_limit\s*==\s*limit", sb_code), \
        "_start_blink 必须同时判「上限没变」（否则预警闪完后超时不再闪）"
    assert not re.search(r">=\s*limit\b", sb_code), "不能与 limit 直接比大小（可能是 None）"
    st = win_src.split("def _on_state", 1)[1].split("\n    def ", 1)[0]
    assert "_stop_blink" in st and "_start_blink" in st, \
        "_on_state 要管闪烁：暂停/复位停闪、继续时按级别恢复"
    assert re.search(r"PAUSED\s*,\s*TimerState\.IDLE", st), \
        "_on_state 里暂停与待机都要停闪"
    # 场次记录：reset 必须把**清零前**的用时传进去
    er = eng_src.split("def reset", 1)[1].split("\n    def ", 1)[0]
    assert "self._core.reset()" in er and "_maybe_record" in er
    grab = re.search(r"elapsed\s*=\s*self\._core\.elapsed\(\)", er)
    assert grab, "reset 里必须先 `elapsed = self._core.elapsed()` 把用时抓下来"
    assert grab.start() < er.index("self._core.reset()"), \
        "用时要 core.reset() 之前取（先 reset 再读永远是 0）"
    assert re.search(r"_maybe_record\(ps,\s*elapsed", er), \
        "reset 要把抓下来的用时传给 _maybe_record"
    assert "elapsed_ms=None" in eng_src.split("def _maybe_record", 1)[1][:200], \
        "_maybe_record 要能接收外部传进来的用时"
    # 模式挂起（计时中换模式不许被静默丢掉）
    assert "requested_mode" in core_src and "_pending_mode" in core_src, \
        "core 要有「计时中请求换的模式」这层状态"
    # ⚠️ 取"函数体"（到下一个 `def` 为止）而不是"定义后前 N 个字符"：后者会被
    #    说明性注释挤爆 —— 注释一长，真正要查的那行就落到窗口外，断言假红。
    sync_body = win_src.split("def _sync_settings", 1)[1].split("\n    def ", 1)[0]
    assert "requested_mode" in sync_body, \
        "_sync_settings 要写 requested_mode（否则用户选的模式下次启动就没了）"
    # 1.15.2：C 键只切模式，不能顺手把"当前生效时长"写成全局默认（见下方纯逻辑用例）
    assert "sync_target" in sync_body, \
        "_sync_settings 要能只写模式（sync_target=False）"

    # ---- 纯逻辑：模式挂起 ----
    from ppt_timer.core import RUNNING as _RUNNING
    c = TimerCore()
    c.set_target(60 * 1000)
    c.start()
    assert c.mode == "countdown" and c.requested_mode == "countdown"
    c.set_mode("countup")                     # 计时中 -> 挂起，不许清零正在跑的这场
    assert c.mode == "countdown", "计时中换模式不能立刻生效（会清零当前这场）"
    assert c.requested_mode == "countup", "用户改的模式要记住"
    assert c.state == _RUNNING, "换模式不能打断正在跑的计时"
    c.set_mode("countdown")                   # 又选回原模式 = 取消挂起
    assert c.requested_mode == "countdown"
    c.set_mode("countup")
    c.reset()                                 # 这一场结束 -> 挂起的模式生效
    assert c.mode == "countup" and c.requested_mode == "countup"
    assert c.state == "idle"
    # 停着的时候换模式仍然立刻生效（老行为不变）
    c.set_mode("countdown")
    assert c.mode == "countdown"
    # 超时也是"还在这一场里"：同样挂起，不打断
    c.start()
    c._accum_ms = 90 * 1000.0
    c.tick()
    assert c.state == "overtime"
    c.set_mode("countup")
    assert c.mode == "countdown" and c.requested_mode == "countup"
    assert c.state == "overtime", "超时中换模式也不许把这一场清掉"

    # ---- 有 Qt 就真跑一遍 ----
    try:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtWidgets import QApplication, QPushButton
        from PyQt5.QtCore import QPoint
        _has_qt = True
    except Exception:
        _has_qt = False
    if not _has_qt:
        print("ROUND17 GUARD TEST PASS（无 Qt：仅纯逻辑 + 源码级）")
        return
    app = _qapp()
    from ppt_timer.window import TimerWindow, COLOR_OVERTIME
    from ppt_timer.settings_dialog import SettingsDialog

    tmp = Path(tempfile.mkdtemp(prefix="round17-"))
    # ⚠️ 建窗口前隔离 HOME（见 _isolate_home）：本测试会真的写场次记录
    _home_old, _home_tmp = _isolate_home()
    w = TimerWindow(with_tray=False)
    # 配置路径也一并改到临时目录（双保险）
    w.config.path = tmp / "config.json"
    w.engine._timer.stop()
    w.engine._poll.stop()
    core = w.engine._core
    try:
        # ① 预警闪满 7 次后走到超时：超时仍要持续闪
        w.engine.set_target(60 * 1000)
        w.engine.set_warn(30 * 1000)
        w.engine.start()
        core._accum_ms = 40 * 1000.0
        w.engine._on_tick()                       # 剩 20s <= 30s -> 预警
        assert w.engine.warning_level == WARN and w._blink.isActive(), "预警应开始闪"
        n = 0
        while w._blink.isActive() and n < 100:    # 手动把这一轮闪完（每 500ms 一个半周期）
            w._toggle_blink()
            n += 1
        assert n == BLINK_TIMES * BLINK_TICKS_PER_TIME, "预警应闪满 7 次后自己停：%d" % n
        core._accum_ms = 70 * 1000.0
        w.engine._on_tick()                       # 超时
        assert w.engine.state == "overtime", w.engine.state
        assert w._blink.isActive(), "超时那一下必须开始持续闪（预警闪完不能把它吞掉）"
        assert COLOR_OVERTIME in w.label.styleSheet(), \
            "超时是红字：%s" % w.label.styleSheet()
        # 同一级别重复通知不该把这一轮重来一遍
        t0 = w._blink_ticks
        w._on_warning(OVERTIME_L)
        assert w._blink_ticks == t0, "同级别重复通知不该重置闪烁计数"

        # ② 暂停停闪 / 继续恢复
        w.engine.pause()
        assert w.engine.state == "paused"
        assert not w._blink.isActive(), "暂停后不该还在闪"
        assert COLOR_OVERTIME in w.label.styleSheet(), "暂停时仍是超时色（只是不闪了）"
        w.engine.resume()
        assert w.engine.state == "overtime" and w._blink.isActive(), \
            "继续后超时要恢复持续闪"
        w.engine.reset()
        assert not w._blink.isActive(), "复位后不该闪"

        # ③ 场次记录里的用时要真实
        w.engine.start()
        core._accum_ms = 123 * 1000.0
        w.engine.reset()
        s = w.config.get("sessions")[-1]
        assert s["elapsed_ms"] >= 123 * 1000, \
            "复位时的场次记录要记下真实用时，实际 %s" % s
        assert s["finished"] is False and s["target_min"] == 1, s
        w.engine.start()
        core._accum_ms = 200 * 1000.0
        w.engine._on_tick()                       # 走到超时
        assert w.engine.state == "overtime"
        w.engine.reset()
        s2 = w.config.get("sessions")[-1]
        assert s2["finished"] is True and s2["elapsed_ms"] >= 200 * 1000, s2

        # ④ 设置面板：动作按钮行与字段列对齐，且标签列变宽时跟着走
        d = SettingsDialog(w)
        d.show()
        app.processEvents()
        # ⚠️ 量几何前必须把对话框撑到**自然尺寸**：离屏平台会把 adjustSize() 钳到屏幕的
        #    2/3（800x600 -> 高最多 400），而面板自然高约 460 —— 被钳住后布局被压缩、
        #    控件互相重叠，量出来的几何全是假的。显式 resize 不受该钳制。
        d.resize(d.sizeHint())
        app.processEvents()
        try:
            d.tabs.setCurrentIndex(2)             # 提示音页
            app.processEvents()
            pg = d.tabs.currentWidget()
            btn = None
            for b in d.findChildren(QPushButton):
                if "打开提示音" in b.text():
                    btn = b
            assert btn is not None, "找不到「打开提示音所在文件夹…」按钮"
            x0 = btn.mapTo(pg, QPoint(0, 0)).x()
            cb_x = d.warn_cb.mapTo(pg, QPoint(0, 0)).x()
            assert x0 == cb_x, \
                "动作按钮行要与字段列左边界一致：按钮 %d，下拉框 %d" % (x0, cb_x)
            # 标签列再放宽 40px -> 按钮行必须跟着右移 40（不能只按建造时的宽度定死）
            d._grow_label_col(d._label_w + 40)
            pg.layout().activate()
            app.processEvents()
            x1 = btn.mapTo(pg, QPoint(0, 0)).x()
            assert x1 == x0 + 40, \
                "标签列变宽后动作按钮行没跟着对齐：%d -> %d" % (x0, x1)
        finally:
            d.close()
            d.deleteLater()
    finally:
        w.engine._timer.stop()
        w.close()
        shutil.rmtree(tmp, ignore_errors=True)
        _restore_home(_home_old, _home_tmp)
    print("ROUND17 GUARD TEST PASS（超时闪/暂停停闪/场次用时/模式挂起/按钮行对齐）")


def test_round18_display_pause_ship():
    """1.12.0 守住四条（三条"界面上看得见"，一条"发出去的包"）。

    ① **倒计时剩余时间向上取整**：剩余 59.4 秒要显示 01:00，不能是 00:59 ——
       截断的话一按开始就从 05:00 跳成 04:59（凭空少一秒），
       预警变色那一刻显示 00:19 而阈值是 20 秒，读起来对不上。
       已用时 / 正计时仍然是截断（向上取整会显示"已用 00:01"其实才跑了 0.2 秒）。
    ② **暂停中把目标时长改短、再按「继续」→ 直接就是超时**：不能先回到"计时中"、
       颜色也不是超时色，要等 100ms 后那一帧才补正（那一帧自相矛盾）。
    ③ **场次记录只记"跑着结束"的那两种状态**：暂停那一下已经记过一段了，
       复位时若把 PAUSED 也算进来，同一段用时会记两遍（5 分钟变两条 5 分钟）。
    ④ 打包：三个脚本共用 `tools/pack_common.py`（平台标记/版本号/校验值只有一处
       实现），否则改一处漏两处，几个产物的名字或校验记录就对不上。
    """
    from ppt_timer.core import IDLE, RUNNING, PAUSED, OVERTIME  # noqa: F401

    root = Path(__file__).resolve().parent.parent
    eng_src = (root / "ppt_timer" / "engine.py").read_text(encoding="utf-8")
    win_src = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")

    # ---- ③ 源码级：_maybe_record 不许把 PAUSED 也算进来 ----
    mb = eng_src.split("def _maybe_record", 1)[1].split("\n    def ", 1)[0]
    mb_code = re.sub(r"^[ \t]*#.*$", "", mb, flags=re.M)   # 先剥注释（说明里提到反例）
    assert re.search(r"prev_state\s+in\s+\(RUNNING,\s*OVERTIME\)", mb_code), \
        "_maybe_record 只认 RUNNING/OVERTIME：暂停时已经记过一段，复位再记会重复"

    # ---- ④ 打包三脚本同源 ----
    common = (root / "tools" / "pack_common.py").read_text(encoding="utf-8")
    assert re.search(r'^PLATFORM_TAG\s*=\s*"cp320f-arm"', common, re.M), \
        "平台标记要在 pack_common 里定义一次"
    for scr in ("make_portable.py", "make_appimage.py", "make_deb.py"):
        s = (root / "tools" / scr).read_text(encoding="utf-8")
        assert "pack_common" in s, "%s 要用 tools/pack_common.py（统一版本号/校验/清理）" % scr
        assert not re.search(r"^PLATFORM_TAG\s*=", s, re.M), \
            "%s 不许自己再定义 PLATFORM_TAG（会与另两个脚本不一致）" % scr
    assert "*.deb" in common, "SHA256SUMS 要覆盖 deb"

    # ---- ② 纯逻辑：暂停中改时长 -> 继续后的状态 ----
    core = TimerCore()
    core.set_warn(10 * 1000)
    core.set_target(5 * 60 * 1000)
    core.start()
    core._accum_ms = 30 * 1000.0            # 已跑 30 秒
    core.pause()
    assert core.state == PAUSED
    core.set_target(10 * 1000)              # 目标改短到 10 秒（已经跑超了）
    assert core.warning_level == OVERTIME_L, "改短后立刻就该是超时色"
    core.resume()
    assert core.state == OVERTIME, \
        "暂停中改短、继续后应直接是超时（原来先回 running，要等下一帧才补正）：%s" % core.state

    # 反向：暂停中改长 -> 继续后不能还自称超时
    core.reset()
    core.set_target(60 * 1000)
    core.start()
    core._accum_ms = 90 * 1000.0
    core.tick()
    assert core.state == OVERTIME
    core.pause()
    core.set_target(10 * 60 * 1000)
    core.resume()
    assert core.state == RUNNING, "暂停中改长、继续后不该仍是超时：%s" % core.state
    core.reset()

    # ---- ①③ 有 Qt 就真跑一遍 ----
    try:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtWidgets import QApplication
        _has_qt = True
    except Exception:
        _has_qt = False
    if not _has_qt:
        print("ROUND18 GUARD TEST PASS（无 Qt：仅纯逻辑 + 源码级）")
        return
    app = _qapp()
    from ppt_timer.window import TimerWindow

    tmp = Path(tempfile.mkdtemp(prefix="round18-"))
    # ⚠️ 建窗口**之前**隔离 HOME：本测试数的是场次记录条数，必须从干净配置开始
    #    （本机真实配置已被以前跑单测塞满 50 条上限，不隔离就永远数不出变化）
    _home_old, _home_tmp = _isolate_home()
    w = TimerWindow(with_tray=False)
    w.config.path = tmp / "config.json"      # 双保险：写盘也落在临时目录
    w.engine._timer.stop()
    w.engine._poll.stop()
    try:
        f = w._fmt
        # ① 向上取整：只要有零头就进位
        assert f(59_400, True) == "01:00", f(59_400, True)
        assert f(59_000, True) == "00:59", f(59_000, True)
        assert f(1, True) == "00:01", f(1, True)
        assert f(0, True) == "00:00"
        assert f(300_000, True) == "05:00"
        assert f(3_599_400, True) == "01:00:00", f(3_599_400, True)
        # 已用时仍然截断（往上取整会说"已用 00:01"，其实才 0.2 秒）
        assert f(59_400) == "00:59", f(59_400)
        assert f(1) == "00:00", f(1)
        assert f(-1) == "00:00", "负数（超时分支）不能出怪结果：%s" % f(-1)
        assert w._fmt_remaining(59_400) == "01:00"
        assert w._fmt_remaining(0) == "00:00"

        # 界面上真的按这条显示
        w.engine.set_warn(30 * 1000)
        w.engine.set_target(5 * 60 * 1000)
        w.engine.start()
        w.engine._core._accum_ms = 600.0     # 跑了 0.6 秒
        w.engine._on_tick()
        assert w.label.text() == "05:00", "刚开始跑就莫名少一秒：%s" % w.label.text()
        w.engine._core._accum_ms = (5 * 60 - 15.4) * 1000.0   # 还剩 15.4 秒
        w.engine._on_tick()
        assert w.label.text() == "00:16", \
            "剩 15.4 秒要显示 00:16（向上取整），实际 %s" % w.label.text()
        w.engine.reset()

        # ③ 场次记录：暂停记一条、随后复位**不再**多记一条
        w.engine.set_target(5 * 60 * 1000)
        w.engine.set_warn(30 * 1000)
        w.engine.start()
        w.engine._core._accum_ms = 123 * 1000.0
        w.engine.pause()
        n_after_pause = len(w.config.get("sessions"))
        assert n_after_pause >= 1, "暂停时要记一段（万一之后程序被关掉，这段用时不会丢）"
        assert w.config.get("sessions")[-1]["elapsed_ms"] >= 123 * 1000
        w.engine.reset()
        assert len(w.config.get("sessions")) == n_after_pause, \
            "复位时不能再记一条（同一段用时会被记两遍）：%s" % w.config.get("sessions")[-3:]

        # 复位时还在跑着的，才要记
        w.engine.start()
        w.engine._core._accum_ms = 77 * 1000.0
        w.engine.reset()
        assert len(w.config.get("sessions")) == n_after_pause + 1, \
            "跑着复位要记一条（原有 %d 条，现有 %d 条）" % (
                n_after_pause, len(w.config.get("sessions")))
        assert w.config.get("sessions")[-1]["elapsed_ms"] >= 77 * 1000, \
            w.config.get("sessions")[-1]

        # ④ 剩余时间的格式化只有一处实现（别在两个地方各写一套）
        assert win_src.count("def _fmt_remaining") == 1
        assert "_fmt_remaining(self._remaining)" in win_src, \
            "倒计时那一路要走 _fmt_remaining（向上取整）"
        assert "text = self._fmt(self._elapsed)" in win_src, "正计时/已用时保持截断"
    finally:
        w.engine._timer.stop()
        w.close()
        shutil.rmtree(tmp, ignore_errors=True)
        _restore_home(_home_old, _home_tmp)
    print("ROUND18 GUARD TEST PASS（剩余向上取整 / 暂停改短直接超时 / 场次不重复记 / "
          "三个打包脚本同源）")


def test_round19_no_timer():
    """「某份 PPT 不计时」（按 PPT 配时长时，**时长列填 0**）的端到端守卫。

    为什么这个功能值得一整组断言：它的坑几乎全踩在"**0 在 Python 里是假值**"上 ——
    config 查表（iter_ppt_targets / match_ppt_target）、engine 判文档、
    window 显示与托盘提示、面板校验，任何一处写成 `if m:` / `if not m:` /
    `mins or 默认值`，都会把"不计时"静默当成"没配到"，回落到默认时长继续倒计时
    （用户填了 0，看到的却是按默认时长在走 —— 最难查的那类 bug）。
    另外 0 也**不能**当成"0 毫秒的目标时长"传进内核：那等价于"已经超时"，
    一进全屏就是红字 + 无限闪烁，与"不计时"正好相反。

    所以这里把 config / core / engine / window / 设置面板 五层串起来真跑一遍，
    再补几条源码级守卫，防以后被改回真假判断。
    """
    from ppt_timer.config import (NO_TIMER_MIN, ppt_no_timer)
    from ppt_timer.core import TimerCore, RUNNING, OVERTIME, NORMAL, OVERTIME_L

    root = Path(__file__).resolve().parent.parent
    entries = [{"name": "课间休息.pptx", "target_min": 0},
               {"name": "语文课件.pptx", "target_min": 45}]

    # ---- 纯逻辑①：内核的 no_limit 是一条独立通道 ----
    core = TimerCore()
    core.set_target(1000)
    core.set_warn(200)
    core.set_no_limit(True)
    core.start()
    core._accum_ms = 90 * 1000.0            # 名义上早该超时
    core.tick()
    assert core.state == RUNNING, "不计时不该转超时：%s" % core.state
    assert core.warning_level == NORMAL, "不计时不该预警：%s" % core.warning_level
    core.set_no_limit(False)
    assert core.state == OVERTIME and core.warning_level == OVERTIME_L, \
        "取消不计时要立刻恢复超时判定（实际 %s / %s）" % (core.state, core.warning_level)
    core.reset()
    # 暂停中改成不计时：按「继续」后不能又是红的
    core.set_no_limit(False)
    core.start()
    core._accum_ms = 90 * 1000.0
    core.tick()
    core.pause()
    core.set_no_limit(True)
    core.resume()
    assert core.state == RUNNING and core.warning_level == NORMAL, \
        "暂停中改成不计时、继续后仍是正常态：%s / %s" % (core.state, core.warning_level)
    core.reset()

    # ---- 源码级守卫：几十处真假判断里最容易踩的几处 ----
    cfg_src = (root / "ppt_timer" / "config.py").read_text(encoding="utf-8")
    eng_src = (root / "ppt_timer" / "engine.py").read_text(encoding="utf-8")
    win_src = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")
    dlg_src = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")
    assert "def ppt_no_timer" in cfg_src, "config 要有 ppt_no_timer 这个显式判定"
    assert "m is not None" in cfg_src, "iter_ppt_targets 要用 is not None（0 是合法值）"
    assert "if s and m:" not in cfg_src, \
        "别用 `if s and m:`：0 是假值，配了「不计时」的条目会被整条丢掉"
    assert "set_no_timer_resolver" in eng_src and "_no_timer_resolver" in eng_src, \
        "不计时必须是独立通道（见 config.NO_TIMER_MIN），不能挤进毫秒数里"
    assert "self._core.set_no_limit" in eng_src, "engine 要把判定落到内核的 no_limit 上"
    assert "target_min = 0 if self._core.no_limit" in eng_src, \
        "不计时的场次要记 target_min=0，别记成全局默认值"
    assert "mins is not None" in win_src, \
        "托盘提示要判 is not None，否则「不计时」会显示成「默认时长」"
    assert "if m is None:" in dlg_src, "面板校验要判 is None（0 合法，不能写 if not m）"
    # 先剥掉注释再查：上面那句反例就写在注释里（"不能写 `mins or ...`"），
    # 不剥的话断言会被自己的说明文字match到，永远红。
    dlg_code = re.sub(r"^[ \t]*#.*$", "", dlg_src, flags=re.M)
    assert "or self._default_min()" not in dlg_code, \
        "别把 0 当空值换成默认时长（新行取值要用 is None 判）"

    # ---- 有 Qt 就真跑：窗口显示 + 设置面板校验 ----
    try:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtWidgets import QApplication, QTableWidgetItem
        _has_qt = True
    except Exception:
        _has_qt = False
    if not _has_qt:
        print("ROUND19 NO-TIMER TEST PASS（无 Qt：仅纯逻辑 + 源码级）")
        return
    app = _qapp()
    from ppt_timer.window import TimerWindow
    from ppt_timer.settings_dialog import SettingsDialog

    tmp = Path(tempfile.mkdtemp(prefix="round19-"))
    # ⚠️ 建窗口前隔离 HOME，并把要用的 ppt_targets **先落到那份临时配置里**
    #    （Config() 在 __init__ 里就按 HOME 读盘，建完窗口再写就晚了）
    _home_old, _home_tmp = _isolate_home()
    cfg_dir = Path(_home_tmp) / ".config" / "ppt_timer"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(json.dumps({
        "target_ms": 5 * 60 * 1000, "warn_ms": 30 * 1000, "mode": "countdown",
        "autostart_wps": False, "ppt_targets": entries,
    }, ensure_ascii=False), encoding="utf-8")

    w = TimerWindow(with_tray=False)
    w.config.path = tmp / "config.json"      # 双保险：写盘也落在临时目录
    w.engine._timer.stop()
    w.engine._poll.stop()
    d = None
    try:
        # ① 识别到"不计时"的那份：浮窗固定 00:00，状态行写明，颜色不变
        assert w._is_no_timer("课间休息.pptx") is True
        assert w._is_no_timer("课间休息.PPTX") is True, "归一化后同名也要命中"
        assert w._is_no_timer("语文课件.pptx") is False
        assert w._is_no_timer("没配过.pptx") is False
        w.engine._doc_key = "课间休息.pptx"
        w.engine._apply_doc_target("课间休息.pptx")
        w.engine.start()
        assert w.engine.no_limit is True, "窗口注入的回调没被判成不计时"
        assert w.label.text() == "00:00", "不计时要固定显示 00:00：%r" % w.label.text()
        st = w._status_text()
        assert "不计时" in st, "状态行要写明不计时（否则数字不动像坏了）：%r" % st
        w.engine._core._accum_ms = 90 * 1000.0      # 跑了 90 秒（远超"目标"）
        w.engine._on_tick()
        assert w.label.text() == "00:00", "数字不能走字：%r" % w.label.text()
        assert w._label_color == w._font_color, "不计时不该变预警/超时色"
        assert w.engine.warning_level == NORMAL
        assert "+" not in w.label.text(), "不计时不该出现超时的 + 号"

        # ② 场次记录记 target_min=0（这一场本来就没目标时长）
        n0 = len(w.config.get("sessions"))
        w.engine.reset()
        sess = w.config.get("sessions")
        assert len(sess) == n0 + 1, "跑着复位要记一条：%s" % sess[-2:]
        assert sess[-1]["target_min"] == NO_TIMER_MIN, \
            "不计时的场次要记 target_min=0：%s" % sess[-1]

        # ③ reset 不清 no_limit（跟的是文档不是场次）；换文档才重判
        assert w.engine.no_limit is True, "复位后仍该认为当前这份不计时"
        w.engine.reset()
        assert w.label.text() == "00:00", "复位后仍是 00:00：%r" % w.label.text()
        w.engine._doc_key = "语文课件.pptx"
        w.engine._apply_doc_target("语文课件.pptx")
        assert w.engine.no_limit is False and w.label.text() == "45:00", \
            "换成 45 分钟的 PPT 要恢复倒计时：no_limit=%s text=%r" % (
                w.engine.no_limit, w.label.text())
        w.engine._apply_doc_target("没配过.pptx")
        assert w.engine.no_limit is False and w.label.text() == "05:00", \
            "没配过的 PPT 要回默认时长：%r" % w.label.text()
        w.engine.reset()

        # ④ 设置面板：0 能存进去、能读回来，非法值才报错
        d = SettingsDialog(w)
        d.ppt_tbl.setRowCount(0)
        row0 = d._add_ppt_row("课间休息.pptx", NO_TIMER_MIN)
        assert d._cell(row0, 1) == "0", "面板要原样显示 0：%r" % d._cell(row0, 1)
        d._add_ppt_row("语文课件.pptx", 45)
        rows, err = d._read_ppt_rows()
        assert err == "", "填 0 不该被当成非法：%r" % err
        assert rows == entries, "0 要原样存下来：%r" % (rows,)

        # 载入：配置里那条 0 不能被换成默认时长
        d._load_ppt_rows()
        shown = [(d._cell(r, 0), d._cell(r, 1)) for r in range(d.ppt_tbl.rowCount())]
        assert ("课间休息.pptx", "0") in shown, "载入时把 0 换掉了：%r" % (shown,)

        for bad, why in ((-1, "负数"), ("0.9", "会被截断成 0 的小数"), ("abc", "非数字")):
            d.ppt_tbl.setItem(0, 1, QTableWidgetItem(str(bad)))
            rows, err = d._read_ppt_rows()
            assert err and rows is None, "%s 应该报错：%r" % (why, err)
        d.ppt_tbl.setItem(0, 1, QTableWidgetItem("0"))
        rows, err = d._read_ppt_rows()
        assert err == "" and rows[0]["target_min"] == NO_TIMER_MIN, (err, rows)

        # ⑤ 提示里必须写明这个约定（否则用户不知道 0 有什么用）
        d._load_ppt_rows()
        hint = d.ppt_tbl.toolTip()
        assert "不计时" in hint, "表格悬停提示没写清 0 的含义"

        # ⑥ 走**真实的「保存」按钮**（不是只调 _read_ppt_rows）：0 要真的落盘，
        #    并且重新读出来还是 0。漏这一步就漏掉了"存进去只剩默认值"这类问题。
        d._load_ppt_rows()
        d.ppt_tbl.setItem(0, 1, QTableWidgetItem("0"))
        d._save()
        on_disk = json.loads(Path(w.config.path).read_text(encoding="utf-8"))
        assert {"name": "课间休息.pptx", "target_min": NO_TIMER_MIN} in on_disk["ppt_targets"], \
            "填 0 的那条没落盘/被换掉了：%r" % (on_disk.get("ppt_targets"),)
        reopened = Config(str(w.config.path))
        assert reopened.get("ppt_targets") == [
            {"name": "课间休息.pptx", "target_min": NO_TIMER_MIN},
            {"name": "语文课件.pptx", "target_min": 45},
        ], "重开配置后 0 丢了：%r" % (reopened.get("ppt_targets"),)
        # 「取消」不该动表格（表格是"点保存才生效"，快照里也不含 ppt_targets）——
        # 顺手确认一遍：0 不会被回滚逻辑顺手抹掉。
        assert "ppt_targets" not in d._take_snapshot(), \
            "快照里不该有 ppt_targets（表格走「保存才生效」，取消不参与回滚）"
    finally:
        try:
            if d is not None:
                d.reject()
        except Exception:
            pass
        w.engine._timer.stop()
        w.close()
        shutil.rmtree(str(tmp), ignore_errors=True)
        _restore_home(_home_old, _home_tmp)
    print("ROUND19 NO-TIMER TEST PASS（填 0 = 不计时：固定 00:00 / 不预警 / "
          "场次记 0 / 面板 0 能存能读 / 0 不被当假值）")


def test_round20_dirty_config_and_autostart():
    """脏配置不许崩 +「按文件名配时长」不受「自动开始」门控（v1.13.1 修）。

    这一组全都是"通读全量代码 + 模糊测试"扫出来的，共同点是：**光读代码看不出来**
    —— 每处的逻辑本身都自洽，只有把"用户手改 config.json 真能写出来的值"灌进去
    跑一遍才会现形。所以断言全部落在"真调用 + 真建窗口"上，不只看源码。

    ① **NaN / ±Infinity / 超大数**：Python 的 `json` **默认接受**裸的
       `NaN` / `Infinity` / `-Infinity` 字面量，所以 config.json 里写
       `"win_h": NaN` 是"合法 JSON"，读出来是 `float('nan')`。而
       `int(nan)` 抛 ValueError、`int(inf)` 抛 OverflowError：
         · 走 `resolve_window` → **程序启动就闪退**；
         · 走 `normalize_target_min` → 设置面板打不开，**并且它在
           `document_changed` 槽里也会被调到** → PyQt5 对槽里的未捕获异常是
           abort → **整个程序消失**（用户只看到"坏了"，看不出是自己改配置打错了字）。
       修法：`config._num()` 用 `math.isfinite` 统一挡掉，上层退回默认值。
    ② **`sessions` 写成非列表**：`setdefault("sessions", [])` 在键**已存在**时会把
       那个非列表的原值**原样返回**，紧接的 `.append()` 就 AttributeError ——
       而这条路径挂在 `pause()` / `reset()` 的回调链上，同样是 Qt 槽 → 同样 abort。
    ③ **「自动开始」关掉后，按 PPT 文件名配的时长静默失效**：`engine._on_poll` 里
       原来写的是 `if self._autostart and self._may_retarget():`，把换时长整段挡掉了。
       这两个是**互相独立**的功能；更糟的是托盘悬停提示是直接读配置算的 ——
       于是提示写着"倒计时：45 分钟（按文件名配置「…」)"、浮窗却按默认 5 分钟走，
       **界面与行为自相矛盾**（最难查的那类）。
    ④ **「打开提示音所在文件夹…」指向只读目录**：deb 装在 `/opt`（root 所有）、
       AppImage 在只读挂载点上，用户照提示把音频放进去**根本放不进去**；
       真正可写、且 `list_presets` 真的会扫描的是 `~/.config/ppt_timer/sounds`。
    """
    from ppt_timer.config import (resolve_window, normalize_target_min,
                                  iter_ppt_targets, Config,
                                  WIN_MIN, WIN_MAX, NO_TIMER_MIN, TARGET_MIN_MAX)
    from ppt_timer.sound import user_sounds_dir
    from ppt_timer.core import RUNNING

    # ---- ① 窗口尺寸：脏值一律退回默认，绝不抛异常、绝不算出越界值 ----
    dirty = [float("nan"), float("inf"), float("-inf"), 1e308, -1e308, 10 ** 400,
             "NaN", "Infinity", "-inf", "abc", "", "   ", None, True, False,
             -5, 0, [], {}, ()]
    bad = []
    for v in dirty:
        for key in ("win_w", "win_h", "font_size"):
            try:
                wp, hp = resolve_window({key: v})
            except Exception as e:
                bad.append((key, repr(v), "%s: %s" % (type(e).__name__, e)))
                continue
            if not (WIN_MIN <= wp <= WIN_MAX and WIN_MIN <= hp <= WIN_MAX):
                bad.append((key, repr(v), "越界 (%d, %d)" % (wp, hp)))
    assert not bad, "脏配置把 resolve_window 弄崩了 / 算出了越界窗口：%r" % (bad,)

    # ---- ② 时长：NaN / Infinity / 超大数 = 非法；0 仍然是合法的"不计时" ----
    for _v in (float("nan"), float("inf"), float("-inf"), 10 ** 400,
               "NaN", "Infinity", "-inf", None, True, "abc", -3, 0.9):
        assert normalize_target_min(_v) is None, \
            "%r 该判成非法（原来会在 int() 上抛，把设置面板和托盘提示一起打崩）" % (_v,)
    # 有限但荒谬的大数（1e308）不需要报错：它转得成整数，夹到上限即可 ——
    # 与"宁可值不对，也绝不能起不来"是同一个取舍。
    assert normalize_target_min(1e308) == TARGET_MIN_MAX
    assert normalize_target_min(0) == NO_TIMER_MIN
    assert normalize_target_min(0.0) == NO_TIMER_MIN
    assert normalize_target_min("0") == NO_TIMER_MIN, "手改配置写成字符串 0 也要认"
    assert normalize_target_min(45.6) == 45
    assert normalize_target_min(9999) == TARGET_MIN_MAX
    # 表里混着坏条目：只跳过坏的，好的（含 0）照常留
    entries = [{"name": "a.pptx", "target_min": float("nan")},
               {"name": "b.pptx", "target_min": 0},
               {"name": "c.pptx", "target_min": float("inf")},
               {"name": "d.pptx", "target_min": 45}]
    got = list(iter_ppt_targets(entries))
    assert got == [("b.pptx", 0), ("d.pptx", 45)], \
        "坏条目该被跳过、填 0 的那条该留住：%r" % (got,)

    # ---- ③ sessions 写成非列表：丢掉这份统计就好，绝不能崩 ----
    tmp = Path(tempfile.mkdtemp(prefix="round20-"))
    try:
        p = tmp / "config.json"
        for bad_val in ("abc", 5, {"a": 1}, None, True, 3.5):
            p.write_text(json.dumps({"sessions": bad_val}), encoding="utf-8")
            c = Config(str(p))
            c.add_session(5, 1000, False)            # 原来这里抛 AttributeError
            on_disk = json.loads(p.read_text(encoding="utf-8"))
            assert (isinstance(on_disk.get("sessions"), list)
                    and len(on_disk["sessions"]) == 1), \
                "sessions=%r 时没能正常记下一场：%r" % (bad_val, on_disk.get("sessions"))
            assert on_disk["sessions"][0]["target_min"] == 5
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)

    # ---- ④ 源码级守卫：这两个门控 / 目录不许改回去 ----
    root = Path(__file__).resolve().parent.parent
    eng_src = (root / "ppt_timer" / "engine.py").read_text(encoding="utf-8")
    assert not re.search(r"if\s+self\._autostart\s+and\s+self\._may_retarget", eng_src), \
        "「按文件名配时长」不能被「自动开始」门控 —— 关掉自动开始就整段失效（见 _on_poll 注释）"
    sd_src = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")
    m = re.search(r"def _open_sound_dir\(self\):(.*?)(?=\n    def )", sd_src, re.S)
    assert m, "找不到 _open_sound_dir"
    body = m.group(1)
    assert "user_sounds_dir()" in body, \
        "「打开提示音所在文件夹」必须打开**用户可写**的那个目录（deb/AppImage 里程序自带目录是只读的）"
    assert "presets_dir()" not in body, "别再打开程序自带的那个只读目录"

    # ---- ⑤⑥⑦ 端到端：脏配置真灌进去，建窗口 / 开面板 / 刷托盘提示都不许崩 ----
    _home_old, _home_tmp = _isolate_home()
    try:
        # ⚠️ 隔离 HOME 之后再看用户提示音目录：它是"现问现答"的（见 user_sounds_dir）
        user_dir = Path(user_sounds_dir())
        assert user_dir.is_absolute(), "用户音频目录该是绝对路径：%r" % (user_dir,)
        assert str(user_dir) != presets_dir(), \
            "用户目录不能就是程序自带目录（后者装好之后是只读的）"

        cfg_dir = Path(_home_tmp) / ".config" / "ppt_timer"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.json").write_text(
            '{"win_h": NaN, "win_w": Infinity, "font_size": 1e400,'
            ' "ppt_targets": [{"name": "a.pptx", "target_min": NaN},'
            '                 {"name": "b.pptx", "target_min": 45}],'
            ' "sessions": "abc"}',
            encoding="utf-8")

        # ⑤ 用户自己放进用户目录的音频，要真的出现在可选列表里（带"（我的）"）
        user_dir.mkdir(parents=True, exist_ok=True)
        (user_dir / "我的测试音.wav").write_bytes(b"RIFF")
        names = [n for n, _p in list_presets()]
        assert any("（我的）" in n for n in names), \
            "用户目录（%s）里的音频没被 list_presets 扫到：%r" % (user_dir, names)

        try:
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            from ppt_timer.window import TimerWindow
            from ppt_timer.settings_dialog import SettingsDialog
            from ppt_timer.engine import TimerEngine
            found_err = None
        except Exception as e:                      # 无 Qt 的机器上退化为纯逻辑 + 源码级
            found_err = e
        if found_err is not None:
            print("（无 Qt：跳过端到端一段：%s）" % found_err)
        else:
            _qapp()
            w = None
            d = None
            try:
                # ⑥ 建窗口 / 开设置面板 / 刷托盘提示：三条原来都会抛的路径
                w = TimerWindow(with_tray=False)
                w.config.path = cfg_dir / "config.json"
                w.engine._timer.stop()
                w.engine._poll.stop()
                w.engine._doc_key = "a.pptx"        # 让它真的走到查表那一步
                w._update_tray_tooltip()            # 原来这里 ValueError（槽里 = abort）
                w._on_document_changed("a.pptx")
                d = SettingsDialog(w)               # 原来这里 ValueError（面板打不开）
                assert d.ppt_tbl.rowCount() == 1, \
                    "NaN 那条该被跳过、只留 b.pptx：实际 %d 行" % d.ppt_tbl.rowCount()
                assert d.ppt_tbl.item(0, 0).text() == "b.pptx"
                assert d.ppt_tbl.item(0, 1).text() == "45"

                # ⑦ 关掉「自动开始」，按文件名配的时长照样要生效
                class _FakeMon:
                    available = True

                    def __init__(self):
                        self.full, self.doc = False, "语文课件.pptx"

                    def probe(self):
                        return self.full, self.doc, True

                def _resolver(doc):
                    return {"语文课件.pptx": 45 * 60 * 1000,
                            "数学课件.pptx": 60 * 60 * 1000}.get(doc)

                eng = TimerEngine()
                try:
                    eng.set_autostart(False)
                    eng._poll.stop()
                    eng._monitor = _FakeMon()
                    eng.set_target_resolver(_resolver)
                    eng._on_poll()
                    assert eng.document_key == "语文课件.pptx"
                    assert eng.target_ms == 45 * 60 * 1000, \
                        "自动开始关着也要按文件名换时长（原来被门控挡住，跑的是默认 5 分钟）：%d" % eng.target_ms

                    # 反过来也不能把「自动开始」写坏：开着时进全屏仍旧清零重新计时
                    eng.set_autostart(True)
                    eng._monitor.full = True
                    eng._on_poll()                  # 全屏跳变 -> 清零 + 开始
                    assert eng.state == RUNNING, "进全屏该开始计时：%s" % eng.state
                    assert eng.target_ms == 45 * 60 * 1000, \
                        "全屏开始后仍该用这份 PPT 的时长：%d" % eng.target_ms

                    # 已经跑起来的一场（>3s）不许被打断：切文档也不换时长
                    eng._core._accum_ms = 60 * 1000.0
                    eng._monitor.doc = "数学课件.pptx"
                    eng._on_poll()
                    assert eng.document_key == "数学课件.pptx"
                    assert eng.target_ms == 45 * 60 * 1000, \
                        "计时中切文档不该打断这一场：%d" % eng.target_ms
                finally:
                    eng._timer.stop()
                    eng._poll.stop()
            finally:
                if d is not None:
                    try:
                        d.reject()
                    except Exception:
                        pass
                if w is not None:
                    w.engine._timer.stop()
                    w.engine._poll.stop()
                    w.close()
    finally:
        _restore_home(_home_old, _home_tmp)
    print("ROUND20 DIRTY-CONFIG TEST PASS（NaN/Infinity/超大数不崩、sessions 坏值不崩、"
          "自动开始关闭时按文件名配的时长仍生效、提示音目录可写）")


def test_round21_sound_volume():
    """提示音音量（v1.14.0 新增功能）：0~100 的软件音量，**两条播放路径都要真的生效**。

    这件事最容易被写成"界面上有个滑杆、其实没接管到播放"—— 因为本机（UOS）实测
    **没有** PyQt5.QtMultimedia，提示音走的是系统播放器回退路径，而那几个播放器里
    只有 paplay 支持音量参数（aplay 根本没有音量选项）。所以本测试把三件事都钉住：

      ① 取值容错：0 / 100 / 150 / -20 / NaN / Infinity / "abc" / True 都不许抛异常，
         也不许把"非法"静默变成某个别的音量；0 是**合法值**（静音），必须留住；
      ② 播放器参数：paplay -> `--volume=0..65536`、sox play -> `-v 0..1`、
         aplay -> **空**（它没有这个选项，瞎拼参数会让播放直接失败）；
      ③ 回退路径**优先挑能调音量的播放器**（原来 aplay 优先 = 音量永远调不动），
         并且真的把音量拼进了命令行；端到端还要验证"配置文件 -> 窗口 -> 面板滑杆 ->
         播放器"四段是同一个数，以及拖动不落盘、取消回滚、保存才写盘。
    """
    import ppt_timer.sound as snd
    from ppt_timer.config import (sound_volume_setting, DEFAULT_SOUND_VOLUME,
                                  SOUND_VOLUME_MIN, SOUND_VOLUME_MAX)

    # ---- ① 取值容错 ----
    snd.set_volume(DEFAULT_SOUND_VOLUME)
    assert snd.get_volume() == DEFAULT_SOUND_VOLUME == 80
    snd.set_volume(DEFAULT_SOUND_VOLUME)
    for v, want in ((0, 0), (100, 100), ("45", 45), (45.6, 46),
                    (150, 100), (-20, 0), (SOUND_VOLUME_MAX + 1, 100),
                    (SOUND_VOLUME_MIN - 1, 0)):
        snd.set_volume(v)
        assert snd.get_volume() == want, \
            "%r -> %d（期望 %d）" % (v, snd.get_volume(), want)
    # 非法值一律**忽略**：不抛异常，也不静默改成一个别的音量
    snd.set_volume(37)
    for bad in (None, True, False, "abc", "", [], {}, (1,),
                float("nan"), float("inf"), float("-inf"), 10 ** 400):
        snd.set_volume(bad)
        assert snd.get_volume() == 37, \
            "%r 不该改变音量（现在是 %d）" % (bad, snd.get_volume())

    # ---- ② 各播放器的音量参数 ----
    snd.set_volume(0)
    assert snd._volume_args("paplay") == ["--volume=0"], "0 = 真静音，必须原样传下去"
    snd.set_volume(100)
    assert snd._volume_args("paplay") == ["--volume=65536"], "paplay 的上限就是 65536"
    snd.set_volume(30)
    assert snd._volume_args("paplay") == ["--volume=19661"]       # 30% * 65536
    assert snd._volume_args("play") == ["-v", "0.300"]            # sox：0.0~1.0
    assert snd._volume_args("aplay") == [], \
        "aplay **没有任何音量选项**（只有 --disable-softvol 这种开关），不能瞎拼参数"

    # ---- ③ 回退路径：优先挑能调音量的播放器，且命令里真的带上音量 ----
    captured = []

    class _CapProc:
        def __init__(self, cmd):
            self.cmd = cmd

    _orig_popen, _orig_which = snd.subprocess.Popen, snd.shutil.which
    _orig_pulse = snd._paplay_usable
    try:
        def _fake_which(name):
            return ("/usr/bin/" + name) if name in ("paplay", "aplay", "play") else None

        def _fake_popen(cmd, **_kw):
            captured.append(list(cmd))
            return _CapProc(cmd)

        snd.shutil.which, snd.subprocess.Popen = _fake_which, _fake_popen
        # pulse 服务可用：优先 paplay（本机实测没有 QtMultimedia，音量全靠它）
        snd._paplay_usable = lambda: True
        snd.set_volume(30)
        assert snd._sys_play("/tmp/x.wav") is not None
        assert os.path.basename(captured[-1][0]) == "paplay", \
            "pulse 可用时该优先 paplay（只有它支持音量参数）：%r" % (captured[-1],)
        assert "--volume=19661" in captured[-1], "音量没拼进命令行：%r" % (captured[-1],)
        # pulse 不可用（没有桌面会话的 ssh 之类）：退回 aplay 优先，至少还有声音
        snd._paplay_usable = lambda: False
        assert snd._sys_play("/tmp/x.wav") is not None
        assert os.path.basename(captured[-1][0]) == "aplay", \
            "pulse 不在时不能硬用 paplay（会彻底没声音，而 aplay 直连 ALSA 还能响）"
        # 只有 aplay 的环境：音量参数为空，但**播放本身不能失败**
        snd.shutil.which = lambda name: ("/usr/bin/aplay" if name == "aplay" else None)
        assert snd._sys_play("/tmp/x.wav") is not None
        assert captured[-1] == ["/usr/bin/aplay", "/tmp/x.wav"]
        # 一个播放器都没有 -> None（调用方据此走内置蜂鸣兜底）
        snd.shutil.which = lambda name: None
        assert snd._sys_play("/tmp/x.wav") is None
    finally:
        snd.shutil.which, snd.subprocess.Popen = _orig_which, _orig_popen
        snd._paplay_usable = _orig_pulse
        snd.set_volume(DEFAULT_SOUND_VOLUME)

    # ③b pulse 可用性探测：`native` 是 **unix socket**，不是普通文件
    #     —— 用 os.path.isfile 判断会把它当"不存在"，于是播放退回 aplay、
    #     音量永远调不动（本机实测踩过这个坑，是真 bug 不是理论问题）
    import socket as _socket
    _rt_tmp = Path(tempfile.mkdtemp(prefix="round21-pulse-"))
    _sk = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    try:
        (_rt_tmp / "pulse").mkdir()
        _sk.bind(str(_rt_tmp / "pulse" / "native"))     # 建一个真的 unix socket
        _xdg_old = os.environ.get("XDG_RUNTIME_DIR")
        _ps_old = os.environ.get("PULSE_SERVER")
        os.environ.pop("PULSE_SERVER", None)
        os.environ["XDG_RUNTIME_DIR"] = str(_rt_tmp)
        assert snd._paplay_usable() is True, \
            "pulse 的 native 是 socket —— 探测必须用 os.path.exists，不能用 isfile"
        os.environ["PULSE_SERVER"] = "unix:/tmp/whatever"
        assert snd._paplay_usable() is True, "显式指定 PULSE_SERVER 时该认为可用"
        os.environ.pop("PULSE_SERVER", None)
        if _xdg_old is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = _xdg_old
    finally:
        if _ps_old is not None:
            os.environ["PULSE_SERVER"] = _ps_old
        try:
            _sk.close()
        except Exception:
            pass
        shutil.rmtree(str(_rt_tmp), ignore_errors=True)

    # ---- ④ Qt 路径：setVolume 用的是**全局音量**（不是写死的 0.8），
    #         而且正在响的那一声要能实时跟着变（拖滑杆听得出大小）----
    made = []

    class _FakeEffect:
        def __init__(self):
            self.vol = None
            self.playing = False

        def setSource(self, *_):
            pass

        def setVolume(self, v):
            self.vol = v

        def play(self):
            self.playing = True

        def stop(self):
            self.playing = False

        def isPlaying(self):
            return self.playing

    class _FakeUrl:
        @staticmethod
        def fromLocalFile(p):
            return p

    _orig_q, _orig_url = snd.QSoundEffect, snd.QUrl
    _orig_fx = snd.PLAYER._fx
    try:
        def _fake_qse():
            fx = _FakeEffect()
            made.append(fx)
            return fx

        snd.QSoundEffect, snd.QUrl = _fake_qse, _FakeUrl
        snd.set_volume(25)
        fx = snd._qt_play("/tmp/x.wav")
        assert fx is made[-1] and fx.playing, "假 QSoundEffect 该被播起来"
        assert abs(fx.vol - 0.25) < 1e-9, "Qt 播放该用当前音量：%r" % (fx.vol,)
        snd.PLAYER._fx = fx                     # 假装它正在响
        snd.set_volume(90)
        assert abs(fx.vol - 0.90) < 1e-9, "正在响的那一声要能实时改音量（拖滑杆生效）"
    finally:
        snd.QSoundEffect, snd.QUrl = _orig_q, _orig_url
        snd.PLAYER._fx = _orig_fx
        snd.set_volume(DEFAULT_SOUND_VOLUME)

    # ---- ⑤ 配置文件取值：写坏了退回默认，越界的夹住，0（静音）留住 ----
    assert sound_volume_setting({}) == DEFAULT_SOUND_VOLUME
    for bad in (float("nan"), float("inf"), 10 ** 400, "abc", True, None, [], {}):
        assert sound_volume_setting({"sound_volume": bad}) == DEFAULT_SOUND_VOLUME, \
            "%r 该退回默认音量 %d" % (bad, DEFAULT_SOUND_VOLUME)
    assert sound_volume_setting({"sound_volume": 0}) == 0, \
        "0 是合法的「静音」，不能被当成「没配」退回默认"
    assert sound_volume_setting({"sound_volume": "0"}) == 0
    assert sound_volume_setting({"sound_volume": 9999}) == SOUND_VOLUME_MAX
    assert sound_volume_setting({"sound_volume": -5}) == SOUND_VOLUME_MIN
    assert sound_volume_setting({"sound_volume": "60"}) == 60

    # ---- ⑥ 端到端：配置 -> 窗口 -> 面板滑杆 -> 播放器是同一个数；
    #         拖动只改内存、取消回滚、保存才落盘 ----
    _home_old, _home_tmp = _isolate_home()
    try:
        cfg_dir = Path(_home_tmp) / ".config" / "ppt_timer"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = cfg_dir / "config.json"
        cfg_file.write_text(json.dumps({"sound_volume": 30}), encoding="utf-8")

        def _on_disk():
            return json.loads(cfg_file.read_text(encoding="utf-8")).get("sound_volume")

        try:
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            from ppt_timer.window import TimerWindow
            from ppt_timer.settings_dialog import SettingsDialog
            found_err = None
        except Exception as e:                      # 无 Qt 的机器上退化为纯逻辑 + 源码级
            found_err = e
        if found_err is not None:
            print("（无 Qt：跳过端到端一段：%s）" % found_err)
        else:
            _qapp()
            w = d = d2 = None
            try:
                w = TimerWindow(with_tray=False)
                w.config.path = cfg_file
                w.engine._timer.stop()
                w.engine._poll.stop()
                assert snd.get_volume() == 30, \
                    "启动时该把配置里的音量交给播放器（实际 %d）" % snd.get_volume()

                d = SettingsDialog(w)
                assert d.vol_slider.value() == 30 and d.vol_label.text() == "30%", \
                    "面板该显示配置里的音量：%s / %s" % (d.vol_slider.value(), d.vol_label.text())
                assert d.vol_slider.minimum() == SOUND_VOLUME_MIN
                assert d.vol_slider.maximum() == SOUND_VOLUME_MAX

                d.vol_slider.setValue(70)           # 拖动 = 实时预览
                assert snd.get_volume() == 70, "拖动该立刻生效（实际 %d）" % snd.get_volume()
                assert d.vol_label.text() == "70%"
                assert w.config.get("sound_volume") == 70
                assert _on_disk() == 30, "拖动**不能**落盘（点了保存才写）"

                d.reject()                          # 取消 -> 连"正在生效的音量"一起回滚
                assert d.vol_slider.value() == 30 and d.vol_label.text() == "30%"
                assert snd.get_volume() == 30, \
                    "取消后播放器音量也要回滚（否则配置是 30、实际按 70 响）：%d" % snd.get_volume()
                assert w.config.get("sound_volume") == 30

                d2 = SettingsDialog(w)
                d2.vol_slider.setValue(0)           # 静音也要能存住
                assert snd.get_volume() == 0
                d2._save()
                assert _on_disk() == 0, "点保存才写盘，且要写对值：%r" % (_on_disk(),)
                assert snd.get_volume() == 0
                d2 = None

                # 配置被手改成 NaN：面板照样能开，音量退默认（不能崩 —— 见 _num 的说明）
                cfg_file.write_text('{"sound_volume": NaN}', encoding="utf-8")
                w2 = TimerWindow(with_tray=False)
                w2.engine._timer.stop()
                w2.engine._poll.stop()
                d3 = SettingsDialog(w2)
                assert d3.vol_slider.value() == DEFAULT_SOUND_VOLUME, \
                    "写坏成 NaN 该退默认音量（实际 %s）" % d3.vol_slider.value()
                d3.reject()
                w2.close()
            finally:
                for _d in (d, d2):
                    if _d is not None:
                        try:
                            _d.reject()
                        except Exception:
                            pass
                if w is not None:
                    w.engine._timer.stop()
                    w.engine._poll.stop()
                    w.close()
    finally:
        _restore_home(_home_old, _home_tmp)
        snd.set_volume(DEFAULT_SOUND_VOLUME)        # 音量是模块级全局，别污染后面的用例

    # ---- ⑦ 源码级守卫：这几处以后别改回去 ----
    root = Path(__file__).resolve().parent.parent
    sd_src = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")
    snd_src = (root / "ppt_timer" / "sound.py").read_text(encoding="utf-8")
    win_src = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")
    # 音量不许再写死（旧版就是写死的 0.8，等于没有这个功能）
    assert not re.search(r"setVolume\(\s*0?\.8\s*\)", snd_src), \
        "Qt 播放里的音量不能写死，必须用全局 _volume"
    assert "_volume / 100.0" in snd_src
    # pulse 探测：socket 不是普通文件，别用 isfile（用了就会退回 aplay、音量调不动）
    # ⚠️ 同样要**先剥 docstring** —— 这里说明文字里就写着 "不能用 os.path.isfile"
    snd_code = re.sub(r'"""(?:.|\n)*?"""', "", snd_src)
    pp_body = snd_code.split("def _paplay_usable", 1)[1].split("\ndef ", 1)[0]
    assert "os.path.exists(" in pp_body and "isfile" not in pp_body, \
        "pulse 的 native 是 unix socket —— 探测必须用 os.path.exists"
    sp_body = snd_code.split("def _sys_play", 1)[1].split("\ndef ", 1)[0]
    assert "_paplay_usable()" in sp_body, "选播放器时要先问 pulse 在不在"
    assert re.search(r"def set_sound_volume\(self, v, persist=True\)", win_src)
    # 开关/音量滑杆的处理里不许出现假值判断（0 会被当成"没设"而整段跳过）
    # ⚠️ 先剥 **docstring** 再剥注释：反例常常就写在说明文字里
    #    （_on_volume 的 docstring 里就写了"不能用 `if not v`"），
    #    不剥掉会 match 到自己的说明，断言永远红。
    on_vol = re.sub(r'"""(?:.|\n)*?"""', "", sd_src)
    on_vol = re.sub(r"^[ \t]*#.*$", "", on_vol, flags=re.M)
    body = on_vol.split("def _on_volume", 1)[1].split("\n    def ", 1)[0]
    for bad in ("if not v", "if v:", "v or ", "or DEFAULT", "if not self.vol_slider"):
        assert bad not in body, "音量 0（静音）会被这句当成假值跳过：%r" % bad
    # 面板的快照 / 回滚要带上音量，否则「取消」之后界面回滚了、声音没回滚
    assert '"sound_volume": sound_volume_setting(cfg)' in sd_src
    rev = sd_src.split("def _revert", 1)[1].split("\n    def ", 1)[0]
    assert "set_sound_volume" in rev and "vol_slider.setValue" in rev
    print("ROUND21 SOUND-VOLUME TEST PASS（0~100 软件音量：取值容错、paplay/aplay 参数、"
          "回退路径优先能调音量的播放器、面板拖动/取消/保存三态、配置 -> 播放器同源）")


def test_panel_layout_metrics():
    """设置面板版面守卫：标签不被裁、字段左边界齐、行高一致。

    这三个都是"只有真机点开面板才看得见"的问题，无 Qt 的机器上跑不了，
    所以本测试在**有 Qt 时真建一次面板**逐项量；没 Qt 时退化为源码级检查。

    ① **标签被裁**（v1.10.0 修）：标签列宽原来写死 104px，而最长的
       「目标时长（默认）」在当前字体下要 136px —— 被 setFixedWidth 从**左边**
       裁掉，用户看到的是"时长（默认）"（少了"目标"两个字）。
       现在的判定与字体无关：量的文字宽度 <= 标签实际宽度 才算过。
    ② 字段左边界：各页的控件 x 必须一致（否则切标签页时整列左右跳）。
    ③ 行高一致：「外观」页的四行（输入框/滑杆/两个色块）里，
       色块那两行原来只有 26px 高（别的行 33~34），行距看着一行大一行小。

    ⚠️ 这里量出来的**像素数会随当时的应用字体变**，别拿它当基准值：同一台机器上
    实测过"标签列 144px"和"标签列 112px"（差别只在**同一个进程里先跑过三个打包
    测试** —— Qt 的应用字体在那之后退化成回退字体）。所以三条断言全是**相对比较**
    （文字宽度 <= 实际宽度、各页 x 相等、行高相等），与字体无关，两种情况下都该通过；
    结尾打印字体族/字号就是为了让那个像素数可解释。
    """
    root = Path(__file__).resolve().parent.parent
    src = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")

    # ---- 源码级（无 Qt 也能跑）----
    assert not re.search(r"LABEL_COL_W\b", src.replace("LABEL_COL_MIN_W", "X")), \
        "标签列宽度不该再有写死一个数的常量（见 LABEL_COL_MIN_W 的说明）"
    assert "_grow_label_col" in src and "_label_text_w" in src, \
        "标签列宽度必须按字体量出来"
    m = re.search(r"SWATCH_W, SWATCH_H = \d+, (\d+)", src)
    assert m, "找不到色块尺寸常量"
    assert int(m.group(1)) >= 30, \
        "色块兜底高度要跟输入框一个量级（33 左右），不能比别人矮一截"
    # ⚠️ 色块高度不许写死：输入框多高是"样式 + 字号"决定的（实测同是这个程序量到过
    #    27/34/40），写死就会在换主题字体/字号的机器上又变成"行距一行大一行小"。
    assert "input_row_height" in src, \
        "色块高度要按当前样式量出来（input_row_height），写死会换机器就不齐"
    assert "setFixedSize(SWATCH_W, self._input_h)" in src, \
        "_init_swatch 要用量出来的行高，别用常量"

    try:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtWidgets import QApplication, QComboBox, QFormLayout
        from PyQt5.QtGui import QFontMetrics
        _has_qt = True
    except Exception:
        _has_qt = False
    if not _has_qt:
        print("PANEL LAYOUT METRICS TEST PASS（无 Qt：仅源码级）")
        return

    app = _qapp()
    from ppt_timer.window import TimerWindow
    from ppt_timer.settings_dialog import SettingsDialog
    _home_old, _home_tmp = _isolate_home()      # 别读/写用户的真实配置（见 _isolate_home）
    w = TimerWindow(with_tray=False)
    w.engine._timer.stop()
    w.engine._poll.stop()
    d = SettingsDialog(w)
    d.show()
    app.processEvents()
    d.resize(d.sizeHint())      # 同下：量之前撑到自然尺寸，否则量到的是被压扁的假几何
    app.processEvents()
    try:
        # ① 任何标签都不许被裁（按实际字体算，与字体/主题无关）
        assert d._labels, "面板里没有标签？"
        widths = set()
        for lbl in d._labels:
            fm = QFontMetrics(lbl.font())
            need = fm.horizontalAdvance(lbl.text())
            got = lbl.width()
            assert need <= got, "标签「%s」被裁：需要 %dpx，只有 %dpx" % (
                lbl.text(), need, got)
            widths.add(got)
        assert len(widths) == 1, "所有标签必须等宽（否则右对齐后字段左边界不齐）：%s" % widths
        tabw = widths.pop()
        assert tabw >= 104, "标签列宽异常：%d" % tabw

        # ② 各页的字段左边界一致（x 相同）
        def _field_x(item):
            """取表单字段的 x：字段可能是控件，也可能是"滑杆 + 数值"这类组合布局。"""
            if item is None:
                return None
            wd = item.widget()
            if wd is not None:
                return wd.geometry().x()
            lay = item.layout()
            return lay.geometry().x() if lay is not None else None

        xs = {}
        for i in range(d.tabs.count()):
            d.tabs.setCurrentIndex(i)
            app.processEvents()
            pg = d.tabs.currentWidget()
            top = pg.layout().itemAt(0)
            form = top.layout() if top is not None else None
            if not isinstance(form, QFormLayout):
                continue                     # 「按 PPT 配时长」页不是表单结构
            for r in range(form.rowCount()):
                x = _field_x(form.itemAt(r, QFormLayout.FieldRole))
                if x is not None:
                    xs.setdefault(d.tabs.tabText(i), set()).add(x)
        for tab, s in xs.items():
            assert len(s) == 1, "「%s」页里控件的左边界不一致：%s" % (tab, sorted(s))

        # ③ 「外观」页的色块行不许比输入框行矮（行距会一行大一行小）
        d.tabs.setCurrentIndex(1)
        app.processEvents()
        pg = d.tabs.currentWidget()
        form = pg.layout().itemAt(0).layout()
        rows = []
        for r in range(form.rowCount()):
            it = form.itemAt(r, QFormLayout.FieldRole)
            wd = it.widget() if it is not None else None
            if wd is not None and wd.height() > 0:
                rows.append((type(wd).__name__, wd.height()))
        assert rows, "「外观」页没量到行"
        # ⚠️ 只比"色块高度 vs 输入控件的自然高度"，**不比布局后的实际高度**：
        #    离屏平台的屏幕只有 800x600，对话框会被钳到 400 高（自然高 459），
        #    各行被压缩/拉伸多少随环境变 —— 实测同一份代码量到过 27/34/40 三种值，
        #    拿实际高度断言会随环境乱抖（本测试原来就是这么写的，换个跑法就红）。
        #    真正要守的设计规则是：色块钉死的高度 == 当前样式下输入控件的自然高度。
        ref_h = QComboBox(d).sizeHint().height()
        sw = [h for _t, h in rows if _t == "QPushButton"]
        assert sw, "「外观」页没量到色块行"
        assert all(h == d._input_h for h in sw), \
            "色块高度 %s 应当等于面板量出来的输入行高度 %d" % (sw, d._input_h)
        assert abs(d._input_h - ref_h) <= 2, \
            ("色块用的行高 %d 与当前样式下输入控件的自然高度 %d 对不上："
             "QFormLayout 的行距会一行大一行小" % (d._input_h, ref_h))
    finally:
        d.close()
        w.close()
        _restore_home(_home_old, _home_tmp)
    print("PANEL LAYOUT METRICS TEST PASS（标签列 %dpx、字段左边界各页一致、行高齐；"
          "当前应用字体 %s %.1fpt）" % (tabw, app.font().family(),
                                        app.font().pointSizeF()))


def test_blink_times():
    """预警闪烁次数：WARN 只闪 BLINK_TIMES 次即停，OVERTIME 一直闪（用户要求）。"""
    # 次数与节奏：N 次 × 2 个半周期；UI 每 500ms 翻一次
    assert BLINK_TIMES == 7, "预警应闪 7 次（用户 2026-09-16 定稿）"
    assert BLINK_TICKS_PER_TIME == 2, "一次闪 = 变暗 + 变亮"
    assert blink_tick_limit(NORMAL) == 0, "正常状态不闪"
    assert blink_tick_limit(WARN) == 7 * 2, "预警闪 7 次后停"
    assert blink_tick_limit(OVERTIME_L) is None, "超时持续闪（不自己停）"
    # 未知级别按"不闪"处理，免得误开一个停不下来的闪烁
    assert blink_tick_limit(99) == 0
    assert blink_tick_limit(None) == 0

    # 按 window._toggle_blink 的同一套逻辑模拟：先翻转，再判是否继续
    def run(level, max_ticks=500):
        limit = blink_tick_limit(level)
        on, ticks = True, 0
        while ticks < max_ticks:
            ticks += 1
            on = not on
            if not blink_should_continue(limit, ticks):
                on = True                 # 停下来必须停在"亮"上（与 UI 一致）
                return ticks, on, True    # (半周期数, 结束时是否亮, 是否已停)
        return ticks, on, False

    ticks, on, stopped = run(WARN)
    expect = BLINK_TIMES * BLINK_TICKS_PER_TIME
    assert (ticks, on, stopped) == (expect, True, True), \
        "预警应在第 %d 个半周期停下并停在亮色" % expect
    assert ticks // BLINK_TICKS_PER_TIME == BLINK_TIMES, \
        "刚好闪 %d 次" % BLINK_TIMES
    # 停在亮色 = 颜色回到预警色（而不是卡在暗色，看着像坏了）
    assert on is True

    ticks, on, stopped = run(OVERTIME_L)
    assert not stopped and ticks == 500, "超时不会被次数停掉"

    # 源码级守住接线（本机无 Qt，跑不起窗口）
    root = Path(__file__).resolve().parent.parent
    src = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")
    assert "blink_tick_limit" in src and "blink_should_continue" in src, \
        "窗口没用上闪烁次数控制"
    for name in ("_start_blink", "_stop_blink", "_toggle_blink"):
        assert re.search(r"\bdef %s\b" % name, src), "缺少 %s" % name
    toggle = src.split("def _toggle_blink", 1)[1].split("\n    def ", 1)[0]
    assert "blink_should_continue" in toggle and "self._blink.stop()" in toggle, \
        "闪够次数后要停表"
    assert "self._blink_on = True" in toggle, "停下来要停在亮色上"
    assert "setInterval(500)" in src, "闪烁节奏仍是 500ms 一次"
    print("BLINK TIMES TEST PASS（预警闪 %d 次后停，超时持续闪）" % BLINK_TIMES)


def test_fullscreen_timing_flow():
    """完整时序（默认规则）：退出全屏复位、进入全屏从 0 重新计时。

    直接用 wps_monitor.fullscreen_action + TimerCore（都是纯 Python），
    把 engine._on_poll 的整套行为在无 Qt 环境下复现出来，
    包括"按 PPT 文件名换用不同时长"这一段。
    """
    import time
    from ppt_timer.core import IDLE, RUNNING

    core = TimerCore()
    core.set_warn(10 * 1000)
    global_min = 5                                     # 全局默认时长（分钟）
    default_ms = global_min * 60000
    core.set_target(default_ms)
    entries = [{"name": "语文课件.pptx", "target_min": 45}]

    class FakeEngine:
        """复现 engine._on_poll + window._resolve_target_ms 的组合行为。"""

        def __init__(self):
            self.core = core
            self.prev_full = None
            self.doc_key = None

        def resolve(self, doc):
            m = match_ppt_target(entries, doc)
            return m * 60000 if m else default_ms

        def _may_retarget(self):
            """与 engine.TimerEngine._may_retarget 一致：idle 直接换，计时中只在刚开场补。"""
            if self.core.state == IDLE:
                return True
            return self.core.elapsed() < 3000

        def poll(self, full, doc=None):
            action = fullscreen_action(self.core.state, self.prev_full, full)
            if full != self.prev_full:
                self.prev_full = full
            # 与 engine._on_poll 一致：文档变了（含编辑态切标签页）就更新时长
            if doc and doc != self.doc_key:
                self.doc_key = doc
                if self._may_retarget():
                    self.core.set_target(self.resolve(doc))
            if action == ACTION_RESET_START:
                self.core.set_target(self.resolve(doc))
                self.core.reset()
                self.core.start()
            elif action == ACTION_RESET:
                self.core.reset()
            elif action == ACTION_START:
                self.core.set_target(self.resolve(doc))
                self.core.start()
            return action

    fe = FakeEngine()

    # ① 首次探测就在放映中 -> 直接开始，并按"这份 PPT 的时长"计时
    act = fe.poll(True, "语文课件.pptx")
    assert act == ACTION_START, act
    assert core.state == RUNNING and core.target_ms == 45 * 60000, core.target_ms
    time.sleep(0.05)
    assert core.elapsed() > 0

    # ② 轮询持续进行（全屏状态没变）-> 绝不会被反复清零
    for _ in range(3):
        assert fe.poll(True, "语文课件.pptx") == "none"
    time.sleep(0.05)
    t1 = core.elapsed()
    assert t1 > 0.05, "状态没变时不许清零：%r" % t1

    # ③ 退出全屏 -> 复位清零（这一场到此结束）
    assert fe.poll(False) == ACTION_RESET
    assert core.state == IDLE and core.elapsed() < 0.02, core.elapsed()

    # ④ 再次全屏同一份 -> 从 0 重新计时（不再"接着上次走"）
    act = fe.poll(True, "语文课件.pptx")
    assert act == ACTION_RESET_START and core.state == RUNNING
    assert core.elapsed() < 0.02, "应重新从 0 计时：%r" % core.elapsed()
    time.sleep(0.05)
    assert core.elapsed() > 0

    # ⑤ 换成没配过时长的 PPT -> 回到全局默认时长
    fe.poll(False)
    fe.poll(True, "英语课件.pptx")
    assert core.target_ms == default_ms, core.target_ms
    assert core.state == RUNNING

    # ⑥ 进全屏那一刻还没读到文件名 -> 先用默认时长；
    #    随后读到文件名 -> 补上这份 PPT 的时长，且**不清零**已经跑起来的时间
    fe.poll(False)
    fe.poll(True, None)
    assert core.target_ms == default_ms
    assert core.state == RUNNING
    time.sleep(0.05)
    before = core.elapsed()
    fe.poll(True, "语文课件.pptx")
    assert core.target_ms == 45 * 60000, core.target_ms        # 补上了
    assert core.elapsed() >= before, "补时长不能把跑过的时间清零"

    # ⑦ 连按几次"退出全屏"也不会出错（幂等）
    assert fe.poll(False) == ACTION_RESET
    assert fe.poll(False) == "none"
    assert core.state == IDLE

    # ⑧ 编辑态（未全屏）在多个 PPT 标签页之间切换 -> 计时器立刻跟着换时长
    #    场景来自用户反馈：一个 WPS 窗口开了 3 个 PPT，点哪个标签就按哪份的时长显示
    assert core.state == IDLE
    fe.poll(False, "语文课件.pptx")            # 切到配过 45 分钟的标签
    assert core.target_ms == 45 * 60000, core.target_ms
    assert core.elapsed() < 0.02, "编辑态切标签不该开始计时"
    fe.poll(False, "英语课件.pptx")            # 切到没配过的标签 -> 回到默认时长
    assert core.target_ms == default_ms, core.target_ms
    assert core.state == IDLE
    fe.poll(False, "语文课件.pptx")            # 再切回来 -> 又是 45 分钟
    assert core.target_ms == 45 * 60000, core.target_ms
    # 同一份文件重复轮询不会反复改动（幂等）
    fe.poll(False, "语文课件.pptx")
    assert core.target_ms == 45 * 60000, core.target_ms

    # ⑨ 正在计时（>3s）时切标签：不许动这一场的时长（不能中途换掉别人正在看的时间）
    fe.poll(True, "语文课件.pptx")
    assert core.state == RUNNING and core.target_ms == 45 * 60000
    time.sleep(0.05)
    core._accum_ms = 10 * 1000                 # 假装已经跑了 10 秒
    fe.poll(True, "英语课件.pptx")
    assert core.target_ms == 45 * 60000, "计时中切标签不能改时长：%r" % core.target_ms
    assert core.state == RUNNING
    fe.poll(False)
    print("FULLSCREEN TIMING FLOW TEST PASS")


def test_round22_fullscreen_audit_fixes():
    """一轮全量审查（重点看全屏链路）修掉的几处，逐条钉住。

    四块：
      ① **文档识别**（全屏链路的大脑）：页码里的斜杠与「第 N 页，共 M 页」不能把
         文件名切坏 —— 切坏了的表现是"按文件名配的时长**静默失效**"（托盘提示还
         照样写着会用那个时长，最难查）；WPS 文字/表格的标题不是放映文档，**放映态
         也不能认**（弱识别在放映时也会被采纳，缺了这道判断就会误命中同主干的项）。
      ② **提示音**：音量 0 = 真静音 —— 没有音量参数的播放器（aplay）必须被跳过，
         否则用户把滑杆拖到 0 它照样出声，与我们写在面板上的承诺相反。
      ③ **配置**：顶层不是对象时整个忽略；归一化后为空的名字是死条目，要滤掉。
      ④ **全屏链路实跑**：假 monitor + 真 TimerEngine/TimerWindow，验证轮询在
         engine 构造时就启动（不依赖 set_autostart 被调用过）、进出全屏、切文档、
         以及"不计时"的文档。
    """
    import ppt_timer.sound as snd
    from ppt_timer.core import RUNNING, IDLE

    # ---- ① 文档识别 ----
    # 页码里的斜杠：文件名里不可能出现 "/"，所以标题里的斜杠只可能来自路径或页码，
    # 原来一律当路径边界 —— "3 / 12 - 语文课件.pptx" 被切成 "12 - 语文课件.pptx"。
    for title, want in (("3 / 12 - 语文课件.pptx", "语文课件.pptx"),
                        ("3/12 - 语文课件.pptx", "语文课件.pptx"),
                        ("第 3 页，共 12 页 - 语文课件.pptx", "语文课件.pptx"),
                        ("第 3 页 / 共 12 页 - 语文课件.pptx", "语文课件.pptx"),
                        ("第 3 页 共 12 页 - 语文课件.pptx", "语文课件.pptx"),
                        ("第 3 页 - 语文课件.pptx", "语文课件.pptx"),
                        ("slide 4 - 语文课件.pptx", "语文课件.pptx")):
        assert document_key(title) == want, \
            "标题 %r 该认出 %r，实际 %r（带页码的标题认不出 -> 按文件名配的时长就失效了）" \
            % (title, want, document_key(title))
    # 修好之后，配置真的能命中了
    assert match_ppt_target([{"name": "语文课件.pptx", "target_min": 45}],
                            document_key("3 / 12 - 语文课件.pptx")) == 45
    # 年份与路径前缀不能被误当页码
    assert document_key("2024/2025 学年总结.pptx") == "2024/2025 学年总结.pptx"
    assert document_key("/home/x/课件/语文课件.pptx") == "语文课件.pptx"
    assert document_key("C:\\课件\\语文课件.pptx") == "语文课件.pptx"

    # WPS 文字 / 表格的标题：不是放映文档（编辑态与放映态都不认）
    for title in ("报告.docx - WPS 文字", "成绩.xlsx - WPS 表格",
                  "数据.et - WPS 表格", "说明.txt - 记事本"):
        k, c = parse_document(title)
        assert k is None, "%r 是 WPS 文字/表格，不是放映文档：%r" % (title, k)
        assert usable_document(k, c, True) is None, \
            "放映态（full=True）弱识别也会被采纳，所以这道判断必须在 parse_document 里"
    assert document_key("语文课件.pptx - WPS 演示") == "语文课件.pptx"     # 演示文稿不受影响
    assert document_key("讲义.pdf - WPS 演示") == "讲义.pdf"             # pdf 仍是放映格式

    # 通用名 / 纯数字：不是身份
    for title in ("WPS 演示", "无标题", "未命名1", "untitled", "12345", "演示文稿2"):
        assert document_key(title) is None, "%r 不是有效的文档身份" % (title,)

    # ---- ② 提示音：音量 0 = 真静音 ----
    captured = []

    class _CapProc:
        def __init__(self, cmd):
            self.args = cmd
        def poll(self):
            return 0
        def terminate(self):
            pass
        def wait(self, timeout=None):
            pass
        def kill(self):
            pass

    _ow, _op, _ou = snd.shutil.which, snd.subprocess.Popen, snd._paplay_usable
    _ov = snd.get_volume()
    try:
        wav = os.path.join(presets_dir(), "ding.wav")
        assert os.path.isfile(wav), wav

        # 音量 0 + 只有 aplay（它没有任何音量选项）-> 必须**完全不播**
        snd.shutil.which = lambda n: "/usr/bin/aplay" if n == "aplay" else None
        snd.subprocess.Popen = lambda cmd, **kw: (captured.append(list(cmd)), _CapProc(cmd))[1]
        snd._paplay_usable = lambda: False
        snd.set_volume(0)
        captured.clear()
        assert SoundPlayer().play(wav) is False, \
            "音量 0 时把音频交给 aplay 会照样出声；这里必须判成「播不了」"
        assert captured == [], "音量 0 不该真的起播放进程：%r" % (captured,)

        # 音量 0 + pulse 在 -> 用 paplay --volume=0（真静音）
        snd.shutil.which = lambda n: ("/usr/bin/" + n) if n in ("paplay", "aplay", "play") else None
        snd._paplay_usable = lambda: True
        captured.clear()
        assert SoundPlayer().play(wav) is True
        assert captured[-1][:2] == ["/usr/bin/paplay", "--volume=0"], captured[-1]

        # 音量 >0：aplay 仍是合法兜底（没有 pulseaudio 的环境里至少还有声音）
        snd.set_volume(80)
        snd._paplay_usable = lambda: False
        captured.clear()
        assert SoundPlayer().play(wav) is True
        assert captured[-1] == ["/usr/bin/aplay", wav], captured[-1]
    finally:
        snd.shutil.which, snd.subprocess.Popen, snd._paplay_usable = _ow, _op, _ou
        snd.set_volume(_ov)

    # 目录不是音频文件：os.path.exists 对目录也为真，会把目录塞给播放器
    import tempfile as _tf
    assert SoundPlayer(lambda p: None, lambda p: None).play(_tf.gettempdir()) is False

    # ---- ③ 配置 ----
    tmpc = Path(tempfile.mkdtemp(prefix="round22-"))
    try:
        p = tmpc / "config.json"
        # 顶层是数组：json.load 不报错，而 dict.update 会把它当"键值对序列"照单全收
        p.write_text('[["sessions", "abc"]]', encoding="utf-8")
        assert isinstance(Config(str(p)).get("sessions"), list), \
            "顶层不是对象的配置必须整个忽略，不能被 update 当键值对塞进来"
        p.write_text('[1, 2, 3]', encoding="utf-8")
        assert isinstance(Config(str(p)).get("sessions"), list)
        # 归一化后为空的名字：与任何文档都匹配不上，是死条目
        got = list(iter_ppt_targets([{"name": "--------", "target_min": 10},
                                     {"name": "视频.pptx", "target_min": 0}]))
        assert got == [("视频.pptx", 0)], got
        assert clean_ppt_targets([{"name": "--------", "target_min": 10}]) == []
    finally:
        shutil.rmtree(str(tmpc), ignore_errors=True)

    # ---- ④ 全屏链路实跑 ----
    _qapp()                     # 建窗口前先拿到（并复用）唯一的 QApplication
    old_home, home_tmp = _isolate_home()
    try:
        # 隔离出来的 HOME 里先写好配置 —— TimerWindow 启动时读的就是这一份
        cfgdir = Path(home_tmp) / ".config" / "ppt_timer"
        cfgdir.mkdir(parents=True, exist_ok=True)
        (cfgdir / "config.json").write_text(json.dumps({
            "target_ms": 300000,
            "ppt_targets": [{"name": "语文课件.pptx", "target_min": 45}],
        }, ensure_ascii=False), encoding="utf-8")

        from ppt_timer.engine import TimerEngine

        # 轮询必须在 engine 构造时就启动：它是文档识别的唯一来源，
        # 不能等到 set_autostart 被调到（哪条初始化路径漏了就会静默失效）
        e0 = TimerEngine()
        if e0._monitor.available:
            assert e0._poll.isActive(), \
                "只要 X11 探测可用，全屏轮询就该在 engine 构造时跑起来"

        from ppt_timer.window import TimerWindow
        w = TimerWindow(with_tray=False)
        eng = w.engine

        class _FakeMon:
            available = True
            full = False
            doc = None
            confident = True

            def probe(self):
                return self.full, self.doc, self.confident

        fm = _FakeMon()
        eng._monitor = fm

        # (1) 首次探测就在全屏 -> 直接开始 + 用这份 PPT 的时长
        fm.full, fm.doc = True, "语文课件.pptx"
        eng._on_poll()
        assert eng.state == RUNNING and eng.target_ms == 45 * 60000, eng.target_ms

        # (2) 全屏状态没变时，连着轮询绝不能把计时清零
        eng._core._start -= 4000                  # 假装已经跑了 4 秒
        for _ in range(5):
            eng._on_poll()
        assert eng.state == RUNNING and eng.elapsed_ms > 3500, \
            "轮询每 800ms 一次，状态没跳变就不许清零：%r" % eng.elapsed_ms

        # (3) 退出全屏 -> 复位，并记下这一场
        n0 = len(w.config.get("sessions", []))
        fm.full = False
        eng._on_poll()
        assert eng.state == IDLE
        assert len(w.config.get("sessions", [])) - n0 == 1, "退出全屏该记一条场次"

        # (4) 关掉自动开始：不自动计时，但按文件名配的时长**仍要生效**
        w.set_autostart(False)
        eng.reset()
        fm.full, fm.doc = True, "语文课件.pptx"
        eng._on_poll()
        assert eng.state == IDLE, "关掉自动开始就不该自动计时"
        assert eng.target_ms == 45 * 60000, \
            "「按文件名配的时长」与「自动开始」是两个独立功能：%r" % eng.target_ms
        w.set_autostart(True)

        # (5) 计时中切文档：开场 3 秒内补一次，超过 3 秒绝不打断
        eng.reset()
        fm.full, fm.doc = False, "语文课件.pptx"
        eng._on_poll()
        eng.start()
        fm.doc = "数学复习.pptx"
        eng._on_poll()
        assert eng.target_ms == 300000, "开场 3 秒内可以补时长：%r" % eng.target_ms
        eng._core._start -= 6000
        fm.doc = "语文课件.pptx"
        eng._on_poll()
        assert eng.target_ms == 300000, \
            "已经跑了 6 秒，切文档不能改这一场的时长：%r" % eng.target_ms
        assert eng.state == RUNNING
        eng.reset()

        # (6) 「不计时」的 PPT：浮窗固定 00:00、不预警不超时，复位后仍是 00:00
        w.config.set("ppt_targets", [{"name": "视频片段.pptx", "target_min": 0}],
                     persist=False)
        fm.full, fm.doc = False, "视频片段.pptx"
        eng._on_poll()
        eng.start()
        eng._core._start -= 900000                # 跑了 15 分钟
        w._update_display()
        assert eng.no_limit is True and eng.warning_level == 0
        assert w.label.text() == "00:00", "不计时：浮窗固定 00:00，不走字"
        eng.reset()
        w._update_display()
        assert eng.no_limit is True and w.label.text() == "00:00", \
            "no_limit 跟的是「这份文档」而不是「这一场」，复位后不能清掉"
        w.config.set("ppt_targets", [], persist=False)
    finally:
        _restore_home(old_home, home_tmp)

    print("ROUND22 FULLSCREEN AUDIT TEST PASS")


def _zbar_decode(path):
    """用系统自带的 libzbar 解码一张图里的二维码，返回内容列表。

    本机没有 pyzbar / cv2 这些 python 绑定，但 libzbar.so.0 是有的，直接用 ctypes
    调 C API 即可（见 build/prep/decode_qr.py）。

    ⚠️ 只有"**库不存在**"才返回 None（调用方据此跳过这一段的校验）；
    图片本身读不出来/解不出来一律**照常抛出去** —— 如果把整个解码过程都包在
    try 里返回 None，那么"素材被替换成一张坏图"也会被当成"本机没装 libzbar"
    静默跳过，等于这个校验白做。
    """
    try:
        import ctypes
        import ctypes.util
        from PIL import Image
    except Exception:
        return None
    zb = None
    for name in ("libzbar.so.0", "libzbar.so", "zbar"):
        try:
            zb = ctypes.CDLL(ctypes.util.find_library(name) or name)
            break
        except OSError:
            continue
    if zb is None:
        return None
    for fn in ("zbar_image_scanner_create", "zbar_image_create", "zbar_scan_image",
               "zbar_image_scanner_get_results", "zbar_symbol_set_first_symbol",
               "zbar_symbol_get_data"):
        if not hasattr(zb, fn):
            return None                     # 版本对不上 -> 当作"不可用"，别误报

    zb.zbar_image_scanner_create.restype = ctypes.c_void_p
    zb.zbar_image_create.restype = ctypes.c_void_p
    zb.zbar_image_scanner_get_results.restype = ctypes.c_void_p
    zb.zbar_symbol_set_first_symbol.restype = ctypes.c_void_p
    zb.zbar_image_first_symbol.restype = ctypes.c_void_p
    zb.zbar_symbol_get_data.restype = ctypes.c_char_p
    zb.zbar_symbol_get_data_length.restype = ctypes.c_int
    zb.zbar_symbol_next.restype = ctypes.c_void_p

    im = Image.open(path).convert("L")
    w, h = im.size
    buf = im.tobytes()
    sc = zb.zbar_image_scanner_create()
    zb.zbar_image_scanner_set_config(ctypes.c_void_p(sc), 64, 0, 1)   # QRCODE/ENABLE
    img = zb.zbar_image_create()
    zb.zbar_image_set_format(ctypes.c_void_p(img), ctypes.c_ulong(0x30303859))  # 'Y800'
    zb.zbar_image_set_size(ctypes.c_void_p(img), w, h)
    cbuf = ctypes.create_string_buffer(buf, len(buf))
    zb.zbar_image_set_data(ctypes.c_void_p(img), cbuf, len(buf), None)
    zb.zbar_scan_image(ctypes.c_void_p(sc), ctypes.c_void_p(img))

    out = []
    ss = zb.zbar_image_scanner_get_results(ctypes.c_void_p(sc))
    if not ss:
        ss = zb.zbar_image_first_symbol(ctypes.c_void_p(img))
    sym = zb.zbar_symbol_set_first_symbol(ctypes.c_void_p(ss)) if ss else None
    while sym:
        n = zb.zbar_symbol_get_data_length(ctypes.c_void_p(sym))
        d = zb.zbar_symbol_get_data(ctypes.c_void_p(sym))
        out.append(d[:n].decode("utf-8", "replace"))
        sym = zb.zbar_symbol_next(ctypes.c_void_p(sym))
    return out


def test_round23_donate_page():
    """打赏页（v1.15.0 新增功能）：请我喝杯咖啡 + 微信 / 支付宝收款码。

    这类"贴两张图"的功能看着最没技术含量，实际风险恰恰在图上，所以本测试钉三件事：

      ① **素材是不是"真的能扫"**：海报原图里二维码四周的白边不保证够 4 个模块
         （ISO/IEC 18004 的最低要求），白边不够时扫码时好时坏；而且设置面板在深色
         主题下运行时，码的外侧会紧贴深色背景。所以素材是"裁出码本身 + 合成白边"
         的做法，这里**用系统自带 libzbar 真解一次码**，把"看着像二维码"变成
         "确实能解出收款地址"；还要断言缩到面板内显示的尺寸（QR_SIZE）也解得出来 ——
         用户手机上扫的就是屏幕上那个尺寸。
      ② **素材缺失必须降级**：有人手工删了 assets 时本页要退化成一行说明。
         这些代码全跑在 Qt 槽里，抛异常 = abort（程序直接消失），不是"少个图标"。
      ③ **保存要原样复制**：不能读进 QPixmap 再 save 一遍 —— 二次编码会重采样，
         静默区和模块边界都可能被抹糊。断言保存结果与素材**逐字节相同**。
    """
    root = Path(__file__).resolve().parent.parent
    sd = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")
    code = re.sub(r'"""(?:.|\n)*?"""', "", sd)
    code = re.sub(r"^[ \t]*#.*$", "", code, flags=re.M)

    # ---- ① 源码级：页面/交互都在，且"打赏"必须是最后一个选项卡 ----
    for name in ("_build_donate_page", "_build_qr_col", "_qr_path",
                 "_save_qr", "_show_qr_big"):
        assert re.search(r"\bdef %s\b" % name, code), "设置面板缺少 %s" % name
    assert "qr_entries" in code, "打赏页该走 donate.qr_entries（只列真实存在的素材）"
    assert "shutil.copyfile" in code, "保存要原样复制素材，不能重新编码"
    assert "_ClickableLabel" in code, "二维码要能点开看大图"
    assert code.index("addTab(self._build_donate_page()") > \
        code.index("addTab(self._build_ppt_page()"), \
        "「打赏」页要追加在最后：单测里用固定下标取「外观」(1)/「提示音」(2)，" \
        "插到中间会让那些用例悄悄量到别的页"

    # ---- ② donate.py 的纯逻辑（Qt-free，必须能单独测）----
    from ppt_timer import donate as dn
    assert len(dn.QRCODES) == 2, "打赏页固定放微信 + 支付宝两个码"
    labels = [x[0] for x in dn.QRCODES]
    assert labels == ["微信", "支付宝"], "两个码的顺序/名字：%r" % labels
    for _lb, _fn, color in dn.QRCODES:
        assert re.match(r"^#[0-9A-Fa-f]{6}$", color), "品牌色该是 #RRGGBB：%r" % color
    ents = dn.qr_entries()
    assert len(ents) == 2, "两个收款码素材都该在（实际 %d 个）" % len(ents)
    for label, path, _color in ents:
        assert os.path.isfile(path), "%s 的素材不存在：%s" % (label, path)
    _assets_old = dn.ASSETS_DIR
    try:
        dn.ASSETS_DIR = os.path.join(_assets_old, "__not_here__")
        assert dn.qr_entries() == [], \
            "素材目录不存在时必须返回空列表（面板据此降级），而不是给出无效路径"
    finally:
        dn.ASSETS_DIR = _assets_old

    # ---- ③ 素材真的能扫（含缩到面板显示尺寸）----
    decoded = {}
    for label, path, _c in ents:
        res = _zbar_decode(path)
        if res is None:
            print("（本机没有 libzbar 或 PIL：跳过「素材能扫」一段）")
            decoded = None
            break
        assert res, "%s 的二维码解不出来（素材不可用）：%s" % (label, path)
        decoded[label] = res[0]
    if decoded:
        assert len(set(decoded.values())) == 2, "两个码必须解出不同内容：%r" % decoded
        for label in decoded:
            assert decoded[label].startswith(("http", "wxp://", "HTTPS://")), \
                "%s 解出来的不像收款地址：%r" % (label, decoded[label])
        # 缩到"面板里显示的那个尺寸"也必须解得出来 —— 用户扫的就是屏幕上这么大
        try:
            from PIL import Image as _Img
            from ppt_timer.settings_dialog import QR_SIZE
            for label, path, _c in ents:
                small = os.path.join(tempfile.mkdtemp(prefix="qr-small-"), "s.png")
                _Img.open(path).convert("L").resize(
                    (QR_SIZE, QR_SIZE), _Img.LANCZOS).save(small)
                res = _zbar_decode(small)
                assert res, "%s 的码缩到 %dpx 就扫不出来了（屏幕上就显示这么大）" % (
                    label, QR_SIZE)
        except ImportError:
            print("（没有 PIL / 没 Qt：跳过「缩小后仍能扫」一段）")

    # ---- ④ 真建面板：两码并排、点得动、保存是逐字节复制、缺素材不崩 ----
    try:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtWidgets import QApplication, QFormLayout, QPushButton, QLabel
        _has_qt = True
    except Exception:
        _has_qt = False
    if not _has_qt:
        print("ROUND23 DONATE PAGE TEST PASS（无 Qt：源码级 + 素材解码）")
        return

    app = _qapp()
    from ppt_timer.window import TimerWindow
    from ppt_timer import settings_dialog as sdmod
    from ppt_timer.settings_dialog import SettingsDialog, QR_SIZE

    _home_old, _home_tmp = _isolate_home()
    w = d = d2 = None
    try:
        w = TimerWindow(with_tray=False)
        w.engine._timer.stop()
        w.engine._poll.stop()
        d = SettingsDialog(w)
        d.show()
        app.processEvents()
        d.resize(d.sizeHint())          # 离屏被钳到屏幕 2/3，先撑开再量（见顶部说明）
        app.processEvents()

        idx = d.tabs.count() - 1
        assert d.tabs.tabText(idx) == "打赏", \
            "打赏页该是最后一个选项卡（实际 %r）" % d.tabs.tabText(idx)
        d.tabs.setCurrentIndex(idx)
        app.processEvents()
        pg = d.tabs.currentWidget()

        # 它不是"表单页"（没有"标签 + 字段"的行）—— 版面守卫会据此跳过它，
        # 这也是它能用居中大图而不用 _add_field 的原因
        top = pg.layout().itemAt(0)
        assert not isinstance(top.layout(), QFormLayout), \
            "打赏页不该做成表单页（它是居中内容页，不是「标签 + 字段」）"

        imgs = pg.findChildren(sdmod._ClickableLabel)
        assert len(imgs) == 2, "该有两个二维码图（实际 %d）" % len(imgs)
        assert imgs[0].y() == imgs[1].y(), "两个码要并排（同一水平线）"
        assert imgs[0].x() < imgs[1].x(), "两个码要左右排开，而不是叠在一起"
        assert imgs[1].x() + imgs[1].width() <= pg.width(), \
            "两个码超出了页面宽度，会被裁掉（面板最小宽 %d）" % d.minimumWidth()
        for im in imgs:
            assert im.width() == QR_SIZE, "二维码显示尺寸该是 %d（实际 %d）" % (
                QR_SIZE, im.width())
            pm = im.pixmap()
            assert pm is not None and not pm.isNull(), "二维码图没读出来"

        saves = [b for b in pg.findChildren(QPushButton) if b.text() == "保存…"]
        assert len(saves) == 2, "每个码下面各有一个「保存…」（实际 %d）" % len(saves)
        assert saves[0].width() == saves[1].width(), "两个保存按钮要等宽才看着齐"

        # 点一下要能弹大图（把弹窗换成记录，免得模态对话框把测试卡住）
        from PyQt5.QtCore import Qt as _Qt
        from PyQt5.QtCore import QPoint, QEvent
        from PyQt5.QtGui import QMouseEvent
        seen = []
        d._show_qr_big = lambda lb: seen.append(lb)
        ev = QMouseEvent(QEvent.MouseButtonRelease, QPoint(5, 5),
                         _Qt.LeftButton, _Qt.LeftButton, _Qt.NoModifier)
        app.sendEvent(imgs[0], ev)
        assert len(seen) == 1 and seen[0] in ("微信", "支付宝"), \
            "点二维码该弹出对应的大图（实际 %r）" % seen

        # 保存 = 原样复制（逐字节相同）
        out_png = os.path.join(_home_tmp, "saved_qr.png")

        class _FakeFD:
            @staticmethod
            def getSaveFileName(*_a, **_k):
                return out_png, ""

        msgs = []
        _orig_fd, _orig_notify = sdmod.QFileDialog, sdmod.notify
        try:
            sdmod.QFileDialog = _FakeFD
            sdmod.notify = lambda *a, **k: msgs.append(a[1] if len(a) > 1 else "")
            d._save_qr(ents[0][0])
        finally:
            sdmod.QFileDialog, sdmod.notify = _orig_fd, _orig_notify
        assert os.path.isfile(out_png), "保存没生成文件（提示：%r）" % msgs
        with open(out_png, "rb") as f1, open(ents[0][1], "rb") as f2:
            assert f1.read() == f2.read(), \
                "保存必须是**原样复制**素材：重新编码会重采样，把静默区和模块边界抹糊"

        # 素材缺失 -> 降级，不抛异常（槽里抛异常 = 整个程序消失）
        _orig_entries = sdmod.qr_entries
        try:
            sdmod.qr_entries = lambda: []
            d2 = SettingsDialog(w)
            assert d2.qr_entries == [], "缺素材时列表该为空"
            pg2 = d2.tabs.widget(d2.tabs.count() - 1)
            assert not pg2.findChildren(sdmod._ClickableLabel), \
                "缺素材时不该再建二维码控件"
            texts = [lb.text() for lb in pg2.findChildren(QLabel)]
            assert any("素材缺失" in t for t in texts), \
                "缺素材时要有一行说明，而不是空白页：%r" % texts
            msgs2 = []
            _orig_notify2 = sdmod.notify
            try:
                sdmod.notify = lambda *a, **k: msgs2.append(a[1] if len(a) > 1 else "")
                d2._save_qr("微信")        # 不该抛
            finally:
                sdmod.notify = _orig_notify2
            assert msgs2, "缺素材时点保存该给出提示，而不是静默失败"
            d2.close()
        finally:
            sdmod.qr_entries = _orig_entries
    finally:
        for x in (d2, d, w):
            try:
                if x is not None:
                    x.close()
            except Exception:
                pass
        _restore_home(_home_old, _home_tmp)

    print("ROUND23 DONATE PAGE TEST PASS（两码并排 %dpx、点击弹大图、保存逐字节一致、"
          "素材可解码、缺素材降级不崩）" % QR_SIZE)


def test_round24_about_tabs_color():
    """对外版收尾三件（v1.15.1，用户要求）：

      ① 「关于」里不许出现内部门组名 —— 这是对外版本；
      ② 设置面板 5 个页签**打开就全都看得见**（原来要点右箭头才露出「打赏」），
         顺带把「按 PPT 配时长」缩短成「按PPT时长」；
      ③ 打赏页的二维码要**彩色**，而且着色之后仍然扫得出来。

    ⚠️ 版面断言只做**相对比较**（需要的宽度 vs 实际可用宽度），
    绝不写死像素值：同进程跑过打包测试后字体会退化，硬编码的像素数会随用例顺序抖
    （见本文件顶部关于字体退化的说明）。
    """
    root = Path(__file__).resolve().parent.parent

    # ---- ① 「关于」不再提内部门组（源码级：连注释一起查）----
    win_src = (root / "ppt_timer" / "window.py").read_text(encoding="utf-8")
    assert ("班" + "组") not in win_src, \
        "对外版本不该在「关于」里写内部门组（v1.15.1 用户要求删掉）"
    # 不光「关于」——**所有随包分发的文件**都不许留（本轮就漏了两处才补上：
    # tools/deb/copyright 会打进 deb 的 /usr/share/doc/，README 会进便携版压缩包）。
    # ⚠️ 待查词在本文件里刻意**拆开写**（不用整词字面量）：tests/ 会随便携版一起
    #    分发，发布包里连"出现过这个词"都不该留下。所以扫描范围**包含 tests/**。
    need = "班" + "组"
    scan = [root / "README.md", root / "开发方案与功能清单.md"]
    for sub in ("ppt_timer", "tools", "tests"):
        for p in (root / sub).rglob("*"):
            if p.is_file() and "__pycache__" not in p.parts:
                scan.append(p)
    hits = []
    for p in scan:
        try:
            t = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue                     # 二进制（提示音 wav 等）与临时文件读不了，跳过
        if need in t:
            hits.append(str(p.relative_to(root)))
    assert not hits, "这些对外可见的文件里还留着内部门组名，发布出去会露：%s" % hits

    # ---- ② 页签：名字对、且宽度装得下 ----
    sd_src = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")
    assert '"按PPT时长"' in sd_src, "页签要叫「按PPT时长」（用户明确要求缩短）"
    assert "_compact_tabs" in sd_src and "QTabBar::tab" in sd_src, \
        "要靠 _compact_tabs 把页签内边距钉死，否则换台机器就会被挤出滚动箭头"

    # ---- ③ 素材：彩色 + 色值与 QRCODES 一致 + 仍可解码 ----
    try:
        from PIL import Image
        import statistics
        _has_pil = True
    except Exception:
        _has_pil = False

    from ppt_timer import donate as dn
    assert len(dn.QRCODES) == 2
    for label, fn, color in dn.QRCODES:
        p = dn.asset_path(fn)
        assert os.path.isfile(p), "%s 的素材不存在：%s" % (label, p)
        if not _has_pil:
            continue
        im = Image.open(p)
        assert im.mode == "RGB", \
            "%s 的二维码要是彩色的（当前是 %s：灰度图说明着色那一步丢了）" % (label, im.mode)
        px = list(im.convert("RGB").getdata())
        lum = [0.299 * r + 0.587 * g + 0.114 * b for r, g, b in px]
        th = sorted(lum)[int(len(lum) * 0.10)]
        dark = [c for c, l in zip(px, lum) if l <= th]
        med = tuple(int(statistics.median([c[i] for c in dark])) for i in range(3))
        want = tuple(int(color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        assert max(abs(med[i] - want[i]) for i in range(3)) <= 12, \
            "%s 素材里模块的颜色 %s 和 donate.QRCODES 声明的 %s 对不上（面板上的平台名"\
            "用的是后者，不一致会像两张不搭的图）" % (label, med, want)
        assert max(med) - min(med) >= 40, \
            "%s 的模块色几乎是灰的（%s），不符合「要用彩色」的要求" % (label, med)

    # ---- ④ 真建面板：页签全可见 + 「关于」框只剩版本号 ----
    try:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt5.QtWidgets import QApplication
        _has_qt = True
    except Exception:
        _has_qt = False
    if not _has_qt:
        print("ROUND24 PASS（无 Qt：源码级 + 素材彩色/解码）")
        return

    app = _qapp()
    from ppt_timer.window import TimerWindow
    from ppt_timer import settings_dialog as sdmod
    from ppt_timer.settings_dialog import SettingsDialog

    _home_old, _home_tmp = _isolate_home()
    w = d = None
    try:
        w = TimerWindow(with_tray=False)
        w.engine._timer.stop()
        w.engine._poll.stop()

        # 「关于」框真建一次：只剩版本号，没有别的联系信息
        box = w._make_about_box()
        info = box.informativeText()
        assert ("班" + "组") not in info and "联系" not in info, \
            "「关于」里还留着联系信息：%r" % info
        assert ppt_timer.VERSION in info, "「关于」该显示版本号：%r" % info

        d = SettingsDialog(w)
        d.show()
        app.processEvents()
        d.resize(d.sizeHint())          # 离屏被钳到屏幕 2/3，先撑开再量
        app.processEvents()

        want_tabs = ["计时", "外观", "提示音", "按PPT时长", "打赏"]
        got = [d.tabs.tabText(i) for i in range(d.tabs.count())]
        assert got == want_tabs, "页签名字/顺序不对：%r" % got

        tb = d.tabs.tabBar()
        fm = tb.fontMetrics()
        need = sum(fm.horizontalAdvance(t) + 2 * sdmod.TAB_PAD_X for t in want_tabs)
        assert need <= tb.width(), \
            "5 个页签总共需要 %dpx，但页签栏只有 %dpx —— 会退化成左右滚动箭头，" \
            "用户点开设置看不到「打赏」（这正是本轮要修的）" % (need, tb.width())
        assert need * 1.15 <= tb.width(), \
            "页签宽度只剩不到 15%% 余量（需要 %d / 可用 %d）：换台机器字体稍大就又挤出去了" \
            % (need, tb.width())
        last = tb.tabRect(d.tabs.count() - 1)
        assert last.right() <= tb.width(), \
            "最后一个页签（%s）被挤出可视区：right=%d > tabBar宽=%d" \
            % (want_tabs[-1], last.right(), tb.width())
    finally:
        for x in (d, w):
            try:
                if x is not None:
                    x.close()
            except Exception:
                pass
        _restore_home(_home_old, _home_tmp)

    print("ROUND24 PASS（关于无内部门组、5 个页签全可见（需 %d / 可用 %d）、"
          "二维码彩色且仍可解码）" % (need, tb.width()))


def test_round25_audit_fixes():
    """v1.15.2 全量梳理：8 处"能说清触发路径"的真 bug，逐条回归。

    每条都是**用户可见的错误行为**，不是风格问题：
      ① 放映中打开设置面板 -> 正在跑的计时被清零（probe 是按**活动窗口**判
         "是不是 WPS 全屏"的，而面板是模态顶层窗口，一显示就抢走活动窗口）
      ② 面板"实时预览"期间有别的路径自动落盘（一场放映结束）-> 点「取消」也回不去
      ③ C 键只切模式，却把"当前生效时长"（此刻可能是按文件名配的专属时长）
         写成全局默认时长并落盘
      ④ 每点一次右键就永久泄漏一个 QMenu（以窗口为 parent）
      ⑤ 启动即处于预警（warn_ms >= target_ms）时不闪、预警音整场不响
      ⑥ 回滚窗口尺寸用了"拖拽下限"(120) 而不是"配置区间"(WIN_MIN=60)->
         什么都没保存、只点了个取消，窗口被悄悄改宽
      ⑦ play_beep 不返回播放结果 -> 试听「内置蜂鸣」永远显示不出「停止」
      ⑧ 「取消」不回滚"整屏大字"全屏态 -> 面板里改下字号再取消，大字展示没了
    """
    root = Path(__file__).resolve().parent.parent

    # ---- ② 预览期间不许落盘（config 是 Qt-free 的，用临时文件测真行为）----
    tmpd = tempfile.mkdtemp(prefix="ppt-timer-prev-")
    try:
        p = os.path.join(tmpd, "config.json")
        c = Config(p)
        c.set("opacity", 0.50)                     # 正常路径：立即落盘
        c.begin_preview()
        c.set("opacity", 0.55, persist=False)      # 面板里的"实时预览"改动
        assert c.save() is True, "预览期间的 save() 仍要报成功（只是不写盘）"
        c.add_session(5, 1000, False)              # 一场放映结束 -> 内部会调 save()
        c.end_preview()
        c2 = Config(p)
        assert abs(c2.get("opacity") - 0.50) < 1e-9, \
            "预览期间任何 save() 都不许落盘（否则「取消」读回来的就是被污染的值）"
        assert not c2.get("sessions"), \
            "预览期间那条场次记录随「取消」丢掉（可接受），但绝不能把预览值带进磁盘"
        # 「保存」走 force=True，必须真的写盘
        c.set("opacity", 0.70, persist=False)
        assert c.save(force=True) is True
        assert abs(Config(p).get("opacity") - 0.70) < 1e-9, \
            "面板点「保存」(force=True) 必须真的落盘"
    finally:
        shutil.rmtree(str(tmpd), ignore_errors=True)

    # ---- ⑥ 窗口尺寸夹取区间：配置区间，不是拖拽下限 ----
    assert config_mod.WIN_MIN < 120, "本用例的前提：配置区间比拖拽下限(120)更宽"
    assert config_mod.clamp_window_size(80, 92) == (80, 92), \
        "配置允许的 80 宽不能被拖拽下限夹成 120（点个取消就把窗口改宽了）"
    assert config_mod.clamp_window_size(0, 0) == (config_mod.DEFAULT_WIN_W,
                                                  config_mod.DEFAULT_WIN_H), \
        "非法尺寸退回默认值，不许抛异常（这条路径在面板的取消分支上）"
    # 正数一律夹到区间；负数/非法值走"退回默认"那条（与 resolve_window 同源语义）
    assert config_mod.clamp_window_size(10, 99999) == (config_mod.WIN_MIN,
                                                       config_mod.WIN_MAX), \
        "正数尺寸一律夹到 [WIN_MIN, WIN_MAX]"

    # ---- ①③④⑤ 真建窗口跑一遍（必须先隔离 HOME，见 _isolate_home）----
    old, home = _isolate_home()
    w = None
    try:
        cfgdir = Path(home) / ".config" / "ppt_timer"
        cfgdir.mkdir(parents=True, exist_ok=True)
        # 故意配出"启动即预警"：目标 1 分钟 + 预警 600 秒（都在面板量程内）
        (cfgdir / "config.json").write_text(json.dumps({
            "target_ms": 60 * 1000,
            "warn_ms": 600 * 1000,
            "ppt_targets": [{"name": "语文.pptx", "target_min": 45}],
        }, ensure_ascii=False), encoding="utf-8")
        _qapp()
        from ppt_timer.window import TimerWindow
        from ppt_timer.engine import TimerState
        w = TimerWindow(with_tray=False)
        w.engine._timer.stop()
        w.engine._poll.stop()

        # ⑤ 启动即预警：缓存必须对齐引擎，否则按开始不闪、预警音也不响
        assert w.engine.warning_level == WARN, "前提：这份配置启动就该是预警级别"
        assert w._warn_level == w.engine.warning_level, \
            "预警级别缓存要对齐引擎当前值（信号连接之前发出的那次会丢）"
        w.engine.start()
        assert w._blink.isActive(), \
            "启动即预警时按开始应当真的开始闪烁（缓存停在 NORMAL 就一步都不闪）"
        w.engine.reset()

        # ③ C 键只切模式：不许把"按文件名配的专属时长"写成全局默认时长
        w.engine._apply_doc_target("语文.pptx")
        assert w.engine.target_ms == 45 * 60000, "前提：专属时长已经生效"
        before_target = w.config.get("target_ms")
        w._sync_settings(sync_target=False)        # C 键走的就是这一条
        assert w.config.get("target_ms") == before_target, \
            "C 键只是切模式，绝不能把当前生效的专属时长变成全局默认时长"
        assert w.config.get("mode") == w.engine.requested_mode, \
            "切模式仍然要落盘（否则下次启动又变回去）"

        # ④ 右键菜单不许挂在窗口上（每次右键新建一个，parent 持有就永久泄漏）
        m = w._build_context_menu()
        assert m.parent() is None, \
            "右键菜单不能以窗口为 parent：每次右键都会留下一个 QMenu + 全部 QAction"
        m.deleteLater()

        # ① 设置面板打开期间挂起轮询：抢走活动窗口 != 退出全屏
        class _FakeMon(object):
            available = True

            def __init__(self):
                self.full = True
                self.doc = "语文.pptx"

            def probe(self):
                return self.full, self.doc, True

        e = w.engine
        e.set_autostart(True)
        e._monitor = _FakeMon()
        e._last_full = None
        e.reset()
        e._on_poll()                      # 首次探测：程序启动时正在全屏 -> 自动开始
        assert e.state in (TimerState.RUNNING, TimerState.OVERTIME), \
            "首次探测到全屏应当自动开始计时"
        e._monitor.full = False           # 面板抢走活动窗口，probe 读到"非全屏"
        e.set_poll_suspended(True)        # 设置面板打开
        e._on_poll()
        assert e.state in (TimerState.RUNNING, TimerState.OVERTIME), \
            "面板打开期间不许把正在跑的计时清零（这是本轮修的主 bug）"
        assert e._last_full is True, \
            "挂起期间连 _last_full 都不许更新（否则关面板时会算成一次跳变）"
        e.set_poll_suspended(False)
        e._on_poll()                      # 关掉面板：这时才发现"真的退出了全屏"
        assert e.state == TimerState.IDLE, "恢复轮询后、真的退出全屏才复位"
    finally:
        try:
            if w is not None:
                w.engine._timer.stop()
                w.engine._poll.stop()
        except Exception:
            pass
        _restore_home(old, home)

    # ---- ⑦⑧ 源码级：这两条要么在槽里（真跑会出声/动窗口），要么只能断言结构 ----
    snd_src = (root / "ppt_timer" / "sound.py").read_text(encoding="utf-8")
    pb = snd_src.split("def play_beep", 1)[1].split("\ndef ", 1)[0]
    assert "return bool(play_file(" in pb and "return True" in pb, \
        "play_beep 必须返回播放结果（试听按钮靠它决定要不要显示「停止」）"

    sd_src = (root / "ppt_timer" / "settings_dialog.py").read_text(encoding="utf-8")
    assert "begin_preview" in sd_src and "end_preview" in sd_src, \
        "面板必须成对进入/退出预览状态（见 config.begin_preview）"
    snap = sd_src.split("def _take_snapshot", 1)[1].split("\n    def ", 1)[0]
    assert '"fullscreen"' in snap, "快照要记下全屏态，否则「取消」回滚不完整"
    rev = sd_src.split("def _revert", 1)[1].split("\n    def ", 1)[0]
    assert "_set_fullscreen" in rev, \
        "「取消」要把全屏态也还原（改下字号再取消，大字展示不该被静默取消）"
    rej = sd_src.split("def reject", 1)[1].split("\n    def ", 1)[0]
    assert rej.index("_revert()") < rej.index("end_preview()"), \
        "reject 里必须**先回滚内存、再退出预览**（反了会把未回滚的值写盘）"
    save_body = sd_src.split("def _save(self)", 1)[1].split("\n    def ", 1)[0]
    assert "save(force=True)" in save_body, \
        "面板「保存」必须 force=True 绕过预览限制，否则点了保存也没写盘"

    print("ROUND25 AUDIT FIXES TEST PASS（预览不落盘、C 键不污染默认、"
          "轮询挂起不清零、菜单不泄漏、预警缓存对齐、尺寸区间同源、"
          "play_beep 返回值、取消回滚全屏态）")


if __name__ == "__main__":
    test_font_height_ratio()
    test_config_persist_reload()
    test_resolve_window()
    test_saved_config_is_what_reopens()
    test_defaults_not_polluted()
    test_hit_test()
    test_resize_geometry()
    test_document_identity()
    test_fullscreen_reset_rule()
    test_ppt_name_from_path()
    test_ppt_target_match()
    test_ppt_target_detail()
    # 打包测试是「开发/发版时」用的：要真打一次包（100MB+ 空间、20 秒左右），
    # 而且会在当前目录下建 build/ 临时目录。用户的便携版自检不该跑这些，
    # 所以 selftest.sh 会带上 PPT_TIMER_SKIP_PACK_TESTS=1 跳过。
    # 想在这里强制跑，就设 PPT_TIMER_FORCE_PACK_TESTS=1。
    _skip_pack = (os.environ.get("PPT_TIMER_SKIP_PACK_TESTS") == "1"
                  and os.environ.get("PPT_TIMER_FORCE_PACK_TESTS") != "1")
    if _skip_pack:
        print("PACK TESTS SKIP（自检模式：跳过便携版/AppImage/deb 打包测试）")
    else:
        test_portable_pack()
        test_appimage_pack()
        test_deb_pack()
    test_blink_times()
    test_retime_and_blink_crash()
    test_round17_blink_session_mode()
    test_round18_display_pause_ship()
    test_round19_no_timer()
    test_round20_dirty_config_and_autostart()
    test_round21_sound_volume()
    test_panel_layout_metrics()
    test_fullscreen_timing_flow()
    test_round22_fullscreen_audit_fixes()
    test_round23_donate_page()
    test_round24_about_tabs_color()
    test_round25_audit_fixes()
    test_preset_sounds()
    test_sound_single_player()
    test_panel_sound_stop_and_no_verify()
    test_panel_api_and_config_keys()
    test_panel_ppt_add_ui()
    test_msgbox_zh_buttons()
    test_qt_zh_translation()
    test_qt_names_available()
    test_wps_monitor_import()
    test_quiet_x11_swallows_fd2()
    test_version_defined()
    test_font_size_roundtrip()
    test_qt_message_filter()
    test_window_reads_engine_live()
    print("M3 单测全部通过 ✅")
