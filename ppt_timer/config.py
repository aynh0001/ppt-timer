"""配置与分场次记录持久化（Qt-free，可单独单测）。

配置文件：~/.config/ppt_timer/config.json
- settings: 目标时长 / 预警 / 模式 / 字号 / 透明度 / 是否自动开始
- sessions: 最近每场演示的计时记录（用于"分场次时长记忆"）
"""
import copy
import json
import math
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from .core import font_pt_for_height, height_for_font_pt, name_stem

# 默认浮窗尺寸（历史默认 220x92 对应 46pt，见 core.FONT_PER_HEIGHT）
DEFAULT_WIN_W, DEFAULT_WIN_H = 220, 92
# 窗口尺寸的合理区间（手改配置写坏时的兜底，见 resolve_window）
WIN_MIN, WIN_MAX = 60, 4000

DEFAULTS = {
    "target_ms": 5 * 60 * 1000,
    "warn_ms": 30 * 1000,
    "mode": "countdown",
    "font_size": 46,              # 与 win_h 联动：字号 ∝ 窗口高度（见 core.FONT_PER_HEIGHT）
    "opacity": 0.92,
    "bg_color": "#12121E",        # 悬浮窗背景色（UI 颜色）
    "font_color": "#FFFFFF",      # 计时数字默认颜色（字体颜色）
    "autostart_wps": True,
    "sound_enabled": True,
    "sound_volume": 80,           # 提示音音量 0~100（0 = 静音；见 SOUND_VOLUME_MIN/MAX）
    "sound_warn_file": "",        # 自定义预警提示音（空=内置蜂鸣）
    "sound_overtime_file": "",    # 自定义超时提示音（空=内置蜂鸣）
    # 按 PPT 文件名指定倒计时时长：[{"name": "语文课件.pptx", "target_min": 45}]
    # 放映时按窗口标题识别出的文件名查表，命中就用它的时长，没命中用上面的 target_ms。
    "ppt_targets": [],
    "sessions": [],          # [{"date","target_min","elapsed_ms","finished"}]
}

# 提示音音量的合理区间（%）与默认值。
# 默认 80 是历史听感（旧版把音量写死在 sound._qt_play 里的 0.8），保持升级后音量不变。
SOUND_VOLUME_MIN, SOUND_VOLUME_MAX = 0, 100
DEFAULT_SOUND_VOLUME = 80


def _positive_int(v):
    """把配置里的数值安全转成正整数；非法/缺失返回 None。"""
    n = _num(v)
    if n is None or n <= 0:
        return None
    return int(n)


def _num(v):
    """把配置里读到的值转成 float；转不了、或不是**有限数**，一律返回 None。

    容忍**字符串数字**（"0.92" / "300000"）：手改 config.json 时很容易带上引号。
    bool 不算数字（`isinstance(True, int)` 为真，但把 true 当成 1 是错的）。

    ⚠️ **必须把 NaN / ±Infinity 一起挡掉**（本文件里唯一的一处，别在别处再写一半）：
    Python 的 json 模块**默认接受**裸的 `NaN` / `Infinity` / `-Infinity` 字面量，
    所以手改配置写错、或从别处粘错，就会读成 float('nan') / float('inf')。而
    `int(nan)` 抛 ValueError、`int(inf)` 抛 OverflowError：
      · 走 resolve_window 那条路会让程序**启动就闪退**（用户只会觉得"坏了"）；
      · 走 normalize_target_min 那条路会让设置面板打不开，而它在
        document_changed 槽里也会被调到 —— PyQt5 对槽函数里的未捕获异常
        直接 abort，**整个程序消失**。
    返回 None 后，上层一律退回默认值，符合"宁可值不对，也绝不能起不来"的原则。
    """
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)):
            f = float(v)                 # 超大整数（如 10**400）在这里就会 OverflowError
        elif isinstance(v, str):
            f = float(v.strip())
        else:
            return None
    except Exception:
        return None
    return f if math.isfinite(f) else None


