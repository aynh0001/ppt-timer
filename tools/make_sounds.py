"""生成内置提示音（WAV）到 ppt_timer/sounds/。

为什么自己合成而不是带 mp3：
  - 不引入任何音频依赖（纯标准库 wave + math + struct），纯 Python 就能生成；
  - 文件体积极小（每个几十 KB），随代码一起走，不怕丢；
  - 中文字体/路径/编码问题与音色无关，避免版权与来源问题。

用法（在本项目根目录执行即可）：
    python3 tools/make_sounds.py            # 生成/覆盖全部预设
    python3 tools/make_sounds.py --list     # 只列出会生成哪些文件
    python3 tools/make_sounds.py ding bell  # 只生成指定名字

生成后可在「设置… → 预警/超时提示音」下拉里直接选到。
音色设计原则：短提示音均 < 1.5 秒、不刺耳、彼此容易分辨，
预警音偏"提醒"、超时音偏"催促"，便于老师不用看屏幕也能听出状态；
另外有一条 16 秒的温和「结束音」（ending.wav），用于"讲完了"这种不需要催促的场合。
"""
import math
import os
import struct
import sys
import wave

SR = 44100          # 采样率
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(os.path.dirname(HERE), "ppt_timer", "sounds")


def _tone(dur, freq, amp=0.6, tau=None, attack=0.006, harmonics=((1.0, 1.0),)):
    """合成一个音：基频 freq + 谐波列表，指数衰减包络 + 淡入（防爆音）。

    harmonics: ((倍频, 相对幅度), ...)，例如 ((1,1),(2,0.3)) 表示带一点八度泛音。
    """
    if tau is None:
        tau = dur / 3.0
    n = max(1, int(SR * dur))
    out = []
    for i in range(n):
        t = i / SR
        # 淡入（消除起始"啪"声，也不至于发闷）
        a = min(1.0, t / attack) if attack > 0 else 1.0
        env = a * math.exp(-t / tau)
        s = 0.0
        for mult, hamp in harmonics:
            s += hamp * math.sin(2.0 * math.pi * freq * mult * t)
        out.append(amp * env * s)
    return out


def _silence(dur):
    return [0.0] * max(1, int(SR * dur))


def _mix(*tracks):
    """把多段音频按时间轴叠加（短的先结束，长的继续），返回单条列表。"""
    n = max(len(t) for t in tracks)
    out = [0.0] * n
    for tr in tracks:
        for i, v in enumerate(tr):
            out[i] += v
    return out


def _seq(*parts):
    out = []
    for p in parts:
        out.extend(p)
    return out


def _write(name, samples, peak=0.85, fade_out=None):
    """归一化 + 首尾淡出后写 WAV（16bit 单声道）。

    fade_out: 末尾淡出时长（秒）。默认（None）只做 5ms 线性淡出，用来消除截断"咔"声，
    这也是历次版本的既有行为（保持这 8 个短提示音的字节不变）；
    长音（如 16 秒结束音）显式传一个较大的值（如 4.0），
    并改用余弦曲线淡出（两端变化慢、中间快），收尾更自然，不会被"剪断"。
    """
    m = max((abs(v) for v in samples), default=0.0)
    if m > 0:
        k = peak / m
        samples = [v * k for v in samples]
    # 末尾淡出
    if fade_out is None:
        fade = min(len(samples), max(1, int(SR * 0.005)))
        for i in range(fade):
            samples[len(samples) - fade + i] *= (1.0 - i / float(fade))
    else:
        fade = min(len(samples), max(1, int(SR * float(fade_out))))
        if fade > 1:
            for i in range(fade):
                x = i / float(fade)
                samples[len(samples) - fade + i] *= 0.5 * (1.0 + math.cos(math.pi * x))
    frames = bytearray()
    for v in samples:
        iv = int(max(-32767, min(32767, v * 32767)))
        frames += struct.pack("<h", iv)
    path = os.path.join(OUT_DIR, name)
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(frames)
    return path


# ---- 各预设音色 ------------------------------------------------------------

def s_ding():
    """清脆「叮」：单响，明亮，最中性。"""
    return _tone(0.55, 1318.5, amp=0.7, tau=0.16,
                 harmonics=((1.0, 1.0), (2.0, 0.25), (3.0, 0.08)))


def s_double_ding():
    """「叮咚」双响：两个音高，像门铃，适合做预警。"""
    a = _tone(0.30, 1046.5, amp=0.65, tau=0.14, harmonics=((1.0, 1.0), (2.0, 0.2)))
    b = _tone(0.42, 1318.5, amp=0.65, tau=0.18, harmonics=((1.0, 1.0), (2.0, 0.2)))
    return _seq(a, b)


def s_bell():
    """钟声：低基频 + 多个非整数谐波，余韵长，浑厚。"""
    return _tone(1.35, 659.3, amp=0.6, tau=0.55, attack=0.004,
                 harmonics=((1.0, 1.0), (2.0, 0.5), (2.76, 0.28),
                            (4.07, 0.18), (5.43, 0.1)))


