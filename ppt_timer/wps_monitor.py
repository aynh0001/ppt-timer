"""WPS 全屏放映探测（X11 / EWMH），Qt-free。

依赖 python3-xlib（纯 Python，可 pip 也可 apt 安装）：
    sudo apt install python3-xlib
    # 或： pip install python3-xlib

WPS 演示的可执行名为 wpp，窗口类名通常为 'wpp' / 'WPS Presentation'。
本模块做三件事：
  1. 判定"当前激活窗口是否为 wpp 且处于全屏"（供自动开始/停止计时）；
  2. 读出该窗口的标题，解析出"当前是哪一份 PPT"（parse_document / usable_document /
     document_key）。放映中用它，**编辑态（多个 PPT 标签页之间切换）也用它** ——
     于是点开哪个标签，计时器就按哪份 PPT 的时长走；
     也用于托盘悬停提示"当前文档：xxx"。
  3. 全屏状态跳变时该做什么（fullscreen_action，纯函数）。

若当前无 X 显示或 python3-xlib 不可用，available=False，自动开始功能自动禁用，
不影响手动计时。

⚠️ 关于控制台噪声：
某些旧版 python3-xlib 在解析 X 属性时，会把 "Length N runs past end of data" 之类
的提示直接 print 到 stderr（不是异常，try/except 兜不住；也不是 Qt 日志，
QT_LOGGING_RULES 压不住）。全屏探测每 800ms 轮询一次，这种噪声会刷屏。
本模块在读取 X 属性期间临时把 sys.stderr 重定向到 devnull 并一并屏蔽 warnings，
彻底静默；同时用正确的属性类型 atom（XA_WINDOW / XA_ATOM / XA_STRING）调用，
从根因上避免触发该提示。
"""
import contextlib
import os
import re
import warnings

from .core import name_stem

try:
    from Xlib import display as Xdisplay
    _XLIB_OK = True
except Exception:
    _XLIB_OK = False


# ---- 文档身份识别（纯函数，可单测）-----------------------------------------
# 用来回答"现在放映的是哪一份 PPT"：
#   - 「按 PPT 文件名设置不同倒计时时长」按它查表（未命中就用全局默认时长）；
#   - 托盘悬停提示显示"当前放映：xxx"，方便确认识别是否正确。
#
# 依据是放映窗口的标题。标题格式随版本而异，常见几种：
#     "语文课件.pptx - WPS 演示"
#     "幻灯片放映 - 语文课件.pptx"
#     "第 3 页 - 语文课件.pptx"          <- 页码会变，不能当身份
#     "语文课件"                          <- 没有扩展名（较弱，但仍可用来区分文件）
#
# ⚠️ 页码、"未保存"星号、放映状态这类**会变**的部分必须剥掉，
# 否则同一份文件在不同时刻会被认成不同的名字，按文件名配的时长就会时灵时不灵。
#
# 扩展名白名单**只放演示文稿格式**：这样 WPS 文字/表格的标题（报告.docx、成绩.xlsx）
# 不会被当成放映文档（编辑态也会读标题，见 usable_document）。
_DOC_EXT_RE = re.compile(r"\.(?:pptx?|ppsx?|pps|dps|dpt|wpp|wpt|odp|pdf)\b", re.I)
# 标题里用来分隔"编辑器前缀"与"文件名"的字符。
# ⚠️ 只放**文件名里出现不了**的字符：路径分隔符 + Windows 非法字符。
#    曾经把 ()（）[]【】{}《》·｜ 也算进来，结果文件名自带括号时会被切坏 ——
#    例如 "wps presentation slide show [1简单的见（副本）.pptx]" 只切出 ".pptx"，
#    于是退化成弱身份，编辑态直接认不出这份 PPT（用户实际踩到过这个坑）。
#    带括号的文件名很常见（（副本）/(1)/【复习】…），所以这里必须收紧。
_BOUNDARY_RE = re.compile(r"[/\\|:><\"?*\n\r\t]")
# 页码/放映状态之类会变的部分："第 3 页" / "第 3 页，共 12 页" / "3 / 12" / "slide 4"
# ⚠️ `\d{1,3}/\d{1,3}` 里的 **3 位上限是必须的**：写成 `\d+/\d+` 会把
#    "2024/2025 学年总结.pptx" 里的年份当页码剥掉，只剩 "学年总结.pptx" ——
#    于是按文件名配的时长怎么都对不上（4 位以上一律不当页码）。
# ⚠️ "第 N 页" 后面还要能跟上 "，共 M 页"（WPS / PowerPoint 放映标题的常见写法），
#    漏了它就会剩下一段 "，共 12 页 - 语文课件.pptx"，匹配同样失效。
_PAGE_RE = re.compile(
    r"^(?:第\s*[\d一二三四五六七八九十百零]+\s*[页张]"
    r"(?:\s*[，,、/]?\s*共?\s*\d{1,4}\s*[页张])?"
    r"|第\s*[\d一二三四五六七八九十百零]+\s*张?幻灯片"
    r"|slide\s*\d+|\d{1,3}\s*/\s*\d{1,3})\s*[-–—:：·|，,、/]*\s*", re.I)