def num_setting(cfg, key, default, lo=None, hi=None):
    """从配置取一个数字；非法/缺失退回 default，并夹到 [lo, hi]。

    ⚠️ 为什么必须容错（用户实际会踩）：`config.json` 是给人看、也**允许手改**的
    （README 里就写了可以手填文件名/路径）。实测把 `"opacity": 0.92` 写成 `"0.92"`、
    或把 `target_ms` 写成中文，会让 `TimerWindow.__init__` 直接抛 TypeError/ValueError ——
    **程序打开就闪退**，用户只会觉得"坏了"，完全看不出是自己改配置打错了字。
    宁可退回默认值，也绝不能起不来。
    """
    v = _num(cfg.get(key))
    if v is None:
        v = float(default)
    if lo is not None:
        v = max(float(lo), v)
    if hi is not None:
        v = min(float(hi), v)
    return v


def int_setting(cfg, key, default, lo=None, hi=None):
    """同 num_setting，但要整数（毫秒 / 秒 / 分钟这类）。"""
    return int(round(num_setting(cfg, key, default, lo, hi)))


_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def color_setting(cfg, key, default):
    """从配置取颜色（#RGB / #RRGGBB）；非法值退回 default。

    非法串交给 QColor 会得到一个"无效颜色"，画出来是纯黑 ——
    悬浮窗看着就像坏了；这里直接退回默认色。
    """
    v = cfg.get(key)
    if isinstance(v, str) and _HEX_RE.match(v.strip()):
        return v.strip()
    return default


_TRUE_WORDS = {"1", "true", "yes", "on", "y", "t", "是", "真", "开", "启用"}
_FALSE_WORDS = {"0", "false", "no", "off", "n", "f", "否", "假", "关", "关闭"}


def bool_setting(cfg, key, default):
    """从配置取布尔；非法/缺失退回 default。

    ⚠️ 不能直接 `bool(cfg.get(key))`：手改配置写成 `"autostart_wps": "false"`
    会被当成真（非空字符串恒真），开关就"关不掉"，而界面看着是关的 ——
    这种"界面与行为不一致"最难排查，所以字符串要按词表判。
    """
    v = cfg.get(key)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _TRUE_WORDS:
            return True
        if s in _FALSE_WORDS:
            return False
    return bool(default)


def mode_setting(cfg, default="countdown"):
    """模式只能是 countdown / countup；写错就退回默认。

    引擎按 mode 选走倒计时还是正计时，非法值时行为未定义 —— 这里收敛掉。
    """
    v = cfg.get("mode")
    if isinstance(v, str) and v.strip().lower() in ("countdown", "countup"):
        return v.strip().lower()
    return default


def str_setting(cfg, key, default=""):
    """从配置取字符串；非字符串（数字/列表/字典）一律退回 default。

    用于"文件路径 / 提示音路径"这类值：写错类型会让 os.path 系列直接抛异常。
    """
    v = cfg.get(key)
    return v if isinstance(v, str) else default


def sound_volume_setting(cfg):
    """提示音音量（0~100 的整数）。

    ⚠️ **0 是合法值**（= 静音），不是"没配"：这里走的 num_setting 判的是
    `v is None`，所以 0 会被原样保留、再夹进区间。但**下游**任何一处写成
    `vol or 默认值` / `if vol:` / `if not vol:`，用户的"静音"就会被静默改成
    80% —— 与「不计时 = 时长填 0」（见 NO_TIMER_MIN）是同一类假值坑，别再犯。
    """
    return int_setting(cfg, "sound_volume", DEFAULT_SOUND_VOLUME,
                       SOUND_VOLUME_MIN, SOUND_VOLUME_MAX)


