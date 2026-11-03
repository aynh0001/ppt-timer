"""PPT 计时器悬浮窗（PyQt5 / PySide6 双兼容，经 qt_compat）。

M1 特性：
  - 无边框 / 置顶 / 半透明 / 可拖拽移动 / 四边四角可拖拽缩放（字号随高度等比）
  - 倒计时 + 正计时，倒计时到 0 自动转正计时（超时红色）
  - 开始 / 暂停 / 重置（暂停时长不计入总用时）
  - 预警：接近设定变色 + 提示音，并**闪烁 core.BLINK_TIMES 次（7 次）后停下**
    （停在预警色上，不晃眼）
  - 超时：红色 + 提示音 + 持续闪烁（直到暂停/重置）
  - 右键菜单（不使用双击：双击不再触发开始/暂停）

M2 特性：
  - 托盘驻留（右上角图标，菜单可显示/开始/重置/退出）
  - WPS 全屏自动计时（灵魂功能）：**进入全屏就清零重新计时，退出全屏就复位**
    （每场放映都是一段独立完整的计时；靠放映窗口标题识别是哪一份 PPT，
     见 wps_monitor.parse_document）
  - **按 PPT 文件名设置不同倒计时时长**（设置面板里配，命中即用，未配用全局默认）
  - 配置与分场次时长持久化（~/.config/ppt_timer/config.json）
"""
from .qt_compat import (Qt, QTimer, QFont, QIcon, QPixmap, QColor, QPointF,
                         QPainter, QPen, QBrush, QLinearGradient,
                         QWidget, QLabel, QApplication, QMenu,
                         QInputDialog, QVBoxLayout, QSystemTrayIcon, global_pos,
                         QSizePolicy, QLayout, QCursor, QFontMetrics, QMessageBox,
                         message_box_exec)
from .engine import TimerEngine, TimerState, WarningLevel
from .core import (font_pt_for_height, height_for_font_pt,
                   hit_test, resize_geometry,
                   blink_tick_limit, blink_should_continue,
                   FONT_MIN_PT, FONT_MAX_PT)
from .sound import play_beep, set_volume as sound_set_volume
from .config import (Config, resolve_window, clamp_window_size,
                     match_ppt_target, match_ppt_target_detail, ppt_no_timer,
                     num_setting, int_setting, bool_setting,
                     color_setting, mode_setting, str_setting,
                     sound_volume_setting,
                     TARGET_MIN_MIN, TARGET_MIN_MAX,
                     SOUND_VOLUME_MIN, SOUND_VOLUME_MAX)
from .settings_dialog import open_settings
from . import VERSION

PRESETS = [("1 分钟", 60), ("3 分钟", 180), ("5 分钟", 300),
           ("10 分钟", 600), ("15 分钟", 900), ("30 分钟", 1800)]

# 计时数字的配色：正常 = 用户自选的字体色；预警 / 超时用固定色（要能一眼看出"该收尾了"）。
# （曾经还有个 COLOR_NORMAL / COLOR_COUNTUP 常量，早已被字体色取代，已删除。）
COLOR_WARN = "#FFD400"
COLOR_OVERTIME = "#FF3B30"
COLOR_DIM = "#4A4A4A"           # 闪烁时的"暗"色

FONT_FAMILY = "Microsoft YaHei, WenQuanYi Micro Hei, Noto Sans CJK SC, sans-serif"
MIN_W, MIN_H = 120, 48          # 拖拽缩放的下限（保证字号最小也清晰可读）
RESIZE_EDGE = 6                 # 边缘/右/下 触发拖拽缩放的带宽（px）
RESIZE_CORNER = 22              # 右下角缩放热区边长（px）

# 计时数字与窗口边缘的留白 = 窗口高度 × 该比例（不小于 PAD_MIN）。
# 用"按高度等比"而不是固定像素：小窗不至于挤、大窗/全屏的留白也成比例好看。
PAD_RATIO = 0.08
PAD_MIN = 8
# 垂直方向的安全边距比例（比横向更小：数字本身是扁的，上下留白不必那么大）
PAD_RATIO_Y = 0.06
PAD_MIN_Y = 2


def _text_width(fm, text):
    """量文本宽度，兼容 Qt5.11+ 的 horizontalAdvance 与更早版本的 width。"""
    try:
        return fm.horizontalAdvance(text)
    except AttributeError:
        return fm.width(text)


def _ink_width(fm, text):
    """量文本的**实际墨迹宽度**（取"前进宽度"和"紧包围盒"里较大的那个）。

    ⚠️ 为什么不能只用 horizontalAdvance：它给的是"排版前进宽度"，粗体字形
    可能有超出前进宽度的部分（实测本机 88pt 的 "+01:23:45"：前进宽度 536px、
    墨迹却有 568px）。只按前进宽度钳制，长文本（超时带小时、长时正计时）会
    贴边甚至被窗口裁掉 —— 用户看到的就是数字缺一截。
    """
    try:
        return max(_text_width(fm, text), fm.boundingRect(text).width())
    except Exception:
        return _text_width(fm, text)


