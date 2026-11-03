"""图形化设置面板（M3）。

交互模型（用户要求）：
  - 控件改动 = 实时预览（立即应用到悬浮窗，但只改内存、不写盘）。
  - 点「保存」= 把当前全部配置写进 ~/.config/ppt_timer/config.json。
  - 点「取消」或关窗口 = 放弃未保存的改动，回滚到打开时的值。
  - 重新打开 = 直接从配置文件加载（上次保存的结果）。

版面：**五个选项卡**（v1.9.0 起四个，v1.15.0 加「打赏」）。
  之前所有设置挤在一个 QFormLayout 里，整页自然高度 900px 出头 ——
  在 768p 的机器上会被压扁，压扁后布局失效、表格和下面的提示文字会重叠。
  现在按语义分成「计时 / 外观 / 提示音 / 按PPT时长 / 打赏」5 页，
  每页高度都很短，任何屏幕都放得下，找设置也快。
  各页统一使用本模块顶部的布局常量（间距、列宽、按钮尺寸），
  要整体调观感只改那几个常量即可。

一致性保证（重要，修复「软件打开加载的配置和设置里显示的配置不一样」）：
  1. 面板显示的每一项都**只从配置文件读取**（open_settings 已先 config.reload()），
     绝不读"窗口/引擎的实时状态"——全屏、拖拽缩放这类临时态不会污染面板显示。
  2. 每个控件只回写自己对应的那一个配置键（_on_xxx 各管一个），
     不再"一改动就把所有控件的值整体覆盖一遍"，避免控件的取整/量程把存储值静默改掉
     （例如透明度滑杆量程 30~100%，整体覆盖会把存着的 0.2 变成 0.3）。
  3. 窗口尺寸/字号统一由 config.resolve_window 解出，与软件启动时同源。

包含：模式 / 目标时长 / 预警提前 / 字体大小 / 透明度 / UI 背景色 / 字体颜色 /
      自动开始(WPS 全屏) / 提示音开关 / 提示音音量 / 预警·超时提示音（内置预设或自定义）/
      按 PPT 文件名设置不同倒计时时长（选文件 / 拖文件 / 取当前打开的，均可不放映）/
      打赏（微信·支付宝收款码，可点开大图、可保存到本地）。

打赏页（v1.15.0，用户要求"请我喝杯咖啡 + 两个收款码"）：见 _build_donate_page。
  两个码并排、点一下弹大图（200px 在桌面上够扫，但大屏离得远时大图更好扫）、
  每个码下面一个「保存…」按钮。素材缺失时降级成一行说明，**绝不抛异常**
  （本页的回调都在 Qt 槽里，抛了就是 abort）。

提示音（v1.6.0，用户要求）：**同一时刻只响一个**。
  · 换一个提示音 / 再点一次「试听」-> 立即停掉上一个，只播新的（不会叠在一起）；
  · 不播时「试听」按钮显示为「试听」，正在播时显示为「停止」，再点一下即停；
  · 点「保存」「取消」或直接关窗口 -> 立即停止正在播放的提示音。
提示音音量（v1.14.0，用户要求）：一个 0~100 的**软件音量**（0 = 静音），
预警音与超时音共用；拖滑杆即时生效（正在试听的那一声也跟着变），
点「保存」才写进配置文件。
"""
import functools
import os
import shutil

from .qt_compat import (Qt, QTimer, QDialog, QFormLayout, QHBoxLayout, QVBoxLayout,
                         QSpinBox, QSlider, QCheckBox, QComboBox, QLabel, QColor,
                         QPushButton, QColorDialog, QFileDialog, QFontMetrics,
                         QDialogButtonBox, dialog_exec, QDesktopServices, QUrl,
                         QTableWidget, QTableWidgetItem, QHeaderView,
                         QAbstractItemView, QTabWidget, QFrame, QWidget,
                         QApplication, QPalette, QCursor, QPixmap, notify)
from .config import (resolve_window, font_pt_for_config,
                     normalize_target_min, clean_ppt_targets,
                     iter_ppt_targets, ppt_name_from_path,
                     PRESENTATION_FILTER,
                     num_setting, int_setting, bool_setting,
                     color_setting, mode_setting, str_setting,
                     sound_volume_setting,
                     TARGET_MIN_MIN, TARGET_MIN_MAX, NO_TIMER_MIN,
                     SOUND_VOLUME_MIN, SOUND_VOLUME_MAX)
from .core import FONT_MIN_PT, FONT_MAX_PT, name_stem
from .sound import (list_presets, play_beep, play_file, user_sounds_dir,
                    stop_sound, is_playing, set_volume as sound_set_volume)
from .donate import qr_entries
from . import VERSION

CUSTOM_ITEM = "__custom__"      # 下拉里"自定义文件…"的哨兵值

# ---- 版面常量（四个选项卡共用，调观感只改这里）------------------------------
DIALOG_MARGIN = 12          # 对话框四周留白
PAGE_MARGIN = 14            # 每个选项卡内容的留白
PAGE_SPACING = 10           # 页内"表单 / 提示 / 分隔线"之间的竖直间距
ROW_SPACING = 9             # 表单行的行间距
LABEL_TO_FIELD = 12         # 标签与控件之间的横向间距
COL_SPACING = 8             # 同一行里控件之间的横向间距
# 标签列宽度：**按当前字体量出来的实际宽度**（见 _grow_label_col），不是写死的数。
# ⚠️ 曾经写死 104：结果最长的那条「目标时长（默认）」比 104 宽，被 setFixedWidth
#    从**左边**裁掉，用户看到的是"时长（默认）"（少了一个"目"和"标"）。
#    换个主题字体或改字号就更不准 —— 所以改成量出来、且只增不减。
LABEL_COL_MIN_W = 104       # 下限：窄字体下标签列也别太挤
LABEL_PAD = 8               # 量出来的宽度再加一点余量，避免贴边
FIELD_W = 300               # 字段列宽度（各页统一 → 控件宽窄一致、右侧留白一致）
SWATCH_W, SWATCH_H = 96, 33  # 颜色按钮尺寸（固定，别撑成一整条色带）
# ⚠️ SWATCH_H 只是**兜底值**（实测 PyQt5 默认样式下拉框自然高 33），真正用的是
#    `input_row_height()` 现量出来的高度：色块行若比别的行矮，QFormLayout 的行距
#    就会一行大一行小，整页看着"松松紧紧"（v1.9.0 写死 26 就是这个毛病；
#    写死 33 在换了主题字体/字号的机器上同样会不齐）。
AUDITION_W = 76             # 「试听 / 停止」按钮宽度（固定，切换时不抖）
OP_LABEL_W = 42             # 透明度百分比标签宽度（固定，"30%"~"100%" 都不抖）
VOL_LABEL_W = 42            # 音量百分比标签宽度（与透明度那行同宽，两页观感一致）
TABLE_MIN_H = 150           # PPT 表格最小高度（约显示 4 行）
HINT_MAX_W = 400            # 提示文字的换行宽度上限
MIN_W = 500                 # 对话框最小宽度
# 选项卡页签的内边距（v1.15.1 用户要求"5 个页签打开就都得看见"）。
# ⚠️ 为什么要显式钉死：QTabBar 每个页签的左右内边距由**平台样式**决定（本机 offscreen
#    默认约 12~13px/侧）。只要某台机器的样式偏胖一点、字体大一点，5 个页签的总宽就会
#    超过对话框宽度 —— Qt 不会换行、也不会缩小字号，而是**加一对左右滚动箭头**，
#    于是在用户看来最后那个「打赏」页"根本不存在"（要点右箭头才出来）。
#    钉成 9px/侧 之后页签宽度不再随样式漂移；配合把文字缩短
#    （「按 PPT 配时长」-> 「按PPT时长」），留出的余量足够应付字体/样式差异。
TAB_PAD_X = 9               # 页签左右内边距（越小越紧凑）
TAB_PAD_Y = 6               # 页签上下内边距
QR_SIZE = 200               # 打赏页二维码的显示边长
# ⚠️ 为什么是 200：屏幕上的二维码有明确的最小尺寸经验值 —— 桌面显示器**最低 200px**、
#    建议 300~400px（低于 200px 时摄像头分辨不出单个模块）。网上各路"二维码尺寸指南"
#    给的口径一致（手持 2cm / 屏幕 200px / 扫码距离÷10 为最小边长）。
#    两个码并排 = 200*2 + 18(列间距) = 418，仍在 MIN_W 扣掉留白后的 448 以内，不用加宽对话框。
#    真要更大就点图弹大图（QR_BIG），那是给"扫不动"兜底的。
QR_BIG = 400                # 点开后的大图边长（在大屏上从半米外也能扫）
QR_COL_SPACING = 18         # 两个二维码之间的横向间距（比一般控件间距大，两码别挨太近）
QR_SAVE_W = 88              # 每个码下面的「保存…」按钮宽度（两个等宽才看着齐）
QR_BORDER = "#D0D0D0"       # 二维码外框线：白底图在浅色主题下会"糊"进背景，加一圈细线
# 上面这几个数是配套的，改一个要顺手核一下总宽：
#   14(PAGE_MARGIN) + 标签列(量出来，约 104~130) + 12(标签↔字段) + 300(字段)
#   + 14(PAGE_MARGIN) + 12*2(DIALOG_MARGIN) ≈ 470~500 —— MIN_W 取 500
#   保证最长的标签也放得下、不被挤。

# ⚠️ 为什么字段列是"固定 300px"而不是像原来那样拉满整页：
#    拉满时每页的控件宽度由该页最长的那一行决定 —— 结果「计时」页 332、
#    「外观」页 375、「提示音」页 365，切页时控件宽窄来回跳，右边留白也不齐，
#    整体看着松散。现在四页共用 FIELD_W，所有控件等宽、右边界一致。
#
# ⚠️ 为什么要给提示文字设宽度上限：QLabel 开了 wordWrap 后，sizeHint 仍按"整段
#    不换行"算宽度。一条长提示就能把页面 sizeHint 顶到 600+，真机上对话框会被
#    撑到 650px 宽（本机用 offscreen 渲染时因为不响应 sizeHint 看不出来）。
#    卡住上限后：文字照常自动换行，但对话框宽度只由下面这些常量和表格决定。


