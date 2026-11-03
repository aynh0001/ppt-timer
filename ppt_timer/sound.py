"""提示音：内置预设 WAV + 自定义文件，任何环节失败都静默忽略（绝不影响计时）。

两类音源：
  1. **内置预设**（`ppt_timer/sounds/*.wav`，由 `tools/make_sounds.py` 合成）：
     在「设置…」里下拉直接选，不用去找文件。文件名与中文名的对应见 PRESET_LABELS。
  2. **自定义文件**：用户自己的 wav/mp3/ogg，在设置里选择。
另外还保留了运行时合成的蜂鸣（_ensure_beep）作为最后的兜底 —— 万一预设文件丢失
（被删/打包漏了），仍有声音可听。

播放优先级：Qt 音频（QSoundEffect，需 python3-pyqt5.qtmultimedia）→ 系统播放器
（pulse 服务可用时优先 paplay —— 只有它支持音量参数；否则 aplay/play，见 _sys_play）。

⚠️ **单路播放（v1.6.0 起）**：任何时刻最多只有一个提示音在响。
播新的之前一定先停掉旧的（见 SoundPlayer），所以
  · 在设置里连着点几个提示音 / 反复点「试听」不会几个声音叠在一起（长音效尤其明显）；
  · 点「保存」「取消」或关掉设置面板会**立即**停止正在试听的声音。

⚠️ **音量（v1.14.0 起）**：全局唯一一个 0~100 的音量（`set_volume` / `get_volume`），
设置面板的滑杆写它、两条播放路径都现读它。注意这是**软件音量**而不是系统音量。
"""
import os
import math
import shutil
import struct
import subprocess
import tempfile
import wave

try:
    from .qt_compat import QUrl, QSoundEffect
except Exception:      # 无 Qt 环境（如纯 stdlib 单测）下仍可导入本模块
    QUrl = None
    QSoundEffect = None

# ---- 内置预设提示音 --------------------------------------------------------
SOUND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sounds")

_BEEP_CACHE = {}

# ---- 音量（0~100）---------------------------------------------------------
# 默认 80 = 旧版写死在 _qt_play 里的 0.8，保证升级后听感不变
# （与 config.DEFAULT_SOUND_VOLUME 同值：那个给"配置里没写/写坏了"用，
#  这个给"播放器真的去播"用）。
DEFAULT_VOLUME = 80
_volume = DEFAULT_VOLUME


def _norm_volume(percent):
    """把音量收敛成 0~100 的整数；非法（非数字 / NaN / ±Infinity）返回 None。

    ⚠️ 必须挡 NaN/Infinity：配置是可以手改的，`"sound_volume": NaN` 能被
    json 读成 float('nan')，再拿去算 `--volume=%d` 会抛 ValueError ——
    而这条路径在 Qt 槽里（预警提示音），PyQt5 对槽里的未捕获异常直接 abort。

    bool 也不算数字（`isinstance(True, int)` 为真，但把 true 当成 1% 音量是错的），
    与 config._num 的取舍保持一致。
    """
    if percent is None or isinstance(percent, bool):
        return None
    try:
        f = float(percent)
    except Exception:
        return None
    if not math.isfinite(f):
        return None
    return int(round(max(0.0, min(100.0, f))))


def set_volume(percent):
    """设置提示音音量（0~100）；非法值忽略（保持原音量不变）。

    ⚠️ **0 是合法值**（静音），别写成 `if not percent: return` ——
    那样用户把滑杆拖到 0 反而保持上一次的音量，看着像"滑杆失灵"。

    ⚠️ 这是**软件音量**（交给播放器/音频后端），不是系统音量：
      · Qt 路径（QSoundEffect）-> setVolume(0.0~1.0)，对**正在响的那一声**
        也实时生效（拖滑杆能立刻听出大小变化）；
      · 回退路径（系统播放器）-> 每次播放现读音量拼进命令行参数，
        只对**下一次播放**生效（正在响的那个进程改不了参数）。
    """
    global _volume
    v = _norm_volume(percent)
    if v is None:
        return
    _volume = v
    # 正在响的那一声（Qt 路径）跟着变，拖滑杆能实时听到
    try:
        fx = PLAYER.current_effect()
    except Exception:          # 理论上不会发生（PLAYER 在模块末尾就建好了）
        fx = None
    if fx is not None:
        try:
            fx.setVolume(v / 100.0)
        except Exception:
            pass


def get_volume():
    """当前提示音音量（0~100 的整数）。

    用途：自检/单测里确认"设置面板里拖的值真的到了播放器"。
    程序运行时读"用户设的音量"请走 `config.sound_volume_setting(config)`
    （配置才是唯一真相；这里只是播放器手上那个已经生效的值）。
    """
    return _volume


