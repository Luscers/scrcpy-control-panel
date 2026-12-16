# -*- coding: utf-8 -*-
"""通用动作实现。

每个动作的签名统一是 (runner, task, btn) -> bool（返回流程是否走完）。
动作内部只负责“做这件事”，是否成功由 runner 验证。
"""
import time

from . import device, screen


def act_browse(runner, task, btn):
    """浏览类：点按钮 → 等待 → 回任务页。"""
    device.tap(btn["x"], btn["y"])
    time.sleep(3)
    runner.handle_dialogs()
    time.sleep(task.wait)
    return runner.ensure_home()


def act_open_app(runner, task, btn):
    """打开第三方 App：点按钮 → 处理跳转确认 → 停留 → 回任务页。"""
    device.tap(btn["x"], btn["y"])
    time.sleep(3)
    runner.handle_dialogs()
    time.sleep(task.wait)
    return runner.ensure_home()


def act_listen(runner, task, btn):
    """听歌类：点按钮 → 播放/等待 → 回任务页。"""
    device.tap(btn["x"], btn["y"])
    time.sleep(3)
    runner.handle_dialogs()
    time.sleep(task.wait)
    return runner.ensure_home()


def act_video(runner, task, btn):
    """看视频类：点按钮 → 等广告倒计时 → 关掉 → 回任务页。

    具体等待时长由 task.wait 给出；结束后多给一点余量。
    如果是挂载在页面里的红包（无按钮），btn 会是推定坐标，由适配器指定。
    """
    device.tap(btn["x"], btn["y"])
    time.sleep(3)
    runner.handle_dialogs()
    deadline = time.time() + task.wait
    while time.time() < deadline:
        time.sleep(3)
    runner.handle_dialogs()
    return runner.ensure_home()


def act_interact(runner, task, btn, keywords, clicks=3, wait=2.5):
    """通用互动：点按钮进入，然后反复点关键词按钮，最后领取。"""
    device.tap(btn["x"], btn["y"])
    time.sleep(3)
    runner.handle_dialogs()

    for _ in range(clicks):
        lines = screen.see(fresh=True)
        hit = None
        for ln in lines:
            n = ln.get("n", "")
            if len(n) <= 14 and any(k in n for k in keywords):
                hit = ln
                break
        if not hit:
            break
        device.tap(hit["x"], hit["y"])
        time.sleep(wait)
        runner.handle_dialogs()

    # 收尾：看有没有“领取/收下/开心收下”之类按钮
    lines = screen.see(fresh=True)
    for ln in lines:
        n = ln.get("n", "")
        if len(n) <= 10 and any(k in n for k in ("领取", "收下", "开心收下", "去领取")):
            device.tap(ln["x"], ln["y"])
            time.sleep(2)
            runner.handle_dialogs()
            break

    return runner.ensure_home()
