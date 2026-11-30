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


# ============================================================ 轨迹
# 轨迹一律用归一化坐标存（0.0~1.0，相对屏幕宽高），换机或换分辨率都不会错位。
# 画布、叠加层、真机命令都从这一份数据换算，保证三处画的是同一条线。

def clamp_norm_path(points) -> list:
    """把归一化路径收进 0~1，并去掉重复过密的点。"""
    out = []
    for p in points or ():
        try:
            x = min(1.0, max(0.0, float(p[0])))
            y = min(1.0, max(0.0, float(p[1])))
        except (TypeError, ValueError, IndexError):
            continue
        if out and abs(out[-1][0] - x) < 1e-4 and abs(out[-1][1] - y) < 1e-4:
            continue
        out.append((x, y))
    return out


def path_to_pixels(points, width: int, height: int) -> list:
    """归一化路径 → 手机像素坐标，并夹在屏幕安全范围内。"""
    pix = []
    for x, y in clamp_norm_path(points):
        pix.append((min(width - 2, max(2, int(round(x * width)))),
                    min(height - 2, max(2, int(round(y * height))))))
    return pix


def direction_preset_path(direction: str, percent: int) -> list:
    """「方向 + 百分比」预设 → 一条 2 点直线路径（归一化）。"""
    pct = min(90, max(5, int(percent))) / 100.0
    half = pct / 2.0
    cx, cy = 0.5, 0.5
    if direction == "up":
        frm, to = (cx, cy + half), (cx, cy - half)
    elif direction == "down":
        frm, to = (cx, cy - half), (cx, cy + half)
    elif direction == "left":
        frm, to = (cx + half, cy), (cx - half, cy)
    else:
        frm, to = (cx - half, cy), (cx + half, cy)
    return clamp_norm_path([frm, to])


def resample_path(points, count: int) -> list:
    """把路径按弧长重采样成 count 个点，保持形状。

    注意：这里**不做 0~1 归一化**——调用方可能传的是像素坐标。
    早先版本误用了 clamp_norm_path，把 (675,1637) 之类的像素点全压成
    (1.0,1.0)，整条路径塌缩成一个点，手势退化点一下，看起来就是「滑不动」。
    """
    pts = [(float(p[0]), float(p[1])) for p in (points or ())
           if p is not None and len(p) >= 2]
    # 去掉完全重复的点，避免除以零
    dedup = []
    for p in pts:
        if not dedup or abs(dedup[-1][0] - p[0]) > 1e-9 or abs(dedup[-1][1] - p[1]) > 1e-9:
            dedup.append(p)
    pts = dedup
    if len(pts) < 2 or count < 2:
        return pts
    seglen = []
    total = 0.0
    for i in range(1, len(pts)):
        d = ((pts[i][0] - pts[i - 1][0]) ** 2 + (pts[i][1] - pts[i - 1][1]) ** 2) ** 0.5
        seglen.append(d)
        total += d
    if total <= 1e-9:
        return [pts[0], pts[-1]]

    out = [pts[0]]
    step = total / (count - 1)
    acc = 0.0
    target = step
    i = 0
    while len(out) < count - 1 and i < len(seglen):
        seg = seglen[i]
        while seg > 1e-12 and acc + seg >= target and len(out) < count - 1:
            t = (target - acc) / seg
            out.append((pts[i][0] + (pts[i + 1][0] - pts[i][0]) * t,
                        pts[i][1] + (pts[i + 1][1] - pts[i][1]) * t))
            target += step
        acc += seg
        i += 1
    out.append(pts[-1])
    return out


def jitter_path(points, pos_jitter: int, width: int, height: int) -> list:
    """整条路径整体平移，再对中间点加小幅抖动，避免每轮轨迹一模一样。"""
    pts = path_to_pixels(points, width, height)
    if len(pts) < 2:
        return pts
    pj = max(0, int(pos_jitter))
    if pj <= 0:
        return pts
    dx = random.randint(-pj, pj)
    dy = random.randint(-pj, pj)
    mid = pj // 2
    out = []
    for idx, (x, y) in enumerate(pts):
        jx = random.randint(-mid, mid) if mid > 0 and 0 < idx < len(pts) - 1 else 0
        jy = random.randint(-mid, mid) if mid > 0 and 0 < idx < len(pts) - 1 else 0
        out.append((min(width - 2, max(2, x + dx + jx)),
                    min(height - 2, max(2, y + dy + jy))))
    return out


def path_span(points, width: int, height: int):
    """返回 (直线距离, 主轴方向行程, 归一化行程比例)。

    手机判断「这是一次滑动还是一次点击」看的是手指在屏幕上移动了多远，
    所以这里按**主轴方向**（竖向取 y、横向取 x）的净位移算比例，
    再和屏幕对应边长比。它比直线距离保守，更接近实际触发翻页的量。
    """
    pts = path_to_pixels(points, width, height)
    if len(pts) < 2:
        return 0.0, 0.0, 0.0
    dx = abs(pts[-1][0] - pts[0][0])
    dy = abs(pts[-1][1] - pts[0][1])
    dist = (dx * dx + dy * dy) ** 0.5
    if dy >= dx:
        span, base = dy, max(1, height)
    else:
        span, base = dx, max(1, width)
    return dist, float(span), span / base


# 低于这个行程比例就认为「可能滑不动」，触发前提醒
MIN_SPAN_RATIO = 0.15

