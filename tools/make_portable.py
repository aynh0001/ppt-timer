#!/usr/bin/env python3
"""打「便携版」压缩包：解压即用，不装任何东西。

用法（在项目根目录执行）：
    python3 tools/make_portable.py                 # 输出到 dist/
    python3 tools/make_portable.py --out /tmp/xxx  # 指定输出目录
    python3 tools/make_portable.py --no-zip        # 只出 tar.gz（zip 由 tar.gz 转也行）
    python3 tools/make_portable.py --list          # 只打印会打进包里的文件清单

产出（文件名里带平台标记 cp320f-arm，便于和别的架构区分）：
    dist/PPT计时器-<版本>-cp320f-arm/            解压后的目录，可直接运行
    dist/PPT计时器-<版本>-cp320f-arm.tar.gz      推荐：保留可执行权限
    dist/PPT计时器-<版本>-cp320f-arm.zip         给"双击解压"习惯的用户
    dist/SHA256SUMS.txt                          所有分发产物的校验值
                                                 （含 make_appimage.py 打的 .AppImage）

顺带会把 dist 里**旧版本**的同类产物清掉，避免目录里堆着好几版。

为什么两种格式：tar.gz 会**保留 .sh 的可执行位**，是最稳的分发方式；
zip 在部分解压工具下会丢掉权限，所以本脚本写 zip 时显式写入 0755 权限位。
"""
import argparse
import os
import shutil
import sys
import tarfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORTABLE_DIR = os.path.join(ROOT, "tools", "portable")   # 随包附带的脚本/说明模板

# 版本号 / 平台标记 / 校验文件 / 清理旧产物 都在 pack_common 里（三个打包脚本共用，
# 保证 SHA256SUMS.txt 不会互相覆盖）。见 tools/pack_common.py 的说明。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pack_common                                    # noqa: E402
from pack_common import (PLATFORM_TAG,                # noqa: E402
                         prune_old, refresh_sums)

# 打进包里的**目录**（相对项目根目录）；pptx 源码 + 工具 + 自检用的单测
INCLUDE_DIRS = ["ppt_timer", "tools", "tests"]
# 打进包里的**单个文件**
INCLUDE_FILES = ["README.md", "开发方案与功能清单.md", "requirements.txt"]

# 不进包的东西：缓存 / 虚拟环境 / 打包产物 / 记忆文件
SKIP_DIRS = {"__pycache__", ".venv", ".git", ".workbuddy", "dist", "build"}
SKIP_SUFFIX = (".pyc", ".pyo", ".orig", ".rej")


def _version():
    return pack_common.version()


def package_name():
    return "PPT计时器-%s-%s" % (_version(), PLATFORM_TAG)


def iter_files():
    """产出 (绝对路径, 包内相对路径) 列表。"""
    out = []
    for name in INCLUDE_FILES:
        src = os.path.join(ROOT, name)
        if os.path.exists(src):
            out.append((src, name))
    for d in INCLUDE_DIRS:
        base = os.path.join(ROOT, d)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [x for x in dirnames if x not in SKIP_DIRS]
            for fn in sorted(filenames):
                if fn.endswith(SKIP_SUFFIX):
                    continue
                src = os.path.join(dirpath, fn)
                rel = os.path.relpath(src, ROOT)
                out.append((src, rel))
    # 随包附带的便携版脚本/说明（启动脚本、自检、装菜单项、图标、使用说明）
    if os.path.isdir(PORTABLE_DIR):
        for fn in sorted(os.listdir(PORTABLE_DIR)):
            src = os.path.join(PORTABLE_DIR, fn)
            if os.path.isfile(src):
                out.append((src, fn))
    return out