def resolve_window(cfg):
    """由配置解出窗口尺寸 (win_w, win_h)。

    **唯一真相来源**：软件启动、设置面板读取/回滚都走这里，
    因此"打开时加载的"与"设置里显示的"永远是同一组值。

    规则：
      1. win_w / win_h 都存在且合法 -> 原样使用（用户拖拽缩放的结果）；
      2. 缺 win_h -> 由 font_size 反推（height_for_font_pt，与字号互为整数倍）；
      3. 缺 win_w -> 按默认 220x92 的宽高比换算，尽量保持用户习惯的长宽比。

    ⚠️ 数值一律夹到 [WIN_MIN, WIN_MAX]：手改配置写成 `"win_w": "很大"`、
    `"win_w": 0`、或漏个小数点写成 `920000` 时，必须能起来（最多尺寸不对），
    绝不能因为一个数字让程序打不开 —— 见 num_setting 的注释。

    ⚠️ 先夹 **h** 再按比例算 w，顺序不能反：`"win_h": 1e308` 这种（有限、但大到
    离谱）的值，若拿它去乘宽高比会先溢出成 inf，`int(round(inf))` 抛 OverflowError
    —— 又是一个"改错一个数字，程序就打不开"。夹到 WIN_MAX 之后怎么算都安全。
    """
    font_pt = _positive_int(cfg.get("font_size")) or font_pt_for_height(DEFAULT_WIN_H)
    w = _positive_int(cfg.get("win_w"))
    h = _positive_int(cfg.get("win_h"))
    if h is None:
        h = height_for_font_pt(font_pt)
    h = max(WIN_MIN, min(WIN_MAX, h))
    if w is None:
        w = int(round(h * (DEFAULT_WIN_W / float(DEFAULT_WIN_H))))
    return (max(WIN_MIN, min(WIN_MAX, w)), h)


def font_pt_for_config(cfg):
    """设置面板显示用字号：由解出的窗口高度反推（与 window._apply_font 同源）。"""
    _, h = resolve_window(cfg)
    return font_pt_for_height(h)


def clamp_window_size(w, h):
    """把窗口尺寸夹到 [WIN_MIN, WIN_MAX]（与 resolve_window 同一套区间）。

    ⚠️ 专门给"面板回滚尺寸"用（window.set_window_size）：面板拿到的尺寸来自
    resolve_window，可能只有 80 宽（用户手改过 config.json，而 WIN_MIN 就是 60）。
    若窗口那边用自己的**拖拽下限**（window.MIN_W=120，那是"鼠标拖拽不许比这更小"
    的观感下限）再夹一次，就会出现"什么都没保存、只点了个取消，窗口却被改宽了"
    —— 而"启动加载的 == 面板显示的"是这个项目的明确约定（见 resolve_window）。
    非法值退回默认尺寸而不是抛异常：这条路径在面板的取消分支上（槽里）。
    """
    w = _positive_int(w) or DEFAULT_WIN_W
    h = _positive_int(h) or DEFAULT_WIN_H
    return (max(WIN_MIN, min(WIN_MAX, w)), max(WIN_MIN, min(WIN_MAX, h)))


# ---- 按 PPT 文件名设置时长（纯函数，可单测）--------------------------------
# 配置形态：[{"name": "语文课件.pptx", "target_min": 45}, ...]
#          [{"name": "课间休息.pptx", "target_min": 0}]  <- 0 = 这份不计时
# 匹配用的名字归一化走 core.name_stem（唯一实现，见该函数注释）。
TARGET_MIN_MIN, TARGET_MIN_MAX = 1, 600     # 分钟数的合理区间（与设置面板量程一致）
# 「不计时」的写法：时长填 0（0 分钟 = 不设目标）。
#
# ⚠️⚠️ 0 是**专用哨兵值**，绝不能当成"0 毫秒的目标时长"往计时内核里传：
#   · core.TimerCore.set_target 里是 `max(1000, ms)`，0 会被抬成 1 秒；
#   · 就算绕过它，target_ms=0 会让 evaluate() 判 remaining<=0 -> 立刻算超时，
#     一进全屏就是红字 + 无限闪烁 + 播超时音，与"不计时"正好相反；
#   · 而且 0 在 Python 里是假值，_match/_apply 那几处"有没有配到"的判断会把它
#     当成"没配"，**静默回落到全局默认时长** —— 用户填了 0，看到的却是按默认时长
#     在倒计时，属于最难查的一类 bug。
# 所以 0 只在"查表"这一层有意义，往下必须换成 core.no_limit 这个独立标记
# （见 match_ppt_target_detail / ppt_no_timer 与 engine._apply_doc_target）。
NO_TIMER_MIN = 0

