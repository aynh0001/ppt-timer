"""纯 Python 计时核心（不依赖 Qt，可独立单元测试）。

状态：idle / running / paused / overtime
预警：NORMAL / WARN / OVERTIME
"""
import re
import time

IDLE = "idle"
RUNNING = "running"
PAUSED = "paused"
OVERTIME = "overtime"

NORMAL = 0
WARN = 1
OVERTIME_L = 2  # 与状态 OVERTIME 区分

# ---- 字号 / 窗口尺寸等比模型（纯函数，供 UI 层使用，可独立单测）----
# 让倒计时字号始终与窗口高度成正比：拖拽缩放窗口、进/出全屏时字号自动等比变化。
# 默认浮窗 92px 高 -> 46pt，与历史默认字号一致。
FONT_PER_HEIGHT = 0.5     # 字号(pt) = 窗口高度(px) * FONT_PER_HEIGHT
FONT_MIN_PT = 8
FONT_MAX_PT = 600


def font_pt_for_height(height_px):
    """由窗口高度(px)推算字号(pt)，保持二者等比。"""
    h = max(1, int(height_px))
    return max(FONT_MIN_PT, min(FONT_MAX_PT, int(round(h * FONT_PER_HEIGHT))))


def height_for_font_pt(pt):
    """由字号(pt)反推窗口高度(px)，用于"改字号时同步缩放窗口"。"""
    pt = max(FONT_MIN_PT, min(FONT_MAX_PT, int(pt)))
    return max(1, int(round(pt / FONT_PER_HEIGHT)))


# ---- 预警闪烁次数（纯逻辑，供 UI 层使用，可独立单测）----
# 用户要求：预警阶段字体**闪 7 次就停**（不要一直闪到超时，晃眼）。
# 要调整次数只改 BLINK_TIMES 这一处（曾用 10 次，2026-09-16 定为 7 次）。
# 超时（OVERTIME）仍持续闪烁 —— 那是"必须收尾"的信号，不能自己停。
BLINK_TIMES = 7            # 预警阶段闪烁次数（一次 = 变暗 + 变亮）
BLINK_TICKS_PER_TIME = 2   # 一次"闪"占两个半周期（UI 每 500ms 翻一次明暗）


def blink_tick_limit(level):
    """某预警级别总共闪多少个"半周期"后停下；返回 None 表示一直闪。

    - NORMAL：不闪，返回 0；
    - WARN：闪 BLINK_TIMES 次（每次两个半周期）后停在预警色上不再动；
    - OVERTIME：返回 None，持续闪烁直到暂停/重置。
    """
    if level == WARN:
        return BLINK_TIMES * BLINK_TICKS_PER_TIME
    if level == OVERTIME_L:
        return None
    return 0


def blink_should_continue(limit, ticks):
    """闪过 ticks 个半周期后是否还要继续闪（limit 为 None 表示无限）。"""
    if limit is None:
        return True
    return ticks < limit


# ---- 拖拽缩放几何（纯函数，供 UI 层使用，可独立单测）----
# 抽到这里的理由：八方向缩放里"改左边/上边时对边必须固定 + 尺寸下限"最容易算错，
# 放在无 Qt 的 core 里可以直接用 stdlib 单测把所有方向覆盖住。
def hit_test(x, y, w, h, edge, corner):
    """判断窗口内坐标 (x, y) 落在哪个缩放热区。

    返回 None（该处用于拖拽移动）或 'l'/'r'/'t'/'b' 的组合（四边 + 四角，均可缩放）。
    edge 为四条边的带宽，corner 为四角放宽后的热区边长（角上更好抓）。
    """
    left = x <= edge
    right = x >= w - edge
    top = y <= edge
    bottom = y >= h - edge
    if x <= corner and y <= corner:
        left = top = True
    if x >= w - corner and y <= corner:
        right = top = True
    if x <= corner and y >= h - corner:
        left = bottom = True
    if x >= w - corner and y >= h - corner:
        right = bottom = True
    return (("l" if left else "") + ("r" if right else "")
            + ("t" if top else "") + ("b" if bottom else "")) or None


def resize_geometry(mode, x, y, w, h, dw, dh, min_w, min_h):
    """按拖拽方向 mode 与累计位移 (dw, dh) 算出新几何 (x, y, w, h)。

    - l / r 改宽度，t / b 改高度（可组合成角）。
    - 改左边/上边时**对边保持不动**，因此 x / y 需要一起移动。
    - 尺寸受 min_w / min_h 限制，触底后对边仍固定不动。
    - 入参 w/h 必须是**拖拽起始时**的尺寸（dw/dh 为累计位移），
      这样每帧都基于同一起点重算，不会累积误差、也不会抖动。
    """
    if not mode:
        return x, y, w, h
    if "l" in mode:
        nw = max(min_w, w - dw)
        x = x + (w - nw)          # 右边固定
        w = nw
    elif "r" in mode:
        w = max(min_w, w + dw)    # 左上角固定
    if "t" in mode:
        nh = max(min_h, h - dh)
        y = y + (h - nh)          # 下边固定
        h = nh
    elif "b" in mode:
        h = max(min_h, h + dh)    # 左上角固定
    return x, y, w, h