# input motionevent 每个点约 50ms，`sleep` 本身也有约 16ms 的进程开销。
# 真机（小米 13 / Android 13）实测 3 次取中位：
#     5 点 218ms、10 点 495ms、15 点 745ms、20 点 958ms、30 点 1480ms
#     单个 sleep 50ms 实际耗时 64ms（含约 14ms 开销）
# 固定用 30 个点的话光手势就 1.5 秒，设定的「手势时长」完全失效
# —— 这就是曲线轨迹「滑得太慢」的根因。必须按目标时长反推点数。
_MOTIONEVENT_PER_POINT_MS = 50.0
_SLEEP_OVERHEAD_MS = 16.0


def plan_motionevent(points, target_ms: int):
    """按目标总时长决定采样点数 n 和点间 sleep。

    模型：总时长 ≈ n×50ms + (n-1)×(sleep + 16ms)
    先挑一个能让 sleep 为正的点数（点数越多固定成本越高，所以从大到小试），
    再由剩余时间反算出每个 gap 该睡多久。
    """
    pts = [(float(p[0]), float(p[1])) for p in (points or ()) if p is not None]
    if len(pts) < 2:
        return len(pts), 0.0
    target = max(100, int(target_ms))

    best_n, best_gap = 4, 0.0
    for n in range(30, 3, -1):
        remain = target - n * _MOTIONEVENT_PER_POINT_MS
        if remain < 0:
            continue
        gap_ms = remain / max(1, n - 1) - _SLEEP_OVERHEAD_MS
        if gap_ms >= 0:
            best_n, best_gap = n, gap_ms / 1000.0
            break
    else:
        # 再短的时长也塞不进最小点数：用最少点、不睡
        best_n, best_gap = 4, 0.0
    return best_n, best_gap


def build_motionevent_script(points, target_ms: int) -> str:
    """把一条曲线路径编译成单条 adb shell 命令。

    必须合成一条：拆成多次 adb 调用会把长按手势切断，变成离散点击。
    """
    n, gap_s = plan_motionevent(points, target_ms)
    pts = resample_path(points, n) if n >= 2 else list(points)
    if len(pts) < 2:
        return "true"

    sleep_s = f"{gap_s:.4f}"
    parts = [f"input motionevent DOWN {pts[0][0]:.0f} {pts[0][1]:.0f}"]
    for x, y in pts[1:-1]:
        if gap_s > 0:
            parts.append(f"sleep {sleep_s}")
        parts.append(f"input motionevent MOVE {x:.0f} {y:.0f}")
    if gap_s > 0:
        parts.append(f"sleep {sleep_s}")
    parts.append(f"input motionevent UP {pts[-1][0]:.0f} {pts[-1][1]:.0f}")
    return "; ".join(parts)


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
    # 曲线轨迹专用时长。motionevent 每个点自带约 55ms 的固有开销，
    # 不能直接套「手势时长」，否则实际耗时会远超预期。
    "swipe_trace_ms": 700,
    "swipe_trace_jitter_ms": 0,
    "swipe_count": "",
    "swipe_minutes": "",
    # 自定义轨迹：归一化坐标 [[x,y], ...]，空列表表示用「方向 + 百分比」预设
    "swipe_path": [],
    # 投屏窗口上的轨迹叠加层（默认开，打开 scrcpy 就能直接看到轨迹）
    "overlay_enabled": True,
    # 叠加层里保留几次历史轨迹
    "overlay_track_count": 3,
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
# 叠加层用的透明色与窗口样式（点击穿透，不抢焦点）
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


