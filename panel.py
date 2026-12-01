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
from tkinter import ttk, messagebox

try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except Exception:
    HAS_TRAY = False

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
    "swipe_direction": "up",
    "swipe_percent": 60,
    "swipe_interval": 30,
    "swipe_jitter_ms": 0,
    "swipe_pos_jitter": 0,
    "swipe_gesture_ms": 300,
    "swipe_gesture_jitter_ms": 0,
    "swipe_count": "",
    "swipe_minutes": "",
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


# ============================================================ GUI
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

        root.title("scrcpy 控制面板")
        root.geometry("470x960")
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
        pad = {"padx": 12, "pady": 4}

        # 顶部状态
        top = ttk.LabelFrame(self.root, text="设备状态")
        top.pack(fill="x", **pad)

        row = ttk.Frame(top)
        row.pack(fill="x", padx=10, pady=(6, 2))
        ttk.Label(row, text="设备", width=6).pack(side="left")
        self.var_device = tk.StringVar(value="自动")
        self.cmb_device = ttk.Combobox(row, textvariable=self.var_device,
                                       state="readonly", width=34)
        self.cmb_device.pack(side="left", fill="x", expand=True)
        self.btn_refresh = ttk.Button(row, text="刷新", width=6,
                                      command=self._refresh_devices)
        self.btn_refresh.pack(side="left", padx=(4, 0))

        self.lbl_device = ttk.Label(top, text="检测中...", font=("Consolas", 9))
        self.lbl_device.pack(anchor="w", padx=10, pady=(2, 6))

        self.lbl_run = ttk.Label(top, text="scrcpy: 未运行", foreground="gray")
        self.lbl_run.pack(anchor="w", padx=10, pady=(0, 6))

        # 显示参数
        disp = ttk.LabelFrame(self.root, text="显示")
        disp.pack(fill="x", **pad)

        row = ttk.Frame(disp)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="最大尺寸", width=10).pack(side="left")
        self.var_size = tk.IntVar(value=self.cfg["max_size"])
        ttk.Scale(row, from_=256, to=2400, orient="horizontal",
                  variable=self.var_size, command=self._on_size).pack(side="left", fill="x", expand=True)
        self.lbl_size = ttk.Label(row, text=str(self.cfg["max_size"]), width=6)
        self.lbl_size.pack(side="left")

        row = ttk.Frame(disp)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="帧率上限", width=10).pack(side="left")
        self.var_fps = tk.IntVar(value=self.cfg["max_fps"])
        ttk.Scale(row, from_=10, to=60, orient="horizontal",
                  variable=self.var_fps, command=self._on_fps).pack(side="left", fill="x", expand=True)
        self.lbl_fps = ttk.Label(row, text=str(self.cfg["max_fps"]), width=6)
        self.lbl_fps.pack(side="left")

        row = ttk.Frame(disp)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="码率(Mbps)", width=10).pack(side="left")
        self.var_bitrate = tk.IntVar(value=self.cfg["bit_rate"])
        ttk.Scale(row, from_=1, to=30, orient="horizontal",
                  variable=self.var_bitrate, command=self._on_br).pack(side="left", fill="x", expand=True)
        self.lbl_br = ttk.Label(row, text=str(self.cfg["bit_rate"]), width=6)
        self.lbl_br.pack(side="left")

        # 透明度
        opa = ttk.LabelFrame(self.root, text="窗口透明度（立即生效）")
        opa.pack(fill="x", **pad)

        row = ttk.Frame(opa)
        row.pack(fill="x", padx=10, pady=8)
        self.var_opacity = tk.IntVar(value=self.cfg["opacity"])
        ttk.Scale(row, from_=10, to=100, orient="horizontal",
                  variable=self.var_opacity, command=self._on_opacity).pack(side="left", fill="x", expand=True)
        self.lbl_op = ttk.Label(row, text=f"{self.cfg['opacity']}%", width=6)
        self.lbl_op.pack(side="left")

        row2 = ttk.Frame(opa)
        row2.pack(fill="x", padx=10, pady=(0, 8))
        for pct in (100, 85, 70, 50, 30):
            ttk.Button(row2, text=f"{pct}%", width=6,
                       command=lambda p=pct: self._set_opacity(p)).pack(side="left", padx=2)

        # 选项
        opt = ttk.LabelFrame(self.root, text="选项")
        opt.pack(fill="x", **pad)

        self.var_top = tk.BooleanVar(value=self.cfg["always_on_top"])
        ttk.Checkbutton(opt, text="窗口置顶", variable=self.var_top).grid(row=0, column=0, sticky="w", padx=10, pady=2)

        self.var_borderless = tk.BooleanVar(value=self.cfg["borderless"])
        ttk.Checkbutton(opt, text="无边框", variable=self.var_borderless).grid(row=0, column=1, sticky="w", padx=10, pady=2)

        self.var_screenoff = tk.BooleanVar(value=self.cfg["turn_screen_off"])
        ttk.Checkbutton(opt, text="手机息屏(省电)", variable=self.var_screenoff).grid(row=1, column=0, sticky="w", padx=10, pady=2)

        self.var_stayawake = tk.BooleanVar(value=self.cfg["stay_awake"])
        ttk.Checkbutton(opt, text="保持唤醒", variable=self.var_stayawake).grid(row=1, column=1, sticky="w", padx=10, pady=2)

        self.var_noaudio = tk.BooleanVar(value=self.cfg["no_audio"])
        ttk.Checkbutton(opt, text="不传音频", variable=self.var_noaudio).grid(row=2, column=0, sticky="w", padx=10, pady=2)

        self.var_nocontrol = tk.BooleanVar(value=self.cfg["no_control"])
        ttk.Checkbutton(opt, text="只看不控", variable=self.var_nocontrol).grid(row=2, column=1, sticky="w", padx=10, pady=2)

        self.var_touches = tk.BooleanVar(value=self.cfg["show_touches"])
        ttk.Checkbutton(opt, text="显示触摸点", variable=self.var_touches).grid(row=3, column=0, sticky="w", padx=10, pady=2)

        # ---- 需要重启 scrcpy 才能生效的选项：绑定变更回调 ----
        for var in (self.var_size, self.var_fps, self.var_bitrate):
            var.trace_add("write", lambda *_: self._on_restart_needed())
        for var in (self.var_top, self.var_borderless, self.var_screenoff,
                    self.var_stayawake, self.var_noaudio, self.var_nocontrol,
                    self.var_touches):
            var.trace_add("write", lambda *_: self._on_restart_needed())

        self.var_tray = tk.BooleanVar(value=self.cfg.get("minimize_to_tray", True))
        cb_tray = ttk.Checkbutton(opt, text="关闭时缩到托盘", variable=self.var_tray)
        cb_tray.grid(row=3, column=1, sticky="w", padx=10, pady=2)
        if not HAS_TRAY:
            cb_tray.config(state="disabled")

        # 位置
        pos = ttk.LabelFrame(self.root, text="窗口位置（留空=自动）")
        pos.pack(fill="x", **pad)

        row = ttk.Frame(pos)
        row.pack(fill="x", padx=10, pady=6)
        ttk.Label(row, text="X").pack(side="left")
        self.var_x = tk.StringVar(value=str(self.cfg["window_x"]))
        ttk.Entry(row, textvariable=self.var_x, width=6).pack(side="left", padx=(2, 12))
        ttk.Label(row, text="Y").pack(side="left")
        self.var_y = tk.StringVar(value=str(self.cfg["window_y"]))
        ttk.Entry(row, textvariable=self.var_y, width=6).pack(side="left", padx=2)

        # 标题
        ttl = ttk.LabelFrame(self.root, text="窗口标题")
        ttl.pack(fill="x", **pad)
        self.var_title = tk.StringVar(value=self.cfg["window_title"])
        ttk.Entry(ttl, textvariable=self.var_title).pack(fill="x", padx=10, pady=6)
        # 标题是启动参数（--window-title），改了要重启才生效
        self.var_title.trace_add("write", lambda *_: self._on_restart_needed())

        # 自动重启开关
        rest = ttk.Frame(self.root)
        rest.pack(fill="x", padx=12, pady=(0, 4))
        self.var_autorestart = tk.BooleanVar(value=self.cfg.get("auto_restart", True))
        ttk.Checkbutton(rest, text="改动选项后自动重启 scrcpy（约 2 秒）",
                        variable=self.var_autorestart).pack(anchor="w")

        # ---- 循环滑动 ----
        swipe = ttk.LabelFrame(self.root, text="循环滑动（后台运行，用 adb 执行）")
        swipe.pack(fill="x", **pad)

        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=4)
        ttk.Label(row, text="方向", width=8).pack(side="left")
        self.var_swipe_dir = tk.StringVar(value=self.cfg.get("swipe_direction", "up"))
        dirs = [("上滑（看下面）", "up"), ("下滑（刷新）", "down"),
                ("左滑", "left"), ("右滑", "right")]
        self.swipe_dir_radios = []
        for label, val in dirs:
            rb = ttk.Radiobutton(row, text=label, value=val,
                                 variable=self.var_swipe_dir)
            rb.pack(side="left", padx=(0, 6))
            self.swipe_dir_radios.append(rb)

        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="距离", width=8).pack(side="left")
        self.var_swipe_pct = tk.IntVar(value=self.cfg.get("swipe_percent", 60))
        self.scale_swipe_pct = ttk.Scale(row, from_=10, to=90, orient="horizontal",
                                         variable=self.var_swipe_pct,
                                         command=self._on_swipe_pct)
        self.scale_swipe_pct.pack(side="left", fill="x", expand=True)
        self.lbl_swipe_pct = ttk.Label(row, text=f"{self.cfg.get('swipe_percent', 60)}%", width=6)
        self.lbl_swipe_pct.pack(side="left")

        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="间隔(秒)", width=8).pack(side="left")
        self.var_swipe_interval = tk.StringVar(value=str(self.cfg.get("swipe_interval", 30)))
        self.spn_swipe_interval = ttk.Spinbox(row, from_=1, to=3600, width=6,
                                              textvariable=self.var_swipe_interval)
        self.spn_swipe_interval.pack(side="left", padx=(0, 12))
        ttk.Label(row, text="抖动(毫秒)").pack(side="left")
        self.var_swipe_jitter = tk.StringVar(value=str(self.cfg.get("swipe_jitter_ms", 0)))
        self.spn_swipe_jitter = ttk.Spinbox(row, from_=0, to=10000, increment=50, width=8,
                                            textvariable=self.var_swipe_jitter)
        self.spn_swipe_jitter.pack(side="left", padx=(4, 0))
        ttk.Label(row, text="0-10000", foreground="gray").pack(side="left", padx=(4, 0))

        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="起点偏移", width=8).pack(side="left")
        self.var_swipe_pos_jitter = tk.StringVar(value=str(self.cfg.get("swipe_pos_jitter", 0)))
        self.spn_swipe_pos_jitter = ttk.Spinbox(row, from_=0, to=400, increment=10, width=6,
                                                textvariable=self.var_swipe_pos_jitter)
        self.spn_swipe_pos_jitter.pack(side="left", padx=(0, 4))
        ttk.Label(row, text="px").pack(side="left", padx=(0, 12))
        ttk.Label(row, text="手势时长").pack(side="left")
        self.var_swipe_gesture = tk.StringVar(value=str(self.cfg.get("swipe_gesture_ms", 300)))
        self.spn_swipe_gesture = ttk.Spinbox(row, from_=50, to=2000, increment=10, width=6,
                                             textvariable=self.var_swipe_gesture)
        self.spn_swipe_gesture.pack(side="left", padx=(4, 0))
        ttk.Label(row, text="ms").pack(side="left", padx=(0, 12))
        ttk.Label(row, text="±").pack(side="left")
        self.var_swipe_gesture_jitter = tk.StringVar(
            value=str(self.cfg.get("swipe_gesture_jitter_ms", 0)))
        self.spn_swipe_gesture_jitter = ttk.Spinbox(row, from_=0, to=500, increment=10, width=6,
                                                    textvariable=self.var_swipe_gesture_jitter)
        self.spn_swipe_gesture_jitter.pack(side="left", padx=(4, 0))

        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="次数", width=8).pack(side="left")
        self.var_swipe_count = tk.StringVar(value=str(self.cfg.get("swipe_count", "")))
        self.ent_swipe_count = ttk.Entry(row, textvariable=self.var_swipe_count, width=6)
        self.ent_swipe_count.pack(side="left", padx=(0, 12))
        ttk.Label(row, text="时长(分钟)").pack(side="left")
        self.var_swipe_minutes = tk.StringVar(value=str(self.cfg.get("swipe_minutes", "")))
        self.ent_swipe_minutes = ttk.Entry(row, textvariable=self.var_swipe_minutes, width=6)
        self.ent_swipe_minutes.pack(side="left", padx=(4, 0))
        ttk.Label(row, text="（留空=不限）", foreground="gray").pack(side="left", padx=(6, 0))

        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=(4, 8))
        self.btn_swipe_start = ttk.Button(row, text="开始滑动", command=self._swipe_start)
        self.btn_swipe_start.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.btn_swipe_stop = ttk.Button(row, text="停止滑动", command=self._swipe_stop,
                                         state="disabled")
        self.btn_swipe_stop.pack(side="left")

        self.lbl_swipe = ttk.Label(swipe, text="未运行", foreground="gray")
        self.lbl_swipe.pack(anchor="w", padx=10, pady=(0, 6))

        # 按钮
        btn = ttk.Frame(self.root)
        btn.pack(fill="x", padx=12, pady=12)

        self.btn_start = ttk.Button(btn, text="启动 scrcpy", command=self._start)
        self.btn_start.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.btn_stop = ttk.Button(btn, text="停止", command=self._stop, state="disabled")
        self.btn_stop.pack(side="left", padx=4)

        self.btn_safe = ttk.Button(btn, text="安全停止", command=self._safe_stop,
                                   state="disabled")
        self.btn_safe.pack(side="left", padx=(4, 0))

        ttk.Button(btn, text="设备列表", command=self._list_devices).pack(side="left", padx=(4, 0))

        # 日志
        logf = ttk.LabelFrame(self.root, text="日志")
        logf.pack(fill="both", expand=True, **pad)
        self.txt_log = tk.Text(logf, height=8, font=("Consolas", 8), wrap="word")
        self.txt_log.pack(fill="both", expand=True, padx=6, pady=6)

    # ---------------------------------------------------------- 回调
    def _on_size(self, _=None):
        v = int(self.var_size.get())
        self.lbl_size.config(text=str(v))

    def _on_fps(self, _=None):
        v = int(self.var_fps.get())
        self.lbl_fps.config(text=str(v))

    def _on_br(self, _=None):
        v = int(self.var_bitrate.get())
        self.lbl_br.config(text=str(v))

    def _on_opacity(self, _=None):
        v = int(self.var_opacity.get())
        self.lbl_op.config(text=f"{v}%")
        self.cfg["opacity"] = v
        self._apply_opacity(v)

    def _set_opacity(self, pct: int):
        self.var_opacity.set(pct)
        self.lbl_op.config(text=f"{pct}%")
        self.cfg["opacity"] = pct
        self._apply_opacity(pct)

    def _apply_opacity(self, pct: int):
        if not self.hwnd:
            self.hwnd = WinOpacity.find_window(self.var_title.get())
        if self.hwnd:
            WinOpacity.set_opacity(self.hwnd, pct)

    def _log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        self.txt_log.insert("end", f"[{ts}] {msg}\n")
        self.txt_log.see("end")

    # ---------------------------------------------------------- 循环滑动
    def _on_swipe_pct(self, _=None):
        self.lbl_swipe_pct.config(text=f"{int(self.var_swipe_pct.get())}%")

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
        try:
            self.root.after(1000, self._ui_tick)
        except Exception:
            pass

    def _set_device_state(self, ok, text, color):
        """记录设备状态，下一次 _sync_ui_state 会刷新到界面。"""
        self._device_ok = ok
        self._device_text = text
        self._device_color = color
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
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None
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