def s_chime():
    """风铃三音：上行三音，清亮不吵。"""
    f = (1046.5, 1318.5, 1568.0)
    return _seq(*[_tone(0.26, x, amp=0.5, tau=0.12) for x in f])


def s_beep():
    """短蜂鸣：方波味（奇次谐波），最"电子"的一声。"""
    return _tone(0.16, 880.0, amp=0.5, tau=0.09, attack=0.003,
                 harmonics=((1.0, 1.0), (3.0, 0.33), (5.0, 0.2)))


def s_beep_low():
    """低音蜂鸣：沉稳，不打扰他人，适合安静场合。"""
    return _tone(0.42, 440.0, amp=0.6, tau=0.22, attack=0.01,
                 harmonics=((1.0, 1.0), (2.0, 0.35)))


def s_triple_beep():
    """三连急促：三声短促蜂鸣，提示感强。"""
    one = _tone(0.10, 1000.0, amp=0.5, tau=0.06, attack=0.003,
                harmonics=((1.0, 1.0), (2.0, 0.2)))
    gap = _silence(0.09)
    return _seq(one, gap, one, gap, one)


def s_alert():
    """警报（超时）：高低交替 + 颤音，明显"催"，用于超时。"""
    parts = []
    for _ in range(2):
        hi = _tone(0.22, 988.0, amp=0.55, tau=0.16, attack=0.004,
                   harmonics=((1.0, 1.0), (2.0, 0.3)))
        lo = _tone(0.22, 740.0, amp=0.55, tau=0.16, attack=0.004,
                   harmonics=((1.0, 1.0), (2.0, 0.3)))
        parts.extend([hi, lo])
    return _seq(*parts)


def s_ending():
    """结束音（16 秒，温和）：像风铃/音乐盒的柔和三音 + 低音铺底，末尾缓缓淡出。

    这条是"讲完了 / 时间到"的长音，所以刻意做得温和，不催促、不刺耳：
      - 淡入 60ms：起音不能有"啪"的一声；
      - 衰减时间常数很大（tau 3.8~4.6 秒），余韵很长，音与音之间自然叠成一片；
      - 谐波只留八度（2x），去掉 2.76x / 4x 这类金属泛音，避免钟声发尖；
      - C5 → E5 → G5 上行，最后落到低八度 C4 铺底，收尾温暖（大三和弦）；
      - 整体峰值压到 0.55（其它提示音是 0.85），听着更轻（见 WRITE_OPTS）；
      - 末尾 4 秒余弦淡出，结尾不会被"剪断"。
    """
    total = 16.0

    def note(freq, at, amp, tau):
        return _silence(at) + _tone(total - at, freq, amp=amp, tau=tau,
                                    attack=0.06,
                                    harmonics=((1.0, 1.0), (2.0, 0.25)))

    return _mix(
        note(523.25, 0.0, 0.55, 4.2),     # C5
        note(659.25, 2.6, 0.45, 4.0),     # E5
        note(783.99, 5.2, 0.40, 3.8),     # G5
        note(261.63, 7.8, 0.34, 4.6),     # C4：低音铺底，收尾更温暖
    )


PRESETS = {
    "ding.wav": s_ding,
    "double_ding.wav": s_double_ding,
    "bell.wav": s_bell,
    "chime.wav": s_chime,
    "beep.wav": s_beep,
    "beep_low.wav": s_beep_low,
    "triple_beep.wav": s_triple_beep,
    "alert.wav": s_alert,
    "ending.wav": s_ending,
}

# 个别预设需要覆盖写出参数（默认 peak=0.85、末尾 5ms 淡出）
WRITE_OPTS = {
    # 结束音：整体更轻（0.55）、末尾 4 秒缓慢淡出，收得自然
    "ending.wav": {"peak": 0.55, "fade_out": 4.0},
}


def main(argv):
    args = list(argv)
    out = None
    if "--out" in args:
        i = args.index("--out")
        if i + 1 >= len(args):
            print("--out 后面要跟输出目录")
            return 2
        out = args[i + 1]
        del args[i:i + 2]
    names = [a for a in args if not a.startswith("-")]
    if "--list" in args:
        for k in PRESETS:
            print(k)
        return 0
    if out:
        global OUT_DIR
        OUT_DIR = os.path.abspath(out)
    # 名字可不带扩展名（"ding" 与 "ding.wav" 都行）
    wanted = []
    for n in names:
        if n not in PRESETS and (n + ".wav") in PRESETS:
            n = n + ".wav"
        wanted.append(n)
    names = wanted
    if not os.path.isdir(OUT_DIR):
        os.makedirs(OUT_DIR)
    targets = names or list(PRESETS)
    unknown = [n for n in targets if n not in PRESETS]
    if unknown:
        print("未知的提示音名：%s\n可选：%s" % (", ".join(unknown), ", ".join(PRESETS)))
        return 2
    for n in targets:
        p = _write(n, PRESETS[n](), **WRITE_OPTS.get(n, {}))
        print("生成 %-16s %6.1f KB" % (n, os.path.getsize(p) / 1024.0))
    print("输出目录：%s" % OUT_DIR)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
