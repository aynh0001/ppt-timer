"""Qt 计时引擎：在纯逻辑 core.TimerCore 之上桥接 Qt 信号与定时驱动。

UI 层只需连接 tick / state_changed / warning_changed 三个信号。
"""
from .qt_compat import QObject, QTimer, Signal

from .core import (TimerCore, IDLE, RUNNING, PAUSED, OVERTIME,
                   NORMAL, WARN, OVERTIME_L)
from .wps_monitor import (WpsMonitor, fullscreen_action,
                          ACTION_START, ACTION_RESET, ACTION_RESET_START)


class TimerState:
    IDLE = IDLE
    RUNNING = RUNNING
    PAUSED = PAUSED
    OVERTIME = OVERTIME


class WarningLevel:
    NORMAL = NORMAL
    WARN = WARN
    OVERTIME = OVERTIME_L


class TimerEngine(QObject):
    tick = Signal(int, int)            # (remaining_ms, elapsed_ms)
    state_changed = Signal(str)
    warning_changed = Signal(int)
    document_changed = Signal(str)         # 识别到放映文档（参数为文档身份，供托盘提示/查时长）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._core = TimerCore()
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._on_tick)
        # M2：WPS 全屏自动开始 / 托盘
        self._monitor = WpsMonitor()
        self._autostart = False
        # 挂起轮询（设置面板打开期间，见 set_poll_suspended）
        self._poll_suspended = False
        self._last_full = None
        self._doc_key = None       # 当前这一场放映的文档身份（用于判断换没换 PPT）
        self._poll = QTimer(self)
        self._poll.setInterval(800)
        self._poll.timeout.connect(self._on_poll)
        # ⚠️ 轮询**在这里就启动**（只要 X11 探测可用），不能等 set_autostart 被调到：
        #    它是"当前是哪一份 PPT"的唯一来源 ——「按 PPT 文件名配的时长」与托盘
        #    提示「当前文档：xxx」都靠它（见 _on_poll 前半段）。启动条件挂在
        #    "自动开始开关"上的话，任何一条没走到 set_autostart 的初始化路径
        #    都会让这两个功能**静默失效**（前者还能看出"时长没生效"，后者连
        #    提示都不会变，最难查）。关掉自动开始只是不执行最后那段
        #    "进全屏清零 / 退全屏复位"，见 set_autostart。
        if self._monitor.available:
            self._poll.start()
        self._session_cb = None
        self._target_resolver = None   # 由文档名解析目标时长的回调（见 set_target_resolver）
        # 由文档名判断"这份不计时"的回调（见 set_no_timer_resolver）。
        # 与 _target_resolver 分开两条：目标时长是毫秒数，而"不计时"根本不是数值
        # （0 会被 core.set_target 抬成 1 秒、还会被各处真假判断吞掉，见 config.NO_TIMER_MIN）。
        self._no_timer_resolver = None

    # ---- 只读属性 ----
    @property
    def mode(self):
        return self._core.mode

    @property
    def requested_mode(self):
        """用户想要的模式（含"计时中改了、等这场结束再生效"的挂起值）。

        界面回显与配置落盘都用它，别只用 mode（那会把用户刚改的选择丢掉）。
        """
        return self._core.requested_mode

    @property
    def target_ms(self):
        return self._core.target_ms

    @property
    def warn_ms(self):
        return self._core.warn_ms

    @property
    def state(self):
        return self._core.state

    @property
    def warning_level(self):
        return self._core.warning_level

    @property
    def no_limit(self):
        """当前这份 PPT 是不是"不计时"（按文件名把时长配成 0）。

        界面据此决定怎么显示：不计时就没有目标可言，浮窗固定显示 00:00、
        不预警不闪烁（见 window._update_display）。
        """
        return self._core.no_limit

    @property
    def elapsed_ms(self):
        """已用时（毫秒）。UI 直接读取，避免自行缓存导致与引擎不同步。"""
        return self._core.elapsed()

    @property
    def remaining_ms(self):
        """剩余时间（毫秒，可为负表示超时）。始终由「目标 - 已用」实时算出。"""
        return self._core.target_ms - self._core.elapsed()

    # ---- 配置 ----
    def set_mode(self, mode):
        ps, pw = self._core.state, self._core.warning_level
        self._core.set_mode(mode)
        self._diff_emit(ps, pw)
        self._emit()
        # 换模式时 core 会 reset（状态变 idle）—— 此时必须把驱动定时器也停掉。
        # 原来漏了这一句：在**超时中**换模式时 core 已经清零，定时器却还在 10Hz 空转
        # （状态已是 idle，每轮算出来的都是"目标-0"，白耗 CPU 直到用户手动停）。
        if self._core.state in (IDLE, PAUSED):
            self._timer.stop()

    def set_target(self, ms):
        """换目标时长。**必须重算预警/超时状态**（见 core.TimerCore.reevaluate）。

        否则会出现"显示的结论和真实时间对不上"：改长后仍停在预警黄/超时红并继续闪、
        改短后已经超时却还是正常色不闪（两个都是用户看得到的错）。
        """
        ps, pw = self._core.state, self._core.warning_level
        self._core.set_target(ms)          # 内部会 reevaluate()
        self._diff_emit(ps, pw)
        self._emit()

    def set_warn(self, ms):
        ps, pw = self._core.state, self._core.warning_level
        self._core.set_warn(ms)            # 内部会 reevaluate()
        self._diff_emit(ps, pw)
        self._emit()

    # ---- 控制 ----
    def start(self):
        ps, pw = self._core.state, self._core.warning_level
        self._core.start()
        self._diff_emit(ps, pw)
        self._emit()
        # ⚠️ 判 RUNNING 之外还要判 OVERTIME：core.start() 在"暂停中且暂停前已是超时"时
        #    会走 resume() 直接把状态恢复成 overtime，只判 RUNNING 就会漏掉启动定时器 ——
        #    计时在走、界面却永远定在那一帧（没有 tick 信号就没有刷新）。
        if self._core.state in (RUNNING, OVERTIME):
            self._timer.start()

    def pause(self):
        ps, pw = self._core.state, self._core.warning_level
        self._core.pause()
        self._diff_emit(ps, pw)
        self._timer.stop()
        self._maybe_record(ps)

    def resume(self):
        ps, pw = self._core.state, self._core.warning_level
        self._core.resume()
        self._diff_emit(ps, pw)
        # 同理：只有真的在计时（running/overtime）才驱动定时器，
        # 否则在 idle 调一次 resume 就会让定时器 10Hz 空转下去。
        if self._core.state in (RUNNING, OVERTIME):
            self._timer.start()
        else:
            self._timer.stop()

    def reset(self):
        ps, pw = self._core.state, self._core.warning_level
        # ⚠️ 用时必须在 core.reset() **之前**取：core.reset() 会把累计用时清零，
        # 先 reset 再读 elapsed() 永远是 0 —— 于是每一条场次记录都是"用时 0 秒"，
        # 分场次统计（config.sessions）等于全是废数据。
        elapsed = self._core.elapsed()
        self._core.reset()
        self._diff_emit(ps, pw)
        self._timer.stop()
        self._emit()
        self._maybe_record(ps, elapsed)

    def toggle(self):
        if self._core.state in (RUNNING, OVERTIME):
            self.pause()
        elif self._core.state == PAUSED:
            self.resume()
        else:
            self.start()

    # ---- WPS 全屏自动计时 ----
    def set_autostart(self, on):
        """开关"进入 WPS 全屏自动重新计时 / 退出全屏自动复位"。

        ⚠️ 这个开关**只管 _on_poll 末尾那一段**（fullscreen_action 的转发）。
        全屏轮询本身一直跑着（在 __init__ 里启动），因为「按 PPT 文件名配的时长」
        和托盘提示「当前文档：xxx」都靠它识别文档 —— 关掉自动开始不能把这两个
        也一起关掉（那正是 1.13.1 修掉的 bug：界面提示写 45 分钟、浮窗按 5 分钟走）。
        """
        self._autostart = bool(on)

    def set_poll_suspended(self, on):
        """临时挂起全屏轮询（设置面板打开期间用它，见 window._open_settings）。

        ⚠️ 为什么必须有这个开关（用户实际会踩）：`probe()` 是按**当前活动窗口**
        （_NET_ACTIVE_WINDOW）判"是不是 WPS 全屏"的，而设置面板是一个模态顶层
        窗口 —— 一显示就抢走活动窗口，下一轮 800ms 轮询立刻读到 full=False。
        于是"退出全屏"的判定被误触发：老师正在放映、只是想进去调个设置，
        计时就被 reset() 清零（还顺手记一条残场次）；关掉面板焦点回到 WPS，
        又被当成"刚进全屏"重新计时。
        挂起期间**整段 _on_poll 都不跑**（连 _last_full 也不更新），所以关掉面板后
        第一轮轮询拿到的是"进面板前"的状态：没退出全屏就什么都不会发生（计时继续），
        真要退出了才复位 —— 正是想要的语义。
        """
        self._poll_suspended = bool(on)

    @property
    def document_key(self):
        """当前这一场放映识别到的文档身份（拿不到时为 None）。"""
        return self._doc_key

    def set_session_callback(self, cb):
        self._session_cb = cb

    def _on_poll(self):
        if not self._monitor.available:
            return
        if self._poll_suspended:
            # 设置面板开着：见 set_poll_suspended 的说明。
            # 注意这里**不能**顺手更新 _last_full —— 保持"进面板前"的已知状态，
            # 否则关掉面板时会算成一次跳变而误触发复位。
            return
        full, doc, confident = self._monitor.probe()
        # 先记下"上一轮看到的全屏状态"再更新它：fullscreen_action 只在**状态跳变**
        # 时才有意义（轮询 800ms 一次，若每轮都当成"刚进全屏"，计时会被反复清零、
        # 永远停在 0）。None 表示首次探测（程序启动时就正在放映 -> 直接开始）。
        prev_full = self._last_full
        self._last_full = full
        # 当前文档变化 —— 两种情况都会走到这里：
        #   ① 进入全屏时首次识别（可能还有识别延迟，随后补上）；
        #   ② 一个 WPS 窗口里开了多个 PPT，用户在标签页之间切换（编辑态也能识别）。
        # 换用新文档的时长后 set_target 会发 tick，界面立刻按新时长刷新。
        if doc and doc != self._doc_key:
            self._doc_key = doc
            self.document_changed.emit(doc)
            # 是否马上换时长：没在计时就直接换（切标签页时立刻看到新时长）；
            # 正在计时时只有刚开场（<3s）才补一次，绝不打断已经跑起来的一场。
            #
            # ⚠️ 这里**不能再用 `self._autostart` 把整段挡掉**（曾经是那样，是 bug）：
            #    「按 PPT 文件名配的时长」与「自动开始」是两个独立功能，前者靠这条
            #    路径生效。原来关掉自动开始后，这里整段被跳过 —— 用户明明配了 45 分钟，
            #    手动开始后跑的却是全局默认的 5 分钟；更糟的是**托盘悬停提示是直接读
            #    配置算的**，于是悬停显示"倒计时：45 分钟（按文件名配置「…」)"、浮窗
            #    却按 5 分钟走，界面与行为自相矛盾。
            #    现在只受 _may_retarget() 保护（idle 直接换、计时中只补开场 3 秒内），
            #    自动开始关着也不会打断用户手动跑着的那一场。
            if self._may_retarget():
                self._apply_doc_target(doc)
        # 是否"自动开始/复位"由开关控制
        if not self._autostart:
            return
        # 规则本身在 wps_monitor.fullscreen_action（纯函数、已单测），这里只转发执行。
        # ⚠️ 它只在"全屏状态跳变"时返回动作：轮询是每 800ms 一次，
        # 若每轮都执行"进入全屏->清零"，计时会被反复清零而永远停在 0。
        action = fullscreen_action(self._core.state, prev_full, full)
        if action == ACTION_RESET_START:
            # 进入全屏：先按当前这份 PPT 换用它的时长，再清零重新开始
            self._apply_doc_target(doc)
            self.reset()
            self.start()
        elif action == ACTION_RESET:
            # 退出全屏：复位清零（正在计时则顺便记下这一场的用时）
            self.reset()
        elif action == ACTION_START:
            self._apply_doc_target(doc)
            self.start()

    # ---- 按 PPT 文件名使用不同的目标时长 ----
    def _may_retarget(self):
        """换用新文档的时长，现在能不能马上生效？

        - **没在计时（idle）**：可以，直接换 —— 用户在多个 PPT 标签页之间切换时，
          计时器显示的时间立刻跟着变成那份 PPT 的时长；
        - **正在计时**：只有这一场才开始（不到 3 秒）才补一次，
          这是"刚进全屏时标题还没读出来"的兜底，绝不打断已经跑起来的一场。
        """
        if self._core.state == IDLE:
            return True
        return self._core.elapsed() < 3000

    def set_target_resolver(self, fn):
        """注入"由文档名决定目标时长"的回调（返回毫秒；None 表示不干预）。

        放在回调里（而不是让 engine 直接读配置）是为了让本模块保持 Qt-only、
        不依赖 config；解析逻辑与配置键在 config.match_ppt_target 里。
        """
        self._target_resolver = fn

    def refresh_document_target(self):
        """按**当前这份文档**重新解析一次时长（配置改过之后调用）。

        为什么需要它：`_on_poll` 只在"识别到的文档**变了**"时才重算时长，而设置
        面板里改「按PPT时长」是"点保存才生效"的（不做实时预览）—— 面板关掉后
        文档并没有变，于是新配置要等到用户切换 PPT、或下次进全屏才生效，
        当场看就是"改了没用"。所以面板关闭时主动调一次。

        仍受 `_may_retarget()` 保护：正在跑的那一场不会被中途改掉时长。
        """
        if self._doc_key and self._may_retarget():
            self._apply_doc_target(self._doc_key)

    def set_no_timer_resolver(self, fn):
        """注入"这份文档是不是不计时"的回调（返回 True/False）。

        ⚠️ 与 set_target_resolver **分成两条**，不能合起来返回一个数值：
        "不计时"在配置里写作时长 0，而 0 一旦当成目标时长往下传就会被
        `core.set_target` 的 `max(1000, ms)` 抬成 1 秒、被各处真假判断吞掉 ——
        它根本不是数值，是一条独立语义（原因详见 config.NO_TIMER_MIN）。
        """
        self._no_timer_resolver = fn

    def _apply_doc_target(self, doc):
        """按这份 PPT 的文件名换用对应时长，并同步"这份是不是不计时"。

        没配置（或名字对不上）就回到全局默认时长 + 正常计时。
        """
        doc = doc or ""
        no_timer = False
        if self._no_timer_resolver is not None:
            try:
                no_timer = bool(self._no_timer_resolver(doc))
            except Exception:
                no_timer = False        # 判不出来就当"正常计时"，绝不把计时弄没
        ps, pw = self._core.state, self._core.warning_level
        # 先落 no_limit 再设目标时长：set_target 内部会 reevaluate()，
        # 顺序反了会先按旧标记算一次（虽然随后还会再算，但没必要多一次状态抖动）。
        self._core.set_no_limit(no_timer)
        if self._target_resolver is not None:
            try:
                ms = self._target_resolver(doc)
            except Exception:
                ms = None
            if ms:
                ms = int(ms)
                if ms != self._core.target_ms:
                    self._core.set_target(ms)
        if (self._core.state, self._core.warning_level) != (ps, pw):
            self._diff_emit(ps, pw)
        self._emit()

    def _maybe_record(self, prev_state, elapsed_ms=None):
        """这一场结束时记一条场次记录。

        elapsed_ms 由调用方在**清零之前**抓下来传入；不传则现读（暂停路径够用，
        那时的累计用时没有被清掉）。

        ⚠️ **prev_state 是 PAUSED 时不要记**：records 是按"一段连续计时"记的，
        而暂停那一下（pause() 里）已经把这一段记过一条了。若复位时再记一次，
        "讲到一半暂停、然后退出全屏"就会把同一段用时记两遍（5 分钟变成两条 5 分钟），
        分场次数据反而变脏。所以只认"真的在跑着结束"的两种状态。
        """
        if self._session_cb is None:
            return
        if prev_state in (RUNNING, OVERTIME):
            finished = (prev_state == OVERTIME)
            elapsed = self._core.elapsed() if elapsed_ms is None else elapsed_ms
            # 不计时的场次记 target_min=0：这一场本来就没有目标时长，
            # 记成全局默认值会把"没配时长"和"配了默认时长"混成一样。
            target_min = 0 if self._core.no_limit else self._core.target_ms // 60000
            self._session_cb(target_min, elapsed, finished)

    # ---- 定时驱动 ----
    def _on_tick(self):
        prev_state = self._core.state
        prev_warn = self._core.warning_level
        remaining, elapsed = self._core.tick()
        if self._core.state != prev_state:
            self.state_changed.emit(self._core.state)
        if self._core.warning_level != prev_warn:
            self.warning_changed.emit(self._core.warning_level)
        self.tick.emit(remaining, elapsed)

    # ---- 内部 ----
    def _diff_emit(self, prev_state, prev_warn):
        if self._core.state != prev_state:
            self.state_changed.emit(self._core.state)
        if self._core.warning_level != prev_warn:
            self.warning_changed.emit(self._core.warning_level)

    def _emit(self):
        remaining = self._core.target_ms - self._core.elapsed()
        self.tick.emit(remaining, self._core.elapsed())