# 斜杠前面那一小段是不是"页码里的斜杠"（见 parse_document 里对 cut 的判断）。
# 文件名里不可能出现 "/"，所以标题里的斜杠只可能来自①路径前缀 ②页码；
# 前面是纯数字（"3 / 12"）或"第 N 页"（"第 3 页 / 共 12 页"）就属于页码，
# 前面是名字片段（"课件/…"）才是路径。
_PAGE_NUM_RE = re.compile(
    r"^(?:\s*\d{1,4}\s*|第\s*[\d一二三四五六七八九十百零]+\s*[页张]\s*)$")
# 编辑器自身的通用名字（不是文件名，不能当身份）
_GENERIC_RE = re.compile(
    r"^(?:wps(?:\s*(?:office|演示|presentation|文字|表格))?|演示文稿|幻灯片放映|"
    r"libreoffice(?:\s*impress)?|impress|microsoft\s*powerpoint|powerpoint|"
    r"ppt\s*演示|未命名|无标题|untitled)\s*\d*$", re.I)
# **非演示文稿**的文档扩展名（Word / Excel / 纯文本…）。
# 标题里出现这些，说明当前活动窗口是 WPS 文字/表格而不是 WPS 演示 ——
# 编辑态靠 usable_document 的"只认强识别"挡住了，但**放映态**（full=True）
# 弱识别也会被采纳，少了这道判断，"WPS 文字全屏"就会被当成一份放映文档
# （还会顺带把配置里同主干的 .pptx 项误命中）。
# ⚠️ 不要把 pdf 放进来：它在 PRESENTATION_EXTS 里，是允许放映的格式。
_OTHER_DOC_EXT_RE = re.compile(
    r"\.(?:docx?|dotx?|xlsx?|xltx?|et|ett|ods|txt|rtf|md|csv)\b", re.I)
# 编辑器加在文件名前面的**状态词**（"只读 - 正文.pptx"）：不是文件名的一部分，
# 但会把名字弄脏、导致按文件名配的时长匹配不上，所以当成通用名前缀剥掉。
# ⚠️ 只处理**前缀 + 分隔符**的形式（见 _strip_leading_generic），
#    所以真叫"只读.pptx""正文 - 副本.pptx"这种文件名不会被动到。
_STATE_RE = re.compile(r"^(?:只读(?:模式)?|read[\s-]?only)\s*\d*$", re.I)
# **应用名**的另一种写法：一连串应用词，中间可以有空格/"slide show"这类词组。
# 例：标题 "wps presentation slide show [片名.pptx]" 的前缀就是它
#（英文版 WPS 的放映标题，片名还会被方括号包起来）。
# 用途：剥前缀时判断"这段文字是应用名，不是文件名"。
_APP_WORD_RE = re.compile(
    r"^(?:[\s\-–—_|·:：.、]*"
    r"(?:wps|office|presentation|slide\s*show|slideshow|powerpoint|ppt|pps|"
    r"dps|wpp|impress|libreoffice|演示|文稿|幻灯片|放映|文字|表格|阅读)"
    r"[\s\-–—_|·:：.、]*)+$", re.I)