# ---- 文件名归一化（纯函数，供"按 PPT 文件名设置时长"与文档识别共用）----
# "语文课件.pptx" / "语文课件.PPTX" / "语文 课件" 必须被视为同一份文件，
# 否则用户按文件名配好的时长会时灵时不灵。唯一实现在这里：
# config.match_ppt_target（匹配配置项）与 wps_monitor.document_stem（比较标题）
# 都走它，避免两处规则漂移。
_NAME_EXT_RE = re.compile(r"\.[a-z0-9]{2,5}$")
_NAME_SEP_RE = re.compile(r"[\s_\-–—·|/\\]+")


def name_stem(name):
    """把文件名规范化成便于比较的"主干"：小写、去掉扩展名、去掉空白与分隔符。

    例："语文课件.pptx" -> "语文课件"；"语文 课件.PPTX" -> "语文课件"。
    非字符串/空值返回空串（调用方据此判定"识别不到"）。
    """
    if not name:
        return ""
    s = str(name).strip().lower()
    s = _NAME_EXT_RE.sub("", s)
    return _NAME_SEP_RE.sub("", s)


class TimerCore:
    def __init__(self):
        self.mode = "countdown"          # 'countdown' | 'countup'
        self.target_ms = 5 * 60 * 1000
        self.warn_ms = 30 * 1000
        # ⚠️ 「本次不计时」标记（按 PPT 文件名把时长配成 0 时由 engine 置上）。
        #    它是一个**独立通道**，不能靠"把 target_ms 设成 0"来实现：
        #    target_ms=0 在 evaluate()/tick() 里等价于"已经超时"，会立刻红字 + 无限
        #    闪烁 + 播超时音，与"不计时"正好相反（详见 config.NO_TIMER_MIN）。
        #    no_limit=True 时：只累计用时，永不判预警、永不转超时。
        self.no_limit = False
        self._state = IDLE
        self._warn = NORMAL
        self._accum_ms = 0
        self._running = False
        self._start = 0.0                # monotonic 毫秒
        self._resume_state = IDLE       # 暂停前的活跃状态（RUNNING / OVERTIME）
        self._pending_mode = None       # 计时中请求换的模式（本次计时结束后生效，见 set_mode）

    # ---- 只读属性 ----
    @property
    def state(self):
        return self._state

    @property
    def warning_level(self):
        return self._warn

    @property
    def requested_mode(self):
        """用户**想要**的模式（含"计时中改了、等这场结束再生效"的挂起值）。

        界面与配置都该用它：只看 self.mode 会把用户刚改的选择丢掉 ——
        面板里改成"正计时"、保存后再打开却还是"倒计时"，用户只会觉得设置没保存住。
        """
        return self._pending_mode or self.mode

    # ---- 时间 ----
    def _now(self):
        return time.monotonic() * 1000.0

    def elapsed(self):
        if self._running:
            return self._accum_ms + (self._now() - self._start)
        return self._accum_ms

    # ---- 配置 ----
    def set_mode(self, mode):
        """换模式（倒计时 / 正计时）。

        ⚠️ **计时进行中（RUNNING / OVERTIME）不能立刻换**：换模式要 reset，
        会把正在跑的这场清零 —— 老师正在讲课时点一下设置，计时就归零了，
        那是不能接受的。所以这时只把请求**挂起**（_pending_mode），
        等这一场结束（reset）时自动套用；界面用 requested_mode 读出"用户要的是哪个"，
        配置也照它落盘，用户的改动不会被静默丢掉。
        （曾经的做法是直接 return 什么都不做：设置面板里明明选成了"正计时"、
         保存后却还是"倒计时"，看着像设置没生效 —— 用户会重复试好几次。）
        """
        if mode not in ("countdown", "countup"):
            return
        if mode == self.mode:
            self._pending_mode = None            # 又选回当前模式 = 取消挂起
            return
        if self._state in (RUNNING, OVERTIME):
            self._pending_mode = mode
            return
        self.mode = mode
        self.reset()

    def set_target(self, ms):
        self.target_ms = max(1000, int(ms))
        self.reevaluate()

    def set_warn(self, ms):
        self.warn_ms = max(0, int(ms))
        self.reevaluate()

    def set_no_limit(self, on):
        """设定"本次不计时"（按文件名把时长配成 0 的那份 PPT）。

        ⚠️ 这个标记**不随 reset() 清零**：它是"当前这份文档的属性"，不是"这一场的
        属性" —— 退出全屏复位后，浮窗仍该显示 00:00，而不是突然跳回一个目标倒计时
        （那份 PPT 本来就没配时长）。只有文档真的换了（engine._apply_doc_target）
        才会重新判定，因此 reset 里**刻意不碰它**。
        """
        on = bool(on)
        if on == self.no_limit:
            return
        self.no_limit = on
        self.reevaluate()

    def reevaluate(self):
        """目标时长 / 预警值被改动后，把「预警级别」和「是否还算超时」重算一遍。

        为什么必须有这一步（用户实际会踩）：计时在跑的时候，目标时长是能被改的 ——
        右键菜单的「设置默认时长」预设、设置面板里的「目标时长」都会调 set_target()。
        若只把 target_ms 换掉而不重算：
          · 把时长**改长**（例如 1 分钟 -> 10 分钟）：剩余都还有 8 分多，
            颜色却仍停在预警黄 / 超时红并继续闪 —— 看着像坏了；
          · 把时长**改短**（例如 5 分钟 -> 1 分钟，已跑 100 秒）：已经超时了，
            却仍是正常色、不闪、状态还写着"计时中"。
        两者都是"显示的结论和真实时间对不上"，所以统一在这里按新时长重算一遍。
        """
        if self.no_limit:
            # 不计时：没有目标可言，永远正常色、不算超时。
            # 若之前已经跑成超时（用户当场把这份改成不计时），要退回 RUNNING；
            # 暂停中就一起改 `_resume_state`，否则一按「继续」又是红的。
            if self._state == OVERTIME:
                self._state = RUNNING
            if self._resume_state == OVERTIME:
                self._resume_state = RUNNING
            self._warn = NORMAL
            return
        remaining = self.target_ms - self.elapsed()
        if self.mode == "countdown" and remaining > 0:
            # 已经不算超时了：状态退回 RUNNING（暂停中则把"恢复后要去哪"改回 RUNNING，
            # 否则一按继续就又是超时态）
            if self._state == OVERTIME:
                self._state = RUNNING
            if self._resume_state == OVERTIME:
                self._resume_state = RUNNING
        elif self.mode == "countdown" and remaining <= 0:
            # 改短后已经到点：立刻进入超时，不必等下一个 tick
            if self._state == RUNNING:
                self._state = OVERTIME
            # ⚠️ **暂停中**也要改 `_resume_state`：否则按「继续」会先回到 running，
            #    要等 100ms 后的那次 tick 才补成 overtime —— 中间那一下状态与颜色
            #    是自相矛盾的（红字 + 状态写着"计时中"）。
            if self._state == PAUSED and self._resume_state == RUNNING:
                self._resume_state = OVERTIME
        self.evaluate(remaining)

    # ---- 控制 ----
    def start(self):
        if self._state == RUNNING:
            return
        if self._state == PAUSED:
            self.resume()
            return
        self._accum_ms = 0
        self._start = self._now()
        self._running = True
        self._state = RUNNING
        self.evaluate(self.target_ms)

    def pause(self):
        if self._state not in (RUNNING, OVERTIME):
            return
        self._accum_ms += self._now() - self._start
        self._running = False
        self._resume_state = self._state
        self._state = PAUSED

    def resume(self):
        if self._state != PAUSED:
            return
        self._start = self._now()
        self._running = True
        self._state = self._resume_state

    def reset(self):
        self._running = False
        self._accum_ms = 0
        self._state = IDLE
        self._warn = NORMAL
        # ⚠️ 这里**故意不动 no_limit**：它跟的是"当前这份文档"而不是"这一场"，
        #    退出全屏复位后浮窗还要继续显示 00:00（详见 set_no_limit 的注释）。
        # 计时这一场结束了：把"计时中请求换的模式"套用上（见 set_mode）。
        # 放在 reset 里而不是 start 里 —— 换模式要连带清零，正好和复位是同一步。
        if self._pending_mode:
            self.mode, self._pending_mode = self._pending_mode, None

    def toggle(self):
        if self._state in (RUNNING, OVERTIME):
            self.pause()
        elif self._state == PAUSED:
            self.resume()
        else:
            self.start()

    # ---- 每帧推进 ----
    def tick(self):
        e = self.elapsed()
        remaining = self.target_ms - e
        # 不计时（no_limit）时**永不**转超时：它连目标都没有，谈不上超时。
        if (not self.no_limit and self.mode == "countdown"
                and remaining <= 0 and self._state == RUNNING):
            self._state = OVERTIME
        self.evaluate(remaining)
        return remaining, e

    def evaluate(self, remaining):
        # 不计时：恒定正常色（不预警、不闪、不播提示音）
        if self.no_limit:
            self._warn = NORMAL
            return
        if self.mode == "countdown":
            if remaining <= 0:
                lvl = OVERTIME_L
            elif remaining <= self.warn_ms:
                lvl = WARN
            else:
                lvl = NORMAL
        else:
            lvl = NORMAL
        self._warn = lvl
