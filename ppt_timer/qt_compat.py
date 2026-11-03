"""Qt 绑定兼容层（统一入口）。

UOS 20 默认软件源只有 Qt5 绑定（PyQt5 / PySide2），没有 PySide6（Qt6）。
本模块：优先尝试 PySide6，失败则回退 PyQt5。真机实际走 PyQt5 分支。

- 所有 UI 模块都从本模块导入 Qt 类，避免散落 PySide6/PyQt5 判断。
- 暴露 QT6 标志、global_pos()（兼容 Qt5/Qt6 鼠标坐标）、app_exec()。
- 暴露 install_qt_message_filter()：过滤 Qt/DTK 内部的已知无害噪声。
- QSoundEffect 可能不可用（需 python3-pyqt5.qtmultimedia），置为 None 由调用方兜底。
"""
import os
import sys

try:
    from PySide6.QtCore import (Qt, QTimer, QObject, Signal, QPoint, QPointF, QRect, QUrl,
                                QTranslator, QLibraryInfo)
    from PySide6.QtGui import (QFont, QIcon, QPixmap, QColor, QPainter, QCursor,
                               QFontMetrics, QDesktopServices, QPalette, QPen,
                               QLinearGradient, QBrush)
    from PySide6.QtWidgets import (QWidget, QLabel, QApplication, QMenu,
                                   QInputDialog, QVBoxLayout, QSystemTrayIcon,
                                   QDialog, QFormLayout, QHBoxLayout, QSpinBox,
                                   QSlider, QCheckBox, QDialogButtonBox,
                                   QComboBox, QColorDialog, QPushButton,
                                   QFileDialog, QMessageBox, QSizePolicy,
                                   QLayout, QTableWidget, QTableWidgetItem,
                                   QHeaderView, QAbstractItemView,
                                   QTabWidget, QFrame)
    try:
        from PySide6.QtMultimedia import QSoundEffect
    except Exception:
        QSoundEffect = None
    QT6 = True
except ImportError:
    from PyQt5.QtCore import (Qt, QTimer, QObject, pyqtSignal as Signal,
                              QPoint, QPointF, QRect, QUrl, QTranslator, QLibraryInfo)
    from PyQt5.QtGui import (QFont, QIcon, QPixmap, QColor, QPainter, QCursor,
                             QFontMetrics, QDesktopServices, QPalette, QPen,
                             QLinearGradient, QBrush)
    from PyQt5.QtWidgets import (QWidget, QLabel, QApplication, QMenu,
                                 QInputDialog, QVBoxLayout, QSystemTrayIcon,
                                 QDialog, QFormLayout, QHBoxLayout, QSpinBox,
                                 QSlider, QCheckBox, QDialogButtonBox,
                                 QComboBox, QColorDialog, QPushButton,
                                 QFileDialog, QMessageBox, QSizePolicy,
                                 QLayout, QTableWidget, QTableWidgetItem,
                                 QHeaderView, QAbstractItemView,
                                 QTabWidget, QFrame)
    try:
        from PyQt5.QtMultimedia import QSoundEffect
    except Exception:
        QSoundEffect = None
    QT6 = False


# qInstallMessageHandler 在两个绑定里同名；双绑定都试一遍，取不到则降级为 None
# （此时 install_qt_message_filter 静默不生效，不影响功能）。
try:
    from PySide6.QtCore import qInstallMessageHandler
except Exception:
    try:
        from PyQt5.QtCore import qInstallMessageHandler
    except Exception:
        qInstallMessageHandler = None


def global_pos(event):
    """返回鼠标/上下文菜单事件的全局坐标 QPoint（兼容 Qt5/Qt6 两套 API）。"""
    try:
        return event.globalPosition().toPoint()
    except AttributeError:
        return event.globalPos()


def app_exec(app):
    """兼容 PyQt5(<5.15) 的 exec_() 与 Qt6 的 exec() 差异。"""
    if QT6:
        return app.exec()
    return app.exec_()


def dialog_exec(dialog):
    """兼容 PyQt5 的 QDialog.exec_() 与 PySide6 的 QDialog.exec() 差异。"""
    if QT6:
        return dialog.exec()
    return dialog.exec_()