# 剥应用名前缀时认得的分隔符：除了 - | · 等，还包括各种**左括号**
#（"wps presentation slide show [片名.pptx]" 靠 '[' 切分；"(片名.pptx)" 靠 '('）。
_PREFIX_SEP_RE = re.compile(r"^(.+?)\s*[-–—_|·:：\[【「『(（]\s*")
# 括号"家族"：(左括号集合, 右括号集合)。同一家族的半角/全角视为一回事，
# 因为文件名里偶尔会混用（例如 "1简单的见（副本).pptx"）。
# 成对的括号在文件名里合法，所以只有"落单"的那个才当引号去掉。
_BRACKET_FAMILIES = (("(（", ")）"), ("[【", "]】"), ("「『", "」』"),
                     ("《", "》"), ("〈", "〉"))
_PAD_CHARS = " \t-–—_·|"


def _is_app_name(text):
    """这段文字是不是"编辑器应用名 / 状态词"（即不是文件名）。"""
    s = (text or "").strip()
    if not s:
        return False
    return bool(_GENERIC_RE.match(s) or _STATE_RE.match(s) or _APP_WORD_RE.match(s))


def _strip_unbalanced_brackets(name):
    """去掉文件名两端"落单"的括号（编辑器给片名加的引号），配对的括号保留。

    WPS 某些版本把片名包在方括号里：`wps presentation slide show [片名（副本）.pptx]`；
    而文件名自己也可能带括号：`1简单的见（副本）.pptx`、`【复习】课件.pptx`。
    只在括号**没有配对**时才去掉，所以真名里的括号不会被改坏。
    """
    name = (name or "").strip()
    m = _DOC_EXT_RE.search(name)
    stem, ext = (name[:m.start()], name[m.start():]) if m else (name, "")
    for _ in range(3):
        if not stem:
            break
        changed = False
        for opens, closes in _BRACKET_FAMILIES:
            if stem[:1] in opens and not any(c in stem[1:] for c in closes):
                stem = stem[1:].strip(_PAD_CHARS)
                changed = True
                break
            if stem[-1:] in closes and not any(o in stem[:-1] for o in opens):
                stem = stem[:-1].strip(_PAD_CHARS)
                changed = True
                break
        if not changed:
            break
    return stem + ext


def document_stem(key):
    """把身份里的扩展名去掉并规范化，用于比较"是不是同一份文件"。

    这样 "语文课件"（弱识别）与 "语文课件.pptx"（强识别）会被认为是同一份，
    也保证用户按"语文课件"配的时长能命中的它。
    实现直接复用 core.name_stem（唯一实现，避免两处规则漂移）。
    """
    return name_stem(key)


def _strip_leading_generic(name):
    """去掉文件名前面的编辑器前缀："幻灯片放映 - 数学复习.pptx" -> "数学复习.pptx"。

    只在"前一段是应用名（或"只读"这类状态词、页码）"时才对分隔符处切分，
    因此 "期中 - 期末对比.pptx" 这种正常文件名不会被切坏。
    分隔符还包括左括号，用来处理英文版 WPS 的
    "wps presentation slide show [片名.pptx]" 这种写法。
    """
    for _ in range(3):
        m = _PREFIX_SEP_RE.match(name)
        if not m:
            break
        head = m.group(1).strip()
        if not (_is_app_name(head) or _PAGE_RE.match(head + " ")):
            break
        cut = name[m.end():].strip(" \t-–—·|")
        if not cut:
            break
        name = cut
    return name


