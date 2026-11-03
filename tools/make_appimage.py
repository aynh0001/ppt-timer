#!/usr/bin/env python3
"""打 AppImage：**单文件、免安装**，目标电脑不用装 Python / PyQt5。

用法（在项目根目录执行）：
    python3 tools/make_appimage.py                     # 输出到 dist/
    python3 tools/make_appimage.py --out /tmp/xxx
    python3 tools/make_appimage.py --list              # 只列将打进包的内容概要
    python3 tools/make_appimage.py --appimagetool PATH  # 用指定的 appimagetool

它做四件事：
  1. 收集运行时要用的东西：系统 python3.7（解释器 + 标准库）、PyQt5、
     Qt5 库与 plugins/platforms（**这就是"免安装"的关键**）；
  2. 组装成 AppDir（AppRun / .desktop / 图标 / usr/...）；
  3. 调 appimagetool 压成 squashfs 并拼成一个 .AppImage；
  4. 算 SHA256 写进 dist/SHA256SUMS.txt。

⚠️ 体积说明：因为要把 Python 与 Qt 一起带走，成品约 40~60MB（压缩后），
   换来的是"目标电脑什么都不用装、双击就能跑"。
⚠️ 打包机要求：与目标机**同一发行版同一架构**（本机 UOS 20 aarch64）——
   Qt 库、X11/xcb 这些系统库是直接借用目标机的，跨发行版可能起不来。
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS_DIR = os.path.join(ROOT, "tools", "appimage")     # AppRun / .desktop / 图标模板
ICON_SRC = os.path.join(ROOT, "tools", "portable", "ppt-timer.svg")
# 构建缓存（appimagetool、AppDir、临时文件）默认放在**项目内的 build/cache**：
# 家目录在某些受限环境里不可写（本机以 root 跑、/root 是只读的），而项目目录
# 一定是可写的；/tmp 又常是 10MB 的 tmpfs。可用环境变量 PPT_TIMER_BUILD_CACHE 覆盖。
CACHE_DIR = (os.environ.get("PPT_TIMER_BUILD_CACHE")
             or os.path.join(ROOT, "build", "cache"))

# 版本号 / 平台标记 / 校验文件 / 清理旧产物 都在 pack_common 里（三个打包脚本共用，
# 保证 SHA256SUMS.txt 不会互相覆盖）。见 tools/pack_common.py 的说明。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pack_common                                    # noqa: E402
from pack_common import (PLATFORM_TAG,                # noqa: E402
                         prune_old, refresh_sums)

# 除了 PyQt5 之外还要自带的纯 Python 库：
#   Xlib + six = python3-xlib（WPS 全屏检测、窗口标题识别靠它）。
#   系统上它是 apt 装的（在 dist-packages），AppImage 里必须一起带走，
#   否则"全屏自动计时 / 按文件名配时长"会静默失效。
#   sip = ★ PyQt5 的二进制扩展在 import 时就要 `import sip`（Debian 系由
#   python3-sip 提供，位于 dist-packages/sip.cpython-3Xm-*.so）。
#   少带它，PyQt5.QtCore 直接 `ModuleNotFoundError: No module named 'sip'`，
#   整个 AppImage 起不来 —— 这是踩过的坑，别再删。
EXTRA_MODULES = ("Xlib", "six", "sip")

# ---- 带哪些库进包 ----
# 原则：Qt 相关 + ICU（Qt5Core 依赖，体积大但必须一致）一律自带；
# 其余系统基础库（libc / libstdc++ / libX11 / libxcb / fontconfig / freetype /
# glib / dbus / libGL …）交给目标机 —— UOS 桌面本身就有这些，带了反而臃肿。
KEEP_PREFIXES = ("libQt5", "libicu", "libpcre2-16", "libdouble-conversion")

# 标准库里去掉这些用不上的大块（保留 __pycache__，省得只读挂载下每次重编译）
STDLIB_SKIP = {"test", "tests", "idlelib", "tkinter", "turtledemo", "lib2to3",
               "ensurepip", "pydoc_data", "config-3.7m", "__pydoc_data"}

# Qt 插件：platforms 必须有（xcb 用来显示窗口，offscreen 用于自检），
# imageformats 让图标/图片能显示
QT_PLUGIN_DIRS = ("platforms", "imageformats", "iconengines")
QT_PLUGIN_SKIP = ("libqwayland", "libqeglfs", "libqlinuxfb", "libqvnc",
                  "libqminimalegl", "libqwebgl")

# 要自带的中文翻译文件（标准对话框靠它变中文，见 build_appdir 里的说明）
TRANSLATION_FILES = ("qt_zh_CN.qm", "qtbase_zh_CN.qm")


def _version():
    """从 ppt_timer/__init__.py 里读 VERSION。"""
    return pack_common.version()


def package_name():
    return "PPT计时器-%s-%s" % (_version(), PLATFORM_TAG)


# ---------------------------------------------------------------- 解释器信息
def probe_python(py):
    """问目标解释器：可执行文件、标准库、PyQt5、以及额外要带的库在哪。"""
    code = (
        "import json, sys, sysconfig\n"
        "info = {'exe': sys.executable,\n"
        "        'stdlib': sysconfig.get_path('stdlib'),\n"
        "        'platstdlib': sysconfig.get_path('platstdlib'),\n"
        "        'version': '%d.%d' % sys.version_info[:2]}\n"
        "try:\n"
        "    import PyQt5, os as _os\n"
        "    info['pyqt5'] = _os.path.dirname(PyQt5.__file__)\n"
        "except Exception:\n"
        "    info['pyqt5'] = ''\n"
        "try:\n"
        "    import os as _o\n"
        "    from PyQt5.QtCore import QLibraryInfo as _LI\n"
        "    _p = _LI.location(_LI.TranslationsPath)\n"
        "    info['translations'] = _p if _o.path.isdir(_p) else ''\n"
        "except Exception:\n"
        "    info['translations'] = ''\n"
        "extra = {}\n"
        "extra_err = {}\n"
        "for name in __EXTRA__:\n"
        "    try:\n"
        "        m = __import__(name)\n"
        "        f = getattr(m, '__file__', '') or ''\n"
        "        # ★ 包（如 Xlib）的 __file__ 指向包**里面**的 __init__.py，\n"
        "        #   直接拿它当路径会把整个包只拷成一个 __init__.py（踩过）。\n"
        "        #   有 __path__ 就说明是包/命名空间包，取包目录本身。\n"
        "        p = list(getattr(m, '__path__', []) or [])\n"
        "        if p:\n"
        "            f = p[0]\n"
        "        extra[name] = f\n"
        "    except Exception as e:\n"
        "        extra_err[name] = '%s: %s' % (type(e).__name__, e)\n"
        "info['extra'] = extra\n"
        "info['extra_err'] = extra_err\n"
        "print(json.dumps(info))\n"
    ).replace("__EXTRA__", repr(list(EXTRA_MODULES)))
    out = subprocess.check_output([py, "-c", code], stderr=subprocess.STDOUT)
    import json
    return json.loads(out.decode("utf-8"))


def qt_plugin_root():
    """找 Qt 的 plugins 目录（Ubuntu/Debian 系在 qt5/plugins）。

    只查已知位置、不去问解释器：本机实测 `os.path.dirname(QtCore.__file__)` 那一带
    并不好推出 plugins 到底在哪，而发行版的位置就这几个、命中即用（见 main() 里的
    "找不到 plugins 目录就报错退出"，宁可早报错也不打出一个开不了窗口的包）。
    """
    cands = ["/usr/lib/aarch64-linux-gnu/qt5/plugins",
             "/usr/lib/aarch64-linux-gnu/qt5",
             "/usr/lib/qt5/plugins", "/usr/lib/qt/plugins"]
    for c in cands:
        if os.path.isdir(os.path.join(c, "platforms")):
            return c
    return ""


# ---------------------------------------------------------------- 依赖收集
def _ldd(path):
    """跑 ldd，返回 {soname: 绝对路径}。失败返回空。"""
    try:
        out = subprocess.check_output(["ldd", path], stderr=subprocess.DEVNULL)
    except Exception:
        return {}
    res = {}
    for line in out.decode("utf-8", "replace").splitlines():
        line = line.strip()
        m = re.match(r"^(\S+)\s+=>\s+(\S+)", line)
        if m and m.group(2).startswith("/"):
            res[m.group(1)] = m.group(2)
        else:
            m2 = re.match(r"^(/\S+)\s+\(", line)      # 无 soname 的（ld-linux）
            if m2:
                res[os.path.basename(m2.group(1))] = m2.group(1)
    return res


def collect_libs(seeds):
    """从一批 .so / 可执行文件出发，收集"要自带"的库（见 KEEP_PREFIXES）。"""
    keep = {}
    for seed in seeds:
        for _name, path in _ldd(seed).items():
            base = os.path.basename(path)
            if base.startswith(KEEP_PREFIXES):
                keep[base] = os.path.realpath(path)
    return keep


# ---------------------------------------------------------------- AppDir 组装
def _copy_tree(src, dst, skip_names=()):
    """复制目录（保留可执行位），skip_names 里的子项直接跳过。"""
    os.makedirs(dst, exist_ok=True)
    n = 0
    for name in os.listdir(src):
        if name in skip_names:
            continue
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        if os.path.isdir(s) and not os.path.islink(s):
            n += _copy_tree(s, d, ())
        else:
            # 目标已存在就先删：stdlib 与 platstdlib 常常是同一个目录，会走两遍；
            # 而且符号链接（libpython3.7.so -> …）本身也会让 copy2 撞车。
            if os.path.lexists(d):
                try:
                    os.remove(d)
                except OSError:
                    pass
            shutil.copy2(s, d, follow_symlinks=False)
            n += 1
    return n


def _module_present(site_dir, name):
    """校验模块已正确落进 AppDir 的 dist-packages（Python 能 import 的形态）。"""
    pkg = os.path.join(site_dir, name)
    if os.path.isdir(pkg) and os.path.exists(os.path.join(pkg, "__init__.py")):
        return True
    if os.path.exists(os.path.join(site_dir, name + ".py")):
        return True
    # 扩展模块：sip.cpython-37m-aarch64-linux-gnu.so 这种
    try:
        for f in os.listdir(site_dir):
            if f.startswith(name + ".") and f.endswith(".so"):
                return True
    except OSError:
        pass
    return False


def _icon_pixels(size=256, ss=4):
    """算出图标像素（纯标准库：蓝色圆角方块 + 白色时钟）。

    为什么不用 QSvgRenderer 渲染 svg 了：本机 /usr/bin/python3 的 PyQt5 里
    **没有 QtSvg 子模块**（python3-pyqt5.qtsvg 未装），一渲染就 ImportError。
    改成自己画：不依赖任何东西，任何打包机都能出图，也顺带不再需要 svg。
    全程只用比较用的"平方距离"，不做 sqrt —— 100 万次采样也不会慢。
    """
    W = float(size)
    c0 = W / 2.0
    radius = 56.0 / 256.0 * W                   # 圆角半径
    ccx, ccy = c0, W * 0.485                    # 钟心（略偏上，视觉更居中）
    R = 74.0 / 256.0 * W                        # 钟圈外半径
    r_in = R - 13.0 / 256.0 * W                 # 钟圈内半径
    R2, rin2 = R * R, r_in * r_in
    hand2 = (11.0 / 256.0 * W / 2.0) ** 2       # 指针半径的平方
    dot2 = (9.0 / 256.0 * W) ** 2               # 中心点半径的平方
    # 分针指向 12 点，时针指向 4 点方向（经典钟面观感）
    hands = [((ccx, ccy), (ccx, ccy - R * 0.62)),
             ((ccx, ccy), (ccx + R * 0.40, ccy + R * 0.42))]
    # 圆角方块：四角圆心 + 半径平方
    k = W / 2.0 - radius
    corners = [(c0 - k, c0 - k), (c0 + k, c0 - k), (c0 - k, c0 + k), (c0 + k, c0 + k)]
    # 钟面（含指针）的包围盒：盒外的像素连几何都不用算，直接上底色。
    # 这一条把 100 万次采样里的 2/3 直接跳掉，是整个函数快不快的分水岭。
    bx0, bx1 = ccx - R - hand2 ** 0.5, ccx + R + hand2 ** 0.5
    by0, by1 = ccy - R - hand2 ** 0.5, ccy + R + hand2 ** 0.5
    # 两把"刷子"（指针）预先算好方向量与长度平方
    brushes = []
    for (ax, ay), (bx, by) in hands:
        vx, vy = bx - ax, by - ay
        brushes.append((ax, ay, vx, vy, vx * vx + vy * vy))

    step = 1.0 / ss
    n = size * ss
    rows = []
    for oy in range(n):
        py = oy * step + step / 2.0
        # ② 底色：竖直渐变（只跟 py 有关，整行算一次就够，别每像素算）
        t = py / W
        base = bytes((int(0x3B + (0x1B - 0x3B) * t),
                      int(0x8B + (0x5B - 0x8B) * t),
                      int(0xFF + (0xC4 - 0xFF) * t), 255))
        inrow = by0 <= py <= by1
        row = bytearray()
        for ox in range(n):
            px = ox * step + step / 2.0
            # ① 圆角方块：在四角圆之外就丢（透明）
            if (px < radius or px > W - radius) and (py < radius or py > W - radius):
                hit = False
                for ax, ay in corners:
                    if (px - ax) ** 2 + (py - ay) ** 2 <= radius * radius:
                        hit = True
                        break
                if not hit:
                    row += b"\x00\x00\x00\x00"    # 透明像素也要占位，不能 continue
                    continue
            # ③ 钟圈 / 指针 / 中心点 → 涂白（先过包围盒）
            if inrow and bx0 <= px <= bx1:
                dx, dy = px - ccx, py - ccy
                d2 = dx * dx + dy * dy
                white = rin2 <= d2 <= R2 or d2 <= dot2
                if not white:
                    for ax, ay, vx, vy, L2 in brushes:
                        kk = ((px - ax) * vx + (py - ay) * vy) / L2
                        if kk < 0.0:
                            kk = 0.0
                        elif kk > 1.0:
                            kk = 1.0
                        ex, ey = ax + kk * vx, ay + kk * vy
                        if (px - ex) ** 2 + (py - ey) ** 2 <= hand2:
                            white = True
                            break
                if white:
                    row += b"\xff\xff\xff\xff"
                    continue
            row += base
        rows.append(bytes(row))

    # 超采样降采样：把 ss*ss 个样本平均成一个输出像素（拿到抗锯齿）
    out = bytearray()
    area = ss * ss
    for y in range(size):
        out.append(0)                             # PNG 每行的过滤器字节
        base = y * ss
        for x in range(size):
            tr = tg = tb = ta = 0
            off = x * ss * 4
            for dy in range(ss):
                line = rows[base + dy]
                o = off
                for _dx in range(ss):
                    tr += line[o]; tg += line[o + 1]
                    tb += line[o + 2]; ta += line[o + 3]
                    o += 4
            out += bytes((tr // area, tg // area, tb // area, ta // area))
    return bytes(out)


def icon_png_bytes(size=256):
    """生成图标的 PNG 字节流（纯标准库；deb 打包也要用它，所以单独抽出来）。"""
    import struct
    import zlib
    raw = _icon_pixels(size=size)

    def _chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)   # 8bit RGBA
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b""))


def render_icon(appdir):
    """在 AppDir 根目录生成 256x256 PNG 图标（AppImage 规范要求根目录有 png 或 svg）。

    图片是纯标准库画出来的（icon_png_bytes），不需要解释器、也不需要 svg 源文件 ——
    所以这里没有额外参数（早先那两个形参是渲染 svg 时代留下的，早已没人用）。
    """
    png = os.path.join(appdir, "ppt-timer.png")
    try:
        blob = icon_png_bytes(256)
    except Exception:
        return False                              # 画不出来就只留 svg
    with open(png, "wb") as fh:
        fh.write(blob)
    return True


def build_appdir(appdir, info, plugin_root, log=print):
    """把 AppDir 装出来。返回 (文件数, 自带库数量)。"""
    usr = os.path.join(appdir, "usr")
    lib_dir = os.path.join(usr, "lib")
    py_dir = os.path.join(lib_dir, "python%s" % info["version"])
    # ⚠️ 目录名必须是 **dist-packages**：Debian/UOS 的 python 只把这个目录
    # 加进 sys.path（site-packages 在 Debian 上被改掉了，放那儿 import 不到，
    # 真机踩过：AppImage 里 Python 起来了但 import PyQt5 失败）。
    site_dir = os.path.join(usr, "lib", "python3", "dist-packages")
    for d in (os.path.join(usr, "bin"), lib_dir, py_dir, site_dir):
        os.makedirs(d, exist_ok=True)

    # ① 解释器本体
    exe = os.path.join(usr, "bin", "python%s" % info["version"])
    shutil.copy2(info["exe"], exe)
    os.chmod(exe, 0o755)
    try:
        os.symlink("python%s" % info["version"], os.path.join(usr, "bin", "python3"))
    except OSError:
        pass

    # ② 标准库（去掉用不上的大块；__pycache__ 保留，省得只读挂载下每次重编译）
    seen_std = []
    for key in ("stdlib", "platstdlib"):
        src = info.get(key) or ""
        if src and os.path.isdir(src) and src not in seen_std:
            seen_std.append(src)
            _copy_tree(src, py_dir, STDLIB_SKIP)

    # ③ PyQt5（含其 .so）→ 放进 site-packages，PYTHONPATH 就不用额外指路
    pyqt5 = info.get("pyqt5") or ""
    if pyqt5 and os.path.isdir(pyqt5):
        _copy_tree(pyqt5, os.path.join(site_dir, os.path.basename(pyqt5)))
    else:
        raise SystemExit("这个解释器里没有 PyQt5（%s），请用装了 PyQt5 的 python3"
                         % info["exe"])

    # ④ Qt 库 + ICU 等"必须自带"的库
    seeds = [os.path.join(site_dir, "PyQt5", f)
             for f in os.listdir(os.path.join(site_dir, "PyQt5"))
             if f.endswith(".so")]
    # Qt 插件（platforms 是命门：没有它窗口都开不出来）
    plugin_dst = os.path.join(lib_dir, "qt5", "plugins")
    if plugin_root:
        for sub in QT_PLUGIN_DIRS:
            s = os.path.join(plugin_root, sub)
            if not os.path.isdir(s):
                continue
            d = os.path.join(plugin_dst, sub)
            os.makedirs(d, exist_ok=True)
            for f in sorted(os.listdir(s)):
                if not f.endswith(".so") or f.startswith(QT_PLUGIN_SKIP):
                    continue
                shutil.copy2(os.path.join(s, f), os.path.join(d, f))
                seeds.append(os.path.join(d, f))
    libs = collect_libs(seeds)
    # libpython 也要带（解释器链接它）
    for line in _ldd(info["exe"]).items():
        if "libpython" in line[0]:
            libs[line[0]] = line[1]
    for base, path in sorted(libs.items()):
        shutil.copy2(path, os.path.join(lib_dir, base))
    log("  自带库 %d 个（Qt/ICU 等）" % len(libs))

    # ⑤ 咱们自己的程序
    src_dst = os.path.join(usr, "share", "ppt-timer")
    os.makedirs(src_dst, exist_ok=True)
    _copy_tree(os.path.join(ROOT, "ppt_timer"), os.path.join(src_dst, "ppt_timer"),
               ("__pycache__",))

    # ⑤b 额外要自带的库（Xlib 包 / six.py / sip.*.so）
    extra = info.get("extra") or {}
    extra_err = info.get("extra_err") or {}
    copied = []
    for name, path in sorted(extra.items()):
        if not path or not os.path.exists(path):
            extra_err.setdefault(name, "探测到的路径不存在：%s" % path)
            continue
        if os.path.isdir(path):                       # 包目录
            _copy_tree(path, os.path.join(site_dir, os.path.basename(path)),
                       ("__pycache__",))
        else:                                         # 单文件模块（six.py / sip.*.so）
            shutil.copy2(path, os.path.join(site_dir, os.path.basename(path)))
        # ★ 拷完立刻验一遍"Python 能不能认出来"：包要目录+__init__.py，
        #   单文件要 xxx.py 或 xxx.*.so。少带一个，AppImage 在别的机器上就
        #   起不来，而且失败点在 import 阶段、信息量极低 —— 所以在这儿拦住。
        if _module_present(site_dir, name):
            copied.append(name)
        else:
            extra_err.setdefault(name, "拷进 AppDir 后仍找不到（%s）" % path)
    log("  额外自带：%s" % (", ".join(copied) if copied else "（无）"))
    if extra_err or len(copied) != len(EXTRA_MODULES):
        raise SystemExit(
            "打包解释器 %s 缺少必备模块，无法做出可用的 AppImage：\n  %s\n"
            "请在打包机补装后重试：sudo apt install python3-pyqt5 python3-xlib "
            "python3-sip"
            % (info["exe"], "\n  ".join("%s -> %s" % kv
                                        for kv in sorted(extra_err.items())) or "未知"))

    # ⑤c Qt 的**中文翻译**（qt_zh_CN.qm / qtbase_zh_CN.qm）
    # ⚠️ 必须放进"程序自己带的目录"：AppImage 里的 Qt 把 TranslationsPath 编译死成
    #    **系统**的 /usr/share/qt5/translations，目标机没装 qttranslations5-l10n 时
    #    选文件框 / 取色板 / 输入框的按钮就全是英文 —— 而 AppImage 的卖点正是
    #    "目标机什么都不用装"。qt_compat.bundled_translation_dirs() 会优先找这里。
    tr_src = info.get("translations") or ""
    n_tr = 0
    if tr_src:
        tr_dst = os.path.join(src_dst, "translations")
        os.makedirs(tr_dst, exist_ok=True)
        for nm in TRANSLATION_FILES:
            s = os.path.join(tr_src, nm)
            if os.path.isfile(s):
                shutil.copy2(s, os.path.join(tr_dst, nm))
                n_tr += 1
    log("  中文翻译：%s" % ("%d 个（%s）" % (n_tr, tr_src) if n_tr
                          else "没找到（标准对话框会是英文，不影响功能）"))

    # ⑥ AppRun / .desktop / 图标
    apprun = os.path.join(appdir, "AppRun")
    with open(os.path.join(ASSETS_DIR, "AppRun"), encoding="utf-8") as fh:
        apprun_text = fh.read()
    apprun_text = apprun_text.replace("__PYVER__", info["version"])
    with open(apprun, "w", encoding="utf-8") as fh:
        fh.write(apprun_text)
    os.chmod(apprun, 0o755)

    with open(os.path.join(ASSETS_DIR, "ppt-timer.desktop"), encoding="utf-8") as fh:
        desktop = fh.read().replace("__VERSION__", _version())
    for p in (os.path.join(appdir, "ppt-timer.desktop"),
              os.path.join(usr, "share", "applications", "ppt-timer.desktop")):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(desktop)

    shutil.copy2(ICON_SRC, os.path.join(appdir, "ppt-timer.svg"))
    icon_ok = render_icon(appdir)
    log("  图标：svg%s" % (" + 256px png" if icon_ok else "（png 渲染失败，仅 svg）"))

    total = sum(len(files) for _d, _s, files in os.walk(appdir))
    return total, len(libs)


# ---------------------------------------------------------------- appimagetool
def find_appimagetool(explicit=""):
    if explicit:
        return explicit if os.path.exists(explicit) else ""
    for p in (os.path.join(CACHE_DIR, "appimagetool-aarch64.AppImage"),
              shutil.which("appimagetool") or ""):
        if p and os.path.exists(p):
            return p
    return ""


def download_appimagetool(log=print):
    """从几个镜像试下载 appimagetool（一次性，缓存在 build/cache/ 里）。"""
    if not os.path.isdir(CACHE_DIR):
        os.makedirs(CACHE_DIR)
    dst = os.path.join(CACHE_DIR, "appimagetool-aarch64.AppImage")
    urls = [
        "https://ghproxy.net/https://github.com/AppImage/AppImageKit/releases/"
        "download/continuous/appimagetool-aarch64.AppImage",
        "https://gh-proxy.com/https://github.com/AppImage/AppImageKit/releases/"
        "download/continuous/appimagetool-aarch64.AppImage",
        "https://github.com/AppImage/AppImageKit/releases/"
        "download/continuous/appimagetool-aarch64.AppImage",
    ]
    for u in urls:
        log("  下载 appimagetool：%s" % u.split("/")[2])
        try:
            subprocess.check_call(["curl", "-sSL", "--max-time", "120", "-o", dst, u])
        except Exception:
            continue
        if os.path.exists(dst) and os.path.getsize(dst) > 1000000:
            os.chmod(dst, 0o755)
            return dst
    return ""


def make_appimage(tool, appdir, out_path, log=print):
    env = os.environ.copy()
    env["ARCH"] = "aarch64"
    # 不依赖宿主有 FUSE：让 appimagetool 自己解包运行（部分系统没装 libfuse2）
    env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    # appimagetool 会把自身解包、还会写 mksquashfs 的临时文件：指到空间大的地方，
    # 否则在小 /tmp（tmpfs 10MB）上会以"No space left on device"失败
    tmp_dir = os.path.join(CACHE_DIR, "tmp")
    if not os.path.isdir(tmp_dir):
        os.makedirs(tmp_dir)
    env["TMPDIR"] = tmp_dir
    log("  调用 appimagetool 打包（含 squashfs 压缩，稍等）…")
    r = subprocess.run([tool, appdir, out_path], env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT)
    if r.returncode != 0 or not os.path.exists(out_path):
        sys.stdout.write(r.stdout.decode("utf-8", "replace"))
        raise SystemExit("appimagetool 打包失败（返回码 %d）" % r.returncode)
    os.chmod(out_path, 0o755)
    return out_path


# ---------------------------------------------------------------- main
def write_readme(out_dir, log=print):
    """把 AppImage 使用说明放到 dist/，跟 .AppImage 放一起方便拿走。

    AppImage 是单文件、自己看不出用法，旁边配一份说明最省事。
    """
    src = os.path.join(ASSETS_DIR, "使用说明.txt")
    if not os.path.exists(src):
        return ""
    with open(src, encoding="utf-8") as fh:
        text = fh.read()
    text = (text.replace("__VERSION__", _version())
                .replace("__PLATFORM__", PLATFORM_TAG))
    dst = os.path.join(out_dir, "使用说明-AppImage-%s.txt" % PLATFORM_TAG)
    with open(dst, "w", encoding="utf-8") as fh:
        fh.write(text)
    log("使用说明：%s" % os.path.basename(dst))
    return dst


def main():
    ap = argparse.ArgumentParser(description="打包 PPT 计时器 AppImage")
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"))
    ap.add_argument("--python", default="/usr/bin/python3",
                    help="用哪个解释器里的 Python + PyQt5 做包（默认 /usr/bin/python3）")
    ap.add_argument("--appimagetool", default="", help="appimagetool 路径（没有会自动下载）")
    ap.add_argument("--keep-appdir", action="store_true", help="保留中间 AppDir 便于排查")
    ap.add_argument("--work", default="",
                    help="构建目录（默认 项目内 build/cache/appdir；"
                         "/tmp 常是几十 MB 的小 tmpfs，装不下，别用）")
    ap.add_argument("--list", action="store_true", help="只打印将要打包的内容概要")
    args = ap.parse_args()

    log = print
    info = probe_python(args.python)
    plugin_root = qt_plugin_root()
    log("解释器：%s（Python %s）" % (info["exe"], info["version"]))
    log("标准库：%s" % info["stdlib"])
    log("PyQt5：%s" % (info["pyqt5"] or "（没有！）"))
    log("Qt 插件：%s" % (plugin_root or "（没找到 plugins 目录）"))

    if args.list:
        return 0
    if not info.get("pyqt5"):
        raise SystemExit("这个解释器里没有 PyQt5，无法打 AppImage（先装 python3-pyqt5）")
    if not plugin_root:
        raise SystemExit("找不到 Qt 的 plugins 目录（缺 qt5 的平台插件，窗口开不出来）")

    out_dir = os.path.abspath(args.out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)

    gone = prune_old(out_dir, package_name())
    if gone:
        log("清理旧版本产物：%s" % "、".join(gone))

    # AppDir 建在缓存目录（不用 /tmp：那里常是 10MB 的 tmpfs，一拷标准库就满）
    work = args.work or os.path.join(CACHE_DIR, "appdir")
    if not os.path.isdir(work):
        os.makedirs(work)
    need = 1200 * 1024 * 1024          # 粗略要 1.2GB（AppDir + squashfs 中间产物）
    free = shutil.disk_usage(work).free
    if free < need:
        raise SystemExit("构建目录空间不足：%s 只剩 %.1f GB，建议用 --work 指到空间大的盘"
                         % (work, free / 1073741824.0))
    appdir = os.path.join(work, package_name() + ".AppDir")
    if os.path.isdir(appdir):
        shutil.rmtree(appdir, ignore_errors=True)
        if os.path.isdir(appdir):
            # ⚠️ 有些环境会拦"批量删除"（本机沙箱超过 50 个文件就拒绝，AppDir 有 1300+ 个），
            #    `rmtree(ignore_errors=True)` 删不掉时不能直接往下走：再 makedirs 会
            #    FileExistsError 把打包打断（本机踩过）。退路依次是：
            #      ① 改名挪到一边（改名是"搬走"不是"删除"，不受批量删除拦截）；
            #      ② 实在挪不动就**增量覆盖**（build_appdir 是往里写的，同名文件会被覆盖，
            #         只会留下上一轮的同名残留 —— 同一版本号，内容基本一致）。
            stale = "%s.stale-%s" % (appdir, time.strftime("%Y%m%d-%H%M%S"))
            try:
                os.rename(appdir, stale)
                log("提示：旧 AppDir 删不掉，已挪到 %s（可稍后手动删除）"
                    % os.path.basename(stale))
            except Exception as exc:
                log("提示：旧 AppDir 删不掉也挪不动（%s），改为增量覆盖"
                    % type(exc).__name__)
    os.makedirs(appdir, exist_ok=True)
    log("组装 AppDir：%s" % appdir)
    try:
        count, nlibs = build_appdir(appdir, info, plugin_root, log=log)
        log("  AppDir 文件数：%d" % count)

        tool = find_appimagetool(args.appimagetool)
        if not tool:
            log("本机没有 appimagetool，尝试下载（只下次一次）…")
            tool = download_appimagetool(log=log)
        if not tool:
            raise SystemExit("拿不到 appimagetool：请手动下载 appimagetool-aarch64.AppImage "
                             "后用 --appimagetool 指定")
        log("appimagetool：%s" % tool)

        name = package_name()
        out_path = os.path.join(out_dir, name + ".AppImage")
        make_appimage(tool, appdir, out_path, log=log)
        size_mb = os.path.getsize(out_path) / 1048576.0
        log("已生成：%s（%.1f MB，自带 %d 个 Qt/ICU 库）"
            % (os.path.basename(out_path), size_mb, nlibs))
        write_readme(out_dir, log=log)
        sums, lines = refresh_sums(out_dir)
        log("校验值：%s" % sums)
        for line in lines:
            log("  " + line)
    finally:
        if not args.keep_appdir:
            # 中间目录有 100MB+，清不掉也**不能算失败**（有些环境限制批量删除），
            # 但不吭声会让人以为磁盘没占 —— 所以至少说一句。
            try:
                shutil.rmtree(appdir)
            except Exception as exc:
                log("提示：中间目录没清掉（%s）\n      手动删掉即可：rm -rf %s"
                    % (type(exc).__name__, appdir))
            else:
                if os.path.isdir(appdir):
                    log("提示：中间目录没清掉，手动删掉即可：rm -rf %s" % appdir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
