#!/usr/bin/env python3
"""打 **deb 安装包**（UOS / Debian 系双击或 `sudo apt install ./x.deb` 即装）。

用法（在项目根目录执行）：
    python3 tools/make_deb.py                 # 输出到 dist/
    python3 tools/make_deb.py --out /tmp/xxx  # 指定输出目录
    python3 tools/make_deb.py --list          # 只打印会打进包的文件清单
    python3 tools/make_deb.py --keep-root     # 保留中间目录（排查用）

产出：
    dist/ppt-timer_<版本>_all.deb

设计取舍（与便携版 / AppImage 的区别）：
  · 便携版和 AppImage 都**自带** Python + PyQt5（目标机什么都不用装）；
  · deb 是"**装进系统**"的形态，所以反过来 —— 用系统自带的 python3 + PyQt5，
    在 control 里声明 Depends，apt 自动装依赖。包体因此只有几百 KB。
  · Architecture=all：程序是纯 Python（图标/提示音都是打包时用标准库生成的），
    同一个 deb 在 arm64 与 amd64 的 UOS 上都能装。
  · 包体约 1.4 MB，大头是内置提示音（16 秒的「结束音」单个就 1.4 MB）。

装到哪（Debian 惯例；WPS 自己也在 /opt，用户熟悉这个位置）：
    /opt/ppt-timer/                    程序本体（源码 + 说明）
    /usr/bin/ppt-timer                 启动命令（Shell 入口，ASCII 名）
    /usr/share/applications/ppt-timer.desktop
    /usr/share/icons/hicolor/{scalable,256x256}/apps/ppt-timer.*
    /usr/share/pixmaps/ppt-timer.png   有的桌面（含 DDE）只看这里
    /usr/share/doc/ppt-timer/          使用说明 + copyright

构建方式：纯标准库拼出"要装的文件树"，再交给 dpkg-deb 打包
（`dpkg-deb --build --root-owner-group`，不需要 fakeroot、不需要 dh）。
"""
import argparse
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import pack_common                                              # noqa: E402
from pack_common import prune_old, refresh_sums                 # noqa: E402,F401
import make_appimage as mai                                     # noqa: E402

ASSETS = os.path.join(ROOT, "tools", "deb")       # control/postinst/desktop/说明 模板
SVG_SRC = os.path.join(ROOT, "tools", "portable", "ppt-timer.svg")
CACHE_DIR = (os.environ.get("PPT_TIMER_BUILD_CACHE")
             or os.path.join(ROOT, "build", "cache"))

PKG = "ppt-timer"          # 包名：只能小写 ASCII（Debian 规则）
ARCH = "all"               # 纯 Python + 打包时生成的资源 -> 与架构无关
# 必须的依赖：apt 会自动装上。python3-pyqt5 是图形界面库（UOS 源里有）。
DEPENDS = "python3 (>= 3.7), python3-pyqt5"
# 推荐（不装也能启动，只是少点能力）：apt 默认也会装。
#   python3-xlib               WPS 全屏自动计时 / 按 PPT 文件名配时长
#   qttranslations5-l10n       标准对话框（选文件/取色）的中文翻译
#   python3-pyqt5.qtmultimedia 提示音走 Qt 音频（否则回退系统 aplay）
RECOMMENDS = "python3-xlib, qttranslations5-l10n, python3-pyqt5.qtmultimedia"
APP_DIR = "opt/ppt-timer"                          # 程序本体（相对包根）

SKIP_DIRS = {"__pycache__"}
SKIP_SUFFIX = (".pyc", ".pyo")


def deb_name():
    return "%s_%s_%s.deb" % (PKG, pack_common.version(), ARCH)


def package_summary():
    return ("悬浮倒计时（WPS 全屏自动计时）")


