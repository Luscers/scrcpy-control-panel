# -*- coding: utf-8 -*-
"""
scrcpy 控制面板
----------------
图形界面启动 scrcpy，支持设置各种参数，并实时调整窗口透明度。

依赖同在仓库内的 scrcpy.exe 与 adb.exe；找不到时回退到系统 PATH。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from pathlib import Path
from tkinter import ttk, messagebox, font as tkfont

try:
    import pystray
    from PIL import Image, ImageDraw, ImageTk
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False
    # 没有 Pillow 时自绘控件会失效，退回普通 ttk 外观
    try:
        from PIL import ImageTk
    except Exception:
        ImageTk = None

# ============================================================ 配置
def _app_dir() -> Path:
    """程序所在目录。打包成 exe 后是 exe 的位置，直接跑脚本时是脚本所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _resolve_tool(name: str, extra_dirs: list[Path]) -> Path:
    """先在本目录及给定目录找，再退到 PATH；都没有就返回本目录下的候选路径。"""
    for d in [SCRCPY_DIR, *extra_dirs]:
        candidate = d / name
        if candidate.exists():
            return candidate
    found = shutil.which(name)
    if found:
        return Path(found)
    return SCRCPY_DIR / name


SCRCPY_DIR = _app_dir()
# exe 可能直接放在仓库根目录，也可能在 dist\ 里；两种布局都找得到
SCRCPY_EXE = _resolve_tool("scrcpy.exe", [SCRCPY_DIR, SCRCPY_DIR.parent])
# adb 可能放在仓库根目录，也可能放在旁边的 platform-tools 目录
ADB_EXE = _resolve_tool("adb.exe", [
    SCRCPY_DIR,
    SCRCPY_DIR.parent / "platform-tools",
    SCRCPY_DIR / "platform-tools",
])


def _config_path() -> Path:
    """配置文件沿用已有那份，避免 exe 放在 dist 子目录时把设置读丢。"""
    for d in (SCRCPY_DIR, SCRCPY_DIR.parent):
        candidate = d / "panel-config.json"
        if candidate.exists():
            return candidate
    return SCRCPY_DIR / "panel-config.json"


CONFIG_FILE = _config_path()


def _project_dir() -> Path:
    """脚本（quark_farm.py / click_seq.py）和序列文件所在目录。

    打包成 exe 后 SCRCPY_DIR 是 dist\\ 目录，但 .py 脚本和
    click_sequences.json 都在上一级。所以要单独找：从 exe 所在目录
    向上逐级找，看哪一级有 quark_farm.py / click_sequences.json。
    """
    candidates = [SCRCPY_DIR, SCRCPY_DIR.parent]
    for d in candidates:
        if (d / "quark_farm.py").exists() or (d / "click_seq.py").exists():
            return d
    # 都找不到就退回 SCRCPY_DIR 的上一级（打包布局）
    return SCRCPY_DIR.parent if getattr(sys, "frozen", False) else SCRCPY_DIR


PROJECT_DIR = _project_dir()


def _python_exe() -> str:
    """跑脚本用的 Python。

    打包成 exe 后 sys.executable 是 exe 自己，不能拿来跑 .py。
    这时退到仓库内的 build-env，或用系统 python。
    """
    if not getattr(sys, "frozen", False):
        return sys.executable
    for cand in (PROJECT_DIR / "build-env" / "Scripts" / "python.exe",
                 PROJECT_DIR / "build-env" / "Scripts" / "pythonw.exe"):
        if cand.exists():
            return str(cand)
    found = shutil.which("python")
    return found or "python"

# 打包成 GUI 程序后没有控制台，但子进程默认仍会分配一个，
# 于是每次 adb 调用都会闪一个黑框。统一从这里加隐藏标记。
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def run_hidden(args, **kwargs):
    """跑一个不弹窗的子进程，等价于 subprocess.run 加上隐藏标记。"""
    kwargs.setdefault("creationflags", _NO_WINDOW)
    return subprocess.run(args, **kwargs)


# ============================================================ 单实例
# 两个面板同时跑时，各自都有一个常驻滑动线程，界面上却看不出对方在滑。
# 用一个命名互斥体把「同一目录只允许一个实例」钉死，再用一个命名事件
# 让后来者把已有窗口叫到前台（而不是新开一个）。
_INSTANCE_KEY = hashlib.sha1(str(SCRCPY_DIR).lower().encode("utf-8")).hexdigest()[:12]
_MUTEX_NAME = f"Local\\scrcpy_panel_{_INSTANCE_KEY}"
_SHOW_EVENT_NAME = f"Local\\scrcpy_panel_show_{_INSTANCE_KEY}"

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
SYNCHRONIZE = 0x00100000

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateMutexW.restype = wintypes.HANDLE
_kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL,
                                   wintypes.LPCWSTR]
_kernel32.CreateEventW.restype = wintypes.HANDLE
_kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.OpenEventW.restype = wintypes.HANDLE
_kernel32.SetEvent.argtypes = [wintypes.HANDLE]
_kernel32.SetEvent.restype = wintypes.BOOL
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

# 句柄必须存成全局，否则被 GC 时互斥体/事件会被提前释放
_handles = {"mutex": None, "event": None}
_show_watch_quit = threading.Event()   # 置位即让 show-watcher 线程退出


def become_primary_instance():
    """返回 True 表示本进程是唯一实例；False 表示已有实例在跑且已被叫醒。"""
    try:
        _kernel32.SetLastError(0)
        mutex = _kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        already = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
        if not mutex:
            return True                     # 拿不到就放行，单实例只是保险
        _handles["mutex"] = mutex
        if not already:
            _handles["event"] = _kernel32.CreateEventW(None, False, False, _SHOW_EVENT_NAME)
            return True

        # 已有实例：叫它把窗口弹出来，然后本进程立刻退出。
        # 首实例可能还没建好事件，所以短暂重试。
        deadline = time.time() + 2.0
        while time.time() < deadline:
            ev = _kernel32.OpenEventW(EVENT_MODIFY_STATE, False, _SHOW_EVENT_NAME)
            if ev:
                _kernel32.SetEvent(ev)
                _kernel32.CloseHandle(ev)
                return False
            time.sleep(0.1)
        return False
    except Exception:
        return True


def start_show_watcher(on_show):
    """首实例里起一个守护线程，等后来者的 SetEvent，然后回调 on_show。"""
    event = _handles.get("event")
    if not event:
        return

    def loop():
        while not _show_watch_quit.is_set():
            if _kernel32.WaitForSingleObject(event, 500) == 0:   # WAIT_OBJECT_0
                try:
                    on_show()
                except Exception:
                    pass

    threading.Thread(target=loop, daemon=True).start()

DEFAULT_CONFIG = {
    "max_size": 1024,
    "max_fps": 30,
    "bit_rate": 8,
    "window_title": "MikuPhone",
    "opacity": 85,
    "always_on_top": False,
    "borderless": False,
    "turn_screen_off": False,
    "stay_awake": False,
    "no_audio": True,
    "no_control": False,
    "show_touches": False,
    "window_x": "",
    "window_y": "",
    "minimize_to_tray": True,
    "auto_restart": True,
    # 参数区 / 日志区的上下分割位置（像素），拖动后会记住
    "split_pos": None,
    "swipe_direction": "up",
    "swipe_percent": 60,
    "swipe_interval": 30,
    "swipe_jitter_ms": 0,
    "swipe_pos_jitter": 0,
    "swipe_gesture_ms": 300,
    "swipe_gesture_jitter_ms": 0,
    "swipe_count": "",
    "swipe_minutes": "",
    # 固定滑动区域：归一化矩形，None = 不限制（全屏）
    "swipe_region": None,
    # 是否在投屏窗口上叠加显示区域边框
    "region_overlay": True,
}


def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return {**DEFAULT_CONFIG, **json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))}
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(c: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(c, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ============================================================ Win32 透明度
# 区域叠加层用的窗口样式：点击穿透，不抢焦点，始终置顶
TRANSPARENT_KEY = "#ff00ff"
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_LAYERED = 0x80000


class WinOpacity:
    GWL_EXSTYLE = -20
    WS_EX_LAYERED = 0x80000
    LWA_ALPHA = 0x2

    @staticmethod

    def _user32():
        return ctypes.windll.user32

    @classmethod

    def set_opacity(cls, hwnd: int, percent: int) -> bool:
        try:
            u = cls._user32()
            ex = u.GetWindowLongW(hwnd, cls.GWL_EXSTYLE)
            u.SetWindowLongW(hwnd, cls.GWL_EXSTYLE, ex | cls.WS_EX_LAYERED)
            alpha = int(percent * 255 / 100)
            return bool(u.SetLayeredWindowAttributes(hwnd, 0, alpha, cls.LWA_ALPHA))
        except Exception:
            return False

    @staticmethod

    def find_window(title_keyword: str) -> int:
        """按标题找窗口句柄"""
        result = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            if not ctypes.windll.user32.IsWindowVisible(hwnd):
                return True
            n = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, buf, n + 1)
            if title_keyword.lower() in buf.value.lower():
                result.append(int(hwnd))
            return True

        ctypes.windll.user32.EnumWindows(cb, 0)
        return result[0] if result else 0

    @staticmethod

    def find_window_by_pid(pid: int) -> int:
        """按进程 ID 找它的顶层可见窗口。

        透明度不能再靠标题找窗口：用户改了「窗口标题」就找不到了。
        scrcpy 主窗口属于我们启动的那个进程，按 pid 匹配稳得多。
        同一个程序可能有多个窗口（如控制台），取面积最大的那个。
        """
        if not pid:
            return 0
        best = {"hwnd": 0, "area": 0}

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            owner = wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value != pid:
                return True
            if not ctypes.windll.user32.IsWindowVisible(hwnd):
                return True
            r = wintypes.RECT()
            if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
                return True
            area = (r.right - r.left) * (r.bottom - r.top)
            if area > best["area"]:
                best["hwnd"], best["area"] = int(hwnd), area
            return True

        try:
            ctypes.windll.user32.EnumWindows(cb, 0)
        except Exception:
            return 0
        return best["hwnd"]

    @classmethod

    def is_window(cls, hwnd: int) -> bool:
        """句柄是否还是一个有效的窗口。"""
        try:
            return bool(hwnd) and bool(ctypes.windll.user32.IsWindow(hwnd))
        except Exception:
            return False


# ============================================================ 苹果风 UI 组件
# tkinter 的 ttk 没有圆角，也不接受自定义配色到 macOS 那种程度。
# 这里用 Canvas + Pillow 自绘一套控件，外观对齐 macOS 浅色系。
# 每个自绘控件都兼容标准 tk 控件接口（config / cget / get / set），
# 这样 _sync_ui_state 那套状态机不用为它们改代码。
UI_BG = "#f2f2f7"        # 窗口底（systemGroupedBackground）
UI_CARD = "#ffffff"      # 卡片
UI_BORDER = "#e5e5ea"    # 描边 / 分隔线
UI_FG = "#1c1c1e"        # 主文字
UI_FG2 = "#8e8e93"       # 次要文字
UI_BLUE = "#007aff"      # systemBlue
UI_GREEN = "#34c759"     # systemGreen
UI_RED = "#ff3b30"       # systemRed
UI_REDBG = "#ffebea"
UI_FILL = "#f2f2f7"      # 输入框填充
UI_TRACK_OFF = "#e9e9eb"
UI_FONT = "Microsoft YaHei UI"

# 各类型按钮的 (底色, 文字色, 悬停底色, 禁用底色, 禁用文字色)
_BTN_KINDS = {
    "primary": (UI_BLUE, "#ffffff", "#0a84ff", "#b8d8ff", "#ffffff"),
    "secondary": (UI_FILL, UI_FG, "#e8e8ed", "#f7f7fa", "#c7c7cc"),
    "danger": (UI_REDBG, UI_RED, "#ffe0df", "#fff5f5", "#ffc9c7"),
}


def _round_img(w, h, radius, fill, outline=None, width=1, scale=3):
    """圆角矩形图片。3 倍分辨率绘制再缩小，边缘更平滑。"""
    W, H = max(1, w * scale), max(1, h * scale)
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, W - 1, H - 1], radius=radius * scale,
                        fill=fill, outline=outline, width=width * scale)
    return img.resize((w, h), Image.LANCZOS)


class UICard(tk.Canvas):
    """圆角卡片：Canvas 画底，内部 Frame 用来放控件。

    Canvas 的高度不会随内容自动增长，所以要监听内容尺寸手动调高。
    """

    def __init__(self, master, title=None, radius=10, pad=14, stretch=False, **kw):
        super().__init__(master, bg=UI_BG, highlightthickness=0, bd=0, **kw)
        self.radius = radius
        self.pad = pad
        self._title = title
        self._bg_img = None
        self._frozen = False
        # stretch=True 时内嵌 body 跟随画布高度，供需要撑满的卡片（日志）使用
        self._stretch = stretch

        self.body = tk.Frame(self, bg=UI_CARD)
        self._win = self.create_window(pad, 0, anchor="nw", window=self.body)
        self.body.bind("<Configure>", self._on_body)
        self.bind("<Configure>", self._redraw)
        self._redraw()

    def _on_body(self, _e=None):
        if self._frozen:
            return
        need = self.body.winfo_reqheight() + 12 + (22 if self._title else 0) + 12
        if abs(self.winfo_height() - need) > 2:
            self.configure(height=need)
            self._redraw()

    def _redraw(self, _e=None):
        w = self.winfo_width()
        h = self.winfo_height()
        if w < 10 or h < 10:
            w = self.winfo_reqwidth()
            h = self.winfo_reqheight()
        if w < 10 or h < 10:
            return
        self.delete("deco")
        self._bg_img = ImageTk.PhotoImage(_round_img(w, h, self.radius, UI_CARD,
                                                    UI_BORDER, 1))
        self.create_image(0, 0, anchor="nw", image=self._bg_img, tags="deco")
        self.tag_lower("deco")

        y = 12
        if self._title:
            self.create_text(self.pad, y, anchor="nw", text=self._title.upper(),
                             fill=UI_FG2, font=(UI_FONT, 8), tags="deco")
            y += 22
        self.coords(self._win, self.pad, y)
        self.itemconfigure(self._win, width=max(10, w - self.pad * 2))
        if self._stretch:
            # 关键：不设高度的话，内部 Text/Frame 只会保持自身请求高度，
            # 拖动分割条只改画布大小，内容不会跟着变
            self.itemconfigure(self._win, height=max(10, h - y - 12))