def input_row_height(parent=None, fallback=SWATCH_H):
    """当前样式/字体下，输入框/下拉框的**自然高度**（色块要与它等高）。

    ⚠️ 为什么必须现量而不能写死：色块是 `setFixedSize` 钉死高度的，而
    QFormLayout 的行距由每行**控件自身的高度**决定 —— 只要色块和输入框不一样高，
    整页的行距就会一行大一行小（"松松紧紧"）。而"输入框多高"是样式 + 字号决定的：
    实测同是这个程序，在 PyQt5 默认样式下量到过 40 / 34 / 27 三种值（随对话框
    被压缩的程度变），换主题字体还会再变。所以这里拿一个真的 QComboBox 量一次。

    fallback：量不出来（没有 QApplication 等异常情况）时退回 SWATCH_H。
    """
    try:
        ref = QComboBox(parent)
        h = ref.sizeHint().height()
        ref.hide()
        ref.deleteLater()
        if 12 <= h <= 200:
            return h
    except Exception:
        pass
    return fallback


def _muted_hex():
    """提示文字的灰：由当前调色板推出来，深色主题下也不会看不清。"""
    try:
        pal = QApplication.palette()
        fg = pal.color(QPalette.WindowText)
        bg = pal.color(QPalette.Window)
        k = 0.45
        return QColor(int(fg.red() * k + bg.red() * (1 - k)),
                      int(fg.green() * k + bg.green() * (1 - k)),
                      int(fg.blue() * k + bg.blue() * (1 - k))).name()
    except Exception:
        return "#666666"


def _style_hint(lbl):
    """把标签做成"提示文字"：淡一点、小一号（按系统字体相对缩小，不写死 px）。"""
    lbl.setWordWrap(True)
    lbl.setStyleSheet("color: %s;" % _muted_hex())
    try:
        f = lbl.font()
        f.setPointSize(max(8, f.pointSize() - 1))
        lbl.setFont(f)
    except Exception:
        pass
    try:                       # 换行宽度上限，别让长提示把对话框顶宽（见顶部说明）
        lbl.setMaximumWidth(HINT_MAX_W)
    except Exception:
        pass
    return lbl


def _hint(text):
    """新建一个提示标签（说明性文字，不参与配置读写）。"""
    return _style_hint(QLabel(text))


def _sep():
    """一条水平分隔线，用来把"开关"和"明细"分开。"""
    line = QFrame()
    line.setFrameShape(QFrame.HLine)
    line.setFrameShadow(QFrame.Sunken)
    return line


def _center_hint(text):
    """居中显示的说明文字（水平居中 + 按固定宽度换行），返回一个**布局**。

    ⚠️ 这里连踩两个坑，所以写法看着绕，别"简化"：
      ① 直接 `addWidget(lbl, 0, Qt.AlignHCenter)` 不行：QLabel 开了 wordWrap 后
         一旦带 alignment，布局就按 sizeHint 给宽度，标签缩成很窄一条，折行断在
         半个词里（实测变成"…方便手 / 机扫；…"）；
      ② 改成"左右各一个弹簧"也不行：弹簧的拉伸因子是 1、标签是 0，多余空间会
         **全部**分给弹簧，标签仍然停在 sizeHint 的宽度上（实测还是只折成 ~156px）。
    所以干脆给标签一个**确定宽度**（HINT_MAX_W，与别的页面同口径，避免长提示把
    对话框顶宽），再夹在两个弹簧中间 —— 宽度确定、换行点正常、整体居中。
    """
    lbl = _hint(text)
    try:
        lbl.setFixedWidth(HINT_MAX_W)
    except Exception:
        pass
    lbl.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.addStretch(1)
    row.addWidget(lbl)
    row.addStretch(1)
    return row