def parse_document(title):
    """解析窗口标题 -> (key, confident)。

    confident=True 表示 key 来自"带扩展名的文件名"（最可靠）；
    False 表示只拿到一个清理过标题的弱身份（无扩展名时）。
    无法识别时返回 (None, False)。
    """
    if not title:
        return None, False
    t = " ".join(str(title).replace("\x00", " ").split())
    t = re.sub(r"\s*\*+\s*$", "", t)          # 去掉编辑器"未保存"的星号
    if not t:
        return None, False
    # 1) 首选：标题里带扩展名的那一段 —— 页码之类不会出现在文件名里，最稳
    m = _DOC_EXT_RE.search(t)
    if m:
        cut = 0
        for bm in _BOUNDARY_RE.finditer(t[:m.start()]):
            # ⚠️ "/" 也可能是**页码**里的那个斜杠（"3 / 12 - 语文课件.pptx"），
            #    这时绝不能当路径边界：否则切出来的是 "12 - 语文课件.pptx"，
            #    name_stem 之后与配置里的名字对不上 —— 表现就是"按文件名配的
            #    时长静默失效"，而托盘提示照样写着会用那个时长，最难查。
            #    判据见 _PAGE_NUM_RE：斜杠前面是纯数字就是页码。
            if bm.group(0) in "/\\" and _PAGE_NUM_RE.match(t[:bm.start()]):
                break
            cut = bm.end()
        name = t[cut:m.end()].strip(" \t-–—·|")
        name = _PAGE_RE.sub("", name).strip(" \t-–—·|")
        name = _strip_leading_generic(name)
        name = _strip_unbalanced_brackets(name)
        if len(name) > len(m.group(0)):
            return name.lower(), True
    # 2) 退而求其次：清理掉页码与编辑器通用名后的标题
    #
    # ⚠️ 这一步之前先排掉"WPS 文字 / 表格"：标题里带 .docx / .xlsx 这类扩展名时，
    #    当前窗口根本不是演示文稿。编辑态本来就靠 usable_document 的"只认强识别"
    #    挡住了，但**放映态（full=True）弱识别也会被采纳** —— 少了这道判断，
    #    "WPS 文字全屏阅读"会被当成一份正在放映的文档，还会把配置里同主干的
    #    .pptx 条目误命中（配了「报告.pptx」，在 WPS 文字里全屏看「报告.docx」
    #    就按那份的时长计时了）。
    if _OTHER_DOC_EXT_RE.search(t):
        return None, False
    parts = re.split(r"\s*[|·]\s*|\s+[-–—]\s+", t)
    keep = []
    for p in parts:
        p = p.strip(" \t-–—·|")
        if not p:
            continue
        p = _PAGE_RE.sub("", p).strip(" \t-–—·|")
        if not p or _is_app_name(p):
            continue        # 编辑器通用名/页码/"只读"状态词都不算文件名
        keep.append(p)
    name = _strip_unbalanced_brackets(" ".join(keep).strip())
    # ⚠️ 纯数字（"12345"）不算身份：它不是文件名，更像是没剥干净的页码；
    #    给它一个身份会让托盘显示一串莫名其妙的数字，还可能误命中配置项。
    if len(name) >= 2 and not _is_app_name(name) and not name.isdigit():
        return name.lower(), False
    return None, False


def document_key(title):
    """只要身份串（无法识别返回 None）。"""
    return parse_document(title)[0]


def pick_title(candidates):
    """从多个候选标题里挑最适合用来识别文档的那个（纯函数，可单测）。

    为什么要挑：WPS（Qt 程序）有时把 `_NET_WM_NAME` 设成通用名（"WPS 演示"），
    真正的文件名在 `WM_NAME` 里；反过来也有。所以两个都读，然后
    **优先能解析出强身份（带演示文稿扩展名）的那个**，都不行再取最长的
    （最长通常信息最多，例如没有扩展名时"语文课件 - WPS 演示"好过"WPS 演示"）。
    """
    best, best_score = "", (-1, 0)
    for raw in candidates or []:
        t = " ".join(str(raw or "").replace("\x00", " ").split())
        if not t:
            continue
        _key, confident = parse_document(t)
        score = (1 if confident else 0, len(t))
        if score > best_score:
            best, best_score = t, score
    return best