# 演示文稿的常见扩展名 / 文件选择框过滤器。
# 放在这里（Qt-free 的数据）而不是设置面板里，是为了能直接单测，且面板与
# ppt_name_from_path 共用同一份定义，将来加格式只改一处。
PRESENTATION_EXTS = ("pptx", "ppt", "ppsx", "pps", "dps", "dpt",
                     "wpp", "wpt", "odp", "pdf")
PRESENTATION_FILTER = "演示文稿 (%s);;所有文件 (*)" % " ".join(
    "*." + e for e in PRESENTATION_EXTS)


def ppt_name_from_path(value):
    """把用户给的"路径 / 文件名"统一成用于匹配的**文件名**（只留最后一段）。

    为什么必须有这一步：设置面板里用户可以直接选文件、也可以粘贴一条完整路径，
    而放映时窗口标题里只有文件名，match_ppt_target 也是按文件名匹配的。
    若把 "/home/x/课件/语文.pptx" 原样存进配置，core.name_stem 会连路径分隔符
    一起吞掉（"homex课件语文"），永远匹配不上 —— 所以入库前一律只留文件名。

    兼容：Windows 反斜杠路径、file:// 前缀、粘贴时自带的成对引号。
    空输入 / 非字符串返回 ""（调用方据此判定"没填"）。
    """
    s = value if isinstance(value, str) else ("" if value is None else str(value))
    s = s.strip().strip('"').strip("'").strip()
    if not s:
        return ""
    if s.lower().startswith("file://"):
        s = s[len("file://"):]
    s = s.replace("\\", "/")
    name = s.rsplit("/", 1)[-1].strip()
    return name or s


def normalize_target_min(v):
    """把分钟数收敛到合法区间；非法返回 None。

    **0 是合法值，含义是"这份 PPT 不计时"**（见 NO_TIMER_MIN）。
    负数、非数字、以及 0<a<1 的小数（例如 "0.9"）都仍然算非法 ——
    后者若被截断成 0，就会把"想填 1 分钟却写错小数点"变成"不计时"，
    那是个静默的行为跳变，不如直接报错让用户改。

    ⚠️ 走 _num 取值（而不是自己 float()）：`NaN` / `Infinity` 这类**根本没法转成
    整数**的值必须在这里就判成非法 —— 否则 `int(f)` 抛异常，设置面板直接打不开
    （`_load_ppt_rows` 会调到这里），而且这条路径在 document_changed 槽里也会走到，
    PyQt5 对槽里的未捕获异常是 abort，等于程序整个消失。详见 _num 的说明。
    """
    f = _num(v)
    if f is None:                 # 非数字、NaN/±Infinity、超大整数都在这里被挡掉
        return None
    if f == 0:
        return NO_TIMER_MIN
    m = int(f)                    # f 已是有限数，这里不会再抛
    if m <= 0:
        return None
    return max(TARGET_MIN_MIN, min(TARGET_MIN_MAX, m))


def iter_ppt_targets(entries):
    """把配置里的 ppt_targets 统一成 (名字, 分钟) 迭代；坏数据直接跳过不报错。

    同时容忍 dict 形态（{"语文课件": 45}），方便用户手改配置文件。
    设置面板显示表格、clean_ppt_targets 整理数据、match_ppt_target 查表都走它，
    保证"面板里显示的"和"真正生效的"是同一批条目。

    ⚠️ 判空必须写 `m is not None`：0 是合法值（不计时），
    用 `if s and m` 会把填了 0 的条目**整条丢掉**，用户配的"不计时"就静默失效了。
    """
    if isinstance(entries, dict):
        items = list(entries.items())
    elif isinstance(entries, (list, tuple)):
        items = []
        for e in entries:
            if isinstance(e, dict):
                items.append((e.get("name", ""), e.get("target_min")))
            elif isinstance(e, (list, tuple)) and len(e) >= 2:
                items.append((e[0], e[1]))
    else:
        return
    for name, mins in items:
        s = str(name or "").strip()
        m = normalize_target_min(mins)
        # ⚠️ 除了判名字非空，还要判 name_stem(s) 非空：查表时拿的是
        #    name_stem(配置名) 与 name_stem(识别出的文档名) 相比，而
        #    "--------" / "///" 这种纯分隔符的名字归一化后是**空串**，
        #    永远不可能等于任何一份文档的主干 —— 它是条死条目（面板表格里
        #    看得见、却永远不生效），在这里直接滤掉，免得用户对着它反复排查。
        if s and m is not None and name_stem(s):
            yield s, m