def package_long_description():
    return "\n".join([
        " 课堂计时用的悬浮窗：倒计时/正计时、临近结束变色并闪烁、超时红色持续闪，",
        " 可与 WPS 全屏放映联动（进入全屏自动开始、退出全屏复位），",
        " 还能按 PPT 文件名给不同的倒计时时长。",
        " .",
        " 本包用系统的 python3 与 python3-pyqt5 运行，体积很小；",
        " 建议同时安装 python3-xlib（全屏自动计时要用）与",
        " qttranslations5-l10n（标准对话框的中文翻译）——用 apt 安装会自动带上。",
    ])


def wanted_files():
    """产出 (源路径 或 None, 包内相对路径, 可执行?) 列表。

    源路径为 None 表示内容由本脚本生成（图标 PNG、渲染后的使用说明）。
    """
    out = []
    # ① 程序本体 + 说明（源码随包，方便在机器上直接看/改）
    for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, "ppt_timer")):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in sorted(filenames):
            if fn.endswith(SKIP_SUFFIX):
                continue
            src = os.path.join(dirpath, fn)
            rel = os.path.relpath(src, ROOT)
            out.append((src, os.path.join(APP_DIR, rel), False))
    for name in ("README.md", "requirements.txt"):
        src = os.path.join(ROOT, name)
        if os.path.exists(src):
            out.append((src, os.path.join(APP_DIR, name), False))

    # ② 启动命令 / 菜单项 / 图标
    out.append((os.path.join(ASSETS, "ppt-timer.sh"), "usr/bin/" + PKG, True))
    out.append((os.path.join(ASSETS, "ppt-timer.desktop"),
                "usr/share/applications/%s.desktop" % PKG, False))
    out.append((SVG_SRC, "usr/share/icons/hicolor/scalable/apps/%s.svg" % PKG, False))
    out.append((None, "usr/share/icons/hicolor/256x256/apps/%s.png" % PKG, False))
    out.append((None, "usr/share/pixmaps/%s.png" % PKG, False))

    # ③ 说明书与版权
    out.append((None, "usr/share/doc/%s/README" % PKG, False))
    out.append((os.path.join(ASSETS, "copyright"),
                "usr/share/doc/%s/copyright" % PKG, False))
    return out


def build_tree(root, version, log=print):
    """把要装的文件写进 root（增量覆盖 + 清掉这次不再需要的旧文件）。

    ⚠️ 刻意**不做整目录删除**（先 rmtree 再重建）：某些环境会拦截"批量删除"
    （本机沙箱超过 50 个文件就拒绝执行），增量写法在任何环境都能跑。
    """
    files = wanted_files()
    png = None
    try:
        png = mai.icon_png_bytes(256)
    except Exception as exc:
        log("  提示：图标 PNG 生成失败（%s），只装 svg" % type(exc).__name__)

    usage = None
    try:
        with open(os.path.join(ASSETS, "使用说明.txt"), encoding="utf-8") as fh:
            usage = fh.read()
    except Exception:
        pass
    if usage is not None:
        usage = (usage.replace("__VERSION__", version)
                      .replace("__ARCH__", ARCH)
                      .replace("__PKG__", PKG)
                      .replace("__DEBFILE__", deb_name()))

    wanted = set(rel.replace(os.sep, "/") for _s, rel, _x in files)
    wanted |= {"DEBIAN/control", "DEBIAN/postinst"}
    if os.path.isdir(root):
        stale = []
        for dirpath, _dn, filenames in os.walk(root):
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                if rel not in wanted:
                    stale.append(full)
        for full in stale:
            try:
                os.remove(full)
            except Exception:
                pass

    n = 0
    for src, rel, exe in files:
        dst = os.path.join(root, rel)
        d = os.path.dirname(dst)
        if d and not os.path.isdir(d):
            os.makedirs(d)
        if src is None:
            if rel.endswith(".png"):
                if png is None:
                    continue
                with open(dst, "wb") as fh:
                    fh.write(png)
            elif rel.endswith("/README"):
                if usage is None:
                    continue
                with open(dst, "w", encoding="utf-8") as fh:
                    fh.write(usage)
            else:
                continue
        else:
            if not os.path.exists(src):
                raise SystemExit("缺少要打包的文件：%s" % src)
            shutil.copy2(src, dst)
        if exe:
            os.chmod(dst, 0o755)
        n += 1

    # ④ DEBIAN/control + postinst
    ddir = os.path.join(root, "DEBIAN")
    if not os.path.isdir(ddir):
        os.makedirs(ddir)
    size_kb = _installed_size_kb(root)
    with open(os.path.join(ddir, "control"), "w", encoding="utf-8") as fh:
        fh.write(_control_text(size_kb, version))
    post = None
    try:
        with open(os.path.join(ASSETS, "postinst"), encoding="utf-8") as fh:
            post = fh.read().replace("__VERSION__", version)
    except Exception:
        pass
    if post is not None:
        p = os.path.join(ddir, "postinst")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(post)
        os.chmod(p, 0o755)
    return n, size_kb