def usable_document(key, confident, full):
    """判断这个身份"能不能拿来当当前文档用"（纯函数，可单测）。

    - 放映中（full=True）：弱识别也认（有些 WPS 版本放映时标题里只有文件名，
      没有扩展名，那也是有意义的身份）；
    - **非放映（编辑态，full=False）：只认强识别**（标题里带演示文稿扩展名）。
      因为编辑态的活动窗口可能是 WPS 文字/表格，标题里也可能只是"文档1"这种
      通用名 —— 弱识别在这种场景下完全是噪声，会把计时器的时长带跑偏。
      这条也是为了支持"打开多个 PPT、点标签页切换时计时器跟着换时长"。
    """
    if not key:
        return None
    return key if (confident or full) else None


# ---- 全屏轮询的动作决策（纯函数）-------------------------------------------
ACTION_NONE = "none"
ACTION_START = "start"
ACTION_RESET = "reset"
ACTION_RESET_START = "reset_start"


def fullscreen_action(prev_state, was_full, full):
    """按「WPS 全屏状态的跳变」决定计时动作（当前默认规则）。

    规则（用户定稿）：**退出全屏就复位，进入全屏就重新计时。**
      - 进入全屏（False -> True）：清零并重新开始计时（reset_start）；
      - 退出全屏（True -> False）：复位清零（reset）；此时若正在计时，
        engine.reset() 会顺手把这一场的用时记进 sessions。
    这样每一场放映都是一段独立、完整的计时，不与上一场累加，
    也不需要再比较"是不是同一份 PPT"。

    ⚠️ 本函数**只在全屏状态发生跳变时**才有意义。轮询每 800ms 一次，
    若每次轮询都执行"进入全屏 -> 清零"，计时会被反复清零（永远停在 0），
    所以调用方（engine._on_poll）必须只在 full != was_full 时才采纳动作；
    这里也做一道保险：状态没变一律返回 none。

    was_full: 上一轮轮询得到的全屏状态；None 表示"首次探测"。
    prev_state: 当前计时状态。**本规则刻意不看它** —— "每场放映独立计时"只由
        全屏状态的跳变决定（进全屏就重新计时、退出就复位），与上一场是 idle /
        暂停 / 正在跑 / 已超时都无关。参数保留是因为调用方本来就握有这个值、
        API 也早就公开，而且单测专门用四种状态各跑一遍来**证明结果与它无关**
        （见 test_fullscreen_reset_rule）—— 别把它删掉或改成"拿它来判断"。
    返回 action 字符串：none / reset / reset_start（首次探测在全屏时返回 start）。
    """
    if was_full is None:
        # 首次探测：程序启动时如果正好在放映，直接开始；否则什么都不做。
        return ACTION_START if full else ACTION_NONE
    if was_full == full:
        return ACTION_NONE
    if full:
        return ACTION_RESET_START
    return ACTION_RESET


# 轮询期间临时静默 stderr / warnings 的上下文管理器。
# 仅在探测属性这一小段代码内生效，不影响程序其它部分的报错输出。
#
# 关键点：旧版 python3-xlib 解析属性时把 "Length N runs past end of data" 之类
# 提示通过 libX11 直接 fprintf 到 fd 2（C 层）。Python 的 sys.stderr 重定向
# 只拦得住 Python 层、拦不住 C 层，所以必须在 OS 文件描述符层面 dup2 到
# /dev/null，才能彻底静默。这是上一版"看着在却没用"的真正原因。


@contextlib.contextmanager
def _quiet_x11():
    stderr_fd = 2  # fileno(sys.stderr)
    try:
        saved_fd = os.dup(stderr_fd)
    except OSError:
        saved_fd = None
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        if saved_fd is not None:
            os.dup2(devnull_fd, stderr_fd)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        if saved_fd is not None:
            os.dup2(saved_fd, stderr_fd)
            os.close(saved_fd)
        os.close(devnull_fd)