def match_ppt_target_detail(entries, doc_key):
    """查这份 PPT 该用多少分钟；返回 (分钟 or None, 命中的配置名 or None)。

    与 match_ppt_target 是同一套规则、同一份实现（后者直接取 [0]，不会漂移），
    只是多把"命中的是哪一条"带出来 —— 托盘悬停提示用它说明"用的是哪一条配置"：
    名字**完全对得上**才用专属时长，对不上就用默认时长。

    ⚠️ 命中的分钟数**可能是 0**（表示"这份不计时"，见 NO_TIMER_MIN）——
    调用方判断"有没有命中"必须写 `is not None`，写成 `if mins:` 会把
    不计时误判成"没配"，于是继续按默认时长倒计时。
    """
    stem = name_stem(doc_key)
    if not stem:
        return None, None
    for name, mins in iter_ppt_targets(entries or []):
        if name_stem(name) == stem:
            return mins, name
    return None, None


def ppt_no_timer(entries, doc_key):
    """这份 PPT 是不是被设成"不计时"（配置里时长填 0）。

    单独包一层是因为它的语义与"配了多久"完全不同：0 要走 core.no_limit 这条
    独立通道，绝不能当成目标时长 0 毫秒传下去（原因见 NO_TIMER_MIN 的注释）。
    """
    return match_ppt_target_detail(entries, doc_key)[0] == NO_TIMER_MIN


def match_ppt_target(entries, doc_key):
    """查这份 PPT 该用多少分钟倒计时；没配到返回 None（调用方退回全局默认时长）。

    匹配规则：**归一化后完全相等才算命中**（走 core.name_stem：小写、去扩展名、
    去空白与分隔符，所以"语文课件"＝"语文课件.pptx"＝"语文 课件.PPTX"）。

    ⚠️ 曾经还做过"包含匹配"（配置名是文件名一部分即命中，并取最长的那条），
    但那会误伤：配了「简单.pptx」会让**没配过**的「1简单.pptx」也用 2 分钟。
    用户实际踩到过这个坑，因此改为只认精确相等 —— 每份 PPT 各配各的，互不影响。
    需要"一条配置覆盖一批文件"时要另想办法（例如把名字配成它们的共同全名）。

    识别不到文件名（doc_key 为空/纯页码/通用编辑器名）时返回 None，绝不猜。

    ⚠️ **返回值可能是 0**，含义是"这份不计时"（见 NO_TIMER_MIN）而不是"没配到"：
    调用方不能写 `if m:`，要用 `m is not None` / 走 ppt_no_timer。判错就会把
    "不计时"当成"没配"，继续按默认时长倒计时。

    ⚠️ 这条规则是"专属时长生效"的唯一门槛：**名字对不上就一定回默认时长**，
    所以名字里的括号（`（副本）`）、空格、前缀都得原样留住 ——
    解析那一步（wps_monitor.parse_document）为此专门做了保留配对的括号、
    只剥应用名前缀的处理，否则带（副本）的文件名永远匹配不上。
    """
    return match_ppt_target_detail(entries, doc_key)[0]


def clean_ppt_targets(entries):
    """把界面/配置文件里的条目整理成规范形态（去重、剪裁、丢弃空行）。

    同一份文件配了多次时，只保留**最后**一条（后配的覆盖先配的）。
    """
    out = {}
    for name, mins in iter_ppt_targets(entries):
        out[name_stem(name)] = {"name": name, "target_min": mins}
    return list(out.values())