def _volume_args(player):
    """按播放器拼出"音量参数"（不支持软件音量的播放器返回空列表）。

    · paplay（PulseAudio）：--volume=0..65536（线性），0 是真静音；
    · play（sox）：-v 0.0~1.0；
    · aplay（ALSA 原生）：**没有任何音量选项**（它的选项里只有
      `--disable-softvol` 这种开关），所以只能原样播放 —— 音量不生效。
      这也是 _sys_play 把 paplay 排在它前面的原因。
    """
    if player == "paplay":
        return ["--volume=%d" % int(round(_volume / 100.0 * 65536))]
    if player == "play":
        return ["-v", "%.3f" % (_volume / 100.0)]
    return []


def user_sounds_dir():
    """用户可以自己放音频的目录（也会出现在设置下拉里，带"（我的）"）。

    ⚠️ **必须是"现问现答"的函数，不能落成模块级常量**：
      · 本模块在 import 时求值的话，测试里改了 HOME 就再也不会跟着变；
      · 而且"这个用户的 home 在哪"本来就该每次现问（程序里唯一需要它的地方是
        「打开提示音所在文件夹…」，见 settings_dialog._open_sound_dir）。

    ⚠️ 这个目录才是**用户能写**的那个：程序自带的 `SOUND_DIR` 在 deb 里是
    /opt/ppt-timer/ppt_timer/sounds（root 所有，普通用户写不进去），
    AppImage 里更在只读挂载点上 —— 所以"放自备音频"的入口只能指向这里。
    """
    return os.path.join(os.path.expanduser("~"), ".config", "ppt_timer", "sounds")


def presets_dir():
    """内置预设所在目录（**只读**，程序自带的那 9 个音就在这里）。

    给自检/单测用来确认"内置音都在包里"；用户自己加音频要放 `user_sounds_dir()`。
    """
    return SOUND_DIR


# 下拉里的显示顺序与中文名（顺序即"推荐程度"：越靠前越常用）
PRESET_ORDER = ("ding.wav", "double_ding.wav", "bell.wav", "chime.wav",
                "beep.wav", "beep_low.wav", "triple_beep.wav", "alert.wav",
                "ending.wav")
PRESET_LABELS = {
    "ding.wav": "清脆叮（单响）",
    "double_ding.wav": "叮咚（双响）",
    "bell.wav": "钟声（浑厚）",
    "chime.wav": "风铃（三音）",
    "beep.wav": "短蜂鸣（清脆）",
    "beep_low.wav": "低音蜂鸣（沉稳）",
    "triple_beep.wav": "三连提示（急促）",
    "alert.wav": "警报（超时催促）",
    "ending.wav": "结束音（16 秒 · 温和）",
}


def preset_path(name):
    """由预设文件名（如 'ding.wav'）得到绝对路径。"""
    return os.path.join(SOUND_DIR, name)


def list_presets():
    """列出可选预设：[(中文名, 绝对路径), ...]。

    先按 PRESET_ORDER 排内置音，再附上用户目录里的额外音频（*.wav/*.ogg/*.mp3）。
    目录缺失/无权限时不抛异常，返回能拿到的部分。
    """
    out = []
    for name in PRESET_ORDER:
        p = preset_path(name)
        if os.path.exists(p):
            out.append((PRESET_LABELS.get(name, name), p))
    # 内置目录里多出来的 wav（例如用户自己放进去的）
    try:
        extra = [f for f in sorted(os.listdir(SOUND_DIR))
                 if f.lower().endswith(".wav") and f not in PRESET_ORDER]
        for f in extra:
            out.append((os.path.splitext(f)[0], os.path.join(SOUND_DIR, f)))
    except Exception:
        pass
    # 用户目录（~/.config/ppt_timer/sounds）：用户自备的音频都放这里，
    # 也是「打开提示音所在文件夹…」打开的那个（程序自带的目录装好后是只读的）
    user_dir = user_sounds_dir()
    try:
        for f in sorted(os.listdir(user_dir)):
            if f.lower().endswith((".wav", ".ogg", ".mp3", ".flac")):
                out.append((f"{os.path.splitext(f)[0]}（我的）",
                            os.path.join(user_dir, f)))
    except Exception:
        pass
    return out


def preset_name_of(path):
    """把配置里存的路径换回预设文件名；不在预设目录里则返回 None。"""
    if not path:
        return None
    try:
        d = os.path.dirname(os.path.abspath(path))
        if os.path.abspath(d) == os.path.abspath(SOUND_DIR):
            return os.path.basename(path)
    except Exception:
        pass
    return None


def _make_wav(path, freq, dur, vol):
    sr = 44100
    n = int(sr * dur)
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            t = i / sr
            env = vol * (1.0 - i / n)          # 简单衰减包络
            v = int(32767 * env * math.sin(2 * math.pi * freq * t))
            frames += struct.pack("<h", v)
        w.writeframes(frames)