def _installed_size_kb(root):
    """Debian 的 Installed-Size 是**字节除以 1024 再向上取整**（KB）。"""
    total = 0
    for dirpath, _dn, filenames in os.walk(root):
        if os.path.basename(dirpath) == "DEBIAN":
            continue
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return (total + 1023) // 1024


def _control_text(size_kb, version):
    return (
        "Package: %s\n"
        "Version: %s\n"
        "Architecture: %s\n"
        "Section: utils\n"
        "Priority: optional\n"
        # ⚠️ Maintainer 是**对外可见**的（`dpkg -s ppt-timer` / 软件中心都能看到），
        #    对外版本里不写内部门组名（v1.15.1）。要改成你自己的名字/邮箱就改这一行。
        "Maintainer: PPT 计时器 <ppt-timer@example.com>\n"
        "Installed-Size: %d\n"
        "Depends: %s\n"
        "Recommends: %s\n"
        "Description: %s\n"
        "%s\n"
        % (PKG, version, ARCH, size_kb, DEPENDS, RECOMMENDS,
           package_summary(), package_long_description())
    )


def verify(out_path, log=print):
    """自查：拆开包看目录结构，再把程序**从解压出来的位置**跑一次冒烟。

    这一步很值：deb 装到 /opt 之后能不能起来（PYTHONPATH、解释器、PyQt5），
    只有真跑一次才知道。装之前就验掉，省得用户装了才发现。
    """
    dpkg_deb = shutil.which("dpkg-deb")
    if not dpkg_deb:
        log("  提示：本机没有 dpkg-deb，跳过 deb 结构自查")
        return True

    out = pack_common.run_or_die([dpkg_deb, "--contents", out_path])
    names = [ln.split()[-1] for ln in out.splitlines() if ln.strip()]
    need = ["/usr/bin/%s" % PKG, "/usr/share/applications/%s.desktop" % PKG,
            "/usr/share/icons/hicolor/256x256/apps/%s.png" % PKG,
            "/%s/ppt_timer/core.py" % APP_DIR,
            "/usr/share/doc/%s/README" % PKG]
    for n in need:
        if not any(x.lstrip(".") == n for x in names):
            log("  ✗ deb 里缺文件：%s" % n)
            return False
    info = pack_common.run_or_die([dpkg_deb, "--info", out_path])
    ok = True
    for token in ("Package: %s" % PKG, "Version: %s" % pack_common.version(),
                  "Architecture: %s" % ARCH, "Depends: %s" % DEPENDS):
        if token not in info:
            log("  ✗ control 里少了：%s" % token)
            ok = False
    if not ok:
        return False

    # 解出来跑一次冒烟（用解压出的 /opt/ppt-timer 作为程序目录）
    #
    # ⚠️ 每次用**全新的**临时目录：上一次的如果没删掉（受限环境会拦"批量删除 >50 文件"），
    #    固定路径会直接 FileExistsError 把打包打断（本机踩过）。跑完尽力清理。
    tmp = tempfile.mkdtemp(dir=CACHE_DIR, prefix="deb-verify-")
    try:
        pack_common.run_or_die([dpkg_deb, "-x", out_path, tmp])
        launcher = os.path.join(tmp, "usr", "bin", PKG)
        appdir = os.path.join(tmp, APP_DIR)
        env = dict(os.environ)
        env["PPT_TIMER_DIR"] = appdir
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["HOME"] = tmp                    # 别动用户真实的 config.json
        import subprocess
        r = subprocess.run([launcher, "--smoke"], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=env, timeout=180)
        txt = r.stdout.decode("utf-8", "replace")
        if r.returncode != 0 or "SMOKE OK" not in txt:
            log("  ✗ 从 deb 解出的程序没能启动：\n%s" % txt.strip()[-800:])
            return False
        log("  自查通过：结构完整、从包内启动 %s" % txt.strip().splitlines()[-1])
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if os.path.isdir(tmp):
            log("  提示：自查用的临时目录没删掉，可手动删：rm -rf %s" % tmp)


