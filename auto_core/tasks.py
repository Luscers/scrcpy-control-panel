# -*- coding: utf-8 -*-
"""任务定义 + 任务行定位。

TaskDef 是纯数据：任务名、匹配关键词、按钮关键词、动作类型、等待时长。
动作类型见 actions.py，custom:名字 由适配器的专用函数实现。
"""
from dataclasses import dataclass, field
from typing import Tuple


@dataclass
class TaskDef:
    name: str                              # 显示名（也用作 state 里的 key）
    match: Tuple[str, ...]                 # 任务标题包含任一关键词即命中
    buttons: Tuple[str, ...] = ()          # 按钮文字关键词；空表示用适配器默认
    action: str = "browse"                 # browse / open_app / listen / video / custom:xx
    wait: float = 15                       # 动作等待秒数
    max_times: int = 1                     # 每日可重复次数（如听歌 10 首）
    exclude: Tuple[str, ...] = ()          # 标题命中这些词则不匹配
    extra: dict = field(default_factory=dict)


# 任务行定位时的默认按钮列（按钮识别不出来时的兜底 x 坐标）
DEFAULT_BUTTON_X = 900


def find_title(lines, task, min_y=0):
    """在一屏 OCR 里找任务标题行。"""
    for ln in lines:
        n = ln.get("n", "")
        if ln.get("y", 0) < min_y:
            continue
        if task.exclude and any(kw in n for kw in task.exclude):
            continue
        if any(kw in n for kw in task.match):
            return ln
    return None


def find_button(lines, title, buttons, button_x=DEFAULT_BUTTON_X, tol_y=120):
    """在标题行附近找按钮。

    1) 先在标题右侧、上下 tol_y 范围内找带按钮文字的 OCR 行；
    2) 找不到就用「标题行右侧固定列」兜底（inferred=True，日志写明）。
    """
    ty = title["y"]
    best = None
    for ln in lines:
        n = ln.get("n", "")
        if abs(ln.get("y", 0) - ty) > tol_y:
            continue
        if ln.get("x", 0) <= title.get("x", 0):
            continue
        for kw in buttons:
            if kw in n:
                if best is None or abs(ln["y"] - ty) < abs(best["y"] - ty):
                    best = ln
                break
    if best:
        return {"line": best, "x": best["x"], "y": best["y"], "inferred": False}

    # 兜底：按钮列固定 x，y 用标题行（按钮和标题大致垂直居中）
    return {"line": None, "x": button_x, "y": ty + 20, "inferred": True}


def find_packet(lines, title):
    """找标题下方的可点红包/卡片行（如「看视频赚云贝」下面那排红包）。

    规则：y 在标题下方 100~320px，x < 380，文字是数字或含「领」。
    返回第一个匹配行。
    """
    ty = title.get("y", 0)
    cand = []
    for ln in lines:
        n = ln.get("n", "")
        if not n:
            continue
        y = ln.get("y", 0)
        if not (ty + 100 <= y <= ty + 320):
            continue
        if ln.get("x", 999) > 380:
            continue
        if n.isdigit() or "领" in n:
            cand.append(ln)
    if not cand:
        return None
    # 取最左边、最靠上的那个（第一个红包）
    cand.sort(key=lambda l: (l["x"], l["y"]))
    return cand[0]


def locate(lines, task, default_buttons, button_x=DEFAULT_BUTTON_X):
    """定位任务：返回 (title_line, button) 或 (None, None)。"""
    title = find_title(lines, task)
    if not title:
        return None, None
    # 特殊规则：点击标题下方的红包
    if task.extra.get("packet"):
        p = find_packet(lines, title)
        if p:
            return title, {"line": p, "x": p["x"], "y": p["y"], "inferred": False}
        # 找不到红包，退回标题位置
        return title, {"line": None, "x": title["x"], "y": title["y"] + 180, "inferred": True}
    buttons = task.buttons or default_buttons
    btn = find_button(lines, title, buttons, button_x=button_x)
    return title, btn


def row_button_text(lines, title, tol_y=130, min_dx=120):
    """读任务行右侧「按钮栏」的实际文字（不管是什么词）。

    任务按钮词不统一（去完成 / 赚云贝 / 已完成 / 已预约 / 去听歌...），
    验证时需要读回真实文字做对比，所以单独读一次。
    """
    best = None
    for ln in lines:
        n = ln.get("n", "")
        if not n or len(n) > 18:
            continue
        if abs(ln.get("y", 0) - title["y"]) > tol_y:
            continue
        if ln.get("x", 0) < title.get("x", 0) + min_dx:
            continue
        # 取最靠右的短文本（按钮在行尾）
        if best is None or ln.get("x", 0) > best.get("x", 0):
            best = ln
    return best["n"] if best else ""