def message_box_exec(box):
    """兼容 PyQt5 的 QMessageBox.exec_() 与 PySide6 的 exec() 差异。

    手搓 QMessageBox（为了自定义图标/正文排版）时不能用 QMessageBox.information()
    这类静态便捷方法，必须自己 exec，于是需要这层兼容。
    """
    if QT6:
        return box.exec()
    return box.exec_()


def notify(parent, title, text, informative="", warning=False):
    """弹一个**按钮文字一定是中文**的提示框（纯通知，无返回值）。

    ⚠️ 刻意不用 `QMessageBox.information/warning()` 这类静态方法，也不用
    `setStandardButtons(Ok)` + `setText("确定")`：**标准按钮**的文字会被 Qt 的
    全局 `LanguageChange` 事件重译回英文（详见 settings_dialog._make_buttons
    的说明）。这里用 `addButton("确定", AcceptRole)` 自建按钮，文字恒定。
    """
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    try:
        box.setIcon(QMessageBox.Warning if warning else QMessageBox.Information)
        box.setStandardButtons(QMessageBox.NoButton)     # 一个标准按钮都不要
        box.addButton("确定", QMessageBox.AcceptRole)
    except Exception:
        box.setStandardButtons(QMessageBox.Ok)
    box.setText(text)
    if informative:
        box.setInformativeText(informative)
    message_box_exec(box)
    return box


# ---- Qt 消息过滤（控制台噪声治理）------------------------------------------
# 现象：在 UOS(KWin/DTK) 上运行时，控制台被
#   QObject::startTimer: Timers can only be used with threads started with QThread
# 刷屏。
#
# 根因：本程序**完全没有线程**（全项目仅 3 个 QTimer，全部在主线程创建且带 parent），
# 所以这条信息来自 Qt/DTK 内部在非 Qt 线程里启动定时器（DTK 与 Qt 的 DBus/托盘
# 等后台线程都会出现）。Qt 5.11 里它属于"无分类"qWarning，因此
# QT_LOGGING_RULES 里的 `qt.core.qobject.warning=false` 压不住（那条规则只对
# Qt 5.13+ 的分类日志有效）。它对使用者没有任何意义，还会把真正的报错淹没。
#
# 处理：装一个 Qt 消息处理器，**只丢弃白名单里的这几条**，其余消息（含错误）
# 一律原样写到 stderr，不会掩盖任何真实问题。
_QUIET_QT_MESSAGES = (
    "Timers can only be used with threads started with QThread",
    "Timers cannot be started from another thread",
    "Timers cannot be stopped from another thread",
)

# 必须持有 Python 侧引用：Qt 只保存裸指针，被 GC 回收会导致崩溃
_qt_msg_handler = None


def should_drop_qt_message(text):
    """判断一条 Qt 消息是否属于已知无害噪声（纯函数，便于单测）。"""
    text = text or ""
    return any(pat in text for pat in _QUIET_QT_MESSAGES)


def _filtered_msg_handler(msg_type, context, message):
    """替换 Qt 默认消息处理器：过滤噪声，其余照常输出到 stderr。"""
    try:
        if should_drop_qt_message(message):
            return
        text = message or ""
        if not text.endswith("\n"):
            text += "\n"
        sys.stderr.write(text)
        sys.stderr.flush()
    except Exception:
        pass        # 消息处理器里绝不能抛异常


def install_qt_message_filter():
    """安装 Qt 消息过滤器（幂等）。**必须在 QApplication 创建前调用。**"""
    global _qt_msg_handler
    install = globals().get("qInstallMessageHandler")
    if install is None or _qt_msg_handler is not None:
        return False
    _qt_msg_handler = _filtered_msg_handler
    try:
        install(_qt_msg_handler)
        return True
    except Exception:
        _qt_msg_handler = None
        return False


