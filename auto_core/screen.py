# -*- coding: utf-8 -*-
"""读屏：截图 + Windows OCR。

返回的行结构：
    {"text": 原始文字（OCR 结果，中文中间可能有空格）,
     "n":    去掉空格后的文字,
     "x","y":中心坐标, "x1","y1","w","h"}
"""
import sys, os, time

from . import device

ROOT = device.ROOT
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import ocr_win

_last = {"t": 0.0, "lines": None}


def norm(text):
    """去掉 OCR 中文空格。"""
    return ocr_win.norm(text)


def see(name="cur", fresh=True):
    """截屏并 OCR，返回文字行列表。

    fresh=False 且 1.5 秒内用过时复用上次结果（避免连续调用重复 OCR）。
    """
    now = time.time()
    if not fresh and _last["lines"] is not None and now - _last["t"] < 1.5:
        return _last["lines"]
    p = device.screenshot(name)
    if not p:
        return []
    lines = ocr_win.ocr_image(p)
    for ln in lines:
        ln["n"] = norm(ln.get("text"))
    _last["t"] = now
    _last["lines"] = lines
    return lines


def find(lines, keywords, min_y=0, max_y=99999):
    """找第一行包含任一关键词（忽略空格）。"""
    for ln in lines:
        n = ln.get("n", norm(ln.get("text")))
        if not (min_y <= ln.get("y", 0) <= max_y):
            continue
        for kw in keywords:
            if norm(kw) in n:
                return ln
    return None


def find_all(lines, keywords, min_y=0, max_y=99999):
    """找所有包含任一关键词的行。"""
    hits = []
    for ln in lines:
        n = ln.get("n", norm(ln.get("text")))
        if not (min_y <= ln.get("y", 0) <= max_y):
            continue
        if any(norm(kw) in n for kw in keywords):
            hits.append(ln)
    return hits