class TimerWindow(QWidget):
    def __init__(self, with_tray=True):
        """with_tray=False 时不创建托盘图标。

        用途：没有图形托盘的场合（`--smoke` 冒烟自检用的 offscreen 平台、
        远程/无桌面会话）。Qt 的 offscreen 平台**不支持系统托盘**，
        在那里创建 QSystemTrayIcon 会直接段错误（本机实测），所以必须能跳过。
        """
        super().__init__()
        self.tray = None        # 托盘图标；with_tray=False 时始终为 None
        self.config = Config()
        # 每次启动都从磁盘重新读取，确保加载的就是「上次在设置里保存」的配置
        # （而非任何内存里的默认值）。
        self.config.reload()
        self.engine = TimerEngine()
        # ⚠️ 配置读取一律走 config 的容错取值函数（num/int/bool/color/mode/str_setting）：
        # config.json 是允许用户手改的，写成 `"opacity": "0.92"`、`"target_ms": "五分钟"`
        # 这种就会让 __init__ 抛 ValueError —— **程序打开就闪退**，用户只会觉得"坏了"。
        # 宁可用默认值，也绝不能起不来。
        self._font_size = int_setting(self.config, "font_size", 46,
                                      FONT_MIN_PT, FONT_MAX_PT)
        self._opacity = num_setting(self.config, "opacity", 0.92, 0.30, 1.0)
        self._bg_color = color_setting(self.config, "bg_color", "#12121E")
        self._font_color = color_setting(self.config, "font_color", "#FFFFFF")
        # 窗口尺寸由配置统一解出（config.resolve_window 是唯一真相来源，
        # 设置面板读的是同一个函数 -> 二者不可能不一致）
        self._win_w, self._win_h = resolve_window(self.config)
        self._blink_on = True
        self._blink_ticks = 0           # 本次闪烁已进行的半周期数
        self._blink_limit = None        # 半周期上限；None = 一直闪（超时）
        self._warn_level = WarningLevel.NORMAL
        self._drag_pos = None
        self._resize_mode = None        # None / 'l' 'r' 't' 'b' 的组合
        self._resize_origin = None      # (全局起点 QPoint, 起始 geometry)
        self._cursor_mode = None        # 当前缩放光标对应的方向（避免重复 setCursor）
        self._label_color = None        # 已应用到 label 的文字颜色（避免每帧重设样式表）
        self._fullscreen = False
        self._normal_geom = None        # 进入全屏前的几何（位置+尺寸），退出时还原
        # 应用持久化设置（引擎先按配置就绪，UI 再去读它，避免读到硬编码默认值）
        self.engine.set_mode(mode_setting(self.config, "countdown"))
        self.engine.set_target(self._global_target_ms())
        self.engine.set_warn(int_setting(self.config, "warn_ms", 30 * 1000,
                                         0, 600 * 1000))
        self._init_ui()
        self._init_signals()
        self._init_blink()
        if with_tray:
            self._init_tray()
        self._refresh()
        # 尺寸已由配置显式指定，不再 adjustSize（布局已取消尺寸约束）
        # 绕过 WM 后窗口管理器不再负责摆放，需手动定位到主屏右上角
        self._place_topright()
        # M2 联动
        self.engine.set_session_callback(self._on_session_end)
        # 「按 PPT 文件名设置时长」：引擎在每次进入全屏时问这里该用多少时长
        self.engine.set_target_resolver(self._resolve_target_ms)
        # 「这份 PPT 不计时」（时长填 0）：单独一条通道，不能混进上面的毫秒数里
        self.engine.set_no_timer_resolver(self._is_no_timer)
        self.engine.set_autostart(bool_setting(self.config, "autostart_wps", True))
        # 提示音音量（0~100）在启动时就交给播放器：播放器每次播放现读它，
        # 所以这里设一次就够了（设置面板改音量时会再设，见 set_sound_volume）。
        sound_set_volume(sound_volume_setting(self.config))

    def _global_target_ms(self):
        """全局默认倒计时时长（毫秒），已做类型容错与区间收敛。

        区间与设置面板的量程一致（1~600 分钟），所以手改配置写成
        `"target_ms": 1`（本想写 1 分钟却漏了单位）会得到 1 分钟而不是 1 毫秒。
        """
        return int_setting(self.config, "target_ms", 5 * 60 * 1000,
                           TARGET_MIN_MIN * 60000, TARGET_MIN_MAX * 60000)

    def _resolve_target_ms(self, doc):
        """这份 PPT 该用多长的倒计时（毫秒）。

        先按文件名查「按 PPT 文件名设置的时长」；没配到就用全局默认时长 target_ms。
        注意全局默认时长始终单独存在 config["target_ms"] 里，
        所以放过加了白名单的 PPT 之后再打开没配过的 PPT，时长会自动回到默认值。

        ⚠️ 这里 **不判断"不计时"**（`m == 0` 会走下面的兜底）：不计时根本没有目标时长，
        它由 `_is_no_timer` 走 core.no_limit 那条独立通道（见 config.NO_TIMER_MIN）。
        所以对不计时的 PPT，这里返回的全局默认值只是"给 core 一个合理数字"，
        不会被用来判超时 —— 界面显示什么由 no_limit 决定。
        """
        m = match_ppt_target(self.config.get("ppt_targets", []), doc)
        if m:
            return int(m) * 60000
        return self._global_target_ms()

    def _is_no_timer(self, doc):
        """这份 PPT 是不是被设成"不计时"（设置面板里时长填 0）。

        与 _resolve_target_ms 走**同一套匹配**（core.name_stem 归一化后完全相等），
        只是关心"命中的那条是不是 0 分钟"。名字对不上就是 False（按默认时长正常计时）。
        """
        return ppt_no_timer(self.config.get("ppt_targets", []), doc)

    def _init_ui(self):
        # 关键：X11BypassWindowManagerHint 让窗口完全绕过 KWin 直接绘制，
        # 因而恒定浮于所有窗口（含全屏 WPS）之上。
        # KWin 的 FULLSCREEN 层高于 NOTIFICATION/ABOVE 层，所以单纯设窗口类型
        # 或 WindowStaysOnTopHint 都压不过全屏窗口；只有绕过 WM 才行。
        # WindowStaysOnTopHint 作为非 X11 平台的兜底保留。
        #
        # ⚠️ 正因为这条已经生效，**WPS 进/出全屏时不需要做任何窗口切换**
        #    （曾经有个 wps_fullscreen_changed 信号做这件事，但槽里其实是 pass ——
        #     已删，见 engine 里"轮询始终运行"的说明）。
        # ⚠️⚠️ 绝对不要在"WPS 全屏状态变化"时抢键盘焦点或改动窗口状态
        #    （raise / show / activate 都算）：KWin/Plasma 的面板与任务栏在
        #    「活动窗口发生变化」「有新窗口打开」时会**重新弹出并盖在全屏窗口之上**
        #    （KDE Bug 378037 / 492308 / 413549）。早期为了支持 Space/R/C 快捷键
        #    调用 _x11_focus() 抢焦点，正是「WPS 一进全屏就弹出任务栏」的根因；
        #    点一下幻灯片让 WPS 抢回焦点，任务栏才收回去。
        #    所以快捷键只在本窗口自己拿到焦点时可用（见 keyPressEvent）。
        self.setWindowFlags(Qt.FramelessWindowHint
                            | Qt.X11BypassWindowManagerHint
                            | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowOpacity(self._opacity)
        # 开启鼠标跟踪：不按键也能收到 mouseMoveEvent，
        # 这样鼠标一靠近边框/角落就能切换成缩放光标（"可以拉动"的标记）。
        self.setMouseTracking(True)
        self.resize(self._win_w, self._win_h)
        self.label = QLabel(self)
        self.label.setAlignment(Qt.AlignCenter)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        # 关键：取消布局对窗口尺寸的约束（SetNoConstraint）。
        # 否则布局会按内容把窗口"最小尺寸"顶起来——全屏时大字号把最小尺寸撑大，
        # 退出全屏时 setGeometry 会被这个尚未重算的旧最小值卡住，导致"大窗小字"缩不回去。
        layout.setSizeConstraint(QLayout.SetNoConstraint)
        layout.addWidget(self.label)
        # label 完全跟随窗口尺寸，不参与最小尺寸计算（Ignored 表示忽略其 sizeHint）
        self.label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.label.setAlignment(Qt.AlignCenter)
        # 关键：label 铺满整个窗口，若它吞掉鼠标事件，鼠标贴近边框时就收不到
        # 悬停/按下事件 -> 看不到缩放光标、也拉不动窗口。让鼠标事件直接穿透到窗口。
        self.label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.StrongFocus)
        self._apply_font()   # 字号由窗口高度推导，故必须在 resize 之后调用
        # 文字颜色统一由 _update_display 按缓存设置（避免计时中每帧重设样式表）

    def _apply_font(self):
        """字号与窗口高度等比：pt = 高度(px) * FONT_PER_HEIGHT。

        拖拽缩放窗口、进/出全屏时都只需调用本方法，字号自动等比跟随。
        实际渲染字号还会按文本宽度做安全钳制（见 _refresh_font）。
        """
        self._font_size = font_pt_for_height(self.height())   # 名义字号（比例值）
        self._font_cache_key = None                           # 尺寸变化 -> 缓存失效
        self._refresh_font()

    def _refresh_font(self):
        """把字号应用到 label：按名义字号渲染，并保证文本不超出窗口。

        带缓存（键含文本长度/窗口尺寸/字号），因此计时中每帧调用几乎无开销，
        仅在尺寸或文本长度真正变化时才重新计算。

        两级钳制（宽 + 高），留白按窗口高度等比（见 PAD_RATIO）：
          · 横向按**墨迹宽度**算（不是前进宽度，见 _ink_width 的说明）——
            这样 "+01:23:45" 这种长文本、以及全屏大字都不会被窗口裁掉；
          · 纵向兜底：换字体/极端长宽比时也不让数字顶到上下边缘。
        """
        text = self.label.text() or "00:00"
        key = (len(text), self.width(), self.height(), self._font_size)
        if key == self._font_cache_key:
            return
        self._font_cache_key = key
        pt = self._font_size
        f = QFont()
        f.setFamily(FONT_FAMILY)
        f.setBold(True)
        f.setPointSize(pt)
        try:
            fm = QFontMetrics(f)
            pad_x = max(PAD_MIN, int(round(self.height() * PAD_RATIO)))
            pad_y = max(PAD_MIN_Y, int(round(self.height() * PAD_RATIO_Y)))
            avail_w = max(10, self.width() - 2 * pad_x)
            avail_h = max(10, self.height() - 2 * pad_y)
            tw = _ink_width(fm, text)
            th = fm.boundingRect(text).height()
            ratio = 1.0
            if tw > avail_w:
                ratio = min(ratio, avail_w / float(tw))
            if th > avail_h:
                ratio = min(ratio, avail_h / float(th))
            if ratio < 1.0:
                pt = max(FONT_MIN_PT, int(pt * ratio))
                f.setPointSize(pt)
        except Exception:
            pass
        self.label.setFont(f)

    def paintEvent(self, e):
        """直接填充背景色（圆角矩形）。用 paintEvent 而非 stylesheet，
        既能保证背景设置稳定生效，又不会级联到右键菜单等子控件。

        同时画一个右下角缩放手柄（3 道细斜线），给用户"这里可以拉动改大小"的视觉提示。
        颜色取字体色的低透明度版本，跟随用户选的配色，且不抢眼；
        尺寸随窗口等比（全屏时也看得见）。
        """
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(self._bg_color))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(self.rect(), 14, 14)
        # 缩放手柄（右下角）
        w, h = self.width(), self.height()
        s = max(10, min(28, int(round(h * 0.10))))     # 手柄边长（随窗口等比，封顶 28）
        inset = max(4, int(round(s * 0.45)))
        gc = QColor(self._font_color)
        gc.setAlpha(96)
        pen = QPen(gc)
        pen.setWidth(max(1, int(round(s / 14.0))))
        p.setPen(pen)
        for k in (0, s // 2, s):
            p.drawLine(w - inset - k, h - inset, w - inset, h - inset - k)
        super().paintEvent(e)

    def _app_icon(self, size=32):
        """画应用图标（蓝色渐变圆角方块 + 白色时钟），返回 QPixmap。

        ⚠️ 几何必须与**打包时生成的桌面/AppImage 图标**保持一致
        （tools/make_appimage.py 的 _icon_pixels，设计基准 256px：
         圆角 56、钟心 (0.5W, 0.485W)、钟圈外半径 74、环宽 13、
         指针笔宽 11、中心点半径 9）。
        托盘图标、「关于」框、桌面快捷方式、AppImage 必须是同一张脸 ——
        以前这里只画了两条白矩形（一竖一横），小尺寸下看着像字母「L」，
        跟桌面上那个真钟面图标根本不像同一个程序，所以改成同一套比例重画。

        纯 QPainter 手绘，不依赖图标主题/资源文件：不装任何图标包也画得出来。
        """
        size = max(8, int(size))
        pix = QPixmap(size, size)
        pix.fill(QColor(0, 0, 0, 0))
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing)
        k = size / 256.0                     # 相对 256px 设计基准的比例
        # 底：竖直渐变圆角方块（与桌面图标同色）
        grad = QLinearGradient(0.0, 0.0, 0.0, float(size))
        grad.setColorAt(0.0, QColor("#3B8BFF"))
        grad.setColorAt(1.0, QColor("#1B5BC4"))
        p.setBrush(QBrush(grad))
        p.setPen(Qt.NoPen)
        radius = int(round(56 * k))
        p.drawRoundedRect(0, 0, size, size, radius, radius)
        # 钟面
        cx, cy = size / 2.0, size * 0.485
        rr = 74 * k
        ring_w = max(1.0, 13.0 * k)
        ring = QPen(QColor("#FFFFFF"))
        ring.setWidthF(ring_w)
        p.setPen(ring)
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(cx, cy), rr - ring_w / 2.0, rr - ring_w / 2.0)
        # 指针：分针指 12 点、时针指 4 点方向（与桌面图标同一个钟点）
        hand = QPen(QColor("#FFFFFF"))
        hand.setWidthF(max(1.0, 11.0 * k))
        hand.setCapStyle(Qt.RoundCap)
        p.setPen(hand)
        p.drawLine(QPointF(cx, cy), QPointF(cx, cy - rr * 0.62))
        p.drawLine(QPointF(cx, cy), QPointF(cx + rr * 0.40, cy + rr * 0.42))
        # 中心点
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QPointF(cx, cy), 9 * k, 9 * k)
        p.end()
        return pix

    def _init_signals(self):
        self.engine.tick.connect(self._on_tick)
        self.engine.state_changed.connect(self._on_state)
        self.engine.warning_changed.connect(self._on_warning)
        self.engine.document_changed.connect(self._on_document_changed)
        # ⚠️ 连上之后立刻把预警级别缓存对齐到引擎的当前值：__init__ 里
        #    set_mode / set_target / set_warn 都在**本函数之前**调用，那时信号还没连，
        #    它们发出的 warning_changed 是丢掉的，缓存就停在初值 NORMAL。
        #    而"启动时就已经处在预警"是能配出来的（warn_ms >= target_ms：
        #    目标 1 分钟 + 预警 600 秒），此时缓存 NORMAL、引擎实际 WARN，于是
        #      · 按开始 -> _on_state 拿 NORMAL 去起闪 -> **一点都不闪**；
        #      · 级别从头到尾"没变化" -> **预警音整场不响**（只剩超时那一下）。
        #    颜色看不出来（_update_display 直接读引擎），所以只看颜色发现不了。
        self._warn_level = self.engine.warning_level

    def _init_blink(self):
        self._blink = QTimer(self)
        self._blink.setInterval(500)
        self._blink.timeout.connect(self._toggle_blink)

    def _init_tray(self):
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(QIcon(self._app_icon(32)))
        self.tray.setToolTip(f"PPT 计时器 v{VERSION}")
        # 托盘菜单只建一次（setContextMenu 挂上去后复用），
        # 里面的"状态行 / 勾选态"靠 aboutToShow 每次打开前刷新（见 _sync_tray_menu）
        self._tray_menu = self._build_tray_menu()
        self.tray.setContextMenu(self._tray_menu)
        self.tray.activated.connect(self._on_tray_activate)
        self.tray.show()

    def _on_tray_activate(self, reason):
        if reason == QSystemTrayIcon.DoubleClick:
            self._toggle_visible()

    def _toggle_visible(self):
        """显示 / 隐藏悬浮窗（托盘图标双击与菜单项共用同一个动作）。"""
        if self.isVisible():
            self.hide()
        else:
            self.show()

    # ---- 菜单（右键菜单与托盘菜单共用同一套文案与状态行）----
    def _status_text(self):
        """菜单顶部那行只读状态：模式 + 当前时间 + 计时状态。

        菜单里原本看不到"现在是第几分钟"，要盯着悬浮窗或试一下才知道；
        把状态写在最上面（灰色不可点），一眼就能确认。
        """
        eng = self.engine
        if eng.mode == "countdown" and eng.no_limit:
            # 浮窗固定显示 00:00，菜单里必须说明"为什么数字不动"，否则看着像坏了
            head = "倒计时"
            body = "不计时"
        elif eng.mode == "countdown":
            if eng.remaining_ms > 0:
                body = "剩余 %s" % self._fmt_remaining(eng.remaining_ms)
            else:
                body = "已超时 +%s" % self._fmt(-eng.remaining_ms)
            head = "倒计时"
        else:
            head = "正计时"
            body = "已用 %s" % self._fmt(eng.elapsed_ms)
        # OVERTIME 不再叠一个字：上面的"已超时 +00:12"已经说清楚了
        state = {TimerState.IDLE: "未开始", TimerState.RUNNING: "计时中",
                 TimerState.PAUSED: "已暂停"}.get(eng.state, "")
        return " · ".join(p for p in (head, body, state) if p)

    def _toggle_label(self):
        """「开始 / 暂停」那一项该显示什么字。

        两个菜单共用同一份判断：右键菜单原来把「开始」「暂停」拆成两项，
        一项总是灰的；托盘菜单却是一项切换 —— 同一个动作两种样子。
        现在统一成一项，文字按当前状态给出**准确的动作名**（开始 / 继续 / 暂停）。
        """
        if self.engine.state in (TimerState.RUNNING, TimerState.OVERTIME):
            return "暂停"
        if self.engine.state == TimerState.PAUSED:
            return "继续"
        return "开始"

    def _autostart_action(self, menu):
        """往菜单里加「自动开始（WPS 全屏）」勾选项（右键菜单与托盘菜单共用）。

        文案与悬停说明保持一处定义，避免两个菜单说法不一致 ——
        这也是原来右键菜单里漏掉这一项（托盘里才有）的原因。
        """
        act = menu.addAction("自动开始（WPS 全屏）")
        act.setCheckable(True)
        act.setChecked(bool_setting(self.config, "autostart_wps", True))
        act.setToolTip(
            "进入 WPS 全屏：清零并重新开始计时；\n"
            "退出全屏：复位计时器（下次全屏再从 0 重新计时）。")
        act.triggered.connect(self._on_autostart_action)
        return act

    def _on_autostart_action(self, checked):
        self.set_autostart(checked)

    def _build_tray_menu(self):
        """托盘（任务栏图标）右键菜单。

        分四组：状态行 / 显隐 / 计时控制与联动 / 设置·关于·退出。
        """
        m = QMenu()
        self._tray_head = m.addAction("")
        self._tray_head.setEnabled(False)
        m.addSeparator()
        self._tray_show = m.addAction("显示悬浮窗")
        self._tray_show.setCheckable(True)
        self._tray_show.triggered.connect(self._toggle_visible)
        m.addSeparator()
        # 与右键菜单同一项、同一文案（_toggle_label 按状态给"开始/继续/暂停"）
        self._tray_toggle = m.addAction("开始", self.engine.toggle)
        m.addAction("重置", self.engine.reset)
        # 全屏（把悬浮窗放大成整屏大字）：右键菜单里有，托盘里原来漏了 ——
        # 悬浮窗被隐藏时只能从托盘操作，这里补齐，两个菜单的形状也一致了。
        self._tray_fs = m.addAction("全屏")
        self._tray_fs.setCheckable(True)
        self._tray_fs.triggered.connect(self._toggle_fullscreen)
        self._tray_autostart = self._autostart_action(m)
        m.addSeparator()
        m.addAction("设置…", self._open_settings)
        m.addAction("关于", self._show_about)
        m.addSeparator()
        m.addAction("退出", QApplication.quit)
        m.aboutToShow.connect(self._sync_tray_menu)
        self._sync_tray_menu()
        return m

    def _sync_tray_menu(self):
        """菜单弹出前刷新状态行与勾选态（菜单对象是复用的，勾选会过期）。"""
        try:
            self._tray_head.setText(self._status_text())
            self._tray_toggle.setText(self._toggle_label())
            self._tray_show.setChecked(self.isVisible())
            self._tray_fs.setChecked(self._fullscreen)
            self._tray_fs.setText("退出全屏" if self._fullscreen else "全屏")
            self._tray_autostart.setChecked(bool_setting(self.config, "autostart_wps", True))
        except Exception:
            pass        # 无托盘（with_tray=False）时这些成员不存在，静默跳过

    def _build_context_menu(self):
        """悬浮窗的右键菜单（每次右键都新建，状态天然是最新的）。

        结构：状态行 / 开始·重置 / 设置默认时长 / 全屏·自动开始 / 设置·关于·退出。
        动作靠 action.data() 上的标签分派（见 contextMenuEvent），
        所以新增一项只需在这里加，不用再去改一长串 `if act == xxx` 比较。

        ⚠️ 不能用 `QMenu(self)`：那会把菜单挂到窗口的父子树上，而本方法是"每次
        右键都新建"——局部变量出栈只回收 Python 包装，C++ 对象由 parent 持有，
        于是**每点一次右键就永久留下一个 QMenu + 全部子菜单/QAction 及其信号连接**，
        直到退出。托盘菜单（_build_tray_menu）用的是无 parent 的 QMenu()，
        且被 self._tray_menu 长期持有，这里同样用无 parent 的即可：
        exec() 是阻塞的，作用域内引用一直在，用完随函数返回一起回收。
        """
        m = QMenu()

        head = m.addAction(self._status_text())
        head.setEnabled(False)
        m.addSeparator()

        # 「开始 / 继续 / 暂停」合成一项（文案随状态变，见 _toggle_label）：
        # 原来拆成两项时总有一项是灰的，且与托盘菜单的写法不一致。
        run_a = m.addAction(self._toggle_label())
        run_a.setData("toggle")
        m.addSeparator()

        reset = m.addAction("重置")
        reset.setData("reset")
        time_menu = m.addMenu("设置默认时长")
        for name, sec in PRESETS:
            time_menu.addAction(name).setData("preset:%d" % (sec * 1000))
        custom = time_menu.addAction("自定义…")
        custom.setData("custom")
        # 这里改的是「所有 PPT 的默认时长」；单份 PPT 要用别的时长，
        # 到「设置…」里的「按 PPT 文件名设置倒计时」单独配（会盖过默认时长）。
        time_menu.addSeparator()
        time_menu.addAction("单份 PPT 的时长在「设置…」里按文件名配置").setEnabled(False)

        fs = m.addAction("退出全屏" if self._fullscreen else "全屏")
        fs.setCheckable(True)
        fs.setChecked(self._fullscreen)
        fs.setData("fullscreen")
        # 与托盘菜单同一个构造（原来右键菜单里漏了这一项）。
        # 刻意**不把这个动作存到 self 上**：菜单 exec 完就被销毁，
        # 存着的话之后再 set_autostart() 会操作已析构的 C++ 对象（RuntimeError）。
        # 右键菜单每次新建时都会从配置重新读勾选态，本来也不需要外部同步。
        self._autostart_action(m)
        m.addSeparator()

        m.addAction("设置…", self._open_settings)
        m.addAction("关于", self._show_about)
        m.addSeparator()
        m.addAction("退出", QApplication.quit)
        return m

    def _make_about_box(self):
        """建「关于」对话框（**不弹出**）。

        拆成"建"和"弹"两步：一是右键菜单/托盘菜单共用同一份内容，
        二是单测能在无显示环境下把真家伙渲染出来核对，不用照着重写一份
        （重写的那份迟早和真的不一致）。
        """
        box = QMessageBox(self)
        box.setWindowTitle("关于 PPT 计时器")
        box.setIconPixmap(self._app_icon(56))
        box.setText("PPT 计时器")
        # ⚠️ 对外版本里**不写任何"联系某个组/某个人"的信息**（v1.15.1 用户要求）：
        #    内部门组名不该出现在对外发布的软件里。只留版本号。
        box.setInformativeText("版本：%s" % VERSION)
        try:
            # ⚠️ 用自建按钮而不是 setStandardButtons(Ok) + setText("确定")：
            # 标准按钮的文字会被 Qt 的全局 LanguageChange 事件重译回英文
            # （详见 settings_dialog._make_buttons 的说明）。
            box.setStandardButtons(QMessageBox.NoButton)
            box.addButton("确定", QMessageBox.AcceptRole)
        except Exception:
            box.setStandardButtons(QMessageBox.Ok)
        return box

    def _show_about(self):
        """「关于」：展示版本号与联系信息（右键菜单、托盘菜单共用）。"""
        message_box_exec(self._make_about_box())

    def _open_settings(self):
        # ⚠️ 面板打开期间挂起全屏轮询：面板是模态顶层窗口，一显示就抢走
        #    _NET_ACTIVE_WINDOW，而 probe() 是按**活动窗口**判"是不是 WPS 全屏"的 ——
        #    不挂起的话，老师放映中进去调个设置，下一轮 800ms 轮询就把正在跑的计时
        #    当成"退出全屏"清零了（还记一条残场次），回到 WPS 又从头计时。
        #    用 try/finally 保证面板异常退出时也恢复轮询。
        self.engine.set_poll_suspended(True)
        try:
            open_settings(self)
        finally:
            self.engine.set_poll_suspended(False)
            # 面板里改过「按PPT时长」的话要重算一次 —— 否则新时长得等到切换文档 /
            # 下次进全屏才生效，当场看就是"改了没用"（轮询只在文档**变了**时重算，
            # 而关掉面板并不会让文档变）。内部仍受 _may_retarget 保护：正在跑的那
            # 一场不会被中途改掉时长。托盘提示也跟着刷一次。
            self.engine.refresh_document_target()
            self._update_tray_tooltip()

    # ---- 引擎回调 ----
    def _on_tick(self, remaining, elapsed):
        # 刻意不缓存引擎给的值：显示一律现读 self._remaining / self._elapsed（见下方属性）。
        # 旧代码把引擎传来的值缓存进 self._remaining，而 __init__ 里那行赋值发生在
        # engine.set_target(配置值) 之前、信号连接之前 —— 于是启动时窗口永远显示
        # TimerCore 硬编码的 05:00，与设置面板里保存的目标时长"看起来不一样"。
        self._update_display()

    def _on_state(self, state):
        """状态变化：暂停/复位时要**停掉闪烁**，重新计时后按当前级别恢复。

        为什么必须在这里管闪烁（原来漏了这一步）：超时的闪烁上限是"无限"，
        只有在预警级别变化时才会被 _start_blink/_stop_blink 动到 ——
        按暂停时级别仍是"超时"，于是定时器继续 500ms 一翻，**暂停后数字还在闪**。
        暂停本该是"我已经看到了、先停一下"的确认动作，还在闪就白暂停了。
        恢复计时（继续 / 又进超时）时按 _warn_level 重新起闪：超时仍然持续闪，
        预警则重新数 7 次（各 500ms 一个半周期，见 core.BLINK_TIMES）。
        """
        if state in (TimerState.PAUSED, TimerState.IDLE):
            self._stop_blink()
        else:
            self._start_blink(self._warn_level)
        self._update_display()

    def _on_warning(self, level):
        """预警级别变化：按级别决定闪法 + 播提示音。

        闪法（用户要求：预警"闪几次就可以了"，别一直闪；次数见 core.BLINK_TIMES）：
          · 预警 WARN —— **只闪 core.BLINK_TIMES 次（默认 7 次）就停**，
            停在预警色上（不再晃眼，但颜色仍提醒）；
          · 超时 OVERTIME —— 持续闪烁，直到暂停/重置（这是"必须收尾"的信号）。
        提示音只在**级别真正变化**时播一次，避免同一级别被重复通知时叠音。
        """
        prev = self._warn_level
        self._warn_level = level
        sound_on = bool_setting(self.config, "sound_enabled", True)
        if level == WarningLevel.OVERTIME:
            if sound_on and prev != level:
                play_beep("overtime",
                          file=str_setting(self.config, "sound_overtime_file", ""))
        elif level == WarningLevel.WARN:
            if sound_on and prev != level:
                play_beep("warn",
                          file=str_setting(self.config, "sound_warn_file", ""))
        self._start_blink(level)
        self._update_display()

    def _start_blink(self, level):
        """按预警级别开始闪烁（已在闪就不打断节奏，只更新次数上限）。

        从 WARN 走到 OVERTIME 时计时器通常还在闪，这里只把上限放开成"无限"，
        让闪烁连续进行，不会先停一下再重新数一遍。
        """
        limit = blink_tick_limit(level)
        if limit == 0:                      # 只有 NORMAL 是 0 -> 不闪
            self._stop_blink()
            return
        if not self._blink.isActive():
            # 「这一轮已经闪够了，别被重复通知再闪一遍」——但**只对同一个上限**成立。
            # ⚠️⚠️ 必须两个条件一起判：`_blink_limit == limit` 不能省。
            #     预警闪满 7 次自己停下时，_blink_limit/_blink_ticks 都停在 14 没有再复位；
            #     随后走到超时（limit 变成 None）若只看 blink_should_continue(14, 14)，
            #     结论是"已经闪够了" -> 直接 return -> **超时那一下完全不闪了**
            #     （红字静静地挂着，最重要的收尾信号丢了；2026-09-17 实测复现，
            #      是 1.10.0 修 abort 崩溃时引入的回归）。
            #     加上 `_blink_limit == limit` 后：同一级别重复通知仍然不重来（保持原意），
            #     而 WARN(14) -> OVERTIME(None) 上限变了，会正常开始持续闪烁。
            # ⚠️ 同时**不能**写回 `self._blink_limit == limit and self._blink_ticks >= limit`：
            #     超时的 limit 与 _blink_limit 初值都是 None，两个 None 相等就会走进
            #     `int >= None` -> TypeError；PyQt 在槽函数里遇到未捕获异常会直接 abort
            #     （进程崩掉，实测 core dumped）。所以判定统一走 None 安全的纯函数
            #     core.blink_should_continue。
            if (self._blink_limit == limit
                    and not blink_should_continue(self._blink_limit,
                                                  self._blink_ticks)):
                return
        self._blink_limit = limit
        if self._blink.isActive():
            return
        self._blink_ticks = 0
        self._blink_on = True               # 从"亮"起算：闪 N 次 = N 个"暗+亮"
        self._blink.start()

    def _stop_blink(self):
        """停止闪烁并复位到全亮（颜色回到正常/预警色，而不是停在暗色上）。"""
        self._blink.stop()
        self._blink_ticks = 0
        self._blink_limit = None
        self._blink_on = True

    def _on_session_end(self, target_min, elapsed_ms, finished):
        # 分场次时长记忆
        self.config.add_session(target_min, elapsed_ms, finished)

    def _on_document_changed(self, doc):
        """引擎识别出"当前是哪一份 PPT"（放映中，或编辑态切换标签页）。

        ⚠️ 参数 doc **刻意不用**：提示里的名字统一从 `engine.document_key` 现读，
        保证只有一个真相来源 —— 若这里用信号送来的值，就有"事件快照"与"引擎当前
        值"两份数据，迟早对不上（而托盘提示恰恰是用来核对识别是否正确的）。

        只刷新托盘悬停提示（"当前文档：xxx（按文件名配置 N 分钟）"，用来确认
        识别与匹配是否如预期），**刻意不弹任何通知**：放映中弹窗/抢焦点会让 KDE
        任务栏弹出来遮住幻灯片（原因见 _init_ui 里窗口标志那段注释）。
        """
        self._update_tray_tooltip()

    def _update_tray_tooltip(self):
        """托盘悬停提示：当前文档 + 它会用多少分钟（按文件名配置 / 默认时长 / 不计时）。

        「按 PPT 文件名配的时长」只在名字**完全对得上**时才生效，而名字是从 WPS
        窗口标题里读的，所以这里把"识别到的名字"和"实际会怎么计时"直接写出来，
        悬停一下就能确认，不用打开设置。
        """
        tip = f"PPT 计时器 v{VERSION}"
        doc = self.engine.document_key
        if doc:
            entries = self.config.get("ppt_targets", [])
            mins, name = match_ppt_target_detail(entries, doc)
            default_min = max(1, int(round(
                self._global_target_ms() / 60000.0)))
            tip += "\n当前文档：%s" % doc
            # ⚠️ 必须写 `is not None`：命中的分钟数可能是 0（不计时），
            #    用 `if mins:` 会把不计时误判成"没配到"、显示成"默认时长"。
            if mins is not None and mins == 0:
                tip += "\n倒计时：不计时（按文件名配置「%s」）" % name
            elif mins is not None:
                tip += "\n倒计时：%d 分钟（按文件名配置「%s」）" % (mins, name)
            else:
                tip += "\n倒计时：%d 分钟（默认时长）" % default_min
        try:
            self.tray.setToolTip(tip)
        except Exception:
            pass        # 无托盘（with_tray=False）时 tray 为 None，静默跳过

    def _toggle_blink(self):
        """每 500ms 翻一次明暗；闪够次数（预警 core.BLINK_TIMES 次）就停下来。

        超时的上限是 None（无限），所以只有预警阶段会自己停 ——
        停下来时必须停在"亮"上，否则颜色会卡在暗色里看着像坏了。
        """
        self._blink_ticks += 1
        self._blink_on = not self._blink_on
        if not blink_should_continue(self._blink_limit, self._blink_ticks):
            self._blink.stop()
            self._blink_on = True
        self._update_display()

    # ---- 显示 ----
    @property
    def _remaining(self):
        """剩余时间(ms)：实时取自引擎，绝不缓存。

        缓存会让"窗口上看到的目标时长"与"设置里保存的目标时长"脱节
        （启动顺序稍有变化就会读到引擎的硬编码默认值）。
        """
        return self.engine.remaining_ms

    @property
    def _elapsed(self):
        """已用时(ms)：实时取自引擎。"""
        return self.engine.elapsed_ms

    def _fmt(self, ms, ceil_s=False):
        """把毫秒格式化成 mm:ss（超过 1 小时为 hh:mm:ss）。

        ⚠️ ceil_s=True 用于**倒计时剩余时间**，这是"看着对不对"的关键：
        剩余 59.4 秒按整秒截断会显示 00:59 —— 于是一按「开始」，
        5 分钟的计时器立刻从 05:00 跳到 04:59（少了一秒），
        而且预警变色时显示的是 00:19（阈值是 20 秒），读起来对不上。
        倒计时的惯例是**向上取整**（手机上 1 分钟倒计时头一秒就显示 1:00），
        所以剩余时间进这里；正计时/超时的已用时间仍然截断（那是"已经过去多久"）。
        """
        ms = max(0, int(ms))
        total = ms // 1000
        if ceil_s and ms % 1000:
            total += 1
        h = total // 3600
        m = (total % 3600) // 60
        s = total % 60
        if h:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"

    def _fmt_remaining(self, ms):
        """倒计数显示的剩余时间（向上取整，见 _fmt）。"""
        return self._fmt(ms, ceil_s=True)

    def _update_display(self):
        eng = self.engine
        lvl = eng.warning_level
        if eng.mode == "countdown":
            if eng.no_limit:
                # 这份 PPT 配的是"不计时"（时长填 0）：浮窗固定显示 00:00，不走字。
                # 内部照常在计时（状态、用例、场次记录都不变），只是屏幕上的数字不动 ——
                # 用户要的是"这一段不用盯时间"，而一个跳动的数字反而会让人分心。
                # 颜色用字体色（no_limit 下 warning_level 恒为 NORMAL，不会变黄变红）。
                text = self._fmt(0)
                base = self._font_color
            elif self._remaining > 0:
                text = self._fmt_remaining(self._remaining)
                base = self._font_color if lvl == WarningLevel.NORMAL else COLOR_WARN
            else:
                text = "+" + self._fmt(-self._remaining)
                base = COLOR_OVERTIME
        else:
            # 正计时模式本来就没有目标，不计时这个标记对它没有意义，照常显示已用时
            text = self._fmt(self._elapsed)
            base = self._font_color
        if lvl in (WarningLevel.WARN, WarningLevel.OVERTIME) and not self._blink_on:
            color = COLOR_DIM
        else:
            color = base
        # 只有文字真的变了才 setText：QLabel 每设一次都会走一遍重新排版 + 重绘，
        # 而 _update_display 是被 100ms 的 tick 驱动的 —— 同一秒内会设 10 次同样的文字。
        # 加这道判断后，重绘从"每秒 10 次"降到"每秒 1 次"（低配教室里省一点是一点）。
        if self.label.text() != text:
            self.label.setText(text)
        # 颜色只在真正变化时重设：计时中每帧都调 setStyleSheet 会触发 Qt 反复重算样式，
        # 既费 CPU 也是控制台噪声的来源之一（闪烁期间每 0.5s 才变一次）。
        if color != self._label_color:
            self._label_color = color
            self.label.setStyleSheet(f"color: {color};")
        self._refresh_font()    # 文本长度变化时重新做宽度钳制（通常命中缓存直接返回）

    def _refresh(self):
        """按当前引擎状态重画显示（启动时用一次；之后都走 _on_tick / _on_state）。"""
        self._update_display()

    # ---- 交互 ----
    def _hit_test(self, lp):
        """窗口内坐标落在哪个缩放热区（判定逻辑见 core.hit_test，已单测）。"""
        return hit_test(lp.x(), lp.y(), self.width(), self.height(),
                        RESIZE_EDGE, RESIZE_CORNER)

    def _update_cursor(self, mode):
        """按缩放方向切换鼠标指针形状（这就是"可以拉动窗口"的视觉标记）。

        只有形状真正变化时才调 setCursor（悬停时 mouseMove 触发很频繁）。
        """
        if mode == self._cursor_mode:
            return
        self._cursor_mode = mode
        shape = Qt.ArrowCursor
        if mode:
            lr = ("l" in mode) or ("r" in mode)
            tb = ("t" in mode) or ("b" in mode)
            if lr and tb:
                # 左上↔右下 用 FDiag，右上↔左下 用 BDiag
                diag = (("l" in mode and "t" in mode)
                        or ("r" in mode and "b" in mode))
                shape = Qt.SizeFDiagCursor if diag else Qt.SizeBDiagCursor
            elif lr:
                shape = Qt.SizeHorCursor
            else:
                shape = Qt.SizeVerCursor
        self.setCursor(QCursor(shape))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            lp = global_pos(e) - self.frameGeometry().topLeft()
            mode = self._hit_test(lp)
            if mode:
                # 进入缩放：记下起始鼠标位置与起始几何
                self._resize_mode = mode
                self._resize_origin = (global_pos(e), self.geometry())
                self._drag_pos = None
            else:
                self._resize_mode = None
                self._drag_pos = lp
        super().mousePressEvent(e)

    def _do_resize(self, gp):
        """按拖拽方向改窗口几何（八方向）；字号随高度等比变化。

        几何计算在 core.resize_geometry（纯函数、已单测）。
        """
        start_gp, g = self._resize_origin
        dw = gp.x() - start_gp.x()
        dh = gp.y() - start_gp.y()
        x, y, w, h = resize_geometry(self._resize_mode, g.x(), g.y(),
                                     g.width(), g.height(), dw, dh,
                                     MIN_W, MIN_H)
        if (x, y, w, h) != (self.x(), self.y(), self.width(), self.height()):
            self.setGeometry(x, y, w, h)
            self._apply_font()                # 字号 = 高度 × FONT_PER_HEIGHT

    def mouseMoveEvent(self, e):
        gp = global_pos(e)
        if self._resize_mode and (e.buttons() & Qt.LeftButton):
            self._do_resize(gp)
            return
        if not self._resize_mode:
            # 悬停时给出缩放光标提示（已开启 mouseTracking）
            self._update_cursor(self._hit_test(gp - self.frameGeometry().topLeft()))
        if self._drag_pos is not None and (e.buttons() & Qt.LeftButton):
            self.move(gp - self._drag_pos)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._resize_mode:
            self._resize_mode = None
            self._persist_geometry()    # 缩放结束后落盘尺寸
        self._drag_pos = None
        super().mouseReleaseEvent(e)

    def leaveEvent(self, e):
        # 移出窗口时把缩放光标复位，避免指针形状"卡"在缩放态
        self._cursor_mode = None
        self.setCursor(QCursor(Qt.ArrowCursor))
        super().leaveEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Space:
            self.engine.toggle()
        elif e.key() == Qt.Key_R:
            self.engine.reset()
        elif e.key() == Qt.Key_C:
            # 用 requested_mode 判断"现在是哪个"：计时中换模式是挂起的，
            # 只看 mode 会连按都翻不动（两次都算出同一个目标模式）。
            want = ("countup" if self.engine.requested_mode == "countdown"
                    else "countdown")
            self.engine.set_mode(want)
            # 模式要落盘：右键菜单里换模式走的是 _sync_settings，键盘这条也得写，
            # 否则下次启动又变回旧模式（"我明明按 C 切成正计时了"）。
            # ⚠️ sync_target=False：这里只换了模式，**没有**改时长。此刻
            #    engine.target_ms 可能正是"按 PPT 文件名配的专属时长"，照写会把它
            #    变成全局默认值（见 _sync_settings 的说明）。
            self._sync_settings(sync_target=False)
        else:
            super().keyPressEvent(e)

    def contextMenuEvent(self, e):
        """右键菜单：菜单结构在 _build_context_menu，这里只负责"选中了什么就做什么"。

        分派用 action.data() 上的标签（而不是一长串 `if act == 某个动作对象`）：
        菜单项一多，那种写法很容易漏掉一项、也没法在菜单重建后复用。
        """
        m = self._build_context_menu()
        act = m.exec(global_pos(e))
        if act is None:
            return
        tag = act.data()
        if tag == "toggle":
            self.engine.toggle()        # 开始 / 继续 / 暂停 由一个动作分派
        elif tag == "reset":
            self.engine.reset()
        elif tag == "fullscreen":
            self._toggle_fullscreen()
        elif tag == "custom":
            v, ok = QInputDialog.getInt(self, "自定义时长", "分钟:", 5, 1, 600)
            if ok:
                self.engine.set_target(v * 60 * 1000)
                self._sync_settings()
        elif isinstance(tag, str) and tag.startswith("preset:"):
            self.engine.set_target(int(tag.split(":", 1)[1]))
            self._sync_settings()

    def set_opacity(self, v, persist=True):
        self._opacity = v
        self.setWindowOpacity(v)
        self.config.set("opacity", v, persist=persist)

    # ---- 字号 / 窗口尺寸（二者按 FONT_PER_HEIGHT 等比联动）----
    # ⚠️ 曾有个只读属性 `font_size`（`return self._font_size`），全项目无人读它
    #    —— 内部一律直接读 `self._font_size`，所以它是僵尸代码，已删。
    #    要"从外面读当前字号"，用 `config.font_pt_for_config(cfg)`（配置是唯一真相）。
    def _persist_geometry(self, persist=True):
        """记录当前窗口尺寸与派生字号。

        persist=True 立即写盘；False 只更新内存（供设置面板预览，点保存才落盘）。
        全屏属临时态，不记录。
        """
        if self._fullscreen:
            return
        self._win_w = self.width()
        self._win_h = self.height()
        self.config.set("win_w", self._win_w, persist=False)
        self.config.set("win_h", self._win_h, persist=False)
        self.config.set("font_size", self._font_size, persist=False)
        if persist:
            self.config.save()      # 三个键一次落盘（避免写三次文件）

    def set_window_size(self, w, h, persist=True):
        """直接设置窗口尺寸；字号按高度自动等比跟随。

        ⚠️ 夹取区间走 `config.clamp_window_size`（= 配置允许的 [WIN_MIN, WIN_MAX]），
        **不是**本模块的 MIN_W/MIN_H —— 后者是"鼠标拖拽不许比这更小"的**观感**下限
        （120x48，保证最小字号也清晰读得出），比配置区间（60x60）更严。用拖拽下限
        来夹"从配置恢复"的尺寸，就会出现：手改过 `config.json` 的 `win_w: 80` ->
        打开设置、什么都不改、点「取消」-> 窗口被悄悄改宽成 120（再点一次保存就
        把 120 落盘）。`resolve_window` 是这个项目里窗口尺寸的唯一真相来源，
        回滚路径必须跟它同一套区间。
        """
        w, h = clamp_window_size(w, h)
        if self._fullscreen:
            # 全屏只是临时态（尺寸不落盘）：显式改尺寸视为退出全屏，
            # 先还原全屏前的几何，避免"全屏中改字号"把窗口改成奇怪尺寸。
            self._set_fullscreen(False)
        self.resize(w, h)
        self._apply_font()
        self._update_display()
        self._persist_geometry(persist)

    def set_font_size(self, n, persist=True):
        """设置字号：按比例整体缩放窗口，保持"字号 ∝ 窗口高度"不变。

        目标高度用 height_for_font_pt(n) 精确整数化，保证"设置 Npt -> 保存 ->
        重新打开"读回的仍是 Npt（字号与高度互为整数倍，无四舍五入漂移，
        从而避免"重启后设置面板里的字号和保存的不一样"）。
        """
        n = max(FONT_MIN_PT, min(FONT_MAX_PT, int(n)))
        h = height_for_font_pt(n)                       # 精确目标高度（= 2n，整数）
        if self._fullscreen:
            self._set_fullscreen(False)                 # 同上：改字号即退出全屏
        cur_h = max(1, self.height())
        scale = float(h) / float(cur_h)
        w = max(MIN_W, int(round(self.width() * scale)))
        self.resize(w, h)
        self._apply_font()                              # -> 字号 = font_pt_for_height(h) == n
        self._update_display()
        self._persist_geometry(persist)

    def set_bg_color(self, hexv, persist=True):
        self._bg_color = hexv
        self.update()   # 触发 paintEvent 重绘背景
        self.config.set("bg_color", self._bg_color, persist=persist)

    def set_font_color(self, hexv, persist=True):
        self._font_color = hexv
        self._update_display()
        self.update()   # 右下角缩放手柄用的是字体色，需重绘
        self.config.set("font_color", self._font_color, persist=persist)

    def set_autostart(self, on, persist=True):
        on = bool(on)
        self.config.set("autostart_wps", on, persist=persist)
        self.engine.set_autostart(on)
        # 托盘菜单是长驻对象，勾选态需要同步（右键菜单是临时对象，每次新建时现读配置）
        if hasattr(self, "_tray_autostart"):
            self._tray_autostart.setChecked(on)

    def set_sound_volume(self, v, persist=True):
        """设置提示音音量（0~100）。

        与别的 set_xxx 一样：立即生效 + 写内存配置（persist=False 供设置面板预览，
        点「保存」才落盘）。音量交给 sound 模块保管（播放器每次播放现读它），
        所以这里不需要缓存到 self 上。

        ⚠️ 取值范围在这里收敛（而不是靠调用方）：手改配置写成 150 / -3 / "abc"
        时，播放器拿到的必须是合法值 —— 详见 config.sound_volume_setting。
        """
        v = max(SOUND_VOLUME_MIN, min(SOUND_VOLUME_MAX, int(round(v))))
        sound_set_volume(v)
        self.config.set("sound_volume", v, persist=persist)

    # ---- 全屏（大字显示）----
    def _toggle_fullscreen(self, *_):
        """在"整屏大字"与"普通悬浮窗"之间切换（右键菜单、托盘菜单共用）。

        接 *_：QAction.triggered 会带一个 checked 参数，直接当槽用时不能多收参数。
        """
        self._set_fullscreen(not self._fullscreen)

    def _set_fullscreen(self, on):
        on = bool(on)
        if on == self._fullscreen:
            return
        self._fullscreen = on
        if on:
            # 进入全屏：保存全屏前的精确几何（位置+尺寸），退出时据此原样还原
            self._normal_geom = self.geometry()
            sg = QApplication.primaryScreen().geometry()
            self.setGeometry(sg)
        else:
            # 退出全屏：还原全屏前的位置与尺寸（字号随后按高度自动重算）
            if self._normal_geom is not None:
                self.setGeometry(self._normal_geom)
            else:
                self.resize(self._win_w, self._win_h)
                self._place_topright()
        # 字号始终 = 窗口高度 * FONT_PER_HEIGHT：放大与还原都统一在此重算，
        # 且布局已取消尺寸约束，窗口可自由收缩，不会再出现“大窗小字”。
        self._apply_font()
        self.show()
        self.update()

    # 当引擎模式/时长变化同步写盘
    def _sync_settings(self, sync_target=True):
        """把引擎当前设置落盘。

        ⚠️ `sync_target=False` 只用于"仅改了模式"的场合（C 键切倒计时/正计时）：
        此时 `engine.target_ms` 可能正是**按 PPT 文件名配的专属时长**（进全屏时由
        `_apply_doc_target` 换上去的），若一并写进全局默认 `config["target_ms"]`，
        用户按一下 C 键就把"默认时长"改成了这份 PPT 的专属值 —— 之后打开任何
        没配过时长的 PPT 都按它倒计时，而且**已经落盘**（用户完全不知情）。
        只改了模式就只写模式，别顺手把"当前生效时长"当成"用户设的默认时长"。
        """
        # 模式写 requested_mode（用户想要的）而不是 mode（当前正在跑的）：
        # 计时中换模式是"挂起、这场结束生效"（见 core.TimerCore.set_mode），
        # 这里若写 mode，用户刚选的正计时会被旧值盖掉 —— 下次启动又变回去。
        self.config.set("mode", self.engine.requested_mode)
        if sync_target:
            self.config.set("target_ms", self.engine.target_ms)
        # warn_ms 不会被"按文件名配时长"改写（_apply_doc_target 只动 target 与 no_limit），
        # 所以它任何时候都等于用户设的值，照写。
        self.config.set("warn_ms", self.engine.warn_ms)

    # ---- 全屏置顶（KWin/X11）----
    def _place_topright(self):
        """绕过 WM 后窗口管理器不再负责摆放，手动定位到主屏右上角。"""
        try:
            sg = QApplication.primaryScreen().availableGeometry()
            self.move(sg.right() - self.width() - 24, sg.top() + 24)
        except Exception:
            pass