# ---- Qt 标准对话框的中文化 ------------------------------------------------
# 现象：QMessageBox / QFileDialog / QInputDialog / QColorDialog 的按钮文字是英文
#   （OK / Cancel / Open / Save…），设置面板里如果不手动改，QDialogButtonBox
#   也会是英文的 "Save" / "Cancel"。
#
# 处理：装一个 Qt 自带的中文翻译文件（qt_zh_CN.qm，来自发行版的 qttranslations 包），
# 标准对话框就全部变中文。找不到翻译文件时静默跳过 —— 所以**关键按钮的文字
# 仍由代码自己 setText 兜底**（见 settings_dialog 的保存/取消），不依赖翻译文件。
_QT_TRANS_DIRS = (
    "/usr/share/qt5/translations",
    "/usr/share/qt/translations",
    "/usr/share/qt6/translations",
    "/usr/lib/qt5/translations",
    "/usr/lib/x86_64-linux-gnu/qt5/translations",
    "/usr/lib/aarch64-linux-gnu/qt5/translations",
)
_ZH_LOCALES = ("zh_CN", "zh")

# 必须持引用：QTranslator 被 GC 回收后翻译会失效
_qt_translator = None


def qt_translations_dir():
    """Qt 自己认为的翻译目录（`QLibraryInfo.TranslationsPath`）。

    ⚠️ 为什么不能只写死一串路径：AppImage 里 Qt 是**自带**的，
    它的前缀是 `$APPDIR/usr`，翻译目录就是 `$APPDIR/usr/translations` ——
    写死 `/usr/share/qt5/translations` 会漏掉自带的那份。取不到就返回空串。
    """
    try:
        return QLibraryInfo.location(QLibraryInfo.TranslationsPath) or ""
    except Exception:
        try:
            return QLibraryInfo.path(QLibraryInfo.TranslationsPath) or ""
        except Exception:
            return ""


def bundled_translation_dirs():
    """**本程序自己带的**翻译目录（优先于系统目录去找 qt_zh_CN.qm）。

    为什么要自带一份：AppImage 里的 Qt 是打包时自带的，它的
    `QLibraryInfo.TranslationsPath` 仍指向 **系统** 的
    `/usr/share/qt5/translations`（Debian 把该路径编译死在 Qt 里了），
    所以目标机没装 qttranslations5-l10n 时，选 PPT 文件框、取色板、输入框
    这些标准对话框的按钮就全是英文的 —— 而 AppImage 的卖点恰恰是"目标机
    什么都不用装"。打 AppImage 时把两个 .qm 拷进包内这个目录即可（见
    tools/make_appimage.py），便携版同理。

    两个候选位置：
      · $APPDIR/usr/share/ppt-timer/translations —— AppImage 挂载点里的位置；
      · <包目录>/translations —— 便携版解压后的位置（ppt_timer 的上一级）。
    """
    out = []
    apdir = os.environ.get("APPDIR")
    if apdir:
        out.append(os.path.join(apdir, "usr", "share", "ppt-timer", "translations"))
    here = os.path.dirname(os.path.abspath(__file__))       # …/ppt_timer
    out.append(os.path.join(os.path.dirname(here), "translations"))
    return out


def zh_translation_candidates():
    """候选的中文翻译文件路径（按顺序尝试；纯函数、便于单测）。"""
    dirs = []
    dirs.extend(bundled_translation_dirs())   # 自带的最优先（版本最贴切、且不依赖系统）
    d = qt_translations_dir()                 # 其次是当前 Qt 自己认为的目录
    if d:
        dirs.append(d)
    dirs.extend(_QT_TRANS_DIRS)
    out = []
    for d in dirs:
        for loc in _ZH_LOCALES:
            out.append(os.path.join(d, "qt_%s.qm" % loc))
            out.append(os.path.join(d, "qtbase_%s.qm" % loc))
    return out


def install_zh_translations(app):
    """给整个应用装中文翻译（幂等）。**必须在 QApplication 创建之后调用。**

    返回是否装上（装不上不影响功能，只是个别标准按钮显示英文）。
    """
    global _qt_translator
    if app is None or _qt_translator is not None:
        return False
    try:
        tr = QTranslator(app)
    except Exception:
        return False
    for qm in zh_translation_candidates():
        try:
            if os.path.exists(qm) and tr.load(qm):
                app.installTranslator(tr)
                _qt_translator = tr
                return True
        except Exception:
            continue
    return False