def build_tree(target):
    """把文件写进 target 目录。

    ⚠️ 刻意**不做整目录删除**（先 rmtree 再重建）：一是没必要，二是有些环境
    会拦截"批量删除"操作（本机沙箱就会，超过 50 个文件直接拒绝执行）。
    这里改成增量覆盖 + 只删"这次不再需要"的少数旧文件，任何环境都能跑。
    """
    files = iter_files()
    wanted = set(rel.replace(os.sep, "/") for _src, rel in files)
    if not os.path.isdir(target):
        os.makedirs(target)
    else:
        stale = []
        for dirpath, _dirnames, filenames in os.walk(target):
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, target).replace(os.sep, "/")
                if rel not in wanted:
                    stale.append(full)
        for full in stale:
            os.remove(full)          # 量很小（通常 0 个），不会触发批量删除限制

    ver = _version()
    for src, rel in files:
        dst = os.path.join(target, rel)
        d = os.path.dirname(dst)
        if d and not os.path.isdir(d):
            os.makedirs(d)
        # 「使用说明.txt」里带 __VERSION__ / __PLATFORM__ 占位符，打进包时填上真实值
        if src.endswith(".txt"):
            with open(src, encoding="utf-8") as fh:
                text = fh.read()
            text = text.replace("__VERSION__", ver).replace("__PLATFORM__", PLATFORM_TAG)
            with open(dst, "w", encoding="utf-8") as fh:
                fh.write(text)
        else:
            shutil.copy2(src, dst)
    # .sh 一律 0755（便携版的入口脚本要能直接运行）
    for dirpath, _dirnames, filenames in os.walk(target):
        for fn in filenames:
            if fn.endswith(".sh"):
                p = os.path.join(dirpath, fn)
                os.chmod(p, 0o755)
    return files


def _strip_owner(info):
    """tar 成员过滤器：把 uid/gid/属主名清掉。

    为什么必须做：tar 默认连**打包机上的 uid/gid** 一起存进去，用户机器上
    往往没有这个 uid（本机打包机是 1000，解压端若是 root/其它用户），
    解压时会刷一排 "Cannot change ownership to uid 1000: Invalid argument"，
    甚至让 `tar xzf` 直接返回非 0（在 && 串起来的命令里就把后续步骤打断了）。
    清掉之后，解压出来的文件自然归"解压的那个人"所有，任何机器都干净。
    """
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def make_targz(target, out_path):
    """打 tar.gz —— 保留权限位，最稳的分发方式。"""
    with tarfile.open(out_path, "w:gz") as tf:
        tf.add(target, arcname=os.path.basename(target), filter=_strip_owner)
    return out_path


def make_zip(target, out_path):
    """打 zip —— 显式写入 0755/0644 权限位，避免解压后 .sh 不可执行。"""
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames.sort()
            for fn in sorted(filenames):
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, os.path.dirname(target))
                arc = rel.replace(os.sep, "/")
                info = zipfile.ZipInfo.from_file(full, arc)
                mode = 0o755 if fn.endswith(".sh") else 0o644
                info.external_attr = mode << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(full, "rb") as fh:
                    zf.writestr(info, fh.read())
    return out_path


def main():
    ap = argparse.ArgumentParser(description="打包 PPT 计时器便携版")
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"),
                    help="输出目录（默认 项目根/dist）")
    ap.add_argument("--no-zip", action="store_true", help="不打 zip")
    ap.add_argument("--no-tar", action="store_true", help="不打 tar.gz")
    ap.add_argument("--list", action="store_true", help="只列出会打进包里的文件")
    args = ap.parse_args()

    if args.list:
        for _src, rel in iter_files():
            print(rel)
        return 0

    out_dir = os.path.abspath(args.out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    name = package_name()
    target = os.path.join(out_dir, name)

    gone = prune_old(out_dir, name)
    if gone:
        print("清理旧版本产物：%s" % "、".join(gone))

    files = build_tree(target)
    print("便携目录：%s" % target)
    print("  文件数：%d（源码 + 提示音 + 便携脚本 + 文档）" % len(files))

    made = []
    if not args.no_tar:
        p = os.path.join(out_dir, name + ".tar.gz")
        make_targz(target, p)
        made.append(p)
    if not args.no_zip:
        p = os.path.join(out_dir, name + ".zip")
        make_zip(target, p)
        made.append(p)

    for p in made:
        print("已生成：%s（%.1f MB）"
              % (os.path.basename(p), os.path.getsize(p) / 1048576.0))

    sums, lines = refresh_sums(out_dir)
    print("校验值：%s" % sums)
    for line in lines:
        print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
