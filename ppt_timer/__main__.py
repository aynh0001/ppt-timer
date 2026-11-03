"""程序入口。

运行：python -m ppt_timer
冒烟：python -m ppt_timer --smoke     （offscreen 平台启动 0.5 秒后自动退出，用于自检）
无托盘：python -m ppt_timer --no-tray （远程/无桌面会话等没有系统托盘的场合）
"""
import os
import sys

# 抑制 UOS/Deepin DTK 平台插件对（中文）appid 的 DConfig 注册狂刷日志。
# 必须在 import PyQt5 之前设置，否则 Qt 日志系统已经初始化。
os.environ.setdefault(
    "QT_LOGGING_RULES",
    "dtk.*.warning=false;dtk.*.debug=false;dtk.dsg.config.warning=false;"
    "qt.qpa.fonts.warning=false;qt.core.qobject.warning=false",
)

from .qt_compat import (QApplication, QTimer, app_exec,
                        install_qt_message_filter, install_zh_translations)

from .window import TimerWindow


def main():
    argv = sys.argv
    smoke = "--smoke" in argv
    if smoke:
        # ⚠️ 必须**强制**覆盖，不能用 setdefault：UOS 桌面环境预设了
        # QT_QPA_PLATFORM=xcb，setdefault 会被它挡掉，于是自检去连 X ——
        # 结果随桌面上有没有 X、有没有 DISPLAY 而变（本机就踩到了：
        # 明明想跑 offscreen，实际跑了 xcb）。冒烟自检要的是"与桌面无关"。
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    # 过滤 Qt/DTK 内部在非 Qt 线程里启动定时器产生的已知无害刷屏信息：
    #   QObject::startTimer: Timers can only be used with threads started with QThread
    # （本程序自身没有任何线程，详见 qt_compat.install_qt_message_filter 注释）。
    # 必须在 QApplication 创建之前安装。
    install_qt_message_filter()
    app = QApplication(sys.argv)
    # 英文 appid：DTK 的 DConfig 用 applicationName 作 DBus 连接名，
    # 中文名会注册失败并刷屏；中文显示名单独设置（不影响 DConfig 注册）。
    app.setApplicationName("ppt-timer")
    app.setOrganizationName("ppt-timer")
    app.setApplicationDisplayName("PPT 计时器")
    # 标准对话框（文件框/消息框/输入框）的按钮中文化：
    # 装 Qt 自带 qt_zh_CN.qm；系统没装这个翻译文件就静默跳过，不影响功能
    # （设置面板的关键按钮另有 setText 兜底，不依赖它）。
    install_zh_translations(app)
    # 托盘图标：offscreen 平台**不支持系统托盘**，在那里创建 QSystemTrayIcon 会
    # 直接段错误（本机实测），所以冒烟自检时自动跳过；也可用 --no-tray 显式关掉。
    platform = os.environ.get("QT_QPA_PLATFORM", "")
    with_tray = ("--no-tray" not in argv) and platform != "offscreen"
    w = TimerWindow(with_tray=with_tray)
    w.show()
    w.raise_()
    w.activateWindow()
    if smoke:
        QTimer.singleShot(500, app.quit)
    code = app_exec(app)
    if smoke:
        print("SMOKE OK：窗口已创建并正常退出（平台=%s，托盘=%s）"
              % (platform or "默认", "开" if with_tray else "关"))
    sys.exit(code)


if __name__ == "__main__":
    main()