def main():
    ap = argparse.ArgumentParser(description="打包 PPT 计时器 deb 安装包")
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"))
    ap.add_argument("--list", action="store_true", help="只列出会打进包的文件")
    ap.add_argument("--keep-root", action="store_true", help="保留中间目录")
    ap.add_argument("--no-verify", action="store_true", help="跳过包自查")
    args = ap.parse_args()

    log = print
    version = pack_common.version()
    if args.list:
        for src, rel, exe in wanted_files():
            log("%s%s  <-  %s" % (rel, "  (可执行)" if exe else "",
                                  src or "(脚本生成)"))
        log("DEBIAN/control, DEBIAN/postinst")
        return 0

    dpkg_deb = shutil.which("dpkg-deb")
    if not dpkg_deb:
        raise SystemExit("本机没有 dpkg-deb，打不出 deb。请安装：sudo apt install dpkg-dev")

    out_dir = os.path.abspath(args.out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    name = deb_name()
    gone = prune_old(out_dir, name, prefixes=(PKG + "_",), require_tag="")
    if gone:
        log("清理旧版本 deb：%s" % "、".join(gone))

    # 中间目录放项目内的 build/cache（/tmp 常是 10MB 的 tmpfs；家目录可能不可写）
    work = os.path.join(CACHE_DIR, "debroot")
    if not os.path.isdir(work):
        os.makedirs(work)
    root = os.path.join(work, "%s_%s_%s" % (PKG, version, ARCH))
    log("组装包目录：%s" % root)
    count, size_kb = build_tree(root, version, log=log)
    log("  文件 %d 个，安装后约 %d KB" % (count, size_kb))

    out_path = os.path.join(out_dir, name)
    pack_common.run_or_die([dpkg_deb, "--build", "--root-owner-group", root, out_path])
    os.chmod(out_path, 0o644)
    log("已生成：%s（%.0f KB）" % (name, os.path.getsize(out_path) / 1024.0))

    if not args.no_verify:
        if not verify(out_path, log=log):
            raise SystemExit("deb 自查没通过，先别发出去")

    # 使用说明放到 dist/ 旁边（跟 AppImage 的做法一致，用户拿包时一眼能看到）
    doc = os.path.join(out_dir, "使用说明-deb-%s.txt" % ARCH)
    pack_common.render_usage_template(
        os.path.join(ASSETS, "使用说明.txt"), doc,
        extra={"__ARCH__": ARCH, "__PKG__": PKG, "__DEBFILE__": name})
    log("使用说明：%s" % os.path.basename(doc))

    sums, lines = refresh_sums(out_dir)
    log("校验值：%s" % sums)
    for line in lines:
        log("  " + line)

    if not args.keep_root:
        try:
            shutil.rmtree(root)
        except Exception as exc:
            log("提示：中间目录没清掉（%s），手动删即可：rm -rf %s"
                % (type(exc).__name__, root))
    return 0


if __name__ == "__main__":
    sys.exit(main())