class WpsMonitor:
    def __init__(self):
        self.available = False
        self._disp = None
        self._root = None
        self._a_active = None
        self._a_state = None
        self._a_fs = None
        self._a_class = None
        self._a_window = None
        self._a_atom = None
        self._a_string = None
        self._a_net_name = None
        self._a_name = None
        self._a_utf8 = None
        if _XLIB_OK:
            try:
                self._disp = Xdisplay.Display()
                self._root = self._disp.screen().root
                self._a_active = self._disp.intern_atom("_NET_ACTIVE_WINDOW")
                self._a_state = self._disp.intern_atom("_NET_WM_STATE")
                self._a_fs = self._disp.intern_atom("_NET_WM_STATE_FULLSCREEN")
                self._a_class = self._disp.intern_atom("WM_CLASS")
                # 窗口标题（用来识别"放映的是哪一份 PPT"）
                self._a_net_name = self._disp.intern_atom("_NET_WM_NAME")
                self._a_name = self._disp.intern_atom("WM_NAME")
                self._a_utf8 = self._disp.intern_atom("UTF8_STRING")
                # 正确的属性类型 atom：从根因上避免 python-xlib 解析告警
                self._a_window = self._disp.intern_atom("WINDOW")
                self._a_atom = self._disp.intern_atom("ATOM")
                self._a_string = self._disp.intern_atom("STRING")
                self.available = True
            except Exception:
                self.available = False

    # ---- 内部 X11 查询（全部容错 + 静默 stderr） ----
    def _active_window(self):
        try:
            with _quiet_x11():
                prop = self._root.get_full_property(self._a_active, self._a_window)
                if not prop:
                    return None
                val = prop.value
            if not val:
                return None
            wid = val[0]
            return self._disp.create_resource_object("window", wid)
        except Exception:
            return None

    def _is_fullscreen(self, win):
        try:
            with _quiet_x11():
                prop = win.get_full_property(self._a_state, self._a_atom)
                if not prop:
                    return False
                val = prop.value
            if not val:
                return False
            return self._a_fs in list(val)
        except Exception:
            return False

    def _window_class(self, win):
        try:
            with _quiet_x11():
                prop = win.get_full_property(self._a_class, self._a_string)
                if not prop:
                    return ""
                val = prop.value
            if not val:
                return ""
            raw = bytes(val)
            return raw.decode("latin-1", "replace").lower()
        except Exception:
            return ""

    def _window_title(self, win):
        """读窗口标题（_NET_WM_NAME/UTF8_STRING 与 WM_NAME/STRING 都读，再挑最优）。

        只用于识别"当前是哪一份 PPT"，读不到就返回空串，不影响全屏判定。
        两个属性都读的原因见 pick_title：WPS 有时只把真文件名放在其中一个里。
        """
        cands = []
        for atom, atype in ((self._a_net_name, self._a_utf8),
                            (self._a_name, self._a_string)):
            if not atom:
                continue
            try:
                with _quiet_x11():
                    prop = win.get_full_property(atom, atype)
                    val = prop.value if prop else None
                if not val:
                    continue
                raw = val if isinstance(val, bytes) else bytes(val)
                try:
                    text = raw.decode("utf-8")
                except Exception:
                    text = raw.decode("latin-1", "replace")
                text = text.replace("\x00", " ").strip()
                if text:
                    cands.append(text)
            except Exception:
                continue
        return pick_title(cands)

    # ---- 对外判定 ----
    def probe(self):
        """一次探测拿全所需信息：返回 (是否 WPS 全屏, 当前文档身份, 身份是否可靠)。

        文档身份在**活动窗口属于 WPS 时**都会尝试读取（不再要求全屏）：
        这样可以支持"一个 WPS 窗口里开了多个 PPT 标签页，点哪个标签就按哪份的时长计时"。
        非全屏时只采纳强识别（带演示文稿扩展名的文件名），见 usable_document ——
        免得把 WPS 文字/表格的标题当成放映文档。
        """
        if not self.available:
            return False, None, False
        try:
            with _quiet_x11():
                win = self._active_window()
                if win is None:
                    return False, None, False
                cls = self._window_class(win)
                if "wpp" not in cls and "wps" not in cls:
                    return False, None, False
                full = self._is_fullscreen(win)
                title = self._window_title(win)
        except Exception:
            return False, None, False
        key, confident = parse_document(title)
        return full, usable_document(key, confident, full), confident

    def is_wps_fullscreen(self):
        """当前激活窗口是否为 WPS 演示全屏。"""
        return self.probe()[0]