def _preview_only(fn):
    """实时预览回调的包装：加载初值期间屏蔽信号触发的 _on_xxx。

    控件只是在对齐状态，没必要（也不能）重放一遍预览 ——
    原先每个 _on_xxx 开头都写一遍 `if self._loading: return`，容易漏。
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        if self._loading:
            return None
        return fn(self, *args, **kwargs)
    return wrapper


class _PptTable(QTableWidget):
    """可以"把文件直接拖进来"的表格。

    用户不需要先放映一遍：在文件管理器里选中 PPT 拖到这张表上即加入一行
    （配合「选择 PPT 文件…」按钮，两条路都通）。
    """

    def __init__(self, on_files, parent=None):
        super().__init__(0, 2, parent)
        self._on_files = on_files
        # DropOnly：只接收外部拖入，不让表格内部行被拖动排序（保持行序稳定）
        try:
            self.setDragDropMode(QAbstractItemView.DropOnly)
        except Exception:
            pass
        self.setAcceptDrops(True)
        try:
            self.viewport().setAcceptDrops(True)
        except Exception:
            pass

    @staticmethod
    def _local_files(event):
        """从拖拽事件里取出本地文件路径（非文件拖拽返回空列表）。"""
        try:
            md = event.mimeData()
            if not md.hasUrls():
                return []
            out = []
            for u in md.urls():
                try:
                    if u.isLocalFile():
                        p = u.toLocalFile()
                        if p:
                            out.append(p)
                except Exception:
                    continue
            return out
        except Exception:
            return []

    def dragEnterEvent(self, event):
        if self._local_files(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if self._local_files(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        paths = self._local_files(event)
        if not paths:
            event.ignore()
            return
        self._on_files(paths)
        event.acceptProposedAction()


class _ClickableLabel(QLabel):
    """能被点击的图片标签（用来承载二维码：点一下弹大图）。

    ⚠️ 为什么不用 `QPushButton` + `setIcon`：按钮会把图片缩放/加内边距，
    200px 的二维码放进按钮里实际只剩 180 出头，还容易被样式表画出边框与高亮；
    QLabel 能精确控制像素尺寸。而 QLabel 本身**没有 clicked 信号**，
    所以这里覆写 mouseReleaseEvent 调一个普通回调 —— 为了一个小控件去定义
    `Signal` 没必要，回调存在实例属性上即可。
    """

    def __init__(self, on_click=None, parent=None):
        super().__init__(parent)
        self._on_click = on_click
        try:
            self.setCursor(QCursor(Qt.PointingHandCursor))   # 提示"这里可以点"
        except Exception:
            pass

    def mouseReleaseEvent(self, event):
        try:
            if self._on_click is not None and event.button() == Qt.LeftButton:
                self._on_click()
        except Exception:
            pass        # 回调里绝不能抛：Qt 槽里未捕获异常 = abort（整个程序消失）
        super().mouseReleaseEvent(event)


class SettingsDialog(QDialog):
    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.window = window
        self.engine = window.engine
        self.config = window.config
        self.setWindowTitle(f"计时器设置（v{VERSION}）")
        self.setMinimumWidth(MIN_W)
        self.setWindowModality(Qt.ApplicationModal)
        # 先把 _on_xxx 依赖的自定义属性初始化好，避免加载时信号触发时缺失
        # （一律走 config 的容错取值：config.json 允许手改，写错类型不能让面板打不开）
        self.bg_hex = color_setting(self.config, "bg_color", "#12121E")
        self.font_hex = color_setting(self.config, "font_color", "#FFFFFF")
        self.warn_snd = str_setting(self.config, "sound_warn_file", "")
        self.ot_snd = str_setting(self.config, "sound_overtime_file", "")
        # 打赏页的素材列表：页面建造时会重新赋值（见 _build_donate_page）。
        # 这里先给个空默认值 —— 那几个回调（_save_qr / _show_qr_big）依赖它，
        # 万一将来有人调整建造顺序，缺这个属性就是 AttributeError，而它跑在槽里。
        self.qr_entries = []
        self.qr_labels = []
        # 试听状态：同一时刻只响一个（见 _audition）；_playing_kind 记"当前在响哪一个"
        self._aud_btns = {}
        self._playing_kind = None
        # 轮询播放状态，把"试听"按钮显示成"停止"（播完自动变回来）；仅在有声音时运行
        self._snd_tick = QTimer(self)
        self._snd_tick.setInterval(300)
        self._snd_tick.timeout.connect(self._sync_audition_buttons)
        # 加载初值期间屏蔽信号触发的 _on_xxx（控件只是对齐状态，无需重放预览）
        self._loading = True
        # 标签列宽度：先备好"当前值 + 装过的标签"，_add_field 每加一行都会按字体量一遍
        self._label_w = LABEL_COL_MIN_W
        self._labels = []
        self._indent_boxes = []      # 用 _indent_row 建的行（左边界要跟着标签列宽走）
        # 输入框行的自然高度（色块/滑杆都按它对齐；见 input_row_height）
        self._input_h = input_row_height(self)
        self._build()
        self._load()
        self._loading = False
        # 打开时拍快照（取自配置文件），取消时据此回滚
        self._snap = self._take_snapshot()
        # 进入"预览"状态：此后除「保存」之外的任何 save() 都会被跳过（见
        # config.Config.begin_preview）。面板打开期间会**自动落盘**的路径是存在的 ——
        # 最典型的是"这一场放映结束"（engine.reset -> add_session -> save），
        # 它是 QTimer 驱动的，模态面板拦不住。不挡住它，用户的"实时预览"就被
        # 悄悄固化了：点「取消」也回不去（reload 读回来的正是被污染的文件）。
        self.config.begin_preview()

    # ---- 构建 UI ----
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(DIALOG_MARGIN, DIALOG_MARGIN,
                                DIALOG_MARGIN, DIALOG_MARGIN)
        root.setSpacing(PAGE_SPACING)
        self.tabs = QTabWidget()
        # 文档模式：选项卡外观更扁平、少一圈边框，省下的高度留给内容
        try:
            self.tabs.setDocumentMode(True)
        except Exception:
            pass
        self._compact_tabs()
        self.tabs.addTab(self._build_timing_page(), "计时")
        self.tabs.addTab(self._build_look_page(), "外观")
        self.tabs.addTab(self._build_sound_page(), "提示音")
        self.tabs.addTab(self._build_ppt_page(), "按PPT时长")
        # ⚠️ 「打赏」**追加在最后**，别插到前面：单测里用固定下标取页面
        #    （setCurrentIndex(1) 是「外观」、setCurrentIndex(2) 是「提示音」），
        #    插到中间会让那些用例悄悄地量到别的页。
        self.tabs.addTab(self._build_donate_page(), "打赏")
        root.addWidget(self.tabs, 1)
        root.addLayout(self._build_footer())

    def _compact_tabs(self):
        """压窄选项卡页签，保证 5 个页签在对话框自然宽度下**全部可见**（v1.15.1）。

        ⚠️ 为什么要显式设内边距（详见 TAB_PAD_X 的注释）：页签宽度由平台样式决定，
        换台机器就可能变胖 -> 总宽超过对话框 -> Qt 加一对滚动箭头 -> 最后那个页签
        在用户看来"不存在"。这里把内边距钉死成小值，宽度就不再随样式漂移。

        只设 padding / margin，**不碰颜色、背景、选中态**，其余观感仍由当前主题样式绘制；
        任何异常都吞掉（这里若抛，就是"设置面板打不开"）。
        """
        try:
            bar = self.tabs.tabBar()
            bar.setStyleSheet("QTabBar::tab { padding: %dpx %dpx; margin: 0px; }"
                              % (TAB_PAD_Y, TAB_PAD_X))
            bar.setExpanding(False)          # 页签按内容宽度排，别被抻开
        except Exception:
            pass

    def _form_page(self):
        """建一个"表单页"：返回 (页 QWidget, 页竖直布局, 表单布局)。

        排版规则（四页完全一致，切页时观感才稳）：
          · 标签**右对齐**，标签列宽度按当前字体重出来的最长标签统一（见 _grow_label_col）
            —— 长短不一的标签不会让控件左边界参差不齐，各页之间也对得齐；
          · 字段宽度固定为 FIELD_W（FieldsStayAtSizeHint + 逐个设最小宽度，
            见 _add_field）—— 不再"谁最长就把整列撑多宽"。
        """
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(PAGE_MARGIN, PAGE_MARGIN, PAGE_MARGIN, PAGE_MARGIN)
        v.setSpacing(PAGE_SPACING)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(LABEL_TO_FIELD)
        form.setVerticalSpacing(ROW_SPACING)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFormAlignment(Qt.AlignLeft | Qt.AlignTop)
        try:
            form.setFieldGrowthPolicy(QFormLayout.FieldsStayAtSizeHint)
        except Exception:
            pass
        v.addLayout(form)
        return page, v, form

    def _label_text_w(self, text):
        """量一段标签文字需要多宽（px，带 LABEL_PAD 余量）。"""
        try:
            fm = QFontMetrics(self.font())
            try:
                w = fm.horizontalAdvance(text)          # Qt 5.11+
            except AttributeError:
                w = fm.width(text)
            return int(w) + LABEL_PAD
        except Exception:
            return LABEL_COL_MIN_W

    def _grow_label_col(self, need):
        """把标签列宽度放宽到 need（**只增不减**），并把已建的标签一起改过来。

        为什么不写死一个宽度、也不"各自 setFixedWidth(自己需要)":
        前者会把长标签裁剪（见 LABEL_COL_MIN_W 的说明），后者会让每一行的标签框
        宽度各不相同 —— 而 QFormLayout 是**按最宽的那个**排整列的，
        于是短标签右对齐后位置五花八门，字段左边界也不再是一条竖线。
        """
        if need <= self._label_w:
            return
        self._label_w = need
        for lbl in self._labels:
            try:
                lbl.setFixedWidth(self._label_w)
            except Exception:
                pass
        # ⚠️ 那些"不在表单里、但要和字段列对齐"的动作按钮行（见 _indent_row）也要跟着挪：
        #    它们的左缩进是按 _label_w 算的，若只在建造时算一次，后面某一页出现了
        #    更长的标签（把标签列撑宽）就会让它们错位 —— 这类"隐式依赖建造顺序"的
        #    毛病最难查，所以统一在这里同步，与建造顺序无关。
        for box in self._indent_boxes:
            try:
                box.setContentsMargins(self._indent_left(), 0, 0, 0)
            except Exception:
                pass

    def _indent_left(self):
        """动作按钮行的左缩进 = 标签列 + 标签与控件之间的间距（与字段列左边界一致）。"""
        return self._label_w + LABEL_TO_FIELD

    def _add_field(self, form, label, field, width=FIELD_W):
        """加一行表单：标签固定宽 + 字段统一宽（见 _form_page 的排版规则）。

        ⚠️ 标签为什么要自己做成一个**定宽**的 QLabel 塞进去，而不是直接
        `form.addRow("文字", 控件)`：QFormLayout **没有** `setColumnMinimumWidth`
        （那是 QGridLayout 的方法，调了会 AttributeError 被静默吞掉），
        于是每页的标签列宽度都只按本页最长标签算 —— 实测「计时」页字段从 x=130
        开始、「外观」页 x=82、「提示音」页 x=91，切页时控件左边界来回跳。
        自己定宽后四页的字段左边界完全一致。

        field 可以传 QWidget（下拉/数字框/色块）或 QLayout（"滑杆 + 数值"这类组合行，
        组合行内部自己分配宽度）。width=None 表示不动字段宽度
        （色块这种自带 setFixedSize 的用）。
        """
        lbl = QLabel(label)
        self._labels.append(lbl)
        self._grow_label_col(self._label_text_w(label))
        try:
            lbl.setFixedWidth(self._label_w)
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        except Exception:
            pass
        if isinstance(field, QWidget) and width:
            try:
                field.setMinimumWidth(width)
            except Exception:
                pass
        form.addRow(lbl, field)
        return field

    @staticmethod
    def _row_box(*widgets):
        """把若干控件横排成一行（表单的"字段"位置可以放布局）。"""
        box = QHBoxLayout()
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(COL_SPACING)
        for wd in widgets:
            box.addWidget(wd)
        return box

    def _build_footer(self):
        """底部：左边一句"怎么生效"的说明，右边「保存 / 取消」。"""
        row = QHBoxLayout()
        row.setSpacing(COL_SPACING)
        row.addWidget(_hint("改动即时预览，点「保存」才生效。"), 1)
        btns = self._make_buttons()
        btns.accepted.connect(self._save)
        btns.rejected.connect(self.reject)
        row.addWidget(btns, 0)
        return row

    @staticmethod
    def _make_buttons():
        """建「保存 / 取消」。

        ⚠️⚠️ 必须用 `addButton(文字, 角色)` 建**自定义**按钮，**不能**用
        `QDialogButtonBox.Save | Cancel` 再 `setText("保存")`。原因（实测）：
        QDialogButtonBox 收到 `QEvent.LanguageChange` 时会 `retranslateStrings()`
        把**标准按钮**的文字重译回英文；而这个事件是 Qt 自己广播的全局事件 ——
        只要应用里发生了"首次加载某个插件 / 主题 / locale"之类的事就会来一发
        （本机复现：`QPixmap.save()` 保存一张 PNG 就会触发）。
        于是用户看到"保存/取消"时而中文、时而英文（用户第 7 轮报过这个现象）。
        自定义按钮不在标准按钮表里，`retranslateStrings()` 不会碰它，文字恒定。
        """
        btns = QDialogButtonBox()
        try:
            save_btn = btns.addButton("保存", QDialogButtonBox.AcceptRole)
            cancel_btn = btns.addButton("取消", QDialogButtonBox.RejectRole)
            for b in (save_btn, cancel_btn):
                b.setMinimumWidth(84)       # 两个按钮一样宽，看着才齐
            save_btn.setDefault(True)       # 回车 = 保存
            save_btn.setAutoDefault(True)
        except Exception:
            pass
        return btns

    # ---- 页①：计时 ----
    def _build_timing_page(self):
        page, v, form = self._form_page()

        # 页首/页中的说明文字；「模式」改成挂起时会在这段后面补一句（见 _update_mode_hint）
        self._timing_hint_base = ("「目标时长」是所有 PPT 的默认值；"
                                 "某份 PPT 若在「按PPT时长」里单独配过，"
                                 "放映那份时用它的时长。")
        self.timing_hint = _hint(self._timing_hint_base)

        self.mode_cb = QComboBox()
        self.mode_cb.addItem("倒计时", "countdown")
        self.mode_cb.addItem("正计时", "countup")
        self.mode_cb.setToolTip("倒计时：从设定时长往下走，到 0 变红并提示。\n"
                                "正计时：从 0 往上计，只看用了多久。")
        self.mode_cb.currentIndexChanged.connect(self._on_mode)
        self._add_field(form, "模式", self.mode_cb)

        # 目标时长（分钟）—— 所有 PPT 的默认值；单份 PPT 可在下面单独配置
        self.target_sp = QSpinBox()
        self.target_sp.setRange(1, 600)
        self.target_sp.setSuffix(" 分钟")
        self.target_sp.setSingleStep(1)
        self.target_sp.setToolTip(
            "所有 PPT 通用的默认倒计时时长。\n"
            "如果某一份 PPT 在「按PPT时长」里配过，放映那份时会用配置的时长。")
        self.target_sp.valueChanged.connect(self._on_target)
        self._add_field(form, "目标时长（默认）", self.target_sp)

        # 预警提前（秒）
        self.warn_sp = QSpinBox()
        self.warn_sp.setRange(0, 600)
        self.warn_sp.setSuffix(" 秒")
        self.warn_sp.setSingleStep(5)
        self.warn_sp.setToolTip("倒计时只剩这么多秒时进入预警："
                                "数字变黄、闪烁 7 次后停在黄色上，并按设置播放预警提示音。\n"
                                "填 0 = 不预警。")
        self.warn_sp.valueChanged.connect(self._on_warn)
        self._add_field(form, "预警提前", self.warn_sp)

        v.addWidget(self.timing_hint)
        v.addWidget(_sep())

        # 自动开始 / 复位
        self.auto_cb = QCheckBox("WPS 全屏自动计时（进全屏重新计时、退出全屏复位）")
        self.auto_cb.setToolTip(
            "进入 WPS 全屏放映：清零并重新开始计时；\n"
            "退出全屏：计时器复位 —— 下一次全屏再从 0 重新计时。\n"
            "每一场放映都是一段独立完整的计时，不与上一场累加。")
        self.auto_cb.toggled.connect(self._on_autostart)
        v.addWidget(self.auto_cb)
        v.addWidget(_hint("关掉它也能用：手动在悬浮窗上右键开始 / 暂停 / 重置。"))
        v.addStretch(1)
        return page

    # ---- 页②：外观 ----
    def _build_look_page(self):
        page, v, form = self._form_page()

        # 字体大小（pt）—— 字号与窗口高度等比联动：改这里会整体缩放窗口
        # 量程与 core 的钳制区间一致，保证存储值总能被面板原样表示出来
        self.font_sp = QSpinBox()
        self.font_sp.setRange(FONT_MIN_PT, FONT_MAX_PT)
        self.font_sp.setSuffix(" pt")
        self.font_sp.setSingleStep(2)
        self.font_sp.setToolTip("悬浮窗上数字的大小。\n"
                                "字号与窗口高度是等比的，所以调它等于整体缩放悬浮窗。")
        self.font_sp.valueChanged.connect(self._on_font)
        self._add_field(form, "字体大小", self.font_sp)

        # 透明度
        self.op_slider = QSlider(Qt.Horizontal)
        self.op_slider.setRange(30, 100)
        # 不画刻度：默认样式的刻度是一排小竖线/小方点，挤在 250px 的滑杆下面
        # 看着很碎；数值交给右边的百分比标签，已经足够清楚。
        self.op_slider.setTickPosition(QSlider.NoTicks)
        # 滑杆 + 数值合计刚好 FIELD_W，与同页其它字段右边界对齐
        self.op_slider.setMinimumWidth(FIELD_W - OP_LABEL_W - COL_SPACING)
        # 行高与同页的输入框/色块一致，切页与逐行看都齐（见 input_row_height）
        self.op_slider.setMinimumHeight(self._input_h)
        self.op_label = QLabel()
        self.op_label.setFixedWidth(OP_LABEL_W)   # 固定宽度：数字从 30% 到 100% 都不抖
        self.op_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.op_slider.valueChanged.connect(self._on_opacity)
        self._add_field(form, "透明度", self._row_box(self.op_slider, self.op_label))

        # UI 背景色 / 字体颜色：固定尺寸的"色块 + 色值"按钮
        # （width=None：色块自带 setFixedSize，不能被设成字段列宽）
        self.bg_btn = QPushButton()
        self._init_swatch(self.bg_btn, "选择悬浮窗的背景色")
        self.bg_btn.clicked.connect(self._pick_bg)
        self._add_field(form, "UI 背景色", self.bg_btn, width=None)

        self.font_btn = QPushButton()
        self._init_swatch(self.font_btn, "选择计时数字的颜色")
        self.font_btn.clicked.connect(self._pick_font)
        self._add_field(form, "字体颜色", self.font_btn, width=None)

        v.addWidget(_hint("字号与悬浮窗高度等比：改字号等于整体缩放窗口，"
                          "拖拽窗口大小也会同步改字号。\n"
                          "颜色和透明度的效果直接看右上角的悬浮窗——那就是实时预览。"))
        v.addStretch(1)
        return page

    def _init_swatch(self, btn, tip):
        """把按钮做成固定尺寸的色块（避免被拉成一整条宽色带）。"""
        btn.setFixedSize(SWATCH_W, self._input_h)
        btn.setToolTip(tip + "（点一下打开取色板）")
        try:
            btn.setCursor(QCursor(Qt.PointingHandCursor))
        except Exception:
            pass

    def _indent_row(self, *widgets):
        """把控件放到"字段列"上：左侧空出标签列的宽度，与表单里的控件左边界对齐。

        用途：那些不属于任何一行的**动作按钮**（例如「打开提示音所在文件夹…」）。
        原来直接 `v.addWidget(...)` 贴在页面最左边，和上面的下拉框左边界差 116px，
        看着像从表单里掉出来的一块；现在与字段列对齐，整页左边界只有两条线。

        左缩进用 layout 的 contentsMargins（而不是插一个固定宽度的 spacer）：
        标签列变宽时能靠 _grow_label_col 一起同步（见那里的说明）。
        """
        box = QHBoxLayout()
        box.setContentsMargins(self._indent_left(), 0, 0, 0)
        box.setSpacing(COL_SPACING)
        for wd in widgets:
            box.addWidget(wd)
        box.addStretch(1)
        self._indent_boxes.append(box)
        return box

    # ---- 页③：提示音 ----
    def _build_sound_page(self):
        page, v, form = self._form_page()

        # 「开关」排在**最前面**（先决定要不要响，再选用哪个音）——
        # 与「计时」页的排布一致（那一页也是"先选好参数、再决定要不要自动开始"）。
        # 用 insertWidget 而不是 addWidget：_form_page 已经把表单放进布局的第 0 位了。
        self.sound_cb = QCheckBox("预警 / 超时时播放提示音")
        self.sound_cb.setToolTip("关掉后到点/超时都不出声，画面上的变色与闪烁照常。")
        self.sound_cb.toggled.connect(self._on_sound)
        v.insertWidget(0, self.sound_cb)
        v.insertWidget(1, _sep())

        # 音量（0~100）：排在开关之后、选音之前 —— 先决定"响不响"，
        # 再定"多大声"，最后才是"用哪个音"。写法与「外观」页的透明度滑杆一致
        # （NoTicks + 固定宽度百分比标签 + 行高对齐，见那里的说明）。
        self.vol_slider = QSlider(Qt.Horizontal)
        self.vol_slider.setRange(SOUND_VOLUME_MIN, SOUND_VOLUME_MAX)
        self.vol_slider.setTickPosition(QSlider.NoTicks)
        self.vol_slider.setMinimumWidth(FIELD_W - VOL_LABEL_W - COL_SPACING)
        self.vol_slider.setMinimumHeight(self._input_h)
        self.vol_slider.setToolTip(
            "提示音的播放音量（0~100）。\n"
            "拖到 0 = 静音：开关仍开着、画面上的变色与闪烁照常，只是听不到声。\n"
            "预警音与超时音共用这一个音量；点「试听」时拖动滑杆能立刻听出大小变化。\n"
            "这是本程序的软件音量，不会改动系统音量。")
        self.vol_label = QLabel()
        self.vol_label.setFixedWidth(VOL_LABEL_W)   # 固定宽度：0%~100% 都不抖
        self.vol_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.vol_slider.valueChanged.connect(self._on_volume)
        self._add_field(form, "提示音音量", self._row_box(self.vol_slider, self.vol_label))

        # 预警提示音 / 超时提示音：下拉选择（内置预设 / 自定义文件）
        self.warn_cb = self._make_sound_combo("warn")
        self._add_field(form, "预警提示音", self._sound_row(self.warn_cb, "warn"))
        self.ot_cb = self._make_sound_combo("overtime")
        self._add_field(form, "超时提示音", self._sound_row(self.ot_cb, "overtime"))

        # 打开提示音所在文件夹（可把自己下载的音频放进去，也会出现在下拉里）
        # 与上面的下拉框左边界对齐（见 _indent_row 的说明）
        open_dir_btn = QPushButton("打开提示音所在文件夹…")
        open_dir_btn.setToolTip(
            "把自备的 wav/mp3 放进这个文件夹，重新打开设置后即可在下拉里选到。\n"
            "位置：~/.config/ppt_timer/sounds（这个目录用户可写；程序自带的\n"
            "9 个内置音在安装目录里，装好之后是只读的，不用往里放东西）。")
        open_dir_btn.clicked.connect(self._open_sound_dir)
        v.addLayout(self._indent_row(open_dir_btn))

        v.addWidget(_hint("同一时刻只响一个：换一个提示音、或再点一次「试听」，"
                          "会立刻停掉上一个；点「保存」「取消」也会立即停止播放。\n"
                          "音量对所有提示音生效，拖到 0 就是静音（开关仍开着）。"))
        v.addStretch(1)
        return page

    # ---- 页④：按PPT时长 ----
    def _build_ppt_page(self):
        """每份 PPT 单独指定倒计时时长（按放映窗口标题里的文件名匹配）。

        添加方式（用户要求：**不必先放映一遍**，自己直接添加即可）：
          · 「选择 PPT 文件…」——文件框里多选，一次加一批；
          · 直接把 PPT 文件从文件管理器拖进表格；
          · 「加入当前打开的 PPT」——把当前识别到的文件名一键填进来（可选）；
          · 已存在的行双击单元格即可改文件名 / 时长。
        入库只保留**文件名**，所以文件放在哪个目录都不影响匹配。
        页首那行灰字会写出"当前识别到的 PPT 名字"，加进来的名字就是它。

        时长列填 **0 = 这份 PPT 不计时**（config.NO_TIMER_MIN）：放映时浮窗固定
        显示 00:00，不预警、不变红、不闪烁 —— 用来标记视频、答疑、课间休息这类
        没有时间预算的环节。注意 0 只在"查表"这一层有意义，不能当成目标时长传下去。
        """
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(PAGE_MARGIN, PAGE_MARGIN, PAGE_MARGIN, PAGE_MARGIN)
        v.setSpacing(PAGE_SPACING)

        self.doc_lbl = _style_hint(QLabel())
        v.addWidget(self.doc_lbl)

        self.ppt_tbl = _PptTable(self._add_files, self)
        self.ppt_tbl.setHorizontalHeaderLabels(["PPT 文件名（可省扩展名）", "时长（分钟）"])
        self.ppt_tbl.verticalHeader().setVisible(False)
        self.ppt_tbl.verticalHeader().setDefaultSectionSize(28)   # 行高稍大，好点好读
        self.ppt_tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.ppt_tbl.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.ppt_tbl.setMinimumHeight(TABLE_MIN_H)
        try:
            self.ppt_tbl.setAlternatingRowColors(True)            # 行间浅底交替，长列表好读
        except Exception:
            pass
        try:      # 文件名列自动拉伸；时长列定宽（编辑时数值不会左右乱跑）
            hh = self.ppt_tbl.horizontalHeader()
            hh.setSectionResizeMode(0, QHeaderView.Stretch)
            hh.setSectionResizeMode(1, QHeaderView.Fixed)
            self.ppt_tbl.setColumnWidth(1, 110)
        except Exception:
            pass
        self.ppt_tbl.setToolTip(
            "按**文件名精确匹配**放映时识别出的文件名：\n"
            "  · 扩展名可省（「语文课件」=「语文课件.pptx」）；\n"
            "  · 空格/下划线/短横线不影响（「语文课件」=「语文 课件」）；\n"
            "  · 名字不同就是不同的文件，不会互相顶替\n"
            "    （配了「简单.pptx」不会影响「1简单.pptx」，它仍用默认时长）。\n"
            "这里没列出的 PPT 使用「计时」页里的「目标时长（默认）」。\n\n"
            "时长填 0 = 这份 PPT 不计时：放映时浮窗固定显示 00:00，\n"
            "不预警、不变红、不闪烁（适合视频、答疑、课间休息这类没有时间预算的环节）。\n\n"
            "添加：点下面的「选择 PPT 文件…」，或把 PPT 文件直接拖进这张表。\n"
            "已有的行可以双击单元格直接改文件名或时长。")
        v.addWidget(self.ppt_tbl, 1)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(COL_SPACING)
        pick = QPushButton("选择 PPT 文件…")
        pick.setToolTip("直接选 PPT 文件加入（可多选），不需要先放映一遍。\n"
                        "只记文件名，文件放在哪个目录都行。")
        pick.clicked.connect(self._pick_files)
        add_cur = QPushButton("加入当前打开的 PPT")
        add_cur.setToolTip("把计时器当前识别到的 PPT 文件名填进表格"
                           "（放映中或打开的标签页都行）。\n"
                           "不想用它就用左边的「选择 PPT 文件…」。")
        add_cur.clicked.connect(self._add_current_doc)
        del_btn = QPushButton("删除选中")
        del_btn.setToolTip("删除表格里选中的行（可按住 Ctrl / Shift 多选）。\n"
                           "删完记得点「保存」。")
        del_btn.clicked.connect(self._del_ppt_rows)
        row.addWidget(pick)
        row.addWidget(add_cur)
        row.addStretch(1)
        row.addWidget(del_btn)
        v.addLayout(row)

        self.ppt_status = _style_hint(QLabel())
        v.addWidget(self.ppt_status)
        # 上次选文件的目录（仅在本次面板内记忆，不写配置）；首次打开用主目录
        self._last_dir = os.path.expanduser("~")
        self.ppt_status.setText(
            "提示：这里没列出的 PPT 用「计时」页里的「目标时长（默认）」；"
            "时长填 %d 表示这份 PPT 不计时（放映时固定显示 00:00，不预警）。"
            % NO_TIMER_MIN)
        return page

    def _set_ppt_status(self, text):
        try:
            self.ppt_status.setText(text)
        except Exception:
            pass

    def _find_ppt_row(self, name):
        """按归一化文件名找已有行（找不到返回 None），用于去重。"""
        stem = name_stem(name)
        if not stem:
            return None
        for r in range(self.ppt_tbl.rowCount()):
            if name_stem(self._cell(r, 0)) == stem:
                return r
        return None

    def _pick_files(self):
        """「选择 PPT 文件…」：文件框里多选，一次加一批（不需要先放映）。"""
        paths, _sel = QFileDialog.getOpenFileNames(
            self, "选择 PPT 文件（可多选）", self._last_dir, PRESENTATION_FILTER)
        if not paths:
            return
        try:
            self._last_dir = os.path.dirname(paths[0])
        except Exception:
            pass
        self._add_files(paths)

    def _add_files(self, paths):
        """把一批文件路径加入表格：只取文件名，重复的选中已有行而不重复添加。"""
        added, existed, skipped = 0, 0, 0
        last_row = None
        for p in paths or []:
            try:
                if os.path.isdir(p):        # 拖进来一个文件夹 -> 跳过（只认文件）
                    skipped += 1
                    continue
            except Exception:
                pass
            name = ppt_name_from_path(p)
            if not name:
                continue
            r = self._find_ppt_row(name)
            if r is not None:
                existed += 1
            else:
                r = self._add_ppt_row(name, self._default_min())
                added += 1
            item = self.ppt_tbl.item(r, 0)
            if item is not None:
                # 只作提示（文件在哪），不写进配置：匹配只看文件名
                item.setToolTip("来源：%s" % p)
            last_row = r
        if last_row is not None:
            self.ppt_tbl.setCurrentCell(last_row, 1)
        parts = []
        if added:
            parts.append("已加入 %d 份" % added)
        if existed:
            parts.append("%d 份已在列表中（未重复添加）" % existed)
        if skipped:
            parts.append("跳过 %d 个文件夹" % skipped)
        if parts:
            self._set_ppt_status("，".join(parts) + "。填好时长后点「保存」生效。")
        else:
            self._set_ppt_status("没有可加入的文件。")

    def _default_min(self):
        """新行的默认时长：用当前保存的全局默认时长（分钟）。"""
        ms = int_setting(self.config, "target_ms", 300000,
                         TARGET_MIN_MIN * 60000, TARGET_MIN_MAX * 60000)
        return max(TARGET_MIN_MIN, int(round(ms / 60000.0)))

    def _cell(self, r, c):
        it = self.ppt_tbl.item(r, c)
        return it.text().strip() if it else ""

    def _add_ppt_row(self, name, mins):
        r = self.ppt_tbl.rowCount()
        self.ppt_tbl.insertRow(r)
        item_name = QTableWidgetItem(str(name or ""))
        item_name.setToolTip(str(name or ""))     # 名字长时靠悬停看全
        self.ppt_tbl.setItem(r, 0, item_name)
        # ⚠️ 不能写 `mins or self._default_min()`：0（不计时）是合法值，
        #    写成 or 会把配好的 0 悄悄换成默认时长，用户存了个"不计时"却看到别的数字。
        if mins is None:
            mins = self._default_min()
        item_min = QTableWidgetItem(str(int(mins)))
        # 分钟数**居中**：表头是居中的，数值却贴左边（Qt 默认左对齐）时，
        # 上下看着就不在一条轴线上；整列居中后表头与数据对得齐。
        try:
            item_min.setTextAlignment(Qt.AlignCenter)
        except Exception:
            pass
        self.ppt_tbl.setItem(r, 1, item_min)
        self.ppt_tbl.setCurrentCell(r, 0)
        return r

    def _add_current_doc(self):
        """把当前识别到的 PPT 填进表格（识别不到就提示怎么操作）。"""
        doc = self._current_doc()
        if not doc:
            notify(
                self, "还没识别到 PPT",
                "计时器还没读到 PPT 文件名。",
                "可以直接点「选择 PPT 文件…」，或者把 PPT 文件拖进上面的表格里；\n"
                "也可以先在 WPS 里打开（或放映）那份 PPT，再回来点这个按钮。")
            return
        # 已经配过就不要重复添加，直接选中那一行
        r = self._find_ppt_row(doc)
        if r is not None:
            self.ppt_tbl.setCurrentCell(r, 1)
            self._set_ppt_status("这份 PPT 已在表格里（第 %d 行），直接改它的时长即可。"
                                 % (r + 1))
            return
        r = self._add_ppt_row(ppt_name_from_path(doc), self._default_min())
        self.ppt_tbl.setCurrentCell(r, 1)
        self._set_ppt_status("已加入「%s」。填好时长后点「保存」生效。"
                             % ppt_name_from_path(doc))

    def _del_ppt_rows(self):
        rows = sorted({i.row() for i in self.ppt_tbl.selectedIndexes()}, reverse=True)
        for r in rows:
            self.ppt_tbl.removeRow(r)

    def _load_ppt_rows(self):
        """从配置加载表格（只读配置文件，不读运行时状态）。

        走 config.iter_ppt_targets：与"真正生效的那套匹配"是同一批条目，
        所以面板里看到的顺序/取整与运行时的行为一致。
        """
        self.ppt_tbl.setRowCount(0)
        for name, mins in iter_ppt_targets(self.config.get("ppt_targets", [])):
            self._add_ppt_row(name, mins)
        # 加载完把"当前单元格/选中行"清掉：_add_ppt_row 每加一行都会选中它，
        # 于是面板一打开就是最后一行蓝底高亮 —— 看着像"已经选好了要操作哪一行"，
        # 其实用户什么都没点（而且此时点「删除选中」会删掉那一行）。
        try:
            self.ppt_tbl.clearSelection()
            self.ppt_tbl.setCurrentCell(-1, -1)
        except Exception:
            pass
        self._update_doc_label()

    # ---- 当前识别到的 PPT（只用来显示，作为"该往表格里填什么名字"的参照）----
    def _current_doc(self):
        """计时器当前识别到的 PPT 身份（读不到返回空串）。"""
        try:
            return self.engine.document_key or ""
        except Exception:
            return ""

    def _update_doc_label(self):
        """提示行：把当前识别到的 PPT 名字写出来（只读运行时状态，不写配置）。

        用途只有一个：告诉用户"表格里该填成什么名字"——这个名字是从 WPS 窗口标题
        里读出来的，与表格里填的完全一致时才会用它的专属时长。
        """
        doc = self._current_doc()
        if doc:
            self.doc_lbl.setText("当前识别到的 PPT：%s" % doc)
        else:
            self.doc_lbl.setText("当前识别到的 PPT：（暂无；用下面的「选择 PPT 文件…」"
                                 "可直接添加，不必先打开）")

    def _read_ppt_rows(self):
        """表格 -> (规范化的条目, 错误说明)。错误说明非空表示不能保存。

        文件名一律经 ppt_name_from_path 只留最后一段：这样无论是选文件、拖文件
        还是粘贴一整条路径，存进配置的都是能跟放映标题对上的文件名。

        时长列填 **0 = 这份 PPT 不计时**（放映时浮窗固定显示 00:00、不预警）。
        ⚠️ 判非法必须写 `is None`：0 是合法值，写成 `if not m` 会把"不计时"
        当成"填错了"，用户根本存不下去。
        """
        raw = []
        for r in range(self.ppt_tbl.rowCount()):
            name = ppt_name_from_path(self._cell(r, 0))
            amt = self._cell(r, 1)
            if not name and not amt:
                continue                       # 整行都是空的 -> 忽略
            if not name:
                return None, "第 %d 行没填文件名。" % (r + 1)
            m = normalize_target_min(amt)
            if m is None:
                return None, ("第 %d 行的时长「%s」不是有效分钟数，"
                              "请填 0（不计时）或 %d~%d 之间的整数。"
                              % (r + 1, amt, TARGET_MIN_MIN, TARGET_MIN_MAX))
            raw.append({"name": name, "target_min": m})
        return clean_ppt_targets(raw), ""

    # ---- 页⑤：打赏 ----
    def _build_donate_page(self):
        """打赏页：「请我喝杯咖啡」+ 微信 / 支付宝收款码（用户要求）。

        交互（参考主流开源项目的常见做法）：
          · 两个码**并排**显示、各自带平台名（不是上下堆叠 —— 堆叠会把页面撑得
            很高，768p 的机器上要滚动才能看全两个码）；
          · **点二维码弹大图**：面板里 200px 在桌面距离够扫，但屏幕小/离得远时
            大图更稳妥，这是最常见的"扫不动"投诉的兜底；
          · 每个码下面一个「保存…」，把**原始素材原样复制**出去（不重新编码）；
          · 二维码是**彩色的**（v1.15.1 用户要求）：深色模块染成平台色、底色保持白，
            平台名也用同一个色 —— 色值与"对比度够不够扫"的取舍见 donate.py 的说明。

        ⚠️ 素材缺失时必须降级成一行说明，**绝不能抛异常**：本页所有回调都跑在
        Qt 槽里，未捕获异常 = abort（整个程序消失），见本模块顶部说明。
        """
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(PAGE_MARGIN, PAGE_MARGIN, PAGE_MARGIN, PAGE_MARGIN)
        v.setSpacing(PAGE_SPACING)

        title = QLabel("请我喝杯咖啡")
        try:
            f = title.font()
            f.setPointSize(f.pointSize() + 3)
            f.setBold(True)
            title.setFont(f)
        except Exception:
            pass
        title.setAlignment(Qt.AlignCenter)
        v.addWidget(title)

        v.addLayout(_center_hint("如果这个小工具帮到了你，可以请我喝杯咖啡。"
                                 "金额随意，心意最重要。"))

        # 只保留"文件真的存在"的条目（见 donate.qr_entries 的说明）
        self.qr_entries = []
        self.qr_labels = []
        entries = qr_entries()
        if entries:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(QR_COL_SPACING)
            row.addStretch(1)               # 两码整体居中（而不是贴左边）
            for label, path, color in entries:
                col = self._build_qr_col(label, path, color)
                if col is not None:
                    row.addLayout(col)
            row.addStretch(1)
            v.addLayout(row)
            self.qr_entries = entries          # 保存/放大都从这份列表取路径
        else:
            v.addLayout(_center_hint("（二维码素材缺失，本页暂不可用）"))

        v.addLayout(_center_hint(
            "点二维码可以看大图，方便手机扫；也可以点「保存…」把二维码存成"
            "图片再转发给别人。\n"
            "打赏全凭自愿，不影响任何功能，不打赏也照常使用。"))
        v.addStretch(1)
        return page

    def _build_qr_col(self, label, path, color=""):
        """建一列：二维码图 + 平台名 + 「保存…」（图读不出来就返回 None 跳过）。

        color 是平台色，用来给平台名着色 —— 与素材里模块的颜色是同一个值
        （见 donate.QRCODES 的说明），两处不一致会看着像两张不搭的图。
        """
        pm = QPixmap(path)
        if pm.isNull():
            return None
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(6)

        img = _ClickableLabel(lambda lb=label: self._show_qr_big(lb))
        # ⚠️ 缩到 QR_SIZE-2：样式表那圈 1px 边框是从控件内容区里让出来的，
        #    直接塞 QR_SIZE 的图会被裁掉 2px（外圈正好是静默区，裁了最可惜）。
        img.setPixmap(pm.scaled(QR_SIZE - 2, QR_SIZE - 2, Qt.KeepAspectRatio,
                                Qt.SmoothTransformation))
        img.setFixedSize(QR_SIZE, QR_SIZE)
        img.setAlignment(Qt.AlignCenter)
        img.setToolTip("点一下看大图（手机扫码更方便）")
        try:
            # 白底 + 细边框：素材本身是白底（静默区要求浅色），浅色主题下会和
            # 背景糊在一起，加一圈细线才有"这是一张图"的边界。
            img.setStyleSheet("QLabel { background: #FFFFFF; border: 1px solid %s; }"
                              % QR_BORDER)
        except Exception:
            pass
        col.addWidget(img)

        name = QLabel(label)
        name.setAlignment(Qt.AlignCenter)
        if color:
            try:
                name.setStyleSheet("QLabel { color: %s; font-weight: bold; }" % color)
            except Exception:
                pass
        col.addWidget(name)

        btn = QPushButton("保存…")
        btn.setFixedWidth(QR_SAVE_W)        # 两个按钮等宽才看着齐
        btn.setToolTip("把这张二维码保存成 PNG 图片（可以直接发给别人扫）。")
        btn.clicked.connect(lambda _c=False, lb=label: self._save_qr(lb))
        col.addWidget(btn, 0, Qt.AlignHCenter)

        self.qr_labels.append(label)
        return col

    def _qr_path(self, label):
        """按显示名取出素材路径（找不到返回空串）。"""
        for lb, path, _color in self.qr_entries:
            if lb == label:
                return path
        return ""

    def _save_qr(self, label):
        """把二维码素材**原样复制**到用户选的位置。

        ⚠️ 用 shutil.copyfile 而不是"QPixmap 读进来再 save 一遍"：重新编码会再走
        一次重采样，白边可能被裁、模块边界可能被抹糊 —— 素材本身已经用 libzbar
        解码验证过（见 donate.py），原样搬过去最稳。
        """
        src = self._qr_path(label)
        if not src or not os.path.isfile(src):
            notify(self, "找不到二维码", "素材文件不见了，无法保存。", warning=True)
            return
        default = os.path.join(os.path.expanduser("~"), "%s赞赏码.png" % label)
        dst, _sel = QFileDialog.getSaveFileName(
            self, "保存%s二维码" % label, default,
            "PNG 图片 (*.png);;所有文件 (*.*)")
        if not dst:
            return
        if not dst.lower().endswith(".png"):
            dst += ".png"                   # 选"所有文件"时补上扩展名，免得存成无名文件
        try:
            shutil.copyfile(src, dst)
        except Exception as e:
            notify(self, "保存失败", "写不进去：%s" % dst, "%s" % e, warning=True)
            return
        notify(self, "已保存", "二维码已保存到：", dst)

    def _show_qr_big(self, label):
        """点二维码弹出大图（手机从屏幕上扫更稳）。"""
        src = self._qr_path(label)
        pm = QPixmap(src) if src else QPixmap()
        if pm.isNull():
            notify(self, "打不开", "二维码素材读不出来。", warning=True)
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("%s赞赏码" % label)
        v = QVBoxLayout(dlg)
        v.setContentsMargins(DIALOG_MARGIN, DIALOG_MARGIN, DIALOG_MARGIN, DIALOG_MARGIN)
        v.setSpacing(PAGE_SPACING)

        big = QLabel()
        big.setPixmap(pm.scaled(QR_BIG, QR_BIG, Qt.KeepAspectRatio,
                                Qt.SmoothTransformation))
        big.setAlignment(Qt.AlignCenter)
        try:
            big.setStyleSheet("QLabel { background: #FFFFFF; border: 1px solid %s; }"
                              % QR_BORDER)
        except Exception:
            pass
        v.addWidget(big)
        v.addLayout(_center_hint("用手机扫这个码即可。窗口可以拖动，"
                                 "按 Esc 或点「关闭」退出。"))

        # 按钮同样自建（标准按钮会被 Qt 全局 LanguageChange 重译回英文，见 _make_buttons）
        btns = QDialogButtonBox()
        try:
            save_btn = btns.addButton("保存到本地…", QDialogButtonBox.ActionRole)
            close_btn = btns.addButton("关闭", QDialogButtonBox.RejectRole)
            for b in (save_btn, close_btn):
                b.setMinimumWidth(96)
            save_btn.clicked.connect(lambda _c=False, lb=label: self._save_qr(lb))
            btns.rejected.connect(dlg.reject)
        except Exception:
            pass
        v.addWidget(btns, 0, Qt.AlignHCenter)
        dialog_exec(dlg)

    # ---- 提示音下拉（内置预设 + 自定义文件）----
    def _make_sound_combo(self, kind):
        cb = QComboBox()
        cb.addItem("内置蜂鸣（默认）", "")
        for label, path in list_presets():
            cb.addItem(label, path)
        cb.addItem("自定义文件…", CUSTOM_ITEM)
        if kind == "overtime":
            cb.setToolTip("倒计时走完（时间到）时播放。\n"
                          "想要温和的收尾，可以选「结束音（16 秒 · 温和）」。")
        else:
            cb.setToolTip("快到设定时长时播放（提前多少秒见「计时」页的「预警提前」）。")
        cb.currentIndexChanged.connect(lambda _i, k=kind: self._on_sound_file(k))
        return cb

    def _sound_row(self, cb, kind):
        """下拉 + 「试听/停止」按钮（按钮文字随播放状态切换）。

        ⚠️ 下拉框由调用方传进来（而不是在这里按 kind 去取 self.warn_cb / self.ot_cb）：
        那种写法依赖"先建 combo 再建这一行"的隐式顺序，漏一步就 AttributeError。
        """
        btn = QPushButton("试听")
        btn.setFixedWidth(AUDITION_W)      # 固定宽度：「试听」↔「停止」时整行不抖
        btn.setToolTip("试听当前选择的提示音。\n"
                       "正在播放时按钮会变成「停止」，再点一下即可停下；\n"
                       "换到别的提示音会自动停掉上一个（同一时刻只响一个）。")
        btn.clicked.connect(lambda _c=False, k=kind: self._audition(k))
        self._aud_btns[kind] = btn
        # 下拉 + 按钮合计刚好 FIELD_W，与其它页的字段右边界对齐
        cb.setMinimumWidth(FIELD_W - AUDITION_W - COL_SPACING)
        return self._row_box(cb, btn)

    # ---- 初始值：全部取自**配置文件**（保证与"打开时加载的配置"完全一致）----
    # ⚠️ 取值全走 config 的容错函数：config.json 允许手改，写错类型不能让设置面板打不开。
    def _load(self):
        cfg = self.config
        self.mode_cb.setCurrentIndex(1 if mode_setting(cfg) == "countup" else 0)
        ms = int_setting(cfg, "target_ms", 300000,
                         TARGET_MIN_MIN * 60000, TARGET_MIN_MAX * 60000)
        self.target_sp.setValue(max(TARGET_MIN_MIN, int(round(ms / 60000.0))))
        self.warn_sp.setValue(int(round(
            int_setting(cfg, "warn_ms", 30000, 0, 600 * 1000) / 1000.0)))
        # 字号与窗口尺寸同源（config.resolve_window），即"打开时窗口用的那个字号"
        self.font_sp.setValue(font_pt_for_config(cfg))
        op = int(round(num_setting(cfg, "opacity", 0.92, 0.30, 1.0) * 100))
        self.op_slider.setValue(op)
        self.op_label.setText(f"{op}%")
        self.bg_hex = color_setting(cfg, "bg_color", "#12121E")
        self.font_hex = color_setting(cfg, "font_color", "#FFFFFF")
        self._set_swatch(self.bg_btn, self.bg_hex)
        self._set_swatch(self.font_btn, self.font_hex)
        self.auto_cb.setChecked(bool_setting(cfg, "autostart_wps", True))
        self.sound_cb.setChecked(bool_setting(cfg, "sound_enabled", True))
        # 音量：除了显示，还要把播放器的音量对齐到面板显示的这一个值
        # （窗口启动时设过一次，但 open_settings 会 reload 配置，"面板显示的"与
        #  "真正生效的"必须是同一个数，否则拖一下滑杆会跳到另一个音量上）
        vol = sound_volume_setting(cfg)
        self.vol_slider.setValue(vol)
        self.vol_label.setText(f"{vol}%")
        sound_set_volume(vol)
        self.warn_snd = str_setting(cfg, "sound_warn_file", "")
        self.ot_snd = str_setting(cfg, "sound_overtime_file", "")
        self._select_sound(self.warn_cb, self.warn_snd)
        self._select_sound(self.ot_cb, self.ot_snd)
        self._update_mode_hint()      # 打开时若已有"挂起的模式"，提示立刻要显示出来
        self._load_ppt_rows()

    # ---- 各控件各管一个配置键：改动即时预览（只改内存，不写盘）----
    @_preview_only
    def _on_mode(self, *_):
        """换模式。

        **计时进行中**（正在倒计时/已超时）不能立刻换 —— 换模式要清零，
        会把正在跑的这场抹掉，所以引擎只把请求挂起、等这场结束生效
        （见 core.TimerCore.set_mode），这里把"什么时候生效"明确写在页面上。
        配置写 requested_mode（用户想要的那个）：挂起的选择也要存住，
        否则用户选完保存、下次打开还是旧模式，只会觉得"设置没保存"。
        """
        self.engine.set_mode(self.mode_cb.currentData())
        self._update_mode_hint()
        self.config.set("mode", self.engine.requested_mode, persist=False)

    def _update_mode_hint(self):
        """模式改动被挂起时，在页面提示里补一句说明（改完立刻能看见，不用猜）。"""
        try:
            pending = self.engine.requested_mode != self.engine.mode
            text = self._timing_hint_base
            if pending:
                text += "（正在计时，模式改动会在本次计时结束后生效）"
            if self.timing_hint.text() != text:
                self.timing_hint.setText(text)
        except Exception:
            pass

    @_preview_only
    def _on_target(self, *_):
        self.engine.set_target(self.target_sp.value() * 60000)
        self.config.set("target_ms", self.engine.target_ms, persist=False)

    @_preview_only
    def _on_warn(self, *_):
        self.engine.set_warn(self.warn_sp.value() * 1000)
        self.config.set("warn_ms", self.engine.warn_ms, persist=False)

    @_preview_only
    def _on_font(self, *_):
        # 字号 -> 窗口高度 -> win_w/win_h/font_size 一并进内存（不写盘）
        self.window.set_font_size(self.font_sp.value(), persist=False)

    @_preview_only
    def _on_opacity(self, *_):
        v = self.op_slider.value()
        self.op_label.setText(f"{v}%")
        self.window.set_opacity(v / 100.0, persist=False)

    @_preview_only
    def _on_autostart(self, *_):
        self.window.set_autostart(self.auto_cb.isChecked(), persist=False)

    @_preview_only
    def _on_sound(self, *_):
        self.config.set("sound_enabled", self.sound_cb.isChecked(), persist=False)

    @_preview_only
    def _on_volume(self, *_):
        """音量滑杆：立即生效（试听时能实时听出大小变化）+ 更新百分比标签。

        ⚠️ 判 0 不能用假值：`if not v` 会把"静音"当成"没设"而跳过 ——
        滑杆拖到 0 就变成既不生效也不更新标签（见 config.sound_volume_setting）。
        这里压根不做判断，直接下发（下发的值必是 0~100 的整数）。
        """
        v = self.vol_slider.value()
        self.vol_label.setText(f"{v}%")
        self.window.set_sound_volume(v, persist=False)

    # ---- 提示音：下拉选择 + 试听（同一时刻只响一个）----
    def _sound_path(self, kind):
        return self.warn_snd if kind == "warn" else self.ot_snd

    def _combo(self, kind):
        return self.warn_cb if kind == "warn" else self.ot_cb

    def _sync_audition_buttons(self):
        """按实际播放状态刷新「试听 / 停止」按钮文字；播完自动收起轮询。"""
        playing = is_playing()
        if not playing:
            self._playing_kind = None
            if self._snd_tick.isActive():
                self._snd_tick.stop()
        for kind, btn in self._aud_btns.items():
            want = "停止" if (playing and kind == self._playing_kind) else "试听"
            try:
                if btn.text() != want:
                    btn.setText(want)
            except Exception:
                pass

    def _stop_audition(self):
        """立即停掉试听中的声音（保存 / 取消 / 关窗口时调用）。"""
        stop_sound()
        self._playing_kind = None
        self._sync_audition_buttons()

    def _select_sound(self, cb, path):
        """按配置里的路径选中下拉项；不在列表里则临时插入一项（自定义文件）。"""
        path = path or ""
        idx = cb.findData(path)
        if idx < 0 and path:
            # 配置里存的是一个列表外的文件：插到「自定义文件…」之前并选中它
            idx = cb.count() - 1
            cb.insertItem(idx, "自定义：%s" % os.path.basename(path), path)
        if idx < 0:
            idx = 0
        if idx != cb.currentIndex():
            cb.blockSignals(True)       # 载入阶段不触发预览/试听
            cb.setCurrentIndex(idx)
            cb.blockSignals(False)

    def _on_sound_file(self, kind):
        """下拉切换：预设直接用；选「自定义文件…」则弹文件框（取消则回退）。"""
        if self._loading:
            return
        cb = self._combo(kind)
        data = cb.currentData()
        if data == CUSTOM_ITEM:
            path, _ = QFileDialog.getOpenFileName(
                self, "选择提示音文件", self._sound_path(kind) or "",
                "音频文件 (*.wav *.mp3 *.ogg *.flac);;所有文件 (*.*)")
            if not path:
                self._select_sound(cb, self._sound_path(kind))   # 取消 -> 还原
                return
            # 新增一项放在「自定义文件…」之前并选中（保留哨兵项，方便再换一个文件）
            cb.blockSignals(True)
            idx = max(0, cb.count() - 1)
            cb.insertItem(idx, "自定义：%s" % os.path.basename(path), path)
            cb.setCurrentIndex(idx)
            cb.blockSignals(False)
            data = path
        self._set_sound(kind, data or "")
        self._audition(kind)        # 选完立即试听，方便挑音色

    def _set_sound(self, kind, path):
        """写入内存配置（点「保存」才落盘）。"""
        if kind == "warn":
            self.warn_snd = path
            key = "sound_warn_file"
        else:
            self.ot_snd = path
            key = "sound_overtime_file"
        self.config.set(key, path, persist=False)

    def _audition(self, kind):
        """试听当前选择。

        ⚠️ **同一时刻只响一个**（用户要求）：播放前先停掉正在响的那个，
        所以"选长音效听了一点又换下一个 / 反复点试听"不会几个声音叠在一起。
        未开提示音也要能试听（用户正在挑音色，此时只是试听、不影响开关）。
        再点一次同一个按钮 = 停止（按钮此刻显示为「停止」）。
        """
        if self._playing_kind == kind and is_playing():
            self._stop_audition()
            return
        path = self._sound_path(kind)
        self._playing_kind = kind
        if path:
            ok = play_file(path)            # 内部先 stop() 再播，天然独占
        else:
            ok = play_beep("warn" if kind == "warn" else "overtime")
        if not ok:
            self._playing_kind = None       # 没播起来（文件丢了/没有可用播放器）
        self._sync_audition_buttons()
        if not self._snd_tick.isActive():
            self._snd_tick.start()

    def _open_sound_dir(self):
        """打开"放自备音频"的文件夹（~/.config/ppt_timer/sounds）。

        ⚠️ 打开的必须是**用户目录**，不能是程序自带的 `ppt_timer/sounds`：
        那个目录 deb 装在 /opt/ppt-timer（root 所有），AppImage 里更在只读挂载点上，
        用户照提示把音频放进去**根本放不了**（只在源码目录里跑时才碰巧可写，
        所以"自己测着没问题"）。用户目录可写，而且 list_presets() 本来就会扫它、
        在下拉里显示成「xxx（我的）」。
        """
        d = user_sounds_dir()
        try:
            if not os.path.isdir(d):
                os.makedirs(d)
        except Exception:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(d))

    # ---- 保存 / 取消 ----
    def _save(self):
        # 点「保存」立即停止正在试听的提示音（用户要求：长音效不能一直响下去）
        self._stop_audition()
        # 表格先校验：填了非法值就提示并留在面板里，不让它悄悄丢数据
        rows, err = self._read_ppt_rows()
        if err:
            notify(self, "这一处要改一下", err, warning=True)
            return
        # 表格是"点保存才生效"的：期间没有做实时预览（它只影响下次放映）
        prev = self.config.get("ppt_targets", [])
        self.config.set("ppt_targets", rows, persist=False)
        # ⚠️ force=True：这是用户点了「保存」，必须真的写盘 —— 面板开着期间配置处在
        #    "预览"状态，普通 save() 会被跳过（见 config.begin_preview）。
        if not self.config.save(force=True):
            # 落盘失败 -> 把内存里的改动也撤回去，避免"没保存却已经生效"
            self.config.set("ppt_targets", prev, persist=False)
            notify(self, "保存失败", "配置没能写入：",
                   "%s\n\n请确认该目录可写后重试。" % self.config.path,
                   warning=True)
            return          # 不关闭面板，让用户重试（预览状态也保持，见 begin_preview）
        # 保存成功：退出预览状态，此后 save() 恢复正常（面板即将关闭）
        self.config.end_preview()
        # 保存成功：托盘悬停提示里的"当前文档 → N 分钟（默认时长 / 按文件名配置）"
        # 是按配置实时算的，改了配置要重算一次 —— 否则鼠标一悬停看到的还是旧数字，
        # 用户会以为没保存上（它只在"识别到新文档"时才自动刷新）。
        self._refresh_tray_tip()
        QDialog.accept(self)

    def _refresh_tray_tip(self):
        try:
            fn = getattr(self.window, "_update_tray_tooltip", None)
            if fn is not None:
                fn()
        except Exception:
            pass        # 没有托盘（--no-tray / offscreen）时静默跳过

    def reject(self):
        # 取消 / 关闭窗口：先停掉试听中的声音，再回滚到打开时的快照（不写盘）
        self._stop_audition()
        self._revert()
        # ⚠️ 顺序不能反：必须**先**回滚内存、**再**退出预览状态。end_preview 之后就
        #    恢复"save() 会真的写盘"了，若在回滚前调用，任何一次落盘都会把还没
        #    还原的内存写下去（那正是"取消"要避免的事）。
        self.config.end_preview()
        self._refresh_tray_tip()
        QDialog.reject(self)

    # ---- 快照与回滚（快照取自配置文件，而非窗口实时态）----
    # ⚠️ 快照里的值必须取**容错后**的值（与启动时真正生效的一致）：
    # 保存的其实是 `_snap` 而不是"文件里的原文"，若快照取到 `"五分钟"` 这种脏值，
    # 「取消」就会把它当合法值写回内存 —— 回滚反而把坏的带回来了。
    def _take_snapshot(self):
        cfg = self.config
        w, h = resolve_window(cfg)
        return {
            "mode": mode_setting(cfg),
            "target_ms": int_setting(cfg, "target_ms", 300000,
                                     TARGET_MIN_MIN * 60000,
                                     TARGET_MIN_MAX * 60000),
            "warn_ms": int_setting(cfg, "warn_ms", 30000, 0, 600 * 1000),
            "win_w": w,
            "win_h": h,
            "opacity": num_setting(cfg, "opacity", 0.92, 0.30, 1.0),
            "bg_color": color_setting(cfg, "bg_color", "#12121E"),
            "font_color": color_setting(cfg, "font_color", "#FFFFFF"),
            "autostart_wps": bool_setting(cfg, "autostart_wps", True),
            "sound_enabled": bool_setting(cfg, "sound_enabled", True),
            "sound_volume": sound_volume_setting(cfg),
            "sound_warn_file": str_setting(cfg, "sound_warn_file", ""),
            "sound_overtime_file": str_setting(cfg, "sound_overtime_file", ""),
            # 全屏态（"整屏大字"）也要进快照，原因见 _revert 里的说明
            "fullscreen": bool(getattr(self.window, "_fullscreen", False)),
        }

    def _revert(self):
        s = self._snap
        self.engine.set_mode(s["mode"])
        self.engine.set_target(s["target_ms"])
        self.engine.set_warn(s["warn_ms"])
        # 尺寸精确还原（字号随高度自动重算），比按字号反推更准确
        self.window.set_window_size(s["win_w"], s["win_h"], persist=False)
        self.window.set_opacity(s["opacity"], persist=False)
        self.window.set_bg_color(s["bg_color"], persist=False)
        self.window.set_font_color(s["font_color"], persist=False)
        self.window.set_autostart(s["autostart_wps"], persist=False)
        self.config.set("mode", s["mode"], persist=False)
        self.config.set("target_ms", s["target_ms"], persist=False)
        self.config.set("warn_ms", s["warn_ms"], persist=False)
        self.config.set("sound_enabled", s["sound_enabled"], persist=False)
        # 音量回滚要连"正在生效的音量"一起还原（滑杆 + 播放器 + 内存配置）
        self.vol_slider.setValue(s["sound_volume"])
        self.vol_label.setText(f"{s['sound_volume']}%")
        self.window.set_sound_volume(s["sound_volume"], persist=False)
        self.config.set("sound_warn_file", s["sound_warn_file"], persist=False)
        self.config.set("sound_overtime_file", s["sound_overtime_file"], persist=False)
        # ⚠️ 全屏态最后回滚（且必须在 set_window_size 之后 —— 它内部会先退出全屏）：
        #    面板里动一下「字体大小」就会顺手退出"整屏大字"（set_font_size 内部
        #    调 _set_fullscreen(False)），若不还原，用户只是改个字号再点「取消」，
        #    大字展示就被静默取消了 —— 尺寸回滚了、全屏态没回滚，"取消"不是原子的。
        if bool(getattr(self.window, "_fullscreen", False)) != s["fullscreen"]:
            self.window._set_fullscreen(s["fullscreen"])

    # ---- 颜色 / 文件选择 ----
    def _set_swatch(self, btn, hexv):
        btn.setText(hexv)
        # 依据亮度选黑/白文字，保证色值始终可读
        r, g, b = _hex_rgb(hexv)
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        fg = "#000000" if lum > 140 else "#FFFFFF"
        btn.setStyleSheet(f"background: {hexv}; border: 1px solid #888; color: {fg};")

    def _pick_bg(self):
        c = QColorDialog.getColor(QColor(self.bg_hex), self, "UI 背景色")
        if c.isValid():
            self.bg_hex = c.name()
            self._set_swatch(self.bg_btn, self.bg_hex)
            if not self._loading:
                self.window.set_bg_color(self.bg_hex, persist=False)

    def _pick_font(self):
        c = QColorDialog.getColor(QColor(self.font_hex), self, "字体颜色")
        if c.isValid():
            self.font_hex = c.name()
            self._set_swatch(self.font_btn, self.font_hex)
            if not self._loading:
                self.window.set_font_color(self.font_hex, persist=False)


def _hex_rgb(hexv):
    h = hexv.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return (0, 0, 0)


def open_settings(window):
    """打开设置面板（模态）。

    打开前先从磁盘重新读取配置，确保面板里显示的就是「上次保存」的配置，
    与软件启动时加载的配置保持一致（而非任何内存里残留的未保存改动）。
    面板里的每一项都直接读这份配置，因此"启动加载的"与"设置里显示的"必然同值。
    """
    window.config.reload()
    d = SettingsDialog(window)
    dialog_exec(d)