def _ensure_beep(kind):
    if kind in _BEEP_CACHE and os.path.exists(_BEEP_CACHE[kind]):
        return _BEEP_CACHE[kind]
    freq = 880.0 if kind == "warn" else 520.0
    dur = 0.18 if kind == "warn" else 0.32
    path = os.path.join(tempfile.gettempdir(), f"ppt_timer_beep_{kind}.wav")
    _make_wav(path, freq, dur, 0.6)
    _BEEP_CACHE[kind] = path
    return path


def _qt_play(path):
    """用 Qt 音频播放，返回播放句柄（QSoundEffect）；不可用返回 None。

    必须把句柄交回调用方保管：Qt 只保存裸指针，被 GC 回收播放会被打断，
    而且没有句柄就没法 stop（这正是"多个声音同时响"的老毛病根源）。
    """
    if QSoundEffect is None or QUrl is None:
        return None
    try:
        fx = QSoundEffect()
        fx.setSource(QUrl.fromLocalFile(path))
        fx.setVolume(_volume / 100.0)      # 现读全局音量（见 set_volume）
        fx.play()
        return fx
    except Exception:
        return None


def _paplay_usable():
    """paplay 现在**能不能真的出声**（pulseaudio / pipewire-pulse 在不在）。

    为什么要探测：`which("paplay")` 只说明"装了这个命令"，不代表音频服务可用
    （例如没有桌面会话的 ssh 环境）。那种情况下 paplay 会立刻失败退出，
    结果反而是"提示音彻底没声了"—— 而 aplay 是直连 ALSA，可能还能出声。
    所以只在**确认 pulse 在**时才把 paplay 排到前面（它的 `--volume=` 是本程序
    唯一能真正调音量的路径，见 _sys_play）。

    刻意**不做缓存**：音频服务可能是本程序启动之后才起来的，两次 stat 而已，
    每次播放现问一次最准。

    ⚠️⚠️ 判断用 `os.path.exists`，**不能**用 `os.path.isfile`：
    pulse 的那个 `native` 是 **unix socket**（`ls -l` 显示 `srw-rw-rw-`），
    `isfile()` 对 socket 一律返回 False —— 实测踩过：探测说"pulse 不在"，
    于是播放退回 aplay（没有音量参数），用户拖滑杆等于没用。
    """
    try:
        if os.environ.get("PULSE_SERVER"):
            return True
        cands = []
        rt = os.environ.get("XDG_RUNTIME_DIR")
        if rt:
            cands.append(os.path.join(rt, "pulse", "native"))
        try:                                    # XDG_RUNTIME_DIR 没设时（cron/ssh）的通用路径
            cands.append("/run/user/%d/pulse/native" % os.getuid())
        except Exception:
            pass
        cands += ["/run/pulse/native", "/var/run/pulse/native"]
        for p in cands:
            if os.path.exists(p):
                return True
    except Exception:
        pass
    return False


def _sys_play(path):
    """回退：用系统播放器播放（**非阻塞**），返回 Popen 句柄；不可用返回 None。

    注意不要用 subprocess.run 等待子进程：本函数在 Qt 主线程的预警回调里执行，
    等待最多 2 秒会把计时界面冻住（PPT 演示中很不应该）。
    这里先找可用的播放器（which），再 Popen 后立即返回；start_new_session 让
    播放进程独立于本程序，退出/关闭窗口也不会把提示音掐断
    （但 stop() 仍可按句柄主动终止它）。

    ⚠️ 候选顺序**优先挑"能调音量"的播放器**（v1.14.0 起，原来是 aplay 优先）：
    实测本程序在 UOS 上**没有** PyQt5.QtMultimedia（Qt 音频那条路根本用不上），
    提示音实际就是靠这里播的 —— 而 `aplay` **不支持**任何软件音量参数，
    `paplay` 有 `--volume=`。所以在 pulse 服务确认可用时（见 _paplay_usable）
    把 paplay 排前面：用户调的音量就是真的音量。
    pulse 不可用 / 没装 paplay 时仍按 aplay 优先，保证"至少还有声音"。

    ⚠️⚠️ **音量为 0 时必须跳过"没有音量参数"的播放器**（v1.14.1 修）：
    设置面板上写着"拖到 0 = 静音"，但 aplay 根本没有音量选项 —— 音量 0 时
    照样出声，用户会发现"拖到 0 还有声音"，直接与我们承诺的行为相反。
    所以音量 <= 0 且该播放器拼不出音量参数时，**直接换下一个**；
    换不到（例如只有 aplay 的环境）就返回 None —— 结果就是真的不出声，
    与滑杆的语义一致，而不是"看运气"。
    """
    if _paplay_usable():
        players = ("paplay", "aplay", "play")
    else:
        players = ("aplay", "paplay", "play")
    for player in players:
        exe = shutil.which(player)
        if not exe:
            continue
        vol_args = _volume_args(player)
        if _volume <= 0 and not vol_args:
            continue        # 静音 + 该播放器调不了音量 -> 跳过，否则它会照常出声
        try:
            return subprocess.Popen([exe] + vol_args + [path],
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    start_new_session=True)
        except Exception:
            continue
    return None