class UIButton(tk.Canvas):
    """圆角按钮。支持 config(state="normal"/"disabled") 与 command。"""

    def __init__(self, master, text="", kind="secondary", width=None,
                 cmd=None, bg=UI_CARD, height=32, **kw):
        super().__init__(master, bg=bg, highlightthickness=0, bd=0,
                         height=height, **kw)
        f = tkfont.Font(family=UI_FONT, size=9,
                        weight="bold" if kind == "primary" else "normal")
        self._font = f
        self._text = text
        self._kind = kind
        self._cmd = cmd
        self._state = "normal"
        self._bg = bg
        self._bw = width or (f.measure(text) + 34)
        self._bh = height
        self._imgs = {}
        self.configure(width=self._bw, height=self._bh)
        self._paint()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)

    def _img(self, key, color):
        # 用颜色做 key，避免 hover 和默认底色互相覆盖
        if key not in self._imgs:
            self._imgs[key] = ImageTk.PhotoImage(
                _round_img(self._bw, self._bh, 8, color, None))
        return self._imgs[key]

    def _paint(self, hover=False):
        bgc, fgc, hov, dis, dis_fg = _BTN_KINDS[self._kind]
        if self._state == "disabled":
            color, fg = dis, dis_fg
        elif hover:
            color, fg = hov, fgc
        else:
            color, fg = bgc, fgc
        self.delete("all")
        self.create_image(0, 0, anchor="nw", image=self._img(color, color))
        self.create_text(self._bw // 2, self._bh // 2, text=self._text,
                         fill=fg, font=self._font)

    def _on_enter(self, _e=None):
        if self._state == "normal":
            self.configure(cursor="hand2")
            self._paint(hover=True)

    def _on_leave(self, _e=None):
        self._paint(hover=False)

    def _on_click(self, _e=None):
        if self._state == "normal" and self._cmd:
            self._cmd()

    # ---- 兼容标准 tk 控件接口 ----
    def config(self, **kw):
        if "state" in kw:
            self._state = kw.pop("state")
            if self._state not in ("normal", "disabled"):
                self._state = "normal"
            self._paint()
        if "text" in kw:
            self._text = kw.pop("text")
            self._paint()
        if "width" in kw:
            self._bw = int(kw.pop("width"))
            super().config(width=self._bw)
        if "height" in kw:
            self._bh = int(kw.pop("height"))
            super().config(height=self._bh)
        if kw:
            super().config(**kw)
        if getattr(self, "_imgs", None) is not None:
            self._imgs.clear()
            self._paint()

    configure = config

    def cget(self, key):
        if key == "state":
            return self._state
        if key == "text":
            return self._text
        return super().cget(key)


class UISwitch(tk.Canvas):
    """iOS 风格开关，替代复选框。"""

    def __init__(self, master, on=False, cmd=None, bg=UI_CARD, **kw):
        self._bw, self._bh = 46, 27
        super().__init__(master, width=self._bw, height=self._bh,
                         bg=bg, highlightthickness=0, bd=0, **kw)
        self._on = bool(on)
        self._cmd = cmd
        self._state = "normal"
        self._paint()
        self.bind("<Button-1>", self._toggle)
        self.bind("<Enter>", lambda _e: self.configure(cursor="hand2"))

    def _paint(self):
        w, h = self._bw, self._bh
        self.delete("all")
        if self._state == "disabled":
            track = "#e5e5ea" if not self._on else "#b7e4c7"
        else:
            track = UI_GREEN if self._on else UI_TRACK_OFF
        self.create_oval(1, 1, h - 1, h - 1, fill=track, outline=track)
        self.create_oval(w - h + 1, 1, w - 1, h - 1, fill=track, outline=track)
        self.create_rectangle(h // 2, 1, w - h // 2, h - 1, fill=track, outline=track)
        cx = w - h // 2 - 1 if self._on else h // 2 + 1
        r = h // 2 - 3
        if self._state != "disabled" and not self._on:
            self.create_oval(cx - r, h // 2 - r + 1, cx + r, h // 2 + r + 1,
                             fill="#d8d8dd", outline="")
        knob = "white" if self._state != "disabled" else "#f2f2f7"
        self.create_oval(cx - r, h // 2 - r, cx + r, h // 2 + r,
                         fill=knob, outline="")

    def _toggle(self, _e=None):
        if self._state == "disabled":
            return
        self._on = not self._on
        self._paint()
        if self._cmd:
            self._cmd()

    def config(self, **kw):
        if "state" in kw:
            self._state = kw.pop("state")
            self._paint()
        if kw:
            super().config(**kw)

    configure = config

    def cget(self, key):
        if key == "state":
            return self._state
        return super().cget(key)

    def get(self):
        return self._on

    def set(self, v):
        self._on = bool(v)
        self._paint()

    def select(self):
        self.set(True)

    def deselect(self):
        self.set(False)


class UISlider(tk.Canvas):
    """iOS 风格滑块：细轨道 + 白色圆钮。支持点击跳转与拖动。"""

    def __init__(self, master, from_=0, to=100, value=0, cmd=None,
                 bg=UI_CARD, width=180, **kw):
        self._bw, self._bh = width, 30
        super().__init__(master, width=self._bw, height=self._bh,
                         bg=bg, highlightthickness=0, bd=0, **kw)
        self._min, self._max = from_, to
        self._v = value
        self._cmd = cmd
        self._state = "normal"
        self._paint()
        self.bind("<Button-1>", self._drag)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<Configure>", self._on_resize)

    def _on_resize(self, e):
        if e.width > 20 and e.width != self._bw:
            self._bw = e.width
            self._paint()

    def _paint(self):
        w, h = self._bw, self._bh
        self.delete("all")
        ty = h // 2
        enabled = self._state == "normal"
        self.create_line(9, ty, w - 9, ty, fill="#e5e5ea", width=4, capstyle="round")
        ratio = (self._v - self._min) / max(1e-9, (self._max - self._min))
        ratio = min(1.0, max(0.0, ratio))
        x = 9 + (w - 18) * ratio
        if ratio > 0.001 and enabled:
            self.create_line(9, ty, x, ty, fill=UI_BLUE, width=4, capstyle="round")
        r = 9
        self.create_oval(x - r, ty - r + 1.5, x + r, ty + r + 1.5,
                         fill="#dcdce1", outline="")
        knob = "white" if enabled else "#f7f7fa"
        self.create_oval(x - r, ty - r, x + r, ty + r,
                         fill=knob, outline="#d1d1d6", width=1)

    def _drag(self, e):
        if self._state != "normal":
            return
        ratio = (e.x - 9) / max(1, self._bw - 18)
        ratio = min(1.0, max(0.0, ratio))
        self._v = self._min + ratio * (self._max - self._min)
        self._paint()
        if self._cmd:
            self._cmd(self.get())

    def config(self, **kw):
        if "state" in kw:
            self._state = kw.pop("state")
            self._paint()
        if kw:
            super().config(**kw)

    configure = config

    def cget(self, key):
        if key == "state":
            return self._state
        return super().cget(key)

    def get(self):
        return int(round(self._v))

    def set(self, v):
        self._v = v
        self._paint()


class UISegmented(tk.Canvas):
    """分段控件（方向选择用），比单选按钮更符合苹果风格。"""

    def __init__(self, master, options, value=None, cmd=None,
                 bg=UI_CARD, height=30, **kw):
        self._opts = list(options)          # [(label, value), ...]
        self._bh = height
        self._cmd = cmd
        self._state = "normal"
        f = tkfont.Font(family=UI_FONT, size=9)
        self._font = f
        seg_w = max(f.measure(o[0]) + 24 for o in self._opts)
        self._seg_w = seg_w
        w = seg_w * len(self._opts) + 4
        super().__init__(master, width=w, height=height, bg=bg,
                         highlightthickness=0, bd=0, **kw)
        self._bw = w
        self._value = value if value is not None else self._opts[0][1]
        self._imgs = {}
        self._paint()
        self.bind("<Button-1>", self._click)
        self.bind("<Enter>", lambda _e: self.configure(cursor="hand2"))

    def _paint(self):
        w, h = self._bw, self._bh
        self.delete("all")
        # 外框（浅灰圆角底）
        self.create_image(0, 0, anchor="nw", image=self._outer())
        for i, (label, val) in enumerate(self._opts):
            x0 = 2 + i * self._seg_w
            if val == self._value:
                self.create_image(x0, 2, anchor="nw", image=self._sel())
                col = UI_FG
            else:
                col = UI_FG2 if self._state == "normal" else "#c7c7cc"
            self.create_text(x0 + self._seg_w // 2, h // 2, text=label,
                             fill=col, font=self._font)

    def _outer(self):
        key = "outer"
        if key not in self._imgs:
            color = "#e9e9eb" if self._state == "normal" else "#f2f2f4"
            self._imgs[key] = ImageTk.PhotoImage(
                _round_img(self._bw, self._bh, 8, color, None))
        return self._imgs[key]

    def _sel(self):
        key = "sel"
        if key not in self._imgs:
            self._imgs[key] = ImageTk.PhotoImage(
                _round_img(self._seg_w, self._bh - 4, 6, "#ffffff", "#dbdbdf", 1))
        return self._imgs[key]

    def _click(self, e):
        if self._state != "normal":
            return
        i = int((e.x - 2) / max(1, self._seg_w))
        if 0 <= i < len(self._opts):
            self._value = self._opts[i][1]
            self._paint()
            if self._cmd:
                self._cmd(self._value)

    def config(self, **kw):
        if "state" in kw:
            self._state = kw.pop("state")
            self._paint()
        if kw:
            super().config(**kw)

    configure = config

    def cget(self, key):
        if key == "state":
            return self._state
        return super().cget(key)

    def get(self):
        return self._value

    def set(self, v):
        self._value = v
        self._paint()


# ============================================================ 滑动区域
# 区域用归一化矩形存（0~1，相对屏幕宽高），换机/换分辨率都不会错位。
# None 表示不限制，等同全屏滑动（保持原有行为）。

def _region_of(cfg_region):
    """把配置里的区域读成 4 元组 (x1,y1,x2,y2)，非法则返回 None。

    手改配置可能写出越界或颠倒的值，这里统一纠正：
    先夹到 0~1，再保证 x1<x2、y1<y2。
    """
    if not cfg_region:
        return None
    try:
        x1 = float(cfg_region.get("x1"))
        y1 = float(cfg_region.get("y1"))
        x2 = float(cfg_region.get("x2"))
        y2 = float(cfg_region.get("y2"))
    except (TypeError, ValueError, AttributeError):
        return None
    x1, x2 = sorted((min(1.0, max(0.0, x1)), min(1.0, max(0.0, x2))))
    y1, y2 = sorted((min(1.0, max(0.0, y1)), min(1.0, max(0.0, y2))))
    if x2 - x1 < 0.01 or y2 - y1 < 0.01:
        return None
    return x1, y1, x2, y2


def clamp_to_region(frm, to, region, width, height):
    """把起止点收进矩形区域。

    优先**整体平移**（不改变滑动长度，只是挪位置），
    只有矩形确实装不下时才等比缩短——缩短会削弱翻页能力，
    所以是退路而不是首选。

    返回 (frm, to, adjusted)，adjusted 表示是否改动过。
    """
    if not region:
        return frm, to, False
    x1n, y1n, x2n, y2n = region
    rx1, rx2 = x1n * width, x2n * width
    ry1, ry2 = y1n * height, y2n * height

    def inside(p):
        return rx1 <= p[0] <= rx2 and ry1 <= p[1] <= ry2

    if inside(frm) and inside(to):
        return frm, to, False

    # ---- 1) 尝试整体平移 ----
    # 需要的最小位移：让两点的 min/max 都落进矩形
    minx = min(frm[0], to[0])
    maxx = max(frm[0], to[0])
    miny = min(frm[1], to[1])
    maxy = max(frm[1], to[1])
    span_x = maxx - minx
    span_y = maxy - miny

    if span_x <= (rx2 - rx1) and span_y <= (ry2 - ry1):
        # 能装下，算平移量
        dx = 0.0
        if minx < rx1:
            dx = rx1 - minx
        elif maxx > rx2:
            dx = rx2 - maxx
        dy = 0.0
        if miny < ry1:
            dy = ry1 - miny
        elif maxy > ry2:
            dy = ry2 - maxy
        nf = (frm[0] + dx, frm[1] + dy)
        nt = (to[0] + dx, to[1] + dy)
        return nf, nt, True

    # ---- 2) 装不下，等比缩短 ----
    cx = (rx1 + rx2) / 2.0
    cy = (ry1 + ry2) / 2.0
    fx, fy = frm[0] - cx, frm[1] - cy
    tx, ty = to[0] - cx, to[1] - cy
    # 找最大允许的缩放比例 k
    k = 1.0
    for vx in (fx, tx):
        room = (rx2 - rx1) / 2.0
        if abs(vx) > 1e-9 and room / abs(vx) < k:
            k = room / abs(vx)
    for vy in (fy, ty):
        room = (ry2 - ry1) / 2.0
        if abs(vy) > 1e-9 and room / abs(vy) < k:
            k = room / abs(vy)
    k = max(0.05, min(1.0, k))
    nf = (cx + fx * k, cy + fy * k)
    nt = (cx + tx * k, cy + ty * k)
    return nf, nt, True


# ============================================================ GUI
class ScrollFrame(ttk.Frame):
    """可垂直滚动的容器。

    参数卡片加起来比可见区高时靠它滚。滚轮只在指针进入本区域时接管，
    避免抢其它控件的滚轮事件。
    """

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0,
                                bg=UI_BG)
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.vbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner = tk.Frame(self.canvas, bg=UI_BG)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Enter>", lambda _e: self._bind_wheel())
        self.canvas.bind("<Leave>", lambda _e: self._unbind_wheel())

    def _on_inner(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, event):
        self.canvas.itemconfigure(self._window, width=event.width)

    def _bind_wheel(self):
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)
        self.inner.bind_all("<MouseWheel>", self._on_wheel)

    def _unbind_wheel(self):
        self.canvas.unbind_all("<MouseWheel>")
        self.inner.unbind_all("<MouseWheel>")

    def _on_wheel(self, event):
        self.canvas.yview_scroll(-1 * int(event.delta / 120), "units")