class Config:
    def __init__(self, path=None):
        self.path = Path(path) if path else (Path.home() / ".config" / "ppt_timer" / "config.json")
        # 深拷贝：DEFAULTS 里的 sessions 是可变列表，浅拷贝会让实例改动污染模块级默认值
        self.data = copy.deepcopy(DEFAULTS)
        # 「设置面板预览中」标记：期间 save() 跳过写盘（见 begin_preview/save）
        self._preview = False
        self.load()

    # ---- 读写 ----
    def load(self):
        """读盘。文件缺失/损坏/顶层不是对象时，保留默认值并打印原因便于排查。

        ⚠️ 必须判 `isinstance(d, dict)`：`json.load` 对**顶层是数组**的文件
        （例如 `[["sessions", "abc"]]`）不会报错，而 `dict.update(那个数组)` 会
        把它当成"键值对序列"照单全收 —— 配置就被一个莫名其妙的数组静默污染了
        （而它是用户手改出来的东西，没人会往那儿想）。顶层不是对象一律当没读到。
        """
        try:
            if self.path.exists():
                with open(self.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    self.data.update(d)
                else:
                    print(f"[ppt_timer] 配置顶层不是对象，已忽略：{self.path}",
                          file=sys.stderr)
        except Exception as e:
            print(f"[ppt_timer] 配置读取失败，改用默认值：{self.path}（{e}）",
                  file=sys.stderr)

    def save(self, force=False):
        """写盘。成功返回 True；失败返回 False 并打印原因（不再静默吞掉）。

        ⚠️ force=False 时若正处在"设置面板预览中"（begin_preview）**直接跳过写盘**：
        save() 是"整份内存配置写盘"，而预览改的就是这份内存 —— 面板开着期间只要有
        任何一条路径调 save()，用户"还没点保存"的预览值就被固化了。最典型的是
        "这一场放映结束"（engine.reset() → add_session() → save()），它是 QTimer
        驱动的，模态面板拦不住；于是用户点「取消」也回不去（reload 读回来的是被污染的
        文件），下次启动"被取消的设置"又回来了。只有面板「保存」才传 force=True。
        代价：预览期间那条场次记录只留在内存里，若用户随后「取消」，它会随 reload
        一起丢掉 —— 场次只是统计用的辅助数据，宁可少一条，也不能让「取消」失效。
        """
        if self._preview and not force:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2, ensure_ascii=False)
            os.replace(tmp, self.path)
            return True
        except Exception as e:
            print(f"[ppt_timer] 配置写入失败：{self.path}（{e}）", file=sys.stderr)
            return False

    def begin_preview(self):
        """进入"预览"状态：期间的 save() 不落盘（见 save）。

        设置面板打开时调；配对的 end_preview() 必须**在取消回滚之后**调
        （顺序反了会把还没回滚的内存写下去）。
        """
        self._preview = True

    def end_preview(self):
        """退出预览状态（面板「保存」或「取消」后都要调，见 begin_preview）。"""
        self._preview = False

    # ---- 通用存取 ----
    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value, persist=True):
        """更新内存中的配置。

        persist=True（默认）：同时写盘（配置面板"保存"前的实时预览用 persist=False，
        改的是内存但不落盘，关闭/取消时通过 reload() 回滚到上次保存的值）。
        """
        self.data[key] = value
        if persist:
            self.save()

    def reload(self):
        """从磁盘重新加载，丢弃内存中未保存的改动（用于设置面板"取消"）。"""
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    # ---- 分场次记录 ----
    def add_session(self, target_min, elapsed_ms, finished):
        """追加一条演示计时记录（保留最近 50 条）。

        ⚠️ `sessions` 必须是**列表**，不是就当空表重来：手改 config.json 把它写成
        `"sessions": 5` / `"sessions": null` / `"sessions": "abc"` 时，
        `setdefault("sessions", [])` 会把那个**非列表的原值**原样返回，紧接着
        `.append()` 就抛 AttributeError —— 而这条路径挂在 pause() / reset() 的
        回调链上（engine → window → 这里），全是 Qt 槽：PyQt5 对槽里未捕获的异常
        直接 abort，等于**程序消失**。场次记录只是统计用的辅助数据，宁可丢掉它，
        也绝不能因此崩掉（与 num_setting 的"文件坏了退回默认值"是同一个原则）。
        """
        s = self.data.get("sessions")
        if not isinstance(s, list):
            s = []
        s.append({
            "date": datetime.now().isoformat(timespec="seconds"),
            "target_min": int(target_min),
            "elapsed_ms": int(elapsed_ms),
            "finished": bool(finished),
        })
        self.data["sessions"] = s[-50:]
        self.save()