class SoundPlayer:
    """**单路播放器**：任何时刻最多只有一个提示音在响（用户要求，v1.6.0）。

    旧实现每次播放都新建一个播放器且不留停止句柄，于是"选了一个长提示音、
    听了一点又去点试听/换下一个"就会几个声音同时响（16 秒的结束音最明显），
    点「保存」后也还在响。现在统一走这里：**播新的先停旧的**，stop() 可随时打断。

    qt_play / sys_play 可注入（单测里塞假播放器，验证"只留一个"的语义）。
    """

    def __init__(self, qt_play=_qt_play, sys_play=_sys_play):
        self._qt_play = qt_play
        self._sys_play = sys_play
        self._fx = None      # 当前播放中的 QSoundEffect（Qt 路径）
        self._proc = None    # 当前播放中的外部播放器进程（回退路径）

    # ---- 停止（幂等；没在播就什么都不做）----
    def stop(self):
        fx, self._fx = self._fx, None
        if fx is not None:
            try:
                fx.stop()
            except Exception:
                pass
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.2)      # 给播放器一点收尾时间（不长时间阻塞 UI）
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    # ---- 播放（总是独占：先停旧的，再播新的）----
    def play(self, path):
        """播放一个音频文件；成功（找到了能用的播放器）返回 True。

        文件不存在/路径为空直接返回 False，**且不会打断正在播放的声音**。

        ⚠️ 判"是不是文件"用 `os.path.isfile`，**不能用 `os.path.exists`**：
        后者对**目录**也返回 True —— 配置里把提示音地址写成一个目录（或
        复制路径时只复制到文件夹那一层）时，会把目录塞给 aplay/paplay，
        结果是"返回成功但一声不响"，而调用方还以为播上了。
        """
        if not path or not os.path.isfile(path):
            return False
        self.stop()
        fx = self._qt_play(path)
        if fx is not None:
            self._fx = fx
            return True
        proc = self._sys_play(path)
        if proc is not None:
            self._proc = proc
            return True
        return False

    def current_effect(self):
        """当前正在响的 QSoundEffect 句柄（没有则 None）。

        给 `set_volume` 用：拖音量滑杆时能对**正在响的那一声**实时改音量
        （Qt 路径可以，回退路径的进程参数改不了 —— 见 set_volume 的说明）。
        """
        return self._fx

    def is_playing(self):
        """当前是否还有声音在响（用于把"试听"按钮显示成"停止"）。"""
        if self._fx is not None:
            try:
                return bool(self._fx.isPlaying())
            except Exception:
                return False
        if self._proc is not None:
            try:
                return self._proc.poll() is None
            except Exception:
                return False
        return False


# 全局唯一播放器：设置面板的试听、运行时的预警/超时提示音都走它，
# 因此"运行时提示音"和"试听"也不会叠在一起。
PLAYER = SoundPlayer()


def stop_sound():
    """停止所有正在播放的提示音（配置面板「保存 / 取消 / 关闭」时调用）。"""
    try:
        PLAYER.stop()
    except Exception:
        pass


def is_playing():
    """当前是否有提示音在播放。"""
    try:
        return PLAYER.is_playing()
    except Exception:
        return False


def play_file(path):
    """播放一个音频文件（会先停掉正在播放的）。成功返回 True。"""
    try:
        return PLAYER.play(path)
    except Exception:
        return False


def play_beep(kind="warn", file=None):
    """播放提示音（同一时刻只响一个）。成功播放返回 True（失败返回 False）。

    ⚠️ 必须**返回**结果，别只是"播了就算"：设置面板的「试听」按钮靠这个值决定
    要不要把按钮切成「停止」（见 settings_dialog._audition）。返回 None 时那边
    判 `if not ok` 会当成"没播起来"，于是选了「内置蜂鸣」点试听永远不显示「停止」，
    再点一次是重播而不是停止 —— 与"再点同一个按钮 = 停止"的约定不符。

    kind: 'warn' / 'overtime'（决定内置蜂鸣的音色，以及回退逻辑）。
    file: 音频文件路径（内置预设或用户自定义）；非空且存在则优先播放，
          失败再回退内置蜂鸣（保证任何情况下都有声音）。
    """
    try:
        if file and play_file(file):
            return True
        return bool(play_file(_ensure_beep(kind)))
    except Exception:
        return False
