# -*- coding: utf-8 -*-
"""adb 封装。

所有对手机的操作都从这里走，其它模块不要直接拼 adb 命令。
"""
import subprocess, os, re, time, random

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADB = os.path.join(ROOT, "adb.exe")
if not os.path.exists(ADB):
    ADB = "adb"

SHOT_DIR = os.path.join(ROOT, "_auto", "shots")
os.makedirs(SHOT_DIR, exist_ok=True)

_SCREEN_SIZE = None


def sh(cmd, timeout=45):
    """执行 adb shell 命令。"""
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def _out(cmd, timeout=45):
    r = sh(cmd, timeout=timeout)
    return (r.stdout or "") + (r.stderr or "")


def tap(x, y, jitter=4):
    """点击。默认带 ±4px 随机偏移（避免每次点正中心）。"""
    jx = random.randint(-jitter, jitter) if jitter else 0
    jy = random.randint(-jitter, jitter) if jitter else 0
    sh("input tap %d %d" % (int(x) + jx, int(y) + jy))


def swipe(x1, y1, x2, y2, dur=350):
    sh("input swipe %d %d %d %d %d" % (int(x1), int(y1), int(x2), int(y2), int(dur)))


def screen_size():
    """设备分辨率 (w, h)，缓存结果。"""
    global _SCREEN_SIZE
    if _SCREEN_SIZE is None:
        m = re.search(r"(\d+)\s*x\s*(\d+)", _out("wm size"))
        _SCREEN_SIZE = (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)
    return _SCREEN_SIZE


def screenshot(name="cur"):
    """截屏并拉到本地，返回本地 png 路径（失败返回 None）。"""
    remote = "/sdcard/_shot.png"
    local = os.path.join(SHOT_DIR, "%s.png" % name)
    sh("screencap -p %s" % remote)
    subprocess.run([ADB, "pull", remote, local], capture_output=True, timeout=30)
    sh("rm -f %s" % remote)
    return local if os.path.exists(local) else None


def current_window():
    """当前真实窗口 (pkg, activity)。

    用 mCurrentFocus 而不是 topResumedActivity：
    广告/第三方页面经常 topResumedActivity 还是旧值（如 StubSingleTaskActivity1）。
    """
    out = _out("dumpsys window | grep -m1 mCurrentFocus")
    m = re.search(r"([\w.]+)/([\w.$]+)", out)
    return (m.group(1), m.group(2)) if m else ("?", "")


def foreground_pkg():
    return current_window()[0]


def keyevent(key):
    sh("input keyevent %s" % key)


def home():
    keyevent("KEYCODE_HOME")


def back():
    keyevent("KEYCODE_BACK")


def launch(pkg):
    """通过 monkey 启动 App 的 Launcher。"""
    sh("monkey -p %s -c android.intent.category.LAUNCHER 1" % pkg)
    time.sleep(3)
