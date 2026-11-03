"""M2 模块单测：配置持久化 + WPS 监视器容错（无需 Qt / 无需 X 显示）。"""
import os
import sys
import json
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ppt_timer.config import Config
from ppt_timer.wps_monitor import WpsMonitor


def test_config_defaults_and_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "config.json"
        c = Config(path)
        assert c.get("mode") == "countdown"
        assert c.get("autostart_wps") is True
        # 写入并重新加载
        c.set("target_ms", 600000)
        c.set("font_size", 60)
        c2 = Config(path)
        assert c2.get("target_ms") == 600000
        assert c2.get("font_size") == 60
        # 文件确实写出
        assert path.exists()
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["target_ms"] == 600000


def test_config_sessions_capped():
    with tempfile.TemporaryDirectory() as d:
        c = Config(Path(d) / "c.json")
        for i in range(60):
            c.add_session(10, i * 1000, False)
        sessions = c.get("sessions")
        assert len(sessions) == 50, "分场次记录应只保留最近 50 条"
        # 最近的在末尾
        assert sessions[-1]["elapsed_ms"] == 59 * 1000


def test_monitor_instantiates_safely():
    # 沙箱无 X 显示 / 可能无 python3-xlib：必须不崩溃，available 为 bool
    mon = WpsMonitor()
    assert isinstance(mon.available, bool)
    # 无显示时判定永远为 False（不抛异常）
    assert mon.is_wps_fullscreen() is False


if __name__ == "__main__":
    test_config_defaults_and_roundtrip()
    test_config_sessions_capped()
    test_monitor_instantiates_safely()
    print("M2 单测全部通过 ✅")
