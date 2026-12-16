# -*- coding: utf-8 -*-
"""网易云音乐「云贝中心」自动化入口。

用法：
  python netease_coin.py scan            只看当前屏能识别到哪些任务和按钮
  python netease_coin.py run             执行所有未完成的任务（按状态断点续跑）
  python netease_coin.py run 浏览会员中心  只跑指定任务
  python netease_coin.py reset           清空今天的状态（任务重新开始）
"""
import sys, os, time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from auto_core import device, screen, tasks as taskmod
from auto_core.runner import Runner
from auto_core.state import State
from adapters import netease


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def cmd_scan():
    a = netease.make()
    lines = screen.see(fresh=True)
    print("窗口:", device.current_window())
    print("实时云贝:", a.read_balance(lines))
    print("识别文字 %d 行" % len(lines))
    for t in a.tasks:
        title, btn = taskmod.locate(lines, t, a.default_buttons, a.button_x)
        if not title:
            continue
        print("  %-18s 标题 y=%4d  按钮 %-10s @(%d,%d)%s" % (
            t.name, title["y"],
            (btn["line"]["n"] if btn.get("line") else "(推定)"),
            btn["x"], btn["y"], " [推定]" if btn.get("inferred") else ""))
    print("--- 原始 OCR ---")
    for ln in sorted(lines, key=lambda x: x["y"]):
        if ln.get("n"):
            print("  y=%4d x=%4d %r" % (ln["y"], ln["x"], ln["n"][:48]))


def cmd_run(args):
    a = netease.make()
    r = Runner(a, only=set(args) if args else None, log_fn=log)
    r.run()


def cmd_reset():
    a = netease.make()
    st = State(a.name)
    st.data = {"date": time.strftime("%Y-%m-%d"), "tasks": {}}
    st.save()
    log("已重置今日状态")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "scan":
        cmd_scan()
    elif cmd == "run":
        cmd_run(sys.argv[2:])
    elif cmd == "reset":
        cmd_reset()
    else:
        print(__doc__)