class Panel:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_config()
        self.proc: subprocess.Popen | None = None
        self.hwnd = 0
        self.watch_stop = threading.Event()
        self.tray = None            # pystray 图标
        self.tray_thread = None
        self._really_quit = False   # 区分"关闭窗口"和"退出程序"
        self._restart_timer = None  # 选项变更后延迟重启的定时器

        # 循环滑动：一个常驻线程，靠状态标记启停，反复开关不创建/销毁线程
        self._swipe_cancel = threading.Event()  # 置位即停止当前任务
        self._swipe_quit = threading.Event()    # 置位即让常驻线程退出
        self._swipe_wake = threading.Event()    # 唤醒空闲的常驻线程
        self._swipe_active = False              # 当前是否有任务在跑
        self._swipe_job = None                  # 当前任务的参数快照

        # 状态机的真实来源。所有控件的启用与否都由 _sync_ui_state() 从这里推导，
        # 不再散落到各个回调里各自设置——那正是漏刷新的根源。
        self._safe_stopped = False   # 安全停止完成，adb 已释放
        self._swipe_done = 0         # 累计完成次数（独立于 _swipe_job，避免残留）
        self._swipe_fails = 0        # 当前连续失败次数
        self._busy = False           # 安全停止等耗时操作进行中，锁住全部按钮
        self._device_ok = None       # 设备状态：True/False/None（未知）
        self._device_text = "检测中..."
        self._device_color = "gray"

        # 自动化任务（面板里点「跑农场任务」时启动的子进程）
        self._auto_proc = None
        self._auto_thread = None

        # 区域叠加层（在投屏窗口上画区域边框）
        self.overlay = None
        self.overlay_canvas = None
        self._overlay_rect = None
        self._overlay_dirty = True
        self._overlay_gen = 0

        root.title("scrcpy 控制面板")
        root.geometry("470x1000")
        root.resizable(False, False)

        style = ttk.Style()
        try:
            style.theme_use("vista")
        except Exception:
            pass

        self._build()
        self._check_device()
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        # 常驻滑动线程：整个面板生命周期内只有一个，启停只是翻标记
        self._swipe_thread = threading.Thread(target=self._swipe_loop, daemon=True)
        self._swipe_thread.start()

        # 状态轮询：既负责兜底刷新所有控件，也负责发现 scrcpy 被外部关闭
        self._ui_tick()

    # ---------------------------------------------------------- 构建界面
    def _build(self):
        """构建界面（macOS 浅色风格，三页布局）。

        为什么要分页：参数区内容原本需要 1270px，而可见区只有 ~760px，
        结果「启动/停止/安全停止」全被滚到可见区外（实测 y=1032，可见区止于 891），
        用户点击时命中的是别的控件。分页后每页都不超过可见高度，按钮永远可见。

        页面：连接（设备+操作）/ 画面（显示+选项）/ 滑动（滑动参数+区域画布）
        日志固定在底部，与分页区之间可拖拽。
        """
        root = self.root
        root.configure(bg=UI_BG)

        # ---------- 标题栏 ----------
        hdr = tk.Frame(root, bg=UI_BG)
        hdr.pack(fill="x", padx=16, pady=(12, 6))
        tk.Label(hdr, text="scrcpy 控制面板", bg=UI_BG, fg=UI_FG,
                 font=(UI_FONT, 15, "bold")).pack(side="left")

        # 上下分割：上面分页区，下面日志
        self.panes = tk.PanedWindow(root, orient="vertical", bg=UI_BG,
                                    sashwidth=8, sashrelief="flat", borderwidth=0)
        self.panes.pack(fill="both", expand=True)
        self.panes.bind("<ButtonRelease-1>", lambda _e: self._save_split())

        top = tk.Frame(self.panes, bg=UI_BG)
        bot = tk.Frame(self.panes, bg=UI_BG)
        self.panes.add(top, minsize=150, stretch="always")
        self.panes.add(bot, minsize=100, stretch="always")

        # ---------- 三页 ----------
        self.nb = ttk.Notebook(top)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(0, 6))

        self.page_conn = tk.Frame(self.nb, bg=UI_BG)
        self.page_view = tk.Frame(self.nb, bg=UI_BG)
        self.page_swipe = tk.Frame(self.nb, bg=UI_BG)
        self.page_auto = tk.Frame(self.nb, bg=UI_BG)
        self.nb.add(self.page_conn, text="  连接  ")
        self.nb.add(self.page_view, text="  画面  ")
        self.nb.add(self.page_swipe, text="  滑动  ")
        self.nb.add(self.page_auto, text="  自动化  ")

        self._build_conn_page(self.page_conn)
        self._build_view_page(self.page_view)
        self._build_swipe_page(self.page_swipe)
        self._build_auto_page(self.page_auto)

        # ---------- 日志区（固定底部）----------
        log_card = UICard(bot, None, stretch=True)
        log_card.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        log_card._frozen = True

        lhdr = tk.Frame(log_card.body, bg=UI_CARD)
        lhdr.pack(fill="x", pady=(0, 6))
        tk.Label(lhdr, text="日志", bg=UI_CARD, fg=UI_FG2,
                 font=(UI_FONT, 8)).pack(side="left")
        UIButton(lhdr, "清空", "secondary", width=54, height=24,
                 cmd=self._clear_log, bg=UI_CARD).pack(side="right")

        self.txt_log = tk.Text(log_card.body, height=6, bg="#fbfbfd", fg="#3a3a3c",
                               relief="flat", borderwidth=0, highlightthickness=1,
                               highlightbackground="#eef0f4", font=("Consolas", 9),
                               padx=8, pady=6, insertbackground=UI_FG)
        self.txt_log.pack(fill="both", expand=True)
        self.txt_log.configure(state="disabled")

        # 初始分割位置
        pos = self.cfg.get("split_pos")
        if not (isinstance(pos, int) and pos > 200):
            pos = None
        self.root.after(120, lambda p=pos: self._init_split(p))

    # ---------------------------------------------------------- 连接页
    def _build_conn_page(self, page):
        """设备状态 + 操作按钮。放在第一页，打开就能看到。"""
        PK = {"padx": 4, "pady": (0, 10)}

        c_dev = UICard(page, "设备")
        c_dev.pack(fill="x", **PK)

        r = tk.Frame(c_dev.body, bg=UI_CARD)
        r.pack(fill="x")
        tk.Label(r, text="设备", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10)).pack(side="left")
        self.var_device = tk.StringVar(value="自动")
        self.cmb_device = ttk.Combobox(r, textvariable=self.var_device,
                                       state="readonly", width=20)
        self.cmb_device.pack(side="left", fill="x", expand=True, padx=(10, 8))
        self.btn_refresh = UIButton(r, "刷新", "secondary", width=62,
                                    cmd=self._refresh_devices, bg=UI_CARD,
                                    height=28)
        self.btn_refresh.pack(side="right")

        tk.Frame(c_dev.body, bg=UI_BORDER, height=1).pack(fill="x", pady=10)

        self.lbl_device = tk.Label(c_dev.body, text="检测中...", bg=UI_CARD,
                                   fg=UI_FG2, font=(UI_FONT, 9), anchor="w")
        self.lbl_device.pack(fill="x", pady=(0, 4))
        self.lbl_run = tk.Label(c_dev.body, text="scrcpy: 未运行", bg=UI_CARD,
                                fg=UI_FG2, font=(UI_FONT, 9), anchor="w")
        self.lbl_run.pack(fill="x")

        # 操作卡片
        c_act = UICard(page, "操作")
        c_act.pack(fill="x", **PK)

        arow = tk.Frame(c_act.body, bg=UI_CARD)
        arow.pack(fill="x")
        self.btn_start = UIButton(arow, "启动 scrcpy", "primary", width=140,
                                  cmd=self._start, bg=UI_CARD)
        self.btn_start.pack(side="left")
        self.btn_stop = UIButton(arow, "停止", "secondary", width=74,
                                 cmd=self._stop, bg=UI_CARD)
        self.btn_stop.pack(side="left", padx=8)
        self.btn_safe = UIButton(arow, "安全停止", "danger", width=94,
                                 cmd=self._safe_stop, bg=UI_CARD)
        self.btn_safe.pack(side="left")

        brow = tk.Frame(c_act.body, bg=UI_CARD)
        brow.pack(fill="x", pady=(8, 0))
        self.btn_devlist = UIButton(brow, "设备列表", "secondary", width=80,
                                    cmd=self._list_devices, bg=UI_CARD, height=28)
        self.btn_devlist.pack(side="left")

        hint = tk.Label(c_act.body,
                        text="启动后可在「画面」页调参数，「滑动」页设循环滑动与固定区域",
                        bg=UI_CARD, fg=UI_FG2, font=(UI_FONT, 8), anchor="w",
                        wraplength=400, justify="left")
        hint.pack(fill="x", pady=(10, 0))

    # ---------------------------------------------------------- 画面页
    def _build_view_page(self, page):
        """显示参数 + 选项开关。"""
        PK = {"padx": 4, "pady": (0, 10)}

        c_disp = UICard(page, "显示")
        c_disp.pack(fill="x", **PK)

        self.var_size = tk.IntVar(value=self.cfg["max_size"])
        self.sl_size = self._slider_row(c_disp.body, "最大尺寸", 256, 2400,
                                        self.cfg["max_size"], self._on_size)
        self.var_fps = tk.IntVar(value=self.cfg["max_fps"])
        self.sl_fps = self._slider_row(c_disp.body, "帧率上限", 10, 60,
                                       self.cfg["max_fps"], self._on_fps)
        self.var_bitrate = tk.IntVar(value=self.cfg["bit_rate"])
        self.sl_br = self._slider_row(c_disp.body, "码率(Mbps)", 1, 30,
                                      self.cfg["bit_rate"], self._on_br)

        tk.Frame(c_disp.body, bg=UI_BORDER, height=1).pack(fill="x", pady=10)

        self.var_opacity = tk.IntVar(value=self.cfg["opacity"])
        self.sl_op = self._slider_row(c_disp.body, "透明度", 10, 100,
                                      self.cfg["opacity"], self._on_opacity,
                                      suffix="%")

        prow = tk.Frame(c_disp.body, bg=UI_CARD)
        prow.pack(fill="x", pady=(6, 0))
        for pct in (100, 85, 70, 50, 30):
            UIButton(prow, f"{pct}%", "secondary", width=52,
                     cmd=lambda p=pct: self._set_opacity(p),
                     bg=UI_CARD, height=26).pack(side="left", padx=(0, 6))

        tk.Frame(c_disp.body, bg=UI_BORDER, height=1).pack(fill="x", pady=10)

        posr = tk.Frame(c_disp.body, bg=UI_CARD)
        posr.pack(fill="x", pady=(0, 6))
        tk.Label(posr, text="窗口位置", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10), width=8, anchor="w").pack(side="left")
        tk.Label(posr, text="X", bg=UI_CARD, fg=UI_FG2,
                 font=(UI_FONT, 9)).pack(side="left", padx=(4, 2))
        self.var_x = tk.StringVar(value=str(self.cfg["window_x"]))
        self._entry(posr, self.var_x, 5).pack(side="left", ipady=3)
        tk.Label(posr, text="Y", bg=UI_CARD, fg=UI_FG2,
                 font=(UI_FONT, 9)).pack(side="left", padx=(8, 2))
        self.var_y = tk.StringVar(value=str(self.cfg["window_y"]))
        self._entry(posr, self.var_y, 5).pack(side="left", ipady=3)

        titr = tk.Frame(c_disp.body, bg=UI_CARD)
        titr.pack(fill="x")
        tk.Label(titr, text="窗口标题", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10), width=8, anchor="w").pack(side="left")
        self.var_title = tk.StringVar(value=self.cfg["window_title"])
        self._entry(titr, self.var_title, 20).pack(side="left", fill="x",
                                                   expand=True, ipady=3)
        self.var_title.trace_add("write", lambda *_: self._on_restart_needed())

        # 选项卡片
        c_opt = UICard(page, "选项")
        c_opt.pack(fill="x", **PK)

        self.var_top = tk.BooleanVar(value=self.cfg["always_on_top"])
        self.var_borderless = tk.BooleanVar(value=self.cfg["borderless"])
        self.var_screenoff = tk.BooleanVar(value=self.cfg["turn_screen_off"])
        self.var_stayawake = tk.BooleanVar(value=self.cfg["stay_awake"])
        self.var_noaudio = tk.BooleanVar(value=self.cfg["no_audio"])
        self.var_nocontrol = tk.BooleanVar(value=self.cfg["no_control"])
        self.var_touches = tk.BooleanVar(value=self.cfg["show_touches"])

        grid = tk.Frame(c_opt.body, bg=UI_CARD)
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)

        def add_switch(row, col, label, var):
            cell = tk.Frame(grid, bg=UI_CARD)
            cell.grid(row=row, column=col, sticky="ew", pady=3, padx=(0, 8))
            tk.Label(cell, text=label, bg=UI_CARD, fg=UI_FG,
                     font=(UI_FONT, 10), anchor="w").pack(side="left")
            sw = UISwitch(cell, on=bool(var.get()), bg=UI_CARD)
            sw._cmd = (lambda s=sw, v=var: v.set(s.get()))
            sw.pack(side="right")
            var.trace_add("write", lambda *_: sw.set(bool(var.get())))
            return sw

        self.sw_top = add_switch(0, 0, "窗口置顶", self.var_top)
        self.sw_borderless = add_switch(0, 1, "无边框", self.var_borderless)
        self.sw_screenoff = add_switch(1, 0, "手机息屏", self.var_screenoff)
        self.sw_stayawake = add_switch(1, 1, "保持唤醒", self.var_stayawake)
        self.sw_noaudio = add_switch(2, 0, "不传音频", self.var_noaudio)
        self.sw_nocontrol = add_switch(2, 1, "只看不控", self.var_nocontrol)
        self.sw_touches = add_switch(3, 0, "显示触摸点", self.var_touches)

        self.var_tray = tk.BooleanVar(value=self.cfg.get("minimize_to_tray", True))
        self.sw_tray = add_switch(3, 1, "缩到托盘", self.var_tray)
        if not HAS_TRAY:
            self.sw_tray.config(state="disabled")

        for var in (self.var_top, self.var_borderless, self.var_screenoff,
                    self.var_stayawake, self.var_noaudio, self.var_nocontrol,
                    self.var_touches):
            var.trace_add("write", lambda *_: self._on_restart_needed())

        self.var_autorestart = tk.BooleanVar(value=self.cfg.get("auto_restart", True))
        tk.Frame(c_opt.body, bg=UI_BORDER, height=1).pack(fill="x", pady=8)
        ar = tk.Frame(c_opt.body, bg=UI_CARD)
        ar.pack(fill="x")
        tk.Label(ar, text="改动后自动重启", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10)).pack(side="left")
        self.sw_autorestart = UISwitch(ar, on=bool(self.var_autorestart.get()),
                                       bg=UI_CARD)
        self.sw_autorestart._cmd = lambda: self.var_autorestart.set(
            self.sw_autorestart.get())
        self.sw_autorestart.pack(side="right")
        self.var_autorestart.trace_add(
            "write", lambda *_: self.sw_autorestart.set(
                bool(self.var_autorestart.get())))

    # ---------------------------------------------------------- 滑动页
    def _build_swipe_page(self, page):
        """循环滑动参数 + 固定区域画布。"""
        PK = {"padx": 4, "pady": (0, 8)}

        c_sw = UICard(page, "循环滑动")
        c_sw.pack(fill="x", **PK)

        srow = tk.Frame(c_sw.body, bg=UI_CARD)
        srow.pack(fill="x", pady=(0, 8))
        tk.Label(srow, text="方向", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10), width=7, anchor="w").pack(side="left")
        self.var_swipe_dir = tk.StringVar(value=self.cfg.get("swipe_direction", "up"))
        self.seg_dir = UISegmented(
            srow,
            [("上滑", "up"), ("下滑", "down"), ("左滑", "left"), ("右滑", "right")],
            value=self.var_swipe_dir.get(),
            cmd=lambda v: self.var_swipe_dir.set(v), bg=UI_CARD)
        self.seg_dir.pack(side="left", fill="x", expand=True)
        self.var_swipe_dir.trace_add(
            "write", lambda *_: self.seg_dir.set(self.var_swipe_dir.get()))
        # 方向变了，可滑的主轴就变了，容量说明要跟着更新
        self.var_swipe_dir.trace_add("write", lambda *_: self._region_redraw())

        self.var_swipe_pct = tk.IntVar(value=self.cfg.get("swipe_percent", 60))
        self.scale_swipe_pct = self._slider_row(
            c_sw.body, "距离", 10, 90, self.cfg.get("swipe_percent", 60),
            self._on_swipe_pct, suffix="%")

        irow = tk.Frame(c_sw.body, bg=UI_CARD)
        irow.pack(fill="x", pady=4)
        tk.Label(irow, text="间隔(秒)", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10), width=7, anchor="w").pack(side="left")
        self.var_swipe_interval = tk.StringVar(
            value=str(self.cfg.get("swipe_interval", 30)))
        self.spn_swipe_interval = self._spin(irow, self.var_swipe_interval, 1, 3600, 5)
        self.spn_swipe_interval.pack(side="left", padx=(0, 14))
        tk.Label(irow, text="抖动(ms)", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10)).pack(side="left")
        self.var_swipe_jitter = tk.StringVar(
            value=str(self.cfg.get("swipe_jitter_ms", 0)))
        self.spn_swipe_jitter = self._spin(irow, self.var_swipe_jitter, 0, 10000, 7)
        self.spn_swipe_jitter.pack(side="left", padx=(6, 0))

        jrow = tk.Frame(c_sw.body, bg=UI_CARD)
        jrow.pack(fill="x", pady=4)
        tk.Label(jrow, text="起点偏移", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10), width=7, anchor="w").pack(side="left")
        self.var_swipe_pos_jitter = tk.StringVar(
            value=str(self.cfg.get("swipe_pos_jitter", 0)))
        self.spn_swipe_pos_jitter = self._spin(jrow, self.var_swipe_pos_jitter, 0, 400, 4)
        self.spn_swipe_pos_jitter.pack(side="left", padx=(0, 4))
        tk.Label(jrow, text="px", bg=UI_CARD, fg=UI_FG2,
                 font=(UI_FONT, 9)).pack(side="left", padx=(0, 12))
        tk.Label(jrow, text="手势时长", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10)).pack(side="left")
        self.var_swipe_gesture = tk.StringVar(
            value=str(self.cfg.get("swipe_gesture_ms", 300)))
        self.spn_swipe_gesture = self._spin(jrow, self.var_swipe_gesture, 50, 2000, 4)
        self.spn_swipe_gesture.pack(side="left", padx=(6, 4))
        tk.Label(jrow, text="ms ±", bg=UI_CARD, fg=UI_FG2,
                 font=(UI_FONT, 9)).pack(side="left", padx=(0, 4))
        self.var_swipe_gesture_jitter = tk.StringVar(
            value=str(self.cfg.get("swipe_gesture_jitter_ms", 0)))
        self.spn_swipe_gesture_jitter = self._spin(
            jrow, self.var_swipe_gesture_jitter, 0, 500, 4)
        self.spn_swipe_gesture_jitter.pack(side="left")

        crow = tk.Frame(c_sw.body, bg=UI_CARD)
        crow.pack(fill="x", pady=4)
        tk.Label(crow, text="次数", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10), width=7, anchor="w").pack(side="left")
        self.var_swipe_count = tk.StringVar(value=str(self.cfg.get("swipe_count", "")))
        self.ent_swipe_count = self._entry(crow, self.var_swipe_count, 4)
        self.ent_swipe_count.pack(side="left", padx=(0, 12))
        tk.Label(crow, text="时长(分钟)", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 10)).pack(side="left")
        self.var_swipe_minutes = tk.StringVar(value=str(self.cfg.get("swipe_minutes", "")))
        self.ent_swipe_minutes = self._entry(crow, self.var_swipe_minutes, 4)
        self.ent_swipe_minutes.pack(side="left", padx=(6, 6))
        tk.Label(crow, text="留空=不限", bg=UI_CARD, fg=UI_FG2,
                 font=(UI_FONT, 8)).pack(side="left")

        swrow = tk.Frame(c_sw.body, bg=UI_CARD)
        swrow.pack(fill="x", pady=(8, 0))
        self.btn_swipe_start = UIButton(swrow, "开始滑动", "primary", width=130,
                                        cmd=self._swipe_start, bg=UI_CARD)
        self.btn_swipe_start.pack(side="left")
        self.btn_swipe_stop = UIButton(swrow, "停止滑动", "secondary", width=90,
                                       cmd=self._swipe_stop, bg=UI_CARD)
        self.btn_swipe_stop.pack(side="left", padx=8)
        self.lbl_swipe = tk.Label(swrow, text="未运行", bg=UI_CARD, fg=UI_FG2,
                                  font=(UI_FONT, 9))
        self.lbl_swipe.pack(side="left", padx=6)

        # 固定区域
        c_reg = UICard(page, "固定滑动区域")
        c_reg.pack(fill="both", expand=True, **PK)

        rhdr = tk.Frame(c_reg.body, bg=UI_CARD)
        rhdr.pack(fill="x")
        self.lbl_region = tk.Label(rhdr, text="", bg=UI_CARD, fg=UI_FG2,
                                   font=(UI_FONT, 9), anchor="w", justify="left",
                                   wraplength=330)
        self.lbl_region.pack(side="left", fill="x", expand=True)
        UIButton(rhdr, "清除限制", "secondary", width=76, height=24,
                 cmd=self._region_clear, bg=UI_CARD).pack(side="right")

        # 投屏窗口叠加显示区域边框
        orow = tk.Frame(c_reg.body, bg=UI_CARD)
        orow.pack(fill="x", pady=(6, 0))
        tk.Label(orow, text="在投屏窗口上显示区域边框", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 9)).pack(side="left")
        self.var_overlay = tk.BooleanVar(
            value=bool(self.cfg.get("region_overlay", True)))
        self.sw_overlay = UISwitch(orow, on=bool(self.var_overlay.get()),
                                   bg=UI_CARD)
        self.sw_overlay._cmd = self._on_overlay_toggle
        self.sw_overlay.pack(side="right")
        self.var_overlay.trace_add(
            "write", lambda *_: self.sw_overlay.set(bool(self.var_overlay.get())))

        box = tk.Frame(c_reg.body, bg=UI_CARD)
        box.pack(fill="both", expand=True, pady=(6, 0))
        self.region_canvas = tk.Canvas(box, bg="#fbfbfd", height=300,
                                       highlightthickness=1,
                                       highlightbackground=UI_BORDER)
        self.region_canvas.pack(fill="both", expand=True)
        self.region_canvas.bind("<Configure>", lambda _e: self._region_redraw())
        self.region_canvas.bind("<ButtonPress-1>", self._region_press)
        self.region_canvas.bind("<B1-Motion>", self._region_drag)
        self.region_canvas.bind("<ButtonRelease-1>", self._region_release)
        self._region_drag_start = None
        self._region_drag_now = None
        self.root.after(200, self._region_redraw)
        # 上次开着区域叠加的话，启动时恢复
        if self.cfg.get("region_overlay"):
            self.root.after(600, self._ensure_region_overlay)

    # ---------------------------------------------------------- 构建辅助
    def _slider_row(self, parent, label, lo, hi, val, cb, suffix=""):
        """一行：标签 + 滑块 + 数值。返回滑块控件。"""
        r = tk.Frame(parent, bg=UI_CARD)
        r.pack(fill="x", pady=3)
        tk.Label(r, text=label, bg=UI_CARD, fg=UI_FG, font=(UI_FONT, 10),
                 width=7, anchor="w").pack(side="left")
        cv = UISlider(r, from_=lo, to=hi, value=val, bg=UI_CARD, width=140,
                      cmd=lambda v: cb(v))
        cv.pack(side="left", fill="x", expand=True, padx=(4, 10))
        lbl = tk.Label(r, text=f"{val}{suffix}", bg=UI_CARD, fg=UI_FG2,
                       font=(UI_FONT, 9), width=6, anchor="e")
        lbl.pack(side="right")
        cv._value_label = lbl
        cv._suffix = suffix
        return cv

    def _switch_row(self, parent, label, var):
        """一行：标签 + iOS 开关，双向绑定 BooleanVar。"""
        r = tk.Frame(parent, bg=UI_CARD)
        r.pack(fill="x", pady=3)
        tk.Label(r, text=label, bg=UI_CARD, fg=UI_FG, font=(UI_FONT, 10),
                 anchor="w").pack(side="left")
        sw = UISwitch(r, on=bool(var.get()), bg=UI_CARD)
        sw._cmd = (lambda s=sw, v=var: v.set(s.get()))
        sw.pack(side="right")
        var.trace_add("write", lambda *_: sw.set(bool(var.get())))
        return sw

    def _spin(self, parent, var, lo, hi, width):
        return ttk.Spinbox(parent, from_=lo, to=hi, width=width, textvariable=var,
                           font=(UI_FONT, 9))

    def _entry(self, parent, var, width):
        return tk.Entry(parent, textvariable=var, width=width, relief="flat",
                        bg=UI_FILL, fg=UI_FG, insertbackground=UI_FG,
                        font=(UI_FONT, 9), highlightthickness=1,
                        highlightbackground=UI_BORDER)

    def _init_split(self, pos=None):
        """设置上下分割的初始位置。"""
        try:
            total = self.panes.winfo_height()
            if total < 100:
                self.root.after(120, lambda: self._init_split(pos))
                return
            if pos is None:
                # 分页区占大头（约 78%），日志留 ~230px
                pos = max(320, min(int(total * 0.78), total - 200))
            self.panes.sash_place(0, 0, min(pos, total - 130))
            self._save_split()
        except Exception:
            pass

    def _save_split(self):
        """记住分割位置，下次打开还原。"""
        try:
            self.cfg["split_pos"] = int(self.panes.sash_coord(0)[1])
            save_config(self.cfg)
        except Exception:
            pass

    def _clear_log(self):
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    # ---------------------------------------------------------- 区域画布
    def _phone_size(self):
        """缓存手机分辨率，画布按它等比画外框。"""
        if getattr(self, "_screen_size", None):
            return self._screen_size
        serial = self._selected_serial()
        try:
            r = run_hidden([str(ADB_EXE), *(('-s', serial) if serial else ()),
                            'shell', 'wm', 'size'],
                           capture_output=True, text=True, timeout=10,
                           encoding='utf-8', errors='replace')
            mm = re.search(r'(\d+)\s*x\s*(\d+)', r.stdout or '')
            self._screen_size = ((int(mm.group(1)), int(mm.group(2)))
                                 if mm else (1080, 2400))
        except Exception:
            self._screen_size = (1080, 2400)
        return self._screen_size

    def _region_pad_box(self):
        """画布里给手机外框留的区域（等比居中）。"""
        c = self.region_canvas
        cw = max(1, c.winfo_width())
        ch = max(1, c.winfo_height())
        sw, sh = self._phone_size()
        m = 8
        avail_w, avail_h = max(1, cw - m * 2), max(1, ch - m * 2)
        scale = min(avail_w / sw, avail_h / sh)
        w, h = int(sw * scale), int(sh * scale)
        return (cw - w) // 2, (ch - h) // 2, w, h

    def _region_redraw(self):
        c = getattr(self, "region_canvas", None)
        if c is None:
            return
        c.delete("all")
        x, y, w, h = self._region_pad_box()
        c.create_rectangle(x, y, x + w, y + h, fill="#ffffff",
                           outline=UI_BORDER, width=1)

        reg = _region_of(self.cfg.get("swipe_region"))
        if reg:
            x1, y1 = x + reg[0] * w, y + reg[1] * h
            x2, y2 = x + reg[2] * w, y + reg[3] * h
            shade = "#eef0f4"
            c.create_rectangle(x, y, x + w, y1, fill=shade, outline="")
            c.create_rectangle(x, y2, x + w, y + h, fill=shade, outline="")
            c.create_rectangle(x, y1, x1, y2, fill=shade, outline="")
            c.create_rectangle(x2, y1, x + w, y2, fill=shade, outline="")
            c.create_rectangle(x1, y1, x2, y2, fill="#e8f5ec",
                               outline=UI_GREEN, width=2)
            # 先算文字（会顺带设置 _region_warn），再决定颜色：
            # 区域容量本身够但当前距离装不下，同样要报警——这才是用户实际的坑
            txt = self._region_capacity_text()
            span, ratio = self._region_capacity()
            small = (ratio is not None and ratio < 0.20) or getattr(self, "_region_warn", False)
            color = UI_RED if small else "#1a7f37"
            self.lbl_region.config(text=txt, fg=color)
        else:
            c.create_text(x + w // 2, y + h // 2,
                          text="未设置限制\n在此拖动鼠标划出矩形",
                          fill=UI_FG2, font=(UI_FONT, 9), justify="center")
            self.lbl_region.config(text=self._region_capacity_text(), fg=UI_FG2)

        if self._region_drag_start and self._region_drag_now:
            ax, ay = self._region_drag_start
            bx, by = self._region_drag_now
            c.create_rectangle(ax, ay, bx, by, outline=UI_BLUE, width=2,
                               dash=(4, 3))

    def _canvas_norm(self, cx, cy):
        x, y, w, h = self._region_pad_box()
        nx = (cx - x) / max(1, w)
        ny = (cy - y) / max(1, h)
        return min(1.0, max(0.0, nx)), min(1.0, max(0.0, ny))

    def _region_press(self, e):
        self._region_drag_start = (e.x, e.y)
        self._region_drag_now = (e.x, e.y)

    def _region_drag(self, e):
        if self._region_drag_start:
            self._region_drag_now = (e.x, e.y)
            self._region_redraw()

    def _region_release(self, e):
        start = self._region_drag_start
        self._region_drag_start = None
        self._region_drag_now = None
        if not start:
            return
        ax, ay = self._canvas_norm(*start)
        bx, by = self._canvas_norm(e.x, e.y)
        x1, x2 = sorted((ax, bx))
        y1, y2 = sorted((ay, by))
        if x2 - x1 < 0.05 or y2 - y1 < 0.05:
            self._log("区域太小（宽或高不足 5%），未采纳，请重新拖")
            self._region_redraw()
            return
        self.cfg["swipe_region"] = {"x1": round(x1, 4), "y1": round(y1, 4),
                                    "x2": round(x2, 4), "y2": round(y2, 4)}
        save_config(self.cfg)
        self._log("固定区域已设置：x %.0f%%~%.0f%%，y %.0f%%~%.0f%%" % (
            x1 * 100, x2 * 100, y1 * 100, y2 * 100))
        self._region_redraw()
        self._sync_region_overlay()

    # ---------------------------------------------------------- 自动化页
    # 把 quark_farm.py / click_seq.py 集成进面板，用后台线程跑，日志接到现有日志区。
    # 为什么用子进程而不是 import：这些脚本里有自己的 sleep 循环，
    # 放进 GUI 线程会卡界面；开子进程还能随时强杀。

    def _build_auto_page(self, page):
        """自动化页：脚本列表 + 启动/停止 + 序列回放。"""
        PK = {"padx": 4, "pady": (0, 8)}

        # ---- 内置脚本 ----
        c_script = UICard(page, "内置脚本")
        c_script.pack(fill="x", **PK)

        self.auto_status = tk.Label(
            c_script.body, text="空闲", bg=UI_CARD, fg=UI_FG2,
            font=(UI_FONT, 9), anchor="w")
        self.auto_status.pack(fill="x", pady=(0, 6))

        rows = tk.Frame(c_script.body, bg=UI_CARD)
        rows.pack(fill="x")
        self.btn_farm = UIButton(rows, "跑农场任务", "primary", width=112,
                                 cmd=lambda: self._run_auto("farm"),
                                 bg=UI_CARD)
        self.btn_farm.pack(side="left")
        self.btn_seq = UIButton(rows, "跑点击序列", "secondary", width=112,
                                cmd=lambda: self._run_auto("sequence"),
                                bg=UI_CARD)
        self.btn_seq.pack(side="left", padx=8)
        self.btn_auto_stop = UIButton(rows, "停止", "danger", width=74,
                                      cmd=self._stop_auto, bg=UI_CARD)
        self.btn_auto_stop.pack(side="left")

        # 参数
        prow = tk.Frame(c_script.body, bg=UI_CARD)
        prow.pack(fill="x", pady=(10, 0))
        tk.Label(prow, text="序列名", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 9), width=7, anchor="w").pack(side="left")
        self.var_seq_name = tk.StringVar(value="夸克领肥料示例")
        self._entry(prow, self.var_seq_name, 16).pack(side="left", ipady=3)

        nrow = tk.Frame(c_script.body, bg=UI_CARD)
        nrow.pack(fill="x", pady=(6, 0))
        tk.Label(nrow, text="农场轮数", bg=UI_CARD, fg=UI_FG,
                 font=(UI_FONT, 9), width=7, anchor="w").pack(side="left")
        self.var_farm_rounds = tk.StringVar(value="1")
        self._entry(nrow, self.var_farm_rounds, 4).pack(side="left", ipady=3)
        tk.Label(nrow, text="（每天上限 10 次广告）", bg=UI_CARD, fg=UI_FG2,
                 font=(UI_FONT, 8)).pack(side="left", padx=6)

        # ---- 浏览器任务（小米浏览器任务中心，与夸克农场分开）----
        c_browser = UICard(page, "浏览器任务 · 小米浏览器")
        c_browser.pack(fill="x", **PK)

        self.browser_status = tk.Label(
            c_browser.body, text="空闲", bg=UI_CARD, fg=UI_FG2,
            font=(UI_FONT, 9), anchor="w")
        self.browser_status.pack(fill="x", pady=(0, 6))

        brow = tk.Frame(c_browser.body, bg=UI_CARD)
        brow.pack(fill="x")
        self.btn_browser_run = UIButton(
            brow, "跑浏览器任务", "primary", width=128,
            cmd=lambda: self._run_auto("browser"), bg=UI_CARD)
        self.btn_browser_run.pack(side="left")
        self.btn_browser_scan = UIButton(
            brow, "扫描任务", "secondary", width=88,
            cmd=lambda: self._run_auto("browser_scan"), bg=UI_CARD)
        self.btn_browser_scan.pack(side="left", padx=8)
        tk.Label(brow, text="浏览/体验/打卡自动做，看视频跳过",
                 bg=UI_CARD, fg=UI_FG2, font=(UI_FONT, 8)).pack(side="left", padx=4)

        # ---- 番茄免费小说任务（喝水赚金币 + 红包10连开）----
        c_fq = UICard(page, "番茄免费小说任务")
        c_fq.pack(fill="x", **PK)

        self.fanqie_status = tk.Label(
            c_fq.body, text="空闲", bg=UI_CARD, fg=UI_FG2,
            font=(UI_FONT, 9), anchor="w")
        self.fanqie_status.pack(fill="x", pady=(0, 6))

        frow = tk.Frame(c_fq.body, bg=UI_CARD)
        frow.pack(fill="x")
        self.btn_fq_water = UIButton(
            frow, "喝水赚金币", "primary", width=104,
            cmd=lambda: self._run_auto("fq_water"), bg=UI_CARD)
        self.btn_fq_water.pack(side="left")
        self.btn_fq_redpack = UIButton(
            frow, "红包10连开", "primary", width=104,
            cmd=lambda: self._run_auto("fq_redpack"), bg=UI_CARD)
        self.btn_fq_redpack.pack(side="left", padx=8)
        tk.Label(frow, text="看视频任务，等待倒计时后自动退出",
                 bg=UI_CARD, fg=UI_FG2, font=(UI_FONT, 8)).pack(side="left", padx=4)

        # ---- 序列预览 ----
        c_seq = UICard(page, "当前序列")
        c_seq.pack(fill="both", expand=True, **PK)

        br = tk.Frame(c_seq.body, bg=UI_CARD)
        br.pack(fill="x", pady=(0, 6))
        self.btn_seq_reload = UIButton(br, "刷新列表", "secondary", width=76,
                                       height=24, cmd=self._refresh_seqs,
                                       bg=UI_CARD)
        self.btn_seq_reload.pack(side="right")
        self.btn_seq_open = UIButton(br, "取点新建", "secondary", width=76,
                                     height=24, cmd=self._open_picker,
                                     bg=UI_CARD)
        self.btn_seq_open.pack(side="right", padx=6)

        self.txt_seq = tk.Text(c_seq.body, height=8, bg="#fbfbfd", fg="#3a3a3c",
                               relief="flat", borderwidth=0, highlightthickness=1,
                               highlightbackground="#eef0f4",
                               font=("Consolas", 9), padx=8, pady=6)
        self.txt_seq.pack(fill="both", expand=True)
        self.txt_seq.configure(state="disabled")

        self.root.after(300, self._refresh_seqs)
        self.root.after(300, self._sync_auto_state)

    # ---- 自动化：状态 ----
    def _sync_auto_state(self):
        """按 _auto_proc 是否在跑，更新按钮状态。"""
        running = (self._auto_proc is not None
                   and self._auto_proc.poll() is None)
        if not hasattr(self, "btn_farm"):
            return
        state = "disabled" if running else "normal"
        try:
            self.btn_farm.config(state=state)
            self.btn_seq.config(state=state)
            self.btn_browser_run.config(state=state)
            self.btn_browser_scan.config(state=state)
            self.btn_fq_water.config(state=state)
            self.btn_fq_redpack.config(state=state)
            self.btn_auto_stop.config(state="normal" if running else "disabled")
        except Exception:
            pass

    def _set_auto_status(self, text, color=UI_FG2):
        try:
            self.auto_status.config(text=text, foreground=color)
        except Exception:
            pass

    # ---- 自动化：列出序列 ----
    def _refresh_seqs(self):
        """读取 click_sequences.json，显示在预览框里。"""
        path = os.path.join(str(PROJECT_DIR), "click_sequences.json")
        lines = []
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            seqs = data.get("sequences", {})
            if not seqs:
                lines.append("（还没有序列）")
            for name, seq in seqs.items():
                steps = seq.get("steps") or []
                desc = seq.get("description", "")
                lines.append("%s  [%d 步]  %s" % (name, len(steps), desc))
                for i, st in enumerate(steps, 1):
                    t = st.get("type", "?")
                    extra = ""
                    if t == "tap":
                        extra = "(%s,%s)" % (st.get("x"), st.get("y"))
                    elif t == "tap_text":
                        extra = "「%s」" % st.get("keyword", "")
                    elif t == "wait":
                        extra = "%ss" % st.get("sec")
                    elif t == "repeat":
                        extra = "x%s" % st.get("times")
                    note = st.get("note", "")
                    lines.append("   %d. %-9s %-22s %s" % (i, t, extra, note))
                lines.append("")
        except FileNotFoundError:
            lines.append("找不到 click_sequences.json")
        except Exception as e:
            lines.append("读取失败: %s" % e)

        try:
            self.txt_seq.configure(state="normal")
            self.txt_seq.delete("1.0", "end")
            self.txt_seq.insert("end", "\n".join(lines))
            self.txt_seq.configure(state="disabled")
        except Exception:
            pass

    # ---- 自动化：打开取点窗口 ----
    def _open_picker(self):
        """调 click_seq.py 的取点界面（独立进程，避免阻塞面板）。"""
        script = os.path.join(str(PROJECT_DIR), "click_seq.py")
        if not os.path.exists(script):
            messagebox.showerror("找不到脚本", script)
            return
        try:
            subprocess.Popen(
                [_python_exe(), "-X", "utf8", script, "record", "新序列"],
                cwd=str(PROJECT_DIR),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self._log("已打开取点窗口，录完记得保存")
        except Exception as e:
            self._log(f"打开取点窗口失败：{e}")

    # ---- 自动化：启动 ----
    def _run_auto(self, kind):
        if self._auto_proc is not None and self._auto_proc.poll() is None:
            messagebox.showinfo("提示", "已有任务在跑，先停止")
            return

        if kind == "farm":
            rounds = (self.var_farm_rounds.get() or "1").strip()
            if not rounds.isdigit():
                messagebox.showerror("参数错误", "轮数必须是数字")
                return
            script = os.path.join(str(PROJECT_DIR), "quark_farm.py")
            args = [_python_exe(), "-X", "utf8", script, "auto", rounds]
            label = f"农场任务（{rounds} 轮）"
        elif kind == "browser":
            script = os.path.join(str(PROJECT_DIR), "miui_browser.py")
            args = [_python_exe(), "-X", "utf8", script, "run"]
            label = "浏览器任务"
        elif kind == "browser_scan":
            script = os.path.join(str(PROJECT_DIR), "miui_browser.py")
            args = [_python_exe(), "-X", "utf8", script, "scan"]
            label = "浏览器任务扫描"
        elif kind == "fq_water":
            script = os.path.join(str(PROJECT_DIR), "fanqie.py")
            args = [_python_exe(), "-X", "utf8", script, "water"]
            label = "番茄：喝水赚金币"
        elif kind == "fq_redpack":
            script = os.path.join(str(PROJECT_DIR), "fanqie.py")
            args = [_python_exe(), "-X", "utf8", script, "redpack"]
            label = "番茄：红包10连开"
        else:
            name = (self.var_seq_name.get() or "").strip()
            if not name:
                messagebox.showerror("参数错误", "序列名不能为空")
                return
            script = os.path.join(str(SCRCPY_DIR), "click_seq.py")
            args = [_python_exe(), "-X", "utf8", script, "run", name]
            label = f"点击序列「{name}」"

        if not os.path.exists(script):
            messagebox.showerror("找不到脚本", script)
            return

        self._log("=" * 40)
        self._log(f"启动 {label}")
        try:
            self._auto_proc = subprocess.Popen(
                args, cwd=str(PROJECT_DIR),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except Exception as e:
            self._log(f"❌ 启动失败: {e}")
            self._auto_proc = None
            return

        self._set_auto_status(f"运行中：{label}", "darkgreen")
        # 浏览器任务也更新自己的状态
        if kind in ("browser", "browser_scan"):
            try:
                self.browser_status.config(text=f"运行中：{label}", foreground="darkgreen")
            except Exception:
                pass
        # 番茄任务状态
        if kind in ("fq_water", "fq_redpack"):
            try:
                self.fanqie_status.config(text=f"运行中：{label}", foreground="darkgreen")
            except Exception:
                pass
        self._sync_auto_state()
        threading.Thread(target=self._read_auto_output,
                         args=(self._auto_proc,), daemon=True).start()

    def _read_auto_output(self, proc):
        """把子进程输出转发到日志区，结束后恢复按钮。"""
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    self.root.after(0, lambda l=line: self._log("  " + l))
        except Exception as e:
            self.root.after(0, lambda err=e: self._log(f"读取输出出错: {err}"))
        finally:
            code = proc.poll()
            self.root.after(0, lambda c=code: self._auto_done(c))

    def _auto_done(self, code):
        self._auto_proc = None
        ok = (code == 0)
        status_text = "已完成" if ok else f"已结束（退出码 {code}）"
        status_color = "darkgreen" if ok else UI_RED
        self._set_auto_status(status_text, status_color)
        try:
            self.browser_status.config(text=status_text, foreground=status_color)
        except Exception:
            pass
        try:
            self.fanqie_status.config(text=status_text, foreground=status_color)
        except Exception:
            pass
        self._log(f"自动化结束，退出码 {code}")
        self._sync_auto_state()

    def _stop_auto(self):
        proc = self._auto_proc
        if proc is None or proc.poll() is not None:
            return
        self._log("正在停止自动化任务...")
        try:
            proc.terminate()
            time.sleep(0.8)
            if proc.poll() is None:
                proc.kill()
        except Exception as e:
            self._log(f"停止失败: {e}")
        self._set_auto_status("已手动停止", UI_RED)
        self._sync_auto_state()
        # 顺带把滑动循环也停了，避免残留
        try:
            if self._swipe_active:
                self._halt_swipe(1.0, "[自动化]")
        except Exception:
            pass

    # ---------------------------------------------------------- 区域叠加层
    # 在投屏窗口上盖一层透明窗，画出固定区域的边框。
    # 关键点（都是之前踩过的坑）：
    #   1. 用 overrideredirect + -transparentcolor 做透明，ttk 没有别的办法
    #   2. 必须加 WS_EX_TRANSPARENT，否则这层会挡住投屏的鼠标操作
    #   3. 按客户区对齐（GetClientRect + ClientToScreen），用 GetWindowRect
    #      会把标题栏算进去，导致整体上移一条标题栏
    #   4. 找窗口要排除控制台窗口（scrcpy 会开一个标题含 MikuPhone 的控制台）

    def _on_overlay_toggle(self):
        """开关切换：立即生效并写配置。"""
        self.var_overlay.set(bool(self.sw_overlay.get()))
        self.cfg["region_overlay"] = bool(self.var_overlay.get())
        save_config(self.cfg)
        if self.cfg["region_overlay"]:
            self._ensure_region_overlay()
        else:
            self._destroy_region_overlay()

    def _ensure_region_overlay(self):
        """创建叠加层窗口。已存在则直接返回。"""
        if self.overlay is not None:
            return
        try:
            top = tk.Toplevel(self.root)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            try:
                top.attributes("-transparentcolor", TRANSPARENT_KEY)
            except Exception:
                pass
            cv = tk.Canvas(top, bg=TRANSPARENT_KEY, highlightthickness=0, bd=0)
            cv.pack(fill="both", expand=True)
            top.update_idletasks()

            # 鼠标穿透 + 不抢焦点，否则会挡住投屏的手势操作
            try:
                hwnd = int(top.wm_frame(), 16)
                u = ctypes.windll.user32
                ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
                u.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                 ex | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
                                 | WS_EX_LAYERED)
            except Exception:
                pass

            self.overlay = top
            self.overlay_canvas = cv
            self._overlay_rect = None
            self._overlay_dirty = True
            self._overlay_gen = getattr(self, "_overlay_gen", 0) + 1
            self._poll_region_overlay()
        except Exception as e:
            self._log(f"区域叠加层启动失败：{e}")
            self.overlay = None

    def _destroy_region_overlay(self):
        if self.overlay is not None:
            try:
                self.overlay.destroy()
            except Exception:
                pass
        self.overlay = None
        self.overlay_canvas = None
        self._overlay_rect = None
        self._overlay_gen = getattr(self, "_overlay_gen", 0) + 1

    def _find_scrcpy_hwnd(self):
        """找投屏窗口句柄（排除控制台类窗口，优先标题精确匹配）。"""
        title = (self.var_title.get() or "MikuPhone").strip().lower()
        u = ctypes.windll.user32
        exact, fuzzy = [], []
        skip_cls = ("console", "cascadia", "windowsterminal", "conhost")

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            if not u.IsWindowVisible(hwnd):
                return True
            n = u.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            low = buf.value.strip().lower()
            if title not in low:
                return True
            cls = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(hwnd, cls, 256)
            if any(k in cls.value.lower() for k in skip_cls):
                return True
            (exact if low == title else fuzzy).append(int(hwnd))
            return True

        u.EnumWindows(cb, 0)
        for hwnd in (exact + fuzzy):
            rc = wintypes.RECT()
            if u.GetClientRect(hwnd, ctypes.byref(rc)):
                if rc.right - rc.left >= 80 and rc.bottom - rc.top >= 80:
                    return hwnd
        return 0

    def _scrcpy_rect(self):
        """投屏画面区的屏幕矩形（不含标题栏）。"""
        hwnd = self._find_scrcpy_hwnd()
        if not hwnd:
            return None
        u = ctypes.windll.user32
        rc = wintypes.RECT()
        if not u.GetClientRect(hwnd, ctypes.byref(rc)):
            return None
        pt = wintypes.POINT(0, 0)
        if not u.ClientToScreen(hwnd, ctypes.byref(pt)):
            return None
        w, h = rc.right - rc.left, rc.bottom - rc.top
        if w < 80 or h < 80:
            return None
        return int(pt.x), int(pt.y), int(w), int(h)

    def _poll_region_overlay(self):
        """跟随投屏窗口位置，并按需重绘。"""
        gen = getattr(self, "_overlay_gen", 0)
        if self.overlay is None:
            return
        if not self.cfg.get("region_overlay"):
            try:
                self.overlay.withdraw()
            except Exception:
                pass
        else:
            rect = self._scrcpy_rect()
            if rect is None:
                try:
                    self.overlay.withdraw()
                except Exception:
                    pass
            else:
                moved = rect != getattr(self, "_overlay_rect", None)
                if moved:
                    self._overlay_rect = rect
                    x, y, w, h = rect
                    try:
                        self.overlay.geometry(f"{w}x{h}+{x}+{y}")
                        self.overlay.deiconify()
                    except Exception:
                        pass
                if moved or getattr(self, "_overlay_dirty", False):
                    self._overlay_dirty = False
                    self._paint_region_overlay(rect)
        if gen != getattr(self, "_overlay_gen", 0):
            return
        try:
            self.root.after(200, self._poll_region_overlay)
        except Exception:
            pass

    def _paint_region_overlay(self, rect):
        """在叠加层上画区域边框。"""
        cv = self.overlay_canvas
        if cv is None:
            return
        x, y, w, h = rect
        try:
            cv.delete("all")
            cv.configure(width=w, height=h)
        except Exception:
            return

        reg = _region_of(self.cfg.get("swipe_region"))
        if not reg:
            return

        x1 = int(reg[0] * w)
        y1 = int(reg[1] * h)
        x2 = int(reg[2] * w)
        y2 = int(reg[3] * h)

        # 只画边框，不做遮罩。
        # Canvas 没有真正的 alpha：填实色会把手机画面整个盖住；
        # 用 stipple 网点又会在整个视频上铺一层网格，同样看不下去。
        # 边框 + 四角加重已经足够看清区域范围，不干扰看屏幕。

        # 区域边框：绿色实线 + 四角加重
        cv.create_rectangle(x1, y1, x2, y2, outline="#34c759", width=3)
        L = max(14, int(min(w, h) * 0.04))
        for (cx, cy, dx, dy) in ((x1, y1, 1, 1), (x2, y1, -1, 1),
                                 (x1, y2, 1, -1), (x2, y2, -1, -1)):
            cv.create_line(cx, cy, cx + L * dx, cy, fill="#248a3d", width=5)
            cv.create_line(cx, cy, cx, cy + L * dy, fill="#248a3d", width=5)

        # 中心提示
        cv.create_text((x1 + x2) // 2, (y1 + y2) // 2,
                       text="滑动区域", fill="#248a3d",
                       font=(UI_FONT, 10, "bold"))

    def _sync_region_overlay(self):
        """区域变化时标记重绘。"""
        self._overlay_dirty = True

    def _region_clear(self):
        self.cfg["swipe_region"] = None
        save_config(self.cfg)
        self._log("固定区域已清除，恢复全屏滑动")
        self._region_redraw()
        self._sync_region_overlay()

    # ---------------------------------------------------------- 回调
    def _on_size(self, v=None):
        v = int(v if v is not None else self.var_size.get())
        self.var_size.set(v)
        self._set_slider_label(self.sl_size, v)
        self._on_restart_needed()

    def _on_fps(self, v=None):
        v = int(v if v is not None else self.var_fps.get())
        self.var_fps.set(v)
        self._set_slider_label(self.sl_fps, v)
        self._on_restart_needed()

    def _on_br(self, v=None):
        v = int(v if v is not None else self.var_bitrate.get())
        self.var_bitrate.set(v)
        self._set_slider_label(self.sl_br, v)
        self._on_restart_needed()

    def _set_slider_label(self, slider, v):
        """把滑块右侧的数值标签更新一下。"""
        lbl = getattr(slider, "_value_label", None)
        if lbl is not None:
            suffix = getattr(slider, "_suffix", "")
            try:
                lbl.config(text=f"{int(v)}{suffix}")
            except Exception:
                pass

    def _on_opacity(self, v=None):
        v = int(v if v is not None else self.var_opacity.get())
        self.var_opacity.set(v)
        self._set_slider_label(self.sl_op, v)
        self.cfg["opacity"] = v
        self._apply_opacity(v)

    def _set_opacity(self, pct: int):
        self.var_opacity.set(pct)
        if hasattr(self, "sl_op"):
            self.sl_op.set(pct)
        self._set_slider_label(self.sl_op, pct)
        self.cfg["opacity"] = pct
        self._apply_opacity(pct)

    def _apply_opacity(self, pct: int):
        if not self.hwnd:
            self.hwnd = WinOpacity.find_window(self.var_title.get())
        if self.hwnd:
            WinOpacity.set_opacity(self.hwnd, pct)

    def _log(self, msg: str):
        """往日志区追加一行。

        日志框是只读的（防止误改），插入前必须临时解锁。
        同时限制总行数，长时间挂机不会把内存吃满。
        """
        ts = time.strftime("%H:%M:%S")
        try:
            was_normal = str(self.txt_log.cget("state")) == "normal"
            if not was_normal:
                self.txt_log.configure(state="normal")
            self.txt_log.insert("end", f"[{ts}] {msg}\n")
            # 超过 2000 行就裁掉最老的，避免无限增长
            lines = int(self.txt_log.index("end-1c").split(".")[0])
            if lines > 2000:
                self.txt_log.delete("1.0", f"{lines - 2000}.0")
            if not was_normal:
                self.txt_log.configure(state="disabled")
            self.txt_log.see("end")
        except Exception:
            pass

    # ---------------------------------------------------------- 循环滑动
    def _on_swipe_pct(self, v=None):
        v = int(v if v is not None else self.var_swipe_pct.get())
        self.var_swipe_pct.set(v)
        self._set_slider_label(self.scale_swipe_pct, v)
        # 距离变了，「区域够不够装」的提示也要跟着更新
        if hasattr(self, "lbl_region"):
            self._region_redraw()

    def _selected_serial(self):
        """下拉框选中的设备序列号；选“自动”或为空时返回空串。"""
        sel = getattr(self, "var_device", None)
        if sel is None:
            return ""
        value = (sel.get() or "").strip()
        # 第一项是“自动”，其余显示成 "型号 (序列号)"
        if not value or value.startswith("自动"):
            return ""
        m = re.search(r"\(([^()]+)\)\s*$", value)
        return m.group(1).strip() if m else value

    def _swipe_target_serial(self):
        """循环滑动用哪个设备。"""
        return self._selected_serial()

    def _jittered_swipe(self, frm, to, pos_jitter, gesture_ms, gesture_jitter_ms, screen):
        """在基准起止点附近做随机偏移，并随机化手势时长。

        人手不会每次都从同一个像素出发、用同样的速度划同样的距离；
        每次重新采样可以避免轨迹过于规律。
        """
        width, height = screen
        pj = max(0, int(pos_jitter))
        if pj > 0:
            frm = (min(width - 2, max(2, frm[0] + random.randint(-pj, pj))),
                   min(height - 2, max(2, frm[1] + random.randint(-pj, pj))))
            to = (min(width - 2, max(2, to[0] + random.randint(-pj // 2, pj // 2))),
                  min(height - 2, max(2, to[1] + random.randint(-pj // 2, pj // 2))))
        gj = max(0, int(gesture_jitter_ms))
        duration = max(50, int(gesture_ms) + (random.randint(-gj, gj) if gj > 0 else 0))
        return frm, to, duration

    def _swipe_geometry(self, width, height):
        """按方向和百分比算出起止点。"""
        direction = self.var_swipe_dir.get()
        pct = min(90, max(5, int(self.var_swipe_pct.get()))) / 100
        span = height if direction in ("up", "down") else width
        travel = int(span * pct)
        cx, cy = width // 2, height // 2
        half = travel // 2
        if direction == "up":
            frm, to = (cx, cy + half), (cx, cy - half)
        elif direction == "down":
            frm, to = (cx, cy - half), (cx, cy + half)
        elif direction == "left":
            frm, to = (cx + half, cy), (cx - half, cy)
        else:
            frm, to = (cx - half, cy), (cx + half, cy)
        # 夹到屏幕内，避免长距离滑出面板
        clamp = lambda p: (min(width - 2, max(2, p[0])), min(height - 2, max(2, p[1])))
        return clamp(frm), clamp(to), travel

    def _swipe_start(self):
        if self._swipe_active:
            messagebox.showinfo("提示", "滑动循环已经在运行")
            return

        try:
            interval = max(1.0, float(self.var_swipe_interval.get() or 30))
        except ValueError:
            messagebox.showerror("参数错误", "间隔必须是数字")
            return
        try:
            jitter_ms = max(0, min(10000, int(float(self.var_swipe_jitter.get() or 0))))
        except ValueError:
            messagebox.showerror("参数错误", "抖动必须是数字（毫秒）")
            return
        try:
            pos_jitter = max(0, min(400, int(float(self.var_swipe_pos_jitter.get() or 0))))
        except ValueError:
            messagebox.showerror("参数错误", "起点偏移必须是数字（像素）")
            return
        try:
            gesture_ms = max(50, min(2000, int(float(self.var_swipe_gesture.get() or 300))))
        except ValueError:
            messagebox.showerror("参数错误", "手势时长必须是数字（毫秒）")
            return
        try:
            gesture_jitter_ms = max(0, min(500, int(float(self.var_swipe_gesture_jitter.get() or 0))))
        except ValueError:
            messagebox.showerror("参数错误", "手势时长抖动必须是数字（毫秒）")
            return

        count_text = (self.var_swipe_count.get() or "").strip()
        minutes_text = (self.var_swipe_minutes.get() or "").strip()
        max_count = None
        deadline = None
        try:
            if count_text:
                max_count = max(1, int(count_text))
            if minutes_text:
                deadline = time.time() + max(1.0, float(minutes_text)) * 60
        except ValueError:
            messagebox.showerror("参数错误", "次数和时长必须是数字")
            return

        if max_count is None and deadline is None:
            if not messagebox.askyesno(
                    "确认",
                    "次数和时长都没设，会一直滑到你点「停止滑动」。\n\n继续吗？"):
                return

        serial = self._swipe_target_serial()
        try:
            r = run_hidden([str(ADB_EXE), *(('-s', serial) if serial else ()), 'shell', 'wm', 'size'],
                               capture_output=True, text=True, timeout=15,
                               encoding='utf-8', errors='replace')
            m = re.search(r'(\d+)\s*x\s*(\d+)', r.stdout or '')
            width, height = (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)
        except Exception:
            width, height = 1080, 2400

        frm, to, travel = self._swipe_geometry(width, height)
        direction = self.var_swipe_dir.get()

        self.cfg.update({
            "swipe_direction": direction,
            "swipe_percent": int(self.var_swipe_pct.get()),
            "swipe_interval": interval,
            "swipe_jitter_ms": jitter_ms,
            "swipe_count": count_text,
            "swipe_minutes": minutes_text,
            "swipe_pos_jitter": pos_jitter,
            "swipe_gesture_ms": gesture_ms,
            "swipe_gesture_jitter_ms": gesture_jitter_ms,
        })
        save_config(self.cfg)

        # 不新建线程：把任务交给常驻的工作线程，只翻转“该不该滑”的标记。
        self._swipe_job = {
            "serial": serial,
            "frm": frm,
            "to": to,
            "interval": interval,
            "jitter_ms": jitter_ms,
            "max_count": max_count,
            "deadline": deadline,
            "pos_jitter": pos_jitter,
            "gesture_ms": gesture_ms,
            "gesture_jitter_ms": gesture_jitter_ms,
            "screen": (width, height),
            "region": _region_of(self.cfg.get("swipe_region")),
            "done": 0,
            "started": time.time(),
        }
        self._swipe_cancel.clear()
        self._swipe_active = True
        self._swipe_done = 0
        self._swipe_fails = 0
        self._swipe_wake.set()

        self._sync_ui_state()
        self._log(f"开始循环滑动：{direction}，{travel}px，起点{frm} 终点{to}")
        self._log(f"  间隔 {interval:g}s" + (f" + 0~{jitter_ms}ms 随机" if jitter_ms > 0 else "（固定）"))
        limit = []
        if max_count is not None:
            limit.append(f"{max_count} 次")
        if deadline is not None:
            limit.append(f"{minutes_text} 分钟")
        self._log(f"  上限：{'或'.join(limit) if limit else '不限（手动停）'}")
        reg = _region_of(self.cfg.get("swipe_region"))
        if reg:
            self._log(f"  固定区域：x {reg[0]:.0%}~{reg[2]:.0%}，y {reg[1]:.0%}~{reg[3]:.0%}")
        else:
            self._log("  固定区域：未设置（全屏）")
        self.lbl_swipe.config(text="运行中...", foreground="darkgreen")
        self._sync_tray_swipe()

    def _swipe_loop(self):
        """常驻滑动线程：始终存活，靠 _swipe_active 决定干不干活。

        这样反复启停不会创建/销毁线程，也不会留下后台残留。
        收尾（恢复按钮、写日志）只在这一处做，避免各分支漏掉界面更新。
        """
        while not self._swipe_quit.is_set():
            if not self._swipe_active:
                # 空闲时阻塞，直到有人叫醒（点开始或退出）
                self._swipe_wake.wait(0.5)
                self._swipe_wake.clear()
                continue

            job = self._swipe_job
            if job is None:
                self._swipe_active = False
                continue

            reason = None
            try:
                reason = self._swipe_tick(job)
            except Exception as e:
                self.root.after(0, lambda err=e: self._log(f"滑动循环出错：{err}"))
                self._swipe_active = False
                reason = "出错"
            finally:
                # 不论正常结束、被停止还是出错，都回到“空闲”并刷新界面
                if not self._swipe_active:
                    done = job.get("done", 0)
                    started = job.get("started", time.time())
                    elapsed = int(time.time() - started)
                    if reason is None:
                        reason = "已停止" if self._swipe_cancel.is_set() else "结束"
                    self.root.after(0, lambda d=done, s=elapsed, r=reason:
                                    self._swipe_finished(d, s, r))

    def _swipe_tick(self, job):
        """执行一次滑动，然后分片等待到下一次。

        返回结束原因；返回时若把 _swipe_active 置为 False，循环会负责收尾。
        """
        cancel = self._swipe_cancel
        if cancel.is_set():
            self._swipe_active = False
            return "已停止"
        if job["max_count"] is not None and job["done"] >= job["max_count"]:
            self._swipe_active = False
            return "达到次数"
        if job["deadline"] is not None and time.time() >= job["deadline"]:
            self._swipe_active = False
            return "达到时长"

        adb_cmd = [str(ADB_EXE), *(('-s', job["serial"]) if job["serial"] else ())]
        # 每次滑动都重新算起止点和时长，让轨迹不像机器
        frm, to, gesture = self._jittered_swipe(
            job["frm"], job["to"], job["pos_jitter"],
            job["gesture_ms"], job["gesture_jitter_ms"], job["screen"])
        # 若设了固定区域，把起止点收进去（优先平移，装不下才缩短）
        if job.get("region"):
            orig_len = ((to[0] - frm[0]) ** 2 + (to[1] - frm[1]) ** 2) ** 0.5
            frm, to, moved = clamp_to_region(
                frm, to, job["region"], job["screen"][0], job["screen"][1])
            new_len = ((to[0] - frm[0]) ** 2 + (to[1] - frm[1]) ** 2) ** 0.5
            if moved and not job.get("_region_warned"):
                job["_region_warned"] = True
                # 缩短太多会导致翻不动页，必须明确告诉用户，
                # 否则只会看到「日志说滑了但屏幕不动」，无从判断原因。
                if orig_len > 1 and new_len < orig_len * 0.95:
                    pct = new_len / orig_len * 100
                    self.root.after(0, lambda a=new_len, b=orig_len, p=pct:
                                    self._warn_region_short(a, b, p))
                else:
                    self.root.after(0, lambda: self._log(
                        "  已按固定区域平移起止点（滑动长度不变）"))
        try:
            r = run_hidden(
                [*adb_cmd, 'shell', 'input', 'swipe',
                 str(frm[0]), str(frm[1]), str(to[0]), str(to[1]), str(gesture)],
                capture_output=True, timeout=25)
            rc = r.returncode
            err = (r.stderr or b"")
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
        except Exception as e:
            rc, err = -1, str(e)

        # 失败不能当成功：设备断开、adb 被杀、权限不足都会让 swipe 返回非零。
        # 以前不检查返回码，界面会显示「第 200 次滑动完成」而实际一次没滑成。
        if rc != 0:
            self._swipe_fails += 1
            fails = self._swipe_fails
            msg = (err or "").strip().splitlines()
            detail = msg[0] if msg else f"返回码 {rc}"
            self.root.after(0, lambda d=detail, f=fails: self._on_swipe_failed(d, f))
            if fails >= 3:
                self._swipe_active = False
                return "连续失败"
            # 失败不计数，但照常等一个间隔再试
            self.root.after(0, lambda: self.lbl_swipe.config(
                text=f"滑动失败（连续 {fails} 次）", foreground="red"))
        else:
            self._swipe_fails = 0
            self._swipe_done += 1
            job["done"] += 1
            n = job["done"]
            self.root.after(0, lambda: self.lbl_swipe.config(
                text=f"运行中... 已滑 {n} 次", foreground="darkgreen"))
            self.root.after(0, lambda: self._log(f"  第 {n} 次滑动完成"))
            self.root.after(0, self._sync_tray_swipe)

        if job["max_count"] is not None and job["done"] >= job["max_count"]:
            self._swipe_active = False
            return "达到次数"
        if job["deadline"] is not None and time.time() >= job["deadline"]:
            self._swipe_active = False
            return "达到时长"

        # 抖动以毫秒计，起点是间隔秒数
        wait_ms = job["interval"] * 1000
        if job["jitter_ms"] > 0:
            wait_ms += random.randint(0, job["jitter_ms"])
        until = time.time() + wait_ms / 1000.0
        # 分片等待，让“停止”最多 50ms 内生效
        while time.time() < until and not cancel.is_set():
            remain = until - time.time()
            if remain <= 0:
                break
            cancel.wait(min(0.05, remain))

        if cancel.is_set():
            self._swipe_active = False
            return "已停止"
        return None

    def _warn_region_short(self, new_len, orig_len, pct):
        """固定区域把滑动距离缩短了，明确告知。

        距离不足会导致「日志说滑了但屏幕不动」，用户无从判断原因。
        阈值取屏幕高度的 20%：低于这个数大部分列表不会翻页。
        """
        sw, sh = self._phone_size()
        ratio = new_len / max(1, sh)
        if ratio < 0.20:
            self._log(f"  ⚠️ 固定区域太小：滑动长度 {orig_len:.0f}px → {new_len:.0f}px"
                      f"（只剩 {pct:.0f}%）")
            self._log(f"  ⚠️ 实际行程仅占屏幕 {ratio:.0%}，很可能翻不动页。"
                      f"建议把「距离」调小，或把区域画大一些")
            try:
                self.lbl_swipe.config(
                    text=f"⚠️ 区域太小，行程仅 {new_len:.0f}px", foreground=UI_RED)
            except Exception:
                pass
        else:
            # 只是略有缩短，说明区域装不下但还够用，不必报警
            self._log(f"  已按固定区域缩短滑动长度 {orig_len:.0f}px → {new_len:.0f}px"
                      f"（{pct:.0f}%）")
        self._sync_ui_state()

    def _region_capacity(self):
        """当前区域能容纳的最大滑动距离（主轴方向），返回 (像素, 占屏幕比例)。

        区域无限制时返回 (None, None)。
        """
        reg = _region_of(self.cfg.get("swipe_region"))
        if not reg:
            return None, None
        sw, sh = self._phone_size()
        direction = self.var_swipe_dir.get() if hasattr(self, "var_swipe_dir") else "up"
        if direction in ("up", "down"):
            span = (reg[3] - reg[1]) * sh
            base = sh
        else:
            span = (reg[2] - reg[0]) * sw
            base = sw
        return span, span / max(1, base)

    def _region_capacity_text(self):
        """区域容量 + 当前距离是否装得下，给界面用。"""
        span, ratio = self._region_capacity()
        if span is None:
            return "未设置（全屏滑动）"
        reg = _region_of(self.cfg.get("swipe_region"))
        direction = self.var_swipe_dir.get() if hasattr(self, "var_swipe_dir") else "up"
        axis = "高" if direction in ("up", "down") else "宽"

        # 当前「距离」设定想滑多远？超过区域容量就会被缩短
        sw, sh = self._phone_size()
        try:
            pct = int(self.var_swipe_pct.get()) / 100.0
        except Exception:
            pct = 0.6
        base = sh if direction in ("up", "down") else sw
        want = base * pct

        head = (f"区域 x {reg[0]:.0%}~{reg[2]:.0%}，y {reg[1]:.0%}~{reg[3]:.0%}"
                f"\n最多可滑 {span:.0f}px（约 {ratio:.0%} 屏幕{axis}）")
        if want > span:
            self._region_warn = True
            return head + f"\n⚠️ 距离设 {want:.0f}px 装不下，会被缩到 {span:.0f}px"
        self._region_warn = False
        return head

    def _on_swipe_failed(self, detail, fails):
        """滑动失败的回调（GUI 线程）。"""
        self._log(f"  ❌ 滑动失败（连续 {fails} 次）：{detail}")
        if fails >= 3:
            self._log("  连续失败 3 次，自动停止滑动")
        self._sync_ui_state()

    def _swipe_finished(self, done, elapsed, reason):
        self._swipe_active = False
        # 清掉任务快照，避免托盘菜单继续读上一轮的 done 计数
        self._swipe_job = None
        self._swipe_fails = 0
        self.lbl_swipe.config(
            text=f"已停止（{done} 次 / {elapsed} 秒 / {reason}）", foreground="gray")
        self._log(f"滑动结束：{done} 次，用时 {elapsed} 秒，原因：{reason}")
        self._sync_ui_state()
        self._sync_tray_swipe()

    def _swipe_stop(self):
        self._swipe_cancel.set()
        self._log("正在停止滑动...")

    def _wait_swipe_stopped(self, timeout=1.0):
        """等滑动线程真正停下。安全停止前必须先等，否则它会把 adb 又拉起来。"""
        deadline = time.time() + timeout
        while self._swipe_active and time.time() < deadline:
            time.sleep(0.02)
        return not self._swipe_active

    # ---------------------------------------------------------- 设备
    def _check_device(self):
        def run():
            try:
                r = run_hidden([str(ADB_EXE), "devices"], capture_output=True,
                                   text=True, timeout=15, encoding="utf-8", errors="replace")
                lines = [l.strip() for l in r.stdout.splitlines()
                         if l.strip() and "List of" not in l and "daemon" not in l and "*" not in l]
                if lines:
                    dev = lines[0]
                    self.root.after(0, lambda d=dev: self._set_device_state(
                        True, f"✅ {d}", "darkgreen"))
                    # 设备有变化时同步刷新下拉框，避免选着已拔掉的设备
                    self.root.after(0, self._refresh_devices)
                else:
                    self.root.after(0, lambda: self._set_device_state(
                        False, "❌ 未检测到设备（请插 USB 并开启调试）", "red"))
            except Exception as e:
                self.root.after(0, lambda err=e: self._set_device_state(
                    False, f"❌ adb 出错: {err}", "red"))
        threading.Thread(target=run, daemon=True).start()

    def _list_devices(self):
        """打印设备列表。放后台线程，避免 adb 慢时卡住界面。"""
        self._log("--- adb devices ---")

        def run():
            try:
                r = run_hidden([str(ADB_EXE), "devices", "-l"], capture_output=True,
                               text=True, timeout=15, encoding="utf-8", errors="replace")
                for line in (r.stdout or "").splitlines():
                    if line.strip():
                        lp = line.strip()
                        self.root.after(0, lambda l=lp: self._log(f"  {l}"))
            except Exception as e:
                self.root.after(0, lambda err=e: self._log(f"  失败: {err}"))
        threading.Thread(target=run, daemon=True).start()

    def _refresh_devices(self):
        """刷新设备下拉框：第一项恒为“自动”，其余按 adb 列表填充。

        走后台线程：adb 首次连接可能耗时数秒，同步调用会把界面冻住。
        """
        def run():
            items = ["自动"]
            try:
                r = run_hidden([str(ADB_EXE), "devices", "-l"], capture_output=True,
                               text=True, timeout=15, encoding="utf-8", errors="replace")
                for line in (r.stdout or "").splitlines():
                    line = line.strip()
                    if not line or line.startswith("List of") or line.startswith("*"):
                        continue
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    serial, state = parts[0], parts[1]
                    model = ""
                    for p in parts[2:]:
                        if p.startswith("model:"):
                            model = p.split(":", 1)[1]
                            break
                    tag = f"{model} ({serial})" if model else serial
                    if state != "device":
                        tag += f" [{state}]"
                    items.append(tag)
            except Exception as e:
                self.root.after(0, lambda err=e: self._log(f"刷新设备失败：{err}"))
            self.root.after(0, lambda it=items: self._apply_device_list(it))

        threading.Thread(target=run, daemon=True).start()

    def _apply_device_list(self, items):
        """把设备列表写进下拉框（GUI 线程）。"""
        current = self.var_device.get()
        self.cmb_device["values"] = items
        if current not in items:
            self.var_device.set(items[0])
        self._log(f"设备列表已刷新：{len(items) - 1} 台")
        # 刷新成功且确实有设备，就说明 adb 已就绪，解除「安全停止」锁定。
        # 按钮上写着「点刷新重新连接」，那这一步必须真的能解锁，
        # 否则 _safe_stopped 一旦置位就成了只能重启面板的死锁。
        if len(items) > 1 and self._safe_stopped:
            self._safe_stopped = False
            self._log("设备已重新连接，可以再次启动 scrcpy")
        self._sync_ui_state()

    def _set_swipe_inputs_enabled(self, enabled: bool):
        """滑动运行中锁住参数输入，避免改了以为生效。

        方向单选与距离滑块也必须锁：它们直接决定起止点，
        运行中允许改却不会生效，比锁住更容易让人困惑。
        """
        state = "normal" if enabled else "disabled"
        widgets = [getattr(self, "spn_swipe_interval", None),
                   getattr(self, "spn_swipe_jitter", None),
                   getattr(self, "spn_swipe_pos_jitter", None),
                   getattr(self, "spn_swipe_gesture", None),
                   getattr(self, "spn_swipe_gesture_jitter", None),
                   getattr(self, "ent_swipe_count", None),
                   getattr(self, "ent_swipe_minutes", None),
                   getattr(self, "scale_swipe_pct", None)]
        widgets.extend(getattr(self, "swipe_dir_radios", []) or [])
        widgets.append(getattr(self, "seg_dir", None))
        for widget in widgets:
            if widget is not None:
                try:
                    widget.config(state=state)
                except Exception:
                    pass

    def _update_scrcpy_buttons(self, running: bool):
        """兼容旧调用点：统一交给 _sync_ui_state 推导真实状态。

        以前这里是三个按钮各设一次，谁改了状态就得记得再调一次，
        漏一处界面就卡住。现在只做转发，规则集中在 _sync_ui_state。
        """
        self._sync_ui_state()

    # ---------------------------------------------------------- 状态机
    def _sync_ui_state(self):
        """唯一的控件状态推导处。

        不缓存状态，每次调用都从真实来源重新算：
          - scrcpy 是否在跑（proc.poll()）
          - 滑动是否在进行（_swipe_active）
          - 是否刚做过安全停止（adb 已释放，需刷新设备才能再启动）
          - 是否有耗时操作在跑（_busy）
        因此任何一条路径即使漏了刷新，下一轮轮询（1 秒）也会自动纠正。
        """
        if self._really_quit:
            return

        running = bool(self.proc and self.proc.poll() is None)
        swiping = bool(self._swipe_active)
        busy = bool(self._busy)
        blocked = self._safe_stopped and not running
        # 安全停止后设备未刷新，此时启动大概率失败，所以禁用
        can_start = (not running) and (not busy) and (not blocked)
        can_stop = running and (not busy)
        can_safe = running and (not busy)

        def set_state(widget, normal: bool, disabled_state="disabled"):
            if widget is None:
                return
            try:
                widget.config(state="normal" if normal else disabled_state)
            except Exception:
                pass

        set_state(self.btn_start, can_start)
        set_state(self.btn_stop, can_stop)
        set_state(self.btn_safe, can_safe)

        # 滑动相关：运行中锁住全部参数输入，避免改了以为生效
        editable = (not swiping) and (not busy)
        set_state(self.btn_swipe_start, editable)
        set_state(self.btn_swipe_stop, swiping)
        self._set_swipe_inputs_enabled(editable)

        # 设备下拉框与刷新：scrcpy 运行中或耗时操作中不允许改
        dev_editable = (not running) and (not busy)
        if self.cmb_device is not None:
            try:
                self.cmb_device.config(state="readonly" if dev_editable else "disabled")
            except Exception:
                pass
        set_state(self.btn_refresh, dev_editable)

        # 状态行文字
        if busy:
            text, color = "scrcpy: 处理中...", "orange"
        elif self._safe_stopped and not running:
            text, color = "scrcpy: 已安全停止（可拔线）", "darkgreen"
        elif running:
            text = "scrcpy: 运行中" if self.hwnd else "scrcpy: 启动中..."
            color = "darkgreen" if self.hwnd else "orange"
        else:
            text, color = "scrcpy: 未运行", "gray"
        try:
            self.lbl_run.config(text=text, foreground=color)
        except Exception:
            pass

        # 设备状态行
        try:
            self.lbl_device.config(text=self._device_text, foreground=self._device_color)
        except Exception:
            pass

    def _ui_tick(self):
        """每秒一次：兜底刷新控件 + 发现 scrcpy 被外部关闭。"""
        if self._really_quit:
            return
        proc = self.proc
        if proc is not None and proc.poll() is not None:
            # scrcpy 自己退出了（崩溃或被外部关掉），把界面收回来
            code = proc.returncode
            self.proc = None
            self.hwnd = 0
            self._log(f"scrcpy 已退出（返回码 {code}），状态已重置")
        self._sync_ui_state()
        if self._really_quit:
            return
        try:
            self._ui_tick_id = self.root.after(1000, self._ui_tick)
        except Exception:
            pass

    def _set_device_state(self, ok, text, color):
        """记录设备状态，下一次 _sync_ui_state 会刷新到界面。

        设备重新就绪时顺手解除「安全停止」锁定：按钮提示用户「点刷新重新连接」，
        那就必须真的能连上。否则 _safe_stopped 一旦置位就再没人清，
        变成只能重启面板的死锁。
        """
        self._device_ok = ok
        self._device_text = text
        self._device_color = color
        if ok and self._safe_stopped:
            self._safe_stopped = False
            self._log("设备已重新连接，可以再次启动 scrcpy")
        self._sync_ui_state()

    # ---------------------------------------------------------- 启动/停止
    def _build_args(self) -> list[str]:
        a = [str(SCRCPY_EXE)]
        # 下拉框选了具体设备就带上 --serial，否则 scrcpy 自己用唯一设备
        serial = self._selected_serial()
        if serial:
            a += ["--serial", serial]
        a += ["--max-size", str(int(self.var_size.get()))]
        a += ["--max-fps", str(int(self.var_fps.get()))]
        a += ["--video-bit-rate", f"{int(self.var_bitrate.get())}M"]
        a += ["--window-title", self.var_title.get() or "MikuPhone"]

        if self.var_top.get():
            a.append("--always-on-top")
        if self.var_borderless.get():
            a.append("--window-borderless")
        if self.var_screenoff.get():
            a.append("--turn-screen-off")
        if self.var_stayawake.get():
            a.append("--stay-awake")
        if self.var_noaudio.get():
            a.append("--no-audio")
        if self.var_nocontrol.get():
            a.append("--no-control")
        if self.var_touches.get():
            a += ["--show-touches"]

        x = self.var_x.get().strip()
        y = self.var_y.get().strip()
        if x:
            a += ["--window-x", x]
        if y:
            a += ["--window-y", y]

        return a

    def _on_restart_needed(self):
        """选项变化 → 取消旧定时器，防抖后自动重启"""
        if self._restart_timer:
            try:
                self.root.after_cancel(self._restart_timer)
            except Exception:
                pass
            self._restart_timer = None

        if not self.var_autorestart.get():
            self._log("选项已变更，需重新点「启动」才生效")
            return

        if not (self.proc and self.proc.poll() is None):
            return  # 没在运行，不用重启

        self._restart_timer = self.root.after(800, self._do_restart)

    def _do_restart(self):
        """执行重启。

        原来这里直接 time.sleep(0.4) 停 400ms，GUI 会卡一下；改动频繁时
        叠加起来很明显。改成后台线程做等待，主线程只更新状态。
        """
        self._restart_timer = None
        if not (self.proc and self.proc.poll() is None):
            return
        self._log("选项已变更，正在重启 scrcpy...")

        def worker():
            # 直接调阻塞版：这里本来就在后台线程，_stop() 会另起线程反而乱
            self._stop_blocking()
            time.sleep(0.4)
            self.root.after(0, self._start)

        threading.Thread(target=worker, daemon=True).start()

    def _start(self):
        if self.proc and self.proc.poll() is None:
            messagebox.showinfo("提示", "scrcpy 已经在运行")
            return

        args = self._build_args()
        self._log("启动: " + " ".join(args))
        self.cfg.update({
            "max_size": int(self.var_size.get()),
            "max_fps": int(self.var_fps.get()),
            "bit_rate": int(self.var_bitrate.get()),
            "window_title": self.var_title.get(),
            "opacity": int(self.var_opacity.get()),
            "always_on_top": self.var_top.get(),
            "borderless": self.var_borderless.get(),
            "turn_screen_off": self.var_screenoff.get(),
            "stay_awake": self.var_stayawake.get(),
            "no_audio": self.var_noaudio.get(),
            "no_control": self.var_nocontrol.get(),
            "show_touches": self.var_touches.get(),
            "window_x": self.var_x.get(),
            "window_y": self.var_y.get(),
            "minimize_to_tray": self.var_tray.get(),
            "auto_restart": self.var_autorestart.get(),
        })
        save_config(self.cfg)

        try:
            self.proc = subprocess.Popen(
                args,
                cwd=str(SCRCPY_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as e:
            self._log(f"❌ 启动失败: {e}")
            messagebox.showerror("启动失败", str(e))
            return

        self._sync_ui_state()

        # 读输出
        threading.Thread(target=self._read_output, daemon=True).start()
        # 等窗口出现后应用透明度
        self.watch_stop.clear()
        threading.Thread(target=self._watch_window, daemon=True).start()

    def _read_output(self):
        if not self.proc or not self.proc.stdout:
            return
        for line in self.proc.stdout:
            line = line.rstrip()
            if line:
                self.root.after(0, lambda l=line: self._log(l))

    def _watch_window(self):
        """等窗口出现，应用透明度。

        优先按 pid 找窗口：用户改了「窗口标题」也不影响。
        只在 pid 找不到时才退回按标题搜索（兼容老行为）。
        """
        title = self.var_title.get() or "MikuPhone"
        for _ in range(40):   # 最多等 20 秒
            if self.watch_stop.is_set():
                return
            hwnd = 0
            if self.proc is not None:
                hwnd = WinOpacity.find_window_by_pid(self.proc.pid)
            if not hwnd:
                hwnd = WinOpacity.find_window(title)
            if hwnd:
                self.hwnd = hwnd
                time.sleep(0.6)
                pct = int(self.var_opacity.get())
                ok = WinOpacity.set_opacity(hwnd, pct)
                self.root.after(0, lambda h=hwnd, p=pct, o=ok: self._log(
                    f"窗口已找到 hwnd={h}，透明度 {p}% {'✅' if o else '❌'}"))
                self.root.after(0, self._sync_ui_state)
                return
            time.sleep(0.5)
        self.root.after(0, lambda: self._log("⚠️ 没找到 scrcpy 窗口"))

    def _halt_swipe(self, timeout=1.5, tag="[0/4]"):
        """停掉循环滑动并等它真正停下。

        「停止」和「安全停止」都必须先走这一步：scrcpy 停了但滑动还在，
        它会继续每几秒发一次 adb shell input swipe，把刚清理掉的东西又拉起来。
        返回 True 表示已停下。
        """
        if not self._swipe_active:
            return True
        self._log(f"{tag} 停止循环滑动...")
        self._swipe_cancel.set()
        if self._wait_swipe_stopped(timeout):
            self._log("      滑动已停止")
            return True
        self._log(f"      ⚠️ 滑动未在 {timeout:g} 秒内停下")
        return False

    def _safe_stop(self):
        """安全停止：停滑动 + 停 scrcpy + 清转发 + 清手机文件 + 停 adb。

        整个流程放到后台线程，主线程只负责锁按钮和更新状态。
        原来 4 处 time.sleep 跑在 GUI 线程，面板会卡死 4 秒以上。

        最后**不再调用 _check_device()**：它会执行 `adb devices`，
        而 adb 客户端发现 server 不在会自动拉起 daemon——等于把刚释放的
        USB 句柄又占回去，用户以为能拔线其实不能。
        """
        if self._busy:
            return
        if not (self.proc and self.proc.poll() is None):
            # 没在跑就没必要走这套清理（尤其别停掉别人的 adb 服务）
            messagebox.showinfo("提示", "scrcpy 未在运行")
            return

        self._busy = True
        self._sync_ui_state()
        self._log("=" * 40)
        self._log("开始安全停止流程")

        threading.Thread(target=self._safe_stop_worker, daemon=True).start()

    def _safe_stop_worker(self):
        """安全停止的实际步骤（后台线程，不碰 GUI 控件）。"""
        try:
            # 关键：先把滑动停掉，否则它每几秒执行一次 adb shell，
            # 会把下面 kill-server 的结果立刻推翻。
            self._halt_swipe(1.5, "[0/4]")

            self._log("[1/4] 停止 scrcpy...")
            self.watch_stop.set()
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.terminate()
                    time.sleep(1.2)
                    if self.proc.poll() is None:
                        self.proc.kill()
                        time.sleep(0.5)
                    self._log("      scrcpy 已停止")
                except Exception as e:
                    self._log(f"      停止失败: {e}")
            self.proc = None
            self.hwnd = 0

            self._log("[2/4] 清理端口转发...")
            try:
                run_hidden([str(ADB_EXE), "forward", "--remove-all"],
                           capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
                self._log("      已清理")
            except Exception as e:
                self._log(f"      跳过: {e}")

            self._log("[3/4] 清理手机端文件...")
            try:
                run_hidden([str(ADB_EXE), "shell",
                            "rm -f /data/local/tmp/scrcpy-server* 2>/dev/null; echo ok"],
                           capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
                self._log("      已清理")
            except Exception as e:
                self._log(f"      跳过: {e}")

            self._log("[4/4] 停止 adb 服务...")
            try:
                run_hidden([str(ADB_EXE), "kill-server"],
                           capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
                time.sleep(1.5)
                self._log("      adb 服务已停止")
            except Exception as e:
                self._log(f"      跳过: {e}")

            # 复核：这次只查进程表，不碰 adb 客户端（否则又拉起来）
            time.sleep(0.5)
            still = False
            try:
                r = run_hidden(["tasklist", "/FI", "IMAGENAME eq adb.exe"],
                               capture_output=True, text=True, timeout=10,
                               encoding="utf-8", errors="replace")
                still = "adb.exe" in (r.stdout or "").lower()
            except Exception:
                pass

            if still:
                self._log("⚠️ adb 进程仍在，可能无法完全释放")
            else:
                self._log("adb 进程已全部退出")

            self._log("=" * 40)
            self._log("现在可以安全拔掉 USB 线了")
        finally:
            self.root.after(0, self._safe_stop_done)

    def _safe_stop_done(self):
        """安全停止收尾（GUI 线程）。"""
        self._busy = False
        self._safe_stopped = True
        self._device_ok = None
        self._device_text = "已安全停止（点「刷新」重新连接）"
        self._device_color = "gray"
        self._sync_ui_state()
        try:
            messagebox.showinfo(
                "安全停止完成",
                "已停止 scrcpy 并释放 USB 接口。\n\n现在可以安全拔掉 USB 线。\n"
                "（需要再次连接时，点一下「刷新」）",
            )
        except Exception:
            pass

    def _stop_blocking(self):
        """真正的停止动作：先停滑动，再停 scrcpy。

        只能从后台线程调用。以前这段跑在 GUI 线程上，而滑动线程要靠
        root.after 回到 GUI 线程才能把 _swipe_active 置 False——
        两边互相等，结果 _halt_swipe 白白等满 1.5 秒还等不到。
        """
        self.watch_stop.set()
        # 顺序不能反：滑动不依赖 scrcpy 窗口，scrcpy 停了它照样发 adb 命令
        self._halt_swipe(1.5, "[停止]")
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                time.sleep(1)
                if self.proc.poll() is None:
                    self.proc.kill()
            except Exception:
                pass
        self.proc = None
        self.hwnd = 0

    def _stop(self):
        """停止 scrcpy（GUI 入口）。

        用户点「停止」的意图是「这一整套都停下来」，所以必须先结束循环滑动。
        整个过程放到后台线程：等滑动停下需要时间，占着 GUI 线程会卡界面。
        """
        if self._busy:
            return
        self._busy = True
        self._sync_ui_state()

        def worker():
            try:
                self._stop_blocking()
            finally:
                self.root.after(0, self._stop_done)

        threading.Thread(target=worker, daemon=True).start()

    def _stop_done(self):
        """普通停止收尾（GUI 线程）。"""
        self._busy = False
        # 普通停止不算「安全停止」，adb 仍可用，启动按钮应立即可用
        self._safe_stopped = False
        self._sync_ui_state()
        self._log("已停止")

    def _show_window(self):
        """从托盘恢复窗口"""
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(200, lambda: self.root.attributes("-topmost", False))
        except Exception:
            pass

    def _make_tray_icon(self, swiping: bool = False):
        """生成托盘图标（用 PIL 画一个，不依赖外部文件）

        swiping 时在右下角加一个橙红圆点，缩到托盘后也能一眼看出还在滑。
        """
        size = 64
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        pad, r = 4, 10
        d.rounded_rectangle([pad, pad, size - pad, size - pad], radius=r, fill=(31, 41, 55))
        mw, mh = size * 0.42, size * 0.62
        mx, my = (size - mw) / 2, (size - mh) / 2
        d.rounded_rectangle([mx, my, mx + mw, my + mh], radius=4,
                            outline=(96, 165, 250), width=2)
        inner = 3
        d.rounded_rectangle([mx + inner, my + inner, mx + mw - inner, my + mh - inner],
                            radius=3, fill=(59, 130, 246))
        bw = mw * 0.35
        bx = mx + (mw - bw) / 2
        by = my + mh - inner * 2 - 2
        d.rounded_rectangle([bx, by, bx + bw, by + 2], radius=1, fill=(147, 197, 253))
        if swiping:
            # 白描边 + 橙红实心，深色任务栏上也能看清
            cr = 9
            cx, cy = size - cr - 3, size - cr - 3
            d.ellipse([cx - cr - 2, cy - cr - 2, cx + cr + 2, cy + cr + 2],
                      fill=(255, 255, 255))
            d.ellipse([cx - cr, cy - cr, cx + cr, cy + cr], fill=(249, 115, 22))
        return img

    def _tray_swipe_count(self) -> int:
        """累计完成次数。读独立字段，任务结束后也保留最后的计数。"""
        return int(self._swipe_done)

    def _sync_tray_swipe(self):
        """把滑动状态同步到托盘图标、悬停文字和菜单项。

        只在 GUI 线程调用；工作线程请用 root.after(0, ...) 切回来。
        """
        if not self.tray:
            return
        swiping = self._swipe_active
        n = self._tray_swipe_count()
        try:
            self.tray.icon = self._make_tray_icon(swiping)
        except Exception:
            pass
        try:
            self.tray.title = (f"scrcpy 控制面板 — 滑动中（{n} 次）" if swiping
                               else "scrcpy 控制面板")
        except Exception:
            pass
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _build_tray_menu(self):
        """托盘菜单。滑动项的文字/可用性用可调用对象动态取值。"""
        def swipe_text(_item):
            if not self._swipe_active:
                return "循环滑动：未运行"
            return f"循环滑动：运行中（已滑 {self._tray_swipe_count()} 次）— 点击停止"

        def swipe_enabled(_item):
            return self._swipe_active

        def on_swipe_stop(icon, item):
            self.root.after(0, self._swipe_stop)

        def on_show(icon, item):
            self.root.after(0, self._show_window)

        def on_toggle(icon, item):
            self.root.after(0, self._toggle_scrcpy)

        def on_quit(icon, item):
            self.root.after(0, self._quit)

        return pystray.Menu(
            pystray.MenuItem("显示面板", on_show, default=True),
            pystray.MenuItem("启动/停止 scrcpy", on_toggle),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(swipe_text, on_swipe_stop, enabled=swipe_enabled),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", on_quit),
        )

    def _start_tray(self):
        if not HAS_TRAY or self.tray:
            return
        try:
            self.tray = pystray.Icon("scrcpy_panel",
                                     self._make_tray_icon(self._swipe_active),
                                     "scrcpy 控制面板", self._build_tray_menu())
            self.tray_thread = threading.Thread(target=self.tray.run, daemon=True)
            self.tray_thread.start()
            self._sync_tray_swipe()
            self._log("已缩到系统托盘")
        except Exception as e:
            self._log(f"托盘启动失败: {e}")
            self.tray = None

    def _hide_to_tray(self):
        """隐藏窗口，保留托盘"""
        if not self.var_tray.get() or not HAS_TRAY:
            self._quit()
            return
        self._start_tray()
        self.root.withdraw()
        # 滑动还在后台跑时明确提醒一次，防止「看不见就以为停了」
        if self._swipe_active and self.tray:
            try:
                self.tray.notify(
                    f"循环滑动仍在后台进行（已滑 {self._tray_swipe_count()} 次）。"
                    "点托盘图标可停止。",
                    "scrcpy 控制面板")
            except Exception:
                pass

    def _toggle_scrcpy(self):
        """托盘菜单：启停"""
        if self.proc and self.proc.poll() is None:
            self._stop()
        else:
            self._start()

    def _quit(self):
        """真正退出"""
        self._really_quit = True
        # 先让常驻滑动线程退出，否则它可能在窗口销毁后还调用 root.after
        self._swipe_quit.set()
        self._swipe_cancel.set()
        self._swipe_wake.set()
        # 让 show-watcher 线程退出，避免它对已销毁的窗口调用 root.after
        _show_watch_quit.set()
        self._destroy_region_overlay()
        try:
            if getattr(self, "_ui_tick_id", None):
                self.root.after_cancel(self._ui_tick_id)
                self._ui_tick_id = None
        except Exception:
            pass
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None
        # 结束自动化子进程，避免残留
        try:
            if self._auto_proc is not None and self._auto_proc.poll() is None:
                self._auto_proc.terminate()
                time.sleep(0.5)
                if self._auto_proc.poll() is None:
                    self._auto_proc.kill()
        except Exception:
            pass
        self._auto_proc = None

        # 退出时直接走阻塞版：没有 GUI 可等，_stop() 的异步收尾也来不及跑
        try:
            self._stop_blocking()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _on_close(self):
        """点 X：缩到托盘或退出"""
        if self.var_tray.get() and HAS_TRAY:
            self._hide_to_tray()
        else:
            self._quit()


def main():
    # 单实例最先判定：已有实例在跑就把它的窗口叫到前台，本进程不建窗口、
    # 不起线程、不碰 adb。放在路径检查之前，连报错对话框也不会开出第二个。
    if not become_primary_instance():
        return

    if not SCRCPY_EXE.exists():
        messagebox.showerror("错误", f"找不到 scrcpy:\n{SCRCPY_EXE}")
        return
    if not ADB_EXE.exists():
        messagebox.showerror("错误", f"找不到 adb:\n{ADB_EXE}")
        return

    root = tk.Tk()
    panel = Panel(root)
    start_show_watcher(lambda: root.after(0, panel._show_window))
    root.mainloop()


if __name__ == "__main__":
    main()
