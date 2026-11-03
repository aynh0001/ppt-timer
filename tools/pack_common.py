#!/usr/bin/env python3
"""打包脚本的公共部分（便携版 / AppImage / deb 三个打包脚本共用）。

为什么要单独一层：`版本号读取`、`SHA256 校验文件`、`清理旧版本产物` 这几件事
三个脚本都要做，而且**必须完全一致** —— 尤其是 SHA256SUMS.txt：
每个脚本各写一份自己的行，后跑的那个就会把先跑的记录覆盖掉，
用户拿着校验文件一核对发现少了两个包。因此这里统一实现，统一维护。

⚠️ 新增分发格式时，只要往 DIST_PATTERNS 里加一个后缀即可，
   三个打包脚本都会自动把它算进校验文件。
"""
import glob
import hashlib
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ⚠️ 平台标记：文件名必须带上它（用户要求），换架构时改这里（唯一一处）
PLATFORM_TAG = "cp320f-arm"

# 分发产物的后缀（校验文件要覆盖全部格式；新增格式只改这一行）
DIST_PATTERNS = ("*.tar.gz", "*.zip", "*.AppImage", "*.deb")


def version():
    """从 ppt_timer/__init__.py 里读 VERSION（正则读，避免 import 触发 Qt 依赖）。"""
    path = os.path.join(ROOT, "ppt_timer", "__init__.py")
    with open(path, encoding="utf-8") as fh:
        m = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', fh.read(), re.M)
    if not m:
        raise SystemExit("读不到 VERSION，请检查 ppt_timer/__init__.py")
    return m.group(1)


def package_name():
    """便携版 / AppImage 的包名（deb 用 Debian 自己的命名规则，见 make_deb.py）。"""
    return "PPT计时器-%s-%s" % (version(), PLATFORM_TAG)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def prune_old(out_dir, keep_name, prefixes=("PPT计时器-",), require_tag=PLATFORM_TAG):
    """把 out_dir 里**同族旧版本**的产物删掉，免得目录里堆着好几版、校验也不清不楚。

    prefixes：只动这些前缀开头的（三种格式共用 "PPT计时器-"；deb 用 "ppt-timer_"）。
    require_tag：名字里必须含这个标记（传空串表示不要求）。
    删不掉（权限/环境限制）就静默跳过，不影响本次打包。
    """
    removed = []
    for entry in sorted(os.listdir(out_dir)):
        if not any(entry.startswith(p) for p in prefixes):
            continue
        if require_tag and require_tag not in entry:
            continue
        if entry == keep_name or entry.startswith(keep_name):
            continue
        p = os.path.join(out_dir, entry)
        try:
            if os.path.isdir(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
            removed.append(entry)
        except Exception:
            pass
    return removed


def refresh_sums(out_dir):
    """重算 out_dir 下**全部**分发产物的校验值，写成 SHA256SUMS.txt。

    ⚠️ 必须把所有格式一起扫（见 DIST_PATTERNS）：便携版、AppImage、deb 是两个
    不同的脚本分别打的，各自只写自己那几行的话，后跑的会把先跑的记录覆盖掉。
    """
    items = []
    for pat in DIST_PATTERNS:
        items.extend(sorted(glob.glob(os.path.join(out_dir, pat))))
    lines = ["%s  %s" % (sha256(p), os.path.basename(p)) for p in items]
    path = os.path.join(out_dir, "SHA256SUMS.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path, lines


def render_usage_template(src, out_path, extra=None):
    """把使用说明模板里的 __VERSION__ / __PLATFORM__ 占位符替换成真实值。

    extra：额外的 {占位符: 值}（例如 deb 的 __ARCH__）。
    """
    if not os.path.exists(src):
        return ""
    with open(src, encoding="utf-8") as fh:
        text = fh.read()
    text = text.replace("__VERSION__", version()).replace("__PLATFORM__", PLATFORM_TAG)
    for k, v in (extra or {}).items():
        text = text.replace(k, v)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return out_path


def run_or_die(argv, **kw):
    """跑一个外部命令并返回输出；失败时抛出带输出的 SystemExit（便于排查）。"""
    import subprocess
    r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    out = r.stdout.decode("utf-8", "replace")
    if r.returncode != 0:
        raise SystemExit("命令失败（%d）：%s\n%s" % (r.returncode, " ".join(argv), out))
    return out


if __name__ == "__main__":
    print("pack_common：项目根 %s" % ROOT)
    print("  版本 %s / 平台标记 %s" % (version(), PLATFORM_TAG))
    print("  校验覆盖 %s" % (", ".join(DIST_PATTERNS),))
    sys.exit(0)