# ============================================================ GUI
class ScrollFrame(ttk.Frame):
    """一个可垂直滚动的容器。

    参数控件加起来比窗口高，塞进标签页后必须能滚，否则底部会被截掉。
    内部 canvas + 一个竖滚动条，滚轮只在指针进入本区域时生效，
    避免抢其它控件的滚轮事件。
    """

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vbar.set)

        self.vbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner = ttk.Frame(self.canvas)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")

        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        # 鼠标进出本区域时才接管滚轮
        self.canvas.bind("<Enter>", lambda _e: self._bind_wheel())
        self.canvas.bind("<Leave>", lambda _e: self._unbind_wheel())

    def _on_inner_configure(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event):
        # 让内部框架始终跟画布同宽，控件才能 fill="x" 正常铺满
        self.canvas.itemconfigure(self._window, width=event.width)

    def _bind_wheel(self):
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)

    def _unbind_wheel(self):
        self.canvas.unbind_all("<MouseWheel>")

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

        # 轨迹画板与投屏叠加层
        self._traces = []                       # 最近几轮真实滑过的归一化轨迹
        self._draw_points = None                # 正在画的一条
        self._screen_size = None                # 手机分辨率缓存
        self.overlay = None                     # 叠加层 Toplevel
        self.overlay_canvas = None
        self._overlay_rect = None
        self._overlay_dirty = True
        self._overlay_gen = 0                   # 轮询代次，防止重复循环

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

        # 轨迹页必须在 _build 建好 notebook 之后再搭，它依赖 self.trace_page
        self._build_trace_page()
        self.root.after(60, self._redraw_trace)
        # 上次退出时开着叠加层的话，启动就恢复
        if self.cfg.get("overlay_enabled"):
            self.root.after(400, self._ensure_overlay)

        # 常驻滑动线程：整个面板生命周期内只有一个，启停只是翻标记
        self._swipe_thread = threading.Thread(target=self._swipe_loop, daemon=True)
        self._swipe_thread.start()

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
        ttk.Button(row, text="刷新", width=6,
                   command=self._refresh_devices).pack(side="left", padx=(4, 0))

        self.lbl_device = ttk.Label(top, text="检测中...", font=("Consolas", 9))
        self.lbl_device.pack(anchor="w", padx=10, pady=(2, 6))

        self.lbl_run = ttk.Label(top, text="scrcpy: 未运行", foreground="gray")
        self.lbl_run.pack(anchor="w", padx=10, pady=(0, 6))

        # 主体分两页：参数放得下就不用滚，轨迹页占满整页高度
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(4, 0))

        self.param_page = ScrollFrame(self.nb)
        self.trace_page = ttk.Frame(self.nb)
        self.nb.add(self.param_page, text="  参数  ")
        self.nb.add(self.trace_page, text="  轨迹  ")
        body = self.param_page.inner

        # 标签页本身太不显眼，容易以为没有这个功能；在滑动区上方再放一个
        # 显眼的入口按钮，点一下直接翻到轨迹页
        hint = ttk.Frame(body)
        hint.pack(fill="x", padx=10, pady=(2, 0))
        ttk.Button(hint, text="查看 / 绘制滑动轨迹 →",
                   command=self._show_trace_page).pack(side="left")
        ttk.Label(hint, text="（在画板里拖一条线，就会按它滑）",
                  foreground="gray").pack(side="left", padx=6)

        # 显示参数
        disp = ttk.LabelFrame(body, text="显示")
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
        opa = ttk.LabelFrame(body, text="窗口透明度（立即生效）")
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
        opt = ttk.LabelFrame(body, text="选项")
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
        pos = ttk.LabelFrame(body, text="窗口位置（留空=自动）")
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
        ttl = ttk.LabelFrame(body, text="窗口标题")
        ttl.pack(fill="x", **pad)
        self.var_title = tk.StringVar(value=self.cfg["window_title"])
        ttk.Entry(ttl, textvariable=self.var_title).pack(fill="x", padx=10, pady=6)

        # 自动重启开关
        rest = ttk.Frame(body)
        rest.pack(fill="x", padx=12, pady=(0, 4))
        self.var_autorestart = tk.BooleanVar(value=self.cfg.get("auto_restart", True))
        ttk.Checkbutton(rest, text="改动选项后自动重启 scrcpy（约 2 秒）",
                        variable=self.var_autorestart).pack(anchor="w")

        # ---- 循环滑动 ----
        swipe = ttk.LabelFrame(body, text="循环滑动（后台运行，用 adb 执行）")
        swipe.pack(fill="x", **pad)

        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=4)
        ttk.Label(row, text="方向", width=8).pack(side="left")
        self.var_swipe_dir = tk.StringVar(value=self.cfg.get("swipe_direction", "up"))
        dirs = [("上滑（看下面）", "up"), ("下滑（刷新）", "down"),
                ("左滑", "left"), ("右滑", "right")]
        for label, val in dirs:
            ttk.Radiobutton(row, text=label, value=val,
                            variable=self.var_swipe_dir).pack(side="left", padx=(0, 6))

        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="距离", width=8).pack(side="left")
        self.var_swipe_pct = tk.IntVar(value=self.cfg.get("swipe_percent", 60))
        ttk.Scale(row, from_=10, to=90, orient="horizontal",
                  variable=self.var_swipe_pct,
                  command=self._on_swipe_pct).pack(side="left", fill="x", expand=True)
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

        # 曲线轨迹单独一个时长：motionevent 每点有 ~55ms 固有开销，
        # 用「手势时长」控制不准，必须单独给一个目标总时长。
        row = ttk.Frame(swipe)
        row.pack(fill="x", padx=10, pady=3)
        ttk.Label(row, text="轨迹时长", width=8).pack(side="left")
        self.var_swipe_trace = tk.StringVar(value=str(self.cfg.get("swipe_trace_ms", 700)))
        self.spn_swipe_trace = ttk.Spinbox(row, from_=100, to=5000, increment=50, width=6,
                                           textvariable=self.var_swipe_trace)
        self.spn_swipe_trace.pack(side="left", padx=(0, 4))
        ttk.Label(row, text="ms").pack(side="left", padx=(0, 12))
        ttk.Label(row, text="±").pack(side="left")
        self.var_swipe_trace_jitter = tk.StringVar(
            value=str(self.cfg.get("swipe_trace_jitter_ms", 0)))
        self.spn_swipe_trace_jitter = ttk.Spinbox(row, from_=0, to=1000, increment=10, width=6,
                                                  textvariable=self.var_swipe_trace_jitter)
        self.spn_swipe_trace_jitter.pack(side="left", padx=(4, 0))
        ttk.Label(row, text="（只影响曲线轨迹）", foreground="gray").pack(side="left", padx=(6, 0))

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
        logf.pack(fill="both", expand=False, **pad)
        self.txt_log = tk.Text(logf, height=7, font=("Consolas", 8), wrap="word")
        self.txt_log.pack(fill="both", expand=True, padx=6, pady=6)

    def _show_trace_page(self):
        """切到轨迹页并重画，让用户立刻看到轨迹长什么样。"""
        try:
            self.nb.select(self.trace_page)
        except Exception:
            pass
        self.root.after(30, self._redraw_trace)

    def _build_trace_page(self):
        """轨迹页：一块能画能拖的画板，加几个操作按钮。"""
        bar = ttk.Frame(self.trace_page)
        bar.pack(fill="x", padx=10, pady=(8, 4))

        self.lbl_trace_info = ttk.Label(bar, text="在下面拖动即可画一条滑动轨迹",
                                        foreground="gray")
        self.lbl_trace_info.pack(side="left")

        self.var_overlay = tk.BooleanVar(value=bool(self.cfg.get("overlay_enabled", False)))
        cb = ttk.Checkbutton(bar, text="叠加到投屏窗口", variable=self.var_overlay,
                             command=self._on_overlay_toggle)
        cb.pack(side="right")
        self.cb_overlay = cb

        canvas_box = ttk.Frame(self.trace_page)
        canvas_box.pack(fill="both", expand=True, padx=10, pady=6)
        self.trace_canvas = tk.Canvas(canvas_box, bg="#111827", highlightthickness=1,
                                      highlightbackground="#374151")
        self.trace_canvas.pack(fill="both", expand=True)
        self.trace_canvas.bind("<Configure>", self._on_trace_canvas_resize)
        self.trace_canvas.bind("<ButtonPress-1>", self._on_trace_press)
        self.trace_canvas.bind("<B1-Motion>", self._on_trace_drag)
        self.trace_canvas.bind("<ButtonRelease-1>", self._on_trace_release)

        ops = ttk.Frame(self.trace_page)
        ops.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(ops, text="删除最后一笔", command=self._trace_undo).pack(side="left")
        ttk.Button(ops, text="清空轨迹", command=self._trace_clear).pack(side="left", padx=4)
        ttk.Button(ops, text="套用方向预设", command=self._trace_use_preset).pack(side="left")
        ttk.Button(ops, text="放大行程", command=self._trace_scale_up).pack(side="left", padx=4)
        ttk.Label(ops, text="", foreground="gray").pack(side="left", padx=6)

    # ---------------------------------------------------------- 轨迹画板
    def _phone_size(self):
        """缓存一份手机真实分辨率，画板按这个比例画外框。"""
        if getattr(self, "_screen_size", None):
            return self._screen_size
        serial = self._selected_serial()
        try:
            r = run_hidden([str(ADB_EXE), *(('-s', serial) if serial else ()),
                            'shell', 'wm', 'size'],
                           capture_output=True, text=True, timeout=15,
                           encoding='utf-8', errors='replace')
            mm = re.search(r'(\d+)\s*x\s*(\d+)', r.stdout or '')
            self._screen_size = (int(mm.group(1)), int(mm.group(2))) if mm else (1080, 2400)
        except Exception:
            self._screen_size = (1080, 2400)
        return self._screen_size

    def _trace_pad_box(self):
        """画布里给手机外框留出的区域（等比居中）。"""
        cw = max(1, self.trace_canvas.winfo_width())
        ch = max(1, self.trace_canvas.winfo_height())
        sw, sh = self._phone_size()
        m = 12
        avail_w, avail_h = max(1, cw - m * 2), max(1, ch - m * 2)
        scale = min(avail_w / sw, avail_h / sh)
        w, h = int(sw * scale), int(sh * scale)
        x = (cw - w) // 2
        y = (ch - h) // 2
        return x, y, w, h

    def _canvas_to_norm(self, cx, cy):
        x, y, w, h = self._trace_pad_box()
        nx = (cx - x) / max(1, w)
        ny = (cy - y) / max(1, h)
        return min(1.0, max(0.0, nx)), min(1.0, max(0.0, ny))

    def _norm_to_canvas(self, nx, ny):
        x, y, w, h = self._trace_pad_box()
        return x + nx * w, y + ny * h

    def _on_trace_canvas_resize(self, _event=None):
        self._redraw_trace()

    def _draw_path(self, canvas, pts_norm, color, width, dot_colors=None):
        if len(pts_norm) < 2:
            return
        flat = []
        for nx, ny in pts_norm:
            cx, cy = self._norm_to_canvas(nx, ny)
            flat.extend([cx, cy])
        canvas.create_line(*flat, fill=color, width=width,
                           smooth=True, splinesteps=24,
                           capstyle="round", joinstyle="round")
        r = max(4, width + 2)
        if dot_colors:
            for (nx, ny), col in zip((pts_norm[0], pts_norm[-1]), dot_colors):
                cx, cy = self._norm_to_canvas(nx, ny)
                canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill=col, outline="")

    def _redraw_trace(self):
        c = getattr(self, "trace_canvas", None)
        if c is None:
            return
        c.delete("all")
        x, y, w, h = self._trace_pad_box()
        # 手机外框
        c.create_rectangle(x, y, x + w, y + h, outline="#4b5563", width=2, fill="#1f2937")

        # 历史实际轨迹（淡）
        for i, trace in enumerate(getattr(self, "_traces", [])[-6:]):
            alpha_col = "#6b7280" if i % 2 == 0 else "#7c5a3a"
            self._draw_path(c, trace, alpha_col, 2)

        # 当前模板路径（醒目）
        path = clamp_norm_path(self.cfg.get("swipe_path") or [])
        if len(path) >= 2:
            self._draw_path(c, path, "#f97316", 4, ("#22c55e", "#ef4444"))
        else:
            preset = direction_preset_path(self.var_swipe_dir.get(),
                                           int(self.var_swipe_pct.get()))
            self._draw_path(c, preset, "#f59e0b", 3, ("#22c55e", "#ef4444"))

        self._sync_overlay()

    def _on_trace_press(self, event):
        self._draw_points = [self._canvas_to_norm(event.x, event.y)]
        self._redraw_trace()
        c = self.trace_canvas
        cx, cy = self._norm_to_canvas(*self._draw_points[0])
        c.create_oval(cx - 4, cy - 4, cx + 4, cy + 4, fill="#22c55e", outline="")

    def _on_trace_drag(self, event):
        if not getattr(self, "_draw_points", None):
            return
        pt = self._canvas_to_norm(event.x, event.y)
        if pt != self._draw_points[-1]:
            self._draw_points.append(pt)
            self._redraw_trace()
            self._draw_path(self.trace_canvas, self._draw_points, "#38bdf8", 3)

    def _on_trace_release(self, _event):
        pts = getattr(self, "_draw_points", None)
        self._draw_points = None
        if not pts or len(pts) < 2:
            return
        self.cfg["swipe_path"] = clamp_norm_path(pts)
        save_config(self.cfg)
        self.lbl_trace_info.config(
            text=f"自定义轨迹已设定：{len(self.cfg['swipe_path'])} 个点（点「开始滑动」即按它滑）",
            foreground="darkgreen")
        self._redraw_trace()

    def _trace_undo(self):
        pts = clamp_norm_path(self.cfg.get("swipe_path") or [])
        if len(pts) <= 2:
            self.cfg["swipe_path"] = []
        else:
            self.cfg["swipe_path"] = pts[:-1]
        save_config(self.cfg)
        self._redraw_trace()

    def _scale_path(self, points, width, height, target_ratio=0.40):
        """把路径以起点为中心按比例放大，让主轴行程达到 target_ratio。

        保持形状和方向，只缩放长度；结果夹回 0~1 归一化空间。
        在归一化空间里算，所以与分辨率无关。
        """
        pts = clamp_norm_path(points)
        if len(pts) < 2:
            return pts
        dx = abs(pts[-1][0] - pts[0][0])
        dy = abs(pts[-1][1] - pts[0][1])
        span_norm = dy if dy >= dx else dx
        if span_norm <= 1e-9:
            return pts
        k = target_ratio / span_norm
        x0, y0 = pts[0]
        out = [(x0 + (px - x0) * k, y0 + (py - y0) * k) for px, py in pts]
        return clamp_norm_path(out)

    def _trace_scale_up(self):
        """把当前轨迹放大到标准行程（按手机真实分辨率算）。"""
        pts = clamp_norm_path(self.cfg.get("swipe_path") or [])
        if len(pts) < 2:
            messagebox.showinfo("提示", "还没有自定义轨迹，先用方向预设即可")
            return
        width, height = self._phone_size()
        _, _, ratio = path_span(pts, width, height)
        self.cfg["swipe_path"] = self._scale_path(pts, width, height)
        save_config(self.cfg)
        _, _, new_ratio = path_span(self.cfg["swipe_path"], width, height)
        self.lbl_trace_info.config(
            text=f"已放大：行程从 {ratio:.0%} 到 {new_ratio:.0%} 屏高",
            foreground="darkgreen")
        self._redraw_trace()

    def _trace_clear(self):
        self.cfg["swipe_path"] = []
        self._traces = []
        save_config(self.cfg)
        self.lbl_trace_info.config(text="已清空，回到方向预设", foreground="gray")
        self._redraw_trace()

    def _trace_use_preset(self):
        self.cfg["swipe_path"] = []
        save_config(self.cfg)
        self.lbl_trace_info.config(text="已套用方向预设", foreground="gray")
        self._redraw_trace()

    def _record_trace(self, pts_norm):
        """把这一轮真实滑过的轨迹记下来并重画。"""
        self._traces = getattr(self, "_traces", [])
        self._traces.append(pts_norm)
        if len(self._traces) > 20:
            self._traces = self._traces[-20:]
        self._redraw_trace()

    # ---------------------------------------------------------- 覆盖层
    def _on_overlay_toggle(self):
        self.cfg["overlay_enabled"] = bool(self.var_overlay.get())
        save_config(self.cfg)
        if self.cfg["overlay_enabled"]:
            self._ensure_overlay()
            self._sync_overlay()
        else:
            self._destroy_overlay()

    def _ensure_overlay(self):
        """建一个点击穿透的透明窗，盖在 scrcpy 投屏窗口上。"""
        if self.overlay is not None:
            return
        try:
            top = tk.Toplevel(self.root)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            top.attributes("-transparentcolor", TRANSPARENT_KEY)
            cv = tk.Canvas(top, bg=TRANSPARENT_KEY, highlightthickness=0)
            cv.pack(fill="both", expand=True)
            top.update_idletasks()

            # 打上「鼠标穿透 + 不抢焦点」的样式，否则会挡住投屏的操作
            hwnd = int(top.wm_frame(), 16)
            ex = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(
                hwnd, GWL_EXSTYLE,
                ex | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_LAYERED)

            self.overlay = top
            self.overlay_canvas = cv
            self._overlay_rect = None
            self._overlay_dirty = True
            self._overlay_gen += 1
            self._poll_overlay()
        except Exception as e:
            self._log(f"叠加层启动失败：{e}")
            self.overlay = None

    def _destroy_overlay(self):
        if self.overlay is not None:
            try:
                self.overlay.destroy()
            except Exception:
                pass
        self.overlay = None
        self.overlay_canvas = None
        self._overlay_rect = None
        self._overlay_gen += 1

    def _find_scrcpy_hwnd(self):
        """找投屏窗口句柄。

        scrcpy 启动时会额外开一个控制台窗口，标题形如
        「scrcpy - MikuPhone」，也含目标标题。按标题搜索会先撞上它，
        轨迹就贴到控制台上去了。所以这里排除控制台/终端类窗口，
        并优先选标题完全相同的那个。
        """
        title = (self.var_title.get() or "MikuPhone").strip().lower()
        user32 = ctypes.windll.user32
        exact, fuzzy = [], []
        # 控制台与终端宿主窗口的类名，都要排掉
        skip_cls = ("console", "cascadia", "windowsterminal", "conhost")

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            low = buf.value.strip().lower()
            if title not in low:
                return True
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            cls_low = cls.value.lower()
            if any(k in cls_low for k in skip_cls):
                return True
            (exact if low == title else fuzzy).append(int(hwnd))
            return True

        user32.EnumWindows(cb, 0)
        # 精确匹配优先；但它可能是缩小的（客户区不足），所以两个列表都试
        for hwnd in (exact + fuzzy):
            rc = wintypes.RECT()
            if user32.GetClientRect(hwnd, ctypes.byref(rc)):
                if rc.right - rc.left >= 80 and rc.bottom - rc.top >= 80:
                    return hwnd
        return 0

    def _scrcpy_rect(self):
        """找投屏窗口**画面区域**的屏幕矩形；找不到返回 None。

        不能用 GetWindowRect：那个含标题栏和边框，轨迹会整体上移一条标题栏，
        和手机画面错位。改用 GetClientRect + ClientToScreen 取纯净的画面区。
        """
        hwnd = self._find_scrcpy_hwnd()
        if not hwnd:
            return None
        user32 = ctypes.windll.user32
        rc = wintypes.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
            return None
        pt = wintypes.POINT(0, 0)
        if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
            return None
        w, h = rc.right - rc.left, rc.bottom - rc.top
        if w < 80 or h < 80:
            return None
        return int(pt.x), int(pt.y), int(w), int(h)

    def _poll_overlay(self):
        gen = self._overlay_gen
        if self.overlay is None:
            return
        rect = self._scrcpy_rect() if self.cfg.get("overlay_enabled") else None
        if rect is None:
            try:
                self.overlay.withdraw()
            except Exception:
                pass
        else:
            moved = rect != self._overlay_rect
            if moved:
                self._overlay_rect = rect
                x, y, w, h = rect
                try:
                    self.overlay.geometry(f"{w}x{h}+{x}+{y}")
                    self.overlay.deiconify()
                except Exception:
                    pass
            # 只有窗口挪了或轨迹变了才重画，否则每秒重绘 5 次会闪
            if moved or self._overlay_dirty:
                self._overlay_dirty = False
                self._paint_overlay(rect)
        # 叠加层被关掉又打开时，老的轮询要自动退场，避免两个循环并存
        if gen != self._overlay_gen:
            return
        self.root.after(200, self._poll_overlay)

    def _paint_overlay(self, rect):
        cv = self.overlay_canvas
        if cv is None:
            return
        x, y, w, h = rect
        cv.delete("all")
        cv.configure(width=w, height=h)

        def to_px(nx, ny):
            return nx * w, ny * h

        traces = getattr(self, "_traces", [])[-int(self.cfg.get("overlay_track_count", 3) or 3):]
        for trace in traces:
            if len(trace) < 2:
                continue
            flat = []
            for nx, ny in trace:
                px, py = to_px(nx, ny)
                flat.extend([px, py])
            cv.create_line(*flat, fill="#9ca3af", width=2, smooth=True,
                           splinesteps=20, capstyle="round")

        path = clamp_norm_path(self.cfg.get("swipe_path") or [])
        if len(path) < 2:
            path = direction_preset_path(self.var_swipe_dir.get(),
                                         int(self.var_swipe_pct.get()))
        flat = []
        for nx, ny in path:
            px, py = to_px(nx, ny)
            flat.extend([px, py])
        cv.create_line(*flat, fill="#f97316", width=max(4, w // 90), smooth=True,
                       splinesteps=24, capstyle="round", joinstyle="round")

        rr = max(8, w // 40)
        for (nx, ny), col in ((path[0], "#22c55e"), (path[-1], "#ef4444")):
            px, py = to_px(nx, ny)
            cv.create_oval(px - rr, py - rr, px + rr, py + rr, fill="white", outline="")
            cv.create_oval(px - rr + 5, py - rr + 5, px + rr - 5, py + rr - 5,
                           fill=col, outline="")

    def _sync_overlay(self):
        """标记叠加层需要重画，下一次轮询会处理。"""
        self._overlay_dirty = True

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

    def _swipe_geometry(self, width, height):
        """按方向和百分比算出起止点。"""
        pts = direction_preset_path(self.var_swipe_dir.get(),
                                    int(self.var_swipe_pct.get()))
        pix = path_to_pixels(pts, width, height)
        frm, to = pix[0], pix[-1]
        travel = int(round(abs(frm[1] - to[1]) if self.var_swipe_dir.get() in ("up", "down")
                           else abs(frm[0] - to[0])))
        return frm, to, travel

    def _resolve_swipe_path(self, width, height):
        """当前生效的轨迹：画板里画过就用画的，否则用方向预设。返回 (归一化点, 来源)。"""
        path = clamp_norm_path(self.cfg.get("swipe_path") or [])
        if len(path) >= 2:
            return path, "画板"
        return direction_preset_path(self.var_swipe_dir.get(),
                                     int(self.var_swipe_pct.get())), "方向预设"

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
        try:
            trace_ms = max(100, min(5000, int(float(self.var_swipe_trace.get() or 700))))
        except ValueError:
            messagebox.showerror("参数错误", "轨迹时长必须是数字（毫秒）")
            return
        try:
            trace_jitter_ms = max(0, min(1000,
                                         int(float(self.var_swipe_trace_jitter.get() or 0))))
        except ValueError:
            messagebox.showerror("参数错误", "轨迹时长抖动必须是数字（毫秒）")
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
        path_norm, path_source = self._resolve_swipe_path(width, height)

        # 行程太短的路径，手机多半判定成点击而不是滑动，先提醒一次
        if path_source == "画板":
            _, span_px, ratio = path_span(path_norm, width, height)
            if ratio < MIN_SPAN_RATIO:
                answer = messagebox.askyesnocancel(
                    "轨迹太短",
                    f"这条轨迹的行程只有 {span_px:.0f}px（约 {ratio:.0%} 屏幕），"
                    f"手机可能判定成点击而不是滑动，滑不动。\n\n"
                    f"「是」＝自动放大到 40% 再滑\n"
                    f"「否」＝按原样滑\n"
                    f"「取消」＝先不滑，回去调整")
                if answer is None:
                    return
                if answer:
                    path_norm = self._scale_path(path_norm, width, height)
                    self.cfg["swipe_path"] = path_norm
                    save_config(self.cfg)
                    self._redraw_trace()
                    self._log(f"  轨迹过短，已自动放大到 40% 屏高")
                    self.lbl_trace_info.config(
                        text="行程太短，已自动放大", foreground="darkgreen")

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
            "swipe_trace_ms": trace_ms,
            "swipe_trace_jitter_ms": trace_jitter_ms,
        })
        save_config(self.cfg)

        # 不新建线程：把任务交给常驻的工作线程，只翻转“该不该滑”的标记。
        self._swipe_job = {
            "serial": serial,
            "path": path_norm,
            "path_source": path_source,
            "frm": frm,
            "to": to,
            "interval": interval,
            "jitter_ms": jitter_ms,
            "max_count": max_count,
            "deadline": deadline,
            "pos_jitter": pos_jitter,
            "gesture_ms": gesture_ms,
            "gesture_jitter_ms": gesture_jitter_ms,
            "trace_ms": trace_ms,
            "trace_jitter_ms": trace_jitter_ms,
            "screen": (width, height),
            "done": 0,
            "started": time.time(),
        }
        self._swipe_cancel.clear()
        self._swipe_active = True
        self._swipe_wake.set()

        self.btn_swipe_start.config(state="disabled")
        self.btn_swipe_stop.config(state="normal")
        self._set_swipe_inputs_enabled(False)
        self._log(f"开始循环滑动：{direction}，{travel}px，起点{frm} 终点{to}")
        self._log(f"  轨迹来源：{path_source}，共 {len(path_norm)} 个点")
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
        width, height = job["screen"]
        gesture = max(50, int(job["gesture_ms"]) +
                      (random.randint(-job["gesture_jitter_ms"], job["gesture_jitter_ms"])
                       if job["gesture_jitter_ms"] > 0 else 0))
        trace_ms = max(100, int(job.get("trace_ms", 700)) +
                       (random.randint(-job.get("trace_jitter_ms", 0),
                                       job.get("trace_jitter_ms", 0))
                        if job.get("trace_jitter_ms", 0) > 0 else 0))

        # 每轮重新抖动整条路径，轨迹不会一模一样
        pix = jitter_path(job["path"], job["pos_jitter"], width, height)
        self._dispatch_swipe(adb_cmd, pix, gesture, trace_ms)

        # 记下这一轮实际滑过的归一化轨迹，供面板画板与叠加层回显
        actual = [(min(1.0, max(0.0, x / width)), min(1.0, max(0.0, y / height)))
                  for x, y in pix]
        self.root.after(0, lambda a=actual: self._record_trace(a))

        job["done"] += 1
        n = job["done"]
        self.root.after(0, lambda: self.lbl_swipe.config(
            text=f"运行中... 已滑 {n} 次", foreground="darkgreen"))
        self.root.after(0, lambda: self._log(f"  第 {n} 次滑动完成"))
        self.root.after(0, self._sync_tray_swipe)

        if job["max_count"] is not None and n >= job["max_count"]:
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

    def _dispatch_swipe(self, adb_cmd, pix_pts, gesture_ms, trace_ms=None):
        """按路径点数选执行方式。

        - 2 个点：仍然走 input swipe，用 gesture_ms，与原版行为完全一致
        - 多个点：拼成**一条** adb shell 命令，用 motionevent 连续下发，
          时长由 trace_ms 控制
        """
        if len(pix_pts) <= 2:
            frm, to = pix_pts[0], pix_pts[-1]
            run_hidden(
                [*adb_cmd, 'shell', 'input', 'swipe',
                 str(frm[0]), str(frm[1]), str(to[0]), str(to[1]), str(gesture_ms)],
                capture_output=True, timeout=25)
            return

        target_ms = gesture_ms if trace_ms is None else int(trace_ms)
        script = build_motionevent_script(pix_pts, target_ms)
        run_hidden([*adb_cmd, 'shell', script], capture_output=True, timeout=60)

    def _swipe_finished(self, done, elapsed, reason):
        self._swipe_active = False
        self.btn_swipe_start.config(state="normal")
        self.btn_swipe_stop.config(state="disabled")
        self._set_swipe_inputs_enabled(True)
        self.lbl_swipe.config(text=f"已停止（{done} 次 / {elapsed} 秒）", foreground="gray")
        self._log(f"滑动结束：{done} 次，用时 {elapsed} 秒，原因：{reason}")
        self._sync_tray_swipe()

    def _swipe_stop(self):
        self._swipe_cancel.set()
        self._log("正在停止滑动...")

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
                    self.root.after(0, lambda: self.lbl_device.config(
                        text=f"✅ {dev}", foreground="darkgreen"))
                    # 设备有变化时同步刷新下拉框，避免选着已拔掉的设备
                    self.root.after(0, self._refresh_devices)
                else:
                    self.root.after(0, lambda: self.lbl_device.config(
                        text="❌ 未检测到设备（请插 USB 并开启调试）", foreground="red"))
            except Exception as e:
                self.root.after(0, lambda: self.lbl_device.config(
                    text=f"❌ adb 出错: {e}", foreground="red"))
        threading.Thread(target=run, daemon=True).start()

    def _list_devices(self):
        self._log("--- adb devices ---")
        try:
            r = run_hidden([str(ADB_EXE), "devices", "-l"], capture_output=True,
                               text=True, timeout=15, encoding="utf-8", errors="replace")
            for line in r.stdout.splitlines():
                if line.strip():
                    self._log(f"  {line.strip()}")
        except Exception as e:
            self._log(f"  失败: {e}")

    def _refresh_devices(self):
        """刷新设备下拉框：第一项恒为“自动”，其余按 adb 列表填充。"""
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
            self._log(f"刷新设备失败：{e}")

        current = self.var_device.get()
        self.cmb_device["values"] = items
        if current not in items:
            self.var_device.set(items[0])
        self._log(f"设备列表已刷新：{len(items) - 1} 台")

    def _set_swipe_inputs_enabled(self, enabled: bool):
        """滑动运行中锁住参数输入，避免改了以为生效。"""
        state = "normal" if enabled else "disabled"
        for widget in (getattr(self, "spn_swipe_interval", None),
                       getattr(self, "spn_swipe_jitter", None),
                       getattr(self, "spn_swipe_pos_jitter", None),
                       getattr(self, "spn_swipe_gesture", None),
                       getattr(self, "spn_swipe_gesture_jitter", None),
                       getattr(self, "spn_swipe_trace", None),
                       getattr(self, "spn_swipe_trace_jitter", None),
                       getattr(self, "ent_swipe_count", None),
                       getattr(self, "ent_swipe_minutes", None)):
            if widget is not None:
                try:
                    widget.config(state=state)
                except Exception:
                    pass

    def _update_scrcpy_buttons(self, running: bool):
        """按 scrcpy 是否运行，统一设置三个按钮的状态。

        安全停止在未运行时可点没有意义，还会把 adb 服务一起停掉。
        """
        self.btn_start.config(state="disabled" if running else "normal")
        self.btn_stop.config(state="normal" if running else "disabled")
        self.btn_safe.config(state="normal" if running else "disabled")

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
        """执行重启"""
        self._restart_timer = None
        if not (self.proc and self.proc.poll() is None):
            return
        self._log("选项已变更，正在重启 scrcpy...")
        self.lbl_run.config(text="scrcpy: 重启中...", foreground="orange")
        self._stop()
        time.sleep(0.4)
        self._start()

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

        self._update_scrcpy_buttons(True)
        self.lbl_run.config(text="scrcpy: 启动中...", foreground="orange")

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
        """等窗口出现，应用透明度"""
        title = self.var_title.get() or "MikuPhone"
        for _ in range(40):   # 最多等 20 秒
            if self.watch_stop.is_set():
                return
            hwnd = WinOpacity.find_window(title)
            if hwnd:
                self.hwnd = hwnd
                time.sleep(0.6)
                pct = int(self.var_opacity.get())
                ok = WinOpacity.set_opacity(hwnd, pct)
                self.root.after(0, lambda: self._log(
                    f"窗口已找到 hwnd={hwnd}，透明度 {pct}% {'✅' if ok else '❌'}"))
                self.root.after(0, lambda: self.lbl_run.config(
                    text="scrcpy: 运行中", foreground="darkgreen"))
                return
            time.sleep(0.5)
        self.root.after(0, lambda: self._log("⚠️ 没找到 scrcpy 窗口"))

    def _safe_stop(self):
        """安全停止：停 scrcpy + 清理转发 + 清理手机文件 + 停 adb 服务，然后可安全拔线"""
        self._log("=" * 40)
        self._log("开始安全停止流程")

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
        else:
            self._log("      scrcpy 未在运行")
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

        time.sleep(1)
        try:
            r = run_hidden(["tasklist", "/FI", "IMAGENAME eq adb.exe"],
                               capture_output=True, text=True, timeout=10,
                               encoding="utf-8", errors="replace")
            if "adb.exe" in (r.stdout or "").lower():
                self._log("adb 进程仍在，可能无法完全释放")
            else:
                self._log("adb 进程已全部退出")
        except Exception:
            pass

        self._update_scrcpy_buttons(False)
        self.lbl_run.config(text="scrcpy: 已安全停止", foreground="darkgreen")
        self._check_device()

        self._log("=" * 40)
        self._log("现在可以安全拔掉 USB 线了")

        try:
            messagebox.showinfo(
                "安全停止完成",
                "已停止 scrcpy 并释放 USB 接口。\n\n现在可以安全拔掉 USB 线。",
            )
        except Exception:
            pass

    def _stop(self):
        self.watch_stop.set()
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
        self._update_scrcpy_buttons(False)
        self.lbl_run.config(text="scrcpy: 已停止", foreground="gray")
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
        job = self._swipe_job
        return int(job.get("done", 0)) if job else 0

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
        self._destroy_overlay()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None
        self._stop()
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
